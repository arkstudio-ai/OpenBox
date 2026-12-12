"""Administrator adjudication of generated takes whose automatic checks ran out."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, func, or_, select, type_coerce
from sqlalchemy.orm import aliased

from core.identifier import ascending
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.file_asset import MOTION_CLIP_ID_PREFIX, FileAsset
from db.models.session import Session
from db.models.video_job import VideoJob
from light import motion_adaptation, motion_batch, motion_render
from light.mode import LightError
from session.internal_parts import begin_session_write
from tool.tool import ToolContext

KEY = "clip_review"
_PENDING_REASON = "clip_check_unavailable"


def _stamp(value: datetime) -> str:
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).isoformat()


def pending_result(result: dict, now: datetime, *, reason: str) -> dict:
    review = result.get(KEY) or {}
    if review.get("status") != "pending":
        review = {"review_id": ascending("clip_review"), "status": "pending",
                  "reason": reason, "opened_at": _stamp(now)}
    return {**result, KEY: review, "motion_failure": _PENDING_REASON}


def retry_requested(job: VideoJob) -> bool:
    return motion_batch.is_child(job) and ((job.result_data or {}).get(KEY) or {}).get("status") == "retry_requested"


def _review(job: VideoJob) -> dict | None:
    if not motion_batch.is_child(job) or not job.provider_task_id:
        return None
    result = job.result_data or {}
    if review := result.get(KEY):
        return review
    if job.status == "failed" and result.get("motion_failure") == _PENDING_REASON:
        # Older exhausted jobs are immediately visible without a historical rewrite.
        reason = (result.get("transfer") or {}).get("reason") or "retry_limit"
        return {"review_id": f"legacy:{job.id}", "status": "pending", "reason": reason,
                "opened_at": _stamp(job.completed_at or job.updated_at)}
    return None


def _view(job: VideoJob, workspace_id: str, batch_id: str | None, review: dict) -> dict:
    return {
        "review_id": review["review_id"], "job_id": job.id, "job_status": job.status,
        "batch_id": batch_id, "session_id": job.session_id, "workspace_id": workspace_id,
        "shot": (job.request_data or {}).get("shot"), "model": job.model,
        "provider_task_id": job.provider_task_id, "status": review["status"],
        "reason": review["reason"], "opened_at": review["opened_at"],
        "decision_reason": review.get("decision_reason"), "decided_by": review.get("decided_by"),
        "decided_at": review.get("decided_at"),
    }


async def list_reviews(status: str, limit: int, offset: int) -> dict:
    request = type_coerce(VideoJob.request_data, JSON)
    result = type_coerce(VideoJob.result_data, JSON)
    review_status = result[KEY]["status"].as_string()
    prefix = request["motion_batch"].as_string()
    conditions = [VideoJob.kind == "segment", prefix.is_not(None), VideoJob.provider_task_id.is_not(None)]
    if status == "pending":
        conditions += [VideoJob.status == "failed", result["motion_failure"].as_string() == _PENDING_REASON,
                       or_(review_status == "pending", review_status.is_(None))]
    else:
        conditions.append(review_status == status)
    parent = aliased(VideoJob)
    query = (select(VideoJob, Session.workspace_id, parent.id)
             .join(Session, (Session.id == VideoJob.session_id) & (Session.user_id == VideoJob.user_id))
             .outerjoin(parent, (parent.session_id == VideoJob.session_id) & (parent.user_id == VideoJob.user_id)
                        & (parent.kind == "render") & (parent.idempotency_key == prefix + ":motion-final"))
             .where(*conditions))
    async with get_db_session() as db:
        count = await db.scalar(select(func.count()).select_from(query.subquery()))
        rows = (await db.execute(query.order_by(VideoJob.updated_at.desc(), VideoJob.id.desc())
                                 .limit(limit).offset(offset))).all()
    return {"items": [_view(job, workspace_id, batch_id, _review(job)) for job, workspace_id, batch_id in rows],
            "total": count, "limit": limit, "offset": offset}


def _not_found() -> LightError:
    return LightError("MOTION_CLIP_REVIEW_NOT_FOUND", "找不到需要人工裁定的片段。", 404)


def _stale() -> LightError:
    return LightError("MOTION_CLIP_REVIEW_STALE", "该片段的裁定状态已变化，请刷新。", 409)


async def decide(job_id: str, review_id: str, decision: str, reason: str, actor_id: str, *,
                 ip_address: str | None, user_agent: str | None) -> dict:
    from trajectory.jobs import record_job_in_tx

    async with get_db_session() as db:
        await begin_session_write(db)
        job = await db.get(VideoJob, job_id)
        review = _review(job) if job else None
        if review is None:
            raise _not_found()
        if review["review_id"] != review_id or review["status"] != "pending" or job.status != "failed":
            raise _stale()
        session = await db.get(Session, job.session_id)
        if session is None or session.user_id != job.user_id:
            raise _not_found()
        scope = ToolContext(session_id=session.id, user_id=job.user_id, workspace_id=session.workspace_id)
        # Keep the same balance → session → batch → child lock order as submission and settlement.
        charge = await motion_batch._lock_bad_clip_charge(db, scope, job.id) if decision == "bad" else None
        session = await db.get(Session, session.id, with_for_update=True, populate_existing=True)
        prefix = job.request_data["motion_batch"]
        parent = await motion_batch.parent_for(db, session.id, job.user_id, prefix, lock=True)
        job = await db.get(VideoJob, job.id, with_for_update=True, populate_existing=True)
        review = _review(job) if job else None
        if review is None or review["review_id"] != review_id or review["status"] != "pending" or job.status != "failed":
            raise _stale()
        form = session.light_production or {}
        approved = motion_adaptation.state(form).get("approved_request") or {}
        current = (not session.is_deleted and parent is not None and parent.status in {"in_progress", "failed"}
                   and (form.get("run") or {}).get("job_prefix") == prefix
                   and any(motion_batch.take_key(prefix, take) == job.idempotency_key for take in approved.get("takes", [])))
        asset = await db.get(FileAsset, job.output_asset_id) if job.output_asset_id else None
        asset = asset if _same_asset(job, asset, scope.workspace_id) else None
        if decision == "retry" and (not current or asset is None):
            raise LightError("MOTION_CLIP_REVIEW_UNAVAILABLE", "这条制作或原片记录已变更，无法继续核验。", 409)

        now = datetime.now(timezone.utc)
        status = "bad" if decision == "bad" else "retry_requested"
        review = {**review, "status": status, "decision_reason": reason,
                  "decided_by": actor_id, "decided_at": _stamp(now)}
        result = {**(job.result_data or {}), KEY: review, "delivery_wake_key": f"vjob:{job.id}:{review_id}"}
        job.updated_at = now
        if decision == "bad":
            if await motion_batch._reverse_bad_clip_charge(db, charge):
                result["credits"] = "0"
            job.error = motion_render.FAILURE_MESSAGES["bad_segment"]
            job.completed_at = now
            result.update(motion_failure="bad_segment", completion_delivery_pending=current,
                          failure_code="MOTION_ASSEMBLY_BAD_SEGMENT")
            if asset:
                asset.status = "failed"
        else:
            # Only restore the GET/transfer lifecycle. The original provider ID and queue stay fixed.
            job.status, job.error, job.completed_at = "transfer_failed", None, None
            result.pop("motion_failure", None)
            result.pop("failure_code", None)
            result.update(completion_delivery_pending=False, transfer={"first_attempt_at": _stamp(now), "attempts": 0})
            asset.status = "pending"
        job.result_data = result
        if current:
            parent.status, parent.error, parent.completed_at, parent.updated_at = "in_progress", None, None, now
            parent.result_data = {**(parent.result_data or {}), "completion_delivery_pending": False}
        db.add(AuditLog(id=ascending("audit"), user_id=actor_id, workspace_id=scope.workspace_id,
                        action="admin.motion_clip.review", resource_type="video_job", resource_id=job.id,
                        details={"review_id": review_id, "decision": decision, "reason": reason},
                        ip_address=ip_address, user_agent=user_agent, created_at=now))
        await record_job_in_tx(db, job)
        return _view(job, scope.workspace_id, parent.id if parent else None, review)


def _same_asset(job: VideoJob, asset: FileAsset | None, workspace_id: str) -> bool:
    return (asset is not None and not asset.is_deleted and asset.user_id == job.user_id
            and asset.session_id == job.session_id and asset.workspace_id == workspace_id
            and asset.mime.startswith("video/"))


async def preview(job_id: str) -> str:
    from core.oss import OssError, OssNotConfigured, get_oss

    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        if job is None or _review(job) is None or not job.output_asset_id:
            raise _not_found()
        session = await db.get(Session, job.session_id)
        asset = await db.get(FileAsset, job.output_asset_id)
        if (session is None or session.user_id != job.user_id or not _same_asset(job, asset, session.workspace_id)
                or not asset.id.startswith(MOTION_CLIP_ID_PREFIX)):
            raise _not_found()
        key = asset.oss_key
    try:
        oss = get_oss()
        if not await oss.head(key):
            raise _not_found()
        return oss.presign_get(key, expires_sec=300)
    except (OssError, OssNotConfigured) as error:
        raise LightError("MOTION_CLIP_PREVIEW_UNAVAILABLE", "暂时无法读取片段预览。", 503) from error
