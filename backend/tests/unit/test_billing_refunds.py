"""Refund calculations and confirmation via a substitute payment gateway."""
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from api.admin_billing import router
from auth.middleware import get_current_user
from billing import refunds
from billing.payments import quote_order, settle_payment
from billing.service import BillingError, lock_balance, now, post_ledger
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.billing import BillingRefund, BillingSubscription, CreditBalance, CreditLedger, UsageEvent
from db.models.desktop_activation import DesktopActivation
from db.models.reseller import ResellerCommission, ResellerCouponRedemption
from sandbox import desktop_activation
from tests.unit.test_admin_resellers import account
from tests.unit.test_reseller_attribution import new_reseller, seed_customer
from tests.unit.test_reseller_checkout import checkout, offer, paid_receipt, payment_adapter  # noqa: F401


class RefundGateway:
    def __init__(self):
        self.requests = []
        self.queries = []
        self.confirmed = set()
        self.fail = False
        self.lose_reply = False

    async def query_refund(self, **details):
        self.queries.append(details)
        return details["request_id"] in self.confirmed

    async def refund_payment(self, **details):
        self.requests.append(details)
        if not self.fail:
            self.confirmed.add(details["request_id"])
        if self.fail or self.lose_reply:
            raise BillingError("PAYMENT_REFUND_UNCONFIRMED", "Synthetic provider fault")


async def subscription_fixture(monkeypatch, *, discounted=False, provision=False):
    operator = await account()
    if discounted:
        reseller, _ = await new_reseller(operator, roles=())
        buyer = await seed_customer(reseller, None, now())
        coupon = await offer(operator, reseller, bps=2004)
    else:
        buyer = await account()
        coupon = None
    order = await checkout(buyer, coupon["code"] if coupon else None)
    clock = [now()]
    monkeypatch.setattr("billing.payments.now", lambda: clock[0])
    monkeypatch.setattr("billing.service.now", lambda: clock[0])
    monkeypatch.setattr("billing.refunds.now", lambda: clock[0])
    monkeypatch.setattr(desktop_activation, "now", lambda: clock[0])
    if provision:
        monkeypatch.setattr(desktop_activation, "subscription_sandbox_enabled", lambda: True)
    await settle_payment("test", paid_receipt(order))
    async with get_db_session() as db:
        term = await db.scalar(select(BillingSubscription).where(BillingSubscription.order_id == order["id"]))
        term.ends_at = clock[0] + timedelta(days=30)
    return operator, buyer, order, clock


async def usage(workspace_id, *, video=Decimal(0), gpt=Decimal(0), at):
    async with get_db_session() as db:
        if video:
            balance = await lock_balance(db, workspace_id)
            event_id = uuid4().hex
            post_ledger(db, balance, amount=-video, kind="usage", reference_id=event_id, key=event_id)
        if gpt:
            db.add(UsageEvent(
                id=uuid4().hex, idempotency_key=uuid4().hex, workspace_id=workspace_id, user_id="fixture",
                session_id="fixture", session_title="fixture", model_id="gpt", kind="chat", meter="gpt",
                tokens={}, total_tokens=0, credits=gpt, credits_per_cny=1, status="charged", pricing={},
                created_at=at,
            ))


@pytest.mark.parametrize(("days", "video", "gpt", "factor", "expected"), [
    (0, 0, 0, "video", 49_900),
    (3, 0, 0, "days", 44_910),
    (3, 21_000, 7, "video", 29_940),
    (3, 5_250, 35, "gpt", 24_950),
])
async def test_refund_hand_calculations(payment_adapter, monkeypatch, days, video, gpt, factor, expected):
    _, buyer, order, clock = await subscription_fixture(monkeypatch)
    if days:
        clock[0] += timedelta(days=1)
        await usage(buyer["default_workspace_id"], video=Decimal(video), gpt=Decimal(gpt), at=clock[0])
        clock[0] += timedelta(days=days - 1)
    quote = await refunds.quote_refund(order["id"])
    assert quote["refund_fen"] == expected
    assert quote["limiting_factor"] == factor
    assert Decimal(quote["used_ratios"][factor]) == {
        49_900: Decimal(0), 44_910: Decimal("0.1"),
        29_940: Decimal("0.4"), 24_950: Decimal("0.5"),
    }[expected]


@pytest.mark.parametrize("legacy", [True, False])
async def test_refund_gpt_ratio_uses_catalog_only_when_weekly_snapshot_is_missing(payment_adapter, monkeypatch, legacy):
    _, buyer, order, clock = await subscription_fixture(monkeypatch)
    async with get_db_session() as db:
        term = await db.get(BillingSubscription, order["id"])
        snapshot = dict(term.plan)
        if legacy:
            snapshot.pop("gpt_weekly_allowance")
        else:
            snapshot["gpt_weekly_allowance"] = "0"
        term.plan = snapshot
    clock[0] += timedelta(minutes=1)
    await usage(buyer["default_workspace_id"], gpt=Decimal(35), at=clock[0])
    clock[0] += timedelta(minutes=1)
    quote = await refunds.quote_refund(order["id"])
    assert Decimal(quote["used_ratios"]["gpt"]) == (Decimal("0.5") if legacy else Decimal(0))
    if legacy:
        assert quote["refund_fen"] == 24_950


async def test_quote_rejects_day_eight_and_topups_and_requires_admin(payment_adapter, monkeypatch):
    operator, buyer, order, clock = await subscription_fixture(monkeypatch)
    # The test's checkout timestamp is held by the subscription fixture.
    topup = await checkout(buyer, amount=100_000)
    auth = {"user_id": buyer["id"], "role": "user"}
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: auth
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        base = f"/api/admin/billing/orders/{order['id']}"
        assert (await client.get(base + "/refund-quote")).status_code == 403
        assert (await client.post(base + "/refund", json={"expected_amount_fen": 49900})).status_code == 403
        auth.update(user_id=operator["id"], role="admin")
        assert (await client.get(base + "/refund-quote")).json()["refund_fen"] == 49900
        refused = await client.get(f"/api/admin/billing/orders/{topup['id']}/refund-quote")
        assert refused.json()["detail"]["code"] == "REFUND_TOPUP_UNSUPPORTED"
        clock[0] += timedelta(days=7)
        refused = await client.post(base + "/refund", json={"expected_amount_fen": 49900})
        assert refused.json()["detail"]["code"] == "REFUND_WINDOW_EXPIRED"


async def test_failure_keeps_subscription_credit_and_coupon_then_retry_reuses_id(payment_adapter, monkeypatch):
    operator, buyer, order, clock = await subscription_fixture(monkeypatch, discounted=True, provision=True)
    workspace_id = buyer["default_workspace_id"]
    gateway = RefundGateway()
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    clock[0] += timedelta(days=1)
    await usage(workspace_id, video=Decimal(21_000), at=clock[0])
    clock[0] += timedelta(hours=1)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]

    gateway.fail = True
    with pytest.raises(BillingError, match="Synthetic provider"):
        await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    async with get_db_session() as db:
        term = await db.get(BillingSubscription, order["id"])
        assert term.cancelled_at is None
        assert (await db.get(CreditBalance, (workspace_id, "video"))).balance == 31_500
        assert (await db.get(ResellerCommission, order["id"])).status == "pending"
        pending = await db.get(BillingRefund, order["id"])
        assert pending.completed_at is None
        assert pending.request_id == gateway.requests[0]["request_id"]

    gateway.fail = False
    result = await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    assert result["refund_fen"] == 23_940
    assert result["status"] == "refunded" and not result["duplicate"]
    assert Decimal(result["reclaimed_video_credits"]) == 31_500
    assert gateway.requests[0] == gateway.requests[1]
    assert (await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"]))["duplicate"]
    assert len(gateway.requests) == 2

    async with get_db_session() as db:
        assert (await db.get(BillingSubscription, order["id"])).cancelled_at is not None
        assert (await db.get(CreditBalance, (workspace_id, "video"))).balance == 0
        assert (await db.get(ResellerCommission, order["id"])).status == "reversed"
        assert await db.scalar(select(func.count()).select_from(ResellerCouponRedemption).where(
            ResellerCouponRedemption.order_id == order["id"],
        )) == 1
        assert await db.scalar(select(func.count()).select_from(CreditLedger).where(
            CreditLedger.idempotency_key == f"refund:{order['id']}",
        )) == 1
        assert await db.get(DesktopActivation, workspace_id) is not None


async def test_lost_gateway_reply_is_reconciled_without_a_second_refund_after_window(payment_adapter, monkeypatch):
    operator, _, order, clock = await subscription_fixture(monkeypatch)
    gateway = RefundGateway()
    gateway.lose_reply = True
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]
    with pytest.raises(BillingError):
        await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    clock[0] += timedelta(days=8)
    result = await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    assert result["status"] == "refunded"
    assert len(gateway.requests) == 1


@pytest.mark.parametrize("additional_use", [Decimal(26_250), Decimal(52_500)])
async def test_failed_refund_retry_uses_current_usage(payment_adapter, monkeypatch, additional_use):
    operator, buyer, order, clock = await subscription_fixture(monkeypatch)
    gateway = RefundGateway()
    gateway.fail = True
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]
    with pytest.raises(BillingError, match="Synthetic provider"):
        await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    clock[0] += timedelta(days=4)
    await usage(buyer["default_workspace_id"], video=additional_use, at=clock[0])
    gateway.fail = False
    if additional_use == Decimal(52_500):
        with pytest.raises(BillingError) as blocked:
            await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
        assert blocked.value.code == "REFUND_NOTHING_REMAINING"
        assert len(gateway.requests) == 1
    else:
        result = await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
        assert result["refund_fen"] == 24_950
        assert Decimal(result["reclaimed_video_credits"]) == 26_250
        assert gateway.requests[0]["request_id"] != gateway.requests[1]["request_id"]
        assert gateway.requests[1]["amount_fen"] == 24_950
    assert gateway.queries == gateway.requests[:1]


@pytest.mark.parametrize("gateway_confirmed", [False, True])
async def test_admin_can_void_only_a_confirmed_unpaid_pending_refund(
    payment_adapter, monkeypatch, gateway_confirmed,
):
    operator, buyer, order, clock = await subscription_fixture(monkeypatch)
    gateway = RefundGateway()
    gateway.fail, gateway.lose_reply = not gateway_confirmed, gateway_confirmed
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    first_amount = (await refunds.quote_refund(order["id"]))["refund_fen"]
    with pytest.raises(BillingError, match="Synthetic provider"):
        await refunds.refund_subscription(order["id"], first_amount, actor_id=operator["id"])
    request_id = gateway.requests[0]["request_id"]
    clock[0] += timedelta(days=8)
    if not gateway_confirmed:
        with pytest.raises(BillingError) as expired:
            await refunds.refund_subscription(order["id"], first_amount, actor_id=operator["id"])
        assert expired.value.code == "REFUND_WINDOW_EXPIRED"
    upgrade = dict(workspace_id=buyer["default_workspace_id"], user_id=buyer["id"],
                   provider_name="test", kind="subscription", plan_id="max", cycle="monthly", upgrade=True)
    with pytest.raises(BillingError) as held:
        await quote_order(**upgrade)
    assert held.value.code == "UPGRADE_REFUND_PENDING"
    auth = {"user_id": buyer["id"], "role": "user"}
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: auth
    body = {"request_id": request_id}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        path = f"/api/admin/billing/orders/{order['id']}/refund/void"
        assert (await client.post(path, json=body)).status_code == 403
        auth.update(user_id=operator["id"], role="admin")
        response = await client.post(path, json=body)
    if gateway_confirmed:
        assert response.status_code == 409 and response.json()["detail"]["code"] == "REFUND_ALREADY_PAID"
        assert (await refunds.quote_refund(order["id"]))["request_id"] == request_id
    else:
        assert response.status_code == 200 and response.json()["status"] == "voided"
        assert (await quote_order(**upgrade))["upgrade"]
        async with get_db_session() as db:
            assert await db.get(BillingRefund, order["id"]) is None
            audit = await db.scalar(select(AuditLog).where(AuditLog.resource_id == order["id"],
                                                           AuditLog.action == "admin.void_refund"))
            assert audit.details["previous"]["request_id"] == request_id
    assert len(gateway.requests) == 1
