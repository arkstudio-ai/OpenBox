"""Startup recovery: close interrupted runs and replay missed jobs.

Called once during CronService.start() before the timer is armed.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core.log import create_logger

log = create_logger("cron.recovery")


async def recover_on_startup() -> None:
    """Full startup recovery sequence.

    Running markers are left alone: another live process may own them. A
    marker whose lease lapsed is taken over by the next claim, which closes
    the dead run's record (cron.timer._claim_job).
    """
    log.info("Running cron startup recovery...")

    from db.base import get_db_session
    async with get_db_session() as db:
        interrupted = await close_dead_runs_locked(db, datetime.now(timezone.utc))
    missed_count = await _replay_missed_jobs()

    log.info(
        f"Recovery complete: {interrupted} interrupted run(s) closed, "
        f"{missed_count} missed jobs replayed"
    )


async def close_dead_runs_locked(db, now, *, job_id: str | None = None) -> int:
    """Close legacy run records no live process is executing, in the caller's transaction.

    A run is dead when its job holds no live lease: the marker is gone or
    lapsed (crash, lost worker). Runs of a job whose lease is live belong to
    the process renewing it, possibly another replica.
    """
    from db.models.cron import CronJob, CronRun
    from sqlalchemy import and_, exists, select, update
    from cron.types import RUNNING_LEASE_MS

    live = exists(select(CronJob.id).where(
        CronJob.id == CronRun.job_id,
        CronJob.running_at >= now - timedelta(milliseconds=RUNNING_LEASE_MS)))
    dead = and_(CronRun.status == "running", CronRun.assistant_task_id.is_(None), ~live,
                *([CronRun.job_id == job_id] if job_id else []))

    from trajectory import TraceContext, enabled, record
    # The rows are read only to report their runs; the facts wait for the commit.
    interrupted = (await db.scalars(select(CronRun).where(dead))).all() if enabled() else []
    result = await db.execute(update(CronRun).where(dead).values(
        status="error", error_message="Server restarted during execution", ended_at=now,
    ).execution_options(synchronize_session=False))
    for run in interrupted:
        context = TraceContext.parse(run.trace_context) if run.trace_context else None
        if context is not None:
            await record("job.finished", {"job_id": run.id, "status": "unknown",
                "reason": "process_restarted", "last_known_status": "running"}, context=context, db=db,
                event_id=f"cron:{run.id}:interrupted")
            await record("recording.gap", {"job_id": run.id, "reason": "process_restarted",
                "result_availability": "unknown"}, context=context, db=db)
    if result.rowcount > 0:
        log.warning(f"Marked {result.rowcount} interrupted cron run(s) as error")
    return result.rowcount


async def _replay_missed_jobs() -> int:
    """Detect and replay missed cron jobs (one execution per missed job, not per slot).

    A job is "missed" if: enabled, next_run_at < now, and last_run_at < next_run_at.

    A run that is missed by more than the staleness window is rescheduled to
    its next natural slot instead: a "morning report" fired at 11 pm after a
    long outage is worse than no report, and each replay costs a full agent
    run on the shared sandbox.
    """
    from core.config import get_config
    from db.base import get_db_session
    from db.models.cron import CronJob
    from sqlalchemy import select, update
    from cron.schedule import apply_stagger, compute_next_run_at, schedule_from_dict

    now = datetime.now(timezone.utc)
    max_age = timedelta(seconds=get_config().cron_missed_run_max_age_seconds)
    replayed = 0
    rescheduled = 0

    async with get_db_session() as db:
        result = await db.execute(
            select(CronJob).where(
                CronJob.enabled == True,
                CronJob.assistant_session_id.is_(None),
                CronJob.is_deleted == False,
                CronJob.next_run_at < now,
                CronJob.running_at.is_(None),
            )
        )
        candidates = result.scalars().all()

    from cron.schedule import as_aware_utc

    for job in candidates:
        # Check if it was actually missed (last_run_at < next_run_at)
        if job.last_run_at and job.next_run_at:
            if job.last_run_at >= job.next_run_at:
                continue  # Already ran for this slot

        due_at = as_aware_utc(job.next_run_at)
        overdue = now - due_at if due_at else timedelta(0)
        if overdue > max_age:
            sobj = schedule_from_dict(job.schedule)
            next_run = (
                apply_stagger(compute_next_run_at(sobj, now), sobj, job.id)
                if sobj
                else None
            )
            values: dict = {"next_run_at": next_run, "updated_at": now}
            if next_run is None:
                # One-shot whose moment has passed: park it disabled for
                # inspection rather than leaving it enabled with no schedule.
                values["enabled"] = False
                values["last_error"] = "Missed one-shot run (server was down); disabled"
            async with get_db_session() as db:
                await db.execute(
                    update(CronJob)
                    .where(CronJob.id == job.id)
                    .values(**values)
                )
            log.info(
                f"Missed job {job.id} ({job.name}) was due {overdue} ago — "
                f"rescheduled to {next_run} instead of replaying"
            )
            rescheduled += 1
            continue

        log.info(f"Replaying missed job {job.id} ({job.name}), was due at {job.next_run_at}")

        # Don't execute here — just mark it as due so the timer picks it up.
        # The next on_timer tick will collect and execute it.
        # This avoids blocking startup with potentially long-running jobs.
        replayed += 1

    if rescheduled:
        log.info(f"Rescheduled {rescheduled} stale missed job(s)")
    return replayed
