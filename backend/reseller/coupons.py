"""Coupon eligibility and order reservations."""
from datetime import datetime, timedelta
from typing import Annotated

from pydantic import StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.service import BillingError
from db.models.billing import PaymentOrder
from db.models.reseller import ResellerCoupon, ResellerCouponRedemption, ResellerMember
from reseller.attribution import utc

CouponCode = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9_-]{1,64}$")]
CONFIRMED_COUPON_CLOSE = "confirmed_coupon_close"


async def find_coupon(db: AsyncSession, code: str) -> ResellerCoupon:
    coupon = await db.scalar(select(ResellerCoupon).where(ResellerCoupon.code == code))
    if coupon is None:
        raise BillingError("RESELLER_COUPON_UNAVAILABLE", "Coupon is unavailable")
    return coupon


async def checkout_reservation(
    db: AsyncSession, coupon: ResellerCoupon, *, at: datetime, kind: str, plan_id: str | None,
    preview: bool = False,
) -> PaymentOrder | None:
    # Call after locking the workspace balance and the reseller's attribution.
    # Keeping the coupon locked until commit makes the reservation global.
    if not preview:
        await db.refresh(coupon, with_for_update=True)
    starts, expires = utc(coupon.valid_from), utc(coupon.expires_at)
    if coupon.status != "active" or not starts <= at < expires:
        raise BillingError("RESELLER_COUPON_UNAVAILABLE", "Coupon is unavailable")
    if coupon.scope != kind or coupon.plan_id is not None and coupon.plan_id != plan_id:
        raise BillingError("RESELLER_COUPON_WRONG_PRODUCT", "Coupon does not apply to this purchase")
    if kind == "topup" and expires - starts > timedelta(days=30):
        raise BillingError("RESELLER_COUPON_DURATION", "Top-up coupons can be valid for at most 30 days")
    if coupon.issuer_member_id is not None:
        issuer = await db.get(ResellerMember, coupon.issuer_member_id)
        if issuer is not None and issuer.role == "sales" and coupon.discount_bps > issuer.max_discount_bps:
            raise BillingError("RESELLER_COUPON_SALES_LIMIT", "Coupon exceeds the salesperson's discount limit")
    if await db.scalar(select(ResellerCouponRedemption.id).where(ResellerCouponRedemption.coupon_id == coupon.id)):
        raise BillingError("RESELLER_COUPON_USED", "Coupon has already been used")
    reservation = await db.scalar(select(PaymentOrder).where(
        PaymentOrder.reseller_coupon_id == coupon.id,
        PaymentOrder.cancellation_reason.is_distinct_from(CONFIRMED_COUPON_CLOSE),
    ).order_by(PaymentOrder.created_at.desc()).limit(1))
    if reservation is not None and reservation.status == "paid":
        raise BillingError("RESELLER_COUPON_USED", "Coupon has already been used")
    return reservation
