"""Execution fencing for durable questions; no task is kept alive while waiting.

Fencing is enforced here whether trajectory recording is on or off. Writes use
the write rule (a run's detached work may outlive the run, never its turn);
new side effects (steps, requests, tools, spawns) need the live lease itself.
"""
from __future__ import annotations

import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import and_, case, event as sa_event, exists, select, update
from sqlalchemy.orm import Session as SyncSession

# agent/loop.py still reads is_revoked through this module (runtime.is_revoked); drop it
# here once the loop imports it from agent.run_fence.
from agent.run_fence import AuxiliaryTicket, RunRevoked, RunTicket, is_revoked, revocation_reason, revoke
from bus import bus
from core.log import create_logger
from db.base import get_db_session, hold_for_transaction
from db.models.question import QuestionCheckpoint, SessionExecution
from session.internal_parts import begin_session_write, lock_owned_session, session_exposure_lock

log = create_logger("question.runtime")

#: A request may reuse this context's own lease check for this long. The loop
#: checks the lease immediately before it hands a step's request to an adapter.
VERIFIED_REUSE_SECONDS = 2.0
#: Remembered run and turn identities per process (terminal facts).
_MEMORY_LIMIT = 4096
#: Start times of this process's runs, kept for their terminal facts; beyond this the oldest go first.
_RUN_STARTS_LIMIT = 10_000
_AFTER_COMMIT = "question_runtime_after_commit"
_PENDING_CLAIMS = "question_runtime_pending_claims"


def now() -> datetime:
    return datetime.now(timezone.utc)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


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
#: The recording identity each run's admission in this process stored, until the run binds it
#: (:func:`get_run_trace`); None when the admission recorded no start.
_run_traces: OrderedDict[str, object] = OrderedDict()
_terminal_runs = _Recent()
_finished_turns = _Recent()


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
    reason = revocation_reason(ticket.run_id)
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
    reason = revocation_reason(ticket.run_id)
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
    reason = revocation_reason(ticket.run_id)
    if reason is not None:
        raise RunRevoked(ticket, reason, boundary)
    verified = _verified.get()
    if (boundary == "request" and not progress and verified is not None
            and verified[0] == ticket.run_id
            and time.monotonic() - verified[1] <= VERIFIED_REUSE_SECONDS):
        return
    from agent.driver import LeaseLostError, current_lease
    lease = current_lease()
    if lease is not None and lease.run_id == ticket.run_id and lease.session_id == ticket.session_id:
        # The run's own lease checks itself and the run's turn in one statement.
        try:
            await lease.assert_current(question_ticket=ticket, progress=progress, boundary=boundary)
        except LeaseLostError:
            raise RunRevoked(ticket, "lease_lost", boundary) from None
        return
    await check_start(ticket, boundary, progress=progress)


async def check_start(ticket: RunTicket, boundary: str, *, progress: bool = False) -> None:
    """The start rule for ``ticket`` from the database alone, with one statement.

    For a context that does not hold the run's lease, and for the lease's own
    check when the session's Driver row is gone. ``progress`` marks the
    Driver row in the same statement, as the lease's boundary does.
    """
    async with get_db_session() as db:
        if progress:
            from agent.driver import _database_now, _live_lease
            from db.models.agent_driver import AgentDriverState
            result = await db.execute(update(AgentDriverState).where(
                AgentDriverState.session_id == ticket.session_id,
                AgentDriverState.user_id == ticket.user_id,
                AgentDriverState.run_id == ticket.run_id,
                AgentDriverState.turn_epoch == ticket.generation,
                _live_lease(_database_now(db)),
                exists().where(SessionExecution.session_id == ticket.session_id,
                               SessionExecution.user_id == ticket.user_id,
                               SessionExecution.generation == ticket.generation),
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
    reason = revocation_reason(ticket.run_id)
    if reason is None and turn != ticket.generation:
        reason = write_verdict(turn, None, ticket)
    if reason is not None:
        raise RunRevoked(ticket, reason, boundary)
    if held:
        _verified.set((ticket.run_id, time.monotonic()))


async def assert_current(boundary: str, *, progress: bool = False) -> None:
    """Refuse a new side effect from a revoked run with at most one statement.

    A run ticket needs its live lease serving its turn, which the run's lease
    bound in this context checks in one statement
    (``agent.driver.RunLease.assert_current``); a lost lease is refused as
    ``lease_lost``. ``progress`` also marks the run as past its first side
    effect. An auxiliary ticket needs only its turn.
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
    """The task identity ``ticket``'s admission stored (:func:`start_run`); never inferred from the latest message.

    The admission's transaction wrote it onto the execution row and kept it
    for the run here once it committed, so binding it reads nothing.
    """
    from agent.recording import enabled
    context = _run_traces.pop(ticket.run_id, None)
    return context if enabled(ticket.user_id) else None


def _remember_run_trace(run_id: str, context) -> None:
    _run_traces[run_id] = context
    _run_traces.move_to_end(run_id)
    while len(_run_traces) > _RUN_STARTS_LIMIT:
        # Admitted runs whose loop never bound its identity (a crash between the two).
        _run_traces.popitem(last=False)


async def _record_run_started(db, session, execution, ticket, *, origin: str):
    """Record the run's start; the identity it stored on ``execution``, or None when it recorded none."""
    from agent.recording import activity_identity as activity_context, current, markers, parse_identity, record
    inherited = current()
    saved = execution.trace_context
    if inherited and inherited.user_id == ticket.user_id and (
            inherited.source_session_id or inherited.session_id) == ticket.session_id:
        # A bound identity (a cron run, a subagent) keeps this session's recording
        # markers, so a paused period resumes before the run starts (SPEC §5.6).
        saved = {**markers(execution.trace_context), **inherited.to_dict()}
    context = await activity_context(db, ticket.user_id, ticket.session_id, saved=saved)
    if context is None:
        return None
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
    return parse_identity(execution.trace_context)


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


async def turn_closed_locked(db, execution: SessionExecution, *, own_run: bool = False) -> bool:
    """Whether no turn is open in the session, so an exchange outside every turn may be appended.

    A scheduled result is such an exchange (cron/injector.py). A card waiting
    for its answer, or an answer saved to resume, keeps the turn open
    (:func:`admission_blocked_locked`): an exchange appended after the card
    would become the newest User of the turn its answer resumes. Any run that
    holds the Driver row keeps it open too, except with ``own_run``: the
    caller is that run, appending in its own name after its last step
    (``turn.stopping``), and checked its fence in this transaction
    (``agent.driver.assert_run_fence_locked``). The caller holds the Session lock.
    """
    if await admission_blocked_locked(db, execution.session_id, execution=execution):
        return False
    if own_run:
        return True
    from agent.driver import driver_hold_locked
    return await driver_hold_locked(db, execution.session_id) is None


async def _lease_held_locked(db, driver_lease) -> None:
    """Refuse with ``LeaseLostError`` unless ``driver_lease`` is still live; the caller holds the Session lock."""
    from agent.driver import assert_run_fence_locked
    await assert_run_fence_locked(
        db, (driver_lease.session_id, driver_lease.run_id, driver_lease.generation),
        user_id=driver_lease.user_id, session_locked=True,
    )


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
    # The lease is checked inside the admission's transaction: an admitted run
    # binds its turn only under the exact live lease (bind_turn_locked), and a
    # refusal checks it before it returns or writes the session's status.
    async with transaction(session_id, user_id, fence=False) as (db, session, execution):
        # A reconnect or duplicate prompt delivery is not an answer. Only a
        # committed replacement message advances the generation past an ask.
        if await admission_blocked_locked(db, session_id, execution=execution,
                                          resuming=expected_generation is not None):
            await _lease_held_locked(db, driver_lease)
            session.status = await waiting_status(db, execution)
            return None
        if expected_generation is not None:
            if execution.generation != expected_generation or not execution.resume_pending:
                await _lease_held_locked(db, driver_lease)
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
                await _lease_held_locked(db, driver_lease)
                session.status = "queued"
                execution.next_attempt_at = now() + timedelta(seconds=5)
                return None
        ticket = RunTicket(session_id, user_id, execution.generation, driver_lease.run_id)
        origin = "question" if expected_generation is not None else "prompt"
        # The Driver row learns the turn with the admission that names it. The
        # execution row's copies below are only written for processes of the
        # previous release that still read them; the lease's renewals keep
        # them current (docs/plans/run-single-lease.md, 新旧版本混用).
        expiry = await driver_lease.bind_turn_locked(db, turn_epoch=ticket.generation, origin=origin)
        execution.run_id = ticket.run_id
        execution.run_generation = ticket.generation
        execution.run_origin = origin
        execution.run_progress = False
        execution.lease_until = expiry
        execution.resume_pending = False
        execution.resume_error = None
        execution.next_attempt_at = None
        execution.updated_at = now()
        session.status = "busy"
        trace = await _record_run_started(db, session, execution, ticket, origin=origin)
        after_commit(db, lambda: _remember_run_trace(ticket.run_id, trace))
    await publish_status(session_id, user_id, "busy")
    return ticket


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


#: What a turn keeps when its run stopped after a side effect it may not replay.
INTERRUPTED_ERROR = "Execution interrupted. Your answers are saved; send a message to continue."


@dataclass(frozen=True, slots=True)
class RunEnd:
    """How a run ended, for the release of its Driver lease to settle (``agent.driver.RunLease.release``).

    ``interrupted`` is a shutdown or cancellation, ``aborted`` a stop or a
    revocation; neither is a completion.
    """

    ticket: RunTicket
    failed: bool = False
    interrupted: bool = False
    completed: bool = False
    aborted: bool = False


async def settle_run_locked(db, session, ending: RunEnd, *, turn_epoch: int | None, origin: str | None,
                            progress: bool) -> tuple[str, bool] | None:
    """Settle the turn ``ending``'s run served, in the transaction that ends its Driver lease.

    The caller holds the Session and the run's Driver row, read before this
    transaction ends it: ``turn_epoch``, ``origin`` and ``progress`` are that
    row's facts. An answer an interrupted run never acted on is redelivered;
    once the run made progress, the turn keeps the answers and an error.
    Returns the status the caller sets on the session and whether the run's end is told
    (:func:`run_ended`, after commit): it is when the run closed its turn, in
    error or idle (completed, stopped by the person, or with nothing in its
    reply), not when it leaves the turn waiting for an answer or a shutdown
    interrupted it. Returns None when the run serves no turn any more: its
    session is deleted, or a newer turn superseded it and that invalidation
    recorded the end.
    """
    ticket = ending.ticket
    if turn_epoch != ticket.generation or session.is_deleted:
        _trace_run_started.pop(ticket.run_id, None)
        return None
    execution = await execution_locked(db, ticket.session_id, ticket.user_id)
    if execution.generation != ticket.generation:
        _trace_run_started.pop(ticket.run_id, None)
        return None
    failed = ending.failed
    if ending.interrupted and origin == "question" and not progress:
        # Shutdown between claiming an answer and making any progress is
        # safe to redeliver. Once work has started, never replay blindly.
        execution.resume_pending = True
    elif ending.interrupted and progress:
        failed = True
        execution.resume_error = INTERRUPTED_ERROR
    # The copies processes of the previous release read (run-single-lease.md, 新旧版本混用).
    execution.run_id = None
    execution.lease_until = None
    # Set before the read below flushes the row, so the row is written once.
    execution.updated_at = now()
    status = await waiting_status(db, execution, "error" if failed else "idle")
    if status in ("waiting_input", "queued"):
        from question import approvals
        # The run's approval cards outlive it or end with it (docs/plans/durable-approvals.md).
        if await approvals.settle_turn_locked(db, session, execution):
            status = await waiting_status(db, execution, "error" if failed else "idle")
    interrupted, aborted, completed = ending.interrupted, ending.aborted, ending.completed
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
    return status, status == "error" or (status == "idle" and not interrupted)


async def run_ended(ticket: RunTicket, *, failed: bool, completed: bool = False) -> None:
    """Tell the turn hooks a run's end once its settlement committed (``agent.extensions.RunFinished``)."""
    from agent.extensions import RunFinished, observe
    await observe(RunFinished(ticket, failed=failed, completed=completed))


async def turn_closed(session_id: str, user_id: str) -> None:
    """Tell the turn hooks a turn closed with no run left to stop it, once that committed (``agent.extensions.TurnClosed``)."""
    from agent.extensions import TurnClosed, observe
    await observe(TurnClosed(session_id, user_id))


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
    ended = [row for row in rows if row.status == status]
    # An approval card that ends here undecided expires in the trajectory, as its wait would have.
    from question.approvals import trace_ended_after_commit
    trace_ended_after_commit(db, ended, status)
    return ended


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
    if hold is None:
        # No run holds the Session to stop the turn (a card waited, or nothing
        # did): what waited for it is appended now. A stopped run still holds
        # it here; its revocation calls no turn.stopping.
        await turn_closed(session_id, user_id)


@dataclass(frozen=True, slots=True)
class RecoveredTurn:
    """The turn a dead run served, as its recovery settled it (:func:`recover_turn_locked`)."""

    ticket: RunTicket
    status: str


async def end_expired_run_locked(db, recovered) -> None:
    """End the dead run ``recovered`` names, in the takeover that clears its facts from the Driver row.

    ``agent.driver.reserve_recovered_run`` calls this under the Session and
    Driver locks, before it clears the run's facts. Whatever the takeover is
    for (a replay of a prompt the run never ran, the settlement of an answer
    it committed, a repair), the run's ``run.started`` gets its one terminal
    fact here, and the execution row's copies of it go. A replay then starts
    the same turn again after that end, and a repair that fails leaves no run
    open behind it. ``recovered`` is the expired Driver record
    (``agent.driver.RecoveredDriver``). A maintenance generation serves no
    turn; a run that preserved its lease with its end settled it already; and
    a turn superseded since recorded the end when its invalidation ended the run.
    """
    if recovered.turn_epoch is None or not recovered.run_id:
        return
    execution = await execution_locked(db, recovered.session_id, recovered.user_id)
    expired = RunTicket(recovered.session_id, recovered.user_id, recovered.turn_epoch, recovered.run_id)
    if execution.generation != recovered.turn_epoch:
        _trace_run_started.pop(expired.run_id, None)
        return
    await _record_run_terminal(db, execution, expired, status="unknown",
                               reason="lease_expired", event_type="run.interrupted")
    # The copies processes of the previous release read (run-single-lease.md, 新旧版本混用).
    execution.run_id = None
    execution.lease_until = None
    execution.updated_at = now()


async def recover_turn_locked(db, recovered) -> RecoveredTurn | None:
    """Settle the turn of a run whose Driver lease expired, inside its recovery's repair.

    ``recovered`` is the expired Driver record (``agent.driver.RecoveredDriver``)
    with its run's facts; the caller (``agent.recovery.repair_interrupted_session``)
    holds the Session under the maintenance generation that took the record
    over, and releases the session with the returned status. The takeover
    recorded the run's end (:func:`end_expired_run_locked`). An answer the
    run never acted on is redelivered (``resume_pending``); otherwise, unless
    a card waits, the turn ends in error.
    Returns None when the record served no current turn: a maintenance
    generation, a run that settled its own turn when it preserved its lease,
    or a turn superseded since, whose invalidation recorded the end. Only the
    transcript is repaired then.
    """
    if recovered.turn_epoch is None or not recovered.run_id:
        return None
    execution = await execution_locked(db, recovered.session_id, recovered.user_id)
    expired = RunTicket(recovered.session_id, recovered.user_id, recovered.turn_epoch, recovered.run_id)
    if execution.generation != recovered.turn_epoch:
        _trace_run_started.pop(expired.run_id, None)
        return None
    if recovered.run_origin == "question" and not recovered.run_progress:
        # Never blindly replay an uncertain side effect: only an answer the
        # run had not acted on goes out again.
        execution.resume_pending = True
    from db.models.session import Session
    from question import approvals
    # The dead run's approval cards outlive it or end with it, before tail repair reads its calls.
    await approvals.settle_turn_locked(db, await db.get(Session, recovered.session_id), execution)
    status = await waiting_status(db, execution, "error")
    if status == "error":
        execution.resume_error = INTERRUPTED_ERROR
    execution.updated_at = now()
    after_commit(db, lambda: revoke(expired.run_id, "lease_lost"))
    return RecoveredTurn(expired, status)


async def recovered_turn_ended(turn: RecoveredTurn, generation: int) -> None:
    """After the recovery's release committed ``turn.status``: an error turn's error frame and the run's end."""
    if turn.status != "error":
        return
    ticket = turn.ticket
    bus.publish("session.error", {
        "userId": ticket.user_id, "sessionId": ticket.session_id, "status": "error", "generation": generation,
        "error": {"code": "EXECUTION_INTERRUPTED", "message": INTERRUPTED_ERROR},
    })
    await run_ended(ticket, failed=True)
    # The dead run never reached its turn.stopping.
    await turn_closed(ticket.session_id, ticket.user_id)
