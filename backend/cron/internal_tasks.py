"""Database-claimed periodic maintenance tasks shared by all backend replicas."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, text, update

from core.log import create_logger
from db.base import get_db_session
from db.models.internal_task import InternalTaskState


log = create_logger("cron.internal_tasks")
STUCK_SEC = 15 * 60
MAX_BACKOFF_SEC = 60 * 60


@dataclass(frozen=True)
class RegisteredTask:
    name: str
    interval_sec: int
    fn: Callable[[], Awaitable[None]]


_tasks: dict[str, RegisteredTask] = {}
# Earliest time each task can next be due, from this process's last read of
# its state. Other replicas only move a task later (they run it, back it off
# or hold it), so until then a tick need not read the table at all.
_not_before: dict[str, datetime] = {}


def register(
    name: str,
    interval_sec: int,
    fn: Callable[[], Awaitable[None]],
) -> None:
    if not name or len(name) > 128:
        raise ValueError("Internal task name must be 1-128 characters")
    if interval_sec < 1:
        raise ValueError("Internal task interval must be positive")
    existing = _tasks.get(name)
    candidate = RegisteredTask(name=name, interval_sec=interval_sec, fn=fn)
    if existing and existing != candidate:
        raise ValueError(f"Internal task already registered: {name}")
    _tasks[name] = candidate


async def _ensure_state(task: RegisteredTask, now: datetime) -> None:
    async with get_db_session() as db:
        await db.execute(
            text(
                """INSERT INTO internal_task_state
                   (name, consecutive_failures, updated_at)
                   VALUES (:name, 0, :updated_at)
                   ON CONFLICT (name) DO NOTHING"""
            ),
            {"name": task.name, "updated_at": now},
        )


async def _claim(task: RegisteredTask, now: datetime) -> bool:
    due_before = now - timedelta(seconds=task.interval_sec)
    stuck_before = now - timedelta(seconds=STUCK_SEC)
    async with get_db_session() as db:
        result = await db.execute(
            update(InternalTaskState)
            .where(
                InternalTaskState.name == task.name,
                or_(
                    InternalTaskState.running_at.is_(None),
                    InternalTaskState.running_at < stuck_before,
                ),
                or_(
                    InternalTaskState.last_run_at.is_(None),
                    InternalTaskState.last_run_at <= due_before,
                ),
                or_(
                    InternalTaskState.backoff_until.is_(None),
                    InternalTaskState.backoff_until <= now,
                ),
            )
            .values(running_at=now, updated_at=now)
        )
        return result.rowcount == 1


async def _finish_ok(task: RegisteredTask, now: datetime) -> None:
    async with get_db_session() as db:
        await db.execute(
            update(InternalTaskState)
            .where(InternalTaskState.name == task.name)
            .values(
                running_at=None,
                last_run_at=now,
                last_status="ok",
                last_error=None,
                backoff_until=None,
                consecutive_failures=0,
                updated_at=now,
            )
        )


async def _finish_error(task: RegisteredTask, now: datetime, error: Exception) -> int:
    async with get_db_session() as db:
        failures = (
            await db.execute(
                select(InternalTaskState.consecutive_failures).where(
                    InternalTaskState.name == task.name
                )
            )
        ).scalar_one_or_none() or 0
        failures += 1
        delay = min(task.interval_sec * (2 ** failures), MAX_BACKOFF_SEC)
        await db.execute(
            update(InternalTaskState)
            .where(InternalTaskState.name == task.name)
            .values(
                running_at=None,
                last_run_at=now,
                last_status="error",
                last_error=str(error)[:4000],
                backoff_until=now + timedelta(seconds=delay),
                consecutive_failures=failures,
                updated_at=now,
            )
        )
    return failures


def _earliest_due(task: RegisteredTask, state: InternalTaskState) -> datetime:
    """When every condition of _claim can hold again for this state."""
    from cron.schedule import as_aware_utc

    times = [as_aware_utc(state.last_run_at) + timedelta(seconds=task.interval_sec) if state.last_run_at else None,
             as_aware_utc(state.backoff_until),
             as_aware_utc(state.running_at) + timedelta(seconds=STUCK_SEC) if state.running_at else None]
    return max((t for t in times if t is not None), default=datetime.min.replace(tzinfo=timezone.utc))


async def tick() -> None:
    """Claim and execute every due registered task at most once per interval."""
    now = datetime.now(timezone.utc)
    pending = [task for task in _tasks.values() if _not_before.get(task.name, now) <= now]
    if not pending:
        return
    try:
        async with get_db_session() as db:
            states = {state.name: state for state in (await db.scalars(select(InternalTaskState).where(
                InternalTaskState.name.in_([task.name for task in pending])))).all()}
    except Exception as exc:
        log.warning("Internal task state read failed error_type=%s", type(exc).__name__)
        return
    for task in pending:
        now = datetime.now(timezone.utc)
        try:
            state = states.get(task.name)
            if state is None:
                await _ensure_state(task, now)
            elif _earliest_due(task, state) > now:
                _not_before[task.name] = _earliest_due(task, state)
                continue
            if not await _claim(task, now):
                # Another replica holds or just ran it: read again after one
                # interval, or once its claim could count as stuck.
                _not_before[task.name] = now + timedelta(seconds=min(task.interval_sec, STUCK_SEC))
                continue
            try:
                await task.fn()
            except Exception as exc:
                failures = await _finish_error(task, datetime.now(timezone.utc), exc)
                log.warning("Internal task failed name=%s error=%s", task.name, exc)
            else:
                await _finish_ok(task, datetime.now(timezone.utc))
                failures = 0
            _not_before[task.name] = datetime.now(timezone.utc) + timedelta(
                seconds=min(task.interval_sec * (2 ** failures), MAX_BACKOFF_SEC) if failures else task.interval_sec)
        except Exception as exc:
            log.warning(
                "Internal task tick failed name=%s error_type=%s",
                task.name,
                type(exc).__name__,
            )


async def _prune_model_request_contents() -> None:
    """The request bodies past ``model_request_retention_days`` (session/request_checkpoint.py)."""
    from session.request_checkpoint import prune_model_request_contents

    removed = await prune_model_request_contents()
    if removed:
        log.info("Pruned %d model request bodies", removed)


def register_builtin_tasks() -> None:
    """Register the maintenance tasks centrally."""
    from core.config import get_config
    from sandbox.fleet import run_snapshot_task
    from sandbox.pool import run_ensure_prewarm_task, run_renew_expiring_task

    register(
        "fleet_snapshot",
        get_config().fleet_snapshot_interval_sec,
        run_snapshot_task,
    )
    register(
        "ensure_prewarm",
        get_config().fleet_snapshot_interval_sec,
        run_ensure_prewarm_task,
    )
    register("renew_expiring", 24 * 60 * 60, run_renew_expiring_task)

    from sandbox.events import run_purge_task

    register("desktop_events_purge", 6 * 60 * 60, run_purge_task)
    register("model_request_contents_prune", 24 * 60 * 60, _prune_model_request_contents)

    from notifications.runtime import PRUNE_INTERVAL, run_prune_task as run_push_prune_task

    register("push_prune", int(PRUNE_INTERVAL.total_seconds()), run_push_prune_task)

    from platforms.tasks import register_platform_tasks

    register_platform_tasks()

    from assets.uploads import run_sweep_task as run_upload_sweep_task

    register("asset_upload_sweep", 24 * 60 * 60, run_upload_sweep_task)
