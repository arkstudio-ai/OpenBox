"""Administrator review and restart of failed motion batch delivery."""
from datetime import datetime, timezone

from sqlalchemy import JSON, func, select, type_coerce

from core.identifier import ascending
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.session import Session
from db.models.video_job import VideoJob
from light import motion_batch
from light.mode import LightError
from session.internal_parts import begin_session_write
from session.policy import active_membership

AUDIT_ACTION = "admin.motion_batch.retry_assembly"


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


async def list_retries(limit: int, offset: int) -> dict:
    batch = type_coerce(VideoJob.request_data, JSON)["motion_batch"].as_string()
    current_batch = type_coerce(Session.light_production, JSON)["run"]["job_prefix"].as_string()
    failure_code = type_coerce(VideoJob.result_data, JSON)["assembly_delivery_failure"]["code"].as_string()
    candidates = (select(VideoJob.id, VideoJob.session_id, VideoJob.status, VideoJob.completed_at,
                         Session.workspace_id, failure_code.label("failure_code"))
                  .join(Session, (Session.id == VideoJob.session_id) & (Session.user_id == VideoJob.user_id))
                  .where(VideoJob.kind == "render", VideoJob.idempotency_key == batch + ":motion-final",
                         VideoJob.status == "failed", VideoJob.completed_at.is_not(None), failure_code.is_not(None),
                         Session.is_deleted.is_(False), batch == current_batch,
                         active_membership(Session.user_id, Session.workspace_id)))
    async with get_db_session() as db:
        total = await db.scalar(select(func.count()).select_from(candidates.subquery()))
        rows = (await db.execute(candidates.order_by(VideoJob.completed_at.desc(), VideoJob.id.desc())
                                 .limit(limit).offset(offset))).all()
    return {"items": [{"job_id": row.id, "workspace_id": row.workspace_id, "session_id": row.session_id,
                      "status": row.status, "failed_at": _utc(row.completed_at).isoformat(),
                      "failure_code": row.failure_code} for row in rows],
            "total": total, "limit": limit, "offset": offset}


async def retry(job_id: str, failed_at: datetime, reason: str, actor_id: str, *,
                ip_address: str | None, user_agent: str | None) -> dict:
    async with get_db_session() as db:
        await begin_session_write(db)
        session_id = await db.scalar(select(VideoJob.session_id).where(VideoJob.id == job_id,
                                                                      VideoJob.kind == "render"))
        session = await db.get(Session, session_id, with_for_update=True) if session_id else None
        parent = await db.get(VideoJob, job_id, with_for_update=True) if session else None
        batch = (parent.request_data or {}).get("motion_batch") if parent else None
        if (not batch or parent.kind != "render" or parent.session_id != session.id
                or parent.user_id != session.user_id
                or parent.idempotency_key != motion_batch.final_key(batch)):
            raise LightError("MOTION_BATCH_RETRY_NOT_FOUND", "找不到需要重新拼接的制作。", 404)

        stamp = _utc(failed_at).isoformat()
        failure = (parent.result_data or {}).get("assembly_delivery_failure") or {}
        code = failure.get("code")
        if parent.status != "failed" or not code or not parent.completed_at:
            # Only a replay of our own action may succeed after the batch leaves this failed state.
            prior = await db.scalar(select(AuditLog.id).where(
                AuditLog.action == AUDIT_ACTION, AuditLog.resource_id == job_id,
                type_coerce(AuditLog.details, JSON)["failed_at"].as_string() == stamp,
            ).limit(1))
            if prior:
                return {"job_id": job_id, "status": parent.status, "reopened": False}
        elif _utc(parent.completed_at) == failed_at:
            now = datetime.now(timezone.utc)
            reopened = await motion_batch.reset_delivery_retry(db, session, parent, now=now)
            if reopened:
                db.add(AuditLog(id=ascending("audit"), user_id=actor_id, workspace_id=session.workspace_id,
                                action=AUDIT_ACTION, resource_type="video_job", resource_id=job_id,
                                details={"reason": reason, "failed_at": stamp, "failure_code": code},
                                ip_address=ip_address, user_agent=user_agent, created_at=now))
            return {"job_id": job_id, "status": parent.status, "reopened": reopened}
        raise LightError("MOTION_BATCH_RETRY_STALE", "这条成片的交付状态已变化，请刷新。", 409)
