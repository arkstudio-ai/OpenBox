"""Prices and fees recorded at checkout, expressed in integer fen."""
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from billing.plans import Plan
from billing.service import BillingError

INVOICE_FEE_RATE = Decimal("0.08")
MIN_TOPUP_DISCOUNT_BPS = 500


def fen(amount: Decimal) -> int:
    return int(amount.to_integral_value(rounding=ROUND_HALF_UP))


def discounted_price(list_price_fen: int, discount_bps: int) -> int:
    return fen(Decimal(list_price_fen) * (10_000 - discount_bps) / 10_000)


@dataclass(frozen=True)
class OrderPrice:
    list_price_fen: int
    amount_fen: int
    settlement_price_fen: int | None
    payment_fee_fen: int | None
    invoicing_fee_fen: int


def require_minimum_price(amount_fen: int, minimum_fen: int) -> None:
    if amount_fen < minimum_fen:
        raise BillingError("RESELLER_COUPON_PRICE_TOO_LOW", "Coupon brings the total below the minimum price")


def subscription_minimum_fen(settlement_price_fen: int, payment_fee_fen: int) -> int:
    total = Decimal(settlement_price_fen + payment_fee_fen)
    return int((total / (1 - INVOICE_FEE_RATE) / 100).to_integral_value(rounding=ROUND_CEILING)) * 100


def subscription_price(plan: Plan, cycle: str, discount_bps: int = 0) -> OrderPrice:
    list_price = plan.prices_fen[cycle]
    amount = discounted_price(list_price, discount_bps)
    settlement, fee = plan.settlement_price_fen, plan.payment_fee_fen
    if discount_bps:
        if settlement is None or fee is None:
            raise BillingError("RESELLER_COUPON_UNAVAILABLE", "This plan has no reseller pricing")
        require_minimum_price(amount, subscription_minimum_fen(settlement, fee))
    return OrderPrice(list_price, amount, settlement, fee, fen(Decimal(amount) * INVOICE_FEE_RATE))


def upgrade_price(source: Plan, target: Plan, paid_fen: int, remaining: Decimal,
                  discount_bps: int = 0) -> OrderPrice:
    list_price = fen(Decimal(target.prices_fen["monthly"]) - Decimal(paid_fen) * remaining)
    settlement = fen(Decimal(target.settlement_price_fen - source.settlement_price_fen) * remaining)
    fee = fen(Decimal(target.payment_fee_fen - source.payment_fee_fen) * remaining)
    if min(settlement, fee) < 0 or list_price < 1:
        raise BillingError("UPGRADE_UNAVAILABLE", "This subscription price cannot be credited toward an upgrade")
    amount = discounted_price(list_price, discount_bps)
    minimum = Decimal(settlement) * Decimal("1.02") / (1 - INVOICE_FEE_RATE) / 100
    require_minimum_price(amount, max(1, int(minimum.to_integral_value(rounding=ROUND_CEILING)) * 100))
    return OrderPrice(list_price, amount, settlement, fee, fen(Decimal(amount) * INVOICE_FEE_RATE))


def topup_price(list_price: int, discount_bps: int = 0) -> OrderPrice:
    if not discount_bps:
        return OrderPrice(list_price, list_price, list_price, 0, 0)
    if discount_bps < MIN_TOPUP_DISCOUNT_BPS:
        raise BillingError("RESELLER_TOPUP_DISCOUNT_TOO_SMALL", "Top-up coupons must give at least 5% off")
    amount = discounted_price(list_price, discount_bps)
    platform_rate = Decimal("0.51")
    minimum = int((Decimal(list_price) * platform_rate).to_integral_value(rounding=ROUND_CEILING))
    require_minimum_price(amount, minimum)
    settlement = fen(Decimal(list_price) / 2)
    return OrderPrice(list_price, amount, settlement, minimum - settlement, 0)
