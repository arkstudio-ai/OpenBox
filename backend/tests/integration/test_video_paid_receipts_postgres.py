"""Paid IMS admission, reconciliation and ledger races on isolated PostgreSQL."""
import asyncio
import json
from unittest.mock import AsyncMock

from sqlalchemy import select

from billing.media import workspace_in_flight
from billing.signup_gift import grant_signup_gift
from db.base import get_db_session
from db.models.billing import CreditLedger, UsageEvent
from db.models.file_asset import FileAsset
from db.models.video_job import VideoJob
from tests.integration.test_billing_postgres import new_account, postgres
from tests.unit.test_video_compose import env
from tool.framework.tool import ToolContext
from video import ims_client
from video.reconcile_submission import reconcile
from video.tools.compose import VideoComposeArgs, execute_compose, poll_compose_job


async def test_concurrent_replays_share_one_paid_submission_and_one_settlement(postgres, env, monkeypatch):
    user, session = await new_account()
    await grant_signup_gift(user["default_workspace_id"], user["id"])
    ctx = ToolContext(user_id=user["id"], workspace_id=user["default_workspace_id"], session_id=session.id)
    args = VideoComposeArgs(action="submit", idempotency_key="master", timeline={"shots": [
        {"asset": f"oss://{env[0].bucket}/assets/{ctx.user_id}/input.mp4", "duration_sec": 3}]})
    entered, resume = asyncio.Event(), asyncio.Event()

    async def lost(**kwargs):
        await env[1].submit(**kwargs)
        entered.set()
        await resume.wait()
        raise TimeoutError("IMS accepted before disconnect")

    monkeypatch.setattr(ims_client, "submit_media_producing_job", lost)
    first = asyncio.create_task(execute_compose(args, ctx))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        keys = ["resume-a", "resume-b", "resume-a"]
        aliases = await asyncio.gather(*(execute_compose(args.model_copy(update={"idempotency_key": key}), ctx)
                                         for key in keys))
    finally:
        resume.set()
        lost_result = await first
    job_id = lost_result.metadata["job_id"]
    assert all(r.metadata.get("job_id") == job_id and r.metadata.get("outcome_unknown") for r in aliases)
    assert len(env[1].submits) == 1
    async with get_db_session() as db:
        assert await workspace_in_flight(db, ctx.workspace_id) > 0

    payload = env[1].submits[0]
    handle = env[1].first_task_id
    row = {"JobId": handle, "UserData": payload["user_data"], "MediaURL": json.loads(payload["output_media_config"])["MediaURL"]}
    monkeypatch.setattr(ims_client, "_rpc", AsyncMock(return_value={"MediaProducingJob": row}))
    await reconcile(ctx.user_id, job_id, task_id=handle, evidence="provider-ledger")
    await execute_compose(VideoComposeArgs(action="cancel", job_id=job_id), ctx)
    env[1].finish(handle)
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
    await asyncio.gather(*(poll_compose_job(job) for _ in range(3)))
    replay = await execute_compose(args.model_copy(update={"idempotency_key": keys[1]}), ctx)
    assert replay.metadata["job_id"] == job_id and len(env[1].submits) == 1
    async with get_db_session() as db:
        stored = await db.get(VideoJob, job_id)
        asset = await db.get(FileAsset, stored.output_asset_id)
        assert stored.status == "cancelled" and asset.status == "failed"
        assert stored.result_data["ims_settlement_pending"] is False
        assert await workspace_in_flight(db, ctx.workspace_id) == 0
        event = (await db.scalars(select(UsageEvent).where(
            UsageEvent.idempotency_key == "compose:" + job_id))).one()
        assert event.status == "charged" and event.credits > 0
        entries = (await db.scalars(select(CreditLedger.amount).where(
            CreditLedger.reference_id == event.id, CreditLedger.kind == "usage"))).all()
        assert entries == [-event.credits]

async def test_concurrent_ims_acknowledgements_claim_one_owner(postgres, env, monkeypatch):
    from uuid import uuid4

    user, session = await new_account()
    await grant_signup_gift(user["default_workspace_id"], user["id"])
    ctx = ToolContext(user_id=user["id"], workspace_id=user["default_workspace_id"], session_id=session.id)
    handle = "ims-" + uuid4().hex
    barrier = asyncio.Barrier(2)
    submissions = []

    async def submit(**kwargs):
        submissions.append(kwargs["client_token"])
        await asyncio.wait_for(barrier.wait(), 10)
        return handle

    monkeypatch.setattr(ims_client, "submit_media_producing_job", submit)
    def cut(key):
        return VideoComposeArgs(action="submit", idempotency_key=key, timeline={"shots": [
            {"asset": f"oss://{env[0].bucket}/assets/{ctx.user_id}/{key}.mp4", "duration_sec": 3}]})

    results = await asyncio.gather(*(execute_compose(cut(key), ctx) for key in ("left", "right")))
    ids = [result.metadata["job_id"] for result in results]
    async with get_db_session() as db:
        jobs = (await db.scalars(select(VideoJob).where(VideoJob.id.in_(ids)))).all()
    assert len(set(submissions)) == 2 and len(jobs) == 2
    owner, = [job for job in jobs if job.provider_task_id == handle]
    conflict, = [job for job in jobs if job.provider_task_id is None]
    assert owner.status == "in_progress" and conflict.result_data["candidate_task_id"] == handle
    assert (await reconcile(ctx.user_id, conflict.id))["outcome_unknown"]
    replay = await execute_compose(cut(conflict.idempotency_key), ctx)
    assert replay.metadata["job_id"] == conflict.id and replay.metadata["outcome_unknown"]
    assert len(submissions) == 2
