"""Persisted video jobs, their reserved assets, and idempotent delivery and transfer."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager, nullcontext
from weakref import WeakKeyDictionary
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from agent.driver import LeaseLostError
from core.log import create_logger
from question.runtime import RunRevoked
from tool.framework.tool import ToolContext
from video import ready as video_ready, transfer
from video.providers import generation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from db.models.video_job import VideoJob


log = create_logger("video.jobs")
DIRECT_CLAIM = "direct-delivery"


async def finish_paid_submission(operation):
    """Drain the admitted POST and its durable receipt even through repeated turn cancellations."""
    task = asyncio.create_task(operation)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    result = task.result()
    if interrupted:
        raise asyncio.CancelledError
    return result


def _safe_filename(requested: str | None, job_id: str, *, rendered: bool = False) -> str:
    fallback = f"{'final' if rendered else 'segment'}-{job_id}.mp4"
    raw = PurePosixPath(requested or fallback).name
    stem = re.sub(r"\.(mp4|mov|webm|m4v)$", "", raw, flags=re.IGNORECASE)
    stem = re.sub(r"[^\w.\-\u4e00-\u9fff]", "_", stem).strip("._") or fallback[:-4]
    return f"{stem[:180]}.mp4"


def _safe_audio_filename(requested: str | None, job_id: str) -> str:
    raw = PurePosixPath(requested or f"speech-{job_id}.mp3").name
    stem = re.sub(r"\.(mp3|wav|m4a|aac|ogg)$", "", raw, flags=re.IGNORECASE)
    stem = re.sub(r"[^\w.\-\u4e00-\u9fff]", "_", stem).strip("._") or f"speech-{job_id}"
    return f"{stem[:180]}.mp3"


async def find_owned_asset(ref: str, ctx: ToolContext, *, ready: bool = True):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    value = ref.strip()
    if value.startswith("asset:"):
        value = value[6:]
    conditions = [FileAsset.user_id == ctx.user_id, FileAsset.is_deleted.is_(False)]
    if ready:
        conditions.append(FileAsset.status == "ready")
    async with get_db_session() as db:
        row = (
            await db.execute(select(FileAsset).where(FileAsset.id == value, *conditions))
        ).scalar_one_or_none()
        if row:
            return row
        name = PurePosixPath(value).name
        if not name:
            return None
        if ctx.session_id:
            row = (
                await db.execute(
                    select(FileAsset)
                    .where(FileAsset.name == name, FileAsset.session_id == ctx.session_id, *conditions)
                    .order_by(FileAsset.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row:
                return row
        return (
            await db.execute(
                select(FileAsset)
                .where(FileAsset.name == name, *conditions)
                .order_by(FileAsset.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def remaining_daily_submits(ctx: ToolContext) -> int | None:
    from core.config import get_config

    limit = get_config().video_generation.daily_job_limit
    return max(0, limit - await daily_submit_count(ctx)) if limit > 0 else None


async def daily_submit_count(ctx: ToolContext) -> int:
    from sqlalchemy import func

    from db.base import get_db_session
    from db.models.video_job import VideoJob

    since = datetime.now(timezone.utc) - timedelta(days=1)
    async with get_db_session() as db:
        return int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(VideoJob)
                    .where(
                        VideoJob.user_id == ctx.user_id,
                        VideoJob.kind == "segment",
                        VideoJob.created_at >= since,
                    )
                )
            ).scalar_one()
            or 0
        )


def submission_unknown(job) -> bool:
    """Read persisted and pre-structured receipts, including a lost worker after dispatch."""
    if job.provider_task_id:
        return False
    outcome = ((job.result_data or {}).get("submit_error") or {}).get("submission_outcome")
    if outcome:
        return outcome == "ambiguous"
    error = job.error or ""
    if error.startswith("Submission outcome may be ambiguous;") or job.status == "submitting":
        return True
    if job.status == "cancelled" and (error == "cancelled" or error.startswith("cancelled locally")):
        return True
    if not (job.request_data or {}).get("client_token"):
        return False
    # Legacy IMS writes have a client token but no structured outcome. Explicit
    # pre-submit refusals can be retried. Unknown post-submit failures need reconciliation.
    return (job.status == "dispatching" or
            (job.status == "failed" and not error.startswith(("not submitted:", "IMS Forbidden:", "IMS InvalidParameter",
                                                               "IMS NotConfigured:"))))


_sqlite_admission_locks = WeakKeyDictionary()


@asynccontextmanager
async def _output_reservation(ctx, *, serialize: bool):
    from sqlalchemy import text
    from db.base import get_db_session, get_engine
    from db.models.user import User

    sqlite = serialize and get_engine().dialect.name == "sqlite"
    # In-memory SQLite sessions can share a connection. Fence the transaction
    # locally before BEGIN IMMEDIATE also fences other processes.
    lock = _sqlite_admission_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock()) if sqlite else nullcontext()
    async with lock, get_db_session() as db:
        if sqlite:
            await db.execute(text("BEGIN IMMEDIATE"))
        elif serialize:
            await db.execute(select(User.id).where(User.id == ctx.user_id).with_for_update())
        yield db


async def create_pending_job(
    *,
    ctx: ToolContext,
    kind: str,
    idempotency_key: str,
    model: str | None,
    prompt: str | None,
    request_data: dict[str, Any],
    filename: str | None,
    request_hash: str,
    production_id: str | None = None,
    segment_id: str | None = None,
    output_mime: str = "video/mp4",
    transient: bool = False,
    prompt_hash: str | None = None,
    reserve_output: bool = True,
    admit_new: Callable[[AsyncSession], Awaitable[VideoJob | None]] | None = None,
) -> tuple[Any, Any, bool]:
    """Reserve job+asset before a paid/remote call; return existing on a race."""
    from core.identifier import ascending
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from sandbox.assets import _session_project

    async def find_existing(db):
        existing = await db.scalar(select(VideoJob).where(
            VideoJob.user_id == ctx.user_id, VideoJob.kind == kind, VideoJob.idempotency_key == idempotency_key,
        ))
        if existing is None:
            return None
        if admit_new and existing.session_id != (ctx.session_id or None):
            raise RuntimeError("This idempotency key is already in use in another conversation")
        if existing.request_hash and existing.request_hash != request_hash:
            raise idempotency_conflict_error(idempotency_key, existing)
        asset = await db.get(FileAsset, existing.output_asset_id) if existing.output_asset_id else None
        return existing, asset, False

    if admit_new is None:
        async with get_db_session() as db:
            existing = await find_existing(db)
            if existing:
                return existing

    job_id = ascending("video")
    if ctx.message_id:
        request_data = {**request_data, "submit_message_id": ctx.message_id}
    if not reserve_output:
        # Nothing is produced: transcription of an existing audio asset writes
        # its result into the job row, and reserving an empty asset would leave
        # a permanently pending file in the resource centre.
        now = datetime.now(timezone.utc)
        async with get_db_session() as db:
            project_id = ctx.project_id or await _session_project(db, ctx.session_id, ctx.user_id)
            job = VideoJob(
                id=job_id,
                user_id=ctx.user_id,
                session_id=ctx.session_id or None,
                project_id=project_id or None,
                kind=kind,
                production_id=production_id,
                segment_id=segment_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                prompt_hash=prompt_hash,
                status="dispatching",
                model=model,
                prompt=prompt,
                request_data=request_data,
                result_data={},
                output_asset_id=None,
                attempt=0,
                created_at=now,
                updated_at=now,
            )
            db.add(job)
            try:
                from trajectory.jobs import record_job_in_tx
                await record_job_in_tx(db, job, submitted=True)
                await db.commit()
                return job, None, True
            except IntegrityError:
                await db.rollback()
                existing = await find_existing(db)
                if existing:
                    return existing
                raise

    asset_id = ascending("asset")
    name = (
        _safe_audio_filename(filename, job_id)
        if output_mime == "audio/mpeg"
        else _safe_filename(filename, job_id, rendered=kind == "render" or bool(request_data.get("final_clip")))
    )
    key = f"assets/{ctx.user_id}/{asset_id}/{name}"
    now = datetime.now(timezone.utc)
    async with _output_reservation(ctx, serialize=admit_new is not None) as db:
        if admit_new:
            existing = await find_existing(db)
            if existing:
                return existing
            previous = await admit_new(db)
            if previous:
                return previous, await db.get(FileAsset, previous.output_asset_id), False
        project_id = ctx.project_id or await _session_project(db, ctx.session_id, ctx.user_id)
        if kind == "segment":
            from video.review_quote import admit_shot
            await admit_shot(db, ctx, key=idempotency_key, model=model, request=request_data)
            from video import shot_review
            review = await shot_review.policy(db, ctx, idempotency_key)
            if request_data.get("final_clip") and (review or production_id or segment_id or request_data.get("shot")):
                from video.providers.router import VideoRequestError
                raise VideoRequestError("A production shot cannot be delivered before review and assembly.")
            if review:
                request_data = {**request_data, "background_review": review}
        watermark = None
        intermediate = kind == "segment" and bool(production_id or segment_id or request_data.get("shot"))
        if output_mime == "video/mp4" and not transient and not intermediate and ctx.workspace_id:
            from assets.watermark import delivery_link, requires_delivery_watermark

            # API-key sessions and the Task or scheduled sessions they start deliver the original.
            if await requires_delivery_watermark(db, ctx.workspace_id, ctx.session_id):
                watermark = delivery_link(ctx.workspace_id, asset_id, key)
        asset = FileAsset(
            id=asset_id,
            user_id=ctx.user_id,
            workspace_id=ctx.workspace_id,
            session_id=ctx.session_id,
            project_id=project_id or None,
            name=name,
            oss_key=key,
            mime=output_mime,
            size=0,
            status="pending",
            source="agent",
            transient=transient,
            watermark=watermark,
            created_at=now,
        )
        job = VideoJob(
            id=job_id,
            user_id=ctx.user_id,
            session_id=ctx.session_id or None,
            project_id=project_id or None,
            kind=kind,
            production_id=production_id,
            segment_id=segment_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            prompt_hash=prompt_hash,
            status="submitting" if kind == "segment" else "dispatching",
            model=model,
            prompt=prompt,
            request_data=request_data,
            result_data={},
            output_asset_id=asset_id,
            attempt=0,
            created_at=now,
            updated_at=now,
        )
        db.add(asset)
        db.add(job)
        try:
            from trajectory.jobs import record_job_in_tx
            await record_job_in_tx(db, job, submitted=True)
            await db.commit()
            return job, asset, True
        except IntegrityError:
            await db.rollback()
            existing = await find_existing(db)
            if existing:
                return existing
            raise


def idempotency_conflict_error(idempotency_key: str, existing: Any) -> Exception:
    """The caller reused a key that already names a *different* request.

    Keys are scoped per user and kind, not per conversation, so a key pattern
    like ``light_video:<session>:1`` collides with the same person's clip from
    an earlier day. Scrubbing this to "operation failed" (2026-11-09 light-test)
    left the model retrying the same key five times; the message names only the
    caller's own key and the stored job's age, so it is safe to surface.
    """
    from video.providers.router import VideoRequestError

    created = getattr(existing, "created_at", None)
    when = created.strftime("%Y-%m-%d %H:%M UTC") if created is not None else "earlier"
    return VideoRequestError(
        f"idempotency key conflict: '{idempotency_key}' already belongs to a different request submitted "
        f"{when} (job {getattr(existing, 'id', '?')}). A key only retries the identical request; "
        "this is a new take, so submit again with a new key that is unique to this conversation "
        "(for example this session id plus the shot number and the current time). "
        "Do not resubmit the same key."
    )


async def existing_job_for_key(ctx: ToolContext, kind: str, idempotency_key: str):
    """The caller's job already reserved under this idempotency key, if any."""
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return (
            await db.execute(
                select(VideoJob).where(
                    VideoJob.user_id == ctx.user_id,
                    VideoJob.kind == kind,
                    VideoJob.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()


async def interrupted_batch_generations(ctx: ToolContext, request_hash: str):
    """Paid shots from an interrupted batch or a prior run serving this same user input."""
    from sqlalchemy import JSON, type_coerce
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from session.tool_part_identity import interrupted_nested_inputs

    sources = interrupted_nested_inputs(ctx, "video_generate").c
    query = select(VideoJob).where(
        VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id,
        VideoJob.project_id == (ctx.project_id or None), VideoJob.kind == "segment",
        VideoJob.request_hash == request_hash, sources.arguments["idempotency_key"].as_string() == VideoJob.idempotency_key,
        type_coerce(VideoJob.request_data, JSON)["submit_run_id"].as_string() == sources.run_id,
    ).order_by(VideoJob.created_at)
    async with get_db_session() as db:
        return (await db.scalars(query)).unique().all()


async def owned_job(job_id: str, ctx: ToolContext, kind: str):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return (
            await db.execute(
                select(VideoJob).where(
                    VideoJob.id == job_id,
                    VideoJob.user_id == ctx.user_id,
                    VideoJob.kind == kind,
                )
            )
        ).scalar_one_or_none()


async def claim_failed_analysis(job) -> bool:
    """Only one caller may resume a given failed version of an analysis."""
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from trajectory.jobs import record_job_in_tx

    async with get_db_session() as db:
        changed = await db.execute(update(VideoJob).where(
            VideoJob.id == job.id, VideoJob.kind.in_(("analyze", "screen_text")),
            VideoJob.status == "failed", VideoJob.updated_at == job.updated_at,
        ).values(status="dispatching", error=None, completed_at=None, updated_at=datetime.now(timezone.utc)))
        if not changed.rowcount:
            return False
        await record_job_in_tx(db, await db.get(VideoJob, job.id))
        return True


class ProviderTaskConflict(ValueError):
    def __init__(self, task_id: str):
        self.task_id = task_id
        super().__init__("Provider task identity conflicts with an existing receipt; reconcile before retrying.")


async def bind_provider_task(db, job, task_id: str) -> None:
    """Bind once inside the job update transaction. Legacy routes share every namespace."""
    from sqlalchemy import JSON, or_, text, type_coerce
    from sqlalchemy.orm.attributes import set_committed_value
    from db.models.video_job import VideoJob

    if db.get_bind().dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                         {"scope": f"video-receipt:{job.kind}:{task_id}"})
    other = VideoJob.__table__.alias("other_receipt")
    assigned = select(other.c.id).where(other.c.id != job.id, other.c.kind == job.kind,
                                        other.c.provider_task_id == task_id)
    route = (job.request_data or {}).get("provider_route_fingerprint")
    if job.kind == "segment" and route:
        previous = type_coerce(other.c.request_data, JSON)["provider_route_fingerprint"].as_string()
        assigned = assigned.where(or_(previous.is_(None), previous == "", previous == route))
    changed = await db.execute(update(VideoJob).where(
        VideoJob.id == job.id, or_(VideoJob.provider_task_id.is_(None), VideoJob.provider_task_id == task_id),
        ~assigned.exists(),
    ).values(provider_task_id=task_id).execution_options(synchronize_session=False))
    if not changed.rowcount:
        raise ProviderTaskConflict(task_id)
    set_committed_value(job, "provider_task_id", task_id)


async def update_job(job_id: str, *, expected_statuses=None, **values) -> bool:
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    values["updated_at"] = datetime.now(timezone.utc)
    async with get_db_session() as db:
        job = await db.scalar(select(VideoJob).where(VideoJob.id == job_id).with_for_update())
        if job is None or (expected_statuses is not None and job.status not in expected_statuses):
            return False
        if task_id := values.pop("provider_task_id", None):
            await bind_provider_task(db, job, task_id)
        from trajectory.jobs import CONTEXT_KEY, record_job_in_tx
        if "request_data" in values and (job.request_data or {}).get(CONTEXT_KEY):
            values["request_data"] = {**values["request_data"],
                                      CONTEXT_KEY: job.request_data[CONTEXT_KEY]}
        review = (job.request_data or {}).get("background_review") if (
            job.kind == "segment" and job.status != "completed" and values.get("status") == "completed") else None
        for key, value in values.items():
            setattr(job, key, value)
        if review:
            from video import shot_review
            shot_review.enqueue(db, job, review)
        await record_job_in_tx(db, job)
    if review:
        shot_review.notify()
    return True


_PRE_SUBMIT_STATUSES = {"submitting", "dispatching", "transcribing"}


async def close_refused_submit(job_id: str, exc: BaseException, *, status: str = "cancelled") -> None:
    """Close a job whose paid call the run fence refused before any provider I/O.

    capture_service_dispatch refuses a revoked run ahead of the request, so no
    task exists: a pre-submit row left behind would read as an ambiguous paid
    submit (or an in-flight duplicate) forever.
    """
    if not isinstance(exc, RunRevoked) or exc.boundary != "service":
        return
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    try:
        async with get_db_session() as db:
            job = await db.get(VideoJob, job_id)
        if job is None or job.provider_task_id or job.status not in _PRE_SUBMIT_STATUSES:
            return
        await update_job(
            job_id,
            status=status,
            error="not submitted: the run was stopped or replaced before the provider was called",
            completed_at=datetime.now(timezone.utc),
        )
        await mark_asset(job.output_asset_id, status="failed")
    except Exception:
        log.warning("could not close the refused submit of %s", job_id, exc_info=True)


async def mark_asset(asset_id: str | None, *, status: str, size: int | None = None,
                     expected_key: str | None = None) -> None:
    """Set an output asset's status (and size).

    ``expected_key``: change it only while it still names that object and is
    not deleted; a watermarked delivery can be re-keyed or removed meanwhile.
    """
    if not asset_id:
        return
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    values: dict[str, Any] = {"status": status}
    if size is not None:
        values["size"] = size
    scope = [FileAsset.id == asset_id]
    if expected_key is not None:
        scope.extend((FileAsset.oss_key == expected_key, FileAsset.is_deleted.is_(False)))
    from trajectory import enabled
    if status != "ready" or not enabled():
        async with get_db_session() as db:
            await db.execute(update(FileAsset).where(*scope).values(**values))
        return
    from trajectory.artifacts import capture_asset_in_tx
    async with get_db_session() as db:
        asset = await db.scalar(select(FileAsset).where(*scope).with_for_update())
        if asset is None or asset.is_deleted:
            return
        for key, value in values.items():
            setattr(asset, key, value)
        # The immutable job->output_asset relation supplies the original
        # callback identity; never attach a completion to the newest chat.
        from db.models.video_job import VideoJob
        from trajectory.jobs import record_job_in_tx
        job = await db.scalar(select(VideoJob).where(VideoJob.output_asset_id == asset_id))
        if job is not None:
            trace = await record_job_in_tx(db, job)
            await capture_asset_in_tx(db, trace, asset)


async def attach_completed(job, ctx: ToolContext, *, redeliver: bool = False) -> bool:
    from light import remake_case, wan_story
    if remake_case.owns_job(job) and job.kind == "segment":
        return False
    if remake_case.owns_job(job) and any(f":{version}:" in job.idempotency_key for version in wan_story.VERSIONS) and ctx.message_id:
        from db.base import get_db_session
        from db.models.session import Session
        async with get_db_session() as db:
            session = await db.get(Session, job.session_id)
            run = ((session.light_production or {}).get("run") or {}) if session else {}
        if not wan_story.is_complete_cut(run, job):
            return False
    if not job.output_asset_id or not ctx.message_id:
        return False
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from session.agent_event_log import prepare_agent_event_write

    try:
        async with get_db_session() as db:
            session = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id, run_fence=ctx.run_fence)
            stored = await db.scalar(select(VideoJob).where(VideoJob.id == job.id, VideoJob.user_id == ctx.user_id,
                VideoJob.session_id == ctx.session_id).with_for_update())
            if stored is None:
                return False
            if stored.attached_message_id:
                if stored.attached_message_id == DIRECT_CLAIM:
                    return False
                if not redeliver or await _delivered_in_turn(db, ctx, stored.output_asset_id):
                    return True
            asset = await db.get(FileAsset, job.output_asset_id)
            if not asset or asset.is_deleted:
                return False
            await attach_completed_locked(db, session, stored, asset, ctx)
        return True
    except (RunRevoked, LeaseLostError):
        raise
    except Exception:
        log.warning("video asset saved but chat attachment failed", exc_info=True)
        return False


async def attach_completed_locked(db, session, job, asset, ctx):
    """Commit a validated asset's chat card and its job receipt in the same transaction."""
    from db.models.video_production import VideoProduction, VideoSegment
    from models.message import FilePart, FileRelation
    from session.session import save_part_locked

    final = job.kind != "segment" or bool((job.request_data or {}).get("final_clip"))
    production = await db.get(VideoProduction, job.production_id) if job.production_id else None
    segment = await db.get(VideoSegment, job.segment_id) if job.segment_id else None
    if not job.attached_message_id:
        job.attached_message_id = ctx.message_id
        job.updated_at = datetime.now(timezone.utc)
    await save_part_locked(db, session,
        FilePart(
            path=f"/workspace/generated_videos/{asset.name}",
            mime_type=asset.mime,
            asset_id=asset.id,
            oss_key=asset.oss_key,
            size=asset.size,
            transient=False,
            relation=FileRelation(
                source_part_id=ctx.part_id or None,
                group_id=(
                    f"video:{job.production_id}:segment:{job.segment_id}"
                    if job.kind == "segment" and job.segment_id
                    else f"video:{job.production_id or job.id}:final"
                ),
                role="final" if final else "intermediate",
                kind="video_final" if final else "video_segment",
                label=(production.title if production else asset.name),
                caption=(
                    segment.script_text
                    if segment
                    else ((production.brief or production.title) if production else None)
                ),
                ordinal=(
                    segment.ordinal
                    if segment
                    else (job.request_data or {}).get("shot")
                ),
                revision=segment.revision if segment else None,
                metadata={
                    "production_id": job.production_id,
                    "segment_id": job.segment_id,
                    "job_id": job.id,
                    "transcript": segment.transcript_text if segment else None,
                    "stt_verdict": segment.stt_verdict if segment else None,
                    "stt_similarity": segment.stt_similarity if segment else None,
                    "subtitles": (
                        bool((job.request_data or {}).get("subtitles"))
                        if job.kind == "render"
                        else None
                    ),
                    "render_engine": (
                        (job.request_data or {}).get("render_engine")
                        if job.kind == "render"
                        else None
                    ),
                },
            ),
            session_id=ctx.session_id,
            message_id=ctx.message_id,
        ),
        is_new=True, user_id=ctx.user_id, run_fence=ctx.run_fence,
    )


async def _delivered_in_turn(db, ctx, asset_id: str) -> bool:
    """A later human request may re-deliver the same asset to a new turn."""
    from sqlalchemy import JSON, func, type_coerce
    from db.models.message import Message
    from db.models.part import Part
    turn = select(func.coalesce(Message.parent_id, Message.id)).where(Message.id == ctx.message_id,
        Message.session_id == ctx.session_id, Message.user_id == ctx.user_id).scalar_subquery()
    data = type_coerce(Part.data, JSON)
    delivered = select(Part.id).join(Message, Part.message_id == Message.id).where(
        Part.session_id == ctx.session_id, Part.user_id == ctx.user_id, Part.type == "file",
        data["asset_id"].as_string() == asset_id, data["relation"]["role"].as_string() == "final",
        func.coalesce(Message.parent_id, Message.id) == turn)
    return bool(await db.scalar(select(delivered.exists())))


def content_hash(value: Any) -> str:
    """Stable hash of a request, for idempotency-key conflict detection."""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


async def copy_provider_video_to_oss(url: str, oss, key: str, max_bytes: int, *, route=None) -> int:
    import httpx

    put_url = oss.presign_put(key, "video/mp4", expires_sec=3600)
    total = 0
    timeout = httpx.Timeout(120.0, read=1800.0)
    if route is not None:
        from video.providers.comfyui import client

        source_client = client(route, timeout)
    else:
        source_client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    async with source_client as source:
        async with source.stream("GET", url) as response:
            if response.is_error:
                raise transfer.TransferError("download", response.status_code,
                    expired=response.status_code in {401, 403} and transfer.signed_url_expired(str(response.url)))
            response.raise_for_status()
            declared = int(response.headers.get("content-length") or 0)
            if declared > max_bytes:
                raise RuntimeError("provider video exceeds configured output size limit")

            async def chunks():
                nonlocal total
                async for chunk in response.aiter_bytes(1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("provider video exceeds configured output size limit")
                    yield chunk

            headers = {"Content-Type": "video/mp4"}
            if declared:
                headers["Content-Length"] = str(declared)
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, write=1800.0)) as sink:
                uploaded = await sink.put(put_url, content=chunks(), headers=headers)
            if uploaded.status_code not in (200, 201, 204):
                raise transfer.TransferError("upload", uploaded.status_code)
    if total <= 0:
        raise RuntimeError("provider returned an empty video")
    head = await oss.head(key)
    if not head:
        raise RuntimeError("video is missing from OSS after upload")
    return head["size"] or total


async def _stop_transfer_in_tx(db, job, now: datetime) -> None:
    """End an exhausted transfer while its job row is locked."""
    from db.models.file_asset import FileAsset
    from trajectory.jobs import record_job_in_tx

    result_data = dict(job.result_data or {})
    job.status, job.error, job.completed_at, job.updated_at = "failed", transfer.LIMIT_MESSAGE, now, now
    job.result_data = {**result_data, "transfer": {
        **transfer.state(result_data), "stopped": True, "reason": "retry_limit", "next_retry_at": None}}
    if video_ready.managed(job):
        job.result_data = {**job.result_data, "completion_delivery_pending": True}
    asset = await db.get(FileAsset, job.output_asset_id) if job.output_asset_id else None
    if asset:
        asset.status = "failed"
    await record_job_in_tx(db, job)


async def stop_exhausted_transfer(job):
    """The budget also ends recovery when provider status lookup is unavailable."""
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        stored = await db.scalar(select(VideoJob).where(
            VideoJob.id == job.id, VideoJob.user_id == job.user_id,
        ).with_for_update())
        now = datetime.now(timezone.utc)
        if stored and stored.status == "transfer_failed" and transfer.exhausted(stored.result_data, now):
            await _stop_transfer_in_tx(db, stored, now)
        return stored


async def _settle_segment(job, asset):
    from billing.media import settle_generation

    request = job.request_data or {}
    duration = request.get("duration")
    return await settle_generation(job, asset, model_id=job.model or "", resolution=request.get("resolution"),
                                   duration_sec=float(duration) if isinstance(duration, (int, float)) and duration > 0 else None)


async def retry_segment_settlements(limit):
    from sqlalchemy import JSON, type_coerce
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    pending = type_coerce(VideoJob.result_data, JSON)["settlement_pending"].as_boolean().is_(True)
    async with get_db_session() as db:
        rows = (await db.execute(select(VideoJob, FileAsset).join(FileAsset, FileAsset.id == VideoJob.output_asset_id)
            .where(VideoJob.kind == "segment", VideoJob.status == "completed", pending,
                   FileAsset.user_id == VideoJob.user_id).order_by(VideoJob.updated_at, VideoJob.id).limit(limit))).all()
    settled = 0
    for job, asset in rows:
        try:
            credits = await _settle_segment(job, asset)
            async with get_db_session() as db:
                current = await db.scalar(select(VideoJob).where(VideoJob.id == job.id, pending).with_for_update())
                if current:
                    result = dict(current.result_data)
                    result.pop("settlement_pending", None)
                    result["credits"] = format(credits.normalize(), "f") if credits is not None else None
                    current.result_data = result
                    settled += 1
        except Exception:
            log.exception("Video settlement deferred job_id=%s", job.id)
            async with get_db_session() as db:
                await db.execute(update(VideoJob).where(VideoJob.id == job.id, pending).values(updated_at=datetime.now(timezone.utc)))
    return settled


async def finalize_segment(
    job,
    data: dict[str, Any],
    ctx: ToolContext,
    settings,
    # Positional: the routing callers pass `target` as the 5th argument.
    route: Any = None,
    *,
    persist_guard=None,
) -> Any:
    source_url = generation.provider_video_url(data, route)
    private_comfyui = getattr(route, "channel", "") == "comfyui"
    if private_comfyui:
        from video.providers.comfyui import owns_output_url

        if not owns_output_url(route, source_url):
            raise RuntimeError("ComfyUI returned an invalid private output URL")
    elif not source_url.startswith("https://"):
        raise RuntimeError("provider marked the task completed without a video URL")
    from core.oss import get_oss
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    if persist_guard is not None:
        await persist_guard()
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        stored = await db.scalar(select(VideoJob).where(
            VideoJob.id == job.id, VideoJob.user_id == job.user_id,
        ).with_for_update())
        if stored is None or stored.status not in {"queued", "in_progress", "transfer_failed"}:
            return stored
        asset = await db.get(FileAsset, stored.output_asset_id)
        result_data = dict(stored.result_data or {})
        if transfer.exhausted(result_data, now):
            await _stop_transfer_in_tx(db, stored, now)
            return stored
        if transfer.retry_after(stored, now):
            return stored
        from assets.watermark import publish_video, requires_delivery_watermark

        if asset and asset.watermark and not await requires_delivery_watermark(db, asset.workspace_id, stored.session_id):
            # The delivery exemption can change before a pending segment is recovered.
            asset.watermark = None
        attempt = transfer.begin(result_data, now)
        result_data = {**result_data, "provider_status": data.get("status"), "transfer": attempt}
        stored.status, stored.result_data, stored.updated_at = "finalizing", result_data, now
        # The claim and attempt counter commit before any network I/O. A restart
        # cannot reset the budget, and a concurrent poll cannot bypass backoff.
    try:
        if not asset:
            raise RuntimeError("reserved output asset is missing")
        oss = get_oss()
        watermark = getattr(asset, "watermark", None)
        output_key = watermark["original_key"] if watermark else asset.oss_key
        original = await oss.head(output_key) if watermark else None
        if not original or not original.get("size"):
            size = await copy_provider_video_to_oss(
                source_url, oss, output_key, settings.max_provider_output_bytes,
                **({"route": route} if private_comfyui else {}),
            )
        if watermark:
            size = await publish_video(oss, watermark, settings.max_provider_output_bytes)
    except Exception as exc:
        if persist_guard is not None:
            await persist_guard()
        failed_at = datetime.now(timezone.utc)
        recovery = transfer.failed(attempt, exc, failed_at)
        stopped = recovery["stopped"]
        await update_job(
            job.id,
            status="failed" if stopped else "transfer_failed",
            error=transfer.LIMIT_MESSAGE if recovery["reason"] == "retry_limit" else generation.public_error(exc),
            result_data={**result_data, "transfer": recovery,
                         **({"completion_delivery_pending": True} if stopped and video_ready.managed(job) else {})},
            completed_at=failed_at if stopped else None,
        )
        await mark_asset(job.output_asset_id, status="failed" if stopped else "pending")
        return await owned_job(job.id, ctx, "segment")
    if persist_guard is not None:
        await persist_guard()
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    await mark_asset(job.output_asset_id, status="ready", size=size,
                     **({"expected_key": asset.oss_key} if watermark else {}))
    credits = None
    settlement_pending = False
    try:
        credits = await _settle_segment(job, asset)
    except Exception as exc:  # billing must never strand a finished, paid video
        settlement_pending = True
        log.warning(f"video job {job.id}: settlement failed: {type(exc).__name__}: {exc}")
    from light.remake_case import owns_job as is_grouped_remake
    from light.shot_editor import KEY_PREFIX as SHOT_EDIT_PREFIX
    await update_job(
        job.id,
        status="completed",
        result_data={**result_data, "transfer": {**attempt, "stopped": False, "next_retry_at": None},
                     "completion_delivery_pending": not (is_grouped_remake(job) or
                                                          job.idempotency_key.startswith(SHOT_EDIT_PREFIX)),
                     **({"settlement_pending": True} if settlement_pending else {}),
                     "usage": usage, "provider_status": data.get("status"), "bytes": size,
                     "credits": format(credits.normalize(), "f") if credits is not None else None},
        error=None,
        completed_at=datetime.now(timezone.utc),
    )
    return await owned_job(job.id, ctx, "segment")


def job_snapshot_version(job) -> int:
    """Return an opaque monotonic-enough version for a persisted job snapshot."""
    updated_at = getattr(job, "updated_at", None)
    if not updated_at:
        return 0
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return max(0, int(updated_at.timestamp() * 1_000_000))


async def job_asset(job):
    if not job or not job.output_asset_id:
        return None
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    async with get_db_session() as db:
        return (
            await db.execute(
                select(FileAsset).where(
                    FileAsset.id == job.output_asset_id,
                    FileAsset.user_id == job.user_id,
                )
            )
        ).scalar_one_or_none()


async def owned_job_any_kind(job_id: str, ctx: ToolContext):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return (
            await db.execute(
                select(VideoJob).where(VideoJob.id == job_id, VideoJob.user_id == ctx.user_id)
            )
        ).scalar_one_or_none()


async def try_materialize(job, ctx: ToolContext) -> str | None:
    """Best-effort delivery of a finished video into the workspace.

    Editing happens in the sandbox with ffmpeg, so a finished take is only
    useful once it has landed there. This must never fail the call that
    produced it: with no sandbox, or a flaky pull, the download URL still
    stands and action="fetch" can retry later.
    """
    if job.status != "completed" or not getattr(ctx, "sandbox", None):
        return None
    try:
        asset = await job_asset(job)
        if not asset or asset.status != "ready":
            return None
        return await materialize_asset(asset, ctx)
    except Exception as exc:
        log.info(f"workspace delivery skipped for {job.id}: {type(exc).__name__}: {exc}")
        return None


async def materialize_asset(asset, ctx: ToolContext) -> str:
    """Copy one OSS asset into the sandbox workspace, returning its path."""
    from core.oss import get_oss
    from sandbox.assets import deliver

    paths = await deliver(
        ctx.sandbox,
        getattr(ctx.sandbox, "base_url", "") or ctx.session_id,
        get_oss(),
        [asset],
        user_id=ctx.user_id,
        workspace_id=getattr(ctx, "workspace_id", None),
    )
    if not paths:
        raise RuntimeError("the sandbox reported no delivered path")
    return paths[0]
