"""Read all video activity for one step, isolating individual source failures."""
import asyncio
from contextlib import asynccontextmanager

from sqlalchemy import JSON, and_, or_, select, type_coerce

from db.base import get_db_session
from db.models.video_job import VideoJob
from db.models.video_production import VideoApproval, VideoProduction

_RUNNING_VIDEO_JOB_STATUSES = (
    "submitting",
    "dispatching",
    "queued",
    "in_progress",
    "generating",
    "finalizing",
    "transcribing",
)
_RECOVERY_VIDEO_JOB_STATUSES = (
    "dispatch_unknown",
    "transfer_failed",
    "extraction_completed",
    "transcript_ready",
)


def _video_state_queries(user_id: str, session_id: str):
    production = select(VideoProduction.id).where(
        VideoProduction.user_id == user_id, VideoProduction.session_id == session_id,
        # Error, approval and revision states still need recovery controls.
        VideoProduction.status != "delivered")
    jobs = select(VideoJob.id).where(VideoJob.user_id == user_id, VideoJob.session_id == session_id)
    approval = select(VideoApproval.id).join(VideoProduction, VideoApproval.production_id == VideoProduction.id).where(
        VideoApproval.user_id == user_id, VideoApproval.session_id == session_id,
        VideoProduction.user_id == user_id, VideoProduction.session_id == session_id,
        VideoProduction.status != "delivered")
    final_clip = and_(VideoJob.kind == "segment", type_coerce(VideoJob.request_data, JSON)["final_clip"].as_boolean().is_(True))
    pending_delivery = and_(
        VideoJob.status.in_(("completed", "failed")), VideoJob.attached_message_id.is_(None),
        type_coerce(VideoJob.result_data, JSON)["completion_delivery_pending"].as_boolean().is_(True),
    )
    workflow = jobs.where(~final_clip)
    return {
        "production": production, "approval": approval,
        "job": workflow.where(VideoJob.status.in_(_RUNNING_VIDEO_JOB_STATUSES)),
        "recovery": workflow.where(or_(VideoJob.status.in_(_RECOVERY_VIDEO_JOB_STATUSES), pending_delivery)),
        "standalone": jobs.where(final_clip, or_(
            VideoJob.status.in_(_RUNNING_VIDEO_JOB_STATUSES + _RECOVERY_VIDEO_JOB_STATUSES), pending_delivery)),
    }


async def _read_video_states(user_id: str, session_id: str) -> dict[str, bool]:
    queries = _video_state_queries(user_id, session_id)
    async with get_db_session() as db:
        row = (await db.execute(select(*(query.exists() for query in queries.values())))).one()
    return dict(zip(queries, (bool(value) for value in row)))


@asynccontextmanager
async def activity_reader(user_id: str, session_id: str):
    shared = None

    async def read(name: str) -> bool:
        nonlocal shared
        if shared is None:
            shared = asyncio.create_task(_read_video_states(user_id, session_id))
        try:
            return (await shared)[name]
        except Exception:
            query = _video_state_queries(user_id, session_id)[name]
            async with get_db_session() as db:
                return bool(await db.scalar(select(query.exists())))

    try:
        yield read
    finally:
        # Also consume the result when the collector was cancelled mid-step.
        if shared is not None:
            if not shared.done():
                shared.cancel()
            await asyncio.gather(shared, return_exceptions=True)
