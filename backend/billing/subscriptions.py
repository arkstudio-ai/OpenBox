"""Prepaid terms and one allowance per Beijing calendar week or month."""
from calendar import monthrange
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.denomination import video_ratio
from billing.meter import VIDEO, Meter
from billing.plans import Plan, plan_catalog
from billing.service import BillingError, now, post_ledger
from db.models.billing import BillingSubscription, CreditBalance, CreditLedger, PaymentOrder

CHINA = ZoneInfo("Asia/Shanghai")


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def add_months(value: datetime, months: int) -> datetime:
    local = utc(value).astimezone(CHINA)
    year, month = divmod(local.year * 12 + local.month - 1 + months, 12)
    return local.replace(year=year, month=month + 1,
                         day=min(local.day, monthrange(year, month + 1)[1])).astimezone(timezone.utc)


def allowance_period(at: datetime, period: str) -> tuple[datetime, datetime]:
    local = utc(at).astimezone(CHINA).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "weekly":
        start = local - timedelta(days=local.weekday())
        end = start + timedelta(days=7)
    else:
        start = local.replace(day=1)
        end = add_months(start, 1)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


async def active_subscription(db: AsyncSession, workspace_id: str, at: datetime) -> BillingSubscription | None:
    return (await db.scalars(select(BillingSubscription).where(
        BillingSubscription.workspace_id == workspace_id,
        BillingSubscription.starts_at <= at, BillingSubscription.ends_at > at,
        or_(BillingSubscription.cancelled_at.is_(None), BillingSubscription.cancelled_at > at),
    ).order_by(BillingSubscription.starts_at.desc()).limit(1))).first()


def plan_allowance_period(plan: Plan, subscription: BillingSubscription | None, at: datetime) -> tuple[datetime, datetime]:
    """New paid credits follow the prepaid term's monthly anniversary."""
    if plan.monthly_video_credits is None or subscription is None:
        return allowance_period(at, plan.credit_period)
    entered = utc(subscription.starts_at).astimezone(CHINA)
    current = utc(at).astimezone(CHINA)
    months = (current.year - entered.year) * 12 + current.month - entered.month
    start = add_months(entered, months)
    if start > utc(at):
        months -= 1
        start = add_months(entered, months)
    return start, add_months(entered, months + 1)


async def require_topup_allowed(db: AsyncSession, workspace_id: str, at: datetime) -> None:
    if await active_subscription(db, workspace_id, at) is None:
        raise BillingError("PAID_PLAN_REQUIRED", "积分充值需先订购付费套餐")


async def ensure_period_allowance(db: AsyncSession, account: CreditBalance, at: datetime | None = None,
                                  *, meter: Meter = VIDEO, legacy_partner_weekly: bool = False) -> None:
    """Caller holds the account lock, shared by purchases, grants and model usage."""
    if account.meter != meter:
        raise ValueError("Allowance meter must match the locked balance")
    if meter != VIDEO:
        return  # The current plans only grant video credits.
    at = at or now()
    subscription = await active_subscription(db, account.workspace_id, at)
    if subscription is not None:
        from billing.refunds import refund_pending_for_term

        if await refund_pending_for_term(db, subscription):
            return
    plan = Plan.model_validate(subscription.plan) if subscription else plan_catalog().plan("free")
    ratio = video_ratio()
    # Trusted /v1 callers keep the legacy ¥10 allowance and its existing ledger key.
    legacy_free = legacy_partner_weekly and subscription is None
    grant = Decimal(10) * ratio if legacy_free else plan.video_allowance(ratio)
    if not grant:
        return
    start, _ = allowance_period(at, "weekly") if legacy_free else plan_allowance_period(plan, subscription, at)
    if plan.monthly_video_credits is not None and subscription is not None:
        key = f"allowance:{subscription.id}:{plan.id}:{start.isoformat()}"
    else:
        key = f"allowance:{account.workspace_id}:{plan.id}:{start.astimezone(CHINA).date()}"
    if await db.scalar(select(CreditLedger.id).where(CreditLedger.idempotency_key == key)):
        return
    post_ledger(db, account, amount=grant, kind="allowance", ratio=ratio,
                reference_id=subscription.id if subscription else "free", key=key, meter=meter)
    # Repeated calls in this transaction must see the grant even with autoflush disabled.
    await db.flush()


async def apply_subscription(db: AsyncSession, account: CreditBalance, order: PaymentOrder) -> None:
    product = order.product
    plan = Plan.model_validate(product["plan"])
    at = order.paid_at
    source_id = product.get("upgrade_from_subscription_id")
    current = await active_subscription(db, account.workspace_id, at) if source_id else None
    apply_upgrade = bool(source_id and (current is None or current.id == source_id))
    if apply_upgrade:
        if current is not None:
            current.cancelled_at = at
        start = at
    else:
        # Ordinary purchases and delayed upgrades after another term took
        # effect respect the prepaid queue.
        latest_end = await db.scalar(select(func.max(BillingSubscription.ends_at)).where(
            BillingSubscription.workspace_id == account.workspace_id,
            BillingSubscription.cancelled_at.is_(None),
        ))
        start = max(utc(latest_end), at) if latest_end else at
    end = add_months(start, 12 if product["cycle"] == "yearly" else 1)
    if apply_upgrade:
        await _keep_queued_terms(db, account.workspace_id, at, end)
    db.add(BillingSubscription(order_id=order.id, workspace_id=account.workspace_id,
        plan_id=plan.id, cycle=product["cycle"], plan=plan.model_dump(mode="json"),
        starts_at=start, ends_at=end))
    order.product = {**product, "starts_at": start.isoformat(), "ends_at": end.isoformat()}
    await db.flush()
    if start <= at:
        await ensure_period_allowance(db, account, at)


async def _keep_queued_terms(db: AsyncSession, workspace_id: str, at: datetime, next_start: datetime) -> None:
    """Preserve prepaid time in order when a new immediate term overlaps the queue."""
    queued = await db.scalars(select(BillingSubscription).where(
        BillingSubscription.workspace_id == workspace_id,
        BillingSubscription.starts_at > at, BillingSubscription.cancelled_at.is_(None),
    ).order_by(BillingSubscription.starts_at, BillingSubscription.id))
    for term in queued:
        start, end = utc(term.starts_at), utc(term.ends_at)
        if start < next_start:
            term.starts_at = next_start
            term.ends_at = next_start + (end - start)
            if term.order_id is not None:
                order = await db.get(PaymentOrder, term.order_id)
                order.product = {**(order.product or {}), "starts_at": term.starts_at.isoformat(),
                                 "ends_at": term.ends_at.isoformat()}
        next_start = utc(term.ends_at)


async def subscription_view(db: AsyncSession, account: CreditBalance, can_manage: bool) -> dict:
    at = now()
    await ensure_period_allowance(db, account, at)
    active = await active_subscription(db, account.workspace_id, at)
    plan = Plan.model_validate(active.plan) if active else plan_catalog().plan("free")
    grant = plan.video_allowance(video_ratio())
    next_grant = None
    if grant:
        _, boundary = plan_allowance_period(plan, active, at)
        next_grant = min(boundary, utc(active.ends_at)) if active else boundary
    queued = (await db.scalars(select(BillingSubscription).where(
        BillingSubscription.workspace_id == account.workspace_id, BillingSubscription.starts_at > at,
        BillingSubscription.cancelled_at.is_(None),
    ).order_by(BillingSubscription.starts_at))).all()

    def view(entry: BillingSubscription) -> dict:
        return {"plan_id": entry.plan_id, "cycle": "monthly" if entry.cycle == "monthly" else None,
                "starts_at": utc(entry.starts_at), "ends_at": utc(entry.ends_at)}

    return {"plan_id": plan.id, "cycle": "monthly" if active and active.cycle == "monthly" else None,
            "starts_at": utc(active.starts_at) if active else None,
            "ends_at": utc(active.ends_at) if active else None,
            "credits": str(grant), "credit_period": plan.credit_period, "next_grant_at": next_grant,
            "upgrade_to_max": bool(active and active.plan_id == "pro" and active.cycle == "monthly" and active.order_id
                                   and plan_catalog().plan("max").prices_fen["monthly"] > plan.prices_fen["monthly"]),
            "topup_allowed": active is not None, "can_manage": can_manage,
            "queued": [view(entry) for entry in queued]}
