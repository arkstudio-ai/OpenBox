"""Single-flight agent driver ownership with a durable lease and fence.

The local asyncio registry provides prompt responsiveness; the database row is
the authority across API workers and process restarts.  Callers reserve before
accepting work, pass the returned :class:`RunLease` into ``run_loop``, and only
the matching ``(run_id, generation, owner_id)`` may renew or release it.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import os
import socket
import time
import uuid
import weakref
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Sequence

from sqlalchemy import and_, case, exists, func, select, text, update

from agent.extensions import (
    Claim,
    HoldPoint,
    hold_of,
    require_handled_claims,
    require_unheld_locked,
    run_cancel_requested_locked,
    run_recovered_locked,
    run_released_locked,
    run_reserved_locked,
)
from bus import bus
from bus.events import SESSION_STATUS
from core.log import create_logger
from db.base import get_db_session, get_engine
from db.models.agent_driver import AgentDriverState
from db.models.question import SessionExecution
from db.models.session import Session as SessionRow
from session.status import clear_abort, register_run, trigger_abort

log = create_logger("agent.driver")

LEASE_SECONDS = 60.0
HEARTBEAT_SECONDS = 10.0
ABORT_POLL_SECONDS = 0.5
# A task-hold observation replays the task's whole source graph. Explicit
# pause/cancel controls set abort_requested_at, which every poll reads; a
# revocation that only that replay can see is observed at this slower pace.
# Every provider and tool dispatch still runs its own hold check, and so does
# a tool call's first sandbox request (each later one once the run is aborted).
HOLD_OBSERVE_SECONDS = 5.0

_PROCESS_NONCE = uuid.uuid4().hex[:12]
WORKER_ID = f"{socket.gethostname()}:{os.getpid()}:{_PROCESS_NONCE}"


class DriverBusyError(RuntimeError):
    """Another non-expired generation currently owns this conversation."""

    def __init__(self, session_id: str, run_id: str | None, generation: int):
        super().__init__(f"session {session_id} is already running")
        self.session_id = session_id
        self.run_id = run_id
        self.generation = generation


class DriverQuotaExceededError(DriverBusyError):
    """A provider-capable generation would exceed the durable cluster quota."""

    def __init__(self, session_id: str, *, user_id: str, used: int, limit: int):
        super().__init__(session_id, None, 0)
        self.user_id = user_id
        self.used = used
        self.limit = limit
        self.args = (f"concurrent Agent quota exceeded for {user_id}: {used}/{limit}",)


class LeaseLostError(RuntimeError):
    """This worker is stale and must not make another external dispatch."""


class StaleRecoveryError(RuntimeError):
    """An expired marker changed before this recovery worker could claim it."""


@dataclass(frozen=True, slots=True)
class RecoveredDriver:
    """Durable wake metadata captured before an expired owner is fenced out.

    ``turn_epoch``, ``run_origin`` and ``run_progress`` are the facts of the
    run it leased. The takeover ends that run before it clears them
    (``question.runtime.end_expired_run_locked``), and a repair settles the
    run's turn from them (``question.runtime.recover_turn_locked``).
    """

    session_id: str
    user_id: str
    run_id: str | None
    generation: int
    phase: str
    trigger_message_id: str | None
    abort_requested: bool = False
    turn_epoch: int | None = None
    run_origin: str | None = None
    run_progress: bool = False


class DriverRecoveryRequiredError(DriverBusyError):
    """An expired non-idle generation must be repaired before replacement.

    Ordinary callers are deliberately not allowed to overwrite the durable
    marker.  It is the only identity recovery can use to close an open
    Assistant step and classify pending/running tool outcomes honestly.
    """

    def __init__(self, record: RecoveredDriver):
        super().__init__(record.session_id, record.run_id, record.generation)
        self.record = record


@dataclass(slots=True)
class _LocalActivity:
    run_id: str
    generation: int
    abort: asyncio.Event
    idle: asyncio.Event = field(default_factory=asyncio.Event)


_session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)
_agent_quota_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    asyncio.Lock,
] = weakref.WeakKeyDictionary()
_activities: dict[str, _LocalActivity] = {}
_current_lease: contextvars.ContextVar[RunLease | None] = contextvars.ContextVar(
    "openbox_agent_run_lease",
    default=None,
)


def bind_current_lease(lease: RunLease):
    """Bind one generation to sandbox calls spawned by this asyncio context."""
    return _current_lease.set(lease)


def reset_current_lease(token) -> None:
    _current_lease.reset(token)


def current_lease() -> RunLease | None:
    """The generation bound to this asyncio context (``bind_current_lease``), or None outside a run."""
    return _current_lease.get()


def current_run_fence() -> tuple[str, str, int] | None:
    """Return ``(session_id, run_id, generation)`` for transport fencing."""
    lease = _current_lease.get()
    if lease is None or lease._closed:
        return None
    return lease.session_id, lease.run_id, lease.generation


def _session_lock(session_id: str) -> asyncio.Lock:
    lock = _session_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _session_locks[session_id] = lock
    return lock


def _agent_quota_lock() -> asyncio.Lock:
    """Return the process-local serializer bound to this event loop.

    SQLite's ``BEGIN IMMEDIATE`` remains the cross-loop/process authority. A
    loop-local lock prevents same-worker tasks from needlessly contending for
    it without leaking an asyncio primitive across test runners or embedders
    that create more than one loop over the process lifetime.
    """
    loop = asyncio.get_running_loop()
    lock = _agent_quota_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _agent_quota_locks[loop] = lock
    return lock


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _is_live(state: AgentDriverState, now: datetime) -> bool:
    expiry = _aware(state.lease_expires_at)
    return bool(
        state.phase != "idle" and state.run_id and expiry is not None and expiry > now
    )


#: A Driver row between runs, or held by a maintenance generation (repair,
#: stop settlement, recovery), serves no turn. Only ``RunLease.bind_turn_locked``
#: sets these, when a run starts.
_NO_RUN_FACTS = {"turn_epoch": None, "run_origin": None, "run_progress": False}


def _clear_run_facts(state: AgentDriverState) -> None:
    for name, value in _NO_RUN_FACTS.items():
        setattr(state, name, value)


def _database_now(db=None):
    """Statement-time database clock used by strict ownership fences."""
    bind = db.get_bind() if db is not None else get_engine()
    if bind.dialect.name == "postgresql":
        # PostgreSQL now() is transaction-start time and may be stale after a
        # row-lock wait. clock_timestamp() is evaluated at the statement.
        return func.clock_timestamp()
    return func.current_timestamp()


async def _observe_lease(statement):
    """Check current ownership with a single statement on an independent connection.

    The statement is a read, or the progress mark's one-row UPDATE under the
    same conditions (:meth:`RunLease.assert_current`).
    """
    engine = get_engine()
    if engine.dialect.name == "postgresql":
        # A fresh server-side SELECT has the same snapshot as a one-statement
        # transaction, without its BEGIN/COMMIT; the UPDATE commits by itself
        # and holds no lock past its own statement.
        async with engine.connect() as connection:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            return (await connection.execute(statement)).one_or_none()
    async with get_db_session() as db:
        return (await db.execute(statement)).one_or_none()


def _database_lease_expiry(db):
    """Database expression for a full lease from statement execution."""
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        return func.clock_timestamp() + text(f"INTERVAL '{int(LEASE_SECONDS)} seconds'")
    if dialect == "sqlite":
        return func.datetime("now", f"+{int(LEASE_SECONDS)} seconds")
    return _database_now(db) + timedelta(seconds=LEASE_SECONDS)


def _live_lease(clock):
    """The condition of :func:`_is_live`, in SQL against ``clock``."""
    return and_(
        AgentDriverState.phase != "idle",
        AgentDriverState.run_id.is_not(None),
        AgentDriverState.lease_expires_at.is_not(None),
        AgentDriverState.lease_expires_at > clock,
    )


@dataclass(frozen=True, slots=True)
class DriverHold:
    """The run holding a session's Driver row: any phase but idle, live or awaiting recovery.

    ``turn_epoch`` is the turn it serves (``session_executions.generation``
    when it started); a maintenance generation, or a run that has not
    started yet, serves none.
    """

    run_id: str | None
    generation: int
    phase: str
    turn_epoch: int | None
    run_origin: str | None
    run_progress: bool
    live: bool

    @property
    def serving_run_id(self) -> str | None:
        """The run that serves a turn here, the one the write rule compares (question.runtime)."""
        return self.run_id if self.turn_epoch is not None else None


async def driver_hold_locked(db, session_id: str) -> DriverHold | None:
    """The session's non-idle Driver row, or None, read under the caller's Session lock.

    Reservation, release, preservation and recovery all lock the Session
    before the Driver row, so who holds it cannot change before the caller
    commits; only the progress mark and the stop marker change without it.
    """
    result = await db.execute(select(
        AgentDriverState.run_id, AgentDriverState.generation, AgentDriverState.phase,
        AgentDriverState.turn_epoch, AgentDriverState.run_origin, AgentDriverState.run_progress,
        case((_live_lease(_database_now(db)), True), else_=False),
    ).where(AgentDriverState.session_id == session_id, AgentDriverState.phase != "idle"))
    row = result.one_or_none()
    result.close()
    if row is None:
        return None
    run_id, generation, phase, turn_epoch, origin, progress, live = row
    return DriverHold(run_id, generation, phase, turn_epoch, origin, bool(progress), bool(live))


async def driver_live_locked(db, session_id: str) -> bool:
    """Whether a live run holds the session (:func:`driver_hold_locked`)."""
    hold = await driver_hold_locked(db, session_id)
    return hold is not None and hold.live


def live_driver(session_id):
    """A predicate for statements over many sessions: a live run holds ``session_id``'s Driver row."""
    return exists().where(AgentDriverState.session_id == session_id, _live_lease(_database_now()))


# Every admission and renewal takes these PostgreSQL transaction locks in the
# same order. The global key closes cross-user/global-count races; the hashed
# user key scopes the configured per-user admission decision. SQLite uses the
# process lock plus BEGIN IMMEDIATE for the equivalent desktop invariant.
_AGENT_QUOTA_GLOBAL_LOCK_KEY = 0x4F42584147454E54


def _agent_quota_user_lock_key(user_id: str) -> int:
    raw = hashlib.blake2b(
        f"openbox:agent-quota:{user_id}".encode("utf-8"),
        digest_size=8,
    ).digest()
    return int.from_bytes(raw, byteorder="big", signed=True)


@asynccontextmanager
async def _agent_quota_database(user_id: str):
    """Open the quota-serialized transaction after its Session lock is held."""
    async with _agent_quota_lock(), get_db_session() as db:
        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            result = await db.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _AGENT_QUOTA_GLOBAL_LOCK_KEY},
            )
            result.close()
            result = await db.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _agent_quota_user_lock_key(user_id)},
            )
            result.close()
        elif dialect == "sqlite":
            # This is the first statement and stays open through the
            # count/mutation and get_db_session's commit.
            result = await db.execute(text("BEGIN IMMEDIATE"))
            result.close()
        yield db


@asynccontextmanager
async def _agent_quota_transaction(
    user_id: str,
    *,
    session_id: str | None = None,
):
    """Yield one Session→quota/DB ownership transaction.

    Release/preserve already use the local Session lock before opening a
    database transaction. Admission, takeover and deadline extension must use
    the same order: otherwise one task can hold SQLite ``BEGIN IMMEDIATE``
    while waiting for a Session lock held by a task waiting for that writer.
    PostgreSQL still takes global→user advisory transaction locks before any
    Session/Driver database rows are read or mutated.
    """
    if session_id is None:
        # Kept for the direct advisory-order protocol test. Production Driver
        # lifecycle callers always provide their exact Session identity.
        async with _agent_quota_database(user_id) as db:
            yield db
        return
    async with _session_lock(session_id), _agent_quota_database(user_id) as db:
        yield db


async def _enforce_agent_quota_locked(db, *, session_id: str, user_id: str) -> None:
    """Keep every provider-capable live generation within the hard quota."""
    from core.config import get_config

    limit = int(get_config().max_concurrent_agents)
    used_result = await db.execute(
        select(func.count(AgentDriverState.session_id)).where(
            AgentDriverState.user_id == user_id,
            AgentDriverState.phase != "idle",
            AgentDriverState.run_id.is_not(None),
            AgentDriverState.lease_expires_at.is_not(None),
            AgentDriverState.lease_expires_at > _database_now(db),
        )
    )
    used = int(used_result.scalar_one())
    used_result.close()
    if used >= limit:
        raise DriverQuotaExceededError(
            session_id,
            user_id=user_id,
            used=used,
            limit=limit,
        )


async def assert_run_fence_locked(
    db,
    run_fence: tuple[str, str, int] | None,
    *,
    user_id: str,
    session_id: str | None = None,
    session_locked: bool = False,
) -> None:
    """Fence a write of the generation ``run_fence`` names inside the write's database transaction.

    ``run_fence`` is ``(session_id, run_id, generation)`` (``ToolContext.run_fence``,
    ``current_run_fence``); None is a write no generation makes, and passes.
    ``session_id``, when the caller names the session it writes, refuses a
    fence of another session. Session then Driver are locked in the same
    global order as reserve/release, and both stay locked until the caller
    commits its write: a takeover happens wholly before this check (and
    fails it) or wholly after the old write commits. ``session_locked``: the
    caller already holds the owned Session row in this transaction.
    """
    if run_fence is None:
        return
    fence_session_id, run_id, generation = run_fence
    if session_id is not None and fence_session_id != session_id:
        raise LeaseLostError("agent transcript fence targets another session")
    if not session_locked:
        owned_session = (
            await db.execute(
                select(SessionRow.id)
                .where(
                    SessionRow.id == fence_session_id,
                    SessionRow.user_id == user_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if owned_session is None:
            raise LeaseLostError(f"agent transcript session fence lost for {fence_session_id}")
    await _assert_owned_driver_fence_locked(db, session_id=fence_session_id, user_id=user_id,
                                          run_id=run_id, generation=generation)


async def _assert_owned_driver_fence_locked(
    db, *, session_id: str, user_id: str, run_id: str, generation: int,
) -> None:
    """Caller holds the owned Session lock in this same write transaction.

    The event writer already needs the full Session row for appending events.
    Reuse that transaction lock, never a cached ownership result, and retain
    the Driver lock until the caller commits its transcript change.
    """
    database_now = _database_now(db)
    conditions = (
        AgentDriverState.session_id == session_id,
        AgentDriverState.user_id == user_id,
        AgentDriverState.run_id == run_id,
        AgentDriverState.generation == generation,
        AgentDriverState.phase != "idle",
        AgentDriverState.lease_expires_at.is_not(None),
        AgentDriverState.lease_expires_at > database_now,
    )
    if db.get_bind().dialect.name == "sqlite":
        # SQLite ignores SELECT ... FOR UPDATE. A conditional no-op UPDATE is
        # the portable write-fence: it takes the database write lock and keeps
        # it through the caller's Part/Message commit. A concurrent takeover
        # waits, then re-evaluates its own predicate after this transaction.
        matched = (
            await db.execute(
                update(AgentDriverState)
                .where(*conditions)
                .values(generation=AgentDriverState.generation)
            )
        ).rowcount == 1
    else:
        matched = (
            await db.execute(
                select(AgentDriverState.session_id).where(*conditions).with_for_update()
            )
        ).scalar_one_or_none() is not None
    if not matched:
        raise LeaseLostError(
            f"agent transcript fence lost for {session_id} generation {generation}"
        )


async def bind_trigger_message_locked(
    db,
    *,
    session_id: str,
    user_id: str,
    run_id: str,
    generation: int,
    message_id: str,
) -> None:
    """Bind an accepted User Message in its own transcript transaction.

    The caller must already have acquired :func:`assert_run_fence_locked` in
    this transaction.  Updating the same exact generation here makes the
    Message/Event append and durable wake pointer commit or roll back together.
    """
    database_now = _database_now(db)
    result = await db.execute(
        update(AgentDriverState)
        .where(
            AgentDriverState.session_id == session_id,
            AgentDriverState.user_id == user_id,
            AgentDriverState.run_id == run_id,
            AgentDriverState.generation == generation,
            AgentDriverState.phase != "idle",
            AgentDriverState.lease_expires_at.is_not(None),
            AgentDriverState.lease_expires_at > database_now,
        )
        .values(trigger_message_id=message_id, updated_at=database_now)
        .execution_options(synchronize_session=False)
    )
    matched = bool(result.rowcount)
    result.close()
    if not matched:
        raise LeaseLostError(f"agent lease lost before accepting message {message_id}")


@dataclass(slots=True)
class RunLease:
    session_id: str
    user_id: str
    run_id: str
    generation: int
    owner_id: str
    abort: asyncio.Event
    _monitor: asyncio.Task | None = field(default=None, repr=False)
    _monitor_stop: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _closed: bool = field(default=False, repr=False)
    _lost: bool = field(default=False, repr=False)
    _transport_revoked: bool = field(default=False, repr=False)
    _lease_expires_at: datetime | None = field(default=None, repr=False)
    _settle_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )

    def start_monitor(self) -> None:
        """Start lease renewal before slow attachment/sandbox preflight work."""
        if self._monitor is None and not self._closed:
            self._monitor_stop.clear()
            self._monitor = asyncio.create_task(
                self._monitor_loop(),
                name=f"agent-lease:{self.session_id}:{self.generation}",
            )

    async def _monitor_loop(self) -> None:
        # ``reserve_*`` has just committed a full lease.  Renewing again on
        # the very first scheduler tick needlessly contends with the caller's
        # immediate Message/Part transaction (and a StaticPool SQLite backend
        # can only service one transaction at a time).  Start at the ordinary
        # heartbeat boundary; the initial TTL already covers this interval.
        next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
        # Admission has just checked holds under its own lock.
        next_observation = time.monotonic() + HOLD_OBSERVE_SECONDS
        try:
            while not self._closed and not self._monitor_stop.is_set():
                if time.monotonic() >= next_heartbeat:
                    if not await self.renew():
                        self._lost = True
                        self.abort.set()
                        return
                    next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
                observe = time.monotonic() >= next_observation
                if await self.abort_was_requested(observe_hold=observe):
                    self.abort.set()
                if observe:
                    next_observation = time.monotonic() + HOLD_OBSERVE_SECONDS
                try:
                    await asyncio.wait_for(
                        self._monitor_stop.wait(),
                        timeout=ABORT_POLL_SECONDS,
                    )
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            # Losing the ownership monitor is unsafe.  Stop at the next loop
            # boundary rather than continuing an un-fenced external action.
            log.exception(
                "Agent lease monitor failed session=%s generation=%s",
                self.session_id,
                self.generation,
            )
            self._lost = True
            self.abort.set()

    async def stop_monitor(self) -> None:
        """Quiesce renewal without cancelling an in-flight database call."""
        monitor = self._monitor
        self._monitor = None
        if monitor is None or monitor is asyncio.current_task():
            return
        self._monitor_stop.set()
        try:
            await monitor
        except asyncio.CancelledError:
            pass

    async def renew(self, *, progress: bool = False) -> bool:
        """Extend this live generation only; an expired lease stays expired.

        ``progress`` also marks the run past its first side effect, for a
        progress boundary that renews instead of checking (:meth:`assert_current`).
        A run that serves a turn copies itself onto the execution row in the
        same transaction (:meth:`_mirror_turn_locked`); when that turn moved
        on, the run is revoked here, the bound on how long a run superseded
        by another process keeps going without reaching a boundary.
        """
        moved = None
        # Renewal participates in the same global→user quota serialization as
        # admission. Otherwise a claim can count this row expired while an
        # uncommitted renewal later makes it live again, transiently exceeding
        # the cluster quota.
        async with _agent_quota_transaction(
            self.user_id,
            session_id=self.session_id,
        ) as db:
            session_result = await db.execute(
                select(SessionRow.id)
                .where(
                    SessionRow.id == self.session_id,
                    SessionRow.user_id == self.user_id,
                )
                .with_for_update()
            )
            session_exists = session_result.scalar_one_or_none() is not None
            session_result.close()
            if not session_exists:
                return False
            database_now = _database_now(db)
            result = await db.execute(
                update(AgentDriverState)
                .where(
                    AgentDriverState.session_id == self.session_id,
                    AgentDriverState.user_id == self.user_id,
                    AgentDriverState.run_id == self.run_id,
                    AgentDriverState.generation == self.generation,
                    AgentDriverState.owner_id == self.owner_id,
                    AgentDriverState.phase != "idle",
                    AgentDriverState.lease_expires_at.is_not(None),
                    AgentDriverState.lease_expires_at > database_now,
                )
                .values(
                    lease_expires_at=_database_lease_expiry(db),
                    updated_at=database_now,
                    **({"run_progress": True} if progress else {}),
                )
                .returning(AgentDriverState.lease_expires_at, AgentDriverState.turn_epoch,
                           AgentDriverState.run_progress)
                .execution_options(synchronize_session=False)
            )
            renewed = result.one_or_none()
            result.close()
            if renewed is None:
                return False
            renewed_until, turn_epoch, run_progress = renewed
            if turn_epoch is not None:
                moved = await self._mirror_turn_locked(db, turn_epoch, renewed_until, run_progress)
        self._lease_expires_at = _aware(renewed_until)
        if moved is not None:
            from question import runtime
            runtime.revoke(self.run_id, moved)
            self.abort.set()
        return True

    async def _mirror_turn_locked(self, db, turn_epoch: int, lease_until, progress: bool) -> str | None:
        """Copy the run onto ``session_executions`` for processes of the previous release.

        They judge a run by that row's ``run_id``, ``run_generation`` and
        ``lease_until`` (docs/plans/run-single-lease.md, 新旧版本混用): a
        renewal keeps them as live as this lease. Returns why nothing
        matched: the turn moved on, or its row is gone.
        """
        result = await db.execute(
            update(SessionExecution)
            .where(
                SessionExecution.session_id == self.session_id,
                SessionExecution.user_id == self.user_id,
                SessionExecution.generation == turn_epoch,
            )
            .values(run_id=self.run_id, run_generation=turn_epoch, lease_until=lease_until,
                    run_progress=progress)
            .execution_options(synchronize_session=False)
        )
        matched = bool(result.rowcount)
        result.close()
        if matched:
            return None
        current = await db.scalar(select(SessionExecution.generation).where(
            SessionExecution.session_id == self.session_id,
            SessionExecution.user_id == self.user_id,
        ))
        return "deleted" if current is None else "superseded"

    async def abort_was_requested(self, *, observe_hold: bool = True) -> bool:
        row = await _observe_lease(
            select(
                AgentDriverState.run_id,
                AgentDriverState.generation,
                AgentDriverState.owner_id,
                AgentDriverState.abort_requested_at,
                AgentDriverState.phase,
            ).where(
                AgentDriverState.session_id == self.session_id,
                AgentDriverState.lease_expires_at.is_not(None),
                AgentDriverState.lease_expires_at > _database_now(),
            )
        )
        if row is None:
            self._lost = True
            return True
        if (
            row.run_id != self.run_id
            or row.generation != self.generation
            or row.owner_id != self.owner_id
            or row.phase == "idle"
        ):
            self._lost = True
            return True
        if row.abort_requested_at is not None:
            return True
        if not observe_hold:
            return False
        return await hold_of(self.session_id, self.user_id, HoldPoint.HEARTBEAT) is not None

    async def assert_tool_current(self, *, progress: bool = False) -> None:
        """Check the lease and the bound run's turn in one fresh statement for Agent tools and sandbox requests.

        ``progress`` is the tool dispatch boundary (:meth:`assert_current`).
        """
        from question import runtime
        ticket = runtime.current_run.get()
        if (ticket is not None and ticket.session_id == self.session_id
                and ticket.user_id == self.user_id and ticket.run_id == self.run_id):
            runtime.assert_not_revoked("tool", ticket)
            await self.assert_current(question_ticket=ticket, progress=progress)
        else:
            # Auxiliary work (a title, suggestions) has only its turn to check;
            # no mismatched ticket can use the joint statement.
            await runtime.assert_current("tool")
            await self.assert_current(progress=progress)

    def _lease_statement(self, question_ticket, *, progress: bool):
        """One statement over this session's Driver row that returns what the boundary judges.

        ``held`` is the whole fence: the exact lease, the owned Session and,
        with ``question_ticket``, the run's turn (the row's ``turn_epoch`` and
        the session's current ``session_executions.generation``); ``turn`` is
        that current generation, so a refusal names its reason without a
        second statement. ``progress`` writes ``run_progress = true`` only
        when ``held``; the UPDATE matches the row by key either way.
        """
        clock = _database_now()
        held = [
            AgentDriverState.user_id == self.user_id,
            AgentDriverState.run_id == self.run_id,
            AgentDriverState.generation == self.generation,
            AgentDriverState.owner_id == self.owner_id,
            AgentDriverState.phase != "idle",
            AgentDriverState.lease_expires_at.is_not(None),
            AgentDriverState.lease_expires_at > clock,
            exists().where(SessionRow.id == self.session_id, SessionRow.user_id == self.user_id),
        ]
        columns = [AgentDriverState.lease_expires_at, clock.label("clock")]
        if question_ticket is not None:
            turn = select(SessionExecution.generation).where(
                SessionExecution.session_id == self.session_id,
                SessionExecution.user_id == self.user_id,
            ).scalar_subquery()
            held += [AgentDriverState.turn_epoch == question_ticket.generation, turn == question_ticket.generation]
            columns.append(turn.label("turn"))
        fence = and_(*held)
        columns.append(case((fence, True), else_=False).label("held"))
        if progress:
            return (update(AgentDriverState).where(AgentDriverState.session_id == self.session_id)
                    .values(run_progress=case((fence, True), else_=AgentDriverState.run_progress))
                    .returning(*columns).execution_options(synchronize_session=False))
        return select(*columns).where(AgentDriverState.session_id == self.session_id)

    async def assert_current(self, *, question_ticket=None, progress: bool = False,
                             boundary: str = "tool") -> None:
        """Fence an external side-effect boundary with one statement (:meth:`_lease_statement`).

        ``question_ticket`` adds the run's turn: a superseded or deleted turn
        raises :class:`question.runtime.RunRevoked` (naming ``boundary``), a
        moved lease :class:`LeaseLostError`, both from the same statement.
        ``progress`` is a boundary that makes the run's first side effect (a
        model request, a tool dispatch) and marks ``run_progress`` with the
        check. Without a running monitor the boundary renews instead, and the
        renewal judges the turn (:meth:`renew`).
        """
        if self._lost:
            raise LeaseLostError(
                f"agent lease lost for {self.session_id} generation {self.generation}"
            )
        # A dispatch checks ownership, but need not extend the deadline on
        # every check. Renewal takes the cluster quota locks; doing that at
        # every tool/Part boundary serializes otherwise independent replies.
        # The monitor owns renewal. Read SQL on EVERY check (never a TTL
        # cache), using its clock and all ownership fields. Near expiry, or
        # without a running monitor, retain the quota-serialized renewal.
        live = False
        if self._monitor is not None and not self._monitor.done():
            row = await _observe_lease(self._lease_statement(question_ticket, progress=progress))
            if question_ticket is not None:
                from question import runtime
                if row is None:
                    # No Driver row at all (its Session was removed): the
                    # database's start rule names the turn's refusal, if any.
                    await runtime.check_start(question_ticket, boundary)
                else:
                    runtime.assert_observed_run(question_ticket, boundary, row.turn, held=bool(row.held))
            if row is not None and row.held:
                live = (_aware(row.lease_expires_at) - _aware(row.clock)).total_seconds() > 2 * HEARTBEAT_SECONDS
                if not live:
                    live = await self.renew()
        else:
            live = await self.renew(progress=progress)
            if question_ticket is not None:
                from question import runtime
                # The renewal revoked the run if its turn moved on.
                runtime.assert_not_revoked(boundary, question_ticket)
        if not live:
            self._lost = True
            self.abort.set()
            raise LeaseLostError(
                f"agent lease lost for {self.session_id} generation {self.generation}"
            )

    async def set_phase(self, phase: str) -> None:
        if phase not in {"reserved", "running", "finalizing"}:
            raise ValueError(f"invalid active agent phase: {phase}")
        # Phase advancement also refreshes the deadline, so it participates in
        # the same quota serialization as heartbeat renewal. Otherwise an
        # uncommitted phase UPDATE could resurrect a row after an admission
        # counted its old deadline as expired.
        async with _agent_quota_transaction(
            self.user_id,
            session_id=self.session_id,
        ) as db:
            session_result = await db.execute(
                select(SessionRow.id)
                .where(
                    SessionRow.id == self.session_id,
                    SessionRow.user_id == self.user_id,
                )
                .with_for_update()
            )
            session_exists = session_result.scalar_one_or_none() is not None
            session_result.close()
            if not session_exists:
                matched = False
            else:
                database_now = _database_now(db)
                result = await db.execute(
                    update(AgentDriverState)
                    .where(
                        AgentDriverState.session_id == self.session_id,
                        AgentDriverState.user_id == self.user_id,
                        AgentDriverState.run_id == self.run_id,
                        AgentDriverState.generation == self.generation,
                        AgentDriverState.owner_id == self.owner_id,
                        AgentDriverState.phase != "idle",
                        AgentDriverState.lease_expires_at.is_not(None),
                        AgentDriverState.lease_expires_at > database_now,
                    )
                    .values(
                        phase=phase,
                        lease_expires_at=_database_lease_expiry(db),
                        updated_at=database_now,
                    )
                    .execution_options(synchronize_session=False)
                )
                matched = bool(result.rowcount)
                result.close()
        if not matched:
            self._lost = True
            self.abort.set()
            raise LeaseLostError(
                f"agent lease lost for {self.session_id} generation {self.generation}"
            )

    async def bind_trigger_message(self, message_id: str) -> None:
        """Attach the accepted user message to this durable generation."""
        async with get_db_session() as db:
            database_now = _database_now(db)
            result = await db.execute(
                update(AgentDriverState)
                .where(
                    AgentDriverState.session_id == self.session_id,
                    AgentDriverState.user_id == self.user_id,
                    AgentDriverState.run_id == self.run_id,
                    AgentDriverState.generation == self.generation,
                    AgentDriverState.owner_id == self.owner_id,
                    AgentDriverState.phase != "idle",
                    AgentDriverState.lease_expires_at.is_not(None),
                    AgentDriverState.lease_expires_at > database_now,
                )
                .values(trigger_message_id=message_id, updated_at=database_now)
                .execution_options(synchronize_session=False)
            )
            matched = bool(result.rowcount)
            result.close()
        if not matched:
            self._lost = True
            self.abort.set()
            raise LeaseLostError(
                f"agent lease lost before accepting message {message_id}"
            )

    async def bind_turn_locked(self, db, *, turn_epoch: int, origin: str) -> datetime:
        """Record which turn this run serves, in the transaction that starts it.

        The caller (``question.runtime.start_run``) holds the owned Session
        lock and has admitted the run at ``turn_epoch``; this takes the Driver
        row next, in the global Session -> Driver order. Matching no row is a
        lost lease, and the caller's transaction rolls back with it. Returns
        the lease's expiry, which the caller mirrors onto the execution row.
        It is the start's lease check: no check precedes it.
        """
        if self._lost:
            raise LeaseLostError(
                f"agent lease lost for {self.session_id} generation {self.generation}"
            )
        database_now = _database_now(db)
        result = await db.execute(
            update(AgentDriverState)
            .where(
                AgentDriverState.session_id == self.session_id,
                AgentDriverState.user_id == self.user_id,
                AgentDriverState.run_id == self.run_id,
                AgentDriverState.generation == self.generation,
                AgentDriverState.owner_id == self.owner_id,
                AgentDriverState.phase != "idle",
                AgentDriverState.lease_expires_at.is_not(None),
                AgentDriverState.lease_expires_at > database_now,
            )
            .values(turn_epoch=turn_epoch, run_origin=origin, run_progress=False)
            .returning(AgentDriverState.lease_expires_at)
            .execution_options(synchronize_session=False)
        )
        expiry = result.scalar_one_or_none()
        result.close()
        if expiry is None:
            self._lost = True
            self.abort.set()
            raise LeaseLostError(
                f"agent lease lost for {self.session_id} generation {self.generation}"
            )
        return expiry

    async def release(self, *, session_status: str | None = None, ending=None) -> bool:
        """Release exactly this still-live generation.

        Once the database lease expires, its identity becomes a durable recovery
        marker.  The old owner must not erase that marker while a reaper is
        snapshotting or repairing it.  A failed transaction deliberately leaves
        the local lease open (with its monitor stopped) so the caller's finalizer
        can retry or convert the identity into an expired recovery marker.

        ``ending`` (``question.runtime.RunEnd``) is how the run ended: the
        same transaction settles the turn the run served and sets the
        session's status from it (``question.runtime.settle_run_locked``),
        which takes precedence over ``session_status``. With ``ending``, the
        release publishes the status it wrote and tells the run's end after
        commit; matching nothing means another owner or recovery ends the run.
        """
        async with self._settle_lock:
            if self._closed:
                return False
            # Revoke execution-plane receipts before the database settlement.
            # Child tasks inherit ContextVars, so one may otherwise issue a
            # request after the row commits idle but before ``_closed`` is set.
            # A failed commit deliberately keeps this fail-closed; callers may
            # retry settlement or preserve the durable marker, but must never
            # resume external effects from a quiescing generation.
            self._transport_revoked = True
            # Do not cancel while SQLAlchemy/aiosqlite is inside a connection
            # operation.  Cancellation invalidates an in-memory SQLite
            # connection (and in production can discard a pooled PostgreSQL
            # connection).
            await self.stop_monitor()

            settled = written = None
            # SQLite ignores SELECT ... FOR UPDATE. The in-process lock gives
            # desktop mode the same release/reserve serialization PostgreSQL
            # gets from row locks, while the database fence remains authority
            # across API workers.
            async with _session_lock(self.session_id):
                async with get_db_session() as db:
                    if ending is not None:
                        await _begin_turn_write(db)
                    # All paths that may touch both ownership rows use Session
                    # -> Driver order. Otherwise a release holding Driver while
                    # a prompt reservation holds Session can deadlock on
                    # PostgreSQL.
                    session = (
                        await db.execute(
                            select(SessionRow)
                            .where(
                                SessionRow.id == self.session_id,
                                SessionRow.user_id == self.user_id,
                            )
                            .with_for_update()
                        )
                    ).scalar_one_or_none()
                    facts = (await self._run_facts_locked(db)
                             if ending is not None and session is not None else None)
                    database_now = _database_now(db)
                    result = await db.execute(
                        update(AgentDriverState)
                        .where(
                            AgentDriverState.session_id == self.session_id,
                            AgentDriverState.user_id == self.user_id,
                            AgentDriverState.run_id == self.run_id,
                            AgentDriverState.generation == self.generation,
                            AgentDriverState.owner_id == self.owner_id,
                            AgentDriverState.phase != "idle",
                            AgentDriverState.lease_expires_at.is_not(None),
                            AgentDriverState.lease_expires_at > database_now,
                        )
                        .values(
                            run_id=None,
                            owner_id=None,
                            phase="idle",
                            trigger_message_id=None,
                            lease_expires_at=None,
                            abort_requested_at=None,
                            updated_at=database_now,
                            **_NO_RUN_FACTS,
                        )
                        .execution_options(synchronize_session=False)
                    )
                    matched = bool(result.rowcount)
                    result.close()
                    if matched and session is not None:
                        settled = await _settle_run_locked(db, session, ending, facts)
                        await run_released_locked(db, session, {
                            "run_id": self.run_id, "generation": self.generation})
                        written = _write_status(session, settled, session_status, database_now)

            # Marking the object closed before get_db_session exits used to
            # strand a live finalizing row when its commit failed.  Only a
            # successful context exit makes this local terminal state durable.
            self._closed = True
            self._retire_local_activity()
        await self._announce_end(ending, written, settled)
        return matched

    async def preserve_for_recovery(
        self,
        *,
        session_status: str | None = "error",
        ending=None,
    ) -> bool:
        """Stop locally and make this identity an immediately expired marker.

        Maintenance repair uses this on exceptions and cancellation. Clearing
        the row would lose the only durable pointer to an unfinished repair;
        preserving it lets the next periodic pass retry safely.

        ``ending`` settles the run's turn in the same transaction, as
        :meth:`release` does, and takes the turn off the marker: its recovery
        then repairs only the transcript. Without it, recovery's takeover ends
        the run (``question.runtime.end_expired_run_locked``) and its repair
        settles the turn from the marker's facts (``question.runtime.recover_turn_locked``).
        """
        settled = written = None
        async with self._settle_lock:
            if self._closed:
                return False
            self._transport_revoked = True
            await self.stop_monitor()
            try:
                async with _session_lock(self.session_id):
                    async with get_db_session() as db:
                        if ending is not None:
                            await _begin_turn_write(db)
                        session = (
                            await db.execute(
                                select(SessionRow)
                                .where(
                                    SessionRow.id == self.session_id,
                                    SessionRow.user_id == self.user_id,
                                )
                                .with_for_update()
                            )
                        ).scalar_one_or_none()
                        facts = (await self._run_facts_locked(db)
                                 if ending is not None and session is not None else None)
                        database_now = _database_now(db)
                        result = await db.execute(
                            update(AgentDriverState)
                            .where(
                                AgentDriverState.session_id == self.session_id,
                                AgentDriverState.user_id == self.user_id,
                                AgentDriverState.run_id == self.run_id,
                                AgentDriverState.generation == self.generation,
                                AgentDriverState.owner_id == self.owner_id,
                                AgentDriverState.phase != "idle",
                            )
                            .values(
                                lease_expires_at=database_now,
                                updated_at=database_now,
                                **({"turn_epoch": None} if ending is not None else {}),
                            )
                            .execution_options(synchronize_session=False)
                        )
                        matched = bool(result.rowcount)
                        result.close()
                        if matched and session is not None:
                            settled = await _settle_run_locked(db, session, ending, facts)
                            written = _write_status(session, settled, session_status, database_now)
            finally:
                # If the database is unavailable the existing deadline still
                # turns this exact identity into a recovery marker. Retire the
                # local fast path so waiters consult that durable state rather
                # than an unmonitored in-process activity forever.
                self._closed = True
                self._retire_local_activity()
        await self._announce_end(ending, written, settled)
        return matched

    async def _run_facts_locked(self, db):
        """This run's ``turn_epoch``, ``run_origin`` and ``run_progress``, locked before its row changes.

        The lock keeps a progress mark (which takes no Session lock) from
        landing between this read and the release or preservation.
        """
        result = await db.execute(
            select(AgentDriverState.turn_epoch, AgentDriverState.run_origin, AgentDriverState.run_progress)
            .where(
                AgentDriverState.session_id == self.session_id,
                AgentDriverState.user_id == self.user_id,
                AgentDriverState.run_id == self.run_id,
                AgentDriverState.generation == self.generation,
                AgentDriverState.owner_id == self.owner_id,
                AgentDriverState.phase != "idle",
            )
            .with_for_update()
        )
        facts = result.one_or_none()
        result.close()
        return facts

    async def _announce_end(self, ending, written: str | None, settled) -> None:
        """After a release or preservation with ``ending`` committed: its status, then the run's end."""
        if ending is None or written is None:
            return
        bus.publish(SESSION_STATUS, {
            "userId": self.user_id,
            "sessionId": self.session_id,
            "status": written,
            "generation": self.generation,
        })
        if settled is not None and settled[1]:
            from question import runtime
            # Only the transaction that ended the run gets here, so the end is told once.
            await runtime.run_ended(ending.ticket, failed=written == "error")

    def _retire_local_activity(self) -> None:
        clear_abort(self.session_id, self.abort)
        activity = _activities.get(self.session_id)
        if (
            activity is not None
            and activity.run_id == self.run_id
            and activity.generation == self.generation
        ):
            activity.idle.set()
            _activities.pop(self.session_id, None)


async def _begin_turn_write(db) -> None:
    """A release that settles a turn writes what ``question.runtime.transaction`` writes: take its SQLite fence."""
    from session.internal_parts import begin_session_write
    await begin_session_write(db)


async def _end_expired_run_locked(db, record) -> None:
    """End the dead run ``record`` names before a takeover clears its facts (``question.runtime.end_expired_run_locked``)."""
    from question import runtime
    await runtime.end_expired_run_locked(db, record)


async def _settle_run_locked(db, session, ending, facts):
    """Settle ``ending``'s turn (``question.runtime.settle_run_locked``) from the run's Driver facts, or None."""
    if ending is None or facts is None:
        return None
    from question import runtime
    return await runtime.settle_run_locked(db, session, ending, turn_epoch=facts.turn_epoch,
                                           origin=facts.run_origin, progress=bool(facts.run_progress))


def _write_status(session, settled, session_status: str | None, database_now) -> str | None:
    """Set the session's status a release or preservation ends with; the settled one wins."""
    status = settled[0] if settled is not None else session_status
    if status is not None:
        session.status = status
        session.updated_at = database_now
    return status


def _activate_local_lease(
    *,
    session_id: str,
    user_id: str,
    run_id: str,
    generation: int,
    lease_expires_at: datetime,
) -> RunLease:
    """Publish a committed database claim into this process's fast path."""
    previous = _activities.get(session_id)
    if previous is not None:
        # Its database writes are fenced out. Nudge the stale local coroutine
        # so it converges without waiting for another heartbeat boundary.
        previous.abort.set()
    abort = register_run(session_id, run_id)
    _activities[session_id] = _LocalActivity(run_id, generation, abort)
    lease = RunLease(
        session_id=session_id,
        user_id=user_id,
        run_id=run_id,
        generation=generation,
        owner_id=WORKER_ID,
        abort=abort,
        _lease_expires_at=_aware(lease_expires_at),
    )
    lease.start_monitor()
    return lease


def _publish_reserved_status(session_id: str, user_id: str, generation: int) -> None:
    """Announce the busy revision immediately after its reservation commits."""
    bus.publish(
        SESSION_STATUS,
        {
            "userId": user_id,
            "sessionId": session_id,
            "status": "busy",
            "generation": generation,
        },
    )


async def reserve_run(
    session_id: str,
    user_id: str,
    *,
    run_id: str | None = None,
    trigger_message_id: str | None = None,
    initial_phase: str = "reserved",
    claims: Sequence[Claim] = (),
) -> RunLease:
    """Synchronously reserve the running phase before any background wake.

    ``claims`` are plugin tokens for this reservation (``agent.extensions.Claim``):
    the hold checks read them inside the transaction (a Task resume command is
    exempt from its own Task's "resuming" hold; an unlinked prompt route refuses
    a linked conversation), and the run participants consume them after the
    driver state is written. Only a reservation that starts ``reserved`` takes any,
    and one carrying a claim that no registered check or participant carries out
    is refused before anything is written (``UnhandledClaim``).
    """
    if initial_phase not in {"reserved", "running", "finalizing"}:
        raise ValueError(f"invalid initial agent phase: {initial_phase}")
    claims = tuple(claims)
    if claims and initial_phase != "reserved":
        raise ValueError("A claimed reservation must reserve before running")
    require_handled_claims(claims)
    async with _agent_quota_transaction(
        user_id,
        session_id=session_id,
    ) as db:
        session_result = await db.execute(
            select(SessionRow)
            .where(
                SessionRow.id == session_id,
                SessionRow.user_id == user_id,
                SessionRow.is_deleted.is_(False),
            )
            .with_for_update()
        )
        session = session_result.scalar_one_or_none()
        session_result.close()
        if session is None:
            raise LookupError(f"session {session_id} not found")

        if initial_phase != "finalizing":
            # Session row locked above, driver state below: the hold checks
            # lock only their own rows in between (docs/kernel-refactor/plugin-interfaces.md).
            await require_unheld_locked(db, session, HoldPoint.RUN_RESERVE, lock=True, claims=claims)

        state_result = await db.execute(
            select(AgentDriverState)
            .where(AgentDriverState.session_id == session_id)
            .with_for_update()
        )
        state = state_result.scalar_one_or_none()
        state_result.close()
        # Read the database clock only after both ownership rows are
        # locked. A worker that waited behind another transaction must not
        # decide liveness using a timestamp captured before that wait.
        clock_result = await db.execute(select(_database_now(db)))
        now = _aware(clock_result.scalar_one())
        clock_result.close()
        assert now is not None
        if state is not None and _is_live(state, now):
            raise DriverBusyError(session_id, state.run_id, state.generation)
        if state is not None and state.phase != "idle":
            # Never let a user prompt (or another generic caller) erase an
            # expired run identity.  Recovery must first claim this exact
            # marker and repair/replay it according to its durable phase.
            raise DriverRecoveryRequiredError(
                RecoveredDriver(
                    session_id=state.session_id,
                    user_id=state.user_id,
                    run_id=state.run_id,
                    generation=state.generation,
                    phase=state.phase,
                    trigger_message_id=state.trigger_message_id,
                    abort_requested=state.abort_requested_at is not None,
                    turn_epoch=state.turn_epoch,
                    run_origin=state.run_origin,
                    run_progress=bool(state.run_progress),
                )
            )

        await _enforce_agent_quota_locked(
            db,
            session_id=session_id,
            user_id=user_id,
        )

        generation = (state.generation if state is not None else 0) + 1
        actual_run_id = run_id or uuid.uuid4().hex
        expiry = now + timedelta(seconds=LEASE_SECONDS)
        if state is None:
            state = AgentDriverState(
                session_id=session_id,
                user_id=user_id,
                generation=generation,
                run_id=actual_run_id,
                owner_id=WORKER_ID,
                phase=initial_phase,
                trigger_message_id=trigger_message_id,
                lease_expires_at=expiry,
                abort_requested_at=None,
                started_at=now,
                updated_at=now,
                **_NO_RUN_FACTS,
            )
            db.add(state)
        else:
            state.user_id = user_id
            state.generation = generation
            state.run_id = actual_run_id
            state.owner_id = WORKER_ID
            state.phase = initial_phase
            state.trigger_message_id = trigger_message_id
            state.lease_expires_at = expiry
            state.abort_requested_at = None
            state.started_at = now
            state.updated_at = now
            _clear_run_facts(state)
        # Reserve the public busy read model in the same transaction.  The
        # loop publishes the WebSocket event after it takes over.
        session.status = "busy"
        session.updated_at = now
        await db.flush()

        await run_reserved_locked(db, session, state, claims)

    _publish_reserved_status(session_id, user_id, generation)
    return _activate_local_lease(
        session_id=session_id,
        user_id=user_id,
        run_id=actual_run_id,
        generation=generation,
        lease_expires_at=expiry,
    )


async def reserve_recovered_run(
    record: RecoveredDriver,
    *,
    initial_phase: str,
) -> RunLease:
    """Take over exactly one still-expired durable recovery marker.

    Unlike :func:`reserve_run`, this is not allowed to claim whatever state is
    current.  A user prompt or another reaper may have advanced the Session
    after the snapshot; in that case the old recovery work is stale and must
    not replay or repair beneath the newer generation.
    """
    if initial_phase not in {"reserved", "finalizing"}:
        raise ValueError(f"invalid recovery phase: {initial_phase}")
    # Exact recovery preserves the prior logical work identity, but turning an
    # expired marker live again still consumes a provider-capable slot. It uses
    # the same quota transaction as ordinary admission so a full cluster leaves
    # the marker untouched for the next recovery pass.
    async with _agent_quota_transaction(
        record.user_id,
        session_id=record.session_id,
    ) as db:
        session_result = await db.execute(
            select(SessionRow)
            .where(
                SessionRow.id == record.session_id,
                SessionRow.user_id == record.user_id,
                SessionRow.is_deleted.is_(False),
            )
            .with_for_update()
        )
        session = session_result.scalar_one_or_none()
        session_result.close()
        if session is None:
            raise LookupError(f"session {record.session_id} not found")

        if initial_phase != "finalizing":
            await require_unheld_locked(db, session, HoldPoint.RUN_RECOVER, lock=True)

        state_result = await db.execute(
            select(AgentDriverState)
            .where(AgentDriverState.session_id == record.session_id)
            .with_for_update()
        )
        state = state_result.scalar_one_or_none()
        state_result.close()
        clock_result = await db.execute(select(_database_now(db)))
        now = _aware(clock_result.scalar_one())
        clock_result.close()
        assert now is not None
        expiry = _aware(state.lease_expires_at) if state is not None else None
        exact_expired_marker = bool(
            state is not None
            and state.user_id == record.user_id
            and state.run_id == record.run_id
            and state.generation == record.generation
            and state.phase == record.phase
            and state.trigger_message_id == record.trigger_message_id
            and state.phase != "idle"
            and expiry is not None
            and expiry <= now
        )
        if not exact_expired_marker:
            raise StaleRecoveryError(
                f"recovery marker changed for session {record.session_id}"
            )

        if initial_phase == "reserved" and state.abort_requested_at is not None:
            # A preemption may commit after the reaper inspected this exact
            # marker. An interrupted reservation only permits tail settlement.
            raise DriverRecoveryRequiredError(record)

        await _enforce_agent_quota_locked(
            db,
            session_id=record.session_id,
            user_id=record.user_id,
        )

        generation = record.generation + 1
        actual_run_id = uuid.uuid4().hex
        state.generation = generation
        state.run_id = actual_run_id
        state.owner_id = WORKER_ID
        state.phase = initial_phase
        state.trigger_message_id = record.trigger_message_id
        new_expiry = now + timedelta(seconds=LEASE_SECONDS)
        state.lease_expires_at = new_expiry
        state.abort_requested_at = None
        state.started_at = now
        state.updated_at = now
        # The dead run ends before its facts go, whatever follows the takeover;
        # a replayed prompt names its turn again when its run starts.
        await _end_expired_run_locked(db, record)
        _clear_run_facts(state)
        session.status = "busy"
        session.updated_at = now
        await db.flush()

        if initial_phase == "reserved":
            from session.event_append import append_agent_event_locked, ensure_surface_seed_locked
            await ensure_surface_seed_locked(db, session)
            await append_agent_event_locked(db, session, kind="turn.recovered",
                payload={"trigger_message_id": record.trigger_message_id,
                    "from_run_id": record.run_id, "from_generation": record.generation},
                run_fence=(session.id, state.run_id, state.generation), turn_id=record.trigger_message_id)
            await run_recovered_locked(db, session, state, record)

    _publish_reserved_status(record.session_id, record.user_id, generation)
    return _activate_local_lease(
        session_id=record.session_id,
        user_id=record.user_id,
        run_id=actual_run_id,
        generation=generation,
        lease_expires_at=new_expiry,
    )


async def reserve_aborted_run_settlement(
    session_id: str,
    user_id: str,
    *,
    settled_run_id: str,
    settled_generation: int,
) -> RunLease:
    """Claim maintenance immediately after one exact run released.

    Interruption bookkeeping is part of the run it describes.  It must not
    append a synthetic marker or rewrite the todo store after a replacement
    prompt has already reserved a newer generation.  The old owner clears its
    ``run_id`` when it releases, so the exact hand-off boundary is the idle row
    at ``settled_generation``.  Advancing that row to a short-lived
    ``finalizing`` generation serializes the bookkeeping with all prompt and
    recovery claims.

    ``settled_run_id`` is intentionally required even though a normal release
    clears it from the row.  Callers may only obtain it from the live target
    they actually aborted; accepting only a generation would make accidental
    cross-run settlement too easy at the API boundary.
    """
    if not settled_run_id:
        raise ValueError("aborted-run settlement requires a run_id")
    # This exact idle→finalizing handoff completes an already admitted run. It
    # is quota-continuation (not user work), but participates in the same locks
    # and becomes visible to subsequent admission counts while live.
    async with _agent_quota_transaction(
        user_id,
        session_id=session_id,
    ) as db:
        session_result = await db.execute(
            select(SessionRow)
            .where(
                SessionRow.id == session_id,
                SessionRow.user_id == user_id,
                SessionRow.is_deleted.is_(False),
            )
            .with_for_update()
        )
        session = session_result.scalar_one_or_none()
        session_result.close()
        if session is None:
            raise LookupError(f"session {session_id} not found")

        state_result = await db.execute(
            select(AgentDriverState)
            .where(AgentDriverState.session_id == session_id)
            .with_for_update()
        )
        state = state_result.scalar_one_or_none()
        state_result.close()
        exact_settled_generation = bool(
            state is not None
            and state.user_id == user_id
            and state.generation == settled_generation
            and state.phase == "idle"
            and state.run_id is None
            and state.owner_id is None
            and state.trigger_message_id is None
            and state.lease_expires_at is None
        )
        if not exact_settled_generation:
            raise StaleRecoveryError(
                f"aborted run changed before settlement for session {session_id}"
            )

        clock_result = await db.execute(select(_database_now(db)))
        now = _aware(clock_result.scalar_one())
        clock_result.close()
        assert now is not None
        generation = settled_generation + 1
        actual_run_id = uuid.uuid4().hex
        state.generation = generation
        state.run_id = actual_run_id
        state.owner_id = WORKER_ID
        state.phase = "finalizing"
        state.trigger_message_id = None
        expiry = now + timedelta(seconds=LEASE_SECONDS)
        state.lease_expires_at = expiry
        state.abort_requested_at = None
        state.started_at = now
        state.updated_at = now
        _clear_run_facts(state)
        session.status = "busy"
        session.updated_at = now
        await db.flush()

    _publish_reserved_status(session_id, user_id, generation)
    return _activate_local_lease(
        session_id=session_id,
        user_id=user_id,
        run_id=actual_run_id,
        generation=generation,
        lease_expires_at=expiry,
    )


async def mark_run_abort_locked(db, session_id: str, user_id: str, *,
                                run_id: str | None = None, generation: int | None = None,
                                include_expired: bool = False):
    """Mark a generation in the caller's transaction, including a superseded recovery marker when requested."""
    now = _database_now(db)
    target = update(AgentDriverState).where(
        AgentDriverState.session_id == session_id, AgentDriverState.user_id == user_id,
        AgentDriverState.phase != "idle", AgentDriverState.lease_expires_at.is_not(None),
    )
    if not include_expired:
        target = target.where(AgentDriverState.lease_expires_at > now)
    if run_id is not None:
        target = target.where(AgentDriverState.run_id == run_id, AgentDriverState.generation == generation)
    result = await db.execute(target.values(abort_requested_at=now, updated_at=now)
                              .returning(AgentDriverState.run_id, AgentDriverState.generation)
                              .execution_options(synchronize_session=False))
    return result.one_or_none()


async def request_abort(
    session_id: str,
    user_id: str,
    *,
    expected_run_id: str | None = None,
    expected_generation: int | None = None,
    reason: str | None = None,
) -> bool:
    """Persist a stop request, optionally fenced to one exact generation.

    Interactive stop keeps its historical "current or imminently starting"
    semantics. Durable child ownership always supplies both expected fields:
    an old activation must never abort a replacement generation that reused
    the same Session.
    """
    exact = expected_run_id is not None or expected_generation is not None
    if exact and (expected_run_id is None or expected_generation is None):
        raise ValueError("exact abort requires run_id and generation")
    if not exact:
        trigger_abort(session_id)
    report_stopped = False
    async with get_db_session() as db:
        stopped_session = None
        if reason == "user_stop":
            # Report stop, canonical terminal and Question revocation must
            # commit with the stop intent. Otherwise a crash in the API's
            # subsequent wait/cancel path can replay a stopped report.
            from session.internal_parts import begin_session_write
            await begin_session_write(db)
            stopped_session = await db.scalar(select(SessionRow).where(
                SessionRow.id == session_id, SessionRow.user_id == user_id,
                SessionRow.is_deleted.is_(False),
            ).with_for_update())
            if stopped_session is None:
                return False
        matched = await mark_run_abort_locked(db, session_id, user_id, run_id=expected_run_id,
                                              generation=expected_generation) is not None
        if matched and stopped_session is not None:
            # A run participant may close the stopped run itself in this transaction
            # (the assistant's report run); the stop then ends that run here.
            target_run = await run_cancel_requested_locked(db, stopped_session, expected_run_id=expected_run_id)
            if target_run is not None:
                from question import runtime
                execution = await runtime.execution_locked(db, session_id, user_id)
                hold = await driver_hold_locked(db, session_id)
                if hold is None or hold.serving_run_id in {None, target_run}:
                    rows = await runtime.invalidate_locked(db, execution, "cancelled")
                    runtime.after_commit(db, lambda: runtime.publish_invalidated(rows))
                # A reserved report may not have a Question ticket yet. Its
                # exact local Driver still needs the committed abort signal.
                runtime.after_commit(db, lambda: runtime.revoke(target_run, "cancelled"))
                stopped_session.status = "idle"
                report_stopped = True
    if report_stopped:
        await runtime.publish_status(session_id, user_id, "idle")
    if exact and matched:
        # Do not use trigger_abort(): between the committed CAS and this local
        # nudge, a replacement generation may have registered a new signal.
        # Remote owners observe abort_requested_at; the local fast path is set
        # only when it still represents the exact row updated above.
        activity = _activities.get(session_id)
        if (
            activity is not None
            and activity.run_id == expected_run_id
            and activity.generation == expected_generation
        ):
            activity.abort.set()
    return matched


async def wait_for_idle(session_id: str, *, timeout: float = 15.0) -> bool:
    """Wait for the current activity generation, including any replacement."""
    deadline = time.monotonic() + timeout
    while True:
        activity = _activities.get(session_id)
        if activity is not None and not activity.idle.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(
                    activity.idle.wait(), timeout=min(remaining, 0.25)
                )
            except asyncio.TimeoutError:
                pass
            # Loop rather than returning: a new generation may have replaced
            # the one whose idle event just fired.
            continue

        async with get_db_session() as db:
            database_now = _database_now(db)
            result = await db.execute(
                select(AgentDriverState.session_id)
                .where(
                    AgentDriverState.session_id == session_id,
                    AgentDriverState.phase != "idle",
                    AgentDriverState.run_id.is_not(None),
                    AgentDriverState.lease_expires_at.is_not(None),
                    AgentDriverState.lease_expires_at > database_now,
                )
                .limit(1)
            )
            is_live = result.scalar_one_or_none() is not None
            result.close()
        if not is_live:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(ABORT_POLL_SECONDS, remaining))


async def wait_for_generation_end(
    session_id: str,
    *,
    run_id: str,
    generation: int,
    timeout: float = 15.0,
) -> bool:
    """Wait only for the named generation, never for its replacement.

    Prompt preemptors deliberately race.  A waiter for generation N must be
    released when N ends even if another request has already claimed N+1;
    waiting for the whole Session to become idle lets stale cleanup drift into
    that replacement turn.
    """
    deadline = time.monotonic() + timeout
    while True:
        activity = _activities.get(session_id)
        if (
            activity is not None
            and activity.run_id == run_id
            and activity.generation == generation
            and not activity.idle.is_set()
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            try:
                await asyncio.wait_for(
                    activity.idle.wait(),
                    timeout=min(remaining, 0.25),
                )
            except asyncio.TimeoutError:
                pass
            continue

        async with get_db_session() as db:
            database_now = _database_now(db)
            result = await db.execute(
                select(AgentDriverState.session_id)
                .where(
                    AgentDriverState.session_id == session_id,
                    AgentDriverState.run_id == run_id,
                    AgentDriverState.generation == generation,
                    AgentDriverState.phase != "idle",
                    AgentDriverState.lease_expires_at.is_not(None),
                    AgentDriverState.lease_expires_at > database_now,
                )
                .limit(1)
            )
            is_live = result.scalar_one_or_none() is not None
            result.close()
        if not is_live:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(ABORT_POLL_SECONDS, remaining))


async def get_driver_state(session_id: str) -> AgentDriverState | None:
    async with get_db_session() as db:
        result = await db.execute(
            select(AgentDriverState).where(AgentDriverState.session_id == session_id)
        )
        state = result.scalar_one_or_none()
        result.close()
        return state


async def recover_expired_driver_records() -> list[RecoveredDriver]:
    """Snapshot expired owners and preserve their identity as recovery markers."""
    async with get_db_session() as db:
        # Reservation consistently locks Session before Driver. Periodic
        # recovery follows the same order to avoid a PostgreSQL deadlock with a
        # user prompt that is taking over an expired generation.
        candidate_result = await db.execute(
            select(AgentDriverState.session_id)
            .where(
                AgentDriverState.phase != "idle",
                AgentDriverState.lease_expires_at.is_not(None),
                AgentDriverState.lease_expires_at <= _database_now(db),
            )
            .order_by(AgentDriverState.session_id)
        )
        candidate_ids = list(candidate_result.scalars().all())
        candidate_result.close()
        if not candidate_ids:
            return []

        sessions = list(
            (
                await db.execute(
                    select(SessionRow)
                    .where(SessionRow.id.in_(candidate_ids))
                    .order_by(SessionRow.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        states = list(
            (
                await db.execute(
                    select(AgentDriverState)
                    .where(
                        AgentDriverState.session_id.in_(candidate_ids),
                        AgentDriverState.phase != "idle",
                        AgentDriverState.lease_expires_at.is_not(None),
                        AgentDriverState.lease_expires_at <= _database_now(db),
                    )
                    .order_by(AgentDriverState.session_id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        clock_result = await db.execute(select(_database_now(db)))
        now = _aware(clock_result.scalar_one())
        clock_result.close()
        assert now is not None
        recovered = [
            RecoveredDriver(
                session_id=state.session_id,
                user_id=state.user_id,
                run_id=state.run_id,
                generation=state.generation,
                phase=state.phase,
                trigger_message_id=state.trigger_message_id,
                abort_requested=state.abort_requested_at is not None,
                turn_epoch=state.turn_epoch,
                run_origin=state.run_origin,
                run_progress=bool(state.run_progress),
            )
            for state in states
        ]
        recovered_ids = {record.session_id for record in recovered}
        for state in states:
            # Keep run/generation/phase/trigger/expiry intact. If this process
            # dies before repair, the next sweep can rediscover the same marker.
            state.updated_at = now
        for session in sessions:
            if session.id in recovered_ids:
                session.status = "error"
                session.updated_at = now
        return recovered
