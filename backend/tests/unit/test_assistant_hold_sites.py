"""Where the kernel checks a persisted Task hold: in whose transaction, after which lock.

Six kernel sites ask the assistant whether a Session's work is held. Three of
them run inside the caller's transaction (reserving a run, taking over an
expired one, checkpointing a model request) and must stay there: same
``db``, after the kernel locked the Session row, before it locks the driver
state, with the same exemption (the Task resume command id). The other three
open their own transaction (the run's start, each step, the lease monitor).
These tests pin that placement; routing the sites through a registered hold
check (docs/kernel-refactor/plugin-interfaces.md) must keep it.

The lock order is read from the order of the statements. SQLite does not
render ``FOR UPDATE``; with ``ASSISTANT_TEST_DATABASE_URL`` set the file runs
on PostgreSQL and also checks that both rows are read ``FOR UPDATE``.
"""
from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, update

from agent import driver
from assistant import scheduling
from assistant.plugin import UNLINKED, resume_claim
from db.base import get_db_session, get_engine
from db.models.agent_driver import AgentDriverState
from session.session import create_session
from tests.unit.test_assistant_foundation import accounts, assistant_database  # noqa: F401 - autouse

_TABLE = re.compile(r"\b(?:FROM|UPDATE|INTO)\s+\"?(sessions|agent_driver_states|assistant_tasks|agent_events)\"?\b")


class _Trace(list):
    """``(verb, table)`` per statement; ``locked`` holds the indexes of ``FOR UPDATE`` reads."""

    def __init__(self):
        super().__init__()
        self.locked: set[int] = set()

    def clear(self):
        super().clear()
        self.locked.clear()


def _postgres() -> bool:
    return get_engine().dialect.name == "postgresql"


async def _sessions(count: int = 1) -> tuple[str, list[str]]:
    owner, _, workspace = await accounts()
    return owner, [(await create_session(user_id=owner, workspace_id=workspace)).id for _ in range(count)]


@pytest.fixture
def trace():
    """SQL statements on the tables the reservation locks, interleaved with the hold checks."""
    seen = _Trace()

    def statement(_conn, _cursor, text, _params, _context, _executemany):
        match = _TABLE.search(text)
        if match:
            if "FOR UPDATE" in text.upper():
                seen.locked.add(len(seen))
            seen.append((text.split(None, 1)[0].upper(), match.group(1)))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", statement)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", statement)


@pytest.fixture
def holds(monkeypatch, trace):
    """Record every in-transaction hold check with its db, Session, lock flag and exemption."""
    calls: list = []
    original = scheduling.require_runnable_locked

    async def recorded(db, session, *, lock=False, resume_command_id=None, replacing_continuation=False):
        calls.append(SimpleNamespace(db=db, session_id=session.id, lock=lock, resume=resume_command_id,
                                     in_transaction=db.in_transaction()))
        trace.append(("HOLD", session.id))
        return await original(db, session, lock=lock, resume_command_id=resume_command_id,
                              replacing_continuation=replacing_continuation)

    monkeypatch.setattr(scheduling, "require_runnable_locked", recorded)
    return calls


def _window(trace, marker="HOLD"):
    """The statements around the first hold check: the last Session read before it, the next driver-state read.

    On PostgreSQL both must be ``FOR UPDATE``: the Session row is locked before
    the hold check, the driver state after it.
    """
    index = next(i for i, item in enumerate(trace) if item[0] == marker)
    before = [i for i, item in enumerate(trace[:index]) if item[1] == "sessions"]
    after = [index + 1 + i for i, item in enumerate(trace[index + 1:]) if item[1] == "agent_driver_states"]
    if _postgres():
        assert before and after and before[-1] in trace.locked and after[0] in trace.locked
    return trace[before[-1]] if before else None, trace[after[0]] if after else None


async def test_reserving_a_run_checks_the_hold_in_its_transaction_between_the_session_and_driver_locks(
        holds, trace, monkeypatch):
    user_id, (session_id,) = await _sessions()
    claims = []

    async def claimed(db, execution, state, command_id):
        claims.append(SimpleNamespace(db=db, session_id=execution.id, command_id=command_id,
                                      run_id=state.run_id, trigger=state.trigger_message_id))
        trace.append(("CLAIM", command_id))

    monkeypatch.setattr("assistant.control.claim_resume_locked", claimed)
    lease = await driver.reserve_run(session_id, user_id, claims=(resume_claim("command-1"),))
    try:
        [hold] = holds
        assert (hold.session_id, hold.lock, hold.resume, hold.in_transaction) == (session_id, True, "command-1", True)
        assert _window(trace) == (("SELECT", "sessions"), ("SELECT", "agent_driver_states"))
        [claim] = claims
        assert claim.db is hold.db                      # one transaction: hold, driver state, claim
        assert (claim.session_id, claim.command_id, claim.run_id) == (session_id, "command-1", lease.run_id)
        markers = [item[0] for item in trace if item[0] in {"HOLD", "CLAIM"}]
        assert markers == ["HOLD", "CLAIM"]
        claim_at = trace.index(("CLAIM", "command-1"))
        assert any(item == ("UPDATE", "agent_driver_states") or item == ("INSERT", "agent_driver_states")
                   for item in trace[:claim_at])         # the driver state was flushed before the claim
    finally:
        await lease.release(session_status="idle")


async def test_a_settlement_only_reservation_is_never_held(holds):
    user_id, (session_id,) = await _sessions()
    lease = await driver.reserve_run(session_id, user_id, initial_phase="finalizing")
    try:
        assert holds == []
    finally:
        await lease.release(session_status="idle")


async def test_a_held_reservation_rolls_back_and_writes_no_driver_state(monkeypatch):
    user_id, (session_id,) = await _sessions()

    async def held(db, session, **_kwargs):
        return scheduling.TaskHold("task", "paused", 3)

    monkeypatch.setattr(scheduling, "held_task_locked", held)
    with pytest.raises(scheduling.TaskSchedulingHeld) as caught:
        await driver.reserve_run(session_id, user_id)
    assert caught.value.hold == scheduling.TaskHold("task", "paused", 3)
    async with get_db_session() as db:
        assert await db.get(AgentDriverState, session_id) is None


async def test_an_unlinked_reservation_is_checked_after_the_hold_before_the_driver_lock(holds, trace, monkeypatch):
    from assistant.policy import AssistantError
    from db.models.assistant import AssistantTask
    from db.models.session import Session
    user_id, (session_id,) = await _sessions()
    lease = await driver.reserve_run(session_id, user_id, claims=(UNLINKED,))
    try:
        [hold] = holds
        assert (hold.lock, hold.resume) == (True, None)
        index = trace.index(("HOLD", session_id))
        tail = trace[index + 1:]
        driver_at = tail.index(("SELECT", "agent_driver_states"))
        # held_task_locked reads the lineage's Task, then the unlinked check reads it again.
        assert tail[:driver_at] == [("SELECT", "assistant_tasks"), ("SELECT", "assistant_tasks")]
    finally:
        await lease.release(session_status="idle")
    trace.clear()
    holds.clear()
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        execution = await db.get(Session, session_id)
        db.add(AssistantTask(id=f"task-{session_id}"[:64], user_id=user_id, workspace_id=execution.workspace_id,
                             assistant_session_id=session_id, execution_session_id=session_id, title="Linked",
                             project_id=execution.project_id, desired_state="running", observed_state="running",
                             created_at=now, updated_at=now))
    monkeypatch.setattr(scheduling, "held_task_locked", _never_held)
    with pytest.raises(AssistantError) as caught:
        await driver.reserve_run(session_id, user_id, claims=(UNLINKED,))
    assert caught.value.code == "ASSISTANT_LINK_CHANGED" and caught.value.status == 409
    async with get_db_session() as db:
        state = await db.get(AgentDriverState, session_id)
        assert state.phase == "idle" and state.run_id is None


async def _never_held(*_args, **_kwargs):
    return None


async def _expired_marker(session_id: str, user_id: str):
    lease = await driver.reserve_run(session_id, user_id)
    await lease.stop_monitor()
    async with get_db_session() as db:
        await db.execute(update(AgentDriverState).where(AgentDriverState.session_id == session_id)
                         .values(lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    return lease, next(item for item in await driver.recover_expired_driver_records()
                       if item.session_id == session_id)


@pytest.mark.parametrize("phase", ["reserved", "finalizing"])
async def test_taking_over_an_expired_run_checks_the_hold_in_its_transaction(phase, holds, trace, monkeypatch):
    user_id, (session_id,) = await _sessions()
    expired, record = await _expired_marker(session_id, user_id)
    rebinds = []

    async def rebound(db, execution, state, previous):
        rebinds.append(SimpleNamespace(db=db, session_id=execution.id, run_id=state.run_id, previous=previous))
        trace.append(("REBIND", previous.run_id))

    monkeypatch.setattr("assistant.control.rebind_resume_locked", rebound)
    holds.clear()
    trace.clear()
    lease = await driver.reserve_recovered_run(record, initial_phase=phase)
    try:
        if phase == "finalizing":
            assert holds == [] and rebinds == []
            return
        [hold] = holds
        assert (hold.session_id, hold.lock, hold.resume, hold.in_transaction) == (session_id, True, None, True)
        assert _window(trace) == (("SELECT", "sessions"), ("SELECT", "agent_driver_states"))
        [rebind] = rebinds
        assert rebind.db is hold.db and rebind.previous is record and rebind.run_id == lease.run_id
        rebind_at = trace.index(("REBIND", record.run_id))
        assert ("INSERT", "agent_events") in trace[trace.index(("HOLD", session_id)):rebind_at]
    finally:
        await lease.release(session_status="idle")
        assert await expired.release(session_status="error") is False


async def test_a_model_request_checkpoint_checks_the_hold_in_its_own_write(holds, trace, monkeypatch):
    from session import event_append, request_checkpoint
    user_id, (session_id,) = await _sessions()
    lease = await driver.reserve_run(session_id, user_id)
    holds.clear()
    seeded = []

    class Stop(Exception):
        pass

    async def seed(db, row):
        seeded.append(db)
        raise Stop

    monkeypatch.setattr(event_append, "ensure_surface_seed_locked", seed)
    try:
        with pytest.raises(Stop):
            await request_checkpoint.checkpoint_model_request(
                session_id, user_id=user_id, run_fence=(session_id, lease.run_id, lease.generation),
                request_id="request-1", model_id="test/model", provider_binding_digest="0" * 64,
                tool_schema_digest="0" * 64, prompt_shape_digest="0" * 64, expected_event_sequence=1,
                expected_event_digest="0" * 64)
        [hold] = holds
        assert (hold.session_id, hold.lock, hold.resume, hold.in_transaction) == (session_id, False, None, True)
        assert seeded == [hold.db]
    finally:
        await lease.release(session_status="idle")


# ---------------------------------------------------------------------------
# The sites with their own transaction
# ---------------------------------------------------------------------------


async def test_a_held_run_starts_aborted_and_each_step_checks_again(monkeypatch, ensure_test_db):
    from agent import loop
    from tests.unit.test_agent_loop_terminal_steps import _loop_config
    config = _loop_config()
    asked = []

    async def task_hold(session_id, user_id):
        asked.append((session_id, user_id))
        return scheduling.TaskHold("task", "paused", 1)

    async def no_sandbox(*_args, **_kwargs):
        pytest.fail("a held run prepares no sandbox")

    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr("sandbox.sandbox_manager.get_client", no_sandbox)
    monkeypatch.setattr(scheduling, "task_hold", task_hold)
    user_id, (session_id,) = await _sessions()
    lease = await driver.reserve_run(session_id, user_id)
    r = loop._Run(session_id, user_id, lease, None)
    r.abort = asyncio.Event()
    try:
        assert await loop._start_run(r) is True
        assert asked == [(session_id, user_id)] and r.abort.is_set() and r.sandbox is None
        r.abort.clear()
        r.main_budget = None
        assert await loop._claim_step_inputs(r) is loop._StepFlow.BREAK
        assert asked == [(session_id, user_id)] * 2 and r.abort.is_set()
    finally:
        from agent.driver import reset_current_lease
        if getattr(r, "lease_context", None) is not None:
            reset_current_lease(r.lease_context)
        await lease.release(session_status="idle")


async def test_the_lease_monitor_observes_a_hold_in_its_own_read(monkeypatch):
    user_id, (session_id,) = await _sessions()
    lease = await driver.reserve_run(session_id, user_id)
    observed = []

    async def observe(session, user):
        observed.append((session, user))
        return scheduling.TaskHold("task", "canceled", 4)

    monkeypatch.setattr(scheduling, "observe_task_hold", observe)
    try:
        await lease.stop_monitor()
        assert await lease.abort_was_requested(observe_hold=False) is False and observed == []
        assert await lease.abort_was_requested(observe_hold=True) is True
        assert observed == [(session_id, user_id)]
    finally:
        await lease.release(session_status="idle")


# ---------------------------------------------------------------------------
# Releasing a run: the Task's steering and observed state settle with it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("matched", [True, False])
async def test_releasing_a_run_settles_steering_then_the_task_in_the_release_transaction(matched, trace,
                                                                                         monkeypatch):
    user_id, (session_id,) = await _sessions()
    lease = await driver.reserve_run(session_id, user_id)
    calls = []

    async def expire(db, session, *, ending_run=None):
        calls.append(("expire", db, session.id, ending_run))
        trace.append(("EXPIRE", session.id))

    async def converge(db, session):
        calls.append(("converge", db, session.id))
        trace.append(("CONVERGE", session.id))

    monkeypatch.setattr("assistant.steering.expire_task_steers_locked", expire)
    monkeypatch.setattr("assistant.control.converge_session_locked", converge)
    if not matched:
        async with get_db_session() as db:
            await db.execute(update(AgentDriverState).where(AgentDriverState.session_id == session_id)
                             .values(lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    trace.clear()
    assert await lease.release(session_status="idle") is matched
    if not matched:
        assert calls == []
        return
    assert [call[0] for call in calls] == ["expire", "converge"]
    assert calls[0][1] is calls[1][1]
    assert calls[0][2:] == (session_id, {"run_id": lease.run_id, "generation": lease.generation})
    assert calls[1][2] == session_id
    # Session lock, then the driver update, then the Task participants.
    names = [item for item in trace if item[1] in {"sessions", "agent_driver_states"} or item[0] in {"EXPIRE",
                                                                                                   "CONVERGE"}]
    assert names[:4] == [("SELECT", "sessions"), ("UPDATE", "agent_driver_states"), ("EXPIRE", session_id),
                         ("CONVERGE", session_id)]
