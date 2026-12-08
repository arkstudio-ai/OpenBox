"""Holds that never settle on their own must not block a workspace for good.

Three paths used to: an image whose provider outcome stays unknown kept its
full price against the balance (and so blocked refunds); a voice call row left
"active" by a crashed worker blocked refunds; and a refund the payment channel
never confirmed froze the customer's remaining credits and GPT quota with no
way out.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from billing import media, refunds
from billing.service import BillingError
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.billing import BillingRefund, BillingSubscription, ImageChargeReservation
from db.models.voice import VoiceCall
from tests.unit.test_billing_refunds import RefundGateway, subscription_fixture
from tests.unit.test_reseller_checkout import payment_adapter  # noqa: F401


def _utcnow():
    return datetime.now(timezone.utc)


async def _image_hold(workspace_id: str, age: timedelta) -> None:
    at = _utcnow() - age
    async with get_db_session() as db:
        db.add(ImageChargeReservation(
            key="image:unknown-outcome", workspace_id=workspace_id, user_id="fixture", session_id="fixture",
            first_asset_id="asset-unknown", asset_ids=["asset-unknown"], model="gpt-image-2", tier=None,
            credits=Decimal(90), credits_per_cny=Decimal(300), price={}, created_at=at, check_after=at))


async def test_an_unknown_image_outcome_stops_holding_credits_after_the_hold_window(payment_adapter, monkeypatch):
    operator, buyer, order, _ = await subscription_fixture(monkeypatch)
    workspace_id = buyer["default_workspace_id"]
    gateway = RefundGateway()
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]

    await _image_hold(workspace_id, timedelta(hours=1))
    async with get_db_session() as db:
        assert await media.workspace_in_flight(db, workspace_id) > 0
    with pytest.raises(BillingError, match="in-flight usage"):
        await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    assert gateway.requests == []

    async with get_db_session() as db:
        hold = await db.get(ImageChargeReservation, "image:unknown-outcome")
        hold.created_at = _utcnow() - media.HOLD_WINDOW - timedelta(hours=1)
    async with get_db_session() as db:
        assert await media.workspace_in_flight(db, workspace_id) == 0
        # The reservation itself stays, so recovery can still settle it from the same key.
        assert await db.get(ImageChargeReservation, "image:unknown-outcome") is not None
    result = await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    assert result["status"] == "refunded"


async def test_a_voice_call_left_active_by_a_crash_stops_blocking_refunds(payment_adapter, monkeypatch):
    operator, buyer, order, _ = await subscription_fixture(monkeypatch)
    gateway = RefundGateway()
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]
    async with get_db_session() as db:
        db.add(VoiceCall(id="call-orphan", user_id=buyer["id"], workspace_id=buyer["default_workspace_id"],
                         main_session_id="fixture", client="app", model="voice", voice="voice", status="active",
                         started_at=_utcnow() - timedelta(minutes=5), price_date="2026-12-01"))
    with pytest.raises(BillingError, match="in-flight usage"):
        await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])

    async with get_db_session() as db:
        call = await db.get(VoiceCall, "call-orphan")
        call.started_at = _utcnow() - media.HOLD_WINDOW - timedelta(minutes=5)
    result = await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    assert result["status"] == "refunded"


async def test_a_refund_the_channel_never_paid_can_be_voided_and_releases_its_holds(payment_adapter, monkeypatch):
    operator, buyer, order, clock = await subscription_fixture(monkeypatch)
    workspace_id = buyer["default_workspace_id"]
    gateway = RefundGateway()
    gateway.fail = True
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]
    with pytest.raises(BillingError, match="Synthetic provider"):
        await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    async with get_db_session() as db:
        term = await db.scalar(select(BillingSubscription).where(BillingSubscription.order_id == order["id"]))
        first = (await db.get(BillingRefund, order["id"])).request_id
        assert await refunds.refund_pending_for_term(db, term)
        assert await refunds.held_video_credits(db, workspace_id) > 0

    # The channel may still be processing a request it was just sent.
    with pytest.raises(BillingError, match="10 seconds"):
        await refunds.void_pending_refund(order["id"], first, actor_id=operator["id"])
    clock[0] += timedelta(seconds=11)
    voided = await refunds.void_pending_refund(order["id"], first, actor_id=operator["id"])
    assert voided == {"order_id": order["id"], "request_id": first, "status": "voided"}
    async with get_db_session() as db:
        assert await db.get(BillingRefund, order["id"]) is None
        assert not await refunds.refund_pending_for_term(db, term)
        await refunds.require_gpt_entitlement(db, term)
        assert await refunds.held_video_credits(db, workspace_id) == 0
        audit = await db.scalar(select(AuditLog).where(AuditLog.action == "admin.void_refund",
                                                       AuditLog.resource_id == order["id"]))
        assert audit.user_id == operator["id"]
    with pytest.raises(BillingError, match="current refund request"):
        await refunds.void_pending_refund(order["id"], first, actor_id=operator["id"])

    # A later refund is a new merchant request; the channel never paid the first.
    gateway.fail = False
    result = await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    assert result["status"] == "refunded" and result["request_id"] != first
    clock[0] += timedelta(seconds=11)
    with pytest.raises(BillingError, match="already refunded"):
        await refunds.void_pending_refund(order["id"], result["request_id"], actor_id=operator["id"])


async def test_a_refund_the_channel_paid_cannot_be_voided(payment_adapter, monkeypatch):
    operator, _, order, clock = await subscription_fixture(monkeypatch)
    gateway = RefundGateway()
    gateway.lose_reply = True  # Paid at the channel, but the reply was lost.
    monkeypatch.setattr(refunds, "get_provider", lambda _: gateway)
    amount = (await refunds.quote_refund(order["id"]))["refund_fen"]
    with pytest.raises(BillingError):
        await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"])
    clock[0] += timedelta(seconds=11)
    request_id = gateway.requests[0]["request_id"]
    with pytest.raises(BillingError, match="already refunded"):
        await refunds.void_pending_refund(order["id"], request_id, actor_id=operator["id"])
    async with get_db_session() as db:
        assert await db.get(BillingRefund, order["id"]) is not None
    assert (await refunds.refund_subscription(order["id"], amount, actor_id=operator["id"]))["status"] == "refunded"
    assert len(gateway.requests) == 1
