"""Commercial rules use real grants, order settlement and workspace permissions."""
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from api.billing import router
from auth.middleware import get_current_user
from billing import providers, service, subscriptions, payments
from billing.gpt_quota import quota_for_workspace
from billing.payments import settle_payment
from billing.plans import plan_catalog
from billing.providers import Checkout, PaidReceipt
from billing.signup_gift import grant_signup_gift
from billing.subscriptions import add_months
from core.identifier import ascending
from db.base import get_db_session
from db.models.billing import BillingSubscription, CreditBalance, CreditLedger, PaymentOrder
from db.models.workspace import Workspace, WorkspaceMember
from db.repository.user_repo import PgUserRepo
from session.session import create_session


@pytest.fixture
async def shop(monkeypatch):
    instant = [datetime(2026, 9, 5, 1, tzinfo=timezone.utc)]
    for module in (service, subscriptions, payments):
        monkeypatch.setattr(module, "now", lambda: instant[0])
    monkeypatch.delenv("BILLING_PLANS_FILE", raising=False)
    monkeypatch.setenv("BILLING_MODE", "enforce")
    monkeypatch.setenv("PAYMENT_PROVIDERS_JSON", "{}")
    monkeypatch.setenv("PAYMENT_PUBLIC_BASE_URL", "https://app.example.test")
    checkouts = []

    class Provider:
        display_name = "Test checkout"
        async def create_checkout(self, **kwargs):
            checkouts.append(kwargs)
            return Checkout("https://checkout.example.test/" + kwargs["order_id"], kwargs["order_id"])

    monkeypatch.setattr(providers, "_registered", {"test": Provider()})
    user = await PgUserRepo().create(id=ascending("u"), username=uuid4().hex, password_hash="unused")
    session = await create_session(user_id=user["id"], title="Plan usage", model="gpt-5.6-luna")
    async with get_db_session() as db:
        (await db.get(Workspace, session.workspace_id)).created_at = instant[0]
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": user["id"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(client=client, app=app, user=user, session=session, clock=instant,
                              checkouts=checkouts)


async def subscribe(shop, plan="pro", cycle="monthly", key=None):
    response = await shop.client.post("/api/billing/orders", json={
        "kind": "subscription", "plan_id": plan, "cycle": cycle,
        "provider": "test", "request_key": key or uuid4().hex,
    })
    assert response.status_code == 200, response.text
    return response.json()


async def pay(order, payment_id=None):
    return await settle_payment("test", PaidReceipt(order_id=order["id"], payment_id=payment_id or uuid4().hex,
        amount_fen=order["amount_fen"], currency="CNY", status="paid"))


async def balance(shop):
    response = await shop.client.get("/api/billing/balance")
    assert response.status_code == 200, response.text
    return Decimal(response.json()["balance"])


async def test_free_signup_gift_is_one_time_and_cannot_top_up(shop):
    workspace = shop.user["default_workspace_id"]
    assert await grant_signup_gift(workspace, shop.user["id"]) == 6_600
    assert await grant_signup_gift(workspace, shop.user["id"]) is None
    assert await balance(shop) == 6_600
    subscription = (await shop.client.get("/api/billing/subscription")).json()
    assert subscription["plan_id"] == "free" and subscription["next_grant_at"] is None
    response = await shop.client.post("/api/billing/orders", json={
        "provider": "test", "amount_fen": 1000, "request_key": uuid4().hex,
    })
    assert response.status_code == 403 and response.json()["detail"]["code"] == "PAID_PLAN_REQUIRED"
    shop.clock[0] = datetime(2026, 9, 6, 16, tzinfo=timezone.utc)
    assert await balance(shop) == 6_600
    async with get_db_session() as db:
        quota = await quota_for_workspace(db, workspace, shop.clock[0])
        assert quota.limit == 15 and quota.reset_at is None
        assert await db.scalar(select(func.count()).select_from(CreditLedger).where(
            CreditLedger.workspace_id == workspace, CreditLedger.kind == "allowance")) == 0


async def test_yearly_checkout_returns_specific_error_and_does_not_create_an_order(shop):
    response = await shop.client.post("/api/billing/orders", json={
        "kind": "subscription", "plan_id": "pro", "cycle": "yearly", "provider": "test",
        "request_key": uuid4().hex,
    })
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "YEARLY_PLAN_UNAVAILABLE"
    assert not shop.checkouts
    assert (await shop.client.get("/api/billing/orders")).json()["total"] == 0


@pytest.mark.parametrize("catalog_file", [None, "plans.payment-test.json"])
@pytest.mark.parametrize("plan_id,price,credits,quota_limit,settlement,fee", [
    ("pro", 49900, 52500, 70, 24800, 496),
    ("max", 99900, 127000, 140, 50000, 1000),
])
async def test_monthly_activation_captures_entitlements_and_wholesale_snapshot(
    shop, monkeypatch, catalog_file, plan_id, price, credits, quota_limit, settlement, fee,
):
    if catalog_file:
        monkeypatch.setenv("BILLING_PLANS_FILE", str(Path(__file__).parents[2] / "billing" / catalog_file))
    expected_price = 10 if catalog_file else price
    catalog = (await shop.client.get("/api/billing/plans")).json()
    free, *paid = catalog["plans"]
    assert free["prices_fen"] == {"monthly": 0} and free["signup_gift_credits"] == "6600"
    assert all(set(plan["prices_fen"]) == {"monthly"} for plan in paid)
    assert all("gpt_weekly_allowance" not in plan and "settlement_price_fen" not in plan for plan in paid)
    assert catalog["topup"] == {
        "min_amount_fen": 100, "max_amount_fen": 10_000_000,
        "presets_fen": [1000, 5000, 10000, 50000], "credits_per_yuan": "300",
    }
    order = await subscribe(shop, plan=plan_id)
    assert order["amount_fen"] == expected_price and Decimal(order["credits"]) == credits
    assert shop.checkouts[-1]["order_id"] == order["id"] and shop.checkouts[-1]["amount_fen"] == expected_price
    assert await balance(shop) == 0
    receipt_key = uuid4().hex
    assert await pay(order, receipt_key) == {"accepted": True, "duplicate": False}
    assert await pay(order, receipt_key) == {"accepted": True, "duplicate": True}
    async with get_db_session() as db:
        saved = await db.get(PaymentOrder, order["id"])
        term = await db.get(BillingSubscription, order["id"])
        assert saved.product["version"] == catalog["version"]
        assert saved.product["settlement_price_fen"] == settlement
        assert saved.product["payment_fee_fen"] == fee
        assert term.plan["prices_fen"] == {"monthly": expected_price}
        assert Decimal(term.plan["monthly_video_credits"]) == credits and term.plan["credit_period"] == "monthly"
        assert (await quota_for_workspace(db, shop.session.workspace_id, shop.clock[0])).limit == quota_limit
    status = (await shop.client.get("/api/billing/subscription")).json()
    assert status["plan_id"] == plan_id and status["cycle"] == "monthly"
    assert status["ends_at"] == add_months(shop.clock[0], 1).isoformat()
    assert await balance(shop) == credits

    shop.clock[0] = datetime(2026, 9, 30, 16, tzinfo=timezone.utc)
    assert await balance(shop) == credits  # Natural month changes inside this paid term.


async def test_previous_yearly_order_still_reconciles_using_its_original_snapshot(shop):
    async with get_db_session() as db:
        legacy = PaymentOrder(id=ascending("pay"), workspace_id=shop.session.workspace_id, user_id=shop.user["id"],
            request_key=uuid4().hex, provider="test", amount_fen=598800, currency="CNY", credits=Decimal(280),
            credits_per_cny=1, kind="subscription", status="pending", created_at=shop.clock[0],
            product={"plan": {"id": "pro", "prices_fen": {"monthly": 49900, "yearly": 598800},
                               "credits": "280", "credit_period": "monthly"},
                     "cycle": "yearly", "version": "legacy"})
        db.add(legacy)
    await pay({"id": legacy.id, "amount_fen": legacy.amount_fen})
    assert await balance(shop) == 84_000
    status = (await shop.client.get("/api/billing/subscription")).json()
    assert status["plan_id"] == "pro" and status["cycle"] is None
    assert status["ends_at"] == add_months(shop.clock[0], 12).isoformat()


async def test_tampered_order_prices_invalid_plans_and_member_orders_are_rejected(shop):
    body = {"kind": "subscription", "plan_id": "max", "cycle": "monthly", "provider": "test", "request_key": uuid4().hex}
    for altered in ({"amount_fen": 1}, {"credits": "999999"}, {"plan_id": "free"}, {"cycle": "daily"}):
        assert (await shop.client.post("/api/billing/orders", json={**body, **altered})).status_code == 422
    async with get_db_session() as db:
        member = await db.get(WorkspaceMember, (shop.user["default_workspace_id"], shop.user["id"]))
        member.role = "member"
    assert (await shop.client.post("/api/billing/orders", json=body)).status_code == 403
    assert (await shop.client.get("/api/billing/subscription")).json()["can_manage"] is False


async def test_paid_topups_preserve_subscription_and_enforce_amount_rules(shop):
    await pay(await subscribe(shop))
    before = (await shop.client.get("/api/billing/subscription")).json()
    assert await balance(shop) == 52_500
    for amount in (99, 10_000_001, 1.5, True):
        response = await shop.client.post("/api/billing/orders", json={"provider": "test", "amount_fen": amount, "request_key": uuid4().hex})
        assert response.status_code == 422
    order = (await shop.client.post("/api/billing/orders", json={"provider": "test", "amount_fen": 125, "request_key": uuid4().hex})).json()
    assert Decimal(order["credits"]) == 375
    await pay(order)
    assert await balance(shop) == Decimal("52875")
    assert (await shop.client.get("/api/billing/subscription")).json() == before


async def test_renewal_keeps_paid_time_and_grants_only_when_term_starts(shop):
    first = await subscribe(shop)
    await pay(first)
    assert await balance(shop) == 52_500
    key = uuid4().hex
    second = await subscribe(shop, plan="pro", key=key)
    assert (await subscribe(shop, plan="pro", key=key))["id"] == second["id"]
    await pay(second)
    assert await balance(shop) == 52_500
    status = (await shop.client.get("/api/billing/subscription")).json()
    assert status["plan_id"] == "pro"
    assert len(status["queued"]) == 1
    assert status["queued"][0]["starts_at"] == status["ends_at"]
    assert status["queued"][0]["ends_at"].startswith("2026-11-05T01:00:00")
    shop.clock[0] = datetime(2026, 10, 5, 1, tzinfo=timezone.utc)
    assert await balance(shop) == 105_000
    status = (await shop.client.get("/api/billing/subscription")).json()
    assert status["plan_id"] == "pro" and not status["queued"]


async def test_pending_subscription_keeps_price_snapshot_after_catalog_change(shop, monkeypatch):
    key = uuid4().hex
    order = await subscribe(shop, key=key)
    changed = plan_catalog().model_copy(deep=True)
    changed.plan("pro").monthly_video_credits = Decimal(999)
    changed.plan("pro").prices_fen["monthly"] = 123400
    monkeypatch.setattr(payments, "plan_catalog", lambda: changed)
    assert (await subscribe(shop, key=key))["amount_fen"] == 49900
    await pay(order)
    assert await balance(shop) == 52_500
    async with get_db_session() as db:
        assert (await db.get(BillingSubscription, order["id"])).plan["monthly_video_credits"] == "52500"


async def test_price_restoration_keeps_existing_orders_and_prices_new_orders_correctly(shop, monkeypatch):
    current = plan_catalog()
    previous = current.model_copy(deep=True)
    previous.version = "temporary-test-pricing"
    previous.plan("pro").prices_fen = {"monthly": 10}
    monkeypatch.setattr(payments, "plan_catalog", lambda: previous)
    key = uuid4().hex
    old_order = await subscribe(shop, key=key)
    assert old_order["amount_fen"] == 10
    monkeypatch.setattr(payments, "plan_catalog", lambda: current)
    assert (await subscribe(shop, key=key))["amount_fen"] == 10
    new_order = await subscribe(shop)
    assert new_order["id"] != old_order["id"] and new_order["amount_fen"] == 49900
    await pay(old_order)
    async with get_db_session() as db:
        assert (await db.get(BillingSubscription, old_order["id"])).plan["prices_fen"]["monthly"] == 10
        assert (await db.get(PaymentOrder, new_order["id"])).status == "pending"


def test_month_end_and_leap_year_terms_are_clamped():
    assert add_months(datetime(2026, 1, 31, 1, tzinfo=timezone.utc), 1) == datetime(2026, 2, 28, 1, tzinfo=timezone.utc)
    assert add_months(datetime(2028, 2, 29, 1, tzinfo=timezone.utc), 12) == datetime(2029, 2, 28, 1, tzinfo=timezone.utc)

async def test_repeated_package_clicks_reuse_pending_order_and_all_retry_keys_survive_payment(shop):
    keys = [uuid4().hex for _ in range(3)]
    orders = [await subscribe(shop, key=key) for key in keys]
    assert len({order["id"] for order in orders}) == 1
    assert (await shop.client.get("/api/billing/orders")).json()["total"] == 1
    await pay(orders[0])
    for key in keys:
        replay = await subscribe(shop, key=key)
        assert replay["id"] == orders[0]["id"] and replay["status"] == "paid" and replay["checkout_url"] is None
    assert await balance(shop) == 52_500
    # A deliberate new renewal after settlement remains possible.
    assert (await subscribe(shop))["id"] != orders[0]["id"]


async def test_closed_retry_keys_stay_closed_and_product_changes_are_not_deduplicated(shop):
    from billing.payments import apply_receipt
    from billing.providers import CancelledReceipt
    keys = [uuid4().hex, uuid4().hex]
    first, retry = [await subscribe(shop, key=key) for key in keys]
    assert first["id"] == retry["id"]
    assert (await subscribe(shop, plan="max"))["id"] != first["id"]
    await apply_receipt("test", CancelledReceipt(order_id=first["id"], payment_id="closed", amount_fen=first["amount_fen"], currency="CNY", status="cancelled"))
    for key in keys:
        assert (await subscribe(shop, key=key))["status"] == "cancelled"
    assert (await subscribe(shop))["id"] != first["id"]
    conflict = await shop.client.post("/api/billing/orders", json={
        "kind": "subscription", "plan_id": "max", "cycle": "monthly", "provider": "test", "request_key": keys[1]})
    assert conflict.status_code == 409
