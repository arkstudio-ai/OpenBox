"""Accrue commission and redeem the reserved coupon with the payment receipt."""
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from billing.service import BillingError
from core.identifier import generate_id
from db.models.billing import PaymentOrder
from db.models.reseller import (
    Reseller, ResellerCommission, ResellerCoupon, ResellerCouponRedemption, ResellerCustomer,
)
from reseller.attribution import active_reseller, utc

CONFIRMATION_WINDOW = timedelta(days=7)


async def record_paid_sale(db: AsyncSession, order: PaymentOrder) -> None:
    """The caller holds the workspace balance lock, then this acquires tenant/coupon locks."""
    at = utc(order.paid_at)
    reseller = None
    if order.reseller_id is not None:
        reseller = await db.get(Reseller, order.reseller_id, with_for_update=True)
    if order.reseller_coupon_id is not None:
        coupon = await db.get(ResellerCoupon, order.reseller_coupon_id, with_for_update=True)
        if coupon is None or coupon.reseller_id != order.reseller_id:
            raise BillingError("PAYMENT_RECEIPT_CONFLICT", "Order coupon does not belong to its reseller")
        db.add(ResellerCouponRedemption(
            id=generate_id(), coupon_id=coupon.id, order_id=order.id,
            workspace_id=order.workspace_id, redeemed_at=at,
        ))
    if not active_reseller(reseller, at):
        return
    if order.kind == "topup" and order.reseller_coupon_id is None:
        return
    if order.kind not in {"subscription", "topup"}:
        return
    assigned = await db.scalar(select(ResellerCustomer.id).where(
        ResellerCustomer.workspace_id == order.workspace_id,
        ResellerCustomer.reseller_id == reseller.id,
        ResellerCustomer.bound_at <= at,
        ResellerCustomer.released_at.is_(None),
    ))
    if assigned is None:
        return
    costs = (order.settlement_price_fen, order.payment_fee_fen, order.invoicing_fee_fen)
    if any(cost is None for cost in costs):
        return  # Legacy receipts may lack a complete pricing snapshot.
    amount = order.amount_fen - sum(costs)
    if amount < 0:
        raise BillingError("PAYMENT_RECEIPT_CONFLICT", "Commission snapshot implies a negative amount")
    db.add(ResellerCommission(
        order_id=order.id, reseller_id=reseller.id, sales_member_id=order.reseller_sales_member_id,
        amount_fen=amount, status="pending", paid_at=at, available_at=at + CONFIRMATION_WINDOW,
    ))


async def advance_commissions(db: AsyncSession, reseller_id: str, at: datetime) -> None:
    """Materialize maturity when a commission list or statement is requested."""
    await db.execute(update(ResellerCommission).where(
        ResellerCommission.reseller_id == reseller_id,
        ResellerCommission.status == "pending",
        ResellerCommission.available_at <= at,
    ).values(status="available").execution_options(synchronize_session="fetch"))


def commission_view(row: ResellerCommission, *, at: datetime | None = None) -> dict:
    status = row.status
    if at is not None and status == "pending" and utc(row.available_at) <= at:
        status = "available"
    return {
        "order_id": row.order_id, "reseller_id": row.reseller_id, "sales_member_id": row.sales_member_id,
        "amount_fen": row.amount_fen, "status": status, "paid_at": row.paid_at,
        "available_at": row.available_at, "settled_at": row.settled_at, "reversed_at": row.reversed_at,
    }
