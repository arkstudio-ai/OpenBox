"""Durable composition work for the OpenBox worker and the 5090 render queue."""

from datetime import UTC, datetime
from uuid import UUID

from dbos import DBOS
from pydantic import BaseModel
from sqlalchemy import select, update

from core.config import get_config
from core.log import create_logger
from task_queue.config import TaskQueueSettings
from task_queue.registry import QueueSpec, TaskContext, TaskRegistry, TaskSpec
from task_queue.service import TaskService
from task_queue.store import TaskRequest
from task_queue.worker import step
from video import hyperframes
from video.timeline import Timeline

log = create_logger("video.hyperframes_tasks")
QUEUE = "hyperframes-compose"
COMPOSE = "video.hyperframes.compose.v1"
PREVIEW = "video.hyperframes.preview.v1"
TASK_ID = "hyperframes_queue_task_id"
WAITING = "waiting_dispatch"
TERMINAL = {"completed", "failed", "cancelled"}
ACTIVE = {WAITING, "submitting", "in_progress"}
# Bound one workflow's occupancy of a slot even when the renderer disappears.
POLL_ATTEMPTS = 225


class Composition(BaseModel):
    job_id: str


class Preview(BaseModel):
    session_id: str
    preview_id: str
    timeline: Timeline


def enabled() -> bool:
    return get_config().video_compose.hyperframes_task_queue


def owns(job) -> bool:
    return bool((getattr(job, "request_data", None) or {}).get(TASK_ID))


def service() -> TaskService:
    registry = TaskRegistry()
    register(registry)
    return TaskService(TaskQueueSettings.from_env(), registry)


async def enqueue(db, job, workspace_id: str) -> None:
    async with service() as tasks:
        task_id = await tasks.enqueue(
            await db.connection(),
            COMPOSE,
            {"job_id": job.id},
            workspace_id=workspace_id,
            business_id=job.id,
            idempotency_key=job.id,
        )
    job.status = WAITING
    job.request_data = {**job.request_data, TASK_ID: str(task_id)}


async def cancel_waiting(job_id: str, user_id: str, workspace_id: str) -> bool:
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from trajectory.jobs import record_job_in_tx

    async with get_db_session() as db:
        job = await db.scalar(
            select(VideoJob)
            .where(
                VideoJob.id == job_id,
                VideoJob.user_id == user_id,
                VideoJob.status == WAITING,
            )
            .with_for_update()
        )
        if job is None or not owns(job):
            return False
        asset = await db.get(FileAsset, job.output_asset_id)
        if asset is None or asset.workspace_id != workspace_id:
            return False
        now = datetime.now(UTC)
        await db.execute(
            update(TaskRequest)
            .where(
                TaskRequest.id == UUID(job.request_data[TASK_ID]),
                TaskRequest.workspace_id == workspace_id,
                TaskRequest.business_id == job.id,
            )
            .values(cancelled_at=now)
        )
        job.status, job.completed_at, job.updated_at = "cancelled", now, now
        asset.status = "failed"
        await record_job_in_tx(db, job)
        return True


def _ensure_business_db() -> None:
    from db import base, models  # noqa: F401

    if base._engine is None:
        url = TaskQueueSettings.from_env().postgres_url.set(drivername="postgresql+asyncpg")
        base.init_engine(url.render_as_string(hide_password=False), pool_size=4, pool_overflow=2)


async def _load(ctx: TaskContext, job_id: str):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    _ensure_business_db()
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        if (
            job is None
            or ctx.business_id != job_id
            or job.kind != "compose"
            or job.model != hyperframes.ENGINE
            or (job.request_data or {}).get(TASK_ID) != str(ctx.task_id)
        ):
            return None
        asset = await db.get(FileAsset, job.output_asset_id)
        if asset is None or asset.user_id != job.user_id or asset.workspace_id != ctx.workspace_id:
            raise ValueError("Composition does not match its workspace.")
        return job


@step(name="hyperframes.compose.dispatch", retries_allowed=True, max_attempts=3)
async def _dispatch(ctx: TaskContext, job_id: str) -> str:
    from core.oss import get_oss
    from tool import video_compose as vc, video_production as vp
    from video.job_recovery import _recovery_context

    job = await _load(ctx, job_id)
    if job is None:
        return "cancelled"
    if job.status in TERMINAL or job.provider_task_id:
        return job.status
    if job.status == WAITING and not await vp._update_job(
        job.id, expected_statuses={WAITING}, status="submitting"
    ):
        return "cancelled"
    context = _recovery_context(job)
    context.workspace_id = ctx.workspace_id
    context.production_output_language = job.request_data.get("narration_locale", "")
    timeline = Timeline.model_validate(job.request_data["timeline"])
    narration = {
        int(index): tuple(selection)
        for index, selection in job.request_data.get("narration_voices", {}).items()
    }
    oss = get_oss()
    render_timeline, originals = await vc._render_sources(timeline, context, oss)
    plan = hyperframes.compile_plan(render_timeline)
    provider_id = await vc._submit_hyperframes(job, timeline, plan, originals, narration, context, oss)
    saved = await vp._update_job(
        job.id,
        expected_statuses={"submitting"},
        status="in_progress",
        provider_task_id=provider_id,
        started_at=datetime.now(UTC),
        attempt=1,
    )
    return "in_progress" if saved else "cancelled"


@step(name="hyperframes.compose.poll")
async def _poll(ctx: TaskContext, job_id: str) -> str:
    from tool.video_compose import poll_compose_job

    job = await _load(ctx, job_id)
    if job is None:
        return "cancelled"
    if job.status in TERMINAL:
        return job.status
    try:
        current = await poll_compose_job(job, from_task_worker=True)
        return current.status if current else "cancelled"
    except Exception as exc:
        log.warning("HyperFrames composition poll deferred job=%s error=%s", job_id, type(exc).__name__)
        return "in_progress"


@step(name="hyperframes.compose.fail")
async def _fail(ctx: TaskContext, job_id: str, error: str) -> str:
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from tool.video_compose import _notify_footage
    from trajectory.jobs import record_job_in_tx
    from video.ready import managed

    job = await _load(ctx, job_id)
    if job is None:
        return "cancelled"
    async with get_db_session() as db:
        current = await db.get(VideoJob, job_id, with_for_update=True)
        if current.status not in ACTIVE:
            return current.status
        now = datetime.now(UTC)
        current.status, current.error, current.completed_at, current.updated_at = "failed", error, now, now
        current.result_data = {**(current.result_data or {}), "completion_delivery_pending": managed(current)}
        asset = await db.get(FileAsset, current.output_asset_id)
        if asset is not None:
            asset.status = "failed"
        await record_job_in_tx(db, current)
    await _notify_footage(current, "failed")
    return "failed"


async def compose(ctx: TaskContext, payload: Composition) -> dict:
    job_id = payload.job_id
    try:
        state = await _dispatch(ctx, job_id)
    except Exception as exc:
        log.warning("HyperFrames dispatch failed job=%s error=%s", job_id, type(exc).__name__)
        state = await _fail(ctx, job_id, "HyperFrames could not submit the composition.")
    for _ in range(POLL_ATTEMPTS):
        if state in TERMINAL:
            break
        await DBOS.sleep_async(4)
        state = await _poll(ctx, job_id)
    if state not in TERMINAL:
        state = await _fail(ctx, job_id, "HyperFrames did not finish in time.")
    return {"job_id": job_id, "status": state}


@step(name="hyperframes.preview.dispatch", retries_allowed=True, max_attempts=3)
async def _dispatch_preview(ctx: TaskContext, payload: Preview) -> tuple[str, str]:
    import hashlib
    import re

    from core.oss import get_oss
    from db.base import get_db_session
    from db.models.session import Session

    if ctx.business_id != payload.session_id or not re.fullmatch(r"[a-f0-9]{16,64}", payload.preview_id):
        raise ValueError("Invalid preview reference.")
    _ensure_business_db()
    async with get_db_session() as db:
        session = await db.get(Session, payload.session_id)
        if session is None or session.is_deleted or session.workspace_id != ctx.workspace_id:
            raise ValueError("Preview does not match its workspace.")
    key = hashlib.sha256(f"{session.id}:{payload.preview_id}".encode()).hexdigest()
    output = f"assets/{session.user_id}/production-narration/{session.id}/{payload.preview_id}/preview.mp4"
    job_id = await hyperframes.submit(
        hyperframes.compile_plan(payload.timeline),
        key=f"narration-{key}",
        oss=get_oss(),
        user=session.user_id,
    )
    return job_id, output


@step(name="hyperframes.preview.poll", retries_allowed=True, max_attempts=3)
async def _poll_preview(job_id: str, output_key: str, timeline: Timeline) -> str:
    from core.oss import get_oss

    state = await hyperframes.status(
        job_id,
        oss=get_oss(),
        output_key=output_key,
        canvas=timeline.canvas,
        duration_sec=timeline.duration_sec,
    )
    return state.status


async def preview(ctx: TaskContext, payload: Preview) -> dict:
    job_id, output_key = await _dispatch_preview(ctx, payload)
    for _ in range(POLL_ATTEMPTS):
        state = await _poll_preview(job_id, output_key, payload.timeline)
        if state in TERMINAL:
            return {"job_id": job_id, "status": state}
        await DBOS.sleep_async(4)
    return {"job_id": job_id, "status": "failed"}


def register(registry: TaskRegistry) -> None:
    registry.add_queue(QueueSpec(QUEUE, concurrency=3))
    registry.add_task(TaskSpec(COMPOSE, QUEUE, Composition, compose, cancel_from_queue=False))
    registry.add_task(TaskSpec(PREVIEW, QUEUE, Preview, preview))
