"""Paid submission retries, read-only receipt recovery and cancellation races."""
import asyncio
import json
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from billing.credit_cap import spent_breakdown
from billing.media import job_hold, workspace_in_flight
from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.session import Session
from db.models.video_job import VideoJob
from tests.unit.test_video_compose import _user_with_asset, env
from video import compose_recovery, ims_client
from video.reconcile_submission import reconcile
from video.tools import compose
from video.tools.compose import VideoComposeArgs, execute_compose


def cut(asset, key="master"):
    return VideoComposeArgs(action="submit", idempotency_key=key,
                            timeline={"shots": [{"asset": asset, "duration_sec": 3}]})


async def age(job_id):
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        job.updated_at = datetime.now(timezone.utc) - timedelta(minutes=15)


async def test_alias_survives_ack_and_rejects_conflicting_edit(env, monkeypatch):
    ctx, asset = await _user_with_asset()
    entered, resume = asyncio.Event(), asyncio.Event()
    ims = env[1]

    async def dispatch(**kwargs):
        handle = await ims.submit(**kwargs)
        entered.set()
        await resume.wait()
        return handle

    monkeypatch.setattr(ims_client, "submit_media_producing_job", dispatch)
    original = asyncio.create_task(execute_compose(cut(asset), ctx))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        alias = await execute_compose(cut(asset, "resume"), ctx)
        assert alias.metadata["outcome_unknown"]
    finally:
        resume.set()
        first = await original
    replay = await execute_compose(cut(asset, "resume"), replace(ctx, run_id="new-run"))
    assert first.metadata["job_id"] == alias.metadata["job_id"] == replay.metadata["job_id"]
    assert replay.metadata["status"] == "in_progress"
    conflict = await execute_compose(cut(asset, "resume").model_copy(update={
        "timeline": {"shots": [{"asset": asset, "duration_sec": 2}]}}), ctx)
    assert conflict.metadata["error"] and "conflict" in conflict.output
    foreign = await execute_compose(cut(asset, "resume"), replace(ctx, session_id="other"))
    assert foreign.metadata["error"] and "job_id" not in foreign.metadata
    assert len(ims.submits) == 1


async def test_expired_presend_worker_cannot_dispatch_after_reclaim(env, monkeypatch):
    from billing.partner import quote_compose_for_session

    ctx, asset = await _user_with_asset()
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause_once(*args):
        if not entered.is_set():
            entered.set()
            await resume.wait()
        return await quote_compose_for_session(*args)

    monkeypatch.setattr("billing.partner.quote_compose_for_session", pause_once)
    submit = asyncio.create_task(execute_compose(cut(asset), ctx))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        async with get_db_session() as db:
            job = await db.scalar(select(VideoJob).where(VideoJob.user_id == ctx.user_id, VideoJob.kind == "compose"))
            assert "client_token" not in job.request_data
        await age(job.id)
        await compose_recovery.sweep()
        async with get_db_session() as db:
            expired = await db.get(VideoJob, job.id)
            assert expired.result_data["submit_error"]["submission_outcome"] == "not_sent"
        winner = await execute_compose(cut(asset, "resume-after-restart"), ctx)
        assert winner.metadata["job_id"] == job.id and winner.metadata["status"] == "in_progress"
    finally:
        resume.set()
        late = await submit
    assert late.metadata["job_id"] == job.id
    replay = await execute_compose(cut(asset), ctx)
    assert replay.metadata["job_id"] == job.id and len(env[1].submits) == 1


async def test_unknown_receipt_retains_both_holds_until_reconciled(env, monkeypatch):
    ctx, asset = await _user_with_asset()
    ctx = replace(ctx, session_id=uuid.uuid4().hex)
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                       project_id="p", created_at=now, updated_at=now))

    async def holds():
        async with get_db_session() as db:
            return (await workspace_in_flight(db, ctx.workspace_id),
                    (await spent_breakdown(ctx.session_id, now - timedelta(minutes=5), db=db))[1])

    seen = []
    async def lost(**kwargs):
        await env[1].submit(**kwargs)
        seen.append(await holds())
        raise TimeoutError("IMS accepted before disconnect")

    monkeypatch.setattr(ims_client, "submit_media_producing_job", lost)
    first = await execute_compose(cut(asset), ctx)
    job_id = first.metadata["job_id"]
    assert first.metadata["outcome_unknown"]
    async with get_db_session() as db:
        quote = job_hold(await db.get(VideoJob, job_id))
    from billing.denomination import video_ratio
    # The wallet and the platform API cap deliberately retain different denominations.
    wallet_and_cap = (quote, quote / video_ratio())
    assert quote > 0 and seen == [wallet_and_cap] and await holds() == wallet_and_cap
    alias = await execute_compose(cut(asset, "recover"), ctx)
    assert alias.metadata["job_id"] == job_id
    receipt = env[1].submits[0]
    handle = f"ims-{job_id}"
    row = {"JobId": handle, "MediaURL": json.loads(receipt["output_media_config"])["MediaURL"],
           "UserData": receipt["user_data"]}
    rpc = AsyncMock()
    monkeypatch.setattr(ims_client, "_rpc", rpc)
    for expected in (None, handle):
        rpc.return_value = {"MediaProducingJobList": [row] if expected else []}
        await age(job_id)
        await compose_recovery.sweep()
        async with get_db_session() as db:
            assert (await db.get(VideoJob, job_id)).provider_task_id == expected
        assert await holds() == wallet_and_cap
    assert rpc.await_count >= 2 and {c.args[0] for c in rpc.await_args_list} == {"ListMediaProducingJobs"}
    env[1].finish(handle)
    status = await execute_compose(VideoComposeArgs(action="status", job_id=job_id), ctx)
    replay = await execute_compose(cut(asset, "recover"), ctx)
    assert status.metadata["status"] == replay.metadata["status"] == "completed"
    assert replay.metadata["job_id"] == job_id and len(env[1].submits) == 1
    # Workspace accounting drops settled jobs. Session accounting includes the usage ledger
    # (or the saved quote when billing is off).
    assert (await holds())[0] == 0


async def test_operator_requires_evidence_and_verifies_positive_and_negative_decisions(env, monkeypatch):
    ctx, asset = await _user_with_asset()
    missing = AsyncMock(side_effect=TimeoutError("lost reply"))
    monkeypatch.setattr(ims_client, "submit_media_producing_job", missing)
    first = await execute_compose(cut(asset), ctx)
    job_id = first.metadata["job_id"]
    details = await reconcile(ctx.user_id, job_id)
    assert details["outcome_unknown"] and details["provider_idempotency_key"]
    with pytest.raises(ValueError, match="owner"):
        await reconcile("foreign", job_id)
    with pytest.raises(ValueError, match="evidence"):
        await reconcile(ctx.user_id, job_id, not_accepted=True)
    monkeypatch.setattr(ims_client, "_rpc", AsyncMock(return_value={"MediaProducingJob": {
        "JobId": "wrong", "UserData": json.dumps({"openbox_job": job_id}), "MediaURL": "https://other/file"}}))
    with pytest.raises(ValueError, match="does not match"):
        await reconcile(ctx.user_id, job_id, task_id="wrong", evidence="case-1")
    assert (await reconcile(ctx.user_id, job_id))["outcome_unknown"]
    decision = await reconcile(ctx.user_id, job_id, not_accepted=True, evidence="provider-case-2")
    assert decision["status"] == "failed" and not (await reconcile(ctx.user_id, job_id))["outcome_unknown"]
    monkeypatch.setattr(ims_client, "submit_media_producing_job", env[1].submit)
    again = await execute_compose(cut(asset), ctx)
    assert again.metadata["job_id"] == job_id and again.metadata["status"] == "in_progress"
    assert (await reconcile(ctx.user_id, job_id))["evidence"]["reference"] == "provider-case-2"
    assert env[1].submits[0]["client_token"] == details["provider_idempotency_key"]


async def test_cancel_during_poll_settles_actual_render_without_delivery(env, monkeypatch):
    ctx, asset = await _user_with_asset()
    receipt = await execute_compose(cut(asset), ctx)
    job_id = receipt.metadata["job_id"]
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
    ims = env[1]
    ims.finish(job.provider_task_id)
    entered, resume = asyncio.Event(), asyncio.Event()
    async def delayed_status(handle):
        entered.set()
        await resume.wait()
        return await ims.get(handle)

    monkeypatch.setattr(ims_client, "get_media_producing_job", delayed_status)
    notify, settle = AsyncMock(), AsyncMock(side_effect=[RuntimeError("ledger unavailable"), None])
    monkeypatch.setattr(compose, "_notify_footage", notify)
    monkeypatch.setattr("billing.media.settle_compose", settle)
    poll = asyncio.create_task(compose.poll_compose_job(job))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await execute_compose(VideoComposeArgs(action="cancel", job_id=job_id), ctx)
    finally:
        resume.set()
        late = await poll
    assert late.status == "cancelled" and late.result_data["ims_settlement_pending"]
    await age(job_id)
    await compose_recovery.sweep()
    # The sweep hands the job to a background worker; let it settle first.
    await asyncio.wait_for(asyncio.gather(*compose_recovery._watching.values()), 5)
    await compose.poll_compose_job(job)
    async with get_db_session() as db:
        terminal = await db.get(VideoJob, job_id)
        output = await db.get(FileAsset, terminal.output_asset_id)
        assert terminal.status == "cancelled" and output.status == "failed"
        assert not terminal.result_data["ims_settlement_pending"]
    notify.assert_not_awaited()
    assert [c.args[0].id for c in settle.await_args_list] == [job_id, job_id]


@pytest.mark.parametrize("conflict", [False, True])
async def test_receipt_lookup_uses_dispatch_time_and_checks_all_pages(monkeypatch, conflict):
    now = datetime.now(timezone.utc)
    url = "https://bucket.oss-cn-shanghai.aliyuncs.com/reserved.mp4"
    job = SimpleNamespace(id="local", created_at=now-timedelta(days=2), started_at=now,
                          request_data={"output_media_config": {"MediaURL": url}})
    row = {"JobId": "a", "MediaURL": url, "UserData": '{"openbox_job":"local"}'}
    last = {**row, "JobId": "b"} if conflict else {**row, "JobId": "other", "UserData": "{}"}
    rpc = AsyncMock(side_effect=[{"MediaProducingJobList": [row], "NextToken": "page-2"},
                                 {"MediaProducingJobList": [last]}])
    monkeypatch.setattr(ims_client, "_rpc", rpc)
    assert await ims_client.find_receipt(job) == (None if conflict else "a")
    _, params = rpc.await_args_list[-1].args
    assert params["NextToken"] == "page-2"
    assert params["StartTime"] == (now-timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")


async def test_generation_reconciliation_uses_original_route_and_never_submits(env, monkeypatch):
    import httpx
    from video.providers import generation
    from tests.unit import test_video_submit_regression as gateway

    handle = "accepted-" + uuid.uuid4().hex
    calls = []
    def provider(request):
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("reply lost", request=request)
        assert request.url.path.endswith(handle)
        return httpx.Response(200, json={"id": handle, "status": "in_progress"})

    config = gateway._gateway_env(monkeypatch, provider)
    ctx = await gateway.new_context()
    args = gateway.vp.VideoGenerateArgs(**gateway.SHOT, idempotency_key="authorized-shot")
    receipt = await gateway.vp.execute_generate(args, ctx)
    job_id = receipt.metadata["job_id"]
    assert receipt.metadata["outcome_unknown"]
    inspect = await reconcile(ctx.user_id, job_id)
    assert inspect["provider_idempotency_key"] == job_id
    target, _, _ = generation.route_for_job(await gateway.vp._owned_job(job_id, ctx, "segment"))
    with monkeypatch.context() as patch:
        patch.setattr(generation, "route_for_job", lambda _: (
            replace(target, api_key="different-account"), config.video_generation, None))
        with pytest.raises(ValueError, match="original provider route"):
            await reconcile(ctx.user_id, job_id, task_id=handle, evidence="case-routed")
    recovered = await reconcile(ctx.user_id, job_id, task_id=handle, evidence="case-routed")
    assert recovered["provider_task_id"] == handle and recovered["status"] == "in_progress"
    replay = await gateway.vp.execute_generate(args, ctx)
    assert replay.metadata["job_id"] == job_id and not replay.metadata.get("outcome_unknown")
    assert calls.count("POST") == 1 and calls.count("GET") >= 1


async def test_recovered_segment_identity_is_unique_across_models_on_its_account(env):
    from video import compose_receipts

    ctx, _ = await _user_with_asset()
    now = datetime.now(timezone.utc)
    def segment(key, model, route):
        return VideoJob(id=uuid.uuid4().hex, user_id=ctx.user_id, session_id=ctx.session_id,
                        idempotency_key=key, kind="segment", status="failed", model=model, attempt=1,
                        request_data={"provider_route_fingerprint": route}, created_at=now, updated_at=now)
    original = segment("original", "model-one", "account-one")
    sibling = segment("sibling", "model-two", "account-one")
    independent = segment("independent", "model-two", "account-two")
    async with get_db_session() as db:
        db.add_all([original, sibling, independent])
    handle = "task_" + uuid.uuid4().hex
    assert await compose_receipts.recover_identity(original, handle)
    assert await compose_receipts.recover_identity(sibling, handle) is None
    assert await compose_receipts.recover_identity(independent, handle)


async def test_same_run_replay_after_acceptance_and_new_authorized_run(env):
    ctx, asset = await _user_with_asset()
    original = replace(ctx, run_id="one")
    job = await execute_compose(cut(asset, "first"), original)
    alias = await execute_compose(cut(asset, "changed-key"), original)
    assert job.metadata["job_id"] == alias.metadata["job_id"] and len(env[1].submits) == 1
    second = await execute_compose(cut(asset, "new-cut"), replace(ctx, run_id="two"))
    assert second.metadata["job_id"] != alias.metadata["job_id"] and len(env[1].submits) == 2


async def test_legacy_cancelled_receipt_is_reconciled_without_reopening_delivery(env, monkeypatch):
    ctx, asset = await _user_with_asset()
    job_id = (await execute_compose(cut(asset), ctx)).metadata["job_id"]
    async with get_db_session() as db:
        legacy = await db.get(VideoJob, job_id)
        legacy.status, legacy.provider_task_id, legacy.error = "cancelled", None, "cancelled locally"
        (await db.get(FileAsset, legacy.output_asset_id)).status = "failed"
    handle = "paid-" + job_id
    payload = env[1].submits[0]
    row = {"JobId": handle, "UserData": payload["user_data"], "MediaURL": json.loads(payload["output_media_config"])["MediaURL"]}
    monkeypatch.setattr(ims_client, "_rpc", AsyncMock(return_value={"MediaProducingJobList": [row]}))
    await age(job_id)
    await compose_recovery.sweep()
    async with get_db_session() as db:
        restored = await db.get(VideoJob, job_id)
        assert restored.status == "cancelled" and restored.provider_task_id == handle
        assert restored.result_data["ims_settlement_pending"]
        assert (await db.get(FileAsset, restored.output_asset_id)).status == "failed"
    assert len(env[1].submits) == 1


async def test_guided_cut_adopts_legacy_retry_key_and_replays_both_names(env):
    from agent.extensions import set_plugin_state

    ctx, asset = await _user_with_asset()
    key = f"light:{ctx.session_id}:1:final"
    legacy = cut(asset, key + ":retry:1")
    old = await execute_compose(legacy, ctx)
    set_plugin_state(ctx, "video.guided_final_key", key)
    official = await execute_compose(cut(asset, key), ctx)
    assert old.metadata["job_id"] == official.metadata["job_id"]
    async with get_db_session() as db:
        assert (await db.get(VideoJob, official.metadata["job_id"])).idempotency_key == key
    set_plugin_state(ctx, "video.guided_final_key", None)
    replay = await execute_compose(legacy, ctx)
    assert replay.metadata["job_id"] == old.metadata["job_id"] and len(env[1].submits) == 1
