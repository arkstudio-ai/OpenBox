"""Quote and reconcile platform-authorized subscription refunds."""
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import Numeric, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.denomination import video_ratio
from billing.meter import GPT, VIDEO
from billing.order_prices import fen
from billing.plans import subscription_gpt_allowance
from billing.payments import close_expired_upgrade
from billing.providers import get_provider
from billing.service import BillingError, lock_balance, now, post_ledger
from billing.subscriptions import allowance_period, utc
from billing.upgrades import find_open_upgrade
from core.identifier import ascending
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.billing import BillingRefund, BillingSubscription, CreditLedger, PaymentOrder, UsageEvent
from db.models.reseller import ResellerCommission
from db.models.voice import VoiceCall

REFUND_WINDOW = timedelta(days=7)
# Alipay can report no refund while a just-submitted request is still processing.
REFUND_QUERY_DELAY = timedelta(seconds=10)


def _fraction(value: Decimal, total: Decimal) -> Decimal:
    return min(Decimal(1), max(Decimal(0), value / total)) if total > 0 else Decimal(0)


async def _load_order(db: AsyncSession, order_id: str) -> PaymentOrder:
    order = await db.get(PaymentOrder, order_id)
    if order is None:
        raise BillingError("PAYMENT_ORDER_NOT_FOUND", "Order not found")
    if order.kind != "subscription":
        raise BillingError("REFUND_TOPUP_UNSUPPORTED", "Top-up orders do not support refunds")
    if order.status != "paid" or order.paid_at is None or order.provider_payment_id is None:
        raise BillingError("REFUND_NOT_PAID", "Only paid subscription orders can be refunded")
    return order


async def _subscription(db: AsyncSession, order: PaymentOrder) -> BillingSubscription:
    term = await db.scalar(select(BillingSubscription).where(
        BillingSubscription.order_id == order.id,
        BillingSubscription.workspace_id == order.workspace_id,
    ))
    if term is None:
        raise BillingError("REFUND_NO_SUBSCRIPTION", "The purchased subscription could not be found")
    return term


def _require_eligible(order: PaymentOrder, term: BillingSubscription, at: datetime) -> None:
    if at >= utc(order.paid_at) + REFUND_WINDOW:
        raise BillingError("REFUND_WINDOW_EXPIRED", "The seven-day refund window has ended")
    if term.cancelled_at is not None or utc(term.ends_at) <= at:
        raise BillingError("REFUND_SUBSCRIPTION_ENDED", "The purchased subscription has already ended")


async def _video_grant_and_spend(
    db: AsyncSession, term: BillingSubscription, at: datetime,
) -> tuple[Decimal, Decimal]:
    start = utc(term.starts_at)
    end = min(utc(term.ends_at), at)
    if term.cancelled_at is not None:
        end = min(end, utc(term.cancelled_at))
    if end < start:
        return Decimal(0), Decimal(0)
    ratio = video_ratio()
    native_amount = CreditLedger.amount * ratio / CreditLedger.credits_per_cny
    in_term = (
        CreditLedger.workspace_id == term.workspace_id, CreditLedger.meter == VIDEO,
        CreditLedger.created_at >= start, CreditLedger.created_at <= end,
    )
    granted = await db.scalar(select(func.coalesce(func.sum(native_amount), 0)).where(
        *in_term, CreditLedger.kind == "allowance", CreditLedger.reference_id == term.id,
    ))
    used = await db.scalar(select(func.coalesce(-func.sum(native_amount), 0)).where(
        *in_term, CreditLedger.kind == "usage",
    ))
    return Decimal(granted), Decimal(used)


async def held_video_credits(db: AsyncSession, workspace_id: str, *, excluding: str | None = None) -> Decimal:
    """Video credits pending refunds hold out of the wallet; ``excluding`` names an order being requoted."""
    receipts = (await db.execute(select(BillingRefund, BillingSubscription).join(
        BillingSubscription, BillingSubscription.order_id == BillingRefund.order_id,
    ).where(BillingSubscription.workspace_id == workspace_id, BillingRefund.completed_at.is_(None),
            *((BillingRefund.order_id != excluding,) if excluding else ())))).all()
    total = Decimal(0)
    for receipt, term in receipts:
        held = receipt.quote.get("held_video_credits")
        if held is None:
            # Refunds initiated before the hold was introduced keep their original amount.
            grant, used = await _video_grant_and_spend(db, term, utc(receipt.requested_at))
            total += max(grant - used, Decimal(0))
        else:
            total += Decimal(held)
    return total


async def refund_pending_for_term(db: AsyncSession, term: BillingSubscription) -> bool:
    refund = await db.get(BillingRefund, term.order_id) if term.order_id else None
    return refund is not None and refund.completed_at is None


async def require_gpt_entitlement(db: AsyncSession, term: BillingSubscription) -> None:
    if await refund_pending_for_term(db, term):
        raise BillingError("REFUND_IN_PROGRESS", "This subscription's GPT quota is reserved for a pending refund")


async def _require_settled_usage(db: AsyncSession, term: BillingSubscription, at: datetime) -> None:
    if not utc(term.starts_at) <= at < utc(term.ends_at):
        return  # A prepaid future term has not provided any entitlements.
    from billing.media import HOLD_WINDOW, workspace_in_flight

    recent = at - HOLD_WINDOW
    pending_model = await db.scalar(select(UsageEvent.id).where(
        UsageEvent.workspace_id == term.workspace_id,
        UsageEvent.status == "pending", UsageEvent.created_at >= recent,
    ).limit(1))
    # A call left "active" by a crashed worker is closed and billed by the
    # stale-call sweep (voice.calls.finish_stale); like every other hold here
    # it stops blocking refunds after HOLD_WINDOW even if the sweep never ran.
    pending_voice = await db.scalar(select(VoiceCall.id).where(
        VoiceCall.workspace_id == term.workspace_id,
        or_((VoiceCall.status == "active") & (VoiceCall.started_at >= recent), (
            (VoiceCall.ended_at >= recent)
            & (cast(VoiceCall.estimated_yuan, Numeric) > 0)
            & ~exists(select(UsageEvent.id).where(UsageEvent.idempotency_key == "voice:" + VoiceCall.id))
        )),
    ).limit(1))
    if pending_model or pending_voice or await workspace_in_flight(db, term.workspace_id) > 0:
        raise BillingError("REFUND_USAGE_PENDING", "Wait for the workspace's in-flight usage to settle before refunding")


async def _gpt_fraction(db: AsyncSession, term: BillingSubscription, at: datetime) -> Decimal:
    limit = subscription_gpt_allowance(term.plan)
    start = utc(term.starts_at)
    end = min(utc(term.ends_at), at)
    used_ratio = Decimal(0)
    while limit > 0 and start < end:
        _, reset = allowance_period(start, "weekly")
        used = await db.scalar(select(func.coalesce(func.sum(UsageEvent.credits), 0)).where(
            UsageEvent.workspace_id == term.workspace_id,
            UsageEvent.meter == GPT,
            UsageEvent.status.in_(("charged", "shadow")),
            UsageEvent.created_at >= start,
            UsageEvent.created_at < min(reset, end),
        ))
        used_ratio = max(used_ratio, _fraction(Decimal(used), limit))
        start = reset
    return used_ratio


async def _calculate(db: AsyncSession, order: PaymentOrder, term: BillingSubscription, at: datetime) -> dict:
    _require_eligible(order, term, at)
    if await find_open_upgrade(db, order.workspace_id, term.id) is not None:
        raise BillingError("REFUND_UPGRADE_PENDING", "Resolve the related upgrade checkout before refunding")
    grant, spend = await _video_grant_and_spend(db, term, at)
    start = utc(term.starts_at)
    tick = timedelta(microseconds=1)
    elapsed = Decimal((at - start) // tick)
    duration = Decimal((utc(term.ends_at) - start) // tick)
    ratios = {
        "video": _fraction(spend, grant),
        "gpt": await _gpt_fraction(db, term, at),
        "days": _fraction(elapsed, duration),
    }
    factor = max(ratios, key=ratios.get)
    return {
        "order_id": order.id, "paid_fen": order.amount_fen,
        "refund_fen": fen(Decimal(order.amount_fen) * (1 - ratios[factor])),
        "used_ratios": {name: format(ratio, "f") for name, ratio in ratios.items()},
        "limiting_factor": factor,
        "eligible_until": (utc(order.paid_at) + REFUND_WINDOW).isoformat(),
    }


def _record_view(row: BillingRefund) -> dict:
    return {
        **row.quote, "request_id": row.request_id, "requested_at": utc(row.requested_at).isoformat(),
        "status": "refunded" if row.completed_at is not None else "pending",
        "refunded_at": utc(row.completed_at).isoformat() if row.completed_at is not None else None,
        "reclaimed_video_credits": str(row.reclaimed_video_credits) if row.reclaimed_video_credits is not None else None,
    }


async def quote_refund(order_id: str) -> dict:
    async with get_db_session() as db:
        order = await _load_order(db, order_id)
        term = await _subscription(db, order)
    await close_expired_upgrade(order.workspace_id, term.id)
    async with get_db_session() as db:
        order = await _load_order(db, order_id)
        existing = await db.get(BillingRefund, order.id)
        if existing is not None:
            return _record_view(existing)
        return {**await _calculate(db, order, await _subscription(db, order), now()), "status": "quote"}


def _provider_details(order: PaymentOrder, refund: BillingRefund) -> dict:
    return {"order_id": order.id, "payment_id": order.provider_payment_id,
            "request_id": refund.request_id, "amount_fen": refund.amount_fen}


async def _confirmed_refund(order: PaymentOrder, refund: BillingRefund) -> bool:
    query = getattr(get_provider(order.provider), "query_refund", None)
    if not callable(query):
        raise BillingError("REFUND_PROVIDER_UNSUPPORTED", "This payment channel cannot verify a refund")
    result = await query(**_provider_details(order, refund))
    if result is not True and result is not False:
        raise BillingError("PAYMENT_REFUND_UNCONFIRMED", "The refund state could not be confirmed")
    return result


def _require_settled_negative(refund: BillingRefund, at: datetime) -> None:
    if at < utc(refund.requested_at) + REFUND_QUERY_DELAY:
        raise BillingError("PAYMENT_REFUND_UNCONFIRMED", "Check the refund again 10 seconds after the last attempt")


async def _prepare_refund(order_id: str, expected: int, actor_id: str) -> tuple[str, bool]:
    """Record the merchant request to send, and whether the channel already paid it.

    A retry first asks the channel about the recorded request. Unpaid, the
    amount is recalculated from current usage; a changed amount is a new
    merchant request, after the channel has had time to settle the old one.
    The channel is asked outside the wallet lock, so a slow channel does not
    hold up media admissions on the same workspace.
    """
    async with get_db_session() as db:
        order = await _load_order(db, order_id)
        term = await _subscription(db, order)
        recorded = await db.get(BillingRefund, order.id)
    await close_expired_upgrade(order.workspace_id, term.id)
    paid = bool(recorded is not None and recorded.completed_at is None and recorded.provider_confirmed_at is None
                and await _confirmed_refund(order, recorded))
    async with get_db_session() as db:
        order = await _load_order(db, order_id)
        account = await lock_balance(db, order.workspace_id)
        existing = await db.get(BillingRefund, order.id, with_for_update=True)
        if (existing is None) != (recorded is None) or (existing and existing.request_id != recorded.request_id):
            raise BillingError("REFUND_REQUEST_CHANGED", "Review the current refund request")
        if existing is not None and (existing.completed_at is not None or existing.provider_confirmed_at is not None
                                     or paid):
            if paid:
                existing.provider_confirmed_at = now()
            return existing.request_id, True
        at = now()
        term = await _subscription(db, order)
        await _require_settled_usage(db, term, at)
        quote = await _calculate(db, order, term, at)
        amount = quote["refund_fen"]
        if amount > expected or (existing is None and amount != expected):
            raise BillingError("REFUND_PRICE_CHANGED", "Review the current refund amount")
        if not amount:
            raise BillingError("REFUND_NOTHING_REMAINING", "There is no refundable amount")
        provider = get_provider(order.provider)
        if not callable(getattr(provider, "refund_payment", None)):
            raise BillingError("REFUND_PROVIDER_UNSUPPORTED", "This payment channel cannot issue a refund")
        # From this commit the term's remaining video credits and its GPT quota
        # are held for the refund (held_video_credits, require_gpt_entitlement).
        grant, used = await _video_grant_and_spend(db, term, at)
        others = await held_video_credits(db, order.workspace_id, excluding=order.id)
        held = min(max(account.balance - others, Decimal(0)), max(grant - used, Decimal(0)))
        quote = {**quote, "held_video_credits": str(held)}
        if existing is None:
            existing = BillingRefund(order_id=order.id, request_id=ascending("refund"), initiated_by=actor_id,
                                     amount_fen=amount, requested_at=at, quote=quote)
            db.add(existing)
        else:
            if existing.amount_fen != amount:
                _require_settled_negative(existing, at)
                db.add(AuditLog(id=ascending("audit"), user_id=actor_id, workspace_id=order.workspace_id,
                                action="admin.requote_refund", resource_type="payment_order", resource_id=order.id,
                                details={"previous": _record_view(existing), "amount_fen": amount}, created_at=at))
                existing.request_id = ascending("refund")
                existing.amount_fen = amount
            existing.requested_at = at
            existing.quote = quote
        return existing.request_id, False


async def void_pending_refund(order_id: str, request_id: str, *, actor_id: str,
                              ip_address: str | None = None, user_agent: str | None = None) -> dict:
    """Withdraw a pending refund that the payment channel confirms it never carried out.

    The refund record holds the customer's remaining video credits and GPT
    quota from the moment it is written, before the channel is asked. If the
    channel refuses or never confirms, the record would hold them for good.
    Releasing it is safe only when the channel's own query says this refund
    number did not pay out; otherwise the refund must be finished. Only this
    refund row is locked while the channel answers.
    """
    async with get_db_session() as db:
        order = await _load_order(db, order_id)
        refund = await db.get(BillingRefund, order_id, with_for_update=True)
        if refund is None or refund.request_id != request_id:
            raise BillingError("REFUND_REQUEST_CHANGED", "Review the current refund request")
        if (refund.completed_at is not None or refund.provider_confirmed_at is not None
                or await _confirmed_refund(order, refund)):
            raise BillingError("REFUND_ALREADY_PAID", "The payment channel has already refunded this request")
        _require_settled_negative(refund, now())
        db.add(AuditLog(
            id=ascending("audit"), user_id=actor_id, workspace_id=order.workspace_id,
            action="admin.void_refund", resource_type="payment_order", resource_id=order.id,
            details={"previous": _record_view(refund)}, ip_address=ip_address, user_agent=user_agent, created_at=now(),
        ))
        await db.delete(refund)
        return {"order_id": order_id, "request_id": request_id, "status": "voided"}


async def refund_subscription(order_id: str, expected_amount_fen: int, *, actor_id: str,
                              ip_address: str | None = None, user_agent: str | None = None) -> dict:
    # Commit the exact outgoing amount and ID before sending it to the provider.
    # A timeout or process crash can only retry/reconcile that same request.
    request_id, confirmed = await _prepare_refund(order_id, expected_amount_fen, actor_id)
    if not confirmed:
        # Serialize only this refund during the send. A slow payment channel
        # must not hold up other media admissions on the same wallet.
        async with get_db_session() as db:
            order = await _load_order(db, order_id)
            refund = await db.get(BillingRefund, order.id, with_for_update=True)
            if refund is None or refund.request_id != request_id:
                raise BillingError("REFUND_REQUEST_CHANGED", "Review the current refund request")
            if refund.completed_at is None and refund.provider_confirmed_at is None:
                _require_eligible(order, await _subscription(db, order), now())
                await get_provider(order.provider).refund_payment(**_provider_details(order, refund))
                refund.provider_confirmed_at = now()
    async with get_db_session() as db:
        order = await _load_order(db, order_id)
        account = await lock_balance(db, order.workspace_id)
        refund = await db.get(BillingRefund, order.id, with_for_update=True, populate_existing=True)
        if refund is None or refund.request_id != request_id:
            raise BillingError("REFUND_REQUEST_CHANGED", "Review the current refund request")
        if refund.completed_at is not None:
            return {**_record_view(refund), "duplicate": True}
        term = await _subscription(db, order)
        at = now()
        held = refund.quote.get("held_video_credits")
        if held is None:
            grant, spend = await _video_grant_and_spend(db, term, at)
            held = max(grant - spend, Decimal(0))
        reclaimed = min(max(account.balance, Decimal(0)), Decimal(held))
        if reclaimed:
            post_ledger(db, account, amount=-reclaimed, kind="refund", reference_id=term.id,
                        key=f"refund:{order.id}")
        if term.cancelled_at is None:
            term.cancelled_at = at
        commission = await db.get(ResellerCommission, order.id, with_for_update=True)
        if commission is not None:
            commission.status, commission.reversed_at = "reversed", at
        from sandbox.desktop_activation import schedule_subscription_recheck
        await schedule_subscription_recheck(db, order.workspace_id, at)
        refund.reclaimed_video_credits, refund.completed_at = reclaimed, at
        result = _record_view(refund)
        db.add(AuditLog(
            id=refund.request_id, user_id=actor_id, workspace_id=order.workspace_id,
            action="admin.refund_order", resource_type="payment_order", resource_id=order.id,
            details={"initiated_by": refund.initiated_by, "result": result},
            ip_address=ip_address, user_agent=user_agent, created_at=at,
        ))
        await db.flush()
        return {**result, "duplicate": False}
