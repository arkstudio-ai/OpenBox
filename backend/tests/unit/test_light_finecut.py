"""A finished cut is a compact, owner-scoped input to a new editing turn."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.extensions import plugin_state
from agent.tools.exposure import ExposureSignals, portable_plan
from agent.tools.step_catalogue import StepToolScope
from core.config import AgentTuningConfig
from light import finecut
from light.workflow import ProductionTurn
from models.message import MessageWithParts, TextPart
from tests.unit.test_tool_exposure_budget import _catalog


def message(text, *, entrypoint="session_prompt", turn_id="user-1", origin="human"):
    return MessageWithParts(id=turn_id, session_id="owner", role="user",
                            parts=[TextPart(text=text, origin=origin, origin_ref={"entrypoint": entrypoint})])


def session():
    return SimpleNamespace(id="owner", user_id="u", workspace_id="w", kind="normal", light_entry="video",
                           light_production={"script": "approved line", "template": "twist"})


def film():
    return ({"id": "owned-asset", "name": "film.mp4"}, SimpleNamespace(kind="compose", id="job-1",
            request_data={"timeline": {"shots": [{"asset": "https://private/source", "duration_sec": 3.0,
                                                  "in_sec": 1.2}],
                                      "captions": [{"from_sec": 0.3, "to_sec": 2.5, "text": "hello"}]}}))


def scope(workflow):
    return StepToolScope(workflow, None, frozenset(), frozenset(), None, ())


@pytest.mark.asyncio
async def test_edit_scope_freezes_current_master_and_allows_explicit_media_discovery(monkeypatch):
    fetch = AsyncMock(return_value=film())
    monkeypatch.setattr(finecut, "current_result", fetch)
    monkeypatch.setattr(finecut, "agent_tuning_enabled", lambda *args: True)
    msg = message("把当前成片第1镜的素材入点调整到1.83秒，交付剪辑版。")
    state = {}
    step = await scope(ProductionTurn(session(), msg)).prepare_turn(msg.id, state)
    current = step.workflow
    assert current.read_scope.history is False
    ctx = SimpleNamespace(plugin_state={})
    current.bind_context(ctx)
    assert plugin_state(ctx, "video.edit_parent") == "job-1"
    instructions, parts = await current.prompt(language="zh-CN")
    data = json.loads(parts[0])
    assert data["script"] == "approved line" and data["shots"][0]["in_sec"] == 1.2
    assert data["captions"][0]["caption"] == 1 and "private" not in parts[0]
    assert "shot_trims" in instructions
    catalog = _catalog({key: 50 for key in ("video_compose", "capability_search", "video_transcribe", "hot_trends")})
    eligible = step.tools(catalog.tools)
    assert "hot_trends" not in eligible
    filtered = _catalog({key: 50 for key in eligible})
    signals = ExposureSignals(has_active_video_job=True, workflow_direct=current.initial_tool_ids)
    first = portable_plan(filtered, agent_name="build", signals=signals)
    assert set(first.direct_ids) == {"video_compose", "capability_search"}
    assert first.discovery_ids == ("video_transcribe",)
    after_compose = portable_plan(filtered, agent_name="build", signals=signals, requested_ids={"video_compose"})
    assert first.direct_ids == after_compose.direct_ids
    revealed = portable_plan(filtered, agent_name="build", signals=signals,
                             requested_ids={"video_transcribe", "hot_trends"})
    assert set(revealed.direct_ids) == set(first.direct_ids) | {"video_transcribe"}
    again = await scope(ProductionTurn(session(), msg)).prepare_turn(msg.id, state)
    assert again.workflow is current and fetch.await_count == 1
    followup = message("按刚才讨论的方案继续剪第三镜", turn_id="user-2")
    next_scope = await scope(ProductionTurn(session(), followup)).prepare_turn(followup.id, state)
    assert isinstance(next_scope.workflow, ProductionTurn)
    assert fetch.await_count == 1 and list(state) == [followup.id]
    grouped = await scope(ProductionTurn(session(), msg)).prepare_turn(msg.id, state, [followup, msg])
    assert isinstance(grouped.workflow, ProductionTurn) and fetch.await_count == 1


@pytest.mark.parametrize("text", ["用之前讨论的方式缩短第3镜", "你记得我说过的颜色吗？", "帮我做一个新视频",
                                  "trim shot 2 as discussed earlier", "上次商量的音乐用上", "调整第二镜的时长，然后重新生成结尾镜头",
                                  "第三镜的入点是什么意思", "把我说的那一版第三镜缩短一点",
                                  "把第三镜缩短，再用我前面上传的照片换结尾。", "把第三镜剪短并发布到平台",
                                  "第三镜的入点应该如何调整？", "为什么要把第三镜剪掉", "不要配乐但重新生成第一镜并剪短第三镜"])
def test_history_dependent_work_remains_ordinary(text):
    assert not finecut._standalone(message(text))


@pytest.mark.parametrize("text", ["剪掉第3镜的前0.5秒", "在切镜之前调整第1镜的入点", "remove the background music",
                                  "trim shot 2 to 1.5s", "cắt cảnh 2 còn 1.5 giây",
                                  "仅调整第1镜入点，不要新增镜头、图片或配音，不要重新生成任何素材。"])
def test_self_contained_edit(text):
    assert finecut._standalone(message(text))


@pytest.mark.asyncio
async def test_requires_live_owned_composition_and_human_advanced_turn(monkeypatch):
    fetch = AsyncMock(return_value=(None, None))
    monkeypatch.setattr(finecut, "current_result", fetch)
    assert not AgentTuningConfig().light_finecut
    monkeypatch.setattr(finecut, "agent_tuning_enabled", lambda *args: True)
    s = session()
    text = "把当前成片第二镜的入点改到1秒"
    assert await finecut.FineCutTurn.for_message(s, message(text, entrypoint="light_production")) is None
    assert await finecut.FineCutTurn.for_message(s, message(text, origin="system_recovery")) is None
    assert fetch.await_count == 0
    assert await finecut.FineCutTurn.for_message(s, message(text)) is None
    assert fetch.await_count == 1


@pytest.mark.asyncio
async def test_only_steering_claimed_by_the_same_guided_render_keeps_its_scope(monkeypatch):
    from agent import inbox
    from agent.driver import reserve_run
    from light.production_form import active_render_steer
    from session.session import get_messages
    from tests.unit.test_agent_inbox import _seed
    from video.providers.jusuanhub import MODEL
    from video.tools.compose import video_compose_tool

    owner, _, sid, other_user = await _seed(second_user=True)
    auth = dict(session_id=sid, user_id=owner, origin="human")
    original = await inbox.accept_inbox_item(
        **auth, delivery="followup", prompt="确认制作",
        origin_ref={"actor_user_id": owner, "entrypoint": "light_production", "action": "render"})
    session_info = session()
    session_info.id, session_info.user_id = sid, owner
    session_info.light_production["run"] = dict(id=original.id, action="render", video_model=MODEL,
                                                 video_resolution="768p", job_prefix="light:brand")
    session_info.light_production["agent_recipe"] = True
    calls = _catalog({name: 40 for name in ("read", "skill", "bash", "video_compose", "capability_search")})
    tools = {**calls.tools, "video_compose": video_compose_tool}
    monkeypatch.setattr("light.prompt.light_mode_fragment", AsyncMock(return_value="saved template"))
    monkeypatch.setattr("light.production_form.turn_instruction", lambda *_: "confirmed original render")
    lease = await reserve_run(sid, owner)
    try:
        await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True, deliver_attachments=False)
        steer = await inbox.accept_inbox_item(
            **auth, delivery="steer", prompt="沿用之前那支已完成的品牌镜头，不要重新生成。",
            origin_ref={"actor_user_id": owner, "entrypoint": "session_prompt"})
        batch = await inbox.claim_inbox_boundary(lease, step=2, include_next_turn=False, deliver_attachments=False)
        assert [x.id for x in batch.receipts] == [steer.id]
        history = await get_messages(sid, user_id=owner)
        msg = history[-1]
        fence = (sid, lease.run_id, lease.generation)
        assert not ProductionTurn(session_info, msg).active
        step = await scope(ProductionTurn(session_info, msg)).prepare_turn(msg.id, {}, history, run_fence=fence)
        guided = step.workflow
        assert guided.action == "render" and guided.user_message.id == msg.id
        assert "bash" not in step.tools(tools) and "video_compose" in step.tools(tools)
        ctx = SimpleNamespace()
        guided.bind_context(ctx)
        assert plugin_state(ctx, "video.protect_template_dialogue")
        assert plugin_state(ctx, "video.guided_cloud_route") == (MODEL, "768p")
        _, parts = await guided.prompt(user_id=owner, language="zh-CN", ctx=ctx, first_step=False,
                                       stable=True, include_language=False)
        assert "confirmed original render" in parts
        assert any("do not regenerate that shot" in part for part in parts)
        assert not await active_render_steer(session_info, msg, (sid, lease.run_id, lease.generation + 1))
        assert not await active_render_steer(session_info, msg.model_copy(update={"id": "another"}), fence)
        assert not await active_render_steer(SimpleNamespace(**{**vars(session_info), "user_id": other_user}), msg, fence)
        await inbox.settle_claimed_inbox_items(lease, result_message_id=None, outcome="completed")
        assert not await active_render_steer(session_info, msg, fence)
    finally:
        await lease.release(session_status="idle")

    await inbox.accept_inbox_item(**auth, delivery="followup", prompt="沿用之前那支已完成的品牌镜头，不要重新生成。",
                                  origin_ref={"actor_user_id": owner, "entrypoint": "session_prompt"})
    new_lease = await reserve_run(sid, owner)
    try:
        await inbox.claim_inbox_boundary(new_lease, step=1, include_next_turn=True, deliver_attachments=False)
        latest = (await get_messages(sid, user_id=owner))[-1]
        step = await scope(ProductionTurn(session_info, latest)).prepare_turn(
            latest.id, {}, run_fence=(sid, new_lease.run_id, new_lease.generation))
        assert not step.workflow.active and "bash" in step.tools(tools)
    finally:
        await new_lease.release(session_status="idle")


@pytest.mark.parametrize(("text", "expected"), [
    ("把第3镜静音", True), ("把第 3 镜的原声音量设为零，其他保持原样", True),
    ("把第3镜缩短，再给我做一张海报", False), ("做一张海报再缩短第3镜", False),
    ("把第3镜缩短并帮我查明天的天气", False), ("mute shot 2 and design a poster", False),
    ("tắt tiếng cảnh 2", True), ("把第3镜剪短，另外帮我订明天的会议", False),
    ("不要把第3镜静音，只解释一下现在的剪法", False), ("trim shot 3 and book my meeting", False),
])
def test_mute_and_mixed_requests(text, expected):
    assert finecut._standalone(message(text)) is expected
