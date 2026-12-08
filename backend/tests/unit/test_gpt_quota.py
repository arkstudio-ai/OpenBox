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
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_run_fencing_api import loop_harness  # noqa: F401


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
        assert not {"model_id", "tokens", "total_tokens"} & usage["items"][0].keys()
        summary = (await http.get("/api/billing/summary")).json()
        assert Decimal(summary["total_credits"]) == 0
        assert summary["total_tokens"] == 0


async def test_legacy_plan_snapshot_gets_the_current_weekly_allowance(account):
    from billing.gpt_quota import quotas_for_workspaces
    from db.models.billing import BillingSubscription

    _, session = account
    at = now()
    plan = plan_catalog().plan("pro").model_dump(mode="json", exclude={"gpt_weekly_allowance"})
    async with get_db_session() as db:
        term = BillingSubscription(workspace_id=session.workspace_id, plan_id="pro", cycle="monthly",
                                   plan=plan, starts_at=at - timedelta(days=3), ends_at=at + timedelta(days=25))
        db.add(term)
        await db.flush()
        quotas = await quotas_for_workspaces(db, [session.workspace_id, "absent-fixture"], at)
        assert quotas[session.workspace_id].limit == plan_catalog().plan("pro").gpt_weekly_allowance
        assert quotas[session.workspace_id].public()["reset_at"] > at
        assert quotas["absent-fixture"].public()["used_percent"] == 100
        term.plan = {**plan, "gpt_weekly_allowance": "0"}
        await db.flush()
        quotas = await quotas_for_workspaces(db, [session.workspace_id], at)
        assert quotas[session.workspace_id].limit == 0


async def test_plan_catalog_offers_monthly_purchase_to_supported_clients(account):
    user, _ = account
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": user["id"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        path = "/api/billing/plans"
        old = await http.get(path, headers={"X-Client-Type": "mobile"})
        assert old.status_code == 426 and old.json()["detail"]["code"] == "BILLING_CLIENT_UPGRADE_REQUIRED"
        web = await http.get(path)
        current = await http.get(path, headers={"X-Client-Type": "mobile", "X-Billing-Plans": "monthly-only"})
        assert current.status_code == 200 and current.json() == web.json()
        for row in web.json()["plans"]:
            assert set(row["prices_fen"]) == {"monthly"}
        free = next(row for row in web.json()["plans"] if row["id"] == "free")
        assert Decimal(free["signup_gift_credits"]) == plan_catalog().plan("free").signup_video_credits
        assert Decimal(free["completion_video_credits"]) == plan_catalog().plan("free").completion_video_credits


async def test_assistant_reports_video_spend_in_current_units_and_gpt_percent_only(account):
    from assistant.service import ensure_main_session
    from assistant.tools.status import credits
    from core.identifier import ascending

    user, session = account
    instant = now()
    assistant = await ensure_main_session(user_id=user["id"], workspace_id=session.workspace_id)
    async with get_db_session() as db:
        for meter, amount, ratio, tokens in (
            ("video", "1", 1, 0), ("video", "300", 300, 0), ("gpt", "0.00016", 1, 1000),
        ):
            event_id = ascending("usage")
            db.add(UsageEvent(id=event_id, idempotency_key=event_id, workspace_id=session.workspace_id,
                              user_id=user["id"], session_id=assistant.id, session_title="fixture",
                              model_id="fixture", kind="chat" if meter == "gpt" else "video_compose",
                              meter=meter, credits=Decimal(amount), credits_per_cny=ratio,
                              total_tokens=tokens, tokens={}, status="charged", pricing={}, created_at=instant))
    result = await credits(user_id=user["id"], workspace_id=session.workspace_id, main_id=assistant.id)
    assert Decimal(result["this_month"]["my_charged_credits"]) == 600
    assert result["gpt_quota"] == {"used_percent": 50, "reset_at": None}
    assert "my_tokens" not in result["this_month"] and "0.00016" not in str(result)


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
async def test_crossing_quota_finishes_the_turn_and_its_durable_child(loop_harness, monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from agent.model import llm
    from agent.agent import AgentDef
    from core.config import ModelConfig, PRODUCT_CHAT_MODEL, ProviderConfig, get_config
    from db.models.billing import BillingSubscription
    from db.models.message import Message
    from db.models.part import Part
    from db.models.subagent import SubagentActivation
    from session.session import create_user_message
    from tool.builtin.task import task_tool

    monkeypatch.setattr("agent.agent.get_agent", lambda _: AgentDef(
        name="explore", mode="subagent", description="Test delegation"))
    boundary = datetime(2027, 1, 3, 16, tzinfo=timezone.utc)
    monkeypatch.setattr("billing.service.now", lambda: boundary - timedelta(seconds=1))
    monkeypatch.setenv("BILLING_MODE", "enforce")
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    get_config().models = [ModelConfig(id=PRODUCT_CHAT_MODEL)]
    get_config().provider["openai"] = ProviderConfig(api_key="fixture", base_url="https://fixture.invalid/v1")
    plan = plan_catalog().plan("pro").model_copy(update={"gpt_weekly_allowance": Decimal("0.00001")})
    async with get_db_session() as db:
        db.add(BillingSubscription(workspace_id="w1", plan_id="pro", cycle="monthly", plan=plan.model_dump(mode="json"),
            starts_at=boundary - timedelta(days=20), ends_at=boundary + timedelta(days=10)))

    loop_harness.tools["task"] = task_tool
    requests = []

    async def provider(model_id, system, messages, tools, *, trace_ctx, **kwargs):
        requests.append(trace_ctx.session_id)
        if requests == ["s1"]:
            yield {"type": "tool_call", "tool": "task", "call_id": "child-after-quota", "invalid": False,
                   "args": {"description": "Read a synthetic fixture", "prompt": "Return fixture text.",
                            "subagent_type": "explore"}}
            reason = "tool_calls"
        else:
            yield {"type": "text_delta", "text": "Fixture reply."}
            reason = "stop"
        yield {"type": "finish", "reason": reason, "usage": {"input": 1_000, "output": 100}}

    monkeypatch.setattr(llm, "_stream_litellm_direct", provider)
    first = await create_user_message("s1", "Check the fixture with a child.", user_id="u1")
    reply = await loop_harness.loop.run_loop("s1", user_id="u1")
    assert reply and not reply.error, reply
    async with get_db_session() as db:
        activation = await db.scalar(select(SubagentActivation).where(SubagentActivation.parent_session_id == "s1"))
        parts = (await db.scalars(select(Part).where(Part.type == "tool"))).all()
        assert activation and activation.state == "completed", (requests, [part.data for part in parts])
        assert requests == ["s1", activation.child_session_id, "s1"]
        assert (await db.get(Message, first.id)).gpt_quota_admitted_at is not None
        charges = (await db.scalars(select(UsageEvent).where(UsageEvent.kind == "chat"))).all()
        assert len(charges) == 3 and all(charge.status == "charged" and charge.credits > 0 for charge in charges)

    second = await create_user_message("s1", "Start a new turn.", user_id="u1")
    await loop_harness.loop.run_loop("s1", user_id="u1")
    async with get_db_session() as db:
        blocked = await db.scalar(select(Message).where(Message.parent_id == second.id, Message.role == "assistant"))
    assert blocked and blocked.finish == "error", blocked
    assert blocked.error["code"] == "GPT_QUOTA_EXHAUSTED"
    assert blocked.error["reset_at"] == boundary.isoformat()
    assert requests == ["s1", activation.child_session_id, "s1"]
