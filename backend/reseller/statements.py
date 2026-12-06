"""Build Beijing calendar-month statements from eligible commissions."""
import csv
from dataclasses import dataclass
from datetime import date, datetime, time
from io import StringIO

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.service import BillingError
from billing.subscriptions import CHINA, add_months, utc
from core.identifier import ascending
from db.models.reseller import Reseller, ResellerCommission, ResellerStatement, ResellerStatementLine
from reseller.commissions import advance_commissions


@dataclass(frozen=True)
class StatementItem:
    order_id: str
    kind: str
    amount_fen: int
    occurred_at: datetime


def month_bounds(month: date) -> tuple[datetime, datetime]:
    start = utc(datetime.combine(month, time.min, tzinfo=CHINA))
    return start, add_months(start, 1)


def parse_month(value: str) -> date:
    try:
        if len(value) != 7 or value[4] != "-":
            raise ValueError
        month = date.fromisoformat(f"{value}-01")
        month_bounds(month)
        return month
    except (ValueError, OverflowError) as exc:
        raise BillingError("STATEMENT_INVALID_MONTH", "Choose a month in YYYY-MM format") from exc


def statement_view(statement: ResellerStatement, at: datetime) -> dict:
    _, end = month_bounds(statement.month)
    return {
        "id": statement.id, "reseller_id": statement.reseller_id,
        "month": statement.month.strftime("%Y-%m"), "total_fen": statement.total_fen,
        "generated_at": utc(statement.generated_at), "period_closed": end <= at,
        "invoice_number": statement.invoice_number, "invoice_received_at": statement.invoice_received_at,
        "payment_reference": statement.payment_reference, "paid_at": statement.paid_at,
    }


async def require_reseller_for_statement(db: AsyncSession, reseller_id: str) -> None:
    if await db.get(Reseller, reseller_id, with_for_update=True) is None:
        raise BillingError("RESELLER_NOT_FOUND", "Reseller not found")


async def get_statement(db: AsyncSession, reseller_id: str, month: date) -> ResellerStatement | None:
    return await db.scalar(select(ResellerStatement).where(
        ResellerStatement.reseller_id == reseller_id, ResellerStatement.month == month,
    ))


async def require_statement(db: AsyncSession, reseller_id: str, month: date) -> ResellerStatement:
    result = await get_statement(db, reseller_id, month)
    if result is None:
        raise BillingError("STATEMENT_NOT_FOUND", "Generate the statement first")
    return result


async def statement_items(db: AsyncSession, statement_id: str) -> list[StatementItem]:
    return [StatementItem(row.order_id, row.kind, row.amount_fen, utc(row.occurred_at))
            for row in await db.scalars(select(ResellerStatementLine).where(
                ResellerStatementLine.statement_id == statement_id,
            ).order_by(ResellerStatementLine.order_id, ResellerStatementLine.kind))]


async def _eligible(db: AsyncSession, reseller_id: str, month: date, at: datetime) -> list[ResellerCommission]:
    await advance_commissions(db, reseller_id, at)
    start, end = month_bounds(month)
    commission = ResellerCommission
    return list(await db.scalars(select(commission).where(
        commission.reseller_id == reseller_id,
        or_(
            and_(commission.status == "available", commission.available_at >= start,
                 commission.available_at < end, commission.available_at <= at),
            and_(commission.status == "reversed", commission.settled_at.is_not(None),
                 commission.reversed_at >= start, commission.reversed_at < end, commission.reversed_at <= at),
        ),
    ).order_by(commission.order_id).with_for_update()))


def _item(row: ResellerCommission) -> StatementItem:
    if row.status == "reversed":
        return StatementItem(row.order_id, "reversal", -row.amount_fen, utc(row.reversed_at))
    return StatementItem(row.order_id, "commission", row.amount_fen, utc(row.available_at))


async def generate_statement(db: AsyncSession, reseller_id: str, month: date,
                             at: datetime) -> tuple[ResellerStatement, bool]:
    start, _ = month_bounds(month)
    if start > at:
        raise BillingError("STATEMENT_FUTURE_MONTH", "The selected month has not started")
    await require_reseller_for_statement(db, reseller_id)
    statement = await get_statement(db, reseller_id, month)
    if statement is not None and statement.paid_at is not None:
        return statement, False
    items = [_item(row) for row in await _eligible(db, reseller_id, month, at)]
    if statement is None:
        statement = ResellerStatement(id=ascending("statement"), reseller_id=reseller_id, month=month,
                                      total_fen=0, generated_at=at)
        db.add(statement)
        await db.flush()
    else:
        if await statement_items(db, statement.id) == items:
            return statement, False
        await db.execute(delete(ResellerStatementLine).where(ResellerStatementLine.statement_id == statement.id))
        # The previous invoice remains in the audit history. The revised total
        # needs the invoice for the revised statement before payment.
        statement.invoice_number = None
        statement.invoice_received_at = None
    statement.total_fen = sum(item.amount_fen for item in items)
    statement.generated_at = at
    for item in items:
        db.add(ResellerStatementLine(
            statement_id=statement.id, order_id=item.order_id, kind=item.kind,
            amount_fen=item.amount_fen, occurred_at=item.occurred_at,
        ))
    await db.flush()
    return statement, True


def _check_total(statement: ResellerStatement, expected_total_fen: int) -> None:
    if statement.total_fen != expected_total_fen:
        raise BillingError("STATEMENT_CHANGED", "Review the current statement total")


async def record_invoice(db: AsyncSession, reseller_id: str, month: date, number: str,
                         expected_total_fen: int, at: datetime) -> tuple[ResellerStatement, bool]:
    await require_reseller_for_statement(db, reseller_id)
    statement = await require_statement(db, reseller_id, month)
    _check_total(statement, expected_total_fen)
    if statement.invoice_number == number:
        return statement, False
    if statement.paid_at is not None:
        raise BillingError("STATEMENT_ALREADY_PAID", "The statement has already been settled")
    statement.invoice_number, statement.invoice_received_at = number, at
    return statement, True


async def record_payment(db: AsyncSession, reseller_id: str, month: date, reference: str,
                          expected_total_fen: int, at: datetime) -> tuple[ResellerStatement, bool]:
    await require_reseller_for_statement(db, reseller_id)
    statement = await require_statement(db, reseller_id, month)
    _check_total(statement, expected_total_fen)
    if statement.paid_at is not None:
        if statement.payment_reference == reference:
            return statement, False
        raise BillingError("STATEMENT_ALREADY_PAID", "The statement has already been settled")
    if month_bounds(month)[1] > at:
        raise BillingError("STATEMENT_PERIOD_OPEN", "Settle the statement after the month closes")
    rows = await _eligible(db, reseller_id, month, at)
    if await statement_items(db, statement.id) != [_item(row) for row in rows]:
        raise BillingError("STATEMENT_CHANGED", "Regenerate the statement before recording a payment")
    if statement.total_fen > 0 and statement.invoice_received_at is None:
        raise BillingError("STATEMENT_INVOICE_REQUIRED", "Record the invoice before recording payment")
    for row in rows:
        if row.status == "available":
            row.status, row.settled_at = "settled", at
    statement.payment_reference, statement.paid_at = reference, at
    return statement, True


def statement_csv(statement: ResellerStatement, items: list[StatementItem]) -> str:
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow(("month", "order_id", "kind", "amount_fen", "currency", "occurred_at"))
    for item in sorted(items, key=lambda row: (row.occurred_at, row.order_id, row.kind)):
        order_id = item.order_id if not item.order_id.startswith(("=", "+", "-", "@", "\t", "\r")) else "'" + item.order_id
        writer.writerow((statement.month.strftime("%Y-%m"), order_id, item.kind, item.amount_fen, "CNY",
                         item.occurred_at.isoformat()))
    return "\ufeff" + buffer.getvalue()
