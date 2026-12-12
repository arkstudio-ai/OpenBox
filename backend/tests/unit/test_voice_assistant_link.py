"""assistant_ask's assistant side, on the real Inbox: accept, wait, read the reply, map failures."""
import asyncio

import pytest

from agent import inbox
from agent.driver import reserve_run
from assistant.service import ensure_main_session
from core.identifier import generate_id
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.voice import VoiceTurn
from models.message import TextPart
from session.session import create_assistant_message, save_part, update_message_info
from tests.unit.test_assistant_foundation import accounts, assistant_database  # noqa: F401
from voice import assistant_link, calls, phrases
from voice.assistant_link import AssistantLink, VoiceTurnRef, main_session, reply_text


@pytest.fixture(autouse=True)
def quick_steps(monkeypatch):
    woken = []
    monkeypatch.setattr("agent.inbox.schedule_inbox_wake", lambda *args: woken.append(args))
    monkeypatch.setattr(assistant_link, "WAIT_STEP_SECONDS", 0.05)
    return woken


async def setup(turn_timeout=30, **choice):
    owner, _, workspace = await accounts()
    main = await ensure_main_session(user_id=owner, workspace_id=workspace, model="test/model")
    call_id = await calls.create_call(user_id=owner, workspace_id=workspace, main_session_id=main.id,
                                      client="web", model="qwen3.8-omni-flash-realtime", voice="Serena")
    link = AssistantLink(call_id=call_id, user_id=owner, workspace_id=workspace, main_session_id=main.id,
                         lang="zh", turn_timeout=turn_timeout, **choice)
    return owner, main, link


def test_voice_wait_covers_the_assistant_budget_and_respects_longer_configuration(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr("core.config.get_config", lambda: SimpleNamespace(
        assistant=SimpleNamespace(ordinary=SimpleNamespace(wall_time_seconds=180))))
    assert assistant_link.observation_timeout(120) == 210
    assert assistant_link.observation_timeout(300) == 300


def new_ref(text="帮我看看贪吃蛇进展"):
    return VoiceTurnRef(id=generate_id(), provider_call_id=f"call-{generate_id()}", text=text, transcript=text,
                        requested=asyncio.get_running_loop().time())


async def answer(owner, main, parts, *, outcome="succeeded", pause=0.0, during=None):
    """Run the main turn the way the agent loop settles it; ``during(run_id)``: what the run does meanwhile."""
    lease = await reserve_run(main.id, owner)
    try:
        batch = await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)
        if during is not None:
            await during(lease.run_id)
        await asyncio.sleep(pause)
        fence = (main.id, lease.run_id, lease.generation)
        message = await create_assistant_message(main.id, batch.messages[0].id, model_id="test/model",
                                                 agent="assistant", user_id=owner, run_fence=fence)
        for text, channel in parts:
            await save_part(TextPart(session_id=main.id, message_id=message.id, text=text, channel=channel),
                            is_new=True, user_id=owner, run_fence=fence)
        message.finish = "stop"
        await update_message_info(message, user_id=owner, run_fence=fence)
        await inbox.settle_claimed_inbox_items(lease, result_message_id=message.id, outcome=outcome)
        return message.id, batch.messages[0].id
    finally:
        await lease.release(session_status="idle")


async def handed(owner, main, run_id, title, *, action="task_create", state="queued"):
    """A command of the run giving a task work (assistant/commands.py), and the task, ``state`` now."""
    from datetime import datetime, timezone
    from assistant.commands import create_task_locked
    from db.models.assistant import AssistantCommand
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        task, _, _ = await create_task_locked(db, main, project_id=main.project_id, title=title, now=now)
        task.observed_state = state
        db.add(AssistantCommand(id=generate_id(), actor_user_id=owner, workspace_id=main.workspace_id,
                                assistant_session_id=main.id, idempotency_key=generate_id(), action=action,
                                target_type="task", target_id=task.id, payload_digest="0" * 64,
                                source_ref={"run_id": run_id, "generation": 1}, state="accepted", receipt={},
                                created_at=now, updated_at=now))
    return task.id


async def turn_row(ref):
    async with get_db_session() as db:
        return await db.get(VoiceTurn, ref.id)


async def test_start_accepts_a_voice_marked_turn_wakes_the_assistant_and_records_it(quick_steps):
    owner, main, link = await setup()
    ref = new_ref()
    await link.start(ref)
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, ref.inbox_id)
    assert item.prompt == "帮我看看贪吃蛇进展" and item.origin == "human"
    assert item.origin_ref["entrypoint"] == "assistant_voice" and item.origin_ref["voice_call_id"] == link.call_id
    from assistant.identities import inbox_key
    assert item.origin_ref["client_message_id"] == inbox_key("voice-input", link.call_id, ref.provider_call_id)
    assert ref.client_message_id == item.origin_ref["client_message_id"]
    assert quick_steps == [(main.id, owner)]
    row = await turn_row(ref)
    assert (row.call_id, row.inbox_id, row.outcome, row.transcript) == (link.call_id, ref.inbox_id, "pending", ref.text)


async def test_provider_retry_of_one_spoken_input_reuses_durable_inbox():
    owner, main, link = await setup()
    first, retry, later = new_ref("重拍一二四五段。"), new_ref("重拍一二四五段。"), new_ref("重拍一二四五段。")
    first.context = retry.context = {"spoken_input_id": "audio-item-1"}
    later.context = {"spoken_input_id": "audio-item-2"}
    await link.start(first)
    await link.start(retry)
    await link.start(later)
    assert first.inbox_id == retry.inbox_id != later.inbox_id


async def test_the_request_goes_with_the_users_words_and_the_call_and_alone_if_that_is_too_much():
    owner, main, link = await setup()
    ref = new_ref(text="帮我查一下云杉项目的负责人是谁。")
    ref.transcript, ref.context = "你使用工具查一下呀。", {"heard": "你使用工具查一下呀。",
                                                       "call": ["用户：云山项目的负责人是谁？", "前台：我这儿没查到。"]}
    await link.start(ref)
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, ref.inbox_id)
    # The message is what the user said (what is learned from it quotes them); the restatement is context.
    assert item.prompt == "你使用工具查一下呀。"
    assert item.origin_ref["voice_context"] == {**ref.context, "request": "帮我查一下云杉项目的负责人是谁。"}
    assert (await turn_row(ref)).transcript == "你使用工具查一下呀。"  # the user's own words stay on the record
    # A long call is compacted without discarding all context or rewriting the human message.
    big = new_ref(text="帮我总结一下贪吃蛇项目这周的进展")
    big.transcript = "总结一下"
    big.context = {"heard": "长" * 200, "call": ["用户：" + "长" * 2000]}
    await link.start(big)
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, big.inbox_id)
    assert item.prompt == "总结一下"
    assert item.origin_ref["voice_context"]["request"] == "帮我总结一下贪吃蛇项目这周的进展"
    assert item.origin_ref["voice_context"]["call_truncated"] is True
    # A card's answer or a report has no words of the user's: the request is the message.
    plain = new_ref(text="帮我总结一下")
    plain.transcript = ""
    await link.start(plain)
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, plain.inbox_id)
    assert item.prompt == "帮我总结一下" and "voice_context" not in item.origin_ref


async def test_large_voice_card_context_never_drops_its_target_or_replaces_the_human_answer():
    owner, main, link = await setup()
    ref = new_ref(text="模型冗长的重述" * 2000)
    ref.transcript = "第一题选第一个，字幕中英双语，标题叫离谱日常"
    ref.context = {"heard": ref.transcript, "task_questions": [{"request_id": "q-video",
        "session_id": "video-session", "questions": [{"question": "长问题" * 2000}]}]}
    await link.start(ref)
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, ref.inbox_id)
    assert item.prompt == ref.transcript
    assert item.origin_ref["voice_context"]["task_questions"] == [{"request_id": "q-video",
        "session_id": "video-session", "questions_omitted": True}]


async def test_long_handover_retains_human_constraints_and_never_promotes_generated_text_to_human():
    import json
    owner, main, link = await setup()
    ref = new_ref(text="制作约50秒的抽象搞笑视频，保留原片声音，使用猫咪素材，中英字幕，不要真人。")
    ref.transcript = "就按前面说的做吧"
    ref.context = {"summary": "电影项目；只交付成片，不要发布。", "call": [
        "用户：使用猫咪素材，不要真人。", "用户：保留原片声音。",
        *["前台：" + "冗长重复话" * 100 for _ in range(20)], "用户：中英字幕。"]}
    await link.start(ref)
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, ref.inbox_id)
    context = item.origin_ref["voice_context"]
    assert item.prompt == ref.transcript and context["request"] == ref.text
    assert "不要发布" in context["summary"]
    assert [line for line in context["call"] if line.startswith("用户：")] == [
        "用户：使用猫咪素材，不要真人。", "用户：保留原片声音。", "用户：中英字幕。"]
    assert len(json.dumps(item.origin_ref, ensure_ascii=True)) <= 8192
    huge = new_ref(text="模型生成的内容" * 2000)
    huge.transcript = "按刚才的猫咪素材做，别发布"
    huge.context = {"call": ["用户：50秒抽象搞笑短视频，中英字幕。"]}
    await link.start(huge)
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, huge.inbox_id)
    assert item.prompt == huge.transcript
    assert item.origin_ref["voice_context"]["call"] == huge.context["call"]
    assert item.origin_ref["voice_context"]["call_truncated"] is True


async def test_voice_turns_ignore_chat_overrides():
    owner, main, link = await setup(model="test/fast", variant="low")
    fast = new_ref()
    await link.start(fast)
    _, _, default = await setup(model="", variant=None)  # "" from VOICE_TURN_MODEL= means unset
    kept = new_ref()
    await default.start(kept)
    async with get_db_session() as db:
        chosen, inherited = await db.get(AgentInboxItem, fast.inbox_id), await db.get(AgentInboxItem, kept.inbox_id)
    assert (chosen.model, chosen.variant) == ("openai/gpt-6.3-astra", "medium")
    assert (inherited.model, inherited.variant) == ("openai/gpt-6.3-astra", "medium")


async def test_wait_reads_the_final_reply_cleaned_and_reports_the_message():
    owner, main, link = await setup()
    ref = new_ref()
    await link.start(ref)
    seen = []
    waiting = asyncio.create_task(link.wait(ref, on_message=seen.append))
    result_id, message_id = await answer(owner, main, [("我先看一下项目。", "commentary"),
        ("[收尾自检](/app/s/ses_01J9ABCDEFGHJKMNPQRSTVWXYZ) 做完了，一切正常。", "final")], pause=0.3)
    assert await waiting == {"status": "ok", "speech": "收尾自检做完了，一切正常。"}
    assert seen == [ref] and ref.message_id == message_id
    row = await turn_row(ref)
    assert row.result_message_id == result_id and row.message_id == message_id and row.settled_at is not None
    assert row.outcome == "pending"  # delivered is the bridge's to record


async def test_a_turn_that_passed_the_work_to_a_task_says_which_tasks_are_still_at_it():
    """Measured: "帮我联网查一下……" ended with "已经安排去查了"; told as a result, a result was made up."""
    owner, main, link = await setup()
    ref = new_ref("帮我联网查一下OpenAI今年的技术发展")
    await link.start(ref)
    made = {}

    async def run(run_id):
        made["searching"] = await handed(owner, main, run_id, "查询OpenAI最新技术发展")
        made["more"] = await handed(owner, main, run_id, "继续整理资料", action="task_input", state="running")
        made["revision"] = await handed(owner, main, run_id, "改用新照片重新规划", action="task_revise", state="queued")
        await handed(owner, main, run_id, "已经做完的", state="completed")         # its result is in already
        await handed(owner, main, run_id, "暂停的", action="task_pause", state="paused")  # no work given
        await handed(owner, main, "another-run", "别的回合派的")                     # not this turn's
    waiting = asyncio.create_task(link.wait(ref))
    await answer(owner, main, [("已经帮你安排去查了，正在后台检索。", "final")], during=run)
    value = await waiting
    assert [task["state"] for task in value["running"]] == ["queued", "running", "queued"]
    assert all(task["intent_revision"] == 1 and task["task_version"] for task in value["running"])
    assert {**value, "running": [{key: task[key] for key in ("task_id", "title")} for task in value["running"]]} == {
        "status": "ok", "speech": "已经帮你安排去查了，正在后台检索。", "running": [
        {"task_id": made["searching"], "title": "查询OpenAI最新技术发展"},
        {"task_id": made["more"], "title": "继续整理资料"},
        {"task_id": made["revision"], "title": "改用新照片重新规划"}]}
    assert await assistant_link.running_tasks(main.id, "someone-else", ref.inbox_id) == []
    assert await assistant_link.running_tasks(main.id, owner, None) == []


async def test_successful_reply_without_submission_does_not_prove_task_execution():
    owner, main, link = await setup()
    ref = new_ref("开始推进水果店的视频。")
    await link.start(ref)
    waiting = asyncio.create_task(link.wait(ref))
    await answer(owner, main, [("正在执行。", "final")])
    result = await waiting
    assert result["status"] == "ok" and not result.get("running")
    assert ref.submissions == []  # the successful prose is not a command receipt


async def test_submission_read_failure_is_unknown_not_evidence_for_resending(monkeypatch):
    owner, main, link = await setup()
    ref = new_ref("继续原任务")
    async def unavailable(*args):
        raise TimeoutError("receipt database temporarily unavailable")
    monkeypatch.setattr("assistant.receipts.for_inbox", unavailable)
    await link.read_submissions(ref)
    assert ref.submissions is None


async def waiting_on_card(owner, task_id):
    """The task's conversation has a card pending in its current turn (a desktop takeover)."""
    from datetime import datetime, timezone
    from db.models.assistant import AssistantTask
    from db.models.question import QuestionCheckpoint, SessionExecution
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        session_id = (await db.get(AssistantTask, task_id)).execution_session_id
        db.add(SessionExecution(session_id=session_id, user_id=owner, generation=0, run_progress=False,
                                resume_pending=False, updated_at=now))
        db.add(QuestionCheckpoint(id=generate_id(), session_id=session_id, user_id=owner, generation=0,
            status="pending", questions=[{"question": "请完成登录验证", "detail": {"kind": "desktop_takeover"}}],
            draft=[], continuation={"kind": "question"}, created_at=now, updated_at=now))


async def test_a_task_waiting_on_a_card_is_never_told_as_still_at_it():
    """Measured 2026-10-10: work handed to a task waiting on a desktop takeover was told as passed on, again
    and again ("我让助理去办"), while it could not run until the user finished the verification."""
    owner, main, link = await setup()
    ref = new_ref("让抓订单的任务接着做")
    await link.start(ref)
    made = {}

    async def run(run_id):
        made["working"] = await handed(owner, main, run_id, "整理订单", action="task_input", state="running")
        made["blocked"] = await handed(owner, main, run_id, "抓取订单", action="task_input", state="running")
        await handed(owner, main, run_id, "登录店铺", action="task_input", state="waiting_input")
        await waiting_on_card(owner, made["blocked"])
    waiting = asyncio.create_task(link.wait(ref))
    await answer(owner, main, [("「抓取订单」在等你完成云桌面验证。", "final")], during=run)
    running = (await waiting)["running"]
    assert [{key: task[key] for key in ("task_id", "title")} for task in running] == [
        {"task_id": made["working"], "title": "整理订单"}]


async def test_reply_text_prefers_final_parts_and_never_reads_narration():
    owner, main, link = await setup()
    ref = new_ref()
    await link.start(ref)
    result_id, _ = await answer(owner, main, [("旁白", "commentary"), ("第一句。", None), ("第二句。", None)])
    assert await reply_text(main.id, result_id, owner) == "第一句。\n第二句。"


async def test_failures_timeouts_and_hang_up_map_to_their_outputs():
    owner, main, link = await setup()
    failed = new_ref()
    await link.start(failed)
    waiting = asyncio.create_task(link.wait(failed))
    await answer(owner, main, [("出错了", "final")], outcome="error")
    assert await waiting == {"status": "failed", "speech": phrases.speech_text("failed", "zh")}
    assert (await turn_row(failed)).outcome == "failed"

    owner, main, slow = await setup(turn_timeout=0.3)
    late = new_ref()
    await slow.start(late)
    assert await slow.wait(late) == {"status": "timeout", "speech": phrases.speech_text("timeout", "zh")}
    assert (await turn_row(late)).outcome == "late"

    pending = new_ref()
    await link.start(pending)
    waiting = asyncio.create_task(link.wait(pending))
    link.closed = True
    assert await asyncio.wait_for(waiting, 2) is None


async def test_rejected_input_is_recorded_as_a_failed_turn():
    _, _, link = await setup()
    ref = new_ref(text="   ")
    with pytest.raises(ValueError):
        await link.start(ref)
    assert (await turn_row(ref)).outcome == "failed"


async def test_main_session_lookup_distinguishes_missing_entry_and_missing_access():
    owner, other, workspace = await accounts()
    assert await main_session(owner, workspace) == (workspace, None)
    main = await ensure_main_session(user_id=owner, workspace_id=workspace, model="test/model")
    assert await main_session(owner, workspace) == (workspace, main.id)
    assert await main_session(owner, None) == (workspace, main.id)  # single-user mode: default workspace
    stranger, _, _ = await accounts()
    assert await main_session(stranger, workspace) == (None, None)


def test_working_brief_fits_handoff_with_original_utterance_and_card_identity():
    from voice.assistant_link import bounded_context
    from voice.summary import WORKING_LIMIT
    context = {'spoken_input_id': 'utterance-1', 'handover_source': 'missed_handoff',
        'request': '按照刚才确认的方案开始', 'summary': '已确认的任务要求。' * (WORKING_LIMIT // 9),
        'task_questions': [{'request_id': 'q-1', 'session_id': 's-1', 'questions': ['内容' * 1000]}],
        'call': ['用户：按照刚才确认的方案开始']}
    bounded = bounded_context(context)
    assert bounded['summary'] == context['summary']
    assert bounded['request'] == context['request']
    assert bounded['task_questions'][0]['request_id'] == 'q-1'


def test_a_reply_pointing_at_a_light_home_entry_counts_as_a_redirect():
    from voice.assistant_link import light_redirect
    assert light_redirect("做短视频建议直接去首页的[做一条视频](/light/topic/video)，入口链接已经发在对话里了。")
    assert not light_redirect("已经为你新建了对话，交由帮手去做了。[任务单](/app/s/session_1)")
    assert not light_redirect("")
