"""Checkout keeps face value, collected money and settlement terms separate."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from api.billing import router
from auth.middleware import get_current_user
from billing.order_prices import require_minimum_price, subscription_minimum_fen
from billing.payments import apply_receipt, cancel_order, cancel_uncreated_order, create_order, settle_payment
from billing.plans import plan_catalog
from billing.providers import CancelledReceipt, PaidReceipt, TradeNotCreated
from billing.service import BillingError
from db.base import get_db_session
from db.models.billing import CreditBalance, PaymentOrder
from db.models.reseller import ResellerCoupon, ResellerCouponRedemption
from tests.unit.test_admin_resellers import account, client_for, create_reseller
from tests.unit.test_billing import payment_adapter  # noqa: F401
from tests.unit.test_reseller_attribution import attribution, new_reseller, seed_customer


async def offer(
    platform, reseller, *, scope="subscription", plan_id=None, bps=500, days=7, issuer=None,
):
    at = datetime.now(timezone.utc)
    async with client_for(platform["id"]) as client:
        response = await client.post(f"/api/admin/resellers/{reseller}/coupons", json={
            "scope": scope, "plan_id": plan_id, "discount_bps": bps, "issuer_member_id": issuer,
            "valid_from": at.isoformat(), "expires_at": (at + timedelta(days=days)).isoformat(),
        })
    assert response.status_code == 201, response.text
    return response.json()


async def checkout(user, code=None, *, plan_id="pro", amount=None, key=None):
    terms = {"kind": "subscription", "plan_id": plan_id, "cycle": "monthly"} if amount is None else {
        "kind": "topup", "amount_fen": amount,
    }
    return await create_order(workspace_id=user["default_workspace_id"], user_id=user["id"],
                              provider_name="test", coupon_code=code, request_key=key or uuid4().hex, **terms)


def paid_receipt(order):
    return PaidReceipt(order_id=order["id"], payment_id=uuid4().hex,
                       amount_fen=order["amount_fen"], currency="CNY", status="paid")


async def price_fields(order, expected):
    async with get_db_session() as db:
        saved = await db.get(PaymentOrder, order["id"])
        assert (
            saved.list_price_fen, saved.settlement_price_fen, saved.payment_fee_fen, saved.invoicing_fee_fen,
        ) == expected
        return saved


@pytest.mark.parametrize(("tier", "minimum"), [("pro", 27_500), ("max", 55_500)])
def test_exact_subscription_floor(tier, minimum):
    plan = plan_catalog().plan(tier)
    threshold = subscription_minimum_fen(plan.settlement_price_fen, plan.payment_fee_fen)
    assert threshold == minimum
    with pytest.raises(BillingError) as failure:
        require_minimum_price(minimum - 100, threshold)
    assert failure.value.code == "RESELLER_COUPON_PRICE_TOO_LOW"
    require_minimum_price(minimum, threshold)


@pytest.mark.parametrize(("tier", "rejected_bps", "accepted_bps", "actual", "fields"), [
    ("pro", 4509, 4489, 27_500, (49_900, 24_800, 496, 2_200)),
    ("max", 4445, 4444, 55_504, (99_900, 50_000, 1000, 4_440)),
])
async def test_checkout_applies_minimum_and_keeps_frozen_amounts(
    payment_adapter, tier, rejected_bps, accepted_bps, actual, fields,
):
    platform, buyer = await account(), await account()
    seller, _ = await new_reseller(platform, roles=())
    refused = await offer(platform, seller, plan_id=tier, bps=rejected_bps)
    with pytest.raises(BillingError) as failure:
        await checkout(buyer, refused["code"], plan_id=tier)
    assert failure.value.code == "RESELLER_COUPON_PRICE_TOO_LOW"
    assert await attribution(buyer["default_workspace_id"]) is None
    allowed = await offer(platform, seller, plan_id=tier, bps=accepted_bps)
    order = await checkout(buyer, allowed["code"], plan_id=tier)
    assert (order["amount_fen"], order["list_price_fen"], order["coupon_code"]) == (
        actual, fields[0], allowed["code"],
    )
    saved = await price_fields(order, fields)
    assert (saved.reseller_id, saved.reseller_coupon_id, saved.product["coupon_code"]) == (
        seller, allowed["id"], allowed["code"],
    )


@pytest.mark.parametrize("coupon_first", [False, True])
async def test_pending_direct_and_discounted_orders_are_distinct(payment_adapter, coupon_first):
    platform, buyer = await account(), await account()
    seller, [(_, salesperson)] = await new_reseller(platform)
    coupon = await offer(platform, seller, issuer=salesperson)
    buyer = await seed_customer(seller, salesperson, datetime.now(timezone.utc)) if coupon_first else buyer
    direct_key, coupon_key = uuid4().hex, uuid4().hex
    if coupon_first:
        discounted = await checkout(buyer, coupon["code"], key=coupon_key)
        direct = await checkout(buyer, key=direct_key)
    else:
        direct = await checkout(buyer, key=direct_key)
        discounted = await checkout(buyer, coupon["code"], key=coupon_key)
    assert discounted["id"] != direct["id"]
    assert (discounted["amount_fen"], direct["amount_fen"]) == (47_405, 49_900)
    await price_fields(discounted, (49_900, 24_800, 496, 3792))
    await price_fields(direct, (49_900, 24_800, 496, 3992))
    assert (await checkout(buyer, coupon["code"].lower(), key=coupon_key))["id"] == discounted["id"]
    successor = await checkout(buyer, coupon["code"])
    assert successor["id"] != discounted["id"]
    assert (await checkout(buyer, coupon["code"], key=coupon_key))["status"] == "cancelled"
    for key, code in ((direct_key, coupon["code"]), (coupon_key, None)):
        with pytest.raises(BillingError) as failure:
            await checkout(buyer, code, key=key)
        assert failure.value.code == "PAYMENT_IDEMPOTENCY_CONFLICT"
    binding = await attribution(buyer["default_workspace_id"])
    assert (binding.reseller_id, binding.sales_member_id) == (seller, salesperson)


async def test_topup_uses_face_value_and_replays_normalized_coupon_after_payment(payment_adapter):
    platform, buyer = await account(), await account()
    reseller, _ = await new_reseller(platform, roles=())
    coupon = await offer(platform, reseller, scope="topup", days=30)
    with pytest.raises(BillingError) as unpaid:
        await checkout(buyer, coupon["code"], amount=100_000)
    assert unpaid.value.code == "PAID_PLAN_REQUIRED"
    subscription = await checkout(buyer)
    await settle_payment("test", paid_receipt(subscription))
    direct = await checkout(buyer, amount=100_000)
    await price_fields(direct, (100_000, 100_000, 0, 0))
    key = uuid4().hex
    order = await checkout(buyer, coupon["code"], amount=100_000, key=key)
    assert (Decimal(order["credits"]), order["amount_fen"]) == (Decimal(300_000), 95_000)
    await price_fields(order, (100_000, 50_000, 1_000, 0))
    await settle_payment("test", paid_receipt(order))
    replayed = await checkout(buyer, coupon["code"].lower(), amount=100_000, key=key)
    assert (replayed["id"], replayed["status"]) == (order["id"], "paid")
    with pytest.raises(BillingError) as used:
        await checkout(buyer, coupon["code"], amount=100_000)
    assert used.value.code == "RESELLER_COUPON_USED"
    async with get_db_session() as db:
        balance = await db.get(CreditBalance, (buyer["default_workspace_id"], "video"))
        assert balance.balance == Decimal(352_500)


async def test_topup_rejects_overlong_foreign_and_redeemed_coupons(payment_adapter):
    platform = await account()
    seller, _ = await new_reseller(platform, roles=())
    other, _ = await new_reseller(platform, roles=())
    buyer = await seed_customer(seller, None, datetime.now(timezone.utc))
    paid = await checkout(buyer)
    await settle_payment("test", paid_receipt(paid))
    overlong = await offer(platform, seller, scope="topup", days=31)
    foreign = await offer(platform, other, scope="topup")
    used = await offer(platform, seller, scope="topup")
    async with get_db_session() as db:
        db.add(ResellerCouponRedemption(id=uuid4().hex, coupon_id=used["id"], order_id=paid["id"],
                                      workspace_id=buyer["default_workspace_id"],
                                      redeemed_at=datetime.now(timezone.utc)))
    for coupon, code in (
        (overlong, "RESELLER_COUPON_DURATION"),
        (foreign, "RESELLER_COUPON_WRONG_RESELLER"),
        (used, "RESELLER_COUPON_USED"),
    ):
        with pytest.raises(BillingError) as failure:
            await checkout(buyer, coupon["code"], amount=100_000)
        assert failure.value.code == code
    assert (await attribution(buyer["default_workspace_id"])).reseller_id == seller


async def test_topup_requires_five_percent_off_and_fifty_one_percent_paid(payment_adapter):
    platform, buyer = await account(), await account()
    seller, _ = await new_reseller(platform, roles=())
    first_order = await checkout(buyer)
    await settle_payment("test", paid_receipt(first_order))
    for bps, code in ((499, "RESELLER_TOPUP_DISCOUNT_TOO_SMALL"), (4901, "RESELLER_COUPON_PRICE_TOO_LOW")):
        coupon = await offer(platform, seller, scope="topup", bps=bps)
        with pytest.raises(BillingError) as failure:
            await checkout(buyer, coupon["code"], amount=100_000)
        assert failure.value.code == code
    for bps, actual in ((2000, 80_000), (4000, 60_000), (4900, 51_000)):
        coupon = await offer(platform, seller, scope="topup", bps=bps)
        order = await checkout(buyer, coupon["code"], amount=100_000)
        assert (order["amount_fen"], Decimal(order["credits"])) == (actual, Decimal(300_000))
        await price_fields(order, (100_000, 50_000, 1_000, 0))


async def test_public_order_schema_and_sales_limit(payment_adapter):
    platform, buyer = await account(), await account()
    reseller, [(_, salesperson)] = await new_reseller(platform)
    too_much = await offer(platform, reseller, issuer=salesperson, plan_id="pro", bps=1001)
    allowed = await offer(platform, reseller, issuer=salesperson, plan_id="pro", bps=1000)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": buyer["id"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        path = "/api/billing/orders"
        body = {"kind": "subscription", "provider": "test", "plan_id": "pro", "cycle": "monthly",
                "request_key": uuid4().hex}
        for invalid in ({"coupon_codes": [too_much["code"]]}, {"coupon_code": [too_much["code"]]},
                        {"coupon_code": too_much["code"], "other": True}):
            assert (await client.post(path, json={**body, **invalid})).status_code == 422
        result = await client.post(path, json={**body, "coupon_code": too_much["code"]})
        assert result.json()["detail"]["code"] == "RESELLER_COUPON_SALES_LIMIT"
        result = await client.post(path, json={**body, "coupon_code": "  " + allowed["code"].lower() + " "})
        assert result.status_code == 200, result.text
        assert result.json()["amount_fen"] == 44_910
        assert result.json()["coupon_code"] == allowed["code"]


@pytest.mark.parametrize("topup", [False, True])
async def test_quote_matches_order_and_never_reserves_or_binds(payment_adapter, topup):
    platform, buyer, other = await account(), await account(), await account()
    reseller, _ = await new_reseller(platform, roles=())
    product = ({"kind": "topup", "amount_fen": 100_000} if topup else
               {"kind": "subscription", "plan_id": "pro", "cycle": "monthly"})
    if topup:
        for payer in (buyer, other):
            await settle_payment("test", paid_receipt(await checkout(payer)))
    coupon = await offer(platform, reseller, scope=product["kind"])
    app = FastAPI()
    app.include_router(router)
    auth = {"user_id": buyer["id"]}
    app.dependency_overrides[get_current_user] = lambda: auth
    body = {"provider": "test", "coupon_code": coupon["code"].lower(), **product}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        quote = await client.post("/api/billing/quote", json=body)
        assert quote.status_code == 200, quote.text
        expected = 95_000 if topup else 47_405
        assert quote.json() == {"amount_fen": expected, "list_price_fen": 100_000 if topup else 49_900}
        assert await attribution(buyer["default_workspace_id"]) is None
        async with get_db_session() as db:
            assert await db.scalar(select(func.count()).select_from(PaymentOrder).where(
                PaymentOrder.reseller_coupon_id == coupon["id"],
            )) == 0
        changed = await client.post("/api/billing/orders", json={
            **body, "request_key": uuid4().hex, "expected_amount_fen": expected - 1,
        })
        assert changed.json()["detail"]["code"] == "PAYMENT_PRICE_CHANGED"
        assert await attribution(buyer["default_workspace_id"]) is None
        made = await client.post("/api/billing/orders", json={
            **body, "request_key": uuid4().hex, "expected_amount_fen": expected,
        })
        assert made.status_code == 200, made.text
        assert made.json()["amount_fen"] == quote.json()["amount_fen"]
        assert (await client.post("/api/billing/quote", json=body)).status_code == 200
        auth["user_id"] = other["id"]
        reserved = await client.post("/api/billing/quote", json=body)
        assert reserved.json()["detail"]["code"] == "RESELLER_COUPON_RESERVED"
        assert await attribution(other["default_workspace_id"]) is None


async def test_uncreated_payment_releases_coupon_and_late_funds_require_reconciliation(payment_adapter, monkeypatch):
    platform, first, second = await account(), await account(), await account()
    seller, _ = await new_reseller(platform, roles=())
    held, released = [await offer(platform, seller) for _ in range(2)]

    original = await checkout(first, held["code"])
    await cancel_uncreated_order("test", TradeNotCreated(original["id"]))
    successor = await checkout(second, held["code"])
    receipt = paid_receipt(original)
    assert (await settle_payment("test", receipt))["reconcile_required"]
    assert (await settle_payment("test", receipt))["duplicate"]
    async with get_db_session() as db:
        row = await db.get(PaymentOrder, original["id"])
        assert row.status == "cancelled" and row.provider_payment_id == receipt.payment_id
        assert await db.scalar(select(ResellerCouponRedemption.id).where(
            ResellerCouponRedemption.order_id == original["id"])) is None
    await settle_payment("test", paid_receipt(successor))
    with pytest.raises(BillingError) as failure:
        await checkout(first, held["code"])
    assert failure.value.code == "RESELLER_COUPON_USED"

    original = await checkout(first, released["code"])
    closed = CancelledReceipt(order_id=original["id"], amount_fen=original["amount_fen"],
                              payment_id="confirmed-closed", currency="CNY", status="cancelled")

    async def query(order_id):
        assert order_id == original["id"]
        return None

    async def close(order_id, amount_fen):
        assert (order_id, amount_fen) == (original["id"], original["amount_fen"])
        return closed

    monkeypatch.setattr(payment_adapter, "query_payment", query, raising=False)
    monkeypatch.setattr(payment_adapter, "close_payment", close, raising=False)
    cancelled = await cancel_order(workspace_id=first["default_workspace_id"], user_id=first["id"],
                                   order_id=original["id"])
    assert cancelled["status"] == "cancelled"
    await apply_receipt("test", closed)
    successor = await checkout(second, released["code"])
    assert successor["id"] != original["id"]
    with pytest.raises(BillingError) as conflict:
        await settle_payment("test", paid_receipt(original))
    assert conflict.value.code == "PAYMENT_RECEIPT_CONFLICT"


@pytest.mark.parametrize("close", ["customer", "gateway", "switch_plan", "sales_transfer", "timeout"])
async def test_coupon_can_be_retried_after_reservation_changes(payment_adapter, monkeypatch, close):
    platform = await account()
    reseller, [(manager, _), (_, original_sales), (_, next_sales)] = await new_reseller(
        platform, roles=("admin", "sales", "sales"))
    at = datetime.now(timezone.utc)
    buyer = await seed_customer(reseller, original_sales, at)
    workspace_id = buyer["default_workspace_id"]
    coupon = await offer(platform, reseller)
    old = await checkout(buyer, coupon["code"])
    next_plan = "pro"
    if close == "customer":
        async def not_created(order_id, *args):
            return TradeNotCreated(order_id)

        monkeypatch.setattr(payment_adapter, "query_payment", not_created, raising=False)
        monkeypatch.setattr(payment_adapter, "close_payment", not_created, raising=False)
        await cancel_order(workspace_id=workspace_id, user_id=buyer["id"], order_id=old["id"])
    elif close == "gateway":
        receipt = CancelledReceipt(order_id=old["id"], payment_id="gateway-closed", amount_fen=old["amount_fen"],
                                   currency="CNY", status="cancelled")
        await apply_receipt("test", receipt)
    elif close == "switch_plan":
        next_plan = "max"
    elif close == "sales_transfer":
        from api.resellers import router as reseller_router

        app = FastAPI()
        app.include_router(reseller_router)
        app.dependency_overrides[get_current_user] = lambda: {"user_id": manager}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid") as client:
            response = await client.post("/api/reseller/customers/transfer", json={
                "from_sales_member_id": original_sales, "to_sales_member_id": next_sales,
            })
        assert response.status_code == 200, response.text
    else:
        monkeypatch.setattr("billing.payments.now", lambda: old["created_at"].replace(
            tzinfo=timezone.utc) + timedelta(minutes=30))
        buyer = await seed_customer(reseller, original_sales, at)
    fresh = await checkout(buyer, coupon["code"], plan_id=next_plan)
    assert fresh["id"] != old["id"] and fresh["status"] == "pending" and fresh["plan_id"] == next_plan
    async with get_db_session() as db:
        assert (await db.get(PaymentOrder, old["id"])).status == "cancelled"
        assert (await db.get(PaymentOrder, fresh["id"])).reseller_sales_member_id == (
            next_sales if close == "sales_transfer" else original_sales)


@pytest.mark.parametrize("state", ["revoked", "scheduled", "expired", "wrong_plan"])
async def test_coupon_validity_on_new_orders(payment_adapter, state):
    platform, buyer = await account(), await account()
    seller, _ = await new_reseller(platform, roles=())
    coupon = await offer(platform, seller, plan_id="pro")
    at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        saved = await db.get(ResellerCoupon, coupon["id"])
        if state == "revoked":
            saved.status = "revoked"
        elif state == "scheduled":
            saved.valid_from = at + timedelta(days=1)
        elif state == "expired":
            saved.valid_from = at - timedelta(days=2)
            saved.expires_at = at - timedelta(days=1)
        else:
            saved.plan_id = "max"
    with pytest.raises(BillingError) as failure:
        await checkout(buyer, coupon["code"])
    assert failure.value.code == ("RESELLER_COUPON_WRONG_PRODUCT" if state == "wrong_plan"
                                  else "RESELLER_COUPON_UNAVAILABLE")
