"""Execution fencing for durable questions; no task is kept alive while waiting.

Fencing is enforced here whether trajectory recording is on or off. Writes use
the write rule (a run's detached work may outlive the run, never its turn);
new side effects (steps, requests, tools, spawns) need the live lease itself.
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import and_, case, event as sa_event, exists, select, update
from sqlalchemy.orm import Session as SyncSession

from bus import bus
from core.log import create_logger
from db.base import get_db_session, hold_for_transaction
from db.models.question import QuestionCheckpoint, SessionExecution
from session.internal_parts import begin_session_write, lock_owned_session, session_exposure_lock

log = create_logger("question.runtime")

LEASE_SECONDS = 60
#: A request may reuse this context's own lease check for this long. The loop
#: checks the lease immediately before it hands a step's request to an adapter.
VERIFIED_REUSE_SECONDS = 2.0
#: Remembered run and turn identities per process (revocations, terminal facts).
_MEMORY_LIMIT = 4096
#: Start times of this process's runs, kept for their terminal facts; beyond this the oldest go first.
_RUN_STARTS_LIMIT = 10_000
_AFTER_COMMIT = "question_runtime_after_commit"
_PENDING_CLAIMS = "question_runtime_pending_claims"


def now() -> datetime:
    return datetime.now(timezone.utc)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


@dataclass(frozen=True)
class RunTicket:
    session_id: str
    user_id: str
    generation: int
    run_id: str


@dataclass(frozen=True)
class AuxiliaryTicket:
    """Title and suggestions work: it may outlive its run, never its turn."""
    session_id: str
    user_id: str
    generation: int
    run_id: str
    purpose: str


class RunRevoked(Exception):
    """A superseded, replaced, expired or deleted run reached a fenced boundary.

    Deliberately neither a ValueError nor a TrajectoryError: ordinary handlers
    must not turn it into a tool or step failure. Raising it revokes the run in
    this process, so a handler that swallows it still stops the loop at its
    next boundary.
    """

    def __init__(self, ticket, reason: str, boundary: str):
        super().__init__(f"Run {ticket.run_id} is {reason}; {boundary} refused")
        self.ticket = ticket
        self.reason = reason
        self.boundary = boundary
        revoke(ticket.run_id, reason)


class _Recent:
    """Bounded, insertion-ordered memory of identities."""

    def __init__(self, limit: int = _MEMORY_LIMIT):
        self._items: OrderedDict[str, str] = OrderedDict()
        self._limit = limit

    def add(self, key: str, value: str = "") -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self._limit:
            self._items.popitem(last=False)

    def get(self, key: str) -> str | None:
        return self._items.get(key)

    def __contains__(self, key: str) -> bool:
        return key in self._items


current_run: ContextVar[RunTicket | None] = ContextVar("question_current_run", default=None)
auxiliary_run: ContextVar[AuxiliaryTicket | None] = ContextVar("question_auxiliary_run", default=None)
_verified: ContextVar[tuple[str, float] | None] = ContextVar("question_run_verified", default=None)
_trace_run_started: OrderedDict[str, float] = OrderedDict()
_revoked = _Recent()
_terminal_runs = _Recent()
_finished_turns = _Recent()


def revoke(run_id: str, reason: str) -> None:
    """Stop a run in this process: boundaries refuse it and its loop is signalled.

    Only that run's own abort signal is set. A session-wide stop would reach a
    newer run of the session, or wait for the next run to start.
    """
    if not run_id:
        return
    _revoked.add(run_id, reason)
    from session.status import abort_run
    abort_run(run_id)


def is_revoked(run_id: str) -> bool:
    return run_id in _revoked


def write_verdict(turn: int | None, serving_run_id: str | None, ticket) -> str | None:
    """The write rule: a run's detached writers may outlive the run, never its turn.

    ``turn`` is the session's current ``session_executions.generation`` (None
    when that row is gone); ``serving_run_id`` the run its Driver row serves
    a turn with (``agent.driver.DriverHold.serving_run_id``), None between runs.
    """
    if turn is None:
        return "deleted"
    if turn != ticket.generation:
        return "superseded"
    if serving_run_id is not None and serving_run_id != ticket.run_id:
        return "replaced"
    return None


def start_verdict(turn: int | None, hold, ticket) -> str | None:
    """The start rule: a new side effect needs the run's live Driver lease, serving its turn.

    ``hold`` is the session's ``agent.driver.DriverHold``, or None when its
    Driver row is idle.
    """
    if turn is None:
        return "deleted"
    if turn != ticket.generation:
        return "superseded"
    if hold is None or hold.run_id != ticket.run_id:
        return "replaced" if hold is not None and hold.serving_run_id else "lease_lost"
    if not hold.live or hold.turn_epoch != ticket.generation:
        return "lease_lost"
    return None


def bound_ticket(session_id: str) -> RunTicket | AuxiliaryTicket | None:
    """The run or auxiliary identity this context acts for on one session."""
    ticket = current_run.get()
    if ticket is not None and ticket.session_id == session_id:
        return ticket
    auxiliary = auxiliary_run.get()
    if auxiliary is not None and auxiliary.session_id == session_id:
        return auxiliary
    return None


#: ``serving_run_id`` not read yet (``assert_current_locked``).
_UNREAD = object()


async def _write_reason(db, turn: int | None, ticket, serving_run_id=_UNREAD) -> str | None:
    if isinstance(ticket, AuxiliaryTicket):
        if turn is None:
            return "deleted"
        return None if turn == ticket.generation else "superseded"
    reason = _revoked.get(ticket.run_id)
    if reason is not None or turn != ticket.generation:
        return reason or write_verdict(turn, None, ticket)
    if serving_run_id is _UNREAD:
        from agent.driver import driver_hold_locked
        hold = await driver_hold_locked(db, ticket.session_id)
        serving_run_id = hold.serving_run_id if hold is not None else None
    return write_verdict(turn, serving_run_id, ticket)


async def assert_current_locked(db, execution, session_id: str, *, serving_run_id=_UNREAD) -> None:
    """Apply the write rule for the run (or its title and suggestions work) bound to this session.

    The caller holds the Session lock through commit. ``execution`` is the
    locked execution row, or anything with its ``generation``; a run's own
    writes also read which run the Driver row serves, unless the caller
    already knows it (``serving_run_id``). Auxiliary work reads nothing.
    """
    ticket = bound_ticket(session_id)
    if ticket is None:
        return
    reason = await _write_reason(db, execution.generation if execution is not None else None,
                                 ticket, serving_run_id)
    if reason is not None:
        raise RunRevoked(ticket, reason, "write")


def assert_not_revoked(boundary: str, ticket: RunTicket | None = None) -> None:
    """The free check for streaming and dispatch paths (0 SQL)."""
    ticket = ticket or current_run.get()
    if ticket is None:
        return
    reason = _revoked.get(ticket.run_id)
    if reason is not None:
        raise RunRevoked(ticket, reason, boundary)


def write_fence(ticket: RunTicket | AuxiliaryTicket):
    """The write rule as a predicate, for writes that do not lock the session row."""
    condition = exists().where(
        SessionExecution.session_id == ticket.session_id,
        SessionExecution.user_id == ticket.user_id,
        SessionExecution.generation == ticket.generation,
    )
    if isinstance(ticket, RunTicket):
        from db.models.agent_driver import AgentDriverState
        condition = and_(condition, ~exists().where(
            AgentDriverState.session_id == ticket.session_id,
            AgentDriverState.phase != "idle",
            AgentDriverState.turn_epoch.is_not(None),
            AgentDriverState.run_id != ticket.run_id,
        ))
    return condition


async def write_refusal(db, ticket: RunTicket | AuxiliaryTicket) -> str | None:
    """Why a predicate-fenced write matched nothing, or None when the fence holds."""
    execution = await db.get(SessionExecution, ticket.session_id)
    return await _write_reason(db, execution.generation if execution is not None else None, ticket)


def _serves_turn(ticket: RunTicket, clock):
    """The start rule as a predicate: the ticket's run holds the live Driver lease for its turn."""
    from agent.driver import _live_lease
    from db.models.agent_driver import AgentDriverState
    return exists().where(
        AgentDriverState.session_id == ticket.session_id,
        AgentDriverState.user_id == ticket.user_id,
        AgentDriverState.run_id == ticket.run_id,
        AgentDriverState.turn_epoch == ticket.generation,
        _live_lease(clock),
    )


async def _start_refusal(db, ticket: RunTicket) -> str | None:
    """The start rule's verdict from one read of the turn and the Driver row holding it."""
    from agent.driver import DriverHold, _database_now, _live_lease
    from db.models.agent_driver import AgentDriverState
    row = (await db.execute(select(
        SessionExecution.generation, AgentDriverState.run_id, AgentDriverState.generation,
        AgentDriverState.phase, AgentDriverState.turn_epoch,
        case((_live_lease(_database_now(db)), True), else_=False),
    ).select_from(SessionExecution).outerjoin(AgentDriverState, and_(
        AgentDriverState.session_id == SessionExecution.session_id,
        AgentDriverState.user_id == SessionExecution.user_id,
        AgentDriverState.phase != "idle",
    )).where(
        SessionExecution.session_id == ticket.session_id,
        SessionExecution.user_id == ticket.user_id,
    ))).one_or_none()
    if row is None:
        return start_verdict(None, None, ticket)
    turn, run_id, generation, phase, turn_epoch, live = row
    hold = None if phase is None else DriverHold(run_id, generation, phase, turn_epoch, None, False, bool(live))
    return start_verdict(turn, hold, ticket)


async def _check_run(ticket: RunTicket, boundary: str, *, progress: bool) -> None:
    reason = _revoked.get(ticket.run_id)
    if reason is not None:
        raise RunRevoked(ticket, reason, boundary)
    verified = _verified.get()
    if (boundary == "request" and not progress and verified is not None
            and verified[0] == ticket.run_id
            and time.monotonic() - verified[1] <= VERIFIED_REUSE_SECONDS):
        return
    async with get_db_session() as db:
        if progress:
            from agent.driver import _database_now
            # The execution row keeps its own progress mark while the
            # expired-run recovery below still reads it.
            result = await db.execute(update(SessionExecution).where(
                SessionExecution.session_id == ticket.session_id,
                SessionExecution.user_id == ticket.user_id,
                SessionExecution.generation == ticket.generation,
                _serves_turn(ticket, _database_now(db)),
            ).values(run_progress=True).execution_options(synchronize_session=False))
            reason = None if result.rowcount == 1 else await _start_refusal(db, ticket) or "lease_lost"
        else:
            reason = await _start_refusal(db, ticket)
    if reason is not None:
        raise RunRevoked(ticket, reason, boundary)
    _verified.set((ticket.run_id, time.monotonic()))


async def _check_auxiliary(ticket: AuxiliaryTicket, boundary: str) -> None:
    async with get_db_session() as db:
        generation = await db.scalar(select(SessionExecution.generation).where(
            SessionExecution.session_id == ticket.session_id,
            SessionExecution.user_id == ticket.user_id,
        ))
    if generation != ticket.generation:
        raise RunRevoked(ticket, "deleted" if generation is None else "superseded", boundary)


def assert_observed_run(ticket: RunTicket, boundary: str, turn: int | None, *, held: bool) -> None:
    """Judge the turn a boundary's one Driver statement just read with the run's lease.

    ``turn`` is the session's current generation (None: its execution row is
    gone) and ``held`` whether that statement found the whole fence, the
    lease and the run's turn, intact (``agent.driver.RunLease.assert_current``).
    A deleted or superseded turn, or a revocation in this process while the
    statement ran, refuses here; a lost lease is the caller's to raise. This
    is not a reusable receipt: only the statement of the current boundary
    may call it.
    """
    reason = _revoked.get(ticket.run_id)
    if reason is None and turn != ticket.generation:
        reason = write_verdict(turn, None, ticket)
    if reason is not None:
        raise RunRevoked(ticket, reason, boundary)
    if held:
        _verified.set((ticket.run_id, time.monotonic()))


async def assert_current(boundary: str, *, progress: bool = False) -> None:
    """Refuse a new side effect from a revoked run with at most one statement.

    A run ticket needs its live lease; ``progress`` also marks the run as past
    its first side effect. An auxiliary ticket needs only its turn.
    """
    ticket = current_run.get()
    if ticket is not None:
        await _check_run(ticket, boundary, progress=progress)
        return
    auxiliary = auxiliary_run.get()
    if auxiliary is not None:
        await _check_auxiliary(auxiliary, boundary)


async def run_auxiliary(ticket: RunTicket, purpose: str, work):
    """Await work that may outlive its run but never its turn (title, suggestions)."""
    from agent.timing import current as current_timing
    # create_task copies ContextVars. This work is never awaited by the
    # foreground reply, so its model wait is not on that reply's critical
    # path and must not erase concurrent SQL/CPU time from its latency.
    timing_token = current_timing.set(None)
    run_token = current_run.set(None)
    auxiliary_token = auxiliary_run.set(AuxiliaryTicket(
        ticket.session_id, ticket.user_id, ticket.generation, ticket.run_id, purpose))
    try:
        return await work
    finally:
        auxiliary_run.reset(auxiliary_token)
        current_run.reset(run_token)
        current_timing.reset(timing_token)


def after_commit(db, action) -> None:
    """Apply in-process state only once the owning transaction commits."""
    db.sync_session.info.setdefault(_AFTER_COMMIT, []).append(action)


def _claim_once(db, memory: _Recent, key: str) -> bool:
    """True the first time a fact is claimed, counting this transaction's claims."""
    pending = db.sync_session.info.setdefault(_PENDING_CLAIMS, set())
    marker = (id(memory), key)
    if key in memory or marker in pending:
        return False
    pending.add(marker)
    after_commit(db, lambda: memory.add(key))
    return True


@sa_event.listens_for(SyncSession, "after_commit")
def _apply_after_commit(session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop(_PENDING_CLAIMS, None)
    for action in session.info.pop(_AFTER_COMMIT, ()):
        try:
            action()
        except Exception:
            log.exception("Execution commit hook failed")


@sa_event.listens_for(SyncSession, "after_soft_rollback")
def _discard_after_rollback(session, previous_transaction) -> None:
    if previous_transaction.nested:
        return
    session.info.pop(_PENDING_CLAIMS, None)
    session.info.pop(_AFTER_COMMIT, None)


async def get_run_trace(ticket: RunTicket):
    """Load the accepted task identity; never infer it from the latest message."""
    from agent.recording import enabled, parse_identity
    if not enabled(ticket.user_id):
        return None
    async with get_db_session() as db:
        execution = await db.get(SessionExecution, ticket.session_id)
        if (execution is None or execution.user_id != ticket.user_id
                or not execution.trace_context):
            return None
        context = parse_identity(execution.trace_context)
        if context is None or context.run_id != ticket.run_id or context.generation != ticket.generation:
            return None
        return context


async def _record_run_started(db, session, execution, ticket, *, origin: str):
    from agent.recording import activity_identity as activity_context, current, markers, record
    inherited = current()
    saved = execution.trace_context
    if inherited and inherited.user_id == ticket.user_id and (
            inherited.source_session_id or inherited.session_id) == ticket.session_id:
        # A bound identity (a cron run, a subagent) keeps this session's recording
        # markers, so a paused period resumes before the run starts (SPEC §5.6).
        saved = {**markers(execution.trace_context), **inherited.to_dict()}
    context = await activity_context(db, ticket.user_id, ticket.session_id, saved=saved)
    if context is None:
        return
    old_run = context.run_id
    resumed = origin == "question"
    context = context.derive(run_id=ticket.run_id, generation=ticket.generation,
                             step_id=None, request_id=None, call_id=None)
    if not context.turn_id:
        # Existing pre-rollout pending questions have an explicit continuation
        # origin. Their new execution gets a task identity without fake history.
        context = context.derive(turn_id=uuid4().hex)
        await record("turn.started", {"origin": "continuation" if resumed else "execution"},
                     context=context, db=db)
    if not context.agent_id:
        context = context.derive(agent_id=uuid4().hex)
    # The recording markers stay (SPEC §5.6): later epochs count on from the
    # stored one, and a pause flag this start resumed is left to the next session write.
    execution.trace_context = {**markers(execution.trace_context), **context.to_dict()}
    await record("run.started", {
        "origin": origin, "generation": ticket.generation,
        "resume_of_run_id": old_run if resumed else None,
        "resume_reason": "question" if resumed else None,
        "timing_source": "producer_monotonic",
    }, context=context, db=db, event_id=f"run_start:{ticket.run_id}")
    _remember_run_start(ticket.run_id)


def _remember_run_start(run_id: str) -> None:
    """Keep a run's start time for its terminal fact (``_record_run_terminal``)."""
    _trace_run_started[run_id] = time.monotonic()
    _trace_run_started.move_to_end(run_id)
    while len(_trace_run_started) > _RUN_STARTS_LIMIT:
        # Runs that never reached a terminal path in this process (a failed start, a crashed loop).
        _trace_run_started.popitem(last=False)


async def _record_run_terminal(db, execution, ticket, *, status: str, reason: str | None = None,
                               event_type: str = "run.finished"):
    from agent.recording import enabled, parse_identity, record
    # The first terminal path takes the start time, whether or not it records a fact.
    started = _trace_run_started.pop(ticket.run_id, None)
    if not enabled(ticket.user_id) or not execution.trace_context:
        return
    context = parse_identity(execution.trace_context)
    if context is None or context.run_id != ticket.run_id:
        return
    # One terminal fact per run, whichever of finish, invalidation and recovery
    # commits first; a repeat under the same id could carry a different payload.
    if not _claim_once(db, _terminal_runs, ticket.run_id):
        return
    await record(event_type, {
        "status": status, "reason": reason,
        "duration_ms": round((time.monotonic() - started) * 1000, 3) if started is not None else None,
        "timing_source": "producer_monotonic" if started is not None else "not_recorded",
    }, context=context, db=db, event_id=f"{event_type}:{ticket.run_id}")


@asynccontextmanager
async def transaction(session_id: str, user_id: str, *, fence: bool = True):
    """Lock the owned session and its execution row.

    ``fence`` refuses a write from a revoked run bound to this session. The
    runtime's own transitions pass ``fence=False`` and apply their own rules.
    """
    async with session_exposure_lock(session_id):
        async with get_db_session() as db:
            await begin_session_write(db)
            session = await lock_for_write(db, session_id, user_id, fence=fence)
            execution = await execution_locked(db, session_id, user_id)
            if fence:
                await assert_current_locked(db, execution, session_id)
            yield db, session, execution


async def lock_for_write(db, session_id: str, user_id: str, *, fence: bool = True):
    """Lock the owned session row for a write.

    A session its owner deleted is gone for everyone; for a run (or its title
    and suggestions work) bound to it, that is a revocation like any other, so
    the run ends as an abort rather than as a failed turn of a deleted chat.
    """
    try:
        return await lock_owned_session(db, session_id, user_id)
    except LookupError:
        ticket = bound_ticket(session_id) if fence else None
        if ticket is None or ticket.user_id != user_id:
            raise
        from db.models.session import Session
        deleted = await db.scalar(select(Session.id).where(
            Session.id == session_id, Session.user_id == user_id, Session.is_deleted.is_(True)))
        if deleted is None:
            raise
        raise RunRevoked(ticket, "deleted", "write") from None


async def execution_locked(db, session_id: str, user_id: str) -> SessionExecution:
    """Caller must already hold the owned session row's write lock.

    The row stays loaded for the rest of the transaction, so later reads of
    it under the same lock (recording markers, admission) do not select it
    again.
    """
    execution = await db.get(SessionExecution, session_id)
    if execution is None:
        execution = SessionExecution(session_id=session_id, user_id=user_id, generation=0,
                                     run_progress=False, resume_pending=False, updated_at=now())
        db.add(execution)
        await db.flush()
    hold_for_transaction(db, execution)
    return execution


def _execution_lease_live(execution: SessionExecution) -> bool:
    # Only the expired-run recovery below still reads the execution row's lease.
    return bool(execution.run_id and execution.lease_until and utc(execution.lease_until) > now())


async def publish_status(
    session_id: str, user_id: str, status: str, *, error: dict | None = None,
) -> None:
    # Control-plane answers/stops also carry the Driver watermark. Otherwise
    # clients that have seen a fenced busy event must ignore this transition.
    from db.models.agent_driver import AgentDriverState
    from db.models.session import Session
    async with get_db_session() as db:
        row = (await db.execute(select(Session.status, AgentDriverState.generation)
            .outerjoin(AgentDriverState, AgentDriverState.session_id == Session.id)
            .where(Session.id == session_id, Session.user_id == user_id,
                   Session.is_deleted.is_(False)))).one_or_none()
    if row is None:
        return
    payload = {"userId": user_id, "sessionId": session_id, "status": row.status}
    if row.generation is not None:
        payload["generation"] = row.generation
    bus.publish("session.status", payload)
    # A separate generation-less error frame is discarded by revised clients
    # after the status frame. Publish both from the same durable observation,
    # and suppress the old failure if a subsequent run is already active.
    if error is not None and row.status == status == "error":
        bus.publish("session.error", {**payload, "error": error})


async def pending_question_locked(db, execution: SessionExecution) -> QuestionCheckpoint | None:
    """The oldest card still waiting for an answer in the session's current turn."""
    return await db.scalar(select(QuestionCheckpoint).where(
        QuestionCheckpoint.session_id == execution.session_id,
        QuestionCheckpoint.generation == execution.generation,
        QuestionCheckpoint.status == "pending",
        QuestionCheckpoint.detached.is_(False),
    ).order_by(QuestionCheckpoint.created_at, QuestionCheckpoint.id).limit(1))


async def admission_blocked_locked(db, session_id: str, *, execution: SessionExecution | None = None,
                                   resuming: bool = False) -> bool:
    """Whether a card owns this session's next turn, so no other input may start one.

    A pending question at the current turn, or an answer saved and waiting to
    resume it, comes first. Only a person's own new message supersedes it (it
    invalidates the card when it is materialized); platform input waits queued
    instead of being claimed by a generation that start_run would refuse.
    ``resuming`` is the answer's own continuation, which resume_pending admits.
    Callers hold the Session lock, or read it as a hint and re-check under it.
    """
    if execution is None:
        execution = await db.get(SessionExecution, session_id)
    if execution is None:
        return False
    if execution.resume_pending and not resuming:
        return True
    return await pending_question_locked(db, execution) is not None


async def start_run(session_id: str, user_id: str, *, driver_lease,
                    expected_generation: int | None = None) -> RunTicket | None:
    """Admit ``driver_lease``'s run to the session's current turn, or return None.

    The Driver owns execution admission: its lease is the run's only lease,
    and a live one already refused any second run of the session
    (``agent.driver.reserve_run``). The question generation still names the
    user's turn, which may span several runs while waiting for answers.
    """
    if driver_lease.session_id != session_id or driver_lease.user_id != user_id:
        raise ValueError("Driver lease does not belong to this execution")
    await driver_lease.assert_current()
    async with transaction(session_id, user_id, fence=False) as (db, session, execution):
        # A reconnect or duplicate prompt delivery is not an answer. Only a
        # committed replacement message advances the generation past an ask.
        if await admission_blocked_locked(db, session_id, execution=execution,
                                          resuming=expected_generation is not None):
            session.status = await waiting_status(db, execution)
            return None
        if expected_generation is not None:
            if execution.generation != expected_generation or not execution.resume_pending:
                return None
        if expected_generation is not None:
            # Answers are accepted even at capacity. Only activation consumes
            # a slot, with a user-row lock serializing continuation workers.
            from sqlalchemy import func
            from core.config import get_config
            from db.models.session import Session
            from db.models.user import User
            await db.execute(select(User.id).where(User.id == user_id).with_for_update())
            busy = await db.scalar(select(func.count()).select_from(Session).where(
                Session.user_id == user_id, Session.is_deleted == False,  # noqa: E712
                Session.status.in_(("busy", "compacting")), Session.id != session_id,
            ))
            if busy >= get_config().max_concurrent_agents:
                session.status = "queued"
                execution.next_attempt_at = now() + timedelta(seconds=5)
                return None
        ticket = RunTicket(session_id, user_id, execution.generation, driver_lease.run_id)
        origin = "question" if expected_generation is not None else "prompt"
        # The Driver row learns the turn with the admission that names it. The
        # execution row's copies below are only written now, for processes
        # of the previous release that still read them
        # (docs/plans/run-single-lease.md, 新旧版本混用).
        await driver_lease.bind_turn_locked(db, turn_epoch=ticket.generation, origin=origin)
        execution.run_id = ticket.run_id
        execution.run_generation = ticket.generation
        execution.run_origin = origin
        execution.run_progress = False
        execution.lease_until = now() + timedelta(seconds=LEASE_SECONDS)
        execution.resume_pending = False
        execution.resume_error = None
        execution.next_attempt_at = None
        execution.updated_at = now()
        session.status = "busy"
        await _record_run_started(db, session, execution, ticket, origin=origin)
    await publish_status(session_id, user_id, "busy")
    return ticket


async def still_current(ticket: RunTicket | None = None, *, progress: bool = False) -> bool:
    ticket = ticket or current_run.get()
    if ticket is None:
        return True
    try:
        await _check_run(ticket, "check", progress=progress)
    except RunRevoked:
        return False
    return True


async def _extend_lease(ticket: RunTicket) -> str | None:
    moment = now()
    async with get_db_session() as db:
        result = await db.execute(update(SessionExecution).where(
            SessionExecution.session_id == ticket.session_id,
            SessionExecution.user_id == ticket.user_id,
            SessionExecution.run_id == ticket.run_id,
            SessionExecution.generation == ticket.generation,
            SessionExecution.lease_until > moment,
        ).values(lease_until=moment + timedelta(seconds=LEASE_SECONDS))
            .execution_options(synchronize_session=False))
        if result.rowcount == 1:
            return None
        return await _start_refusal(db, ticket) or "lease_lost"


async def heartbeat(ticket: RunTicket, abort: asyncio.Event) -> None:
    while True:
        await asyncio.sleep(LEASE_SECONDS / 3)
        reason = _revoked.get(ticket.run_id)
        if reason is None:
            try:
                reason = await _extend_lease(ticket)
            except Exception:
                # Lost ownership cannot safely keep authorizing external effects.
                abort.set()
                return
        if reason is not None:
            revoke(ticket.run_id, reason)
            abort.set()
            return


async def waiting_status(db, execution: SessionExecution, fallback: str = "idle") -> str:
    if await pending_question_locked(db, execution) is not None:
        return "waiting_input"
    return "queued" if execution.resume_pending else fallback


async def resting_status(session_id: str, user_id: str) -> str:
    """The status a session shows with no run: waiting on a card, queued to resume, or idle."""
    async with get_db_session() as db:
        execution = await db.get(SessionExecution, session_id)
        if execution is None or execution.user_id != user_id:
            return "idle"
        return await waiting_status(db, execution)


async def finish_run(ticket: RunTicket, *, failed: bool = False, interrupted: bool = False,
                     completed: bool = False, aborted: bool = False) -> None:
    from db.models.agent_driver import AgentDriverState
    async with transaction(ticket.session_id, ticket.user_id, fence=False) as (db, session, execution):
        # The Driver row stops naming the run's turn (it keeps the row until
        # its release, so an invalidation in between has no run to interrupt)
        # and returns what the run did. A lease the run preserved for
        # recovery still names it: until recovery claims the row (under the
        # same Session lock), the run settles its own turn.
        served = None
        if execution.generation == ticket.generation:
            result = await db.execute(update(AgentDriverState).where(
                AgentDriverState.session_id == ticket.session_id,
                AgentDriverState.user_id == ticket.user_id,
                AgentDriverState.run_id == ticket.run_id,
                AgentDriverState.phase != "idle",
                AgentDriverState.turn_epoch == ticket.generation,
            ).values(turn_epoch=None).returning(AgentDriverState.run_origin, AgentDriverState.run_progress)
                .execution_options(synchronize_session=False))
            served = result.one_or_none()
            result.close()
        if served is None:
            # Invalidation or recovery ends this run, often in another process.
            _trace_run_started.pop(ticket.run_id, None)
            return
        origin, progress = served
        if interrupted and origin == "question" and not progress:
            # Shutdown between claiming an answer and making any progress is
            # safe to redeliver. Once work has started, never replay blindly.
            execution.resume_pending = True
        elif interrupted and progress:
            failed = True
            execution.resume_error = "Execution interrupted. Your answers are saved; send a message to continue."
        execution.run_id = None
        execution.lease_until = None
        status = await waiting_status(db, execution, "error" if failed else "idle")
        session.status = status
        execution.updated_at = now()
        ended = status == "error" or (status == "idle" and completed and not interrupted)
        # An abort signal (user stop, shutdown, revocation) is not a completion.
        trace_status = ("cancelled" if interrupted or aborted else "failed" if failed else
                        "waiting" if status in ("waiting_input", "queued") else "completed")
        await _record_run_terminal(db, execution, ticket, status=trace_status,
                                   reason="interrupted" if interrupted else "aborted" if aborted else None)
        if completed and not interrupted and not aborted and status == "idle" and execution.trace_context:
            from agent.recording import parse_identity, record
            context = parse_identity(execution.trace_context)
            # A regenerated reply or an accepted plan completes the same turn again.
            if (context is not None and context.session_id == ticket.session_id and session.kind != "cron"
                    and _claim_once(db, _finished_turns, str(context.turn_id))):
                await record("turn.finished", {"status": "completed"}, context=context, db=db,
                             event_id=f"turn_finish:{context.turn_id}")
    await publish_status(ticket.session_id, ticket.user_id, status)
    if ended:
        # Only the transaction that cleared the run gets here, so the end is told once.
        from agent.extensions import RunFinished, observe
        await observe(RunFinished(ticket, failed=status == "error"))


async def invalidate_locked(db, execution: SessionExecution, status: str = "superseded") -> list:
    """Called in the SAME transaction that accepts a replacement message."""
    from db.models.part import Part
    rows = (await db.scalars(select(QuestionCheckpoint).where(
        QuestionCheckpoint.session_id == execution.session_id,
        QuestionCheckpoint.user_id == execution.user_id,
        QuestionCheckpoint.generation == execution.generation,
        QuestionCheckpoint.applied == False,  # noqa: E712
        QuestionCheckpoint.status.in_(("pending", "answered", "rejected")),
    ))).all()
    from session import transcript_writer
    from agent.extensions import question_invalidated_locked, question_superseded_locked
    if rows:
        from db.models.session import Session
        session = await db.get(Session, execution.session_id)
        # Cancelling a checkpoint appends to the log before its card changes.
        await transcript_writer.prepare(db, session)
    for row in rows:
        from question.question import checkpoint_context, record_checkpoint
        # Adopt a legacy pending question before changing its persisted state.
        await checkpoint_context(db, row, execution)
        if status == "superseded" and await question_superseded_locked(db, session, execution, row):
            # Conversation generations are not task identities: a product kept
            # its exact decision alive while a new topic gets its own run.
            continue
        await question_invalidated_locked(db, row)
        row.status = status
        row.updated_at = now()
        await record_checkpoint(db, row, execution, "question.cancelled",
                                {"status": "cancelled", "reason": status})
        part = await db.get(Part, row.part_id) if row.part_id else None
        if part is not None and part.user_id == execution.user_id:
            await transcript_writer.append(db, session, transcript_writer.PartUpdated(part, {
                **part.data, "status": "error", "error": status,
                "title": "Question superseded" if status == "superseded" else "Question cancelled",
                "metadata": {**(part.data.get("metadata") or {}), "question_status": status}}))
    from agent.driver import driver_hold_locked
    hold = await driver_hold_locked(db, execution.session_id)
    if hold is not None and hold.serving_run_id is not None:
        superseded = RunTicket(execution.session_id, execution.user_id, hold.turn_epoch, hold.run_id)
        # A run left from an older turn already had its terminal fact when
        # that turn was superseded; recording it again could conflict.
        if hold.turn_epoch == execution.generation:
            await _record_run_terminal(db, execution, superseded, status="cancelled", reason=status,
                                       event_type="run.interrupted")
        else:
            _trace_run_started.pop(superseded.run_id, None)
        # The run itself learns at its next boundary that its turn moved on,
        # and from the revocation below in this process.
        after_commit(db, lambda: revoke(superseded.run_id, status))
    # The execution row's copies are cleared for processes of the previous
    # release, which read a run there (docs/plans/run-single-lease.md).
    execution.run_id = None
    execution.lease_until = None
    execution.generation += 1
    execution.resume_pending = False
    execution.resume_error = None
    execution.next_attempt_at = None
    execution.updated_at = now()
    return [row for row in rows if row.status == status]


def publish_invalidated(rows: list) -> None:
    for row in rows:
        bus.publish("question.cancelled", {
            "userId": row.user_id, "session_id": row.session_id,
            "id": row.id, "request_id": row.id, "status": row.status,
        })


async def cancel_session(session_id: str, user_id: str, *, expected_run_id: str | None = None) -> None:
    from agent.driver import driver_hold_locked
    async with transaction(session_id, user_id, fence=False) as (db, session, execution):
        hold = await driver_hold_locked(db, session_id)
        serving_run_id = hold.serving_run_id if hold is not None else None
        if expected_run_id is not None and serving_run_id != expected_run_id:
            return
        if expected_run_id is not None:
            from agent.extensions import run_cancel_requested_locked
            await run_cancel_requested_locked(db, session, expected_run_id=expected_run_id)
        if serving_run_id and execution.trace_context:
            from agent.recording import parse_identity, record
            context = parse_identity(execution.trace_context)
            if context is not None:
                await record("run.cancel_requested", {"reason": "user_cancel"}, db=db, context=context)
        rows = await invalidate_locked(db, execution, "cancelled")
        session.status = "idle"
    publish_invalidated(rows)
    await publish_status(session_id, user_id, "idle")


async def _recover_expired_run(session_id: str, user_id: str) -> None:
    status = None
    from agent.driver import driver_live_locked
    async with transaction(session_id, user_id, fence=False) as (db, session, execution):
        if (not execution.run_id or _execution_lease_live(execution)
                or await driver_live_locked(db, session_id)):
            return
        expired = RunTicket(session_id, user_id, execution.run_generation, execution.run_id)
        if expired.generation != execution.generation:
            # A lease left behind by a superseded turn: its terminal fact and the
            # session's status belong to that invalidation. Only release the row.
            execution.run_id = None
            execution.lease_until = None
            _trace_run_started.pop(expired.run_id, None)
            after_commit(db, lambda: revoke(expired.run_id, "superseded"))
            return
        if execution.run_origin == "question" and not execution.run_progress:
            execution.resume_pending = True
        status = await waiting_status(db, execution, "error")
        await _record_run_terminal(db, execution, expired, status="unknown",
                                   reason="lease_expired", event_type="run.interrupted")
        execution.run_id = None
        execution.lease_until = None
        session.status = status
        if status == "error":
            execution.resume_error = "Execution interrupted. Your answers are saved; send a message to continue."
        resume_error = execution.resume_error
        after_commit(db, lambda: revoke(expired.run_id, "lease_lost"))
    await publish_status(session_id, user_id, status, error=(
        {"code": "EXECUTION_INTERRUPTED", "message": resume_error}
        if status == "error" else None
    ))
    if status == "error":
        from agent.extensions import RunFinished, observe
        await observe(RunFinished(expired, failed=True))


async def recover_expired_runs() -> None:
    """Recover pre-start delivery; never blindly replay an uncertain side effect."""
    async with get_db_session() as db:
        candidates = (await db.execute(select(SessionExecution.session_id, SessionExecution.user_id).where(
            SessionExecution.run_id.is_not(None), SessionExecution.lease_until < now(),
        ))).all()
    for session_id, user_id in candidates:
        try:
            await _recover_expired_run(session_id, user_id)
        except LookupError:
            continue
        except Exception:
            # One unrecoverable row must not stall recovery for every other session.
            log.exception("Execution lease recovery failed for %s", session_id)
