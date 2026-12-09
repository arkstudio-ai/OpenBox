"""Credit accounting for paid calls made outside the guided Agent turn."""
from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager

from sqlalchemy import select, text

from billing import media, pricing
from billing.gpt_quota import GPTQuotaExceeded
from billing.meter import VIDEO
from billing.service import BillingError, billing_mode
from db.base import get_db_session
from db.models.billing import UsageEvent
from light.mode import LightError


def billing_error(exc: BillingError) -> LightError:
    if isinstance(exc, GPTQuotaExceeded):
        return LightError(exc.code, str(exc), 402, reset_at=exc.reset_at)
    return LightError(exc.code, str(exc), 402 if exc.code == "INSUFFICIENT_CREDITS" else 503)


@asynccontextmanager
async def once(key: str):
    """Share one paid content request across concurrent API workers."""
    async with media._workspace_lock(key), get_db_session() as db:
        if db.bind.dialect.name == "postgresql":
            number = int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big", signed=True)
            await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": number})
        yield


async def metered(key: str) -> bool:
    if billing_mode() == "off":
        return True
    async with get_db_session() as db:
        status = await db.scalar(select(UsageEvent.status).where(UsageEvent.idempotency_key == key))
        return status == "charged" if billing_mode() == "enforce" else status in {"charged", "shadow"}


@asynccontextmanager
async def admit(user_workspace: str, session: str | None, price: media.MediaQuote, step: str, *,
                user: str, already_admitted: bool = False):
    """Hold ``price`` while the body calls the provider; yields the ``media.Hold`` the body's ``settle(hold=...)`` consumes.

    No billing lock is held across the provider call (``media.hold_call``).
    ``already_admitted`` settles an output an earlier attempt already produced, without a new admission.
    """
    if billing_mode() == "enforce" and price.credits is None and not already_admitted:
        raise LightError("MODEL_UNPRICED", "This service has no configured credit price.", 503)
    try:
        async with media.hold_call(session, workspace_id=user_workspace, user_id=user, price=price, step=step,
                                   already_admitted=already_admitted) as hold:
            yield hold
    except BillingError as exc:
        raise billing_error(exc) from exc


def tts_quote(model: str, usage: dict) -> media.MediaQuote:
    price = pricing.quote(model, pricing.normalize_usage(usage), meter=VIDEO)
    return media.MediaQuote(model, "voice_synthesis", 0, price.credits, price.snapshot, price.cost)
