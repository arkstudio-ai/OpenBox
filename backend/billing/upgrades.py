"""Eligibility and reservation for immediate paid Pro-to-Max upgrades."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from billing.plans import Plan
from billing.service import BillingError
from billing.subscriptions import CHINA, active_subscription, utc
from db.models.billing import BillingRefund, PaymentOrder
from reseller.coupons import CONFIRMED_COUPON_CLOSE

CONFIRMED_UPGRADE_CLOSE = "confirmed_upgrade_close"


@dataclass(frozen=True)
class Upgrade:
    subscription_id: str
    source: Plan
    paid_fen: int
    remaining: Decimal


async def upgrade_offer(db: AsyncSession, workspace_id: str, source: Plan, target: Plan,
                        at: datetime, *, required: bool) -> Upgrade | None:
    current = await active_subscription(db, workspace_id, at) if target.id == "max" else None
    if current is None or current.plan_id != "pro" or current.cycle != "monthly" or current.order_id is None:
        if required:
            raise BillingError("UPGRADE_UNAVAILABLE", "An active paid Pro subscription is required")
        return None
    if target.prices_fen["monthly"] <= source.prices_fen["monthly"] or any(cost is None for cost in (
        source.settlement_price_fen, target.settlement_price_fen, source.payment_fee_fen, target.payment_fee_fen,
    )):
        if required:
            raise BillingError("UPGRADE_UNAVAILABLE", "Upgrade pricing is unavailable for this plan")
        return None
    original = await db.get(PaymentOrder, current.order_id)
    if original is None or original.status != "paid":
        if required:
            raise BillingError("UPGRADE_UNAVAILABLE", "The source plan has no paid order")
        return None
    if await db.get(BillingRefund, original.id) is not None:
        raise BillingError("UPGRADE_REFUND_PENDING", "Resolve the source order's refund before upgrading")
    local_start = utc(current.starts_at).astimezone(CHINA).date()
    local_end = utc(current.ends_at).astimezone(CHINA).date()
    today = utc(at).astimezone(CHINA).date()
    duration = max(1, (local_end - local_start).days)
    remaining = Decimal(max(0, (local_end - today).days)) / duration
    return Upgrade(current.id, source, original.amount_fen, remaining)


async def find_open_upgrade(db: AsyncSession, workspace_id: str, subscription_id: str) -> PaymentOrder | None:
    return await db.scalar(select(PaymentOrder).where(
        PaymentOrder.workspace_id == workspace_id, PaymentOrder.kind == "subscription",
        PaymentOrder.status.in_(("pending", "cancelled")),
        PaymentOrder.cancellation_reason.is_distinct_from(CONFIRMED_UPGRADE_CLOSE),
        PaymentOrder.cancellation_reason.is_distinct_from(CONFIRMED_COUPON_CLOSE),
        type_coerce(PaymentOrder.product, JSON)["upgrade_from_subscription_id"].as_string() == subscription_id,
    ).order_by(PaymentOrder.created_at.desc()).limit(1))
