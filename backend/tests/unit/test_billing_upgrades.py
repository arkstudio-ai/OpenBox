"""Upgrade order snapshots and entitlement changes with an in-memory gateway."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from billing.gpt_quota import quota_for_workspace
from billing.order_prices import subscription_price, upgrade_price
from billing.payments import continue_order, create_order, quote_order, settle_payment
from billing.plans import plan_catalog
from billing.refunds import quote_refund
from billing.service import BillingError, lock_balance, now, post_ledger
from billing.subscriptions import active_subscription, add_months, utc
from db.base import get_db_session
from db.models.billing import BillingSubscription, CreditBalance, PaymentOrder
from db.models.reseller import ResellerCommission
from sandbox import desktop_activation
from tests.unit.test_admin_resellers import account
from tests.unit.test_reseller_attribution import new_reseller, seed_customer
from tests.unit.test_reseller_checkout import checkout, offer, paid_receipt, payment_adapter, price_fields  # noqa: F401


async def paid_pro(monkeypatch, *, discount=False):
    platform = await account()
    reseller, _ = await new_reseller(platform, roles=())
    buyer = await seed_customer(reseller, None, now())
    coupon = await offer(platform, reseller, bps=2004) if discount else None
    original = await checkout(buyer, coupon["code"] if coupon else None)
    clock = [now()]
    monkeypatch.setattr("billing.payments.now", lambda: clock[0])
    monkeypatch.setattr("billing.service.now", lambda: clock[0])
    monkeypatch.setattr("billing.refunds.now", lambda: clock[0])
    monkeypatch.setattr(desktop_activation, "now", lambda: clock[0])
    await settle_payment("test", paid_receipt(original))
    async with get_db_session() as db:
        term = await db.get(BillingSubscription, original["id"])
        term.ends_at = clock[0] + timedelta(days=30)
    return platform, reseller, buyer, original, clock


def upgrade_terms(user):
    return {"workspace_id": user["default_workspace_id"], "user_id": user["id"],
            "provider_name": "test", "kind": "subscription", "plan_id": "max",
            "cycle": "monthly", "upgrade": True}


@pytest.mark.parametrize(("discount", "day", "price", "settlement", "fee", "invoice", "commission"), [
    (False, 10, 66_633, 33_467, 669, 5_331, 27_166),
    (True, 10, 73_300, 33_467, 669, 5_864, 33_300),
    (False, 29, 98_237, 49_173, 983, 7_859, 40_222),
])
async def test_upgrade_uses_paid_pro_prefix_and_preserves_unused_video(
    payment_adapter, monkeypatch, discount, day, price, settlement, fee, invoice, commission,
):
    _, seller, buyer, original, clock = await paid_pro(monkeypatch, discount=discount)
    clock[0] += timedelta(days=day)
    workspace_id = buyer["default_workspace_id"]
    async with get_db_session() as db:
        balance = await lock_balance(db, workspace_id)
        key = uuid4().hex
        post_ledger(db, balance, amount=Decimal(-10_000), kind="usage", reference_id=key, key=key)
    quoted = await quote_order(**upgrade_terms(buyer))
    assert quoted == {"amount_fen": price, "list_price_fen": price, "upgrade": True}
    upgraded = await create_order(**upgrade_terms(buyer), expected_amount_fen=price, request_key=uuid4().hex)
    assert upgraded["upgrade"] and upgraded["amount_fen"] == price
    await price_fields(upgraded, (price, settlement, fee, invoice))
    receipt = paid_receipt(upgraded).model_copy(update={"paid_at": clock[0]})
    await settle_payment("test", receipt)
    assert (await settle_payment("test", receipt))["duplicate"]
    async with get_db_session() as db:
        old = await db.get(BillingSubscription, original["id"])
        new = await active_subscription(db, workspace_id, clock[0])
        assert utc(old.cancelled_at) == utc(new.starts_at) == clock[0]
        assert new.plan_id == "max" and new.order_id == upgraded["id"]
        assert utc(new.ends_at) == add_months(clock[0], 1)
        assert (await db.get(CreditBalance, (workspace_id, "video"))).balance == 169_500
        assert (await quota_for_workspace(db, workspace_id, clock[0])).limit == 140
        earned = await db.get(ResellerCommission, upgraded["id"])
        assert (earned.reseller_id, earned.amount_fen) == (seller, commission)
    with pytest.raises(BillingError) as refused:
        await create_order(**upgrade_terms(buyer), request_key=uuid4().hex)
    assert refused.value.code == "UPGRADE_UNAVAILABLE"


async def test_upgrade_discounts_apply_the_prorated_floor_and_keep_prepaid_queue(payment_adapter, monkeypatch):
    platform, reseller, buyer, _, clock = await paid_pro(monkeypatch)
    queued = await checkout(buyer)
    await settle_payment("test", paid_receipt(queued))
    async with get_db_session() as db:
        term = await db.get(BillingSubscription, queued["id"])
        length = utc(term.ends_at) - utc(term.starts_at)
    clock[0] += timedelta(days=10)
    too_low = await offer(platform, reseller, plan_id="max", bps=8000, days=20)
    allowed = await offer(platform, reseller, plan_id="max", bps=2000, days=20)
    with pytest.raises(BillingError) as refused:
        await quote_order(**upgrade_terms(buyer), coupon_code=too_low["code"])
    assert refused.value.code == "RESELLER_COUPON_PRICE_TOO_LOW"
    expected = 53_306
    quote = await quote_order(**upgrade_terms(buyer), coupon_code=allowed["code"])
    assert quote == {"amount_fen": expected, "list_price_fen": 66_633, "upgrade": True}
    order = await create_order(**upgrade_terms(buyer), coupon_code=allowed["code"],
                               expected_amount_fen=expected, request_key=uuid4().hex)
    await price_fields(order, (66_633, 33_467, 669, 4_264))
    await settle_payment("test", paid_receipt(order).model_copy(update={"paid_at": clock[0]}))
    async with get_db_session() as db:
        term = await db.get(BillingSubscription, queued["id"])
        assert utc(term.starts_at) == add_months(clock[0], 1)
        assert utc(term.ends_at) - utc(term.starts_at) == length


async def test_paid_pro_has_only_one_upgrade_checkout_and_refund_waits_for_resolution(payment_adapter, monkeypatch):
    platform, reseller, buyer, original, clock = await paid_pro(monkeypatch)
    clock[0] += timedelta(days=1)
    terms = upgrade_terms(buyer)
    order = await create_order(**terms, request_key=uuid4().hex)
    assert (await create_order(**terms, request_key=uuid4().hex))["id"] == order["id"]
    coupon = await offer(platform, reseller, plan_id="max", bps=500)
    with pytest.raises(BillingError) as held:
        await create_order(**terms, coupon_code=coupon["code"], request_key=uuid4().hex)
    assert held.value.code == "UPGRADE_IN_PROGRESS"
    with pytest.raises(BillingError) as refund:
        await quote_refund(original["id"])
    assert refund.value.code == "REFUND_UPGRADE_PENDING"


@pytest.mark.parametrize(("remaining", "price", "settlement", "fee", "invoice", "commission", "minimum"), [
    (Decimal(1), 50_000, 25_200, 504, 4_000, 20_296, 28_000),
    (Decimal(1) / 30, 98_237, 49_173, 983, 7_859, 40_222, 54_600),
    (Decimal(0), 99_900, 50_000, 1_000, 7_992, 40_908, 55_500),
])
def test_upgrade_pricing_checkpoints(monkeypatch, remaining, price, settlement, fee, invoice, commission, minimum):
    pro, maximum = (plan_catalog().plan(name) for name in ("pro", "max"))
    order = upgrade_price(pro, maximum, 49_900, remaining)
    assert (order.list_price_fen, order.amount_fen, order.settlement_price_fen,
            order.payment_fee_fen, order.invoicing_fee_fen) == (price, price, settlement, fee, invoice)
    assert price - settlement - fee - invoice == commission
    if remaining == 0:
        assert order == subscription_price(maximum, "monthly")

    monkeypatch.setattr("billing.order_prices.discounted_price", lambda *_: minimum)
    assert upgrade_price(pro, maximum, 49_900, remaining, 100).amount_fen == minimum
    monkeypatch.setattr("billing.order_prices.discounted_price", lambda *_: minimum - 1)
    with pytest.raises(BillingError) as refused:
        upgrade_price(pro, maximum, 49_900, remaining, 100)
    assert refused.value.code == "RESELLER_COUPON_PRICE_TOO_LOW"


@pytest.mark.parametrize("hundredth", range(101))
def test_upgrade_commission_and_floor_across_full_term(hundredth):
    pro, maximum = (plan_catalog().plan(name) for name in ("pro", "max"))
    remaining = Decimal(hundredth) / 100
    order = upgrade_price(pro, maximum, 49_900, remaining)
    assert order.amount_fen - order.settlement_price_fen - order.payment_fee_fen - order.invoicing_fee_fen <= 40_908
    with pytest.raises(BillingError) as refused:
        upgrade_price(pro, maximum, 49_900, remaining, 9_999)
    assert refused.value.code == "RESELLER_COUPON_PRICE_TOO_LOW"


def test_upgrade_commission_preserves_the_known_rounding_bound():
    pro, maximum = (plan_catalog().plan(name) for name in ("pro", "max"))
    order = upgrade_price(pro, maximum, 27_500, Decimal(1) / 28)
    assert (order.amount_fen, order.settlement_price_fen, order.payment_fee_fen,
            order.invoicing_fee_fen) == (98_918, 49_114, 982, 7_913)
    assert order.amount_fen - order.settlement_price_fen - order.payment_fee_fen - order.invoicing_fee_fen <= 40_909


@pytest.mark.parametrize("payment_timing", ["before_midnight", "after_midnight", "after_reservation", "missing", "legacy"])
async def test_upgrade_settlement_uses_signed_payment_time(payment_adapter, monkeypatch, payment_timing):
    _, _, buyer, original, clock = await paid_pro(monkeypatch)
    workspace_id = buyer["default_workspace_id"]
    opened = (clock[0] + timedelta(days=2)).replace(hour=15, minute=50, second=0, microsecond=0)
    if payment_timing == "after_reservation":
        opened -= timedelta(hours=1)
    boundary = opened.replace(hour=16, minute=0)
    assert boundary.tzinfo == timezone.utc
    clock[0] = opened
    order = await create_order(**upgrade_terms(buyer), request_key=uuid4().hex)
    if payment_timing == "legacy":
        async with get_db_session() as db:
            row = await db.get(PaymentOrder, order["id"])
            row.product = {key: value for key, value in row.product.items() if key != "upgrade_expires_at"}
    clock[0] = boundary + timedelta(hours=1)
    with pytest.raises(BillingError) as stale:
        await continue_order(workspace_id=workspace_id, user_id=buyer["id"], order_id=order["id"])
    assert stale.value.code == "PAYMENT_PRICE_CHANGED"
    paid_at = {
        "before_midnight": boundary - timedelta(seconds=1),
        "after_midnight": boundary,
        "after_reservation": opened + timedelta(minutes=30),
        "missing": None,
        "legacy": boundary - timedelta(seconds=1),
    }[payment_timing]
    receipt = paid_receipt(order).model_copy(update={"paid_at": paid_at})
    result = await settle_payment("test", receipt)
    assert (await settle_payment("test", receipt))["duplicate"]
    async with get_db_session() as db:
        row = await db.get(PaymentOrder, order["id"])
        term = await active_subscription(db, workspace_id, clock[0])
        assert row.provider_payment_id == receipt.payment_id
        assert (utc(row.paid_at) if row.paid_at else None) == paid_at
        if payment_timing == "before_midnight":
            assert not result.get("reconcile_required") and term.order_id == order["id"]
            assert utc(term.starts_at) == paid_at
        else:
            assert result["reconcile_required"] and row.cancellation_reason == "upgrade_payment_review"
            assert term.order_id == original["id"] and row.checkout_url is None
            assert await db.get(ResellerCommission, order["id"]) is None
async def test_abandoned_upgrade_can_be_requoted_and_no_longer_blocks_refund(payment_adapter, monkeypatch):
    _, _, buyer, original, clock = await paid_pro(monkeypatch)
    clock[0] += timedelta(days=1)
    first = await create_order(**upgrade_terms(buyer), request_key=uuid4().hex)
    clock[0] += timedelta(days=1)
    repriced = await quote_order(**upgrade_terms(buyer))
    second = await create_order(**upgrade_terms(buyer), request_key=uuid4().hex)
    assert second["id"] != first["id"] and second["amount_fen"] == repriced["amount_fen"] > first["amount_fen"]
    clock[0] += timedelta(minutes=30)
    assert (await quote_refund(original["id"]))["refund_fen"] > 0
    async with get_db_session() as db:
        assert (await db.get(PaymentOrder, first["id"])).status == "cancelled"
        assert (await db.get(PaymentOrder, second["id"])).status == "cancelled"
