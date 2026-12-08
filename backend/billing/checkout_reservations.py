"""Lifetime of an unpaid coupon or upgrade reservation."""
from datetime import datetime, timedelta

from billing.subscriptions import CHINA, utc
from db.models.billing import PaymentOrder


RESERVATION_TIMEOUT = timedelta(minutes=30)
CLOSED_PAYMENT_REVIEW = "closed_payment_review"


def holds_reservation(order: PaymentOrder) -> bool:
    return bool(order.reseller_coupon_id or (order.product or {}).get("upgrade_from_subscription_id"))


def reservation_deadline(order: PaymentOrder) -> datetime | None:
    if not holds_reservation(order):
        return None
    created = utc(order.created_at)
    deadline = created + RESERVATION_TIMEOUT
    if (order.product or {}).get("upgrade_from_subscription_id"):
        local_midnight = created.astimezone(CHINA).replace(hour=0, minute=0, second=0, microsecond=0)
        deadline = min(deadline, local_midnight + timedelta(days=1))
    return deadline


def reservation_expired(order: PaymentOrder, at: datetime) -> bool:
    deadline = reservation_deadline(order)
    return deadline is not None and utc(at) >= deadline
