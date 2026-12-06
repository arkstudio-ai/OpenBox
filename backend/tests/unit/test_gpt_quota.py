from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from api.billing import router
from auth.middleware import get_current_user
from billing.gpt_quota import GPTQuotaExceeded
from billing.plans import plan_catalog
from billing.service import UsageMeter, now
from db.base import get_db_session
from db.models.billing import CreditLedger, UsageEvent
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


async def test_crossing_quota_finishes_the_turn_and_its_durable_child(loop_harness, monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock

    from agent import llm
    from agent.agent import AgentDef
    from core.config import ModelConfig, PRODUCT_CHAT_MODEL, ProviderConfig, get_config
    from db.models.billing import BillingSubscription
    from db.models.message import Message
    from db.models.part import Part
    from db.models.subagent import SubagentActivation
    from session.session import create_user_message
    from tool.task import task_tool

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

    await create_user_message("s1", "Start a new turn.", user_id="u1")
    blocked = await loop_harness.loop.run_loop("s1", user_id="u1")
    assert blocked and blocked.finish == "error"
    assert blocked.error["code"] == "GPT_QUOTA_EXHAUSTED"
    assert blocked.error["reset_at"] == boundary.isoformat()
    assert requests == ["s1", activation.child_session_id, "s1"]
