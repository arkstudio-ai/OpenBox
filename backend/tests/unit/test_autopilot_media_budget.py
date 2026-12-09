"""Marketing-autopilot admission and reservations through the real media tools."""

from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from autopilot import ledger, tiers
from billing.denomination import video_ratio
from billing.gpt_quota import quota_for_workspace
from billing.media import quote_hot_trends, quote_transcription
from billing.service import UsageMeter, lock_balance, now
from cron.executor import execute_cron_job
from cron.service import CronService
from cron.types import CronJobCreate, CronScheduleEvery
from db.base import get_db_session
from db.models.billing import UsageEvent
from db.models.cron import CronRun
from db.models.file_asset import FileAsset
from db.models.message import Message
from db.models.session import Session
from db.models.workspace import Workspace
from tests.unit.test_hot_trends import DOUHOT_VIDEO
from tests.unit.test_v1_routes import client as v1_client, default_config, key_identity, seed_scope  # noqa: F401
from tests.unit.test_video_analyze import FakeOss, FakeSandbox, GOOD_JSON, env  # noqa: F401
from tests.unit.test_video_compose import _user_with_asset
from trends import tool as hot_trends
from video.tools import analyze as video_analyze
from video.tools import production as video_production
from autopilot.run_tool import AutopilotRunArgs, execute as autopilot
from tool.framework.tool import ToolContext
from video.tools.analyze import _complete as complete_analysis
from trends import service as trend_service


def new_run(ctx):
    cap = tiers.minimum_credits_per_video("medium")
    return ledger.start(session_id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                        template={"credits_cap_per_run": str(cap)})


async def test_shot_transcription_reserves_its_quote_and_stops_before_the_next_provider_call(monkeypatch):
    ctx, asset_id = await _user_with_asset()
    ctx.session_id = uuid4().hex
    async with get_db_session() as db:
        (await db.get(FileAsset, asset_id)).meta = {"duration_sec": 61.2, "has_audio": True}
    target = video_production.VideoTranscriptionTarget(
        engine="dashscope", model="fun-asr", api_key="test-only", base_url="https://asr.invalid",
        timeout_seconds=30, poll_interval_seconds=0.25, similarity_threshold=0.9,
    )
    provider = AsyncMock(return_value={"text": "Fixture speech", "duration_ms": 61200})
    monkeypatch.setattr("video.transcription.configured_transcription_target", lambda: target)
    monkeypatch.setattr("video.transcription.provider_transcribe", provider)
    monkeypatch.setattr("core.oss.get_oss", FakeOss)
    monkeypatch.setenv("BILLING_MODE", "shadow")

    run = new_run(ctx)
    price = quote_transcription(target.model, 61.2)
    assert price.minutes_billed == 2
    ledger.guard_paid_step(ctx.session_id, kind="generation", credits=run.cap - price.credits)

    args = video_production.VideoTranscribeArgs(action="submit", asset_id=asset_id, idempotency_key="first")
    result = await video_production.execute_transcribe(args, ctx)
    assert result.metadata["status"] == "completed"
    assert run.reserved == run.cap
    assert (run.reservations[-1].kind, run.reservations[-1].credits) == ("transcription", price.credits)

    duplicate = await video_production.execute_transcribe(args, ctx)
    assert duplicate.metadata["idempotent_reuse"] and len(run.reservations) == 2
    blocked = await video_production.execute_transcribe(args.model_copy(update={"idempotency_key": "second"}), ctx)
    assert blocked.metadata["budget_stop"] and run.stopped_reason

    find = AsyncMock()
    monkeypatch.setattr("video.jobs.find_owned_asset", find)
    refused = await video_production.execute_transcribe(args.model_copy(update={"idempotency_key": "third"}), ctx)
    assert refused.metadata["budget_stop"]
    find.assert_not_awaited()
    provider.assert_awaited_once()


@pytest.mark.parametrize(("action", "transcribe"), [
    ("analyze", None),
    ("analyze", False),
    ("screen_text", None),
])
async def test_stopped_autopilot_refuses_video_analysis_before_sampling_or_upload(action, transcribe, monkeypatch):
    sandbox = FakeSandbox(audio=False)
    ctx = ToolContext(session_id=uuid4().hex, sandbox=sandbox)
    run = new_run(ctx)
    with pytest.raises(ledger.BudgetStop):
        ledger.guard_paid_step(ctx.session_id, kind="generation", credits=run.cap + 1)
    find_source, sample, upload = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(video_analyze, "_resolve_source", find_source)
    monkeypatch.setattr(video_analyze, "_sample", sample)
    monkeypatch.setattr(video_analyze, "_stage", upload)

    result = await video_analyze.execute(video_analyze.VideoAnalyzeArgs(
        action=action, source="https://fixture.douyinvod.com/silent.mp4", transcribe=transcribe,
    ), ctx)
    assert result.metadata == {"status": "failed", "budget_stop": True}
    find_source.assert_not_awaited()
    sample.assert_not_awaited()
    upload.assert_not_awaited()
    assert sandbox.commands == []


async def test_partner_schedule_reserves_and_charges_vision_and_live_hot_lists_without_gpt_quota(env, default_config, monkeypatch):
    user_id, workspace_id = await seed_scope()
    identity = key_identity(user_id, workspace_id)
    async with v1_client(identity) as http:
        created = await http.post("/sessions", json={"title": "Scheduled marketing"})
        assert created.status_code == 201, created.text
    async with get_db_session() as db:
        source = await db.scalar(select(Session).where(Session.api_key_id == identity["api_key_id"]))
        (await db.get(Workspace, workspace_id)).kind = "team"
        (await lock_balance(db, workspace_id)).balance = Decimal("10000")
        assert (await quota_for_workspace(db, workspace_id, now())).limit == 0
    from cron import executor
    from sandbox import sandbox_manager
    from agent.model import llm

    ratio = video_ratio()
    scheduler = CronService()
    created_job = await scheduler.add(user_id, CronJobCreate(
        project_id=source.project_id, session_id=source.id, name="Scheduled marketing",
        schedule=CronScheduleEvery(every_ms=1800000), task_prompt="Analyse selected clips.",
        template={"credits_cap_per_run": str(30 * ratio)},
    ), workspace_id=workspace_id)
    job = await scheduler.get_job(created_job["id"], user_id, workspace_id=workspace_id)

    # Restore the real vision meter and request handling; only the provider is doubled.
    monkeypatch.setattr(video_analyze, "_complete", complete_analysis)
    monkeypatch.setenv("BILLING_MODE", "enforce")
    # The vision report is read through agent.model.llm.complete, which streams.
    vision_calls = []

    async def vision(model_id, system, messages, tools, **kwargs):
        vision_calls.append(model_id)
        yield {"type": "text_delta", "text": GOOD_JSON}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 600}}

    desktop = AsyncMock(return_value={"value": DOUHOT_VIDEO})
    monkeypatch.setattr(llm, "_stream_litellm_direct", vision)
    monkeypatch.setattr(trend_service, "run_page", desktop)
    monkeypatch.setattr(trend_service, "site_status", AsyncMock(return_value="bound"))
    monkeypatch.setattr(trend_service, "day_key", lambda when=None: job["id"])
    monkeypatch.setattr("session.browser_pref.get_browser_mode", AsyncMock(return_value="local"))
    monkeypatch.setattr(executor, "_get_session_summary", AsyncMock(return_value=""))
    monkeypatch.setattr("cron.runlog.append_run_log", AsyncMock())
    monkeypatch.setattr(sandbox_manager, "release", AsyncMock())

    async def run_tools(session_id, scheduled_user_id, scheduled_job, locale):
        from billing.meter import VIDEO

        async with get_db_session() as db:
            temporary = await db.get(Session, session_id)
            assert temporary.parent_id == source.id and temporary.kind == "cron" and not temporary.api_key_id
            cron_run = await db.scalar(select(CronRun).where(CronRun.temp_session_id == session_id))
            assert cron_run.job_id == scheduled_job["id"] and scheduled_user_id == user_id
            message_id = await db.scalar(select(Message.id).where(Message.session_id == session_id, Message.role == "user"))
            assert message_id
        meter = await UsageMeter.start(model_id="openai/qwen3.8-max", session_id=session_id, user_id=user_id, kind="chat")
        assert meter.meter == VIDEO and meter.partner is None
        await meter.finish({"input": 1000, "output": 600})

        ctx = ToolContext(user_id=user_id, workspace_id=workspace_id, session_id=session_id,
                          sandbox=FakeSandbox(audio=False), model_id="openai/qwen3.8-max")
        started = await autopilot(AutopilotRunArgs(action="start", template={"credits_cap_per_run": "30"}), ctx)
        run = ledger.get(session_id)
        assert started.metadata["run"]["cap"] == "30" and run.cap == 30 * ratio
        visual_hold = Decimal("0.10") * ratio
        trend_quote = quote_hot_trends("douhot").credits
        ledger.guard_paid_step(session_id, kind="generation", credits=run.cap - visual_hold - trend_quote * ratio)

        analysis = await video_analyze.execute(video_analyze.VideoAnalyzeArgs(
            source="https://fixture.douyinvod.com/silent.mp4", transcribe=False,
        ), ctx)
        assert analysis.metadata["status"] == "completed", analysis.output
        trends = await hot_trends.execute(hot_trends.HotTrendsArgs(source="douhot"), ctx)
        assert not trends.metadata.get("refused"), trends.output
        assert Decimal(trends.metadata["credits"]) == trend_quote
        assert run.reserved == run.cap
        assert [(hold.kind, hold.credits) for hold in run.reservations[-2:]] == [
            ("analysis", visual_hold), ("hot_trends", trend_quote * ratio),
        ]
        async with get_db_session() as db:
            events = (await db.scalars(select(UsageEvent).where(UsageEvent.session_id == session_id))).all()
            assert {event.kind for event in events} == {"chat", "video_analyze", "hot_trends"}
            assert all(event.meter == VIDEO and event.status == "charged" for event in events)
            spent = next(event.credits for event in events if event.kind == "video_analyze")
            assert Decimal(analysis.metadata["credits"]) == (spent / ratio).normalize()

        over_cap = await hot_trends.execute(hot_trends.HotTrendsArgs(source="douhot", category="美食"), ctx)
        assert over_cap.metadata["refused"] and "预算上限" in over_cap.output and run.stopped_reason
        refused_link = await hot_trends.execute(hot_trends.HotTrendsArgs(action="resolve", video="7681818700668891647"), ctx)
        assert refused_link.metadata["budget_stop"]
        return "NO_REPLY"

    monkeypatch.setattr(executor, "_run_agent_loop", run_tools)
    result = await execute_cron_job(job)
    assert result["status"] == "ok", result
    assert vision_calls == ["openai/qwen3.8-max"]
    desktop.assert_awaited_once()


async def test_partner_template_reports_the_public_budget_ceiling(default_config):
    user_id, workspace_id = await seed_scope()
    identity = key_identity(user_id, workspace_id)
    async with v1_client(identity) as http:
        assert (await http.post("/sessions", json={})).status_code == 201
    async with get_db_session() as db:
        session = await db.scalar(select(Session).where(Session.api_key_id == identity["api_key_id"]))
    ctx = ToolContext(session_id=session.id, user_id=user_id, workspace_id=workspace_id)
    ceiling = Decimal("600000") / video_ratio()

    accepted = await autopilot(AutopilotRunArgs(action="validate_template",
                                               template={"credits_cap_per_run": str(ceiling)}), ctx)
    assert accepted.metadata["valid"]
    result = await autopilot(AutopilotRunArgs(action="start",
                                             template={"credits_cap_per_run": str(ceiling + 1)}), ctx)
    assert result.metadata == {"valid": False}
    assert f"cannot exceed {ceiling} credits per run" in result.output
    assert "600000" not in result.output
