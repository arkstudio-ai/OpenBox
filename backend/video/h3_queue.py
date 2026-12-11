"""Durable H3 dispatch with one independent queue per provider."""

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime

from dbos import DBOS
from pydantic import BaseModel
from task_queue.config import TaskQueueSettings
from task_queue.registry import QueueSpec, TaskContext, TaskRegistry, TaskSpec
from task_queue.service import TaskService
from task_queue.worker import step
from tool.video_jusuanhub import METASO_MODEL
from tool.video_jusuanhub import MODEL as JUSUANHUB_MODEL

log = logging.getLogger(__name__)
WAITING = "waiting_dispatch"
TASK_ID = "h3_queue_task_id"
_LEGACY_TASK_ID = "metaso_queue_task_id"
_TERMINAL = {"completed", "failed", "cancelled"}
_SLOT_RELEASED = _TERMINAL | {"transfer_pending"}
_RECONCILE = "Provider submission outcome is unknown. Reconcile the original job before sending again."


class Payload(BaseModel):
    job_id: str


@dataclass(frozen=True)
class ProviderQueue:
    provider: str
    queue: str
    task: str


_ROUTES = {
    METASO_MODEL: ProviderQueue("metaso", "metaso-video", "video.metaso.generate.v1"),
    JUSUANHUB_MODEL: ProviderQueue(
        "jusuanhub", "jusuanhub-video", "video.jusuanhub.generate.v1"
    ),
}


def configured_for(target) -> bool:
    route = _route_for(target)
    if route is None:
        return False
    enabled = os.environ.get("OPENBOX_H3_QUEUE_ENABLED")
    if enabled is not None:
        return enabled == "1"
    return (
        route.provider == "metaso"
        and os.environ.get("OPENBOX_METASO_QUEUE_ENABLED") == "1"
    )


def _route_for(target) -> ProviderQueue | None:
    route = _ROUTES.get(target.model)
    if (
        route
        and getattr(target, "provider", None) == route.provider
        and getattr(target, "channel", None) == "jusuanhub"
    ):
        return route
    return None


def _task_id(job) -> str | None:
    request = job.request_data or {}
    return request.get(TASK_ID) or request.get(_LEGACY_TASK_ID)


def owns(job) -> bool:
    return bool(_task_id(job))


def unmanaged(request_data):
    from sqlalchemy import JSON, and_, type_coerce

    request = type_coerce(request_data, JSON)
    return and_(
        request[TASK_ID].as_string().is_(None),
        request[_LEGACY_TASK_ID].as_string().is_(None),
    )


async def enqueue(db, job, ctx, *, retry_key: str = "") -> None:
    """Couple the generation request and its workflow to the same commit."""
    registry = TaskRegistry()
    register(registry)
    async with TaskService(TaskQueueSettings.from_env(), registry) as tasks:
        task_id = await tasks.enqueue(
            await db.connection(),
            _ROUTES[job.model].task,
            {"job_id": job.id},
            workspace_id=ctx.workspace_id,
            business_id=job.id,
            idempotency_key=f"{job.id}:{retry_key}",
        )
    job.status = WAITING
    job.request_data = {**job.request_data, TASK_ID: str(task_id)}


async def cancel_waiting(job_id: str, ctx) -> bool:
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from session.internal_parts import begin_session_write
    from sqlalchemy import select

    async with get_db_session() as db:
        await begin_session_write(db)
        job = await db.scalar(
            select(VideoJob)
            .where(
                VideoJob.id == job_id,
                VideoJob.user_id == ctx.user_id,
                VideoJob.status == WAITING,
                VideoJob.provider_task_id.is_(None),
            )
            .with_for_update()
        )
        return job is not None and await cancel_waiting_in_tx(db, job, ctx.workspace_id)


async def cancel_waiting_in_tx(db, job, workspace_id: str) -> bool:
    """Cancel a locked waiting video and its queue request in the same commit."""
    from uuid import UUID

    from db.models.file_asset import FileAsset
    from sqlalchemy import update
    from task_queue.store import TaskRequest
    from trajectory.jobs import record_job_in_tx

    task_id = _task_id(job)
    if job.status != WAITING or job.provider_task_id or not task_id:
        return False
    asset = await db.get(FileAsset, job.output_asset_id)
    if asset is None or asset.workspace_id != workspace_id:
        return False
    now = datetime.now(UTC)
    await db.execute(
        update(TaskRequest)
        .where(
            TaskRequest.id == UUID(task_id),
            TaskRequest.workspace_id == workspace_id,
            TaskRequest.business_id == job.id,
        )
        .values(cancelled_at=now)
    )
    job.status, job.updated_at, job.completed_at, job.error = "cancelled", now, now, None
    asset.status = "failed"
    await record_job_in_tx(db, job)
    return True


def is_waiting_task(job, task_id: str) -> bool:
    return job.status == WAITING and not job.provider_task_id and _task_id(job) == task_id


def _ensure_business_database() -> None:
    from db import base

    if base._engine is None:
        settings = TaskQueueSettings.from_env()
        base.init_engine(
            settings.postgres_url.set(drivername="postgresql+asyncpg").render_as_string(
                hide_password=False
            ),
            pool_size=4,
            pool_overflow=2,
        )


async def _load(ctx: TaskContext, job_id: str):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    _ensure_business_database()
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        if job is None or job.kind != "segment" or _task_id(job) != str(ctx.task_id):
            return None
        asset = await db.get(FileAsset, job.output_asset_id)
        if (
            asset is None
            or asset.workspace_id != ctx.workspace_id
            or asset.user_id != job.user_id
        ):
            raise ValueError("Queued video does not match its workspace")
        return job


async def _fail(job, *, message: str, detail: dict | None = None) -> None:
    from tool import video_production as vp

    changed = await vp._update_job(
        job.id,
        expected_statuses={WAITING, "submitting"},
        status="failed",
        error=message,
        completed_at=datetime.now(UTC),
        result_data={
            "completion_delivery_pending": True,
            "submit_error": detail or {"submission_outcome": "not_sent"},
        },
    )
    if changed:
        await vp._mark_asset(job.output_asset_id, status="failed")


async def _payload(job, ctx, target, settings):
    from core.config import get_config
    from tool import video_production as vp
    from tool import video_providers

    request = job.request_data
    refs = [
        vp.VideoInputRef(asset_id=asset, role=role)
        for asset, role in zip(
            request["input_asset_ids"], request["roles"], strict=True
        )
    ]
    options = {}
    if request.get("motion_approval_hash"):
        # Reload the immutable material scope of the job that passed approval
        # at reservation. The editable conversation may have moved on.
        options = await _motion_inputs(job, refs, target)
    inputs, roles = await vp._resolve_open_inputs(refs, ctx, **({"private_voice": True} if options else {}))
    provider_keys = await vp._prepare_provider_inputs(
        target, {**request, "prompt": job.prompt, **options}, inputs, roles, ctx
    )
    signed = vp._presigned_provider_refs(
        inputs,
        input_url_ttl_seconds=settings.provider_input_url_ttl_seconds,
        roles=roles,
        **({"provider_image_keys": provider_keys} if provider_keys else {}),
    )
    path, body = video_providers.build_payload(
        target,
        prompt=job.prompt,
        refs=signed,
        resolution=request["resolution"],
        ratio=request["ratio"],
        duration=request["duration"],
        generate_audio=request["generate_audio"],
        watermark=request["watermark"],
        seed=request.get("seed"),
        declared=video_providers.declared_model(target.model, get_config()),
    )
    return (
        path,
        body,
        {ref["url"]: row.id for ref, row in zip(signed, inputs, strict=True)},
    )


async def _motion_inputs(job, refs, target):
    from db.base import get_db_session
    from db.models.media_template import MediaTemplateEdition
    from light import motion_render
    from light.media_motion_spec import MotionSpec
    from tool.video_production import MotionTake, content_hash
    from tool.video_providers import VideoRequestError

    receipt = job.request_data.get("motion_queue_approval") or {}
    snapshot = receipt.get("request")
    if not snapshot or content_hash(snapshot) != job.request_data["motion_approval_hash"]:
        raise VideoRequestError("排队作业缺少有效的动作模板确认记录，生成请求尚未发送，请重新确认。")
    args = MotionTake.model_validate(snapshot)
    if args.input_assets != refs or args.model != job.model or target.model != job.model:
        raise VideoRequestError("排队作业与已确认的动作模板素材不符，生成请求尚未发送。")
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, receipt["edition_id"])
    if not edition or not edition.motion_spec:
        raise VideoRequestError("排队作业的动作模板版本不可用，生成请求尚未发送。")
    pinned = {"id": edition.id, "motion_spec": MotionSpec.model_validate(edition.motion_spec).public_spec()}
    motion_render.validate_parameters(args, pinned)
    return {"motion_pin": pinned, "motion_args": args}


async def _legacy_in_flight(job) -> bool:
    """Let pre-queue jobs on this exact account drain before the new queue posts."""
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from sqlalchemy import JSON, select, type_coerce

    async with get_db_session() as db:
        row = await db.scalar(
            select(VideoJob.id)
            .where(
                VideoJob.kind == "segment",
                VideoJob.status.in_(
                    ("submitting", "queued", "in_progress", "generating")
                ),
                type_coerce(VideoJob.request_data, JSON)[
                    "provider_route_fingerprint"
                ].as_string()
                == job.request_data["provider_route_fingerprint"],
                unmanaged(VideoJob.request_data),
            )
            .limit(1)
        )
        return row is not None


# Keep the original checkpoint names for workflows submitted before the second route was added.
@step(name="metaso.dispatch")
async def _dispatch(
    task_id: str, workspace_id: str, job_id: str, attempt: int
) -> str | float:
    from uuid import UUID

    from agent.trajectory import service_scope
    from light import motion_batch
    from light.motion_voice import ChangedRecording, UnavailableRecording
    from tool import video_production as vp
    from tool import video_providers

    from video.job_recovery import _recovery_context

    job = await _load(TaskContext(UUID(task_id), workspace_id, job_id), job_id)
    if job is None:
        return "cancelled"
    if job.status in _TERMINAL:
        return job.status
    if job.provider_task_id:
        return "accepted"
    if job.status == "submitting":
        # The process may have stopped between the POST and saving its receipt.
        # Keep the account slot held while the original receipt is reconciled.
        await vp._update_job(job.id, expected_statuses={"submitting"}, error=_RECONCILE)
        return "unknown"
    if job.status != WAITING:
        raise RuntimeError(f"Invalid queued video state: {job.status}")

    ctx = _recovery_context(job)
    ctx.workspace_id, ctx.project_id = workspace_id, job.project_id or ""
    try:
        target, settings = vp._configured_target(job.model)
        if not _route_for(target) or video_providers.provider_route_mismatch(
            job.request_data, target
        ):
            await _fail(
                job,
                message="The original H3 route has changed. No request was sent.",
            )
            return "failed"
    except Exception as exc:  # noqa: BLE001 - Preparation cannot charge the provider.
        log.warning("H3 route unavailable job=%s error=%s", job.id, type(exc).__name__)
        await _fail(job, message=vp._public_error(exc))
        return "failed"

    if await _legacy_in_flight(job):
        return "legacy_pending"

    try:
        path, body, assets = await _payload(job, ctx, target, settings)
    except UnavailableRecording as exc:
        if attempt < 3:
            return float(5 * attempt)
        await _fail(job, message=str(exc), detail={"submission_outcome": "not_sent",
                                                  "code": "motion_recording_unavailable"})
        return "failed"
    except ChangedRecording as exc:
        await _fail(job, message=str(exc), detail={"submission_outcome": "not_sent",
                                                  "code": "motion_recording_changed"})
        return "failed"
    except Exception as exc:  # noqa: BLE001 - Preparation cannot charge the provider.
        log.warning("H3 preparation failed job=%s error=%s", job.id, type(exc).__name__)
        await _fail(job, message=vp._public_error(exc))
        return "failed"

    if motion_batch.is_child(job):
        claimed = await motion_batch.claim_child_dispatch(ctx, job, waiting_task_id=task_id)
    else:
        claimed = await vp._update_job(
            job.id, expected_statuses={WAITING}, status="submitting", error=None
        )
    if not claimed:
        return "cancelled"

    try:
        async with service_scope(ctx, job=job, asset_urls=assets):
            response = await video_providers.submit(
                target, path, body, idempotency_key=job.id
            )
        provider_id = video_providers.extract_task_id(target, response)
    except Exception as exc:  # noqa: BLE001 - Unclassified errors may have created a paid job.
        detail = video_providers.submission_rejection(exc, channel=target.channel)
        if detail and detail.get("submission_outcome") == "rejected":
            retry: str | float | None = None
            if detail["code"] == "video_provider_rate_limited" and attempt < 3:
                retry = "rate_limited"
            elif (
                detail["code"] == "jusuanhub_content_safety_unavailable"
                and attempt == 1
            ):
                retry = video_providers.submission_retry_delay(
                    exc, channel=target.channel
                )
            if retry is not None:
                await vp._update_job(
                    job.id,
                    expected_statuses={"submitting"},
                    status=WAITING,
                    error=detail["message"],
                )
                return retry
            await _fail(job, message=detail["message"], detail=detail)
            return "failed"
        log.warning(
            "H3 submission requires reconciliation job=%s error=%s",
            job.id,
            type(exc).__name__,
        )
        await vp._update_job(job.id, expected_statuses={"submitting"}, error=_RECONCILE)
        return "unknown"

    await vp._update_job(
        job.id,
        expected_statuses={"submitting"},
        provider_task_id=provider_id,
        status="in_progress",
        started_at=datetime.now(UTC),
        attempt=1,
        error=None,
    )
    return "accepted"


@step(name="metaso.poll")
async def _poll(task_id: str, workspace_id: str, job_id: str) -> str:
    from uuid import UUID

    from video.job_recovery import _recover_job

    ctx = TaskContext(UUID(task_id), workspace_id, job_id)
    job = await _load(ctx, job_id)
    if job is None:
        return "cancelled"
    if job.status in _TERMINAL:
        return job.status
    if not job.provider_task_id:
        return "unknown"
    try:
        await _recover_job(job, wake_inbox=False)
    except Exception as exc:  # noqa: BLE001 - Poll failures must retain the slot.
        log.warning("H3 poll deferred job=%s error=%s", job.id, type(exc).__name__)
        return "poll_error"
    current = await _load(ctx, job_id)
    # Existing output recovery owns transfers once the provider is done. A
    # storage outage cannot keep an already-finished provider task in a slot.
    if current and current.status in {"finalizing", "transfer_failed"}:
        return "transfer_pending"
    return current.status if current else "cancelled"


async def generate(ctx: TaskContext, payload: Payload) -> dict:
    args = (str(ctx.task_id), ctx.workspace_id, payload.job_id)
    attempt = 1
    while True:
        state = await _dispatch(*args, attempt)
        if state == "rate_limited":
            await DBOS.sleep_async(15 * attempt)
            attempt += 1
        elif state == "legacy_pending":
            await DBOS.sleep_async(15)
        elif isinstance(state, float):
            # A preflight failed before POST or the upstream explicitly refused admission.
            await DBOS.sleep_async(state)
            attempt += 1
        else:
            break
    while state not in _SLOT_RELEASED:
        await DBOS.sleep_async(30 if state in {"unknown", "poll_error"} else 5)
        state = await _poll(*args)
    return {"job_id": payload.job_id, "status": state}


def register(registry: TaskRegistry) -> None:
    for route in _ROUTES.values():
        name = f"OPENBOX_{route.provider.upper()}_QUEUE_CONCURRENCY"
        limit = int(os.environ.get(name, "15"))
        registry.add_queue(
            QueueSpec(route.queue, concurrency=limit, max_dynamic_concurrency=15)
        )
        registry.add_task(
            TaskSpec(
                route.task, route.queue, Payload, generate, cancel_from_queue=False
            )
        )
