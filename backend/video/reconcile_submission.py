"""Operator reconciliation for a paid submission with no recorded provider handle.

Run from backend with python -m video.reconcile_submission --help.
"""
import argparse
import asyncio
import json
from datetime import datetime, timezone

from sqlalchemy import select

from db.base import get_db_session
from db.models.video_job import VideoJob
from video import compose_receipts, ims_client, jobs
from video.providers import generation, router


async def reconcile(user_id, job_id, *, task_id=None, not_accepted=False, evidence=None, submitter_stopped=False):
    async with get_db_session() as db:
        job = await db.scalar(select(VideoJob).where(VideoJob.id == job_id, VideoJob.user_id == user_id,
                                                     VideoJob.kind.in_(("segment", "compose"))))
    if not job:
        raise ValueError("No matching media job for this owner")
    if not (task_id or not_accepted):
        return {"job_id": job.id, "kind": job.kind, "status": job.status, "model": job.model,
                "outcome_unknown": jobs.submission_unknown(job), "provider_task_id": job.provider_task_id,
                "provider_idempotency_key": job.id if job.kind == "segment" else (job.request_data or {}).get("client_token"),
                "evidence": (job.request_data or {}).get("receipt_review")}
    if not evidence or not evidence.strip() or bool(task_id) == bool(not_accepted):
        raise ValueError("Select one confirmed outcome and provide the provider's evidence reference")
    if not jobs.submission_unknown(job):
        raise ValueError("Only unresolved submissions may be reconciled")
    review = {"reference": evidence.strip(), "checked_at": datetime.now(timezone.utc).isoformat(),
              "provider_task_id": task_id, "outcome": "not_accepted" if not_accepted else "accepted"}
    if not_accepted:
        # Never release a still-running submit based on a negative lookup.
        if job.status != "failed" and not (submitter_stopped and job.status in {"submitting", "dispatching", "cancelled"}):
            raise ValueError("The local submit must have ended before recording non-acceptance")
        review["submitter_confirmed_stopped"] = submitter_stopped
        changed = await compose_receipts.transition(job, status="failed", error="Provider confirmed non-acceptance",
            conditions=(VideoJob.provider_task_id.is_(None), VideoJob.updated_at == job.updated_at),
            request_data={**job.request_data, "receipt_review": review}, asset_status="failed",
            result_data={"submit_error": {"submission_outcome": "not_sent"}, "reservation_expired": job.kind == "compose"})
    else:
        if job.kind == "compose":
            if not await ims_client.find_receipt(job, task_id=task_id):
                raise ValueError("IMS receipt does not match this job and its reserved output")
        else:
            if job.status != "failed" and not submitter_stopped:
                raise ValueError("Confirm the interrupted generation worker has stopped before attaching its receipt")
            review["submitter_confirmed_stopped"] = submitter_stopped
            target, _, _ = generation.route_for_job(job)
            if router.provider_route_mismatch(job.request_data, target):
                raise ValueError("Cannot verify the original provider route")
            # The operator's provider-side reference ties this handle to the original
            # submission. Status confirms that the handle exists on the same route.
            response = await generation.provider_status(target, task_id)
            if not isinstance(response, dict) or not response or response.get("comfy_unseen"):
                raise ValueError("Provider did not confirm the task exists")
            # Some status endpoints omit the ID; the queried route, handle and the
            # operator's original-key correlation then identify the receipt.
            try:
                reported = generation.adapter_for(target).extract_task_id(target, response)
            except RuntimeError:
                reported = None
            if reported and reported != task_id:
                raise ValueError("Provider status returned a different task ID")
        changed = await compose_receipts.recover_identity(job, task_id, evidence=review)
    if not changed:
        raise ValueError("Receipt changed concurrently or provider task already assigned. Inspect its current state.")
    return {"job_id": changed.id, "status": changed.status, "provider_task_id": changed.provider_task_id}


async def _main(args):
    from core.config import get_config
    from db.base import close_engine, ensure_engine
    await ensure_engine(get_config())
    try:
        print(json.dumps(await reconcile(args.owner, args.job, task_id=args.provider_task_id,
              not_accepted=args.not_accepted, evidence=args.evidence, submitter_stopped=args.submitter_stopped), ensure_ascii=False))
    finally:
        await close_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--job", required=True)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--provider-task-id")
    group.add_argument("--not-accepted", action="store_true", help="Record explicit provider confirmation of non-acceptance")
    parser.add_argument("--submitter-stopped", action="store_true",
                        help="Confirm the interrupted submitting worker has been stopped")
    parser.add_argument("--evidence", help="Provider support case or ledger reference for a confirmed outcome")
    asyncio.run(_main(parser.parse_args()))
