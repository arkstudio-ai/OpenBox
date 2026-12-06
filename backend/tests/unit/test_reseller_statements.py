"""Monthly statements with mixed statuses, invoices, payouts and reversals."""
from csv import DictReader
from datetime import date, datetime, timedelta, timezone
from io import StringIO
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from db.base import get_db_session
from db.models.billing import PaymentOrder
from db.models.reseller import ResellerCommission, ResellerStatement, ResellerStatementLine
from reseller.statements import generate_statement, month_bounds, record_invoice, record_payment
from tests.unit.test_admin_resellers import account, client_for, create_reseller


async def seed_commission(reseller, buyer, amount, status, available_at, *, settled_at=None, reversed_at=None):
    key = uuid4().hex
    paid_at = available_at - timedelta(days=7)
    async with get_db_session() as db:
        db.add(PaymentOrder(
            id=key, workspace_id=buyer["default_workspace_id"], user_id=buyer["id"], request_key=key,
            provider="test", amount_fen=49_900, currency="CNY", credits=52_500,
            status="paid", kind="subscription", created_at=paid_at, paid_at=paid_at,
        ))
        await db.flush()
        db.add(ResellerCommission(order_id=key, reseller_id=reseller, amount_fen=amount, status=status,
                                  paid_at=paid_at, available_at=available_at,
                                  settled_at=settled_at, reversed_at=reversed_at))
    return key


async def test_statement_uses_maturity_month_and_exports_later_reversal():
    operator, buyer = await account(), await account()
    october, november = date(2026, 10, 1), date(2026, 11, 1)
    october_start, november_start = month_bounds(october)
    _, december_start = month_bounds(november)
    async with client_for(operator["id"]) as client:
        reseller = await create_reseller(client)
        other_reseller = await create_reseller(client, "Different reseller")
        base = f"/api/admin/resellers/{reseller}/statements"
        late_reversal = await seed_commission(reseller, buyer, 20612, "available", october_start + timedelta(days=15))
        october_ready = await seed_commission(reseller, buyer, 2212, "pending", november_start - timedelta(seconds=1))
        november_sale = await seed_commission(reseller, buyer, 40908, "available", november_start)
        await seed_commission(reseller, buyer, 2000, "pending", december_start + timedelta(days=40))
        await seed_commission(reseller, buyer, 8000, "settled", november_start, settled_at=december_start)
        await seed_commission(reseller, buyer, 3000, "reversed", november_start, reversed_at=november_start)
        await seed_commission(other_reseller, buyer, 90000, "available", november_start)

        async with get_db_session() as db:
            original, created = await generate_statement(db, reseller, october, november_start)
            assert created and original.total_fen == 22824
            repeat, changed = await generate_statement(db, reseller, october, november_start)
            assert repeat.id == original.id and not changed
            await record_invoice(db, reseller, october, "invoice-fixture", 22824, november_start)
            await record_payment(db, reseller, october, "payment-fixture", 22824, november_start)
        async with get_db_session() as db:
            assert (await db.get(ResellerCommission, october_ready)).status == "settled"
            refunded = await db.get(ResellerCommission, late_reversal)
            refunded.status = "reversed"
            refunded.reversed_at = november_start + timedelta(days=13)

        november_response = await client.post(base + "/2026-11")
        assert november_response.status_code == 200, november_response.text
        statement = november_response.json()
        assert statement["total_fen"] == 40908 - 20612
        assert (await client.post(base + "/2026-11")).json()["id"] == statement["id"]
        october_response = await client.post(base + "/2026-10")
        assert october_response.json()["total_fen"] == 22824
        attachment = await client.get(base + "/2026-11/export")
        assert attachment.headers["content-type"].startswith("text/csv")
        lines = list(DictReader(StringIO(attachment.content.decode("utf-8-sig"))))
        assert [(entry["order_id"], entry["kind"], entry["amount_fen"]) for entry in lines] == [
            (november_sale, "commission", "40908"), (late_reversal, "reversal", "-20612"),
        ]
        assert lines[0]["occurred_at"] == november_start.isoformat()
        assert lines[0]["month"] == "2026-11" and lines[0]["currency"] == "CNY"
        payload = {"expected_total_fen": statement["total_fen"], "payment_reference": "transfer-fixture"}
        missing = await client.post(base + "/2026-11/payment", json=payload)
        assert missing.json()["detail"]["code"] == "STATEMENT_INVOICE_REQUIRED"
        posted = await client.post(base + "/2026-11/invoice", json={
            "invoice_number": "invoice-11", "expected_total_fen": statement["total_fen"],
        })
        assert posted.status_code == 200
        assert (await client.post(base + "/2026-11/payment", json=payload)).status_code == 200
        listed = (await client.get(base)).json()["items"]
        assert [(item["month"], item["payment_reference"]) for item in listed] == [
            ("2026-11", "transfer-fixture"), ("2026-10", "payment-fixture"),
        ]

    async with get_db_session() as db:
        assert await db.scalar(select(func.count()).select_from(ResellerStatement).where(
            ResellerStatement.reseller_id == reseller,
        )) == 2
        assert await db.scalar(select(func.count()).select_from(ResellerStatementLine).where(
            ResellerStatementLine.statement_id == statement["id"],
        )) == 2
        assert (await db.get(ResellerCommission, november_sale)).status == "settled"
        assert (await db.get(ResellerCommission, late_reversal)).status == "reversed"


async def test_unpaid_statement_is_recalculated_when_a_commission_was_reversed():
    operator, buyer = await account(), await account()
    month = date(2026, 10, 1)
    start, end = month_bounds(month)
    async with client_for(operator["id"]) as client:
        reseller = await create_reseller(client)
        order = await seed_commission(reseller, buyer, 20612, "available", start + timedelta(days=2))
        base = f"/api/admin/resellers/{reseller}/statements/2026-10"
        assert (await client.post(base)).json()["total_fen"] == 20612
        assert (await client.post(base + "/invoice", json={
            "invoice_number": "initial-invoice", "expected_total_fen": 20612,
        })).status_code == 200
        async with get_db_session() as db:
            commission = await db.get(ResellerCommission, order)
            commission.status, commission.reversed_at = "reversed", end
        refused = await client.post(base + "/payment", json={
            "expected_total_fen": 20612, "payment_reference": "stale-transfer",
        })
        assert refused.json()["detail"]["code"] == "STATEMENT_CHANGED"
        refreshed = (await client.post(base)).json()
        assert refreshed["total_fen"] == 0 and refreshed["invoice_number"] is None
    async with client_for(buyer["id"], "user") as client:
        assert (await client.get(base + "/export")).status_code == 403
