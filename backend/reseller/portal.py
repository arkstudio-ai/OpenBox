"""Reseller-facing reads scoped to the active membership."""
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from billing.denomination import video_ratio
from billing.gpt_quota import quotas_for_workspaces
from billing.meter import VIDEO
from db.models.billing import BillingSubscription, CreditBalance, CreditLedger, PaymentOrder
from db.models.reseller import ResellerCoupon, ResellerCouponRedemption, ResellerCustomer, ResellerMember
from db.models.workspace import Workspace
from reseller.attribution import AttributionError, utc


def customer_scope(member: ResellerMember) -> list:
    scope = [ResellerCustomer.reseller_id == member.reseller_id,
             ResellerCustomer.released_at.is_(None), Workspace.is_deleted.is_(False)]
    if member.role == "sales":
        scope.append(ResellerCustomer.sales_member_id == member.id)
    return scope


async def customer_rows(db: AsyncSession, member: ResellerMember, at: datetime, *,
                        page: int, page_size: int, workspace_id: str | None = None) -> dict:
    scope = customer_scope(member)
    if workspace_id is not None:
        scope.append(Workspace.id == workspace_id)
    active_term = (select(BillingSubscription.id).where(
        BillingSubscription.workspace_id == Workspace.id,
        BillingSubscription.starts_at <= at, BillingSubscription.ends_at > at,
        or_(BillingSubscription.cancelled_at.is_(None), BillingSubscription.cancelled_at > at),
    ).order_by(BillingSubscription.starts_at.desc()).limit(1).correlate(Workspace).scalar_subquery())
    query = (select(ResellerCustomer, Workspace.name, BillingSubscription.plan_id,
                    BillingSubscription.ends_at, CreditBalance.balance)
             .join(Workspace, Workspace.id == ResellerCustomer.workspace_id)
             .outerjoin(BillingSubscription, BillingSubscription.id == active_term)
             .outerjoin(CreditBalance, (CreditBalance.workspace_id == Workspace.id) & (CreditBalance.meter == VIDEO))
             .where(*scope)
             .order_by(BillingSubscription.ends_at.asc().nulls_last(), Workspace.id)
             .offset((page - 1) * page_size).limit(page_size))
    rows = (await db.execute(query)).all()
    ids = [row[0].workspace_id for row in rows]
    if workspace_id is not None and not ids:
        raise AttributionError("RESELLER_CUSTOMER_NOT_FOUND", 404)
    spend: dict[str, Decimal] = {}
    if ids:
        reversal = aliased(CreditLedger)
        # Net a reversed charge in its original window, not the day the credits were returned.
        reversed_charge = select(reversal.id).where(
            reversal.idempotency_key == "usage-reversal:" + CreditLedger.reference_id,
            reversal.workspace_id == CreditLedger.workspace_id, reversal.meter == VIDEO,
            reversal.kind == "usage_reversal", reversal.amount > 0, reversal.created_at <= at,
        ).exists()
        debits = (await db.execute(select(
            CreditLedger.workspace_id, CreditLedger.credits_per_cny, -func.sum(CreditLedger.amount),
        ).where(
            CreditLedger.workspace_id.in_(ids), CreditLedger.meter == VIDEO, CreditLedger.kind == "usage",
            CreditLedger.created_at > at - timedelta(days=30), CreditLedger.created_at <= at,
            ~reversed_charge,
        ).group_by(CreditLedger.workspace_id, CreditLedger.credits_per_cny))).all()
        ratio = video_ratio()
        for workspace, original_ratio, credits in debits:
            spend[workspace] = spend.get(workspace, Decimal(0)) + credits * ratio / original_ratio
    total = await db.scalar(select(func.count()).select_from(ResellerCustomer)
                            .join(Workspace, Workspace.id == ResellerCustomer.workspace_id).where(*scope))
    items = []
    quotas = await quotas_for_workspaces(db, ids, at)
    for assignment, name, plan_id, ends_at, balance in rows:
        quota = quotas[assignment.workspace_id].public()
        items.append({
            "workspace_id": assignment.workspace_id, "workspace_name": name,
            "sales_member_id": assignment.sales_member_id, "plan_id": plan_id or "free",
            "ends_at": utc(ends_at) if ends_at is not None else None,
            "video_balance": format(balance or Decimal(0), "f"),
            "video_credits_used_30d": format(spend.get(assignment.workspace_id, Decimal(0)), "f"),
            "gpt_quota": quota,
        })
    return {"items": items, "total": total, "page": page, "page_size": page_size}


async def customer_orders(db: AsyncSession, member: ResellerMember, workspace_id: str,
                          page: int, page_size: int) -> dict:
    customer = await db.scalar(select(ResellerCustomer.id).join(
        Workspace, Workspace.id == ResellerCustomer.workspace_id,
    ).where(*customer_scope(member), Workspace.id == workspace_id))
    if customer is None:
        raise AttributionError("RESELLER_CUSTOMER_NOT_FOUND", 404)
    scope = [PaymentOrder.workspace_id == workspace_id, PaymentOrder.reseller_id == member.reseller_id]
    if member.role == "sales":
        scope.append(PaymentOrder.reseller_sales_member_id == member.id)
    orders = await db.scalars(select(PaymentOrder).where(*scope)
        .order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc())
        .offset((page - 1) * page_size).limit(page_size))
    items = [{
        "id": order.id, "kind": order.kind, "status": order.status,
        "plan_id": (order.product or {}).get("plan", {}).get("id"),
        "amount_fen": order.amount_fen, "currency": order.currency,
        "created_at": utc(order.created_at), "paid_at": utc(order.paid_at) if order.paid_at else None,
    } for order in orders]
    total = await db.scalar(select(func.count()).select_from(PaymentOrder).where(*scope))
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def coupon_scope(member: ResellerMember) -> list:
    filters = [ResellerCoupon.reseller_id == member.reseller_id]
    if member.role == "sales":
        filters.append(ResellerCoupon.issuer_member_id == member.id)
    return filters


def coupon_used():
    return select(ResellerCouponRedemption.id).where(
        ResellerCouponRedemption.coupon_id == ResellerCoupon.id,
    ).exists()


def coupon_view(coupon: ResellerCoupon, *, used: bool, at: datetime) -> dict:
    from urllib.parse import urlencode

    status = coupon.status
    if used:
        status = "used"
    elif status == "active" and utc(coupon.expires_at) <= at:
        status = "expired"
    return {
        "id": coupon.id, "code": coupon.code, "scope": coupon.scope, "plan_id": coupon.plan_id,
        "discount_bps": coupon.discount_bps, "status": status, "issuer_member_id": coupon.issuer_member_id,
        "valid_from": utc(coupon.valid_from), "expires_at": utc(coupon.expires_at),
        "checkout_path": "/app/billing/purchase?" + urlencode({"coupon": coupon.code, "kind": coupon.scope}),
    }
