"""Tenant-scoped reseller attribution for sign-up and checkout."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.contact import normalize_phone, phone_candidates
from auth.jwt import decode_token
from core.identifier import generate_id
from db.models.billing import PaymentOrder
from db.models.reseller import (
    Reseller, ResellerCoupon, ResellerCouponRedemption, ResellerCustomer, ResellerCustomerReport, ResellerMember,
)
from db.models.user import User
from db.models.workspace import Workspace


class AttributionError(ValueError):
    def __init__(self, code: str, status: int = 409):
        super().__init__(code)
        self.code = code
        self.status = status


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def active_reseller(reseller: Reseller | None, at: datetime) -> bool:
    return bool(reseller and reseller.status == "active"
                and utc(reseller.contract_starts_at) <= at < utc(reseller.contract_ends_at))


async def require_member(db: AsyncSession, user_id: str, at: datetime, *, role: str | None = None,
                         lock: bool = False):
    result = (await db.execute(select(ResellerMember, Reseller).join(
        Reseller, Reseller.id == ResellerMember.reseller_id,
    ).where(
        ResellerMember.user_id == user_id, ResellerMember.status == "active",
    ))).one_or_none()
    if result is None:
        raise AttributionError("RESELLER_ACCESS_DENIED", 403)
    member, reseller = result
    if lock:
        # Contract, attribution and member commands serialize on this tenant row.
        reseller = await db.get(Reseller, member.reseller_id, with_for_update=True, populate_existing=True)
        await db.refresh(member)
    if not active_reseller(reseller, at):
        raise AttributionError("RESELLER_ACCESS_DENIED", 403)
    if member.status != "active" or role is not None and member.role != role:
        raise AttributionError("RESELLER_ACCESS_DENIED", 403)
    return member, reseller


async def _active_sales(db: AsyncSession, reseller_id: str, member_id: str | None) -> str | None:
    if member_id is None:
        return None
    return await db.scalar(select(ResellerMember.id).where(
        ResellerMember.id == member_id, ResellerMember.reseller_id == reseller_id,
        ResellerMember.role == "sales", ResellerMember.status == "active",
    ))


async def _current(db: AsyncSession, workspace_id: str) -> ResellerCustomer | None:
    return await db.scalar(select(ResellerCustomer).where(
        ResellerCustomer.workspace_id == workspace_id, ResellerCustomer.released_at.is_(None),
    ).execution_options(populate_existing=True))


async def _bind(
    db: AsyncSession, workspace_id: str, reseller_id: str, sales_member_id: str | None,
    source: str, at: datetime,
) -> ResellerCustomer | None:
    # A workspace keeps one effective attribution. Locking it lets concurrent
    # claims use the first committed binding and leaves the unique index as a guard.
    if await db.get(Workspace, workspace_id, with_for_update=True) is None:
        return None
    current = await _current(db, workspace_id)
    if current is not None:
        return current
    reseller = await db.get(Reseller, reseller_id, with_for_update=True, populate_existing=True)
    if not active_reseller(reseller, at):
        return None
    sales = await _active_sales(db, reseller_id, sales_member_id)
    if sales_member_id is not None and sales is None and source in {"referral", "report"}:
        return None
    row = ResellerCustomer(
        id=generate_id(), workspace_id=workspace_id, reseller_id=reseller_id,
        sales_member_id=sales, bound_at=at, binding_source=source,
    )
    db.add(row)
    await db.flush()
    return row


async def bind_signup(
    db: AsyncSession, workspace_id: str, *, at: datetime,
    coupon_code: str | None, referral: str | None, verified_phone: str | None,
) -> None:
    """Apply a valid explicit sign-up claim, then an eligible verified report."""
    if coupon_code and (code := coupon_code.strip().upper()):
        coupon = await db.scalar(select(ResellerCoupon).where(
            ResellerCoupon.code == code, ResellerCoupon.status == "active",
            ResellerCoupon.valid_from <= at, ResellerCoupon.expires_at > at,
            ~exists().where(ResellerCouponRedemption.coupon_id == ResellerCoupon.id),
        ))
        if coupon is not None and await _bind(db, workspace_id, coupon.reseller_id, coupon.issuer_member_id, "signup_coupon", at):
            return
    if referral:
        claim = decode_token(referral) or {}
        member_id = claim.get("sub")
        if claim.get("type") == "reseller_referral" and isinstance(member_id, str) and len(member_id) <= 64:
            member = await db.get(ResellerMember, member_id)
            if member is not None and await _bind(db, workspace_id, member.reseller_id, member.id, "referral", at):
                return
    if verified_phone:
        report = await db.scalar(select(ResellerCustomerReport).join(
            Reseller, Reseller.id == ResellerCustomerReport.reseller_id,
        ).join(ResellerMember, ResellerMember.id == ResellerCustomerReport.sales_member_id).where(
            ResellerCustomerReport.phone_number == verified_phone,
            ResellerCustomerReport.reported_at <= at, ResellerCustomerReport.expires_at > at,
            Reseller.status == "active", Reseller.contract_starts_at <= at, Reseller.contract_ends_at > at,
            ResellerMember.status == "active", ResellerMember.role == "sales",
        ).order_by(ResellerCustomerReport.reported_at, ResellerCustomerReport.id).limit(1))
        if report is not None:
            await _bind(db, workspace_id, report.reseller_id, report.sales_member_id, "report", at)


async def checkout_attribution(
    db: AsyncSession, workspace_id: str, *, at: datetime, coupon: ResellerCoupon | None = None,
    preview: bool = False,
) -> ResellerCustomer | None:
    """Keep the first attribution and bind an unassigned customer on eligible coupon checkout."""
    at = utc(at)
    row = await _current(db, workspace_id)
    if preview:
        if coupon is None:
            return row
        if row is not None and row.reseller_id != coupon.reseller_id:
            raise AttributionError("RESELLER_COUPON_WRONG_RESELLER")
        if not active_reseller(await db.get(Reseller, coupon.reseller_id), at):
            raise AttributionError("RESELLER_COUPON_UNAVAILABLE")
        return row
    if row is None and coupon is not None:
        row = await _bind(db, workspace_id, coupon.reseller_id, coupon.issuer_member_id, "checkout_coupon", at)
    if row is None:
        if coupon is not None:
            raise AttributionError("RESELLER_COUPON_UNAVAILABLE")
        return None
    reseller = await db.get(Reseller, row.reseller_id, with_for_update=True, populate_existing=True)
    # A termination may have released this row while checkout waited on the tenant.
    row = await _current(db, workspace_id)
    if coupon is not None and row is not None and row.reseller_id != coupon.reseller_id:
        raise AttributionError("RESELLER_COUPON_WRONG_RESELLER")
    if row is not None and reseller is not None and row.reseller_id == reseller.id and active_reseller(reseller, at):
        return row
    if coupon is not None:
        raise AttributionError("RESELLER_COUPON_UNAVAILABLE")
    return None


async def find_accounts(db: AsyncSession, text: str, *, active_only: bool) -> list[str]:
    """Account IDs named by an ID, a username or a verified phone number.

    An exact ID or username wins. A phone number can belong to several
    accounts, so at most two matches come back for the caller to reject.
    """
    scope = [User.is_deleted.is_(False)]
    if active_only:
        scope.append(User.is_active.is_(True))
    exact = await db.scalar(select(User.id).where(or_(User.id == text, User.username == text), *scope)
                            .order_by((User.id == text).desc()).limit(1))
    if exact:
        return [exact]
    phones = phone_candidates(text)
    if not phones:
        return []
    return list(await db.scalars(select(User.id).where(User.phone_number.in_(phones), *scope)
                                 .order_by(User.id).limit(2)))


async def report_customer(db: AsyncSession, member: ResellerMember, phone_number: str, at: datetime):
    phone = normalize_phone(phone_number)
    if phone is None:
        raise AttributionError("RESELLER_PHONE_INVALID", 422)
    active_assignment = exists(select(ResellerCustomer.id).join(
        Reseller, Reseller.id == ResellerCustomer.reseller_id,
    ).where(ResellerCustomer.workspace_id == Workspace.id, ResellerCustomer.released_at.is_(None),
            Reseller.status == "active", Reseller.contract_starts_at <= at, Reseller.contract_ends_at > at))
    paid_direct = await db.scalar(select(PaymentOrder.id).join(
        Workspace, PaymentOrder.workspace_id == Workspace.id,
    ).join(User, Workspace.owner_user_id == User.id).where(
        PaymentOrder.status == "paid", User.phone_number == phone,
        User.is_deleted.is_(False), Workspace.is_deleted.is_(False),
        ~active_assignment,
    ).limit(1))
    if paid_direct:
        raise AttributionError("RESELLER_REPORT_PAID_DIRECT_CUSTOMER")
    row = ResellerCustomerReport(
        id=generate_id(), reseller_id=member.reseller_id, sales_member_id=member.id,
        phone_number=phone, reported_at=at, expires_at=at + timedelta(days=30),
    )
    db.add(row)
    return row
