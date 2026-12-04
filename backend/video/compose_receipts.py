"""Durable edit-key bindings and compare-and-swap transitions for IMS jobs."""
from datetime import datetime, timezone

from sqlalchemy import JSON, or_, select, text, type_coerce, update

from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.video_job import VideoComposeAlias, VideoJob
from video import jobs


async def alias_job(db, ctx, key, intent_hash, *, legacy_key=None, request_hash=None):
    alias = await db.get(VideoComposeAlias, (ctx.user_id, key))
    if alias is None:
        return None
    original = await db.get(VideoJob, alias.job_id)
    if original is None:
        raise ValueError("The original composition receipt is unavailable. Review the existing job before retrying.")
    if original.session_id != (ctx.session_id or None):
        raise ValueError("This edit key belongs to a different conversation")
    if alias.intent_hash != intent_hash:
        raise jobs.idempotency_conflict_error(key, original)
    if legacy_key == original.idempotency_key and (original.request_data or {}).get("intent_hash") != intent_hash:
        # An older server could bind a revision solely by its key suffix. Validate the
        # resolved timeline under the reservation lock before trusting that old alias.
        if request_hash is None:
            return None
        if original.request_hash != request_hash:
            await db.delete(alias)
            return None
    return original


def bind(db, ctx, key, intent_hash, job):
    db.add(VideoComposeAlias(user_id=ctx.user_id, key=key, intent_hash=intent_hash, job_id=job.id))
    return job


def adopt_guided(db, ctx, key, intent_hash, job):
    bind(db, ctx, job.idempotency_key, (job.request_data or {}).get("intent_hash") or intent_hash, job)
    job.idempotency_key = key
    return job


def expired(job):
    return job.status == "failed" and (job.result_data or {}).get("reservation_expired") is True


async def transition(job, *, conditions=(), asset_status=None, size=None, check_provider_identity=False, **values):
    """Fence stale workers and commit delivery state and asset visibility together."""
    from trajectory.jobs import CONTEXT_KEY, record_job_in_tx

    if "request_data" in values:
        for key in (CONTEXT_KEY, "submit_message_id", "receipt_review"):
            if key in (job.request_data or {}):
                values["request_data"].setdefault(key, job.request_data[key])
    async with get_db_session() as db:
        if check_provider_identity:
            task_id = values["provider_task_id"]
            if db.get_bind().dialect.name == "postgresql":
                await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
                                 {"scope": f"video-receipt:{job.kind}:{task_id}"})
            # Evaluate in the write itself for SQLite as well as under the PostgreSQL lock.
            other = VideoJob.__table__.alias("other_receipt")
            assigned = select(other.c.id).where(other.c.id != job.id, other.c.kind == job.kind,
                                                  other.c.provider_task_id == task_id)
            route = (job.request_data or {}).get("provider_route_fingerprint")
            if job.kind == "segment" and route:
                # Models on one upstream account share a task namespace. A legacy receipt
                # without a route cannot safely establish an independent namespace.
                previous = type_coerce(other.c.request_data, JSON)["provider_route_fingerprint"].as_string()
                assigned = assigned.where(or_(previous.is_(None), previous == "", previous == route))
            conditions = (*conditions, ~assigned.exists())
        changed = await db.execute(update(VideoJob).where(
            VideoJob.id == job.id, VideoJob.status == job.status, VideoJob.attempt == job.attempt,
            *conditions,
        ).values(updated_at=datetime.now(timezone.utc), **values))
        if not changed.rowcount:
            return None
        stored = await db.get(VideoJob, job.id)
        trace = await record_job_in_tx(db, stored)
        if asset_status and stored.output_asset_id:
            asset = await db.get(FileAsset, stored.output_asset_id)
            if asset and not asset.is_deleted:
                asset.status = asset_status
                if size is not None:
                    asset.size = size
                if asset_status == "ready":
                    from trajectory import enabled
                    if enabled():
                        from trajectory.artifacts import capture_asset_in_tx
                        await capture_asset_in_tx(db, trace, asset)
        return stored


async def expire_reservation(job, cutoff):
    return await transition(job, conditions=(VideoJob.updated_at < cutoff,
        type_coerce(VideoJob.request_data, JSON)["client_token"].as_string().is_(None)),
        status="failed", completed_at=datetime.now(timezone.utc), asset_status="failed",
        error="Reservation expired before IMS dispatch. Retry the same edit key.",
        result_data={"reservation_expired": True, "submit_error": {"submission_outcome": "not_sent"}})


async def recover_identity(job, task_id, *, evidence=None):
    data = {**(job.result_data or {}), "receipt_recovered": True}
    data.pop("submit_error", None)
    if evidence:
        data["receipt_evidence"] = evidence
    request = dict(job.request_data or {})
    if evidence:
        request["receipt_review"] = evidence
    cancelled = job.kind == "compose" and job.status == "cancelled"
    if cancelled:
        data["ims_settlement_pending"] = True
    return await transition(job, conditions=(VideoJob.provider_task_id.is_(None), VideoJob.updated_at == job.updated_at),
        request_data=request, check_provider_identity=True,
        status="cancelled" if cancelled else "in_progress", provider_task_id=task_id, result_data=data,
        completed_at=job.completed_at if cancelled else None, error=job.error if cancelled else None,
        asset_status="failed" if cancelled else "pending", attempt=max(job.attempt, 1))
