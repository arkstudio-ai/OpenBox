"""The denomination changes video units while retaining CNY economics."""
from copy import deepcopy
from decimal import Decimal

import pytest

from billing import footage, media, pricing
from billing.meter import VIDEO, meter_for_usage


@pytest.fixture
def cny_rates():
    rates = deepcopy(pricing.bundled_catalogue())
    rates["credits_per_cny"] = "1"
    return rates


def voice_quote(rates, monkeypatch):
    from billing import media
    monkeypatch.setattr(media, "catalogue", lambda: rates)
    return media.quote_voice_call("qwen3.8-omni-flash-realtime", {
        "total_yuan": "0.005", "tokens": {"input_text": 250, "output_audio": 100},
    }, 30)


def language_quote(kind, rates):
    model = "qwen-audio-3.1-tts-flash" if kind == "voice_synthesis" else "gpt-6.2-sol"
    return pricing.quote(model, {"input": 1000, "output": 100}, rates=rates, meter=meter_for_usage(kind))


@pytest.mark.parametrize(("kind", "rate_quote"), [
    ("video_generate", lambda r, _: media.quote_generation("wan3.0-video", "1080p", 5, rates=r)),
    ("video_compose", lambda r, _: media.quote_compose(1280, 720, 61, rates=r)),
    ("video_compose", lambda r, _: footage.quote_compose(61, rates=r)),
    ("image_gen", lambda r, _: media.quote_image("unlisted-model", 2, rates=r)),
    ("video_transcribe", lambda r, _: media.quote_transcription("fun-asr", 61, rates=r)),
    ("footage_analyze", lambda r, _: footage.quote_analysis(61, rates=r)),
    ("voice_call", voice_quote),
    ("hot_trends", lambda r, _: media.quote_hot_trends("douhot", rates=r)),
    *((kind, lambda r, _, kind=kind: language_quote(kind, r)) for kind in (
        "asset_description", "example_card", "voice_synthesis", "video_analyze", "narration_script",
        "title", "suggestions", "compaction", "compaction_chunk", "bash_judge", "cron_summary",
    )),
])
def test_each_usage_kind_preserves_the_original_quote(kind, rate_quote, cny_rates, monkeypatch):
    initial = rate_quote(cny_rates, monkeypatch)
    after = rate_quote(pricing.bundled_catalogue(), monkeypatch)
    assert initial.credits is not None and initial.credits > 0
    ratio = Decimal(300) if meter_for_usage(kind) == VIDEO else Decimal(1)
    assert after.credits / ratio == initial.credits
    assert after.cost == initial.cost


async def test_margin_is_identical_with_the_same_usage_in_both_denominations():
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4

    from billing.pricing_admin import _usage_by_key
    from db.base import get_db_session
    from db.models.billing import UsageEvent

    instant = datetime.now(timezone.utc)
    key = uuid4().hex
    row = UsageEvent(id=key, idempotency_key=key, workspace_id="margin-test", user_id="user", session_id="session",
        session_title="Margin", model_id="ims-compose-720p", kind="video_compose", tokens={}, total_tokens=0,
        credits=Decimal("0.135"), cost_credits=Decimal("0.09"), status="charged", pricing={}, created_at=instant)
    async with get_db_session() as db:
        db.add(row)
        await db.flush()
        before = await _usage_by_key(db, instant - timedelta(microseconds=1))
        assert before["ims-compose:720p"]["credits"] - before["ims-compose:720p"]["cost_credits"] == Decimal("0.045")
        row.credits *= 300
        row.credits_per_cny = 300
        await db.flush()
        assert await _usage_by_key(db, instant - timedelta(microseconds=1)) == before


async def test_partner_tool_replays_use_the_recorded_credit_denomination():
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from uuid import uuid4

    from db.base import get_db_session
    from db.models.billing import UsageEvent
    from db.models.session import Session
    from session.session import create_session
    from tests.unit.test_admin_resellers import account
    from tool.framework.tool import ToolContext
    from video.tools.production import _tool_transcription_lines

    user = await account()
    partner = await create_session(user_id=user["id"])
    consumer = await create_session(user_id=user["id"])
    async with get_db_session() as db:
        (await db.get(Session, partner.id)).api_key_id = "fixture-key"

    for ratio in (1, 300):
        job_id = uuid4().hex
        credits = Decimal("0.04") * ratio
        job = SimpleNamespace(id=job_id, status="completed", result_data={"credits": str(credits)},
                              error=None, request_data={})
        async with get_db_session() as db:
            db.add(UsageEvent(id=uuid4().hex, idempotency_key=f"transcribe:{job_id}", workspace_id=partner.workspace_id,
                user_id=user["id"], session_id=partner.id, session_title="Recorded transcription", model_id="fun-asr",
                kind="video_transcribe", credits=credits, credits_per_cny=ratio, tokens={}, total_tokens=0,
                status="shadow", pricing={}, created_at=datetime.now(timezone.utc)))
        assert "credits=0.04" in await _tool_transcription_lines(job, ToolContext(session_id=partner.id))
        assert f"credits={credits}" in await _tool_transcription_lines(job, ToolContext(session_id=consumer.id))


async def test_partner_autopilot_reserves_internal_credits_but_displays_cny(video_gateway_config):
    from autopilot import ledger
    from db.base import get_db_session
    from db.models.session import Session
    from session.session import create_session
    from tests.unit.test_admin_resellers import account
    from autopilot.run_tool import AutopilotRunArgs, execute
    from tool.framework.tool import ToolContext

    user = await account()
    partner = await create_session(user_id=user["id"])
    async with get_db_session() as db:
        (await db.get(Session, partner.id)).api_key_id = "fixture-key"
    ctx = ToolContext(session_id=partner.id, user_id=user["id"], workspace_id=partner.workspace_id)
    started = await execute(AutopilotRunArgs(action="start", template={"credits_cap_per_run": "60"}), ctx)
    assert Decimal(started.metadata["run"]["cap"]) == 60
    reserved = await execute(AutopilotRunArgs(action="reserve", kind="generation", credits="2.5"), ctx)
    assert Decimal(reserved.metadata["run"]["remaining"]) == Decimal("57.5")
    assert ledger.get(partner.id).reserved == 750
    stopped = await execute(AutopilotRunArgs(action="reserve", kind="compose", credits="58"), ctx)
    assert stopped.metadata["allowed"] is False
    assert "预算上限 60 积分" in stopped.output


async def test_v1_credit_cap_and_usage_bytes_preserve_legacy_values(monkeypatch):
    import json
    from datetime import datetime, timezone
    from uuid import uuid4

    from api.v1.account import usage_row
    from billing.credit_cap import CreditCapExceeded, guard, set_cap, spent_breakdown
    from db.base import get_db_session
    from db.models.billing import UsageEvent
    from db.repository.user_repo import PgUserRepo
    from session.session import create_session

    user = await PgUserRepo().create(id=uuid4().hex, username=uuid4().hex, password_hash="unused")
    session = await create_session(user_id=user["id"], title="External", model="gpt-6.2-sol")
    cap = Decimal(10)
    await set_cap(session.id, cap)
    instant = datetime.now(timezone.utc)
    key = uuid4().hex
    row = UsageEvent(id=key, idempotency_key=key, workspace_id=session.workspace_id,
        user_id=user["id"], session_id=session.id, session_title="External", model_id="video-gen:wan3.0-video:720p",
        kind="video_generate", tokens={"seconds_billed": 5, "resolution": "720p"},
        total_tokens=0, credits=Decimal("6"), status="charged", created_at=instant,
        pricing={"per_second": "1.20", "partner": {"quality": "medium", "base_price": "1.20", "multiplier": "1"}})
    async with get_db_session() as db:
        db.add(row)
        await db.flush()
        before = json.dumps(usage_row(row, None))
        assert await spent_breakdown(session.id, instant.replace(tzinfo=None), db=db) == (Decimal(6), Decimal(0))
        row.credits *= 300
        row.credits_per_cny = 300
        await db.flush()
        assert await spent_breakdown(session.id, instant.replace(tzinfo=None), db=db) == (Decimal(6), Decimal(0))
        assert json.dumps(usage_row(row, None)) == before
    await guard(session.id, step="compose", credits=Decimal(4 * 300))
    with pytest.raises(CreditCapExceeded) as failure:
        await guard(session.id, step="compose", credits=Decimal(5 * 300))
    assert (failure.value.cap, failure.value.spent, failure.value.expected) == (cap, Decimal(6), Decimal(5))


async def test_v1_plan_estimate_has_identical_bytes_with_an_old_or_new_snapshot(monkeypatch):
    import json
    from types import SimpleNamespace

    from billing import plan_quote

    plan = {"total": "12.45", "items": [{"kind": "generation", "credits": "12.45", "per_second": "2.49"}]}
    row = SimpleNamespace(id="session", api_key_id="key", workspace_id="workspace", plan_quote=plan)
    async def session_row(_):
        return row
    async def balance(_, *, legacy_partner_weekly):
        assert legacy_partner_weekly
        return Decimal(3600)
    monkeypatch.setattr(plan_quote, "_session_row", session_row)
    monkeypatch.setattr(plan_quote, "_balance", balance)
    monkeypatch.setenv("BILLING_MODE", "enforce")

    original = await plan_quote.view(row)
    assert original["total"] == "12.45" and original["shortfall"] == "0.45"
    row.plan_quote = {"total": "3735", "credits_per_cny": "300",
                      "items": [{"kind": "generation", "credits": "3735", "per_second": "2.49"}]}
    assert json.dumps(await plan_quote.view(row)) == json.dumps(original)


def test_pre_conversion_job_holds_have_the_same_purchasing_power():
    from types import SimpleNamespace

    old = SimpleNamespace(request_data={"balance_hold": "6", "billing_quote": {"credits": "6", "snapshot": {}}})
    new = SimpleNamespace(request_data={"balance_hold": "1800", "billing_quote": {
        "credits": "1800", "snapshot": {"credits_per_cny": "300"},
    }})
    assert media.job_hold(old) == media.job_hold(new) == Decimal(1800)
