"""Platform administration for reseller contracts, members, and coupons."""
from datetime import datetime, timezone
from secrets import token_hex
from sqlite3 import SQLITE_CONSTRAINT_UNIQUE
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from auth.middleware import require_admin
from billing.service import BillingError
from core.identifier import generate_id
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.reseller import Reseller, ResellerCommission, ResellerCoupon, ResellerCustomer, ResellerMember, ResellerStatement
from db.models.user import User
from reseller.attribution import find_accounts
from reseller.coupons import CouponCode
from reseller.commissions import advance_commissions, commission_view
from reseller.statements import (
    generate_statement, parse_month, record_invoice, record_payment, require_statement,
    statement_csv, statement_items, statement_view,
)


router = APIRouter(prefix="/api/admin/resellers", tags=["admin-resellers"], dependencies=[Depends(require_admin)])
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


@router.get("/{reseller_id}/commissions")
async def reseller_commissions(reseller_id: Identifier, page: int = Query(1, ge=1, le=100000),
                               page_size: int = Query(50, ge=1, le=100)):
    async with get_db_session() as db:
        if await db.get(Reseller, reseller_id) is None:
            raise HTTPException(404, "Reseller not found")
        await advance_commissions(db, reseller_id, datetime.now(timezone.utc))
        scope = ResellerCommission.reseller_id == reseller_id
        total = await db.scalar(select(func.count()).select_from(ResellerCommission).where(scope))
        rows = (await db.scalars(select(ResellerCommission).where(scope)
                .order_by(ResellerCommission.paid_at.desc(), ResellerCommission.order_id.desc())
                .offset((page - 1) * page_size).limit(page_size))).all()
        return {"items": [commission_view(row) for row in rows], "total": total,
                "page": page, "page_size": page_size}


class ResellerCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    contract_starts_at: AwareDatetime
    contract_ends_at: AwareDatetime
    settlement_info: dict = Field(default_factory=dict)
    status: Literal["active", "disabled", "terminated"] = "active"

    @model_validator(mode="after")
    def validate_contract_dates(self):
        if self.contract_ends_at <= self.contract_starts_at:
            raise ValueError("Contract end must follow its start")
        return self


class ResellerMemberCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # ``user`` takes an account ID, a username or a phone number; ``user_id``
    # stays for callers that already hold the ID.
    user: Identifier | None = None
    user_id: Identifier | None = None
    role: Literal["admin", "sales"]
    max_discount_bps: int = Field(default=0, strict=True, ge=0, le=10000)

    @model_validator(mode="after")
    def validate_one_account(self):
        if (self.user is None) == (self.user_id is None):
            raise ValueError("Give exactly one of user and user_id")
        return self


class ResellerTermination(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_customers: int = Field(ge=0)


class ResellerCouponCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: CouponCode | None = None
    issuer_member_id: Identifier | None = None
    scope: Literal["subscription", "topup"]
    plan_id: Literal["pro", "max"] | None = None
    discount_bps: int = Field(strict=True, ge=1, le=9999)
    valid_from: AwareDatetime | None = None
    expires_at: AwareDatetime

    @model_validator(mode="after")
    def validate_coupon_plan(self):
        if self.plan_id is not None and self.scope != "subscription":
            raise ValueError("Only subscription coupons can target a plan")
        return self


StatementReference = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class StatementInvoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    invoice_number: StatementReference
    expected_total_fen: int


class StatementPayment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    payment_reference: StatementReference
    expected_total_fen: int


def _audit(db, request: Request, actor_id: str, resource_type: str, resource_id: str,
           details: dict, *, operation: str = "create"):
    db.add(AuditLog(
        id=generate_id(), user_id=actor_id, workspace_id=None,
        action=f"admin.{resource_type}.{operation}", resource_type=resource_type, resource_id=resource_id,
        details=details, ip_address=request.client.host if request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:512] or None,
        created_at=datetime.now(timezone.utc).replace(tzinfo=None),
    ))


def _is_unique_conflict(error: IntegrityError) -> bool:
    original = error.orig
    return (getattr(original, "sqlstate", None) == "23505"
            or getattr(original, "sqlite_errorcode", None) == SQLITE_CONSTRAINT_UNIQUE)


@router.get("")
async def list_resellers(page: int = Query(1, ge=1, le=100000), page_size: int = Query(30, ge=1, le=100),
                         q: str = Query("", max_length=128)):
    scope = [Reseller.name.icontains(q.strip(), autoescape=True)] if q.strip() else []
    async with get_db_session() as db:
        total = await db.scalar(select(func.count()).select_from(Reseller).where(*scope))
        customers = (select(func.count()).select_from(ResellerCustomer).where(
            ResellerCustomer.reseller_id == Reseller.id, ResellerCustomer.released_at.is_(None),
        ).correlate(Reseller).scalar_subquery())
        rows = await db.execute(select(Reseller, customers).where(*scope)
            .order_by(Reseller.created_at.desc(), Reseller.id.desc())
            .offset((page - 1) * page_size).limit(page_size))
        return {"items": [{"id": row.id, "name": row.name, "status": row.status,
                           "contract_starts_at": row.contract_starts_at, "contract_ends_at": row.contract_ends_at,
                           "active_customers": count} for row, count in rows],
                "total": total, "page": page, "page_size": page_size}


@router.post("", status_code=201)
async def create_reseller(body: ResellerCreate, request: Request, admin: dict = Depends(require_admin)):
    at = datetime.now(timezone.utc)
    fields = body.model_dump()
    reseller_id = generate_id()
    async with get_db_session() as db:
        db.add(Reseller(id=reseller_id, created_at=at, updated_at=at, **fields))
        _audit(db, request, admin["user_id"], "reseller", reseller_id, {"status": body.status})
    return {"id": reseller_id, **fields}


@router.post("/{reseller_id}/members", status_code=201)
async def create_reseller_member(
    reseller_id: Identifier, body: ResellerMemberCreate, request: Request, admin: dict = Depends(require_admin),
):
    member_id = generate_id()
    try:
        async with get_db_session() as db:
            if await db.get(Reseller, reseller_id) is None:
                raise HTTPException(404, detail={"code": "RESELLER_NOT_FOUND"})
            if body.user_id is not None:
                account = await db.get(User, body.user_id)
            else:
                matches = await find_accounts(db, body.user, active_only=False)
                if len(matches) > 1:
                    raise HTTPException(409, detail={"code": "RESELLER_MEMBER_USER_AMBIGUOUS"})
                account = await db.get(User, matches[0]) if matches else None
            if account is None:
                raise HTTPException(404, detail={"code": "RESELLER_MEMBER_USER_NOT_FOUND"})
            fields = {"user_id": account.id, "role": body.role, "max_discount_bps": body.max_discount_bps}
            username = account.username
            db.add(ResellerMember(
                id=member_id, reseller_id=reseller_id, status="active",
                created_at=datetime.now(timezone.utc), **fields,
            ))
            _audit(db, request, admin["user_id"], "reseller_member", member_id, {"reseller_id": reseller_id, **fields})
    except IntegrityError as error:
        if _is_unique_conflict(error):
            raise HTTPException(409, detail={"code": "RESELLER_MEMBER_EXISTS"}) from error
        raise
    return {"id": member_id, "reseller_id": reseller_id, "status": "active", "username": username, **fields}


@router.post("/{reseller_id}/coupons", status_code=201)
async def create_reseller_coupon(
    reseller_id: Identifier, body: ResellerCouponCreate, request: Request, admin: dict = Depends(require_admin),
):
    at = datetime.now(timezone.utc)
    starts = body.valid_from or at
    if body.expires_at <= starts or body.expires_at <= at:
        raise HTTPException(422, detail={"code": "RESELLER_COUPON_DATES_INVALID"})
    fields = {
        **body.model_dump(exclude={"code", "valid_from"}),
        "code": body.code.upper() if body.code else token_hex(12).upper(),
        "valid_from": starts,
    }
    coupon_id = generate_id()
    try:
        async with get_db_session() as db:
            if await db.get(Reseller, reseller_id) is None:
                raise HTTPException(404, detail={"code": "RESELLER_NOT_FOUND"})
            if body.issuer_member_id:
                issuer = await db.get(ResellerMember, body.issuer_member_id)
                if issuer is None or issuer.reseller_id != reseller_id or issuer.status != "active":
                    raise HTTPException(422, detail={"code": "RESELLER_COUPON_ISSUER_INVALID"})
            db.add(ResellerCoupon(
                id=coupon_id, reseller_id=reseller_id, created_by_user_id=admin["user_id"],
                status="active", created_at=at, **fields,
            ))
            _audit(db, request, admin["user_id"], "reseller_coupon", coupon_id, {
                "reseller_id": reseller_id, "issuer_member_id": body.issuer_member_id,
                "scope": body.scope, "discount_bps": body.discount_bps,
            })
    except IntegrityError as error:
        if _is_unique_conflict(error):
            raise HTTPException(409, detail={"code": "RESELLER_COUPON_CODE_EXISTS"}) from error
        raise
    return {"id": coupon_id, "reseller_id": reseller_id, "created_by_user_id": admin["user_id"],
            "status": "active", **fields}


@router.get("/{reseller_id}/termination-preview")
async def termination_preview(reseller_id: Identifier):
    async with get_db_session() as db:
        reseller = await db.get(Reseller, reseller_id)
        if reseller is None:
            raise HTTPException(404, detail={"code": "RESELLER_NOT_FOUND"})
        count = await db.scalar(select(func.count()).select_from(ResellerCustomer).where(
            ResellerCustomer.reseller_id == reseller_id, ResellerCustomer.released_at.is_(None),
        ))
        return {"id": reseller.id, "name": reseller.name, "status": reseller.status,
                "affected_customers": count}


@router.post("/{reseller_id}/terminate")
async def terminate_reseller(reseller_id: Identifier, request: Request, body: ResellerTermination | None = None,
                             admin: dict = Depends(require_admin)):
    async with get_db_session() as db:
        reseller = await db.get(Reseller, reseller_id, with_for_update=True)
        if reseller is None:
            raise HTTPException(404, detail={"code": "RESELLER_NOT_FOUND"})
        criteria = (ResellerCustomer.reseller_id == reseller_id, ResellerCustomer.released_at.is_(None))
        at = datetime.now(timezone.utc)
        released = await db.execute(update(ResellerCustomer).where(*criteria).values(released_at=at))
        affected = released.rowcount
        if body is not None and affected != body.expected_customers:
            raise HTTPException(409, detail={"code": "RESELLER_TERMINATION_CHANGED",
                                             "affected_customers": affected})
        if reseller.status != "terminated" or affected:
            reseller.status, reseller.updated_at = "terminated", at
            _audit(db, request, admin["user_id"], "reseller", reseller_id,
                   {"released_customers": affected}, operation="terminate")
    return {"id": reseller_id, "status": "terminated", "released_customers": affected}


def _statement_error(error: BillingError) -> HTTPException:
    status = {"STATEMENT_INVALID_MONTH": 422, "STATEMENT_FUTURE_MONTH": 422,
              "RESELLER_NOT_FOUND": 404, "STATEMENT_NOT_FOUND": 404}.get(error.code, 409)
    return HTTPException(status, detail={"code": error.code, "message": str(error)})


@router.get("/{reseller_id}/statements")
async def list_statements(reseller_id: Identifier, page: int = Query(1, ge=1, le=100000),
                          page_size: int = Query(24, ge=1, le=100)):
    at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        if await db.get(Reseller, reseller_id) is None:
            raise HTTPException(404, detail={"code": "RESELLER_NOT_FOUND"})
        scope = ResellerStatement.reseller_id == reseller_id
        total = await db.scalar(select(func.count()).select_from(ResellerStatement).where(scope))
        rows = await db.scalars(select(ResellerStatement).where(scope).order_by(ResellerStatement.month.desc())
                               .offset((page - 1) * page_size).limit(page_size))
        return {"items": [statement_view(row, at) for row in rows], "total": total,
                "page": page, "page_size": page_size}


@router.post("/{reseller_id}/statements/{month}")
async def generate_month(reseller_id: Identifier, month: str, request: Request, admin: dict = Depends(require_admin)):
    at = datetime.now(timezone.utc)
    try:
        async with get_db_session() as db:
            statement, changed = await generate_statement(db, reseller_id, parse_month(month), at)
            if changed:
                _audit(db, request, admin["user_id"], "reseller_statement", statement.id,
                       {"month": month, "reseller_id": reseller_id, "total_fen": statement.total_fen},
                       operation="generate")
            return statement_view(statement, at)
    except BillingError as error:
        raise _statement_error(error) from error


@router.get("/{reseller_id}/statements/{month}/export")
async def export_statement(reseller_id: Identifier, month: str):
    try:
        async with get_db_session() as db:
            statement = await require_statement(db, reseller_id, parse_month(month))
            contents = statement_csv(statement, await statement_items(db, statement.id))
        return Response(contents, media_type="text/csv", headers={
            "Content-Disposition": f'attachment; filename="reseller-statement-{month}.csv"',
        })
    except BillingError as error:
        raise _statement_error(error) from error


@router.post("/{reseller_id}/statements/{month}/invoice")
async def register_invoice(reseller_id: Identifier, month: str, body: StatementInvoice,
                           request: Request, admin: dict = Depends(require_admin)):
    at = datetime.now(timezone.utc)
    try:
        async with get_db_session() as db:
            statement, changed = await record_invoice(db, reseller_id, parse_month(month),
                body.invoice_number, body.expected_total_fen, at)
            if changed:
                _audit(db, request, admin["user_id"], "reseller_statement", statement.id,
                       {"invoice_number": body.invoice_number, "total_fen": statement.total_fen}, operation="invoice")
            return statement_view(statement, at)
    except BillingError as error:
        raise _statement_error(error) from error


@router.post("/{reseller_id}/statements/{month}/payment")
async def register_payment(reseller_id: Identifier, month: str, body: StatementPayment,
                           request: Request, admin: dict = Depends(require_admin)):
    at = datetime.now(timezone.utc)
    try:
        async with get_db_session() as db:
            statement, changed = await record_payment(db, reseller_id, parse_month(month),
                body.payment_reference, body.expected_total_fen, at)
            if changed:
                _audit(db, request, admin["user_id"], "reseller_statement", statement.id,
                       {"payment_reference": body.payment_reference, "total_fen": statement.total_fen},
                       operation="payment")
            return statement_view(statement, at)
    except BillingError as error:
        raise _statement_error(error) from error
