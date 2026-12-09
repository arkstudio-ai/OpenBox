"""F acceptance fixes: template lock and automatic budget reservation live in the tools,
tier resolution follows the registry, aborted cron runs fail, topics are not duplicated."""
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest

from autopilot import ledger, tiers
from autopilot.template import AutopilotTemplate


def _run(session, cap="9000", tier="medium"):
    return ledger.start(session_id=session, workspace_id="w", user_id="u",
                        template=AutopilotTemplate(credits_cap_per_run=cap, model_tier=tier))


def test_resolution_follows_the_registry(video_gateway_config):
    # fixture registry: wan3.0-video declares 480p/720p/1080p → preferred 720p stands
    assert tiers.resolve_resolution("wan3.0-video", "720p") == ("720p", None)
    # MiniMax-H3 declares 480p/512p/768p/2k → preferred 768p stands
    assert tiers.resolve_resolution("MiniMax-H3", "768p")[0] == "768p"
    # a model that only declares 1080p (gw2's wan3.0-video today) → nearest higher
    video_gateway_config.video_generation.models[1].resolutions = ["1080p"]
    res, note = tiers.resolve_resolution("wan3.0-video", "720p")
    assert res == "1080p" and "720p 不可用" in note
    # unknown model → keep the preference
    assert tiers.resolve_resolution("nope", "720p") == ("720p", None)


def test_lock_and_guard(video_gateway_config):
    sid = "s_" + uuid.uuid4().hex[:6]
    assert ledger.guard_paid_step("s_other", kind="generation", credits="9") is None  # no run: nothing to enforce
    ledger.check_lock("s_other", model_id="anything", resolution="4k")
    run = _run(sid)
    plan = ledger.plan(run)
    assert plan["model_id"] == "wan3.0-video" and plan["resolution"] == "720p"
    ledger.check_lock(sid, model_id="wan3.0-video", resolution="720p")
    with pytest.raises(ledger.LockViolation, match="锁定了分辨率 720p"):
        ledger.check_lock(sid, model_id="wan3.0-video", resolution="1080p")
    with pytest.raises(ledger.LockViolation, match="锁定了模型"):
        ledger.check_lock(sid, model_id="MiniMax-H3", resolution="720p")
    assert run.cap == 9000
    assert "reserved 2700" in ledger.guard_paid_step(sid, kind="generation", credits="2700")
    ledger.guard_paid_step(sid, kind="generation", credits="5400")
    with pytest.raises(ledger.BudgetStop, match="预算上限 9000"):
        ledger.guard_paid_step(sid, kind="compose", credits="1050")
    with pytest.raises(ledger.BudgetStop):
        ledger.guard_paid_step(sid, kind="generation", credits="45")


def test_lock_follows_registry_resolution(video_gateway_config):
    video_gateway_config.video_generation.models[1].resolutions = ["1080p"]
    sid = "s_" + uuid.uuid4().hex[:6]
    plan = ledger.plan(_run(sid))
    assert plan["resolution"] == "1080p" and "改用 1080p" in plan["resolution_note"]
    ledger.check_lock(sid, model_id="wan3.0-video", resolution="1080p")
    with pytest.raises(ledger.LockViolation):
        ledger.check_lock(sid, model_id="wan3.0-video", resolution="720p")


@pytest.mark.parametrize("partner", [False, True])
async def test_hot_trends_only_reserves_video_budget_for_partner_contracts(monkeypatch, partner):
    from billing import media
    from db.base import get_db_session
    from db.models.session import Session
    from trends import service
    from trends.tool import HotTrendsArgs, execute
    from tool.framework.tool import ToolContext
    from unittest.mock import AsyncMock
    from datetime import datetime, timezone

    sid = "s_" + uuid.uuid4().hex[:6]
    ctx = ToolContext(user_id="u_" + uuid.uuid4().hex[:6], workspace_id="w_" + uuid.uuid4().hex[:6], session_id=sid)
    if partner:
        async with get_db_session() as db:
            now = datetime.now(timezone.utc)
            db.add(Session(id=sid, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                           project_id="partner-project", api_key_id="partner-key", status="idle",
                           created_at=now, updated_at=now))
    monkeypatch.setenv("BILLING_MODE", "shadow")
    monkeypatch.setattr(service, "site_status", AsyncMock(return_value="bound"))
    desktop = AsyncMock(return_value={"ok": True, "value": []})
    monkeypatch.setattr(service, "run_page", desktop)
    monkeypatch.setattr(media, "settle_hot_trends", AsyncMock(return_value=None))
    monkeypatch.setattr(service, "day_key", lambda when=None: sid)
    # The run is bound to the caller's workspace and user.
    run = ledger.start(session_id=sid, workspace_id=ctx.workspace_id, user_id=ctx.user_id,
                       template=AutopilotTemplate(credits_cap_per_run="3000", model_tier="low"))
    ledger.guard_paid_step(sid, kind="generation", credits=run.cap)
    result = await execute(HotTrendsArgs(source="douhot"), ctx)
    if partner:
        assert result.metadata["refused"] and f"预算上限 {run.cap}" in result.output
        desktop.assert_not_awaited()
    else:
        desktop.assert_awaited_once()
        assert run.stopped_reason is None and run.reserved == run.cap


async def test_hot_trends_live_collection_uses_gpt_without_reserving_video_credits(monkeypatch):
    from tests.unit.test_hot_trends import DOUHOT_VIDEO
    import trends.service as ts
    from trends.tool import HotTrendsArgs, execute
    from tool.framework.tool import ToolContext

    async def site_status(workspace_id, site_key):
        return "bound"

    calls = []

    async def run_page(*a, **k):
        calls.append(k)
        return {"value": DOUHOT_VIDEO}

    async def settle(**kwargs):
        assert kwargs["session_id"] == sid

    monkeypatch.setattr(ts, "site_status", site_status)
    monkeypatch.setattr(ts, "run_page", run_page)
    monkeypatch.setattr("billing.media.settle_hot_trends", settle)
    fixed = "2026-09-10-" + uuid.uuid4().hex[:6]
    monkeypatch.setattr(ts, "day_key", lambda when=None: fixed)
    ts._locks.clear()
    sid = "s_" + uuid.uuid4().hex[:6]
    run = _run(sid, cap="3000", tier="low")
    ledger.guard_paid_step(sid, kind="generation", credits=run.cap)
    ctx = ToolContext(user_id="u", workspace_id="w_" + uuid.uuid4().hex[:6], session_id=sid, message_id="m", part_id="p")
    r = await execute(HotTrendsArgs(source="douhot"), ctx)
    assert calls and not r.metadata.get("refused"), r.output
    assert run.reserved == run.cap and len(run.reservations) == 1


@pytest.mark.parametrize("partner", [False, True])
async def test_reference_budget_and_reservations_use_the_same_units(video_gateway_config, partner):
    from db.base import get_db_session
    from db.models.session import Session
    from session.session import create_session
    from autopilot.run_tool import AutopilotRunArgs, execute
    from tool.framework.tool import ToolContext

    # A fresh owner: create_session adds a default project, and the shared
    # test database already holds one for "u".
    user = "u_" + uuid.uuid4().hex[:6]
    session = await create_session(user_id=user, title="Autopilot budget")
    if partner:
        async with get_db_session() as db:
            (await db.get(Session, session.id)).api_key_id = "test-key"
    ctx = ToolContext(user_id=user, workspace_id=session.workspace_id, session_id=session.id, message_id="m", part_id="p")
    card = await execute(AutopilotRunArgs(action="tiers"), ctx)
    published = next(row for row in card.metadata["tiers"] if row["tier"] == "medium")
    cap = published["minimum_credits"]
    template = {"credits_cap_per_run": cap}
    result = await execute(AutopilotRunArgs(action="start", template=template), ctx)
    run = ledger.get(session.id)
    assert result.metadata["run"]["cap"] == cap
    assert run.cap == Decimal(cap) * (300 if partner else 1)
    held = await execute(AutopilotRunArgs(action="reserve", kind="generation", credits=cap), ctx)
    assert held.metadata["allowed"] and held.metadata["run"]["reserved"] == cap
    with pytest.raises(ledger.BudgetStop, match=f"预算上限 {cap}"):
        ledger.guard_paid_step(session.id, kind="compose", credits=1)


def test_executor_flags_aborted_runs():
    from cron.executor import was_aborted

    msgs = [SimpleNamespace(role="user", finish=None), SimpleNamespace(role="assistant", finish="tool_calls"),
            SimpleNamespace(role="assistant", finish="aborted")]
    assert was_aborted(msgs) is True
    assert was_aborted([SimpleNamespace(role="assistant", finish="stop")]) is False
    assert was_aborted([]) is False


async def test_cron_tool_defaults_to_shanghai(monkeypatch):
    """Since 7fbdc87f an omitted zone is the person's local time, resolved when
    the job is created: the turn's zone, then the saved one, then Shanghai."""
    from core.device_locale import DeviceLocale
    from tool.builtin import cron_tool
    from tool.builtin.cron_tool import CronToolArgs
    from tool.framework.tool import ToolContext

    args = CronToolArgs(action="add", name="n", schedule="0 9 * * *", task="t")
    assert args.timezone is None
    created = []

    async def allowed(_session_id):
        return None

    async def nothing_saved(_user_id, captured=None):
        return captured or DeviceLocale()

    async def propose(ctx, create):
        created.append(create)
        raise QuestionSuspended("q")

    monkeypatch.setattr("cron.validation.ensure_not_cron_session", allowed)
    monkeypatch.setattr("core.device_locale.for_user", nothing_saved)
    from question.question import QuestionSuspended
    monkeypatch.setattr("cron.confirmation.request_creation", propose)
    for zone in (None, "Asia/Ho_Chi_Minh"):
        with pytest.raises(QuestionSuspended):
            await cron_tool.execute(args, ToolContext(session_id="s", user_id="u", project_id="p", timezone=zone))
    assert [create.schedule.tz for create in created] == ["Asia/Shanghai", "Asia/Ho_Chi_Minh"]


async def test_desktop_publish_strips_duplicate_topics_from_intro(monkeypatch):
    import publish.desktop_service as svc

    captured = {}

    async def fake_precheck(caller, requested_mode=None):
        return svc.Precheck(mode="package", mode_reason="test", account=None, login_ok=False, budget=None)

    monkeypatch.setattr(svc, "precheck", fake_precheck)
    spec = svc.PublishSpec(asset_id="a", title="t", intro="首次装修避坑 #装修 #避坑指南 千万别跟风。 #装修", topics=["装修", "避坑指南"])
    from tool.framework.tool import ToolContext
    ctx = ToolContext(user_id="u", workspace_id="w", session_id="s", message_id="m", part_id="p")
    with pytest.raises(svc.PublishRefusal):
        await svc.publish(svc.Caller(workspace_id="w", user_id="u"), spec, ctx=ctx)
    assert spec.intro == "首次装修避坑 千万别跟风。"
