"""PostgreSQL serializes concurrent refund requests and local reconciliation."""
import asyncio

from sqlalchemy import func, select

from billing import refunds
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.billing import BillingRefund, CreditLedger
from tests.integration.test_billing_postgres import postgres  # noqa: F401
from tests.unit.test_billing_refunds import RefundGateway, subscription_fixture
from tests.unit.test_reseller_checkout import payment_adapter  # noqa: F401


async def test_concurrent_admin_refunds_spend_once_and_write_one_audit_receipt(postgres, payment_adapter, monkeypatch):
    operator, _, order, _ = await subscription_fixture(monkeypatch)
    gateway = RefundGateway()
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    quote = await refunds.quote_refund(order["id"])
    results = await asyncio.gather(*(refunds.refund_subscription(
        order["id"], quote["refund_fen"], actor_id=operator["id"],
    ) for _ in range(8)))
    assert sum(not result["duplicate"] for result in results) == 1
    assert len(gateway.requests) == 1
    async with get_db_session() as db:
        receipt = await db.get(BillingRefund, order["id"])
        assert receipt.completed_at is not None
        assert (await db.get(AuditLog, receipt.request_id)).action == "admin.refund_order"
        count = await db.scalar(select(func.count()).select_from(CreditLedger).where(
            CreditLedger.idempotency_key == f"refund:{order['id']}",
        ))
        assert count == 1


async def test_slow_refund_does_not_block_another_wallet_admission(postgres, payment_adapter, monkeypatch):
    from billing.service import lock_balance

    operator, buyer, order, _ = await subscription_fixture(monkeypatch)
    started, release = asyncio.Event(), asyncio.Event()
    gateway = RefundGateway()
    send = gateway.refund_payment

    async def delayed_send(**details):
        started.set()
        await release.wait()
        await send(**details)

    gateway.refund_payment = delayed_send
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]
    refund = asyncio.create_task(refunds.refund_subscription(order["id"], amount, actor_id=operator["id"]))
    try:
        await asyncio.wait_for(started.wait(), 5)
        async with get_db_session() as db:
            await asyncio.wait_for(lock_balance(db, buyer["default_workspace_id"]), 1)
    finally:
        release.set()
        await refund
    assert len(gateway.requests) == 1
