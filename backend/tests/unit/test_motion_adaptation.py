"""Durable merchant choices for the motion-template production flow."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.agent import AGENTS, BUILD_ONLY_WORKFLOW_TOOLS
from agent.tool_exposure import INTENT_PACKS
from db.base import get_db_session
from db.models.file_asset import FileAsset
from light import motion_adaptation, motion_render, production, production_form
from light.media_motion_spec import WHITEBOX_AUDIO_GUIDANCE
from question import cards, question
from question.continuation import apply_answers
from tests.unit.test_assistant_foundation import assistant_database  # noqa: F401
from tests.unit.test_assistant_sessions_v2 import card
from tests.unit.test_light_example_pick import _call, _guided, _row
from tool import motion_adapt, video_production
from tool.registry import get_tool, register_builtin_tools
from tool.tool import ToolResult


def _form():
    return {
        **production_form.initial_form("video", "本地茶店", "推广桂花乌龙"),
        "media_template": {
            "id": "edition-1", "title": "扛着宝贝跑", "video_spec": {"mode": "motion", "duration_sec": 15},
            "motion_spec": {"segments": [{"duration_sec": 15, "aspect_ratio": "16:9"}],
                            "skeleton": [{"key": "gate", "fact": "街道尽头的门楼"}],
                            "samples": [{"model": "Metaso-MiniMax-H3"}],
                            "needs": {"hero_image": "optional", "product_image": "optional"}},
        },
        "run": {"id": "motion-draft", "job_prefix": "light:demo:1", "action": "render"},
    }


def test_motion_tool_is_exposed_and_resumable_only_in_guided_motion_workflow():
    register_builtin_tools(load_custom=False)
    tool = get_tool("motion_adapt")
    assert tool is motion_adapt.motion_adapt_tool
    assert tool.id in AGENTS["build"].tools and tool.id in BUILD_ONLY_WORKFLOW_TOOLS
    assert tool.id in INTENT_PACKS["video"]
    assert question.QUESTION_TOOL_CONTINUATIONS[tool.id] == "question"
    assert cards.get(motion_adapt.IDEAS_KIND) and cards.get(motion_adapt.CONFIRM_KIND)
    tools = {tool.id: tool, "video_generate": SimpleNamespace(id="video_generate")}
    session = SimpleNamespace(light_entry="video", light_production=_form())
    assert production_form.restrict_guided_tools(tools, session, "render") == tools
    session.light_production = production_form.initial_form("video", "", "")
    assert tool.id not in production_form.restrict_guided_tools(tools, session, "render")


@pytest.mark.parametrize("has_audio", [False, True])
async def test_merchant_idea_and_confirmation_use_plain_questions_with_quoted_request(monkeypatch, has_audio):
    monkeypatch.setattr("agent.inbox.schedule_inbox_wake", lambda *_: None)
    monkeypatch.setattr("core.ui_language.ui_language_for", AsyncMock(return_value="zh-CN"))
    form = _form()
    if has_audio:
        form["media_template"]["motion_spec"]["segments"][0]["has_audio"] = True
    assert (WHITEBOX_AUDIO_GUIDANCE in motion_adaptation.instruction(form)) is has_audio
    owner, session = await _guided("video", light_production=form)
    async with get_db_session() as db:
        for image_id, name in (("motion-test-product", "桂花乌龙.png"), ("motion-test-hero", "店员照.png")):
            db.add(FileAsset(id=image_id, user_id=owner, workspace_id=session.workspace_id,
                             session_id=session.id, name=name, oss_key=f"assets/{owner}/{image_id}",
                             mime="image/png", status="ready", size=32, created_at=datetime.now(timezone.utc)))
    select = motion_adapt.Args(action="ideas", ideas=["只剩一杯桂花乌龙", "新品预售反转"])
    _, ideas_id = await _call(session, owner, _tool="motion_adapt", _run=lambda ctx: motion_adapt.execute(select, ctx))
    assert ideas_id
    ideas = (await card(ideas_id)).questions[0]
    assert ideas["options"][0]["label"] == "1. 只剩一杯桂花乌龙"
    await question.reply(ideas_id, [[ideas["options"][0]["label"]]], owner)
    assert await apply_answers(session.id, owner) is not None
    stored = (await _row(session.id)).light_production
    assert motion_adaptation.state(stored)["idea"] == "只剩一杯桂花乌龙"
    assert "approved_request" not in motion_adaptation.state(stored)

    monkeypatch.setattr(motion_adaptation, "settings", lambda *_: ("Metaso-MiniMax-H3", "768p", ["768p"]))
    monkeypatch.setattr(motion_render, "ensure_whitebox", AsyncMock(return_value="whitebox-session-asset"))
    validate = AsyncMock(return_value=ToolResult(
        title="Valid request", output="ok", metadata={"valid": True, "quote": {"credits": "1350.000000000000"}}))
    monkeypatch.setattr(video_production, "validate_motion", validate)
    adapt = motion_adapt.Args(action="confirm", mapping={"gate": "商场连廊"},
                              prompt="(S1) says <d>[Chinese] 这是最后一杯！</d>",
                              hero_image_id="motion-test-hero", product_image_id="motion-test-product",
                              spoken_lines=[{"speaker": "hero", "text": "这是最后一杯！"}])
    _, confirm_id = await _call(session, owner, _tool="motion_adapt", _run=lambda ctx: motion_adapt.execute(adapt, ctx))
    assert confirm_id
    confirm = (await card(confirm_id)).questions[0]
    request = validate.await_args.args[0]
    assert request.action == "validate" and request.input_assets[0].asset_id == "whitebox-session-asset"
    assert request.prompt == (f"{WHITEBOX_AUDIO_GUIDANCE}\n{adapt.prompt}" if has_audio else adapt.prompt)
    assert confirm["requires_confirmation"]
    for text in ("只剩一杯桂花乌龙", "街道尽头的门楼 → 商场连廊", "这是最后一杯！", "**预估积分 1350**"):
        assert text in confirm["question"]
    assert "主角图 · 店员照.png" in confirm["question"]
    assert "商品图 · 桂花乌龙.png" in confirm["question"]
    assert "approved_request" not in motion_adaptation.state((await _row(session.id)).light_production)
    await question.reply(confirm_id, [[confirm["options"][0]["label"]]], owner)
    assert await apply_answers(session.id, owner) is not None
    stored = (await _row(session.id)).light_production
    passed = motion_adaptation.state(stored)
    assert passed["approved_request"] == motion_render.request_payload(request)
    assert passed["approved_credits"] == "1350.000000000000"
    instruction = motion_adaptation.instruction(stored)
    assert 'video_generate(action="submit_motion")' in instruction
    assert adapt.prompt not in instruction
    assert "light:demo:1:shot1" not in instruction
    assert validate.await_count == 1

    validate.return_value = ToolResult(title="Valid request", output="ok",
                                       metadata={"valid": True, "quote": {"credits": "820.00"}})
    reprice = motion_adapt.Args(action="reprice")
    _, reprice_id = await _call(session, owner, _tool="motion_adapt", _run=lambda ctx: motion_adapt.execute(reprice, ctx))
    assert reprice_id
    repriced = (await card(reprice_id)).questions[0]
    assert "**预估积分 820**" in repriced["question"]
    assert motion_adaptation.state((await _row(session.id)).light_production)["approved_credits"] == "1350.000000000000"
    await question.reply(reprice_id, [[repriced["options"][0]["label"]]], owner)
    assert await apply_answers(session.id, owner) is not None
    after = motion_adaptation.state((await _row(session.id)).light_production)
    assert after["approved_credits"] == "820.00" and after["approved_request"] == passed["approved_request"]


async def test_new_story_after_cancelled_confirmation_replaces_choice(monkeypatch):
    monkeypatch.setattr("agent.inbox.schedule_inbox_wake", lambda *_: None)
    monkeypatch.setattr("core.ui_language.ui_language_for", AsyncMock(return_value="zh-CN"))
    form = _form()
    form["motion_adaptation"] = {"revision": 1, "edition_id": "edition-1", "idea_id": "first-choice", "idea": "昨日的故事"}
    owner, session = await _guided("video", light_production=form)
    monkeypatch.setattr(motion_adaptation, "settings", lambda *_: ("Metaso-MiniMax-H3", "768p", ["768p"]))
    monkeypatch.setattr(motion_render, "ensure_whitebox", AsyncMock(return_value="whitebox-session-asset"))
    monkeypatch.setattr(video_production, "validate_motion", AsyncMock(return_value=ToolResult(
        metadata={"valid": True, "quote": {"credits": "1350.000000000000"}})))
    confirm = motion_adapt.Args(action="confirm", mapping={"gate": "商场连廊"}, prompt="No speech.", no_speech=True)
    _, previous_id = await _call(session, owner, _tool="motion_adapt",
                                 _run=lambda ctx: motion_adapt.execute(confirm, ctx))
    previous = await card(previous_id)
    await question.reply(previous_id, [["先不生成"]], owner)
    assert await apply_answers(session.id, owner) is not None
    assert not motion_adaptation.state((await _row(session.id)).light_production).get("approved_request")

    change = motion_adapt.Args(action="ideas", ideas=["门店最后一杯", "追着转灯跑"])
    _, new_id = await _call(session, owner, _tool="motion_adapt", _run=lambda ctx: motion_adapt.execute(change, ctx))
    assert new_id
    await question.reply(new_id, [["2. 追着转灯跑"]], owner)
    assert await apply_answers(session.id, owner) is not None
    current = await _row(session.id)
    assert motion_adaptation.state(current.light_production)["idea"] == "追着转灯跑"
    assert motion_adaptation.choice(motion_adaptation.state(current.light_production)) == new_id
    payload = previous.continuation["card"]["payload"]
    await cards.get(motion_adapt.CONFIRM_KIND).apply(None, current, previous, payload, {"id": "generate"})
    assert not motion_adaptation.state(current.light_production).get("approved_request")


async def test_image_labels_follow_visible_pixels_after_failed_image_fetch(monkeypatch):
    from agent import loop

    hero = "data:image/png;base64,YQ=="
    product = "data:image/png;base64,Yg=="
    monkeypatch.setattr(loop, "_IMAGE_CACHE", {"hero": hero, "product": product})
    def offline_oss():
        raise RuntimeError("unavailable")
    monkeypatch.setattr("core.oss.get_oss", offline_oss)
    messages = [{"role": "user", "content": "根据这两张图改编",
                 "_images": [{"asset_id": name} for name in ("hero", "unavailable", "product")]}]
    result = await loop.resolve_images(messages, identify_user_images=True)
    assert result[0]["_images"] == [hero, product]
    assert '(asset IDs): ["hero", "product"]' in result[0]["content"]
    assert "1 image could not be loaded" in result[0]["content"]


async def test_cancelled_or_stale_confirmation_cannot_approve():
    form = _form()
    stored = {**form, "motion_adaptation": {"revision": 1, "edition_id": "edition-1", "idea": "先选的立意"}}
    session = SimpleNamespace(light_production=stored)
    offer = {"revision": 1, "edition_id": "edition-1", "run_id": "motion-draft",
             "idea": "先选的立意", "request": {}, "credits": "810.00"}
    resolve = cards.get(motion_adapt.CONFIRM_KIND).apply
    await resolve(None, session, None, offer, None)
    assert session.light_production == stored
    await resolve(None, session, None, {**offer, "run_id": "old-run"}, {"id": "generate"})
    assert session.light_production == stored


def test_motion_render_projects_only_the_bound_single_take_as_final():
    form = _form()
    assert production_form.duration_locked(form)
    assert not production._review_old_script(form)
    row = SimpleNamespace(light_entry="video", light_production=form)
    final = SimpleNamespace(kind="segment", status="completed", idempotency_key="light:demo:1:shot1",
                            output_asset_id="video-1")
    different = SimpleNamespace(kind="segment", status="completed", idempotency_key="light:demo:2:shot1",
                                output_asset_id="other")
    assert production._output_candidates(row, [different, final], []) == ["video-1"]


@pytest.mark.parametrize("status", ["failed", "cancelled", "submitting", "completed"])
async def test_retry_definitive_failure_requires_new_confirmation(status):
    form = _form()
    form["run"]["revision"] = form["revision"]
    form["motion_adaptation"] = {"revision": form["revision"], "edition_id": "edition-1", "idea": "先选的立意",
                                 "approved_request": {"prompt": "已确认的提示词"}, "approved_credits": "810.00"}
    row = SimpleNamespace(id="motion-session", user_id="owner")
    db = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(
        status=status, error=None, request_data={}, result_data={},
    )))
    retry = await production._retry_failed_motion(db, row, form)
    if status in {"failed", "cancelled"}:
        assert retry["revision"] == form["revision"] + 1
        assert retry["run"] is None
        assert motion_adaptation.state(retry)["idea"] == "先选的立意"
        assert "approved_request" not in motion_adaptation.state(retry)
    else:
        assert retry is form


async def test_rejected_motion_retry_carries_safe_feedback_and_requires_changed_content():
    form = _form()
    form["run"]["revision"] = 1
    form["motion_adaptation"] = {"revision": 1, "edition_id": "edition-1", "idea_id": "current", "idea": "先选的立意",
                                 "approved_request": {"prompt": "已确认的提示词"}, "approved_credits": "810.00"}
    row = SimpleNamespace(id="motion-session", user_id="owner")
    job = SimpleNamespace(status="failed", error="raw upstream data must stay private",
                          request_data={"motion_approval_hash": "rejected-hash"},
                          result_data={"motion_failure": "parameters"})
    db = SimpleNamespace(scalar=AsyncMock(return_value=job))
    retry = await production._retry_failed_motion(db, row, form)
    state = motion_adaptation.state(retry)
    assert state["rejected_request_hash"] == "rejected-hash"
    assert state["failure_feedback"] == motion_render.FAILURE_MESSAGES["parameters"]
    assert "approved_request" not in state
    instruction = motion_adaptation.instruction(retry)
    assert state["failure_feedback"] in instruction and job.error not in instruction

    job.result_data = {"motion_failure": "submission_unknown"}
    assert await production._retry_failed_motion(db, row, form) is form
