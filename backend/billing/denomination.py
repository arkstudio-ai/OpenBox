"""Convert between video credits and the CNY amounts in price lists and /v1."""

from dataclasses import replace
from decimal import Decimal, InvalidOperation

ONE = Decimal(1)


def read_ratio(value) -> Decimal:
    try:
        ratio = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Video credit denomination must be a positive integer") from None
    if not ratio.is_finite() or ratio <= 0 or ratio != ratio.to_integral_value():
        raise ValueError("Video credit denomination must be a positive integer")
    return ratio


def video_ratio(rates: dict | None = None) -> Decimal:
    if rates is None:
        from billing.pricing import base_catalogue
        rates = base_catalogue()
    return read_ratio(rates.get("credits_per_cny", ONE))


def snapshot_ratio(snapshot: dict | None) -> Decimal:
    return read_ratio((snapshot or {}).get("credits_per_cny", ONE))


async def tool_credit_ratio(session_id: str | None) -> Decimal:
    """Divisor for current model-visible credit amounts."""
    if not session_id:
        return ONE
    from billing.partner import is_partner_session
    from db.base import get_db_session

    async with get_db_session() as db:
        return video_ratio() if await is_partner_session(db, session_id) else ONE


async def present_tool_credits(
    value: str | Decimal | None, session_id: str | None, *, usage_key: str | None = None,
    recorded_ratio: Decimal | str | None = None,
) -> str | None:
    """Show partner amounts in CNY, including replays of pre-conversion usage."""
    if value is None:
        return None
    if session_id:
        from sqlalchemy import select

        from billing.partner import is_partner_session
        from db.base import get_db_session
        from db.models.billing import UsageEvent

        async with get_db_session() as db:
            if await is_partner_session(db, session_id):
                ratio = None
                if usage_key:
                    ratio = await db.scalar(select(UsageEvent.credits_per_cny).where(
                        UsageEvent.idempotency_key == usage_key,
                    ))
                amount = Decimal(value) / (ratio or (read_ratio(recorded_ratio) if recorded_ratio else video_ratio()))
                return format(amount.normalize(), "f")
    return value if isinstance(value, str) else format(value.normalize(), "f")


def video_quote(price, ratio: Decimal):
    """Convert a CNY quote to video credits, leaving costs and rate fields in CNY."""
    return replace(price, credits=price.credits * ratio if price.credits is not None else None,
                   snapshot={**price.snapshot, "credits_per_cny": str(ratio)})


def rebase_video_quote(price, ratio: Decimal):
    original = snapshot_ratio(price.snapshot)
    if ratio == original:
        return price
    amount = price.credits / original if price.credits is not None else None
    return video_quote(replace(price, credits=amount), ratio)


def check_deployment_denomination(*, expected_ratio: int | None = None) -> None:
    from billing.plans import plan_catalog
    from billing.pricing import bundled_catalogue

    installed_ratio = read_ratio(expected_ratio) if expected_ratio is not None else video_ratio(bundled_catalogue())
    if video_ratio() != installed_ratio or read_ratio(plan_catalog().topup.credits_per_yuan) != installed_ratio:
        raise RuntimeError(
            f"Video balances use {installed_ratio} credits per CNY. Configure matching "
            "credits_per_cny in BILLING_RATES_FILE and topup.credits_per_yuan in BILLING_PLANS_FILE."
        )
