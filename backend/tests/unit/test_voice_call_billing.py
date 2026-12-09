"""A live voice call's spend is reserved as it goes, so the workspace's other admissions see it (enforce mode)."""
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from billing import media
from billing.service import BillingError
from db.base import get_db_session
from tests.unit.test_billing_media import _events, _fixtures

pytestmark = pytest.mark.usefixtures("legacy_credit_denomination")

MODEL = "qwen3.8-omni-flash-realtime"


def _snapshot_worth(yuan: Decimal) -> dict:
    return {"tokens": {"input_text": 0, "input_audio": 0, "output_text": 0, "output_audio": 0},
            "total_yuan": str(yuan), "provisional_yuan": "0", "unreported_rounds": 0}


async def _admit(wid: str, user: str):
    from voice import calls

    async def open_call(db):
        return await calls.create_call(user_id=user, workspace_id=wid, main_session_id=f"main-{user}", client="web",
                                       model=MODEL, voice="v", db=db)
    return await media.admit_voice_call(wid, user_id=user, session_id=f"main-{user}", model=MODEL, open_call=open_call)


async def _in_flight(wid: str) -> Decimal:
    async with get_db_session() as db:
        return await media.workspace_in_flight(db, wid)


async def _spend_all(credit) -> None:
    """The call talks until its reservation can grow no more, topping up the way the call's timer does."""
    clock = 0.0
    while True:
        spent = credit.limit
        await credit.top_up(spent, clock)
        if credit.limit == spent:
            return
        clock += media.VOICE_TOP_UP_RETRY_SECONDS


async def test_two_live_calls_share_the_room_and_never_overdraw(monkeypatch):
    """Review 7 V1: each call's room was the whole balance and no admission saw a live call; both spent it all."""
    monkeypatch.setenv("BILLING_MODE", "enforce")
    _, _, wid = await _fixtures(balance=Decimal("1"))
    call_a, credit_a = await _admit(wid, "member-a")
    assert credit_a.limit == media.VOICE_HOLD_YUAN
    assert await _in_flight(wid) == media.VOICE_HOLD_YUAN  # the live call is in flight for everyone else
    call_b, credit_b = await _admit(wid, "member-b")
    assert credit_b.limit == media.VOICE_HOLD_YUAN

    # A talks on: it reserves window after window, up to what B's reservation leaves.
    await _spend_all(credit_a)
    async with get_db_session() as db:
        account = await media.lock_balance(db, wid)
        room = account.balance - await media.workspace_in_flight(db, wid)
    assert room == 0 and credit_a.limit > media.VOICE_HOLD_YUAN
    # Nothing is left for another paid submit, or for a third call.
    with pytest.raises(media.InsufficientMediaCredits):
        async with media.hold_call(None, workspace_id=wid, user_id="member-c", step="视频生成",
                                   price=media.MediaQuote("m", "", 0, Decimal("0.01"), {})):
            pass
    with pytest.raises(BillingError):
        await _admit(wid, "member-c")
    await _spend_all(credit_b)
    assert credit_b.limit == media.VOICE_HOLD_YUAN  # B's room was what it held

    for call_id, user, credit in ((call_a, "member-a", credit_a), (call_b, "member-b", credit_b)):
        await media.settle_voice_call(call_id=call_id, workspace_id=wid, user_id=user, session_id=None, model_id=MODEL,
                                      snapshot=_snapshot_worth(credit.limit), duration_sec=600, hold=credit.hold)
        assert credit.hold.released
        await credit.release()
    _, ledger, balance = await _events(wid)
    assert balance == 0 and await _in_flight(wid) == 0
    assert sorted(entry.amount for entry in ledger if entry.amount < 0) == sorted([-credit_a.limit, -credit_b.limit])


async def test_a_call_gets_only_what_other_admissions_leave(monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "enforce")
    _, _, wid = await _fixtures(balance=Decimal("1"))
    async with get_db_session() as db:
        balance, _ = await media._room_locked(db, await media.lock_balance(db, wid))
        # A paid call admitted a moment ago holds all but 0.25 of the balance.
        db.add(media._held_row(f"{media.HELD_PREFIX}{wid}", workspace_id=wid, user_id="u", session_id=None,
                               price=media.MediaQuote("m", "", 0, balance - Decimal("0.25"), {}),
                               now=datetime.now(timezone.utc)))
    _, credit = await _admit(wid, "member-a")
    assert credit.limit == Decimal("0.25")
    with pytest.raises(BillingError) as refused:
        await _admit(wid, "member-b")  # nothing left after both
    assert refused.value.code == "INSUFFICIENT_CREDITS"


async def test_shadow_mode_reserves_nothing_and_never_ends_a_call_for_credits(monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "shadow")
    _, _, wid = await _fixtures(balance=Decimal("0"))
    call_id, credit = await _admit(wid, "member-a")
    assert (credit.hold, credit.limit) == (None, None)
    assert not credit.due(Decimal(100), 0) and not credit.exhausted(Decimal(100))
    assert await _in_flight(wid) == 0
    await credit.release()
