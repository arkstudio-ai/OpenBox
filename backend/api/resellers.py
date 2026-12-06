"""Customer attribution commands for active reseller members."""
from datetime import datetime, timezone
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from auth.jwt import create_reseller_referral_token
from auth.middleware import get_current_user
from core.identifier import generate_id
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.reseller import ResellerCustomer, ResellerMember
from reseller.attribution import AttributionError, report_customer, require_member, utc


router = APIRouter(prefix="/api/reseller", tags=["reseller"])
Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class CustomerReportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone_number: str = Field(min_length=1, max_length=64)


class CustomerTransferBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_sales_member_id: Identifier
    to_sales_member_id: Identifier
    workspace_ids: list[Identifier] | None = Field(default=None, min_length=1, max_length=1000)


def _http_error(error: AttributionError) -> HTTPException:
    code = ("RESELLER_REPORT_INELIGIBLE" if error.code == "RESELLER_REPORT_PAID_DIRECT_CUSTOMER"
            else error.code)
    return HTTPException(error.status, detail={"code": code})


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
            member, _ = await require_member(db, user["user_id"], at, role="sales")
            row = await report_customer(db, member, body.phone_number, at)
        except AttributionError as error:
            raise _http_error(error) from error
    return {"id": row.id, "expires_at": row.expires_at}


@router.post("/customers/transfer")
async def transfer_customers(body: CustomerTransferBody, request: Request, user: dict = Depends(get_current_user)):
    at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        try:
            actor, _ = await require_member(db, user["user_id"], at, role="admin")
        except AttributionError as error:
            raise _http_error(error) from error
        if body.from_sales_member_id == body.to_sales_member_id:
            raise HTTPException(422, detail={"code": "RESELLER_TRANSFER_SAME_MEMBER"})
        source = await db.get(ResellerMember, body.from_sales_member_id)
        destination = await db.get(ResellerMember, body.to_sales_member_id)
        if (source is None or destination is None or source.reseller_id != actor.reseller_id
                or destination.reseller_id != actor.reseller_id or source.role != "sales"
                or destination.role != "sales" or destination.status != "active"):
            raise HTTPException(404, detail={"code": "RESELLER_TRANSFER_MEMBER_NOT_FOUND"})
        query = select(ResellerCustomer).where(
            ResellerCustomer.reseller_id == actor.reseller_id, ResellerCustomer.released_at.is_(None),
            ResellerCustomer.sales_member_id == source.id,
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
                details={"reseller_id": actor.reseller_id, "from_sales_member_id": source.id,
                         "to_sales_member_id": destination.id},
                ip_address=request.client.host if request.client else None,
                user_agent=(request.headers.get("user-agent") or "")[:512] or None,
                created_at=at.replace(tzinfo=None),
            ))
    return {"transferred": len(rows)}
