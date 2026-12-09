"""Creative team workspaces are metered at normal prices, never refused and never debited."""
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from api.admin_billing import router as admin_router
from api.billing import router as billing_router
from auth.middleware import get_current_user
from billing.gpt_quota import GPTQuotaExceeded
from billing.media import MediaQuote, admit_voice_call, hold_for_submit, precheck_compose, settle
from billing.plans import plan_catalog
from billing.service import BillingError, UsageMeter, precheck_balance
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.billing import CreativeTeamWorkspace, CreditBalance, CreditLedger, UsageEvent
from db.repository.user_repo import PgUserRepo
from session.session import create_session


@pytest.fixture
async def estate(tmp_path, monkeypatch):
    catalog = plan_catalog().model_copy(deep=True)
    catalog.plan("free").gpt_lifetime_allowance = Decimal("0.00032")
    path = tmp_path / "plans.json"
    path.write_text(catalog.model_dump_json())
    monkeypatch.setenv("BILLING_PLANS_FILE", str(path))
    monkeypatch.setenv("BILLING_MODE", "enforce")
    repo = PgUserRepo()
    admin = await repo.create(id=uuid4().hex, username=uuid4().hex, password_hash="unused", role="admin")
    owner = await repo.create(id=uuid4().hex, username=uuid4().hex, password_hash="unused")
    session = await create_session(user_id=owner["id"], title="Creative", model="gpt-5.6-luna")
    app = FastAPI()
    app.include_router(admin_router)
    app.include_router(billing_router)
    actor = {"user_id": admin["id"], "role": "admin"}
    app.dependency_overrides[get_current_user] = lambda: actor
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client, session, admin, owner, actor


async def set_team(client, workspace_id, enabled, **extra):
    payload = {"request_key": uuid4().hex, "reason": "Creative team member", "enabled": enabled, **extra}
    response = await client.put(f"/api/admin/billing/workspaces/{workspace_id}/creative-team", json=payload)
    return response, payload


async def exhaust_gpt(session):
    meter = await UsageMeter.start(model_id=session.model, session_id=session.id)
    await meter.finish({"input": 1000, "output": 100})
    with pytest.raises(GPTQuotaExceeded):
        await UsageMeter.start(model_id=session.model, session_id=session.id)


async def test_admin_grant_is_audited_idempotent_and_reversible(estate):
    client, session, admin, owner, actor = estate
    wid = session.workspace_id
    first, payload = await set_team(client, wid, True)
    assert first.status_code == 200, first.text
    assert first.json()["creative_team"] is True and not first.json()["replayed"]
    replay = await client.put(f"/api/admin/billing/workspaces/{wid}/creative-team", json=payload)
    assert replay.json()["replayed"] and replay.json()["operation_id"] == first.json()["operation_id"]
    async with get_db_session() as db:
        row = await db.get(CreativeTeamWorkspace, wid)
        assert row.granted_by == admin["id"]
        audit = await db.get(AuditLog, first.json()["operation_id"])
        assert audit.action == "admin.set_creative_team" and audit.details["before"]["creative_team"] is False
        assert await db.scalar(select(func.count()).select_from(CreditLedger).where(CreditLedger.workspace_id == wid)) == 0
    detail = (await client.get(f"/api/admin/billing/workspaces/{wid}")).json()
    assert detail["creative_team"] is True
    assert detail["operations"][0]["action"] == "set_creative_team" and detail["operations"][0]["creative_team"] is True
    listed = (await client.get("/api/admin/billing/subscriptions", params={"q": owner["username"]})).json()
    assert [item["creative_team"] for item in listed["items"]] == [True]

    again, _ = await set_team(client, wid, True)
    assert again.status_code == 200
    off, _ = await set_team(client, wid, False)
    assert off.json()["creative_team"] is False
    async with get_db_session() as db:
        assert await db.get(CreativeTeamWorkspace, wid) is None
    assert (await client.get(f"/api/admin/billing/workspaces/{wid}")).json()["creative_team"] is False


@pytest.mark.parametrize("payload", [{"enabled": "yes"}, {"enabled": 1}, {}, {"enabled": True, "credits": "5"}])
async def test_malformed_grant_is_rejected(estate, payload):
    client, session, *_ = estate
    response = await client.put(f"/api/admin/billing/workspaces/{session.workspace_id}/creative-team",
                                json={"request_key": uuid4().hex, "reason": "x", **payload})
    assert response.status_code == 422
    async with get_db_session() as db:
        assert await db.get(CreativeTeamWorkspace, session.workspace_id) is None


async def test_only_a_current_administrator_can_grant(estate):
    client, session, admin, owner, actor = estate
    actor["role"] = "user"
    response, _ = await set_team(client, session.workspace_id, True)
    assert response.status_code == 403
    # A token minted before a demotion still says admin; the write checks the stored role.
    actor.update(user_id=owner["id"], role="admin")
    response, _ = await set_team(client, session.workspace_id, True)
    assert response.status_code == 403
    async with get_db_session() as db:
        assert await db.get(CreativeTeamWorkspace, session.workspace_id) is None


async def test_gpt_quota_never_refuses_a_creative_team_and_returns_on_removal(estate):
    client, session, admin, owner, actor = estate
    wid = session.workspace_id
    await exhaust_gpt(session)
    assert (await set_team(client, wid, True))[0].status_code == 200

    meter = await UsageMeter.start(model_id=session.model, session_id=session.id)
    assert await meter.finish({"input": 1000, "output": 100}) is not None
    actor.update(user_id=owner["id"], role="user")
    balance = (await client.get("/api/billing/balance")).json()
    assert balance["unlimited"] is True
    assert balance["gpt_quota"] == {"used_percent": 0, "reset_at": None, "unlimited": True}
    async with get_db_session() as db:
        events = (await db.scalars(select(UsageEvent).where(UsageEvent.workspace_id == wid))).all()
        assert [event.status for event in events] == ["charged", "charged"]

    actor.update(user_id=admin["id"], role="admin")
    assert (await set_team(client, wid, False))[0].status_code == 200
    with pytest.raises(GPTQuotaExceeded):
        await UsageMeter.start(model_id=session.model, session_id=session.id)
    actor.update(user_id=owner["id"], role="user")
    balance = (await client.get("/api/billing/balance")).json()
    assert balance["unlimited"] is False and balance["gpt_quota"]["used_percent"] == 100


async def test_video_credits_are_recorded_but_not_debited(estate):
    client, session, *_ = estate
    wid = session.workspace_id
    price = MediaQuote(model_id="fixture-video", tier="768p", minutes_billed=1, credits=Decimal("7.5"),
                       snapshot={"credits_per_cny": "1"})

    async def gates():
        await precheck_balance(wid)
        await precheck_compose(session.id)
        async with hold_for_submit(session.id, credits=Decimal("900000"), step="fixture"):
            pass

        async def open_call(db):
            return uuid4().hex
        _, credit = await admit_voice_call(wid, user_id=session.user_id, session_id=session.id, model="m",
                                           open_call=open_call)
        return credit.limit

    with pytest.raises(BillingError) as refused:
        await gates()
    assert refused.value.code == "INSUFFICIENT_CREDITS"
    with pytest.raises(BillingError):
        await UsageMeter.start(model_id=session.model, session_id=session.id, kind="asset_description")

    assert (await set_team(client, wid, True))[0].status_code == 200
    assert await gates() is None
    meter = await UsageMeter.start(model_id=session.model, session_id=session.id, kind="asset_description")
    assert await meter.finish({"input": 1000, "output": 100}) is not None
    charged = await settle(key=f"fixture:{uuid4().hex}", workspace_id=wid, user_id=session.user_id,
                           session_id=session.id, price=price, kind="video_generate", quantity_known=True,
                           tokens={}, default_title="fixture")
    assert charged is not None and charged > 0
    async with get_db_session() as db:
        events = (await db.scalars(select(UsageEvent).where(UsageEvent.workspace_id == wid))).all()
        assert sorted((event.kind, event.status) for event in events) == [
            ("asset_description", "charged"), ("video_generate", "charged")]
        assert all(event.credits and event.credits > 0 for event in events)
        assert await db.scalar(select(func.count()).select_from(CreditLedger).where(CreditLedger.workspace_id == wid)) == 0
        assert (await db.get(CreditBalance, (wid, "video"))).balance == 0

    assert (await set_team(client, wid, False))[0].status_code == 200
    with pytest.raises(BillingError):
        await gates()
