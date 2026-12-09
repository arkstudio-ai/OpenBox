"""Holds of paid provider calls (``billing.media.hold_call``): what their exit writes and what the cap counts."""
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import event

from billing import credit_cap, media
from billing.denomination import video_ratio
from db.base import get_db_session, get_engine
from light.production_usage import tts_quote
from tests.unit.test_light_paid_calls import MODEL, USAGE, _session, _state
from tests.unit.test_v1_routes import default_config  # noqa: F401

pytestmark = pytest.mark.usefixtures("default_config")


@contextmanager
def hold_writes():
    """Statements that write ``image_charge_reservations``, in order."""
    seen = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        text = " ".join(statement.split()).upper()
        if "IMAGE_CHARGE_RESERVATIONS" in text and not text.startswith("SELECT"):
            seen.append(text.split(" ", 1)[0])

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", record)


async def test_a_settled_hold_is_not_deleted_again_when_its_block_exits(monkeypatch):
    """Review 7 V6: the exit of ``hold_call`` ran a second DELETE transaction after settlement had dropped the hold."""
    monkeypatch.setenv("BILLING_MODE", "enforce")
    sid, uid, wid = await _session()
    price = tts_quote(MODEL, USAGE)
    with hold_writes() as writes:
        async with media.hold_call(sid, workspace_id=wid, user_id=uid, price=price, step="语音合成") as hold:
            await media.settle(key="voice_synthesis:settled-once", workspace_id=wid, user_id=uid, session_id=sid,
                               price=price, kind="voice_synthesis", quantity_known=True, tokens=USAGE,
                               default_title="语音合成", hold=hold)
    assert writes == ["INSERT", "DELETE"]
    events, holds, balance, room = await _state(wid)
    assert [row.idempotency_key for row in events] == ["voice_synthesis:settled-once"]
    assert holds == [] and room == 0 and balance == Decimal(1000) - price.credits

    # A block that never settled (the provider refused) still releases what it held.
    with hold_writes() as writes:
        with pytest.raises(RuntimeError):
            async with media.hold_call(sid, workspace_id=wid, user_id=uid, price=price, step="语音合成"):
                raise RuntimeError("provider refused")
    assert writes == ["INSERT", "DELETE"]
    assert (await _state(wid))[1] == []


async def test_a_held_call_never_counts_against_a_request_cap(monkeypatch):
    """Review 7 V5: the cap counted ``held:`` rows in flight, yet never counts what they settle as.

    Voice synthesis and footage analysis are not capped media (``credit_cap.MEDIA_KINDS``):
    once settled they are not spent for the cap, so held they are not in flight either.
    A hold left by a worker that died used to refuse the capped session's next video
    for the whole ``HOLD_WINDOW``.
    """
    monkeypatch.setenv("BILLING_MODE", "enforce")
    sid, uid, wid = await _session(balance="100000")
    await credit_cap.set_cap(sid, Decimal("10"))
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        # 20 CNY of synthesis: twice the whole cap.
        price = media.MediaQuote("tts", "voice_synthesis", 0, 20 * video_ratio(), {"credits_per_cny": str(video_ratio())})
        row = media._held_row(f"{media.HELD_PREFIX}{uuid4().hex}", workspace_id=wid, user_id=uid, session_id=sid,
                              price=price, now=now)
        db.add(row)
    settled, in_flight = await credit_cap.spent_breakdown(sid, now)
    assert (settled, in_flight) == (0, 0)
    async with credit_cap.reserve(sid, step="视频生成", credits=Decimal("5")):
        pass
    # The workspace's room still counts it until it is released or expires.
    assert (await _state(wid))[3] == row.credits

    # Settled, it is not spent for the cap either: the two sides agree.
    async with media.hold_call(sid, workspace_id=wid, user_id=uid, price=tts_quote(MODEL, USAGE), step="语音合成") as hold:
        await media.settle(key="voice_synthesis:capped", workspace_id=wid, user_id=uid, session_id=sid,
                           price=tts_quote(MODEL, USAGE), kind="voice_synthesis", quantity_known=True, tokens=USAGE,
                           default_title="语音合成", hold=hold)
    events, holds, _, _ = await _state(wid)
    assert [(row.kind, row.status) for row in events] == [("voice_synthesis", "charged")]
    assert hold.key not in {row.key for row in holds}
    assert await credit_cap.spent_breakdown(sid, now) == (0, 0)
