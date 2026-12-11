"""Private cron dispatch and actual Task settlement, never legacy execution."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from agent.inbox import schedule_inbox_wake
from assistant.commands import _authority, command_digest
from assistant.policy import AssistantError, lock_actor
from assistant.schedule_commands import admit_run_locked, job_locked, validate_configuration
from core.identifier import generate_id
from core.log import create_logger
from cron.schedule import apply_stagger, as_aware_utc, compute_next_run_at, schedule_from_dict
from cron.timer import job_result_values
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.assistant import AssistantCommand, TaskSubmission
from db.models.cron import CronJob, CronRun
from session.internal_parts import begin_session_write
from session.session import _publish_session_created

log = create_logger("assistant.schedules")


async def submission_applied_locked(db, submission):
    run = await db.scalar(select(CronRun).where(CronRun.assistant_submission_id == submission.id,
                                               CronRun.ended_at.is_(None)).with_for_update())
    if run is not None:
        run.status = "running"


async def _finish_locked(db, run, *, status, result_id, now, reason=None):
    if run.ended_at is not None:
        return
    job = await db.scalar(select(CronJob).where(CronJob.id == run.job_id).with_for_update())
    if job is None:
        raise AssistantError(410, "ASSISTANT_SCHEDULE_UNAVAILABLE", "Original schedule is unavailable")
    elapsed = max(0, int((as_aware_utc(now) - as_aware_utc(run.started_at)).total_seconds() * 1000))
    submission = await db.get(TaskSubmission, run.assistant_submission_id)
    command = await db.get(AssistantCommand, submission.command_id)
    result = {"status": status, "duration_ms": elapsed,
              "error": "ASSISTANT_SCHEDULE_EXECUTION_FAILED" if status == "error" else reason}
    # A manual run (keyed by its own command, not a fire time) leaves the schedule as it is.
    values, _ = job_result_values(job, result, now, manual=run.assistant_slot == command.id)
    # An older execution must not undo a concurrently accepted reconfiguration
    # or restart a disabled schedule. Never apply legacy delete-after-run here.
    if job.revision != command.receipt["schedule_revision"] or not job.enabled:
        for field in ("next_run_at", "enabled"):
            values.pop(field, None)
    values.pop("is_deleted", None)
    if values.get("enabled") is False and job.enabled:
        job.revision += 1
    for field, value in values.items():
        setattr(job, field, value)
    run.status, run.ended_at, run.duration_ms = status, now, elapsed
    run.assistant_result_id = result_id
    run.error_message = result["error"]
    # Output remains only in the private execution/result evidence. CronRun
    # keeps identities/status; no copy is exported into logs or notifications.


async def result_settled_locked(db, task, result, now):
    run = await db.scalar(select(CronRun).where(CronRun.assistant_task_id == task.id,
                                               CronRun.ended_at.is_(None)).with_for_update())
    if run is None:
        return
    submission = await db.get(TaskSubmission, run.assistant_submission_id)
    if submission.inbox_id not in result.consumed_inbox_ids:
        return
    if result.outcome == "aborted" and task.desired_state == "paused":
        # A pause may resume the same original turn in a new Driver. It must
        # not free the schedule to overlap that unfinished Task with a new one.
        run.status = "paused"
        return
    status = "ok" if result.outcome == "succeeded" else "skipped" if result.outcome == "aborted" else "error"
    await _finish_locked(db, run, status=status, result_id=result.id, now=now)


async def archived_settled_locked(db, task, now):
    """A Driver settled a turn of an archived Task, which records no result.

    The run whose input has settled ends now, in that settlement. Left to
    close_abandoned_runs, it stayed open for good once the Task was watched
    again before the sweep (linking.link_existing, a tasks.followup), and the
    schedule's running_at refused every later slot. A run whose input is still
    queued waits for its Driver, or for the sweep to cancel that input.
    """
    run = await db.scalar(select(CronRun).where(CronRun.assistant_task_id == task.id,
                                               CronRun.ended_at.is_(None)).with_for_update())
    if run is None:
        return
    submission = await db.get(TaskSubmission, run.assistant_submission_id)
    item = await db.get(AgentInboxItem, submission.inbox_id)
    if item is not None and item.state == "settled":
        await _finish_locked(db, run, status="skipped", result_id=None, now=now, reason="ASSISTANT_TASK_ARCHIVED")


async def submission_canceled_locked(db, submission, now, reason=None):
    """The run's input was canceled before any Driver claimed it: it ends as skipped, with the cancel's code."""
    run = await db.scalar(select(CronRun).where(CronRun.assistant_submission_id == submission.id,
                                               CronRun.ended_at.is_(None)).with_for_update())
    if run is not None:
        await _finish_locked(db, run, status="skipped", result_id=None, now=now, reason=reason)


async def task_canceled_locked(db, task, now):
    """A quiescent cancel can end an already-claimed, then paused, run."""
    run = await db.scalar(select(CronRun).where(CronRun.assistant_task_id == task.id,
        CronRun.ended_at.is_(None)).with_for_update())
    if run is not None:
        await _finish_locked(db, run, status="skipped", result_id=None, now=now)


async def close_abandoned_runs(*, now=None):
    """End runs whose Task conversation was deleted or archived; returns how many.

    Deleting a conversation settles none of its input. An archived Task
    records no result; the Driver that settles its run's input ends the run
    (archived_settled_locked), and this ends the ones no Driver settled. A run
    whose Driver still holds its conversation goes on and keeps its slots
    (cron.records.executing) until that Driver ends; then this frees the
    schedule's next slot. An archived Task's run that never started ends with
    its input canceled, or a Driver would still run it beside that next slot.
    """
    from sqlalchemy import or_
    from agent.inbox import cancel_inbox_items
    from cron.records import driver_live
    from db.models.assistant import AssistantTask
    from db.models.session import Session

    now = now or datetime.now(timezone.utc)
    async with get_db_session() as db:
        abandoned = (await db.execute(select(CronRun.id, CronRun.status, TaskSubmission.inbox_id,
                AssistantTask.execution_session_id, AssistantTask.user_id, Session.is_deleted)
            .join(AssistantTask, AssistantTask.id == CronRun.assistant_task_id)
            .join(Session, Session.id == AssistantTask.execution_session_id)
            .join(TaskSubmission, TaskSubmission.id == CronRun.assistant_submission_id)
            .where(CronRun.ended_at.is_(None),
                   or_(AssistantTask.archived_at.isnot(None), Session.is_deleted.is_(True)),
                   ~driver_live(AssistantTask.execution_session_id, now)))).all()
    closed = 0
    for run_id, status, inbox_id, session_id, user_id, deleted in abandoned:
        reason = "ASSISTANT_TASK_CONVERSATION_DELETED" if deleted else "ASSISTANT_TASK_ARCHIVED"
        try:
            if status == "queued" and not deleted:
                # Cancel its unclaimed input the way a person's cancel does (Session -> Inbox -> Task
                # -> run -> schedule); that transaction ends the run (submission_canceled_locked).
                if await cancel_inbox_items(session_id=session_id, user_id=user_id, item_ids=(inbox_id,),
                        reason="The task was archived before this scheduled run started", error_code=reason):
                    closed += 1
                    continue
                # A Driver claimed it since: the run started and ends below once that Driver is gone.
            async with get_db_session() as db:
                await begin_session_write(db)
                run = await db.scalar(select(CronRun).where(CronRun.id == run_id,
                                                           CronRun.ended_at.is_(None)).with_for_update())
                # Read again under the run's lock: a Driver may have taken the conversation since.
                if run is not None and not await db.scalar(select(driver_live(session_id, now))):
                    await _finish_locked(db, run, status="skipped", result_id=None, now=now, reason=reason)
                    closed += 1
        except Exception:
            log.exception("Abandoned schedule run close deferred run_id=%s", run_id)
    return closed


def _reschedule_locked(job, now):
    """Move a schedule past a slot it will not run; a one-shot ends."""
    schedule = schedule_from_dict(job.schedule)
    job.next_run_at = apply_stagger(compute_next_run_at(schedule, now), schedule, job.id) if schedule else None
    if job.next_run_at is None:
        job.enabled = False
        job.revision += 1
    job.updated_at = now


async def _dispatch_one(job_id, *, now):
    published = receipt = None
    async with get_db_session() as db:
        await begin_session_write(db)
        original = await db.get(CronJob, job_id)
        if original is None or original.assistant_session_id is None:
            return False
        main = await _authority(db, user_id=original.user_id, workspace_id=original.workspace_id,
                                main_id=original.assistant_session_id)
        await lock_actor(db, main.user_id)
        main = await _authority(db, user_id=original.user_id, workspace_id=original.workspace_id,
                                main_id=original.assistant_session_id)
        from cron.records import lock_run_admission, has_run_capacity_locked
        await lock_run_admission(db)
        job = await job_locked(db, main, job_id, lock=True)
        due = as_aware_utc(job.next_run_at)
        if not job.enabled or job.running_at is not None or due is None or due > now:
            return False
        # A slot is the schedule's fire time, whatever revision it was edited
        # to since: an edit while the slot ran keeps next_run_at (the result
        # may not overwrite the new revision), and must not run it again.
        slot = command_digest({"job_id": job.id, "due_at": due.isoformat()})
        if await db.scalar(select(AssistantCommand.id).where(AssistantCommand.actor_user_id == main.user_id,
                AssistantCommand.workspace_id == main.workspace_id, AssistantCommand.assistant_session_id == main.id,
                AssistantCommand.idempotency_key == slot)):
            _reschedule_locked(job, now)
            return False
        if not await has_run_capacity_locked(db, main.user_id, now):
            return False
        await validate_configuration(db, main, job)
        from core.config import get_config
        if now - due > timedelta(seconds=get_config().cron_missed_run_max_age_seconds):
            _reschedule_locked(job, now)
            job.last_error = "ASSISTANT_SCHEDULE_MISSED"
            return False
        command = AssistantCommand(id=generate_id(), actor_user_id=main.user_id, workspace_id=main.workspace_id,
            assistant_session_id=main.id, idempotency_key=slot, action="schedule_run", target_type="schedule", target_id=job.id,
            payload_digest=slot, expected_revision=job.revision, source_ref={"entrypoint": "assistant_schedule_timer",
                "configuration_id": job.assistant_command_id, "due_at": due.isoformat()},
            state="accepted", receipt={}, created_at=now, updated_at=now)
        db.add(command)
        await db.flush()
        receipt, published = await admit_run_locked(db, main, job, command, slot=slot, now=now)
    try:
        _publish_session_created(published)
        schedule_inbox_wake(receipt["execution_session_id"], main.user_id)
    except Exception:
        log.exception("Accepted scheduled Task wake deferred command_id=%s", receipt["command_id"])
    return True


async def dispatch_due_schedules(*, now=None, limit=50):
    from cron.records import RunCapacity

    now = now or datetime.now(timezone.utc)
    async with get_db_session() as db:
        jobs = list((await db.scalars(select(CronJob).where(CronJob.assistant_session_id.isnot(None),
            CronJob.is_deleted.is_(False), CronJob.enabled.is_(True), CronJob.next_run_at <= now,
            CronJob.running_at.is_(None)).order_by(CronJob.next_run_at, CronJob.id).limit(limit))).all())
        capacity = await RunCapacity.read(db, now) if jobs else None
    dispatched = 0
    for selected in jobs:
        if not capacity.has_room(selected.user_id):
            continue  # stays due; the caps are looked at again next tick
        try:
            if await _dispatch_one(selected.id, now=now):
                dispatched += 1
                capacity.took(selected.user_id)
        except (AssistantError, ValueError) as exc:
            # Authority/quotas are not infrastructure retries. Park exactly the
            # rejected version; a concurrent user update must remain untouched.
            from sqlalchemy import update
            code = exc.code if isinstance(exc, AssistantError) else "ASSISTANT_SCHEDULE_INVALID"
            async with get_db_session() as db:
                await db.execute(update(CronJob).where(CronJob.id == selected.id,
                    CronJob.revision == selected.revision, CronJob.next_run_at == selected.next_run_at,
                    CronJob.running_at.is_(None)).values(enabled=False, next_run_at=None,
                        revision=selected.revision + 1, last_error=code, updated_at=now))
        except Exception:
            log.exception("Private schedule dispatch deferred for %s", selected.id)
    return dispatched
