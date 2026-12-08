"""Runs started the way ``agent.loop`` starts them: under a reserved Driver lease.

``question.runtime.start_run`` admits a run that already holds the session's
Driver lease, the run's only lease (docs/plans/run-single-lease.md). Tests that
drive the runtime without the loop reserve that lease here, end the run the
way the loop's finalizer does (settle the turn, then release the lease), and
recover a lapsed lease the way the recovery services do after a crash.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import update

import db.base as database
from agent.driver import DriverBusyError, RunLease, reserve_run
from db.models.agent_driver import AgentDriverState
from db.models.question import SessionExecution
from question import runtime

_leases: dict[str, RunLease] = {}


async def start_run(session_id: str, user_id: str, *, expected_generation: int | None = None,
                    monitor: bool = False):
    """Reserve the Driver lease and admit its run, or None when either refuses (``agent.loop._open_run``).

    The lease's monitor stays off unless ``monitor``: a test drives the
    boundaries itself, and its statement counts see only those.
    """
    try:
        lease = await reserve_run(session_id, user_id, initial_phase="running")
    except DriverBusyError:
        return None
    if not monitor:
        await lease.stop_monitor()
    ticket = await runtime.start_run(session_id, user_id, driver_lease=lease,
                                     expected_generation=expected_generation)
    if ticket is None:
        await lease.release(session_status=await runtime.resting_status(session_id, user_id))
        return None
    _leases[ticket.run_id] = lease
    return ticket


def lease_of(ticket) -> RunLease:
    """The Driver lease ``start_run`` reserved for ``ticket``'s run."""
    return _leases[ticket.run_id]


async def finish_run(ticket, **outcome) -> None:
    """End the run as the loop does: settle its turn with ``outcome``, then release its lease."""
    await runtime.finish_run(ticket, **outcome)
    lease = _leases.pop(ticket.run_id, None)
    if lease is not None:
        await lease.release()


async def expire_lease(session_id: str = "s1") -> None:
    """Let the session's run lease lapse, as when its process died."""
    for lease in [lease for lease in _leases.values() if lease.session_id == session_id]:
        await lease.stop_monitor()
    expired = runtime.now() - timedelta(seconds=1)
    async with database.get_db_session() as db:
        await db.execute(update(AgentDriverState).where(
            AgentDriverState.session_id == session_id, AgentDriverState.phase != "idle",
        ).values(lease_expires_at=expired))
        # The execution row's mirror, for the expired-run recovery that still reads it.
        await db.execute(update(SessionExecution).where(
            SessionExecution.session_id == session_id, SessionExecution.run_id.is_not(None),
        ).values(lease_until=expired))


async def recover_expired() -> None:
    """Recover every run whose lease lapsed: the Driver recovery, then the expired-run recovery."""
    from agent.driver import recover_expired_driver_records
    from agent.recovery import repair_expired_sessions
    await repair_expired_sessions(await recover_expired_driver_records())
    await runtime.recover_expired_runs()


async def make_progress(ticket) -> None:
    """Pass a model request's boundary: the run is past its first side effect and may not be replayed."""
    await lease_of(ticket).assert_current(progress=True)
    await runtime.still_current(ticket, progress=True)
