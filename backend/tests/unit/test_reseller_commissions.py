"""Commission snapshots, coupon redemption and payment atomicity."""
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from billing.payments import settle_payment
from billing.service import now
from db.base import get_db_session
from db.models.billing import BillingSubscription, CreditLedger, PaymentOrder
from db.models.reseller import ResellerCommission, ResellerCouponRedemption
from reseller.attribution import utc
from reseller.commissions import advance_commissions
from tests.unit.test_admin_resellers import account, client_for
from tests.unit.test_reseller_attribution import new_reseller, seed_customer
from tests.unit.test_reseller_checkout import checkout, offer, paid_receipt, payment_adapter  # noqa: F401


@pytest.mark.parametrize(("plan_id", "bps", "cash", "commission"), [
    ("pro", None, 49_900, 20_612),
    ("pro", 2004, 39_900, 11_412),
    ("pro", 4008, 29_900, 2_212),
    ("pro", 4489, 27_500, 4),
    ("max", None, 99_900, 40_908),
])
async def test_subscription_first_order_and_renewal_use_the_same_price_snapshot(
    payment_adapter, plan_id, bps, cash, commission,
):
    platform = await account()
    reseller, _ = await new_reseller(platform, roles=())
    buyer = await seed_customer(reseller, None, now())
    for _ in range(2):
        coupon = await offer(platform, reseller, plan_id=plan_id, bps=bps) if bps else None
        order = await checkout(buyer, coupon["code"] if coupon else None, plan_id=plan_id)
        assert order["amount_fen"] == cash
        receipt = paid_receipt(order)
        assert not (await settle_payment("test", receipt))["duplicate"]
        assert (await settle_payment("test", receipt))["duplicate"]
        async with get_db_session() as db:
            row = await db.get(ResellerCommission, order["id"])
            assert (row.reseller_id, row.amount_fen, row.status) == (reseller, commission, "pending")
            assert utc(row.available_at) - utc(row.paid_at) == timedelta(days=7)
            count = await db.scalar(select(func.count()).select_from(ResellerCouponRedemption).where(
                ResellerCouponRedemption.order_id == order["id"],
            ))
            assert count == int(coupon is not None)


@pytest.mark.parametrize(("bps", "commission"), [(500, 44_000), (2000, 29_000), (4000, 9_000), (None, None)])
async def test_topup_profit_requires_a_reseller_coupon(payment_adapter, bps, commission):
    platform = await account()
    reseller, _ = await new_reseller(platform, roles=())
    buyer = await seed_customer(reseller, None, now())
    await settle_payment("test", paid_receipt(await checkout(buyer)))
    coupon = await offer(platform, reseller, scope="topup", bps=bps) if bps else None
    order = await checkout(buyer, coupon["code"] if coupon else None, amount=100_000)
    await settle_payment("test", paid_receipt(order))
    async with get_db_session() as db:
        row = await db.get(ResellerCommission, order["id"])
        assert (row.amount_fen if row else None) == commission


async def test_expired_attribution_and_direct_payment_do_not_accrue_commission(payment_adapter):
    platform, direct = await account(), await account()
    reseller, _ = await new_reseller(platform, roles=())
    buyer = await seed_customer(reseller, None, now())
    coupon = await offer(platform, reseller)
    attributed = await checkout(buyer, coupon["code"])
    direct_order = await checkout(direct)
    async with client_for(platform["id"]) as client:
        assert (await client.post(f"/api/admin/resellers/{reseller}/terminate")).status_code == 200
    for order in (attributed, direct_order):
        await settle_payment("test", paid_receipt(order))
    async with get_db_session() as db:
        for order in (attributed, direct_order):
            assert await db.get(ResellerCommission, order["id"]) is None
        used = await db.scalar(select(ResellerCouponRedemption).where(
            ResellerCouponRedemption.coupon_id == coupon["id"],
        ))
        assert (used.coupon_id, used.order_id) == (coupon["id"], attributed["id"])


async def test_receipt_rolls_back_subscription_credit_coupon_and_commission(payment_adapter, monkeypatch):
    from billing import payments

    platform = await account()
    reseller, _ = await new_reseller(platform, roles=())
    buyer = await seed_customer(reseller, None, now())
    coupon = await offer(platform, reseller)
    order = await checkout(buyer, coupon["code"])
    receipt = paid_receipt(order)
    record_sale = payments.record_paid_sale

    async def interrupted(db, saved_order):
        await record_sale(db, saved_order)
        await db.flush()
        raise RuntimeError("synthetic failure after write")

    with monkeypatch.context() as scoped:
        scoped.setattr(payments, "record_paid_sale", interrupted)
        with pytest.raises(RuntimeError, match="synthetic failure"):
            await settle_payment("test", receipt)
    rows = (
        (CreditLedger, CreditLedger.workspace_id == buyer["default_workspace_id"]),
        (BillingSubscription, BillingSubscription.order_id == order["id"]),
        (ResellerCommission, ResellerCommission.order_id == order["id"]),
        (ResellerCouponRedemption, ResellerCouponRedemption.order_id == order["id"]),
    )
    async with get_db_session() as db:
        assert (await db.get(PaymentOrder, order["id"])).status == "pending"
        for row_type, scope in rows:
            assert await db.scalar(select(func.count()).select_from(row_type).where(scope)) == 0
    await settle_payment("test", receipt)
    async with get_db_session() as db:
        for row_type, scope in rows:
            assert await db.scalar(select(func.count()).select_from(row_type).where(scope)) == 1


async def test_maturity_only_advances_pending_rows_at_the_seven_day_boundary(payment_adapter):
    platform = await account()
    reseller, _ = await new_reseller(platform, roles=())
    buyer = await seed_customer(reseller, None, now())
    order = await checkout(buyer)
    await settle_payment("test", paid_receipt(order))
    async with get_db_session() as db:
        row = await db.get(ResellerCommission, order["id"])
        maturity = utc(row.available_at)
        await advance_commissions(db, reseller, maturity - timedelta(microseconds=1))
        assert row.status == "pending"
        await advance_commissions(db, reseller, maturity)
        assert row.status == "available"
        row.status = "reversed"
        await db.flush()
        await advance_commissions(db, reseller, maturity + timedelta(days=1))
        assert row.status == "reversed"
