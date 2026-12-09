"""Startup recovery: stuck markers, interrupted runs, missed-run staleness policy."""
import uuid
from datetime import datetime, timedelta, timezone

from core.config import get_config
from cron.recovery import recover_on_startup

NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


def aware(dt):
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


async def _insert_job(**overrides) -> str:
    from db.base import get_db_session
    from db.models.cron import CronJob

    job_id = "cron_" + uuid.uuid4().hex[:12]
    now = NOW()
    fields = dict(
        id=job_id,
        user_id="u_" + uuid.uuid4().hex[:8],
        session_id="sess_" + uuid.uuid4().hex[:8],
        name="job",
        enabled=True,
        schedule={"kind": "every", "every_ms": 600_000, "anchor_ms": int(now.timestamp() * 1000)},
        task_prompt="t",
        created_at=now,
        updated_at=now,
    )
    fields.update(overrides)
    async with get_db_session() as db:
        db.add(CronJob(**fields))
    return job_id


async def _fetch(job_id: str):
    from db.base import get_db_session
    from db.models.cron import CronJob
    from sqlalchemy import select

    async with get_db_session() as db:
        return (await db.execute(select(CronJob).where(CronJob.id == job_id))).scalar_one()


async def _running_run(job_id: str) -> str:
    from db.base import get_db_session
    from db.models.cron import CronRun

    run_id = "cron_run_" + uuid.uuid4().hex[:10]
    async with get_db_session() as db:
        db.add(CronRun(id=run_id, job_id=job_id, user_id="u", session_id="s",
                       status="running", started_at=NOW() - timedelta(minutes=10)))
    return run_id


async def _run(run_id: str):
    from db.base import get_db_session
    from db.models.cron import CronRun

    async with get_db_session() as db:
        return await db.get(CronRun, run_id)


async def test_a_boot_leaves_another_processes_live_run_alone(monkeypatch):
    """A second replica (or a rolling deploy) boots while the first is running a job."""
    from cron.timer import _claim_job
    from tests.unit.test_cron_timer import _insert_job as insert_member_job

    monkeypatch.setattr(get_config(), "cron_max_concurrent_jobs", 100)
    monkeypatch.setattr(get_config(), "cron_max_concurrent_per_user", 100)
    job_id = await insert_member_job()
    assert await _claim_job(job_id)
    run_id = await _running_run(job_id)

    await recover_on_startup()

    assert (await _fetch(job_id)).running_at is not None
    assert (await _run(run_id)).status == "running"
    assert not await _claim_job(job_id)


async def test_a_lapsed_lease_is_taken_over_and_its_run_closed(monkeypatch):
    from cron.timer import _claim_job
    from cron.types import RUNNING_LEASE_MS
    from tests.unit.test_cron_timer import _insert_job as insert_member_job

    monkeypatch.setattr(get_config(), "cron_max_concurrent_jobs", 100)
    monkeypatch.setattr(get_config(), "cron_max_concurrent_per_user", 100)
    lapsed = NOW() - timedelta(milliseconds=RUNNING_LEASE_MS + 60_000)
    at_boot = await insert_member_job(running_at=lapsed)
    boot_run = await _running_run(at_boot)
    await recover_on_startup()
    closed = await _run(boot_run)
    assert closed.status == "error" and "restarted" in (closed.error_message or "")

    later = await insert_member_job(running_at=lapsed)  # the process died after this boot
    later_run = await _running_run(later)
    assert await _claim_job(later)
    assert (await _run(later_run)).status == "error"
    assert aware((await _fetch(later)).running_at) > lapsed


async def test_fresh_missed_run_stays_due_for_replay():
    due_at = NOW() - timedelta(minutes=30)  # inside the staleness window
    job_id = await _insert_job(next_run_at=due_at, last_run_at=due_at - timedelta(hours=1))

    await recover_on_startup()

    row = await _fetch(job_id)
    # Still parked in the past: the timer will pick it up and run it once.
    assert row.next_run_at is not None and aware(row.next_run_at) <= NOW()


async def test_stale_missed_run_reschedules_instead_of_replaying():
    max_age = get_config().cron_missed_run_max_age_seconds
    due_at = NOW() - timedelta(seconds=max_age * 2)
    job_id = await _insert_job(next_run_at=due_at, last_run_at=due_at - timedelta(hours=1))

    await recover_on_startup()

    row = await _fetch(job_id)
    assert row.enabled is True
    assert row.next_run_at is not None and aware(row.next_run_at) > NOW()


async def test_stale_missed_one_shot_is_disabled():
    max_age = get_config().cron_missed_run_max_age_seconds
    due_at = NOW() - timedelta(seconds=max_age * 2)
    job_id = await _insert_job(
        schedule={"kind": "at", "at": due_at.isoformat()},
        next_run_at=due_at,
        last_run_at=None,
    )

    await recover_on_startup()

    row = await _fetch(job_id)
    assert row.enabled is False
    assert row.next_run_at is None
    assert "one-shot" in (row.last_error or "")
