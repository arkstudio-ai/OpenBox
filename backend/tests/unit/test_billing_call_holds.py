"""Holds of paid provider calls (``billing.media.hold_call``): what their exit writes."""
from contextlib import contextmanager
from decimal import Decimal

import pytest
from sqlalchemy import event

from billing import media
from db.base import get_engine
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

