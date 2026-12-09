"""A private schedule slot runs once, whatever the user edits while it runs."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from assistant.schedule_commands import create_schedule, update_schedule
from assistant.schedule_runs import dispatch_due_schedules
from cron.schedule import as_aware_utc
from db.base import get_db_session
from db.models.assistant import AssistantTask
from db.models.cron import CronJob, CronRun
from tests.unit.test_assistant_foundation import assistant_database  # noqa: F401
from tests.unit.test_assistant_schedule_commands import controlled_wakes, finish_run, setup_schedule  # noqa: F401


async def test_renaming_a_schedule_while_its_slot_runs_does_not_run_the_slot_again():
    scope, args = await setup_schedule(enabled=True)
    created = await create_schedule(**args)
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        (await db.get(CronJob, created["job_id"])).next_run_at = now - timedelta(seconds=1)
    assert await dispatch_due_schedules(now=now) == 1
    async with get_db_session() as db:
        run = await db.scalar(select(CronRun).where(CronRun.job_id == created["job_id"]))
        task = await db.get(AssistantTask, run.assistant_task_id)
        receipt = {"execution_session_id": task.execution_session_id}

    # The user renames the schedule while its Task runs, then the Task finishes.
    await update_schedule(**scope, job_id=created["job_id"], idempotency_key="rename-in-flight",
                          expected_revision=created["schedule_revision"], patch={"name": "Renamed"})
    lease, _ = await finish_run(scope, receipt)
    await lease.release(session_status="idle")

    later = datetime.now(timezone.utc)
    assert await dispatch_due_schedules(now=later) == 0
    async with get_db_session() as db:
        job = await db.get(CronJob, created["job_id"])
        runs = await db.scalar(select(func.count()).select_from(CronRun).where(CronRun.job_id == job.id))
    assert runs == 1
    assert job.enabled and job.running_at is None and as_aware_utc(job.next_run_at) > later


async def test_run_now_on_a_future_one_shot_keeps_the_scheduled_run():
    from assistant.schedule_commands import run_schedule
    from tests.unit.test_assistant_schedule_commands import run_args

    scope, args = await setup_schedule(enabled=True)
    at = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0)
    created = await create_schedule(**{**args, "schedule": {"kind": "at", "at": at.isoformat()}})
    receipt = await run_schedule(**run_args(scope, created))
    lease, _ = await finish_run(scope, receipt)
    await lease.release(session_status="idle")

    async with get_db_session() as db:
        job = await db.get(CronJob, created["job_id"])
        run = await db.get(CronRun, receipt["cron_run_id"])
    assert run.status == "ok" and job.total_runs == 1
    assert job.enabled and not job.is_deleted and as_aware_utc(job.next_run_at) == at
