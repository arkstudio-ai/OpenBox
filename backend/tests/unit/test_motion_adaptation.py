"""Durable merchant choices for the motion-template production flow."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.agent import AGENTS, BUILD_ONLY_WORKFLOW_TOOLS
from agent.tool_exposure import INTENT_PACKS
from light import motion_adaptation, motion_render, production, production_form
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


async def test_merchant_idea_and_confirmation_use_plain_questions_with_quoted_request(monkeypatch):
    monkeypatch.setattr("agent.inbox.schedule_inbox_wake", lambda *_: None)
    monkeypatch.setattr("core.ui_language.ui_language_for", AsyncMock(return_value="zh-CN"))
    form = _form()
    owner, session = await _guided("video", light_production=form)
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
        title="Valid request", output="ok", metadata={"valid": True, "quote": {"credits": "810.00"}}))
    monkeypatch.setattr(video_production, "execute_generate", validate)
    adapt = motion_adapt.Args(action="confirm", mapping={"gate": "商场连廊"},
                              prompt="(S1) says <d>[Chinese] 这是最后一杯！</d>",
                              spoken_lines=[{"speaker": "hero", "text": "这是最后一杯！"}])
    _, confirm_id = await _call(session, owner, _tool="motion_adapt", _run=lambda ctx: motion_adapt.execute(adapt, ctx))
    assert confirm_id
    confirm = (await card(confirm_id)).questions[0]
    request = validate.await_args.args[0]
    assert request.action == "validate" and request.input_assets[0].asset_id == "whitebox-session-asset"
    assert confirm["requires_confirmation"]
    for text in ("只剩一杯桂花乌龙", "街道尽头的门楼 → 商场连廊", "这是最后一杯！", "预估积分 810.00"):
        assert text in confirm["question"]
    assert "approved_request" not in motion_adaptation.state((await _row(session.id)).light_production)
    await question.reply(confirm_id, [[confirm["options"][0]["label"]]], owner)
    assert await apply_answers(session.id, owner) is not None
    stored = (await _row(session.id)).light_production
    passed = motion_adaptation.state(stored)
    assert passed["approved_request"] == motion_render.request_payload(request)
    assert passed["approved_credits"] == "810.00"
    assert '"idempotency_key": "light:demo:1:shot1"' in motion_adaptation.instruction(stored)
    assert validate.await_count == 1

    validate.return_value = ToolResult(title="Valid request", output="ok",
                                       metadata={"valid": True, "quote": {"credits": "820.00"}})
    reprice = motion_adapt.Args(action="reprice")
    _, reprice_id = await _call(session, owner, _tool="motion_adapt", _run=lambda ctx: motion_adapt.execute(reprice, ctx))
    assert reprice_id
    repriced = (await card(reprice_id)).questions[0]
    assert "预估积分 820.00" in repriced["question"]
    assert motion_adaptation.state((await _row(session.id)).light_production)["approved_credits"] == "810.00"
    await question.reply(reprice_id, [[repriced["options"][0]["label"]]], owner)
    assert await apply_answers(session.id, owner) is not None
    after = motion_adaptation.state((await _row(session.id)).light_production)
    assert after["approved_credits"] == "820.00" and after["approved_request"] == passed["approved_request"]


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
    db = SimpleNamespace(scalar=AsyncMock(return_value=SimpleNamespace(status=status)))
    retry = await production._retry_failed_motion(db, row, form)
    if status in {"failed", "cancelled"}:
        assert retry["revision"] == form["revision"] + 1
        assert retry["run"] is None
        assert motion_adaptation.state(retry)["idea"] == "先选的立意"
        assert "approved_request" not in motion_adaptation.state(retry)
    else:
        assert retry is form
