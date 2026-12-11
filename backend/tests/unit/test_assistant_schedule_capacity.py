"""The shared cron caps count only private schedule runs that are really executing."""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from agent import inbox
from agent.driver import reserve_run
from assistant.schedule_commands import create_schedule
from assistant.schedule_runs import _dispatch_one, close_abandoned_runs
from core.config import get_config
from db.base import get_db_session
from db.models.assistant import AssistantCommand, AssistantTask
from db.models.cron import CronJob, CronRun
from models.message import TextPart
from session.session import create_assistant_message, delete_session, save_part, update_message_info
from tests.unit.test_assistant_foundation import assistant_database  # noqa: F401
from tests.unit.test_assistant_schedule_commands import controlled_wakes, finish_run, setup_schedule  # noqa: F401


def _caps(monkeypatch, total=2, per_user=2):
    monkeypatch.setattr(get_config(), "cron_max_concurrent_jobs", total)
    monkeypatch.setattr(get_config(), "cron_max_concurrent_per_user", per_user)


async def _dispatch(args, key):
    """One timer dispatch of a fresh due schedule; returns (job_id, receipt)."""
    created = await create_schedule(**{**args, "idempotency_key": key})
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        (await db.get(CronJob, created["job_id"])).next_run_at = now - timedelta(seconds=1)
    assert await _dispatch_one(created["job_id"], now=now) is True
    async with get_db_session() as db:
        command = await db.scalar(select(AssistantCommand).where(AssistantCommand.action == "schedule_run",
                                                                 AssistantCommand.target_id == created["job_id"]))
        return created["job_id"], dict(command.receipt)


async def _another_users_schedule_runs(args) -> bool:
    _, other_args = await setup_schedule(enabled=True)
    created = await create_schedule(**other_args)
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        (await db.get(CronJob, created["job_id"])).next_run_at = now - timedelta(seconds=1)
    return await _dispatch_one(created["job_id"], now=now)


async def _job_and_run(job_id):
    async with get_db_session() as db:
        job = await db.get(CronJob, job_id)
        run = await db.scalar(select(CronRun).where(CronRun.job_id == job_id))
        return job, run


async def test_queued_and_live_runs_hold_the_shared_slots(monkeypatch):
    _caps(monkeypatch, total=2)
    scope, args = await setup_schedule(enabled=True)
    _, queued = await _dispatch(args, "queued")
    _, running = await _dispatch(args, "running")
    lease = await reserve_run(running["execution_session_id"], scope["user_id"])
    try:
        await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)
        assert not await _another_users_schedule_runs(args)
    finally:
        await lease.release(session_status="idle")


async def test_deleted_task_conversations_free_the_slots_and_their_schedules(monkeypatch):
    _caps(monkeypatch, total=2)
    scope, args = await setup_schedule(enabled=True)
    pinned = []
    for key in ("first", "second"):
        job_id, receipt = await _dispatch(args, key)
        # The user deletes the Task conversation from the sidebar before it ran.
        assert await delete_session(receipt["execution_session_id"], user_id=scope["user_id"],
                                    workspace_id=scope["workspace_id"])
        pinned.append(job_id)
    assert await _another_users_schedule_runs(args)

    assert await close_abandoned_runs() == 2
    for job_id in pinned:
        job, run = await _job_and_run(job_id)
        assert job.running_at is None and job.enabled and job.next_run_at is not None
        assert (run.status, run.error_message) == ("skipped", "ASSISTANT_TASK_CONVERSATION_DELETED")
        assert run.ended_at is not None
    assert await close_abandoned_runs() == 0


async def test_runs_waiting_on_the_user_hold_only_their_own_schedule(monkeypatch):
    _caps(monkeypatch, total=2)
    scope, args = await setup_schedule(enabled=True)
    waiting = []
    for key in ("q1", "q2"):
        job_id, receipt = await _dispatch(args, key)
        lease = await reserve_run(receipt["execution_session_id"], scope["user_id"])
        batch = await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)
        fence = (lease.session_id, lease.run_id, lease.generation)
        message = await create_assistant_message(lease.session_id, batch.messages[0].id, model_id="test/model",
                                                 agent="build", user_id=lease.user_id, run_fence=fence)
        await save_part(TextPart(session_id=lease.session_id, message_id=message.id, text="Which format?"),
                        is_new=True, user_id=lease.user_id, run_fence=fence)
        message.finish = "waiting_input"
        await update_message_info(message, user_id=lease.user_id, run_fence=fence)
        await inbox.settle_claimed_inbox_items(lease, result_message_id=message.id, outcome="succeeded")
        await lease.release(session_status="idle")
        waiting.append(job_id)

    assert await _another_users_schedule_runs(args)
    assert await close_abandoned_runs() == 0
    for job_id in waiting:
        job, run = await _job_and_run(job_id)
        # The unanswered Task still keeps its own schedule from starting a second one.
        assert job.running_at is not None and run.ended_at is None and run.status == "running"


async def test_an_archived_task_ends_its_schedule_run(monkeypatch):
    from assistant.linking import archive_task

    _caps(monkeypatch, total=1)
    scope, args = await setup_schedule(enabled=True)
    job_id, receipt = await _dispatch(args, "archived")
    await archive_task(**scope, task_id=receipt["task_id"], expected_revision=1, idempotency_key="archive")
    assert await _another_users_schedule_runs(args)
    lease, _ = await finish_run(scope, receipt)  # the conversation still finishes; nothing is recorded
    await lease.release(session_status="idle")

    # Its Driver's settlement ended the run; the sweep has nothing left to close.
    assert await close_abandoned_runs() == 0
    job, run = await _job_and_run(job_id)
    assert job.running_at is None and job.total_runs == 1
    assert (run.status, run.error_message) == ("skipped", "ASSISTANT_TASK_ARCHIVED")


async def test_an_archived_task_watched_again_before_the_sweep_does_not_strand_its_schedule(monkeypatch):
    """Review 9 C1: the Driver that settles an archived Task's run ends it; the sweep no longer has to."""
    from assistant.linking import archive_task, link_existing, version
    from db.models.agent_event import AgentEvent
    from db.models.assistant import TaskResult
    from db.models.session import Session

    _caps(monkeypatch, total=1)
    scope, args = await setup_schedule(enabled=True)
    job_id, receipt = await _dispatch(args, "unarchived")
    lease, reply = await finish_run(scope, receipt, settle=False)  # executing: claimed and replied
    async with get_db_session() as db:
        revision = (await db.get(AssistantTask, receipt["task_id"])).control_revision
    await archive_task(**scope, task_id=receipt["task_id"], expected_revision=revision, idempotency_key="archive")
    assert await close_abandoned_runs() == 0  # its Driver is still live
    await inbox.settle_claimed_inbox_items(lease, result_message_id=reply.id, outcome="succeeded")
    await lease.release(session_status="idle")

    job, run = await _job_and_run(job_id)
    assert job.running_at is None and job.total_runs == 1
    assert (run.status, run.error_message, run.assistant_result_id) == ("skipped", "ASSISTANT_TASK_ARCHIVED", None)
    async with get_db_session() as db:
        # An archived Task still records and reports nothing.
        assert await db.scalar(select(TaskResult.id).where(TaskResult.task_id == receipt["task_id"])) is None
        assert await db.scalar(select(AgentEvent.id).where(
            AgentEvent.session_id == receipt["execution_session_id"],
            AgentEvent.kind == "assistant.execution.completed")) is None
        current = await version(db, await db.get(Session, receipt["execution_session_id"]))
    # The person links the conversation again before the sweep: the schedule's next slot still runs.
    await link_existing(**scope, session_id=receipt["execution_session_id"], expected_version=current,
                        idempotency_key="relink")
    assert await close_abandoned_runs() == 0
    async with get_db_session() as db:
        (await db.get(CronJob, job_id)).next_run_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert await _dispatch_one(job_id, now=datetime.now(timezone.utc)) is True


async def test_an_archived_tasks_queued_run_ends_with_its_input(monkeypatch):
    """Review 9 C2: the sweep cancels the input of a run that never started, so it never runs beside the next slot."""
    from assistant.linking import archive_task
    from db.models.agent_inbox import AgentInboxItem
    from db.models.assistant import TaskSubmission

    _caps(monkeypatch, total=1)
    scope, args = await setup_schedule(enabled=True)
    job_id, receipt = await _dispatch(args, "queued-archived")
    await archive_task(**scope, task_id=receipt["task_id"], expected_revision=1, idempotency_key="archive")

    assert await close_abandoned_runs() == 1
    job, run = await _job_and_run(job_id)
    assert job.running_at is None and job.total_runs == 1
    assert (run.status, run.error_message) == ("skipped", "ASSISTANT_TASK_ARCHIVED")
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, receipt["inbox_id"])
        assert (item.state, item.error["code"]) == ("canceled", "ASSISTANT_TASK_ARCHIVED")
        assert (await db.get(TaskSubmission, receipt["submission_id"])).disposition == "canceled"
        task = await db.get(AssistantTask, receipt["task_id"])
        assert task.observed_state != "queued"
    assert await close_abandoned_runs() == 0

    # The schedule's next slot runs, and the canceled input never does.
    async with get_db_session() as db:
        (await db.get(CronJob, job_id)).next_run_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert await _dispatch_one(job_id, now=datetime.now(timezone.utc)) is True
    lease = await reserve_run(receipt["execution_session_id"], scope["user_id"])
    try:
        batch = await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)
        assert not batch.messages
    finally:
        await lease.release(session_status="idle")


async def test_the_sweep_leaves_a_queued_input_a_driver_claimed_meanwhile(monkeypatch):
    """The cancel touches unclaimed input only: a run that started since goes on with its Driver."""
    from assistant.linking import archive_task
    from db.models.agent_inbox import AgentInboxItem

    scope, args = await setup_schedule(enabled=True)
    job_id, receipt = await _dispatch(args, "claimed-meanwhile")
    await archive_task(**scope, task_id=receipt["task_id"], expected_revision=1, idempotency_key="archive")
    cancel, leases = inbox.cancel_inbox_items, []

    async def claimed_first(**kwargs):
        # After the sweep read the run as queued, a Driver takes its input.
        leases.append(await reserve_run(receipt["execution_session_id"], scope["user_id"]))
        await inbox.claim_inbox_boundary(leases[0], step=1, include_next_turn=True)
        return await cancel(**kwargs)
    monkeypatch.setattr(inbox, "cancel_inbox_items", claimed_first)
    try:
        assert await close_abandoned_runs() == 0
        job, run = await _job_and_run(job_id)
        assert (run.status, run.ended_at) == ("running", None) and job.running_at is not None
        async with get_db_session() as db:
            assert (await db.get(AgentInboxItem, receipt["inbox_id"])).state == "claimed"
    finally:
        await leases[0].release(session_status="idle")


async def test_an_archived_task_still_running_holds_its_schedule_and_slot_until_its_driver_ends(monkeypatch):
    from assistant.linking import archive_task

    _caps(monkeypatch, total=1)
    scope, args = await setup_schedule(enabled=True)
    job_id, receipt = await _dispatch(args, "archived-live")
    # The scheduled Task is executing: its Driver holds a live lease and claimed the input.
    lease = await reserve_run(receipt["execution_session_id"], scope["user_id"])
    await inbox.claim_inbox_boundary(lease, step=1, include_next_turn=True)
    try:
        async with get_db_session() as db:
            revision = (await db.get(AssistantTask, receipt["task_id"])).control_revision
        await archive_task(**scope, task_id=receipt["task_id"], expected_revision=revision,
                           idempotency_key="archive")
        # Archiving stops watching the conversation, not its run: the run keeps the shared slot
        assert not await _another_users_schedule_runs(args)
        # and the reaper leaves it open, so the schedule's next slot cannot overlap it.
        assert await close_abandoned_runs() == 0
        job, run = await _job_and_run(job_id)
        assert job.running_at is not None and run.ended_at is None
        async with get_db_session() as db:
            (await db.get(CronJob, job_id)).next_run_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        assert await _dispatch_one(job_id, now=datetime.now(timezone.utc)) is False
    finally:
        await lease.release(session_status="idle")

    # Once its Driver ended, the run is abandoned: the reaper ends it and frees both.
    assert await close_abandoned_runs() == 1
    job, run = await _job_and_run(job_id)
    assert job.running_at is None
    assert (run.status, run.error_message) == ("skipped", "ASSISTANT_TASK_ARCHIVED")
    assert await _another_users_schedule_runs(args)
    from db.models.agent_inbox import AgentInboxItem
    async with get_db_session() as db:
        # Its claimed input belongs to that Driver's run (recovery settles it), not to the sweep.
        assert (await db.get(AgentInboxItem, receipt["inbox_id"])).state == "claimed"


async def test_schedules_the_caps_refuse_cost_the_same_however_many_are_due(monkeypatch):
    from assistant.schedule_runs import dispatch_due_schedules
    from tests.unit.test_cron_tick_cost import recorded

    _caps(monkeypatch, total=1)
    scope, args = await setup_schedule(enabled=True)
    await _dispatch(args, "holds-the-slot")
    now = datetime.now(timezone.utc)
    costs = []
    for keys in (["refused-1"], ["refused-2", "refused-3", "refused-4"]):
        for key in keys:
            created = await create_schedule(**{**args, "idempotency_key": key})
            async with get_db_session() as db:
                (await db.get(CronJob, created["job_id"])).next_run_at = now - timedelta(seconds=1)
        with recorded() as (statements, _):
            assert await dispatch_due_schedules(now=now) == 0
        costs.append(len(statements))
    assert costs[0] == costs[1]
