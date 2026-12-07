"""PostgreSQL serializes concurrent refund requests and local reconciliation."""
import asyncio
from decimal import Decimal

import pytest

from sqlalchemy import func, select

from billing import media, refunds
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.billing import BillingRefund, CreditLedger
from tests.integration.test_billing_postgres import postgres  # noqa: F401
from tests.unit.test_billing_refunds import RefundGateway, subscription_fixture, usage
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
    from billing.service import UsageMeter, lock_balance, post_ledger
    from session.session import create_session

    operator, buyer, order, clock = await subscription_fixture(monkeypatch)
    workspace = buyer["default_workspace_id"]
    session = await create_session(user_id=buyer["id"], workspace_id=workspace, title="Refund admission")
    async with get_db_session() as db:
        account = await lock_balance(db, workspace)
        post_ledger(db, account, amount=Decimal(100), kind="topup", reference_id="fixture", key="fixture:topup")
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
            await asyncio.wait_for(lock_balance(db, workspace), 1)
        with pytest.raises(media.InsufficientMediaCredits):
            async with media.hold_for_submit(None, workspace_id=workspace, credits=Decimal(21000), step="compose"):
                pytest.fail("A pending refund must reserve the subscribed credits")
        with pytest.raises(media.BillingError, match="pending refund"):
            await UsageMeter.start(model_id="openai/gpt-6.2-sol", session_id=session.id)
        async with media.hold_for_submit(None, workspace_id=workspace, credits=Decimal(75), step="compose"):
            pass
        await usage(workspace, video=Decimal(75), at=clock[0])
    finally:
        release.set()
        result = await refund
    assert len(gateway.requests) == 1
    assert result["refund_fen"] == 49900
    assert Decimal(result["reclaimed_video_credits"]) == 52500
    async with get_db_session() as db:
        assert (await lock_balance(db, workspace)).balance == 25


async def test_refund_waits_for_preexisting_model_usage(postgres, payment_adapter, monkeypatch):
    from billing.service import BillingError, UsageMeter
    from session.session import create_session

    operator, buyer, order, _ = await subscription_fixture(monkeypatch)
    session = await create_session(user_id=buyer["id"], workspace_id=buyer["default_workspace_id"], title="Busy")
    gateway = RefundGateway()
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    meter = await UsageMeter.start(model_id="openai/gpt-6.2-sol", session_id=session.id)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]
    with pytest.raises(BillingError) as refusal:
        await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    assert refusal.value.code == "REFUND_USAGE_PENDING" and gateway.requests == []
    await meter.finish(None)
    result = await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    assert result["status"] == "refunded" and len(gateway.requests) == 1
