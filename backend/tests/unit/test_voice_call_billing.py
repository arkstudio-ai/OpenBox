"""A live voice call's spend is reserved as it goes, so the workspace's other admissions see it (enforce mode)."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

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


def _tail() -> Decimal:
    """What a call of ``MODEL`` keeps reserved for its last words before it has said anything."""
    from voice.meter import CallMeter, call_prices
    return CallMeter(call_prices(MODEL).rates).tail_yuan()


async def _spend_all(credit) -> None:
    """The call talks until its reservation can grow no more, topping up the way the call's timer does."""
    clock = 0.0
    while True:
        spent = credit.limit
        await credit.top_up(spent, _tail(), clock)
        if credit.limit == spent:
            return
        clock += media.VOICE_TOP_UP_RETRY_SECONDS


async def test_two_live_calls_share_the_room_and_never_overdraw(monkeypatch):
    """Review 7 V1: each call's room was the whole balance and no admission saw a live call; both spent it all."""
    monkeypatch.setenv("BILLING_MODE", "enforce")
    _, _, wid = await _fixtures(balance=Decimal("1"))
    window = _tail() + media.VOICE_HOLD_YUAN  # its last words and a window of talk
    call_a, credit_a = await _admit(wid, "member-a")
    assert credit_a.limit == window
    assert await _in_flight(wid) == window  # the live call is in flight for everyone else
    call_b, credit_b = await _admit(wid, "member-b")
    assert credit_b.limit == window

    # A talks on: it reserves window after window, up to what B's reservation leaves.
    await _spend_all(credit_a)
    async with get_db_session() as db:
        account = await media.lock_balance(db, wid)
        room = account.balance - await media.workspace_in_flight(db, wid)
    assert room == 0 and credit_a.limit > window
    # Nothing is left for another paid submit, or for a third call.
    with pytest.raises(media.InsufficientMediaCredits):
        async with media.hold_call(None, workspace_id=wid, user_id="member-c", step="视频生成",
                                   price=media.MediaQuote("m", "", 0, Decimal("0.01"), {})):
            pass
    with pytest.raises(BillingError):
        await _admit(wid, "member-c")
    await _spend_all(credit_b)
    assert credit_b.limit == window  # B's room was what it held

    for call_id, user, credit in ((call_a, "member-a", credit_a), (call_b, "member-b", credit_b)):
        await media.settle_voice_call(call_id=call_id, workspace_id=wid, user_id=user, session_id=None, model_id=MODEL,
                                      snapshot=_snapshot_worth(credit.limit), duration_sec=600, hold=credit.hold)
        assert credit.hold.released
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
    assert not credit.due(Decimal(100), _tail(), 0) and not credit.exhausted(Decimal(100), _tail())
    assert await _in_flight(wid) == 0
    async with get_db_session() as db:
        await credit.release(db)  # nothing held, nothing to drop


async def test_a_call_stops_while_its_last_words_are_reserved_and_tops_up_past_them(monkeypatch):
    """Review 8 V3: a call ran until it had spent its reservation; the reply in progress and the goodbye overdrew."""
    monkeypatch.setenv("BILLING_MODE", "enforce")
    _, _, wid = await _fixtures(balance=Decimal("10"))
    _, credit = await _admit(wid, "member-a")
    # A long call's replies each read a large context: its tail is more than half a window.
    tail = media.VOICE_HOLD_YUAN * Decimal("0.8")
    spent = credit.limit - tail - Decimal("0.1")
    assert credit.due(spent, tail, 0) and not credit.exhausted(spent, tail)
    await credit.top_up(spent, tail, 0)
    assert credit.limit == spent + tail + media.VOICE_HOLD_YUAN and not credit.due(spent, tail, 1)
    # The room is gone: once only the tail is left, the call is out of credits.
    spent = credit.limit - tail + Decimal("0.01")
    assert credit.exhausted(spent, tail) and credit.limit - spent > 0
    async with get_db_session() as db:
        await credit.release(db)
    assert await _in_flight(wid) == 0


async def test_a_call_whose_worker_died_is_billed_from_its_last_progress_and_closed(monkeypatch):
    """Review 7 V2: a call whose process crashed stayed active forever, unbilled and holding its reservation."""
    from sqlalchemy import update

    from db.models.billing import UsageEvent
    from db.models.voice import VoiceCall
    from kernel_plugins import production_extensions
    from voice import calls

    monkeypatch.setenv("BILLING_MODE", "enforce")
    _, _, wid = await _fixtures(balance=Decimal("1"))
    dead, dead_credit = await _admit(wid, "member-a")
    live, live_credit = await _admit(wid, "member-b")
    spoken = {**_snapshot_worth(Decimal("0.4")), "price_date": "2026-10-07"}
    spoken["tokens"]["output_audio"] = 33_000
    await calls.record_progress(dead, duration_seconds=95.7, snapshot=spoken)
    # The dead call's worker stopped 95 s after it answered, longer ago than STALE_SECONDS;
    # the live one started as long ago but wrote its progress a moment ago.
    now = datetime.now(timezone.utc)
    started = now - timedelta(seconds=calls.STALE_SECONDS + 95 + 5)
    async with get_db_session() as db:
        await db.execute(update(VoiceCall).where(VoiceCall.id.in_([dead, live])).values(started_at=started))
    await calls.record_progress(live, duration_seconds=calls.STALE_SECONDS + 95, snapshot=spoken)

    [sweep] = [hook for hook in production_extensions().recovery_hooks if hook.name == "billing.voice_calls"]
    assert await sweep.recover() == 1
    assert await sweep.recover() == 0
    async with get_db_session() as db:
        row, other = await db.get(VoiceCall, dead), await db.get(VoiceCall, live)
        charge = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"voice:{dead}"))
    assert (row.status, row.end_reason, row.duration_seconds) == ("failed", "error", 95)
    assert row.ended_at.replace(tzinfo=timezone.utc) == started + timedelta(seconds=95)
    assert (charge.status, charge.credits, charge.tokens["output_audio"]) == ("charged", Decimal("0.4"), 33_000)
    assert other.status == "active" and await _in_flight(wid) == live_credit.limit  # only the live call is held
    _, _, balance = await _events(wid)

    # Its worker never comes back; if it did, hang-up would find the call billed already.
    await media.settle_voice_call(call_id=dead, workspace_id=wid, user_id="member-a", session_id=None, model_id=MODEL,
                                  snapshot=_snapshot_worth(Decimal("0.5")), duration_sec=120, hold=dead_credit.hold)
    assert (await _events(wid))[2] == balance


async def test_live_long_calls_do_not_hide_a_dead_call_from_the_sweep(monkeypatch):
    """Review 8 V1: the sweep read one page of the oldest active calls; a full page of live ones hid a dead call."""
    from sqlalchemy import update

    from db.models.billing import UsageEvent
    from db.models.voice import VoiceCall
    from kernel_plugins import production_extensions
    from voice import calls

    monkeypatch.setenv("BILLING_MODE", "enforce")
    monkeypatch.setattr(calls, "SWEEP_PAGE", 2)
    _, _, wid = await _fixtures(balance=Decimal("10"))
    spoken = {**_snapshot_worth(Decimal("0.4")), "price_date": "2026-10-07"}
    now = datetime.now(timezone.utc)
    # Three calls have run 20 minutes and wrote their progress a moment ago: more than a page.
    live = [(await _admit(wid, f"live-{i}"))[0] for i in range(3)]
    async with get_db_session() as db:
        await db.execute(update(VoiceCall).where(VoiceCall.id.in_(live)).values(started_at=now - timedelta(minutes=20)))
    for call_id in live:
        await calls.record_progress(call_id, duration_seconds=20 * 60 - 5, snapshot=spoken)
    # The dead call started after them, 15 minutes ago; its worker died two minutes in.
    dead, _ = await _admit(wid, "dead")
    async with get_db_session() as db:
        await db.execute(update(VoiceCall).where(VoiceCall.id == dead).values(started_at=now - timedelta(minutes=15)))
    await calls.record_progress(dead, duration_seconds=120, snapshot=spoken)

    [sweep] = [hook for hook in production_extensions().recovery_hooks if hook.name == "billing.voice_calls"]
    assert await sweep.recover() == 1
    async with get_db_session() as db:
        statuses = {call_id: (await db.get(VoiceCall, call_id)).status for call_id in (*live, dead)}
        charge = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"voice:{dead}"))
    assert statuses == {**{call_id: "active" for call_id in live}, dead: "failed"}
    assert charge.credits == Decimal("0.4")
