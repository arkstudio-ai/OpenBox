"""Global operator billing views and explicitly audited billing actions."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, cast, func, or_, select

from audit import record
from auth.middleware import require_admin
from billing.denomination import video_ratio
from billing.plans import plan_catalog
from billing.admin import (CreativeTeamChange, CreditGrant, SubscriptionGrant, SubscriptionChange,
                           SubscriptionCancel, manage_billing, subscription_record)
from billing.creative_team import creative_team_workspaces, is_creative_team
from billing.refunds import quote_refund, refund_subscription, void_pending_refund
from billing.service import BillingError, now
from billing.subscriptions import active_subscription, utc
from billing.meter import VIDEO
from db.base import get_db_session
from db.models.billing import (
    CREDITS,
    BillingSubscription,
    CreditBalance,
    CreditLedger,
    PaymentOrder,
    UsageEvent,
)
from db.models.media_template import MOTION_WORKSPACE_ID
from db.models.user import User
from db.models.audit_log import AuditLog
from db.models.workspace import Workspace, WorkspaceMember


router = APIRouter(
    prefix="/api/admin/billing",
    tags=["admin-billing"],
    dependencies=[Depends(require_admin)],
)

USAGE_WINDOW_DAYS = 30
DETAIL_ORDER_LIMIT = 100
DETAIL_LEDGER_LIMIT = 50
ADMIN_ACTIONS = ("admin.grant_credits", "admin.grant_subscription", "admin.change_subscription",
                 "admin.cancel_subscription", "admin.refund_order", "admin.void_refund", "admin.requote_refund",
                 "admin.set_creative_team")
ORDER_STATUSES = "pending|paid|cancelled"
ORDER_KINDS = "topup|subscription"


class RefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_amount_fen: int = Field(ge=1, le=100_000_000)


class VoidRefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    request_id: str = Field(min_length=1, max_length=64)


def _refund_error(error: BillingError) -> HTTPException:
    status = {
        "PAYMENT_ORDER_NOT_FOUND": 404, "REFUND_TOPUP_UNSUPPORTED": 422,
        "REFUND_PROVIDER_UNSUPPORTED": 422, "PAYMENT_UNAVAILABLE": 503,
        "PAYMENT_QUERY_FAILED": 502, "PAYMENT_REFUND_UNCONFIRMED": 502,
        "PAYMENT_INVALID_RECEIPT": 502, "PAYMENT_INVALID_SIGNATURE": 502,
    }.get(error.code, 409)
    return HTTPException(status, detail={"code": error.code, "message": str(error)})


@router.get("/orders/{order_id}/refund-quote")
async def refund_order_quote(order_id: str):
    try:
        return await quote_refund(order_id)
    except BillingError as error:
        raise _refund_error(error) from error


@router.post("/orders/{order_id}/refund")
async def refund_order(order_id: str, body: RefundRequest, request: Request, admin: dict = Depends(require_admin)):
    try:
        return await refund_subscription(order_id, body.expected_amount_fen, actor_id=admin["user_id"],
            ip_address=request.client.host if request.client else None,
            user_agent=(request.headers.get("user-agent") or "")[:512] or None)
    except BillingError as error:
        raise _refund_error(error) from error


@router.post("/orders/{order_id}/refund/void")
async def void_refund(order_id: str, body: VoidRefundRequest, request: Request, admin: dict = Depends(require_admin)):
    try:
        return await void_pending_refund(order_id, body.request_id, actor_id=admin["user_id"],
            ip_address=request.client.host if request.client else None,
            user_agent=(request.headers.get("user-agent") or "")[:512] or None)
    except BillingError as error:
        raise _refund_error(error) from error


def _at(value: datetime | None) -> str | None:
    """Datetimes come back naive from PostgreSQL; clients only ever see UTC ISO."""
    return utc(value).isoformat() if value is not None else None


def _amount(value: Decimal | int | None) -> str | None:
    """Credits are Numeric(28, 12); a float round-trip would quietly lose cents."""
    return None if value is None else str(value)


def _workspace_brief(workspace: Workspace) -> dict:
    return {"id": workspace.id, "name": workspace.name, "kind": workspace.kind}


def _user_brief(user: User | None) -> dict | None:
    # Orders outlive the accounts that placed them, so the join may come back empty.
    if user is None:
        return None
    return {"id": user.id, "username": user.username, "email": user.email}


def _subscription_view(entry: BillingSubscription) -> dict:
    return subscription_record(entry)


def _order_view(order: PaymentOrder) -> dict:
    """Mirrors `billing.payments.order_view` minus `checkout_url`.

    An operator list must never carry a payable link, so this cannot reuse that
    helper. `provider_order_id` stays: reconciling against the provider's
    console is the reason this list exists.
    """
    product = order.product or {}
    plan = product.get("plan") or {}
    return {
        "id": order.id,
        "workspace_id": order.workspace_id,
        "user_id": order.user_id,
        "provider": order.provider,
        "kind": order.kind,
        "amount_fen": order.amount_fen,
        "currency": order.currency,
        "credits": _amount(order.credits),
        "status": order.status,
        "plan_id": plan.get("id"),
        "cycle": product.get("cycle"),
        "provider_order_id": order.provider_order_id,
        "created_at": _at(order.created_at),
        "paid_at": _at(order.paid_at),
        "cancelled_at": _at(order.cancelled_at),
        "cancellation_reason": order.cancellation_reason,
    }


def _ledger_view(entry: CreditLedger) -> dict:
    return {
        "id": entry.id,
        "kind": entry.kind,
        "amount": _amount(entry.amount),
        "balance_after": _amount(entry.balance_after),
        "reference_id": entry.reference_id,
        "created_at": _at(entry.created_at),
    }


def _day_start(day: date) -> datetime:
    return datetime.combine(day, time.min, timezone.utc)


@router.get("/subscriptions")
async def list_subscriptions(
    request: Request,
    plan: str | None = None,
    state: str | None = Query(None, pattern="^(active|expired|free)$"),
    q: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    admin: dict = Depends(require_admin),
):
    catalog = plan_catalog()
    if plan and plan not in {entry.id for entry in catalog.plans}:
        raise HTTPException(422, detail=f"Unknown plan {plan}")
    at = now()
    # Correlated against the outer Workspace so state can be filtered before
    # pagination — a page computed in Python would report the wrong total.
    current = select(BillingSubscription.workspace_id).where(
        BillingSubscription.workspace_id == Workspace.id,
        BillingSubscription.starts_at <= at,
        BillingSubscription.ends_at > at,
        BillingSubscription.cancelled_at.is_(None),
    )
    ever = select(BillingSubscription.workspace_id).where(
        BillingSubscription.workspace_id == Workspace.id
    )
    stmt = (
        select(Workspace, User)
        .join(User, User.id == Workspace.owner_user_id)
        .where(Workspace.is_deleted.is_(False), Workspace.id != MOTION_WORKSPACE_ID)
    )
    needle = q.strip()
    if needle:
        stmt = stmt.where(or_(
            Workspace.name.ilike(f"%{needle}%"),
            User.username.ilike(f"%{needle}%"),
            User.email.ilike(f"%{needle}%"),
        ))
    if plan:
        # "free" is the absence of a paid term, not a row with plan_id='free'.
        stmt = stmt.where(
            ~current.exists() if plan == "free"
            else current.where(BillingSubscription.plan_id == plan).exists()
        )
    if state == "active":
        stmt = stmt.where(current.exists())
    elif state == "expired":
        stmt = stmt.where(~current.exists(), ever.exists())
    elif state == "free":
        stmt = stmt.where(~ever.exists())

    async with get_db_session() as db:
        total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = (await db.execute(
            stmt.order_by(Workspace.created_at.desc(), Workspace.id)
            .offset(offset).limit(limit)
        )).all()
        workspace_ids = [workspace.id for workspace, _ in rows]
        balances: dict[str, Decimal] = {}
        last_paid: dict[str, datetime] = {}
        queued: dict[str, int] = {}
        subscribed: set[str] = set()
        active: dict[str, BillingSubscription] = {}
        if workspace_ids:
            # The same predicate and ordering `active_subscription` applies to
            # one workspace, asked once for the page: a per-row call would be
            # `limit` sequential round-trips for data one grouped read covers.
            for term in (await db.scalars(
                select(BillingSubscription)
                .where(BillingSubscription.workspace_id.in_(workspace_ids),
                       BillingSubscription.starts_at <= at,
                       BillingSubscription.cancelled_at.is_(None),
                       BillingSubscription.ends_at > at)
                .order_by(BillingSubscription.workspace_id,
                          BillingSubscription.starts_at.desc())
            )):
                active.setdefault(term.workspace_id, term)
            balances = dict((await db.execute(
                select(CreditBalance.workspace_id, CreditBalance.balance)
                .where(CreditBalance.workspace_id.in_(workspace_ids), CreditBalance.meter == VIDEO)
            )).all())
            last_paid = dict((await db.execute(
                select(PaymentOrder.workspace_id, func.max(PaymentOrder.paid_at))
                .where(PaymentOrder.workspace_id.in_(workspace_ids),
                       PaymentOrder.status == "paid")
                .group_by(PaymentOrder.workspace_id)
            )).all())
            queued = dict((await db.execute(
                select(BillingSubscription.workspace_id, func.count())
                .where(BillingSubscription.workspace_id.in_(workspace_ids),
                       BillingSubscription.cancelled_at.is_(None),
                       BillingSubscription.starts_at > at)
                .group_by(BillingSubscription.workspace_id)
            )).all())
            subscribed = set((await db.execute(
                select(BillingSubscription.workspace_id).distinct()
                .where(BillingSubscription.workspace_id.in_(workspace_ids))
            )).scalars())
            creative = await creative_team_workspaces(db, workspace_ids)
        items = []
        for workspace, owner in rows:
            # Same predicate the workspace-facing /api/billing/subscription
            # answers with, so the two pages can never disagree (AC-11).
            entry = active.get(workspace.id)
            items.append({
                "workspace": _workspace_brief(workspace),
                "owner": _user_brief(owner),
                "plan_id": entry.plan_id if entry else catalog.plan("free").id,
                "cycle": entry.cycle if entry else None,
                "starts_at": _at(entry.starts_at) if entry else None,
                "ends_at": _at(entry.ends_at) if entry else None,
                # A lapsed term leaves its rows behind; a workspace that never
                # bought one has been on the free plan all along.
                "state": (
                    "active" if entry
                    else "expired" if workspace.id in subscribed
                    else "free"
                ),
                "queued_count": queued.get(workspace.id, 0),
                # Unlike /api/billing/balance this never posts the period
                # allowance — a read-only view must not move money.
                "balance": _amount(balances.get(workspace.id, Decimal(0))),
                "last_paid_at": _at(last_paid.get(workspace.id)),
                "creative_team": workspace.id in creative,
            })
    await record(
        admin["user_id"], None, "admin.view_billing", "billing_subscription", None,
        {"plan": plan, "state": state, "q": q, "offset": offset, "limit": limit}, request,
    )
    return {"items": items, "total": total or 0, "offset": offset, "limit": limit}


@router.get("/orders")
async def list_orders(
    request: Request,
    provider: str | None = None,
    status: str | None = Query(None, pattern=f"^({ORDER_STATUSES})$"),
    kind: str | None = Query(None, pattern=f"^({ORDER_KINDS})$"),
    date_from: date | None = Query(None, alias="from"),
    date_to: date | None = Query(None, alias="to"),
    q: str = "",
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    admin: dict = Depends(require_admin),
):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422, detail="Start date must not follow end date")
    # Outer joins: payment history outlives the workspace and the account that
    # placed the order, and an operator list must not silently drop those rows.
    stmt = (
        select(PaymentOrder, Workspace.name, User)
        .outerjoin(Workspace, Workspace.id == PaymentOrder.workspace_id)
        .outerjoin(User, User.id == PaymentOrder.user_id)
    )
    if provider:
        stmt = stmt.where(PaymentOrder.provider == provider)
    if status:
        stmt = stmt.where(PaymentOrder.status == status)
    if kind:
        stmt = stmt.where(PaymentOrder.kind == kind)
    if date_from:
        stmt = stmt.where(PaymentOrder.created_at >= _day_start(date_from))
    if date_to:
        # Both bounds name whole UTC days, so "to" ends at the next midnight.
        stmt = stmt.where(PaymentOrder.created_at < _day_start(date_to + timedelta(days=1)))
    needle = q.strip()
    if needle:
        stmt = stmt.where(or_(
            PaymentOrder.id.ilike(f"%{needle}%"),
            PaymentOrder.provider_order_id.ilike(f"%{needle}%"),
            Workspace.name.ilike(f"%{needle}%"),
            User.username.ilike(f"%{needle}%"),
            User.email.ilike(f"%{needle}%"),
        ))
    async with get_db_session() as db:
        total = await db.scalar(select(func.count()).select_from(stmt.subquery()))
        rows = (await db.execute(
            stmt.order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc())
            .offset(offset).limit(limit)
        )).all()
        items = [
            {**_order_view(order), "workspace_name": name, "user": _user_brief(user)}
            for order, name, user in rows
        ]
    await record(
        admin["user_id"], None, "admin.view_billing", "payment_order", None,
        {"provider": provider, "status": status, "kind": kind,
         "from": date_from.isoformat() if date_from else None,
         "to": date_to.isoformat() if date_to else None,
         "q": q, "offset": offset, "limit": limit}, request,
    )
    return {"items": items, "total": total or 0, "offset": offset, "limit": limit}


@router.get("/workspaces/{workspace_id}")
async def get_workspace_billing(
    workspace_id: str,
    request: Request,
    admin: dict = Depends(require_admin),
):
    at = now()
    since = at - timedelta(days=USAGE_WINDOW_DAYS)
    async with get_db_session() as db:
        # Soft-deleted workspaces stay readable here: their payment history
        # survives deletion and reconciliation still has to reach it.
        row = (await db.execute(
            select(Workspace, User)
            .outerjoin(User, User.id == Workspace.owner_user_id)
            .where(Workspace.id == workspace_id)
        )).first()
        if row is None:
            raise HTTPException(404, detail="Workspace not found")
        workspace, owner = row
        member_count = await db.scalar(
            select(func.count()).select_from(WorkspaceMember)
            .where(WorkspaceMember.workspace_id == workspace_id,
                   WorkspaceMember.status == "active")
        )
        balance = await db.scalar(
            select(CreditBalance.balance).where(CreditBalance.workspace_id == workspace_id, CreditBalance.meter == VIDEO)
        )
        current = await active_subscription(db, workspace_id, at)
        creative_team = await is_creative_team(db, workspace_id)
        history = (await db.scalars(
            select(BillingSubscription)
            .where(BillingSubscription.workspace_id == workspace_id)
            .order_by(BillingSubscription.starts_at.desc())
        )).all()
        orders = (await db.execute(
            select(PaymentOrder, User)
            .outerjoin(User, User.id == PaymentOrder.user_id)
            .where(PaymentOrder.workspace_id == workspace_id)
            .order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc())
            .limit(DETAIL_ORDER_LIMIT)
        )).all()
        ledger = (await db.scalars(
            select(CreditLedger)
            .where(CreditLedger.workspace_id == workspace_id)
            .order_by(CreditLedger.created_at.desc(), CreditLedger.id.desc())
            .limit(DETAIL_LEDGER_LIMIT)
        )).all()
        operations = (await db.execute(
            select(AuditLog, User).outerjoin(User, User.id == AuditLog.user_id)
            .where(AuditLog.workspace_id == workspace_id, AuditLog.action.in_(ADMIN_ACTIONS))
            .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(50)
        )).all()
        usage = (await db.execute(
            select(
                UsageEvent.meter,
                UsageEvent.status,
                func.count(),
                func.coalesce(func.sum(UsageEvent.total_tokens), 0),
                func.coalesce(func.sum(cast(case(
                    (UsageEvent.meter == VIDEO, UsageEvent.credits * video_ratio() / UsageEvent.credits_per_cny),
                    else_=UsageEvent.credits,
                ), CREDITS)), 0),
            )
            .where(UsageEvent.workspace_id == workspace_id, UsageEvent.created_at >= since)
            .group_by(UsageEvent.meter, UsageEvent.status)
            .order_by(UsageEvent.meter, UsageEvent.status)
        )).all()
    catalog = plan_catalog()
    result = {
        "workspace": {
            **_workspace_brief(workspace),
            "owner_user_id": workspace.owner_user_id,
            "plan_id": workspace.plan_id,
            "created_at": _at(workspace.created_at),
            "is_deleted": workspace.is_deleted,
            "deleted_at": _at(workspace.deleted_at),
        },
        "owner": _user_brief(owner),
        "member_count": member_count or 0,
        "can_manage": bool(not workspace.is_deleted and owner and not owner.is_deleted and owner.is_active),
        "balance": _amount(balance if balance is not None else Decimal(0)),
        "creative_team": creative_team,
        "plan_id": current.plan_id if current else catalog.plan("free").id,
        "subscription": _subscription_view(current) if current else None,
        # Queued terms are already in `history`; filtering it avoids a second query.
        "queued": [
            _subscription_view(entry) for entry in reversed(history)
            if utc(entry.starts_at) > at and entry.cancelled_at is None
        ],
        "history": [_subscription_view(entry) for entry in history],
        "orders": [
            {**_order_view(order), "user": _user_brief(user)} for order, user in orders
        ],
        "ledger": [_ledger_view(entry) for entry in ledger],
        "operations": [
            {"id": entry.id, "action": entry.action.removeprefix("admin."),
             "actor": _user_brief(actor), "created_at": _at(entry.created_at),
             "reason": (entry.details or {}).get("request", {}).get("reason", ""),
             "before_balance": (entry.details or {}).get("before", {}).get("balance"),
             "balance": (entry.details or {}).get("result", {}).get("balance"),
             "subscription": (entry.details or {}).get("result", {}).get("subscription"),
             "creative_team": (entry.details or {}).get("result", {}).get("creative_team")}
            for entry, actor in operations
        ],
        "usage": {
            "since": _at(since),
            "days": USAGE_WINDOW_DAYS,
            "items": [
                {
                    "meter": meter,
                    "status": status,
                    "events": events,
                    "total_tokens": int(tokens or 0),
                    "credits": _amount(credits or 0),
                }
                for meter, status, events, tokens, credits in usage
            ],
        },
    }
    await record(
        admin["user_id"], workspace_id, "admin.view_billing", "workspace", workspace_id,
        {"orders": len(result["orders"]), "ledger": len(result["ledger"])}, request,
    )
    return result


@router.post("/workspaces/{workspace_id}/credits")
async def grant_credits(workspace_id: str, body: CreditGrant, request: Request,
                        admin: dict = Depends(require_admin)):
    return await manage_billing(workspace_id, admin["user_id"], "grant_credits", body, request)


@router.put("/workspaces/{workspace_id}/creative-team")
async def set_creative_team(workspace_id: str, body: CreativeTeamChange, request: Request,
                            admin: dict = Depends(require_admin)):
    """Platform administrators only; ``manage_billing`` re-checks the actor's current role."""
    return await manage_billing(workspace_id, admin["user_id"], "set_creative_team", body, request)


@router.post("/workspaces/{workspace_id}/subscriptions")
async def grant_subscription(workspace_id: str, body: SubscriptionGrant, request: Request,
                             admin: dict = Depends(require_admin)):
    return await manage_billing(workspace_id, admin["user_id"], "grant_subscription", body, request)


@router.patch("/workspaces/{workspace_id}/subscriptions/{subscription_id}")
async def change_subscription(workspace_id: str, subscription_id: str,
                              body: SubscriptionChange, request: Request,
                              admin: dict = Depends(require_admin)):
    return await manage_billing(workspace_id, admin["user_id"], "change_subscription", body,
                                request, subscription_id=subscription_id)


@router.post("/workspaces/{workspace_id}/subscriptions/{subscription_id}/cancel")
async def cancel_subscription(workspace_id: str, subscription_id: str,
                              body: SubscriptionCancel, request: Request,
                              admin: dict = Depends(require_admin)):
    return await manage_billing(workspace_id, admin["user_id"], "cancel_subscription", body,
                                request, subscription_id=subscription_id)
