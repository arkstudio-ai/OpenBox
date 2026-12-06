"""Concurrent monthly generation and settlement use real PostgreSQL locks."""
import asyncio
from datetime import date

from sqlalchemy import func, select

from db.base import get_db_session
from db.models.reseller import ResellerCommission, ResellerStatement, ResellerStatementLine
from reseller.statements import generate_statement, month_bounds, record_invoice, record_payment
from tests.integration.test_billing_postgres import postgres  # noqa: F401
from tests.unit.test_admin_resellers import account, client_for, create_reseller
from tests.unit.test_reseller_statements import seed_commission


async def test_current_month_is_unique_and_platform_payment_finalizes_once(postgres):
    operator, buyer = await account(), await account()
    month = date(2026, 11, 1)
    start, end = month_bounds(month)
    async with client_for(operator["id"]) as client:
        reseller = await create_reseller(client)
    sale = await seed_commission(reseller, buyer, 20612, "available", start)

    async def generate():
        async with get_db_session() as db:
            _, changed = await generate_statement(db, reseller, month, end)
            return changed

    async def pay():
        async with get_db_session() as db:
            _, changed = await record_payment(db, reseller, month, "fixture-payout", 20612, end)
            return changed

    assert sum(await asyncio.gather(*(generate() for _ in range(6)))) == 1
    async with get_db_session() as db:
        await record_invoice(db, reseller, month, "fixture-invoice", 20612, end)
    assert sum(await asyncio.gather(*(pay() for _ in range(6)))) == 1
    async with get_db_session() as db:
        assert await db.scalar(select(func.count()).select_from(ResellerStatement)) == 1
        assert await db.scalar(select(func.count()).select_from(ResellerStatementLine)) == 1
        assert (await db.get(ResellerCommission, sale)).status == "settled"
