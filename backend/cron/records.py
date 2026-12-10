"""Transaction-local cron writes shared by REST and private assistant commands."""
from datetime import timedelta

from sqlalchemy import and_, exists, func, or_, select, text

from core.identifier import ascending
from cron.schedule import apply_stagger, compute_next_run_at, schedule_from_dict
from db.models.cron import CronJob


async def lock_run_admission(db):
    """Serialize shared cron capacity checks before locking a job.

    SQLite callers already hold BEGIN IMMEDIATE. The PostgreSQL lock spans
    replicas and is separate from Driver admission, which happens after commit.
    """
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 0x43524F4E434150})


def driver_live(session_id, now):
    """Whether a live Driver run holds the conversation ``session_id`` (a value or a correlated column)."""
    from db.models.agent_driver import AgentDriverState

    return exists(select(AgentDriverState.session_id).where(
        AgentDriverState.session_id == session_id,
        AgentDriverState.phase != "idle", AgentDriverState.lease_expires_at > now))


def executing(now):
    """Jobs whose run is really executing now, the ones the shared caps count.

    A legacy run holds its slot while its process renews the lease. A
    private schedule's run lives in its Task conversation: it counts while
    queued for a bounded time or while a live Driver run holds that
    conversation, even one archived or deleted since (the run goes on until
    its Driver ends; assistant.schedule_runs.close_abandoned_runs waits for
    that). A run waiting on the user or paused keeps its own schedule from
    overlapping (running_at) but holds no shared slot; nor does a queued run
    whose conversation was deleted or archived.
    """
    from cron.types import RUNNING_LEASE_MS, STUCK_RUN_MS
    from db.models.assistant import AssistantTask
    from db.models.cron import CronRun
    from db.models.session import Session

    fresh = now - timedelta(milliseconds=STUCK_RUN_MS)
    queued = and_(CronRun.status == "queued", CronRun.started_at >= fresh,
                  AssistantTask.archived_at.is_(None), Session.is_deleted.is_(False))
    private_run = exists(select(CronRun.id).join(AssistantTask, AssistantTask.id == CronRun.assistant_task_id)
        .join(Session, Session.id == AssistantTask.execution_session_id).where(
            CronRun.job_id == CronJob.id, CronRun.ended_at.is_(None),
            or_(queued, driver_live(AssistantTask.execution_session_id, now))))
    return and_(CronJob.is_deleted.is_(False), CronJob.running_at.isnot(None), or_(
        and_(CronJob.assistant_session_id.is_(None),
             CronJob.running_at >= now - timedelta(milliseconds=RUNNING_LEASE_MS)),
        and_(CronJob.assistant_session_id.isnot(None), private_run)))


class RunCapacity:
    """An unlocked snapshot of the shared caps, read once per dispatch pass.

    Admission re-checks under lock_run_admission; the snapshot only spares a
    schedule the caps would refuse its locked transaction on every tick.
    """

    def __init__(self, per_user):
        from core.config import get_config

        config = get_config()
        self._per_user = dict(per_user)
        self._total = sum(self._per_user.values())
        self._cap, self._user_cap = max(1, config.cron_max_concurrent_jobs), max(1, config.cron_max_concurrent_per_user)

    @classmethod
    async def read(cls, db, now):
        return cls((await db.execute(select(CronJob.user_id, func.count()).where(executing(now))
                                     .group_by(CronJob.user_id))).all())

    def has_room(self, user_id):
        return self._total < self._cap and self._per_user.get(user_id, 0) < self._user_cap

    def took(self, user_id):
        self._total += 1
        self._per_user[user_id] = self._per_user.get(user_id, 0) + 1


async def has_run_capacity_locked(db, user_id, now):
    from core.config import get_config

    config = get_config()
    active = select(func.count(), func.count().filter(CronJob.user_id == user_id)).where(executing(now))
    total, owned = (await db.execute(active)).one()
    return (total < max(1, config.cron_max_concurrent_jobs)
            and owned < max(1, config.cron_max_concurrent_per_user))


MEMBERSHIP_ENDED = "WORKSPACE_MEMBERSHIP_ENDED: the owner is no longer an active member of this workspace"


async def disable_jobs_without_membership(db, user_id, workspace_id, now):
    """Stop a former member's schedules in one workspace, in the caller's transaction.

    Legacy and private schedules alike; the revision bump makes a command
    prepared against the old revision fail instead of re-enabling the job.
    """
    from sqlalchemy import update

    await db.execute(update(CronJob).where(
        CronJob.user_id == user_id, CronJob.workspace_id == workspace_id,
        CronJob.is_deleted.is_(False), CronJob.enabled.is_(True),
    ).values(enabled=False, next_run_at=None, last_error=MEMBERSHIP_ENDED,
             revision=CronJob.revision + 1, updated_at=now))


async def check_quota_locked(db, user_id, project_id):
    from core.config import get_config
    from db.models.project import Project
    # Caller serializes the owner first. The project lock also protects the
    # project-wide cap when two different members schedule in the same project.
    await db.scalar(select(Project.id).where(Project.id == project_id).with_for_update())
    config = get_config()
    for field, value, cap in ((CronJob.user_id, user_id, config.cron_max_jobs_per_user),
                              (CronJob.project_id, project_id, config.cron_max_jobs_per_project)):
        count = await db.scalar(select(func.count()).select_from(CronJob).where(
            field == value, CronJob.is_deleted.is_(False)))
        if count >= cap:
            raise ValueError("Cron job quota exceeded")


def _saved_template(template):
    from autopilot.template import TEMPLATE_KIND, TEMPLATE_VERSION, is_marketing_template

    if is_marketing_template(template):
        return {**template, "kind": TEMPLATE_KIND, "version": TEMPLATE_VERSION}
    return template or None


def new_job(user_id, workspace_id, create, now):
    job_id = ascending("cron")
    schedule = create.schedule.model_dump()
    if create.schedule.kind == "every" and not create.schedule.anchor_ms:
        schedule["anchor_ms"] = int(now.timestamp() * 1000)
    normalized = schedule_from_dict(schedule)
    next_run = apply_stagger(compute_next_run_at(normalized, now), normalized, job_id) if create.enabled else None
    return CronJob(id=job_id, user_id=user_id, workspace_id=workspace_id,
        project_id=create.project_id, session_id=create.session_id, name=create.name,
        description=create.description, enabled=create.enabled, schedule=schedule,
        task_prompt=create.task_prompt, agent=create.agent, model=create.model,
        timeout_seconds=create.timeout_seconds, delivery=create.delivery.model_dump() if create.delivery else {},
        template=_saved_template(create.template),
        delete_after_run=create.delete_after_run if create.delete_after_run is not None else create.schedule.kind == "at",
        max_retries=create.max_retries, next_run_at=next_run, revision=1, created_at=now, updated_at=now)


def update_job(job, patch, now):
    values = {"updated_at": now, "revision": job.revision + 1}
    for key in ("name", "description", "task_prompt", "agent", "model", "timeout_seconds", "enabled"):
        if getattr(patch, key) is not None:
            values[key] = getattr(patch, key)
    if patch.delivery is not None:
        values["delivery"] = patch.delivery.model_dump()
    if patch.template is not None:
        values["template"] = _saved_template(patch.template)
    if patch.schedule is not None:
        values["schedule"] = patch.schedule.model_dump()
        if patch.schedule.kind == "every" and not patch.schedule.anchor_ms:
            values["schedule"]["anchor_ms"] = int(now.timestamp() * 1000)
    if patch.schedule is not None or patch.enabled is not None:
        schedule = schedule_from_dict(values.get("schedule", job.schedule))
        values["next_run_at"] = (apply_stagger(compute_next_run_at(schedule, now), schedule, job.id)
            if schedule and values.get("enabled", job.enabled) else None)
    for key, value in values.items():
        setattr(job, key, value)


def require_legacy_job(job):
    if job.assistant_session_id is not None:
        raise ValueError("ASSISTANT_SCHEDULE_COMMAND_REQUIRED: use the private assistant schedule command with its current revision")
