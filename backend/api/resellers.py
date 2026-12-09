"""Tenant-scoped operations for active reseller members."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from secrets import token_hex
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from auth.jwt import create_reseller_referral_token
from auth.middleware import get_current_user
from billing.order_prices import MIN_TOPUP_DISCOUNT_BPS
from billing.service import BillingError
from core.identifier import generate_id
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.reseller import (
    Reseller, ResellerCommission, ResellerCoupon, ResellerCustomer, ResellerMember,
    ResellerSalesInvitation, ResellerStatement,
)
from db.models.user import User
from reseller.attribution import (
    AttributionError, active_reseller, find_accounts, report_customer, require_member, utc,
)
from reseller.commissions import commission_view
from reseller.portal import coupon_scope, coupon_used, coupon_view, customer_orders, customer_rows
from reseller.statements import parse_month, require_statement, statement_csv, statement_items, statement_view


router = APIRouter(prefix="/api/reseller", tags=["reseller"])
invitation_router = APIRouter(prefix="/api/reseller-invitations", tags=["reseller"])
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
MAX_PENDING_SALES_INVITATIONS = 50


class CustomerReportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone_number: str = Field(min_length=1, max_length=64)


class CustomerTransferBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_sales_member_id: Identifier | None
    to_sales_member_id: Identifier
    workspace_ids: list[Identifier] | None = Field(default=None, min_length=1, max_length=1000)


def _http_error(error: AttributionError) -> HTTPException:
    code = ("RESELLER_REPORT_INELIGIBLE" if error.code == "RESELLER_REPORT_PAID_DIRECT_CUSTOMER"
            else error.code)
    return HTTPException(error.status, detail={"code": code})


@asynccontextmanager
async def _portal(user: dict, *, role: str | None = None, write: bool = False):
    at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        try:
            member, reseller = await require_member(db, user["user_id"], at, role=role, lock=write)
            yield db, member, reseller, at
        except AttributionError as error:
            raise _http_error(error) from error


class Pager:
    def __init__(self, page: int = Query(1, ge=1, le=100000), page_size: int = Query(30, ge=1, le=100)):
        self.page, self.page_size = page, page_size
        self.offset = (page - 1) * page_size

    def result(self, items: list, total: int) -> dict:
        return {"items": items, "total": total, "page": self.page, "page_size": self.page_size}


class SalesCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    user: Identifier
    max_discount_bps: int = Field(ge=0, le=10000)


class SalesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    max_discount_bps: int | None = Field(default=None, ge=0, le=10000)
    status: Literal["active", "disabled"] | None = None


class PortalCoupon(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: Literal["subscription", "topup"]
    plan_id: Literal["pro", "max"] | None = None
    discount_bps: int = Field(strict=True, ge=1, le=9999)
    issuer_member_id: Identifier | None = None
    expires_at: AwareDatetime


@router.get("/me")
async def portal_me(user: dict = Depends(get_current_user)):
    async with _portal(user) as (_, member, reseller, _at):
        return {"member_id": member.id, "reseller_id": reseller.id, "reseller_name": reseller.name,
                "role": member.role, "max_discount_bps": member.max_discount_bps,
                "contract_ends_at": utc(reseller.contract_ends_at)}


@router.get("/customers")
async def list_customers(pager: Annotated[Pager, Depends()], user: dict = Depends(get_current_user)):
    async with _portal(user) as (db, member, _, at):
        return await customer_rows(db, member, at, page=pager.page, page_size=pager.page_size)


@router.get("/customers/{workspace_id}")
async def get_customer(workspace_id: Identifier, user: dict = Depends(get_current_user)):
    async with _portal(user) as (db, member, _, at):
        result = await customer_rows(db, member, at, page=1, page_size=1, workspace_id=workspace_id)
        return result["items"][0]


@router.get("/customers/{workspace_id}/orders")
async def get_customer_orders(workspace_id: Identifier, pager: Annotated[Pager, Depends()],
                              user: dict = Depends(get_current_user)):
    async with _portal(user) as (db, member, _, _at):
        return await customer_orders(db, member, workspace_id, pager.page, pager.page_size)


def _sales_view(member: ResellerMember, username: str) -> dict:
    return {"id": member.id, "username": username, "status": member.status,
            "max_discount_bps": member.max_discount_bps}


async def _sales_member(db, reseller_id: str, member_id: str) -> ResellerMember:
    result = await db.scalar(select(ResellerMember).where(
        ResellerMember.id == member_id, ResellerMember.reseller_id == reseller_id, ResellerMember.role == "sales",
    ))
    if result is None:
        raise AttributionError("RESELLER_MEMBER_NOT_FOUND", 404)
    return result


def _portal_audit(db, request: Request, member: ResellerMember, action: str, resource_type: str,
                  resource_id: str, at: datetime, details: dict) -> None:
    db.add(AuditLog(
        id=generate_id(), user_id=member.user_id, workspace_id=None, action=action,
        resource_type=resource_type, resource_id=resource_id, created_at=at.replace(tzinfo=None),
        details={"reseller_id": member.reseller_id, **details},
        ip_address=request.client.host if request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:512] or None,
    ))


@router.get("/members")
async def list_sales(pager: Annotated[Pager, Depends()], user: dict = Depends(get_current_user)):
    async with _portal(user, role="admin") as (db, member, _, _at):
        scope = [ResellerMember.reseller_id == member.reseller_id, ResellerMember.role == "sales"]
        rows = (await db.execute(select(ResellerMember, User.username).join(User, User.id == ResellerMember.user_id)
                .where(*scope).order_by(User.username, ResellerMember.id)
                .offset(pager.offset).limit(pager.page_size))).all()
        total = await db.scalar(select(func.count()).select_from(ResellerMember).where(*scope))
        return pager.result([_sales_view(item, username) for item, username in rows], total)


def _pending_invitations(reseller_id: str):
    return (ResellerSalesInvitation.reseller_id == reseller_id, ResellerSalesInvitation.accepted_at.is_(None),
            ResellerSalesInvitation.revoked_at.is_(None))


@router.get("/invitations")
async def list_sales_invitations(user: dict = Depends(get_current_user)):
    async with _portal(user, role="admin") as (db, actor, _, at):
        rows = (await db.scalars(select(ResellerSalesInvitation).where(*_pending_invitations(actor.reseller_id),
            ResellerSalesInvitation.expires_at > at).order_by(ResellerSalesInvitation.expires_at.desc(),
                                                            ResellerSalesInvitation.id))).all()
        # Send only the administrator's own input. Eligibility and resolved
        # account identifiers never form part of the invitation list.
        return {"items": [{"id": row.id, "target": row.target, "expires_at": utc(row.expires_at),
                           "max_discount_bps": row.max_discount_bps} for row in rows]}


@router.post("/invitations/{invitation_id}/revoke")
async def revoke_sales_invitation(invitation_id: Identifier, request: Request,
                                  user: dict = Depends(get_current_user)):
    async with _portal(user, role="admin", write=True) as (db, actor, _, at):
        row = await db.scalar(select(ResellerSalesInvitation).where(*_pending_invitations(actor.reseller_id),
            ResellerSalesInvitation.id == invitation_id, ResellerSalesInvitation.expires_at > at))
        if row is None:
            raise _invitation_unavailable()
        row.revoked_at = at
        _portal_audit(db, request, actor, "reseller.member.invite_revoke", "reseller_sales_invitation", row.id, at,
                      {"target": row.target})
        return {"status": "revoked"}


@router.post("/members", status_code=201)
async def invite_sales(body: SalesCreate, request: Request, user: dict = Depends(get_current_user)):
    async with _portal(user, role="admin", write=True) as (db, actor, reseller, at):
        pending = _pending_invitations(actor.reseller_id)
        await db.execute(update(ResellerSalesInvitation).where(*pending, ResellerSalesInvitation.target == body.user)
                         .values(revoked_at=at))
        count = await db.scalar(select(func.count()).select_from(ResellerSalesInvitation).where(
            *pending, ResellerSalesInvitation.expires_at > at,
        ))
        if count >= MAX_PENDING_SALES_INVITATIONS:
            raise HTTPException(409, detail={"code": "RESELLER_INVITATION_LIMIT"})
        # A phone number shared by several accounts names nobody in particular.
        matches = await find_accounts(db, body.user, active_only=True)
        target_id = matches[0] if len(matches) == 1 else None
        if target_id and await db.scalar(select(ResellerMember.id).where(
            ResellerMember.user_id == target_id,
            or_(ResellerMember.reseller_id == actor.reseller_id, ResellerMember.status == "active"),
        )):
            target_id = None
        if target_id is not None:
            # An ID, a username and a phone number may refer to the same target. Disable old
            # aliases without exposing that they resolved to a real account.
            await db.execute(update(ResellerSalesInvitation).where(*pending,
                ResellerSalesInvitation.target_user_id == target_id).values(target_user_id=None))
        row = ResellerSalesInvitation(
            id=token_hex(24), reseller_id=actor.reseller_id, inviter_member_id=actor.id,
            target=body.user, target_user_id=target_id, max_discount_bps=body.max_discount_bps,
            expires_at=min(at + timedelta(days=7), utc(reseller.contract_ends_at)),
        )
        db.add(row)
        _portal_audit(db, request, actor, "reseller.member.invite", "reseller_sales_invitation", row.id, at,
                      {"target": body.user, "max_discount_bps": body.max_discount_bps})
        return {"status": "pending", "invitation_id": row.id}


def _invitation_unavailable() -> HTTPException:
    return HTTPException(404, detail={"code": "RESELLER_INVITATION_UNAVAILABLE"})


async def _sales_invitation(db, invitation_id: str, user_id: str, *, lock: bool = False):
    invite = await db.get(ResellerSalesInvitation, invitation_id)
    if invite is None or invite.target_user_id != user_id:
        raise _invitation_unavailable()
    reseller = await db.get(Reseller, invite.reseller_id, with_for_update=lock)
    if lock:
        await db.refresh(invite, with_for_update=True)
    at = datetime.now(timezone.utc)
    issuer = await db.get(ResellerMember, invite.inviter_member_id)
    if (invite.target_user_id != user_id or invite.revoked_at is not None or utc(invite.expires_at) <= at
            or not active_reseller(reseller, at) or issuer is None or issuer.status != "active" or issuer.role != "admin"):
        raise _invitation_unavailable()
    return invite, reseller


@invitation_router.get("/{invitation_id}")
async def get_sales_invitation(invitation_id: Identifier, user: dict = Depends(get_current_user)):
    async with get_db_session() as db:
        invite, reseller = await _sales_invitation(db, invitation_id, user["user_id"])
        return {"reseller_name": reseller.name, "accepted": invite.accepted_at is not None}


@invitation_router.post("/{invitation_id}/accept")
async def accept_sales_invitation(invitation_id: Identifier, request: Request, user: dict = Depends(get_current_user)):
    try:
        async with get_db_session() as db:
            user_id = user["user_id"]
            invite, reseller = await _sales_invitation(db, invitation_id, user_id, lock=True)
            if invite.accepted_at is not None:
                raise _invitation_unavailable()
            account = await db.get(User, user_id, with_for_update=True)
            if account is None or account.is_deleted or not account.is_active or await db.scalar(
                select(ResellerMember.id).where(ResellerMember.user_id == user_id,
                    or_(ResellerMember.reseller_id == reseller.id, ResellerMember.status == "active"))
            ):
                raise _invitation_unavailable()
            at = datetime.now(timezone.utc)
            member = ResellerMember(id=generate_id(), reseller_id=reseller.id, user_id=user_id, role="sales",
                                    status="active", max_discount_bps=invite.max_discount_bps, created_at=at)
            db.add(member)
            invite.accepted_at = at
            _portal_audit(db, request, member, "reseller.member.accept", "reseller_member", member.id, at,
                          {"invitation_id": invite.id, "max_discount_bps": member.max_discount_bps})
            return {"status": "accepted"}
    except IntegrityError as error:
        raise _invitation_unavailable() from error


@router.patch("/members/{member_id}")
async def update_sales(member_id: Identifier, body: SalesUpdate, request: Request,
                       user: dict = Depends(get_current_user)):
    try:
        async with _portal(user, role="admin", write=True) as (db, actor, _, at):
            row = await _sales_member(db, actor.reseller_id, member_id)
            account = await db.get(User, row.user_id)
            before = _sales_view(row, account.username)
            if body.max_discount_bps is not None:
                row.max_discount_bps = body.max_discount_bps
            if body.status is not None:
                if body.status == "active" and (account.is_deleted or not account.is_active):
                    raise AttributionError("RESELLER_MEMBER_USER_NOT_FOUND", 404)
                row.status = body.status
                if body.status == "disabled":
                    await db.execute(update(ResellerSalesInvitation).where(*_pending_invitations(actor.reseller_id), or_(
                        ResellerSalesInvitation.target_user_id == row.user_id,
                        ResellerSalesInvitation.target.in_((row.user_id, account.username)),
                    )).values(revoked_at=at))
            updated = _sales_view(row, account.username)
            if before != updated:
                _portal_audit(db, request, actor, "reseller.member.update", "reseller_member", member_id, at,
                              {"before": before, "after": updated})
            return updated
    except IntegrityError as error:
        raise HTTPException(409, detail={"code": "RESELLER_MEMBER_EXISTS"}) from error


@router.get("/coupons")
async def list_coupons(pager: Annotated[Pager, Depends()], user: dict = Depends(get_current_user)):
    async with _portal(user) as (db, member, _, at):
        scope = coupon_scope(member)
        rows = await db.execute(select(ResellerCoupon, coupon_used()).where(*scope)
            .order_by(ResellerCoupon.created_at.desc(), ResellerCoupon.id.desc()).offset(pager.offset).limit(pager.page_size))
        total = await db.scalar(select(func.count()).select_from(ResellerCoupon).where(*scope))
        return pager.result([coupon_view(row, used=used, at=at) for row, used in rows], total)


@router.get("/coupons/{coupon_id}")
async def get_coupon(coupon_id: Identifier, user: dict = Depends(get_current_user)):
    async with _portal(user) as (db, member, _, at):
        result = (await db.execute(select(ResellerCoupon, coupon_used()).where(
            *coupon_scope(member), ResellerCoupon.id == coupon_id,
        ))).one_or_none()
        if result is None:
            raise AttributionError("RESELLER_COUPON_NOT_FOUND", 404)
        coupon, used = result
        return coupon_view(coupon, used=used, at=at)


@router.post("/coupons", status_code=201)
async def issue_coupon(body: PortalCoupon, request: Request, user: dict = Depends(get_current_user)):
    async with _portal(user, write=True) as (db, member, reseller, at):
        expires = utc(body.expires_at)
        if expires <= at or expires > utc(reseller.contract_ends_at):
            raise AttributionError("RESELLER_COUPON_EXPIRY", 422)
        if body.scope == "topup":
            if body.plan_id is not None:
                raise AttributionError("RESELLER_COUPON_WRONG_PRODUCT", 422)
            if expires - at > timedelta(days=30):
                raise AttributionError("RESELLER_COUPON_DURATION", 422)
            if body.discount_bps < MIN_TOPUP_DISCOUNT_BPS:
                raise AttributionError("RESELLER_TOPUP_DISCOUNT_TOO_SMALL", 422)
            if body.discount_bps > 4900:
                raise AttributionError("RESELLER_COUPON_PRICE_TOO_LOW", 422)
        issuer = None
        if member.role == "sales":
            if body.issuer_member_id not in {None, member.id}:
                raise AttributionError("RESELLER_ACCESS_DENIED", 403)
            issuer = member
        elif body.issuer_member_id is not None:
            issuer = await _sales_member(db, reseller.id, body.issuer_member_id)
            if issuer.status != "active":
                raise AttributionError("RESELLER_MEMBER_NOT_FOUND", 404)
        if issuer is not None and body.discount_bps > issuer.max_discount_bps:
            raise AttributionError("RESELLER_COUPON_SALES_LIMIT", 422)
        row = ResellerCoupon(
            id=generate_id(), code=token_hex(12).upper(), reseller_id=reseller.id, created_by_user_id=member.user_id,
            issuer_member_id=issuer.id if issuer else None, scope=body.scope, plan_id=body.plan_id,
            status="active", discount_bps=body.discount_bps, valid_from=at, expires_at=expires, created_at=at,
        )
        db.add(row)
        _portal_audit(db, request, member, "reseller.coupon.create", "reseller_coupon", row.id, at,
                      {"issuer_member_id": row.issuer_member_id, "discount_bps": row.discount_bps, "scope": row.scope})
        return coupon_view(row, used=False, at=at)


@router.get("/commissions")
async def list_commissions(pager: Annotated[Pager, Depends()], sales_member_id: Identifier | None = None,
                           user: dict = Depends(get_current_user)):
    async with _portal(user) as (db, member, reseller, at):
        if sales_member_id is not None:
            if member.role == "sales" and sales_member_id != member.id:
                raise AttributionError("RESELLER_ACCESS_DENIED", 403)
            await _sales_member(db, reseller.id, sales_member_id)
        owner = member.id if member.role == "sales" else sales_member_id
        scope = [ResellerCommission.reseller_id == reseller.id]
        if owner is not None:
            scope.append(ResellerCommission.sales_member_id == owner)
        rows = await db.scalars(select(ResellerCommission).where(*scope)
            .order_by(ResellerCommission.paid_at.desc(), ResellerCommission.order_id.desc())
            .offset(pager.offset).limit(pager.page_size))
        total = await db.scalar(select(func.count()).select_from(ResellerCommission).where(*scope))
        return pager.result([commission_view(row, at=at) for row in rows], total)


@router.get("/statements")
async def list_statements(pager: Annotated[Pager, Depends()], user: dict = Depends(get_current_user)):
    async with _portal(user, role="admin") as (db, _, reseller, at):
        scope = ResellerStatement.reseller_id == reseller.id
        rows = await db.scalars(select(ResellerStatement).where(scope).order_by(ResellerStatement.month.desc())
                                .offset(pager.offset).limit(pager.page_size))
        total = await db.scalar(select(func.count()).select_from(ResellerStatement).where(scope))
        return pager.result([statement_view(row, at) for row in rows], total)


@router.get("/statements/{month}/export")
async def export_statement(month: str, user: dict = Depends(get_current_user)):
    async with _portal(user, role="admin") as (db, _, reseller, _at):
        try:
            statement = await require_statement(db, reseller.id, parse_month(month))
        except BillingError as error:
            raise HTTPException(422 if error.code == "STATEMENT_INVALID_MONTH" else 404,
                                detail={"code": error.code}) from error
        contents = statement_csv(statement, await statement_items(db, statement.id))
    return Response(contents, media_type="text/csv", headers={
        "Content-Disposition": f'attachment; filename="reseller-statement-{month}.csv"',
    })


@router.post("/referral")
async def create_referral(user: dict = Depends(get_current_user)):
    async with get_db_session() as db:
        try:
            member, reseller = await require_member(db, user["user_id"], datetime.now(timezone.utc), role="sales")
        except AttributionError as error:
            raise _http_error(error) from error
        ends = utc(reseller.contract_ends_at)
        token = create_reseller_referral_token(member.id, ends)
    return {"path": "/register?" + urlencode({"reseller_referral": token}), "expires_at": ends}


@router.post("/customer-reports", status_code=201)
async def create_report(body: CustomerReportBody, user: dict = Depends(get_current_user)):
    at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        try:
            member, _ = await require_member(db, user["user_id"], at, role="sales", lock=True)
            row = await report_customer(db, member, body.phone_number, at)
        except AttributionError as error:
            raise _http_error(error) from error
    return {"id": row.id, "expires_at": row.expires_at}


@router.post("/customers/transfer")
async def transfer_customers(body: CustomerTransferBody, request: Request, user: dict = Depends(get_current_user)):
    at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        try:
            actor, _ = await require_member(db, user["user_id"], at, role="admin", lock=True)
        except AttributionError as error:
            raise _http_error(error) from error
        if body.from_sales_member_id == body.to_sales_member_id:
            raise HTTPException(422, detail={"code": "RESELLER_TRANSFER_SAME_MEMBER"})
        source = None
        if body.from_sales_member_id is not None:
            source = await db.get(ResellerMember, body.from_sales_member_id)
            if source is None or source.reseller_id != actor.reseller_id or source.role != "sales":
                raise HTTPException(404, detail={"code": "RESELLER_TRANSFER_MEMBER_NOT_FOUND"})
        elif not body.workspace_ids:
            raise HTTPException(422, detail={"code": "RESELLER_TRANSFER_CUSTOMERS_REQUIRED"})
        destination = await db.get(ResellerMember, body.to_sales_member_id)
        if (destination is None or destination.reseller_id != actor.reseller_id
                or destination.role != "sales" or destination.status != "active"):
            raise HTTPException(404, detail={"code": "RESELLER_TRANSFER_MEMBER_NOT_FOUND"})
        query = select(ResellerCustomer).where(
            ResellerCustomer.reseller_id == actor.reseller_id, ResellerCustomer.released_at.is_(None),
            ResellerCustomer.sales_member_id == body.from_sales_member_id,
        )
        requested = set(body.workspace_ids or ())
        if requested:
            query = query.where(ResellerCustomer.workspace_id.in_(requested))
        rows = (await db.scalars(query.with_for_update())).all()
        if requested - {row.workspace_id for row in rows}:
            raise HTTPException(409, detail={"code": "RESELLER_TRANSFER_CUSTOMER_CHANGED"})
        for row in rows:
            row.sales_member_id = destination.id
            db.add(AuditLog(
                id=generate_id(), user_id=actor.user_id, workspace_id=row.workspace_id,
                action="reseller.customer.transfer", resource_type="reseller_customer", resource_id=row.id,
                details={"reseller_id": actor.reseller_id, "from_sales_member_id": body.from_sales_member_id,
                         "to_sales_member_id": destination.id},
                ip_address=request.client.host if request.client else None,
                user_agent=(request.headers.get("user-agent") or "")[:512] or None,
                created_at=at.replace(tzinfo=None),
            ))
    return {"transferred": len(rows)}
