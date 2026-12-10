"""Timer-based job scheduler — translated from OpenClaw's timer.ts.

Core loop: arm_timer → on_timer → collect_runnable → execute → apply_result → re-arm.
"""
from __future__ import annotations

import asyncio
import contextvars
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any

from core.log import create_logger
from cron.types import (
    BACKOFF_SCHEDULE_MS, DUE_RETRY_MS, MAX_TIMER_DELAY_MS, MIN_REFIRE_GAP_MS,
    RUNNING_LEASE_MS, RUNNING_RENEW_MS, SERVER_SHUTDOWN, TRANSIENT_PATTERNS,
)
from cron import internal_tasks

log = create_logger("cron.timer")
# The scheduler whose claimed job the current task executes (see shutting_down).
_running_for: contextvars.ContextVar["TimerState | None"] = contextvars.ContextVar("cron_running_for", default=None)


@dataclass
class JobClaim:
    """This process's hold on a legacy job it claimed: the ``running_at`` it last wrote.

    That value is the claim's token. Renewal moves it, and renewal and the
    write-back both require it unchanged, so a process whose lease lapsed
    while another process took the job over can neither extend nor clear the
    new holder's lease, nor apply its result over the new run's.
    """

    job_id: str
    running_at: datetime


class TimerState:
    """Mutable state for the timer loop."""

    def __init__(self):
        self.running = False
        self.stopping = False
        self.timer_handle: asyncio.TimerHandle | None = None
        self.watchdog_handle: asyncio.TimerHandle | None = None
        self.last_tick_at_ms: int | None = None
        # This process's claimed runs. A tick only starts them, so a long job
        # never holds up the next tick's dispatch and maintenance.
        self.jobs: dict[str, asyncio.Task] = {}

        # Callback (injected by CronService)
        self.execute_job: Any = None  # async (job_row) -> dict


def arm_timer(state: TimerState) -> None:
    """Schedule the next timer tick based on earliest due job."""
    _cancel_timer(state)

    loop = asyncio.get_event_loop()
    if loop.is_closed():
        return

    loop.create_task(_arm_timer_async(state))


async def _arm_timer_async(state: TimerState) -> None:
    """Async helper for arm_timer — needs DB access."""
    try:
        _schedule_tick(state, await _find_next_wake_ms(state))
    except Exception as e:
        log.error(f"arm_timer error: {e}")
        # Fallback: retry in 60s
        loop = asyncio.get_event_loop()
        if not loop.is_closed():
            state.timer_handle = loop.call_later(60, lambda: loop.create_task(on_timer(state)))


async def on_timer(state: TimerState) -> None:
    """Main timer tick: dispatch due work, start claimed jobs, run maintenance."""
    if state.stopping:
        return
    if state.running:
        _arm_watchdog(state)
        return

    state.running = True
    state.last_tick_at_ms = _now_ms()
    _arm_watchdog(state)
    from cron.warmup import WARMUP_LEAD_TIME_MS

    # One read decides what this tick does: an idle tick touches no other
    # job query and re-arms from the same value.
    wake, due, near = None, True, True
    try:
        wake = await _find_next_wake_ms(state)
        due = wake is not None and wake <= state.last_tick_at_ms
        near = wake is not None and wake <= state.last_tick_at_ms + WARMUP_LEAD_TIME_MS
        if due:
            from assistant.schedule_runs import dispatch_due_schedules
            await dispatch_due_schedules()
        try:
            from assistant.briefing import dispatch_due_briefings
            await dispatch_due_briefings()
        except Exception as exc:  # a briefing never holds up scheduled jobs
            log.error(f"daily briefing dispatch error: {exc}")
        # Claim jobs atomically: a conditional per-row UPDATE means a second
        # scheduler (another replica, or a manual run racing the timer) loses
        # the claim instead of executing the same job twice. Each claim also
        # applies the shared caps, so claimed jobs can all start now.
        if due:
            for job in await _collect_runnable_jobs(state):
                if job["id"] not in state.jobs and (claim := await _claim_job(job["id"])):
                    start_job(state, job, claim)

    except Exception as e:
        log.error(f"on_timer error: {e}")
    finally:
        # Piggyback maintenance tasks on timer tick
        try:
            from cron.reaper import sweep_if_due
            await sweep_if_due()
        except Exception as e:
            log.debug(f"Reaper sweep error: {e}")

        if near:
            try:
                from cron.warmup import check_warmup
                await check_warmup()
            except Exception as e:
                log.debug(f"Warmup check error: {e}")

        try:
            from video.job_recovery import sweep_if_due as video_sweep_if_due
            await video_sweep_if_due()
        except Exception as e:
            log.debug(f"Video job recovery sweep error: {e}")

        await internal_tasks.tick()

        state.running = False
        if state.stopping:
            pass
        elif due:  # dispatch moved next runs (or the read failed): read again
            arm_timer(state)
        else:
            _schedule_tick(state, wake)


def start_job(state: TimerState, job: dict, claim: JobClaim, *, manual: bool = False) -> asyncio.Task:
    """Run a job this process has claimed as a tracked background task."""
    task = asyncio.get_running_loop().create_task(_run_claimed(state, job, claim, manual=manual),
                                                  name=f"cron-job:{job['id']}")
    state.jobs[job["id"]] = task

    def forget(done):
        if state.jobs.get(job["id"]) is done:
            del state.jobs[job["id"]]

    task.add_done_callback(forget)
    return task


def shutting_down() -> bool:
    """Whether the scheduler running the current job is stopping (a restart, not a failure)."""
    state = _running_for.get()
    return state is not None and state.stopping


async def _run_claimed(state: TimerState, job: dict, claim: JobClaim, *, manual: bool) -> None:
    job_id = job["id"]
    _running_for.set(state)
    ended = asyncio.Event()
    renewal = asyncio.get_running_loop().create_task(_renew_claim(claim, ended))
    start = time.time()
    try:
        if state.execute_job:
            result = await asyncio.wait_for(state.execute_job(job), timeout=job.get("timeout_seconds") or 1800)
        else:
            result = {"status": "error", "error": "No executor configured"}
    except asyncio.TimeoutError:
        result = {"status": "error", "error": "Job execution timed out"}
    except Exception as e:
        result = {"status": "error", "error": str(e)}
    finally:
        # Not cancelled: a renewal cut off mid-write could leave the claim's
        # token behind the row, and the write-back would think it lost.
        ended.set()
        await renewal
    result["duration_ms"] = int((time.time() - start) * 1000)
    try:
        if result.get("status") == "interrupted" or (state.stopping and result.get("status") == "error"):
            # A shutdown aborted the run: retry the same slot after the
            # restart instead of counting a failure (or ending a one-shot).
            await _release_interrupted(claim, result)
        else:
            await _apply_job_result(state, claim, result, manual=manual)
    except Exception as e:
        log.error(f"Failed to apply result for job {job_id}: {e}")


async def _renew_claim(claim: JobClaim, ended: asyncio.Event) -> None:
    """Move the claim's lease forward until the run ends, or until another process took the job over."""
    from db.base import get_db_session
    from db.models.cron import CronJob
    from sqlalchemy import update

    while True:
        try:
            await asyncio.wait_for(ended.wait(), RUNNING_RENEW_MS / 1000)
            return
        except asyncio.TimeoutError:
            pass
        renewed = datetime.now(timezone.utc)
        try:
            async with get_db_session() as db:
                result = await db.execute(update(CronJob).where(
                    CronJob.id == claim.job_id, CronJob.running_at == claim.running_at).values(running_at=renewed))
        except Exception as exc:
            log.warning("Cron claim renewal failed job=%s error=%s", claim.job_id, type(exc).__name__)
            continue
        if result.rowcount != 1:
            log.warning("Cron claim lost job=%s: its lease lapsed and another process holds the job", claim.job_id)
            return
        claim.running_at = renewed


async def _release_interrupted(claim: JobClaim, result: dict) -> None:
    from db.base import get_db_session
    from db.models.cron import CronJob, CronRun
    from sqlalchemy import update

    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        released = await db.execute(update(CronJob).where(
            CronJob.id == claim.job_id, CronJob.running_at == claim.running_at).values(running_at=None, updated_at=now))
        if released.rowcount != 1:
            # The claim lapsed: the process that took the job over closed this run's record.
            log.warning("Cron job %s interrupted by shutdown after its claim was lost", claim.job_id)
            return
        if result.get("run_id"):
            await db.execute(update(CronRun).where(CronRun.id == result["run_id"]).values(
                status="skipped", error_message=SERVER_SHUTDOWN, ended_at=now))
    log.info("Cron job %s interrupted by shutdown; its slot runs again after the restart", claim.job_id)


def stop_timer(state: TimerState) -> None:
    """Stop ticking; runs already started finish (or are interrupted) on their own."""
    state.stopping = True
    _cancel_timer(state)
    _cancel_watchdog(state)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _now_ms() -> int:
    return int(time.time() * 1000)


def _schedule_tick(state: TimerState, next_wake_at: int | None) -> None:
    """Arm the next tick for the earliest runnable fire time (None: none)."""
    _cancel_timer(state)
    if next_wake_at is None:
        # No jobs scheduled, wake in MAX_TIMER_DELAY to check again
        delay_ms = MAX_TIMER_DELAY_MS
    else:
        delay_ms = next_wake_at - _now_ms()
        if delay_ms <= 0:
            # Floor: prevent tight loops. Work already due when the last tick
            # started was left by it (caps full, backoff, another replica).
            left_by_tick = state.last_tick_at_ms is not None and next_wake_at <= state.last_tick_at_ms
            delay_ms = DUE_RETRY_MS if left_by_tick else MIN_REFIRE_GAP_MS
        # Ceiling: wake at least once per minute
        delay_ms = min(delay_ms, MAX_TIMER_DELAY_MS)
    loop = asyncio.get_event_loop()
    if not loop.is_closed():
        state.timer_handle = loop.call_later(delay_ms / 1000, lambda: loop.create_task(on_timer(state)))


def _cancel_timer(state: TimerState) -> None:
    if state.timer_handle is not None:
        state.timer_handle.cancel()
        state.timer_handle = None


def _cancel_watchdog(state: TimerState) -> None:
    if state.watchdog_handle is not None:
        state.watchdog_handle.cancel()
        state.watchdog_handle = None


def _arm_watchdog(state: TimerState) -> None:
    """Re-arm watchdog to re-check timer in 60s (prevents scheduler death)."""
    _cancel_watchdog(state)
    loop = asyncio.get_event_loop()
    if not loop.is_closed():
        state.watchdog_handle = loop.call_later(
            60, lambda: loop.create_task(on_timer(state))
        )


async def _find_next_wake_ms(state: TimerState) -> int | None:
    """Find the earliest next_run_at among enabled jobs that are not running."""
    from db.base import get_db_session
    from db.models.cron import CronJob
    from sqlalchemy import and_, or_, select

    lease_cutoff = datetime.now(timezone.utc) - timedelta(milliseconds=RUNNING_LEASE_MS)
    async with get_db_session() as db:
        result = await db.execute(
            select(CronJob.next_run_at)
            .where(
                CronJob.enabled == True,
                CronJob.is_deleted == False,
                CronJob.next_run_at.isnot(None),
                # A running job keeps its past slot until it reports; only a
                # legacy run whose lease lapsed can be taken over.
                or_(CronJob.running_at.is_(None),
                    and_(CronJob.assistant_session_id.is_(None), CronJob.running_at < lease_cutoff)),
            )
            .order_by(CronJob.next_run_at.asc())
            .limit(1)
        )
        row = result.scalar_one_or_none()
        if row is None:
            return None
        # The column is timezone-naive; .timestamp() on a naive value applies
        # the SERVER'S local timezone, which skews every wake-up by the UTC
        # offset (hours of timer drift on a non-UTC host).
        from cron.schedule import as_aware_utc
        return int(as_aware_utc(row).timestamp() * 1000)


async def _collect_runnable_jobs(state: TimerState) -> list[dict]:
    """Due jobs outside their backoff window that the shared caps have room for.

    Each claim re-checks the caps under the admission lock; the snapshot
    keeps a refused job from costing a locked transaction every tick.
    """
    from db.base import get_db_session
    from db.models.cron import CronJob
    from cron.records import RunCapacity
    from sqlalchemy import or_, select

    now = datetime.now(timezone.utc)
    lease_cutoff = now - timedelta(milliseconds=RUNNING_LEASE_MS)

    async with get_db_session() as db:
        result = await db.execute(
            select(CronJob)
            .where(
                CronJob.enabled == True,
                CronJob.assistant_session_id.is_(None),
                CronJob.is_deleted == False,
                CronJob.next_run_at <= now,
                # A lapsed lease belongs to a run whose process died without
                # reporting (crash, lost worker); reclaim it.
                or_(
                    CronJob.running_at.is_(None),
                    CronJob.running_at < lease_cutoff,
                ),
            )
            .order_by(CronJob.next_run_at.asc())
        )
        rows = [row for row in result.scalars().all() if not _is_in_backoff(row)]
        capacity = await RunCapacity.read(db, now) if rows else None
    runnable = []
    for row in rows:
        if capacity.has_room(row.user_id):
            capacity.took(row.user_id)
            runnable.append(job_payload(row))
    return runnable


def job_payload(job) -> dict:
    """What the executor reads from a job row; timer and manual runs both build it here."""
    return {
        "id": job.id,
        "user_id": job.user_id,
        "workspace_id": job.workspace_id,
        "project_id": job.project_id,
        "session_id": job.session_id,
        "name": job.name,
        "schedule": job.schedule,
        "task_prompt": job.task_prompt,
        "agent": job.agent,
        "model": job.model,
        "timeout_seconds": job.timeout_seconds,
        "delivery": job.delivery,
        "template": job.template,
        "delete_after_run": job.delete_after_run,
        "max_retries": job.max_retries,
        "consecutive_errors": job.consecutive_errors,
        "summary_cache": job.summary_cache,
        "summary_cache_msg_id": job.summary_cache_msg_id,
    }


def _is_in_backoff(job) -> bool:
    """Check if job is in error backoff window."""
    from cron.schedule import as_aware_utc

    errors = job.consecutive_errors or 0
    if errors == 0:
        return False
    last_run = as_aware_utc(job.last_run_at)
    if last_run is None:
        return False
    backoff_ms = error_backoff_ms(errors)
    backoff_until = last_run + timedelta(milliseconds=backoff_ms)
    return datetime.now(timezone.utc) < backoff_until


async def _claim_job(job_id: str, *, manual: bool = False) -> JobClaim | None:
    """Atomically claim a job for execution; the claim, or None when another holds the job or may not run it.

    The conditional UPDATE either wins the row (rowcount 1) or loses it to a
    concurrent claimer (rowcount 0) — the single-statement write is what makes
    running two backend replicas safe. A marker whose lease lapsed counts as
    claimable so a crashed run cannot pin its job; that run's open record is
    closed in the same transaction. The ``running_at`` written is the claim's
    token (:class:`JobClaim`).
    """
    from db.base import get_db_session
    from db.models.cron import CronJob
    from sqlalchemy import or_, update
    from cron.records import disable_jobs_without_membership, lock_run_admission, has_run_capacity_locked
    from cron.reads import legacy_job_owner
    from session.internal_parts import begin_session_write

    now = datetime.now(timezone.utc)
    lease_cutoff = now - timedelta(milliseconds=RUNNING_LEASE_MS)

    async with get_db_session() as db:
        await begin_session_write(db)
        await lock_run_admission(db)
        owner = await legacy_job_owner(db, job_id)
        if owner is None:
            return None
        user_id, workspace_id, member = owner
        if not member:
            # The job would spend the workspace's credits and read its project
            # files for someone who left it; park it with the reason instead.
            await disable_jobs_without_membership(db, user_id, workspace_id, now)
            log.warning("Disabled cron job %s: owner is no longer a member of %s", job_id, workspace_id)
            return None
        if not await has_run_capacity_locked(db, user_id, now):
            return None
        from cron.recovery import close_dead_runs_locked
        await close_dead_runs_locked(db, now, job_id=job_id)
        result = await db.execute(
            update(CronJob)
            .where(
                CronJob.id == job_id,
                CronJob.assistant_session_id.is_(None),
                *([] if manual else [CronJob.enabled.is_(True)]),
                CronJob.is_deleted == False,  # noqa: E712
                or_(
                    CronJob.running_at.is_(None),
                    CronJob.running_at < lease_cutoff,
                ),
            )
            .values(running_at=now)
        )
    return JobClaim(job_id, now) if result.rowcount == 1 else None


async def _apply_job_result(state: TimerState, claim: JobClaim, result: dict, *, manual: bool = False) -> None:
    """Apply execution result to job state in DB, while the run still holds its claim."""
    from db.base import get_db_session
    from db.models.cron import CronJob
    from sqlalchemy import select, update

    job_id = claim.job_id
    now = datetime.now(timezone.utc)
    status = result.get("status", "error")
    error = result.get("error")

    async with get_db_session() as db:
        held = (CronJob.id == job_id, CronJob.running_at == claim.running_at)
        job = (await db.execute(
            select(CronJob).where(*held, CronJob.assistant_session_id.is_(None))
        )).scalar_one_or_none()
        if job is not None:
            values, auto_disabled = job_result_values(job, result, now, manual=manual)
            # The values were computed from the row read above; a takeover since then matches no row.
            applied = await db.execute(update(CronJob).where(*held).values(**values)
                                       .execution_options(synchronize_session=False))
        if job is None or applied.rowcount != 1:
            log.warning("Cron result of job %s not applied: its claim was lost", job_id)
            return

    # The outcome commits first: a notification that fails must not roll back
    # the counters and leave the job marked running. The notification is
    # keyed by its run, so it is never queued twice.
    try:
        from notifications.events import cron_result
        async with get_db_session() as db:
            # Recurring backoff remains a retry until the scheduler disables it.
            # One-shot errors become final only when no retry is scheduled.
            await cron_result(db, job, result, terminal_failure=(
                status == "error" and (auto_disabled or values.get("enabled") is False
                                       or values.get("next_run_at", job.next_run_at) is None)))
    except Exception as exc:
        log.warning("Cron result notification failed job=%s error=%s", job_id, type(exc).__name__)

    if auto_disabled:
        from bus import bus
        from bus.events import CRON_JOB_AUTO_DISABLED

        bus.publish(CRON_JOB_AUTO_DISABLED, {
            "userId": job.user_id,
            "jobId": job_id,
            "sessionId": job.session_id,
            "jobName": job.name,
            "consecutiveErrors": values.get("consecutive_errors"),
            "error": error,
        })
        log.warning(
            f"Auto-disabled cron job {job_id} ({job.name}) after "
            f"{values.get('consecutive_errors')} consecutive failures"
        )




def job_result_values(job, result, now, *, manual=False):
    """Shared scheduler counters and next-slot policy; caller owns the transaction.

    A manual run ("Run now") records its outcome but leaves the schedule as
    it was: it never consumes, deletes or reschedules the scheduled slot.
    Only a failure streak reaching auto-disable still stops the job.
    """
    job_id = job.id
    status, error = result.get("status", "error"), result.get("error")
    duration_ms = result.get("duration_ms", 0)
    values: dict = {
        "running_at": None,
        "last_run_at": now,
        "last_status": status,
        "last_duration_ms": duration_ms,
        "updated_at": now,
        "total_runs": job.total_runs + 1,
    }

    auto_disabled = False
    if status == "ok":
        values["consecutive_errors"] = 0
        values["last_error"] = None
        values["total_successes"] = job.total_successes + 1
    elif status == "error":
        consecutive = job.consecutive_errors + 1
        values["consecutive_errors"] = consecutive
        values["last_error"] = error
        values["total_failures"] = job.total_failures + 1

        # A job failing this many times in a row is broken, not unlucky.
        # Backoff caps at 60 minutes, so without this the job would retry
        # hourly forever, spending tokens and a Wuying lease each time.
        from core.config import get_config
        threshold = get_config().cron_auto_disable_after
        if threshold > 0 and consecutive >= threshold:
            auto_disabled = True
            values["enabled"] = False
            values["next_run_at"] = None
            values["last_error"] = (
                f"[auto-disabled after {consecutive} consecutive failures] {error}"
            )

    # Compute next_run_at
    schedule = job.schedule
    schedule_kind = schedule.get("kind") if isinstance(schedule, dict) else None
    if auto_disabled:
        schedule_kind = None  # skip schedule advancement entirely

    if schedule_kind == "at":
        # One-shot job
        if status == "ok" or status == "skipped":
            values["enabled"] = False
            values["next_run_at"] = None
        elif status == "error":
            consecutive = values.get("consecutive_errors", job.consecutive_errors + 1)
            if _is_transient_error(error) and consecutive <= job.max_retries:
                backoff = error_backoff_ms(consecutive)
                values["next_run_at"] = now + timedelta(milliseconds=backoff)
            else:
                values["enabled"] = False
                values["next_run_at"] = None
    elif schedule_kind is not None:
        # Recurring job
        from cron.schedule import apply_stagger, compute_next_run_at as _compute, schedule_from_dict

        sched = schedule_from_dict(schedule)

        if sched:
            natural_next = apply_stagger(_compute(sched, now), sched, job_id)
            if status == "error" and job.enabled:
                backoff = error_backoff_ms(values.get("consecutive_errors", 1))
                backoff_next = now + timedelta(milliseconds=backoff)
                if natural_next:
                    values["next_run_at"] = max(natural_next, backoff_next)
                else:
                    values["next_run_at"] = backoff_next
            elif natural_next:
                # Ensure MIN_REFIRE_GAP
                min_next = now + timedelta(milliseconds=MIN_REFIRE_GAP_MS)
                values["next_run_at"] = max(natural_next, min_next)
            else:
                values["next_run_at"] = None

    # Handle delete_after_run
    if schedule_kind == "at" and job.delete_after_run and status == "ok":
        values["is_deleted"] = True

    if manual and not auto_disabled:
        for field in ("next_run_at", "enabled", "is_deleted"):
            values.pop(field, None)
    return values, auto_disabled


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------

def error_backoff_ms(consecutive_errors: int) -> int:
    """Compute backoff delay based on consecutive error count."""
    idx = min(consecutive_errors - 1, len(BACKOFF_SCHEDULE_MS) - 1)
    return BACKOFF_SCHEDULE_MS[max(0, idx)]


def _is_transient_error(error: str | None) -> bool:
    """Check if an error is transient (retryable)."""
    if not error:
        return False
    return any(
        re.search(pattern, error)
        for pattern in TRANSIENT_PATTERNS.values()
    )
