from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from api.billing import router
from auth.middleware import get_current_user
from billing.gpt_quota import GPTQuotaExceeded, quota_for_workspace
from billing.plans import plan_catalog
from billing.service import UsageMeter, now
from db.base import get_db_session
from db.models.billing import BillingSubscription, CreditLedger, UsageEvent
from db.models.workspace import Workspace
from db.repository.user_repo import PgUserRepo
from session.session import create_session


@pytest.fixture
async def account(tmp_path, monkeypatch):
    catalog = plan_catalog().model_copy(deep=True)
    catalog.plan("free").gpt_lifetime_allowance = Decimal("0.00032")
    # The test writes a mounted catalog rather than changing product defaults.
    path = tmp_path / "plans.json"
    path.write_text(catalog.model_dump_json())
    monkeypatch.setenv("BILLING_PLANS_FILE", str(path))
    monkeypatch.setenv("BILLING_MODE", "enforce")
    user = await PgUserRepo().create(id=uuid4().hex, username=uuid4().hex, password_hash="unused")
    session = await create_session(user_id=user["id"], title="Quota", model="gpt-5.6-luna")
    return user, session


async def test_lifetime_quota_does_not_reset_and_only_percentage_is_public(account, monkeypatch):
    user, session = account
    args = {"model_id": session.model, "session_id": session.id}
    meter = await UsageMeter.start(**args)
    await meter.finish({"input": 1000, "output": 100})
    instant = now() + timedelta(days=14)
    monkeypatch.setattr("billing.service.now", lambda: instant)
    with pytest.raises(GPTQuotaExceeded) as failure:
        await UsageMeter.start(**args)
    assert failure.value.reset_at is None

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": user["id"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        balance = (await http.get("/api/billing/balance")).json()
        assert balance["gpt_quota"] == {"used_percent": 100, "reset_at": None}
        assert "0.00032" not in str(balance)
        plans = (await http.get("/api/billing/plans")).json()
        assert all(not any(key.startswith("gpt_") for key in plan) for plan in plans["plans"])
        usage = (await http.get("/api/billing/usage")).json()
        assert usage["items"][0]["credits"] is None
        summary = (await http.get("/api/billing/summary")).json()
        assert Decimal(summary["total_credits"]) == 0


async def test_no_entitlement_denies_new_calls_only_in_enforce_mode(account, monkeypatch):
    _, session = account
    async with get_db_session() as db:
        workspace = await db.get(Workspace, session.workspace_id)
        workspace.kind = "team"
    args = {"model_id": session.model, "session_id": session.id}
    with pytest.raises(GPTQuotaExceeded) as failure:
        await UsageMeter.start(**args)
    assert failure.value.reset_at is None
    monkeypatch.setenv("BILLING_MODE", "shadow")
    meter = await UsageMeter.start(**args)
    await meter.finish({"input": 1000, "output": 100})
    async with get_db_session() as db:
        event = await db.get(UsageEvent, meter.event_id)
        assert event.meter == "gpt" and event.status == "shadow"
        assert await db.scalar(select(CreditLedger.id).where(CreditLedger.workspace_id == session.workspace_id)) is None


@pytest.mark.parametrize("snapshot", ["legacy", "legacy_zero_default", "explicit_zero"])
async def test_existing_paid_term_uses_effective_gpt_quota(account, snapshot):
    _, session = account
    plan = {"id": "pro", "prices_fen": {"monthly": 49900, "yearly": 598800},
            "credit_period": "monthly", "credits": "280"}
    if snapshot == "legacy_zero_default":
        plan["gpt_weekly_allowance"] = "0"
    elif snapshot == "explicit_zero":
        plan = {**plan_catalog().plan("pro").model_dump(mode="json"), "gpt_weekly_allowance": "0"}
    moment = now()
    async with get_db_session() as db:
        term = BillingSubscription(workspace_id=session.workspace_id, plan_id="pro", cycle="yearly",
            plan=plan, starts_at=moment - timedelta(days=2), ends_at=moment + timedelta(days=300))
        db.add(term)
        await db.flush()
        term_id = term.id
    args = {"model_id": session.model, "session_id": session.id}
    if snapshot == "explicit_zero":
        with pytest.raises(GPTQuotaExceeded):
            await UsageMeter.start(**args)
    else:
        meter = await UsageMeter.start(**args)
        await meter.finish({"input": 1000, "output": 100})
        async with get_db_session() as db:
            quota = await quota_for_workspace(db, session.workspace_id, moment)
            assert quota.limit == plan_catalog().plan("pro").gpt_weekly_allowance
            assert quota.reset_at is not None
    async with get_db_session() as db:
        term = await db.get(BillingSubscription, term_id)
        assert term.plan == plan and term.cycle == "yearly"
