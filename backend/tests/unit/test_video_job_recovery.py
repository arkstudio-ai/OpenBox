"""Stranded direct segment jobs converge without a live tool call."""
import uuid
import pytest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from video import job_recovery

NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


DUMMY_TARGET = SimpleNamespace(provider="bossip", model="m", api_key="k", base_url="https://api.example")
RELAY_TARGET = SimpleNamespace(
    provider="bossip",
    model="m",
    api_key="k",
    base_url="https://relay.example",
    channel="ark",
    wire_format="bossip_videos",
)
DUMMY_SETTINGS = SimpleNamespace(max_provider_output_bytes=10**9, poll_interval_seconds=5)


async def test_completed_delivery_scan_only_retries_pending_unattached_owned_jobs(monkeypatch):
    from db.base import get_db_session
    from db.models.session import Session
    from db.models.video_job import VideoJob

    uid, sid = "u_completion_scan", "session_completion_scan"
    async with get_db_session() as db:
        db.add(Session(id=sid, user_id=uid, workspace_id="w", project_id="p",
                       agent="build", status="idle", created_at=NOW(), updated_at=NOW()))
    jobs = []
    for marker, attached, owner in [(True, None, uid), (False, None, uid),
                                    (True, "message_attached", uid), (True, None, "foreign")]:
        jobs.append(await _insert_job(
            age_seconds=300, user_id=owner, session_id=sid, status="completed",
            completed_at=NOW() - timedelta(seconds=300),
            result_data={"completion_delivery_pending": marker},
            attached_message_id=attached,
        ))
    seen = []

    async def resume(job):
        seen.append(job.id)
        return True

    monkeypatch.setattr(job_recovery, "resume_conversation", resume)
    monkeypatch.setattr(job_recovery, "_completion_scan_after", None)
    await job_recovery.resume_unattached_completions()
    assert seen == [jobs[0]]
    async with get_db_session() as db:
        row = await db.get(VideoJob, jobs[0])
        row.attached_message_id = "message_delivered"
    seen.clear()
    await job_recovery.resume_unattached_completions()
    assert seen == []


async def test_expired_output_stops_recovery_without_resubmitting(monkeypatch):
    from video.transfer import TransferError

    calls = []
    _patch_provider(monkeypatch, {"status": "completed", "video_url": "https://cdn.example/expired"}, calls)

    async def expired(*_args):
        raise TransferError("download", 403, expired=True)

    async def no_resubmit(*_args):
        raise AssertionError("recovery must never purchase another generation")

    monkeypatch.setattr("video.jobs.copy_provider_video_to_oss", expired)
    monkeypatch.setattr("video.providers.ark.submit", no_resubmit)
    job_id = await _insert_job(age_seconds=5 * 86400, status="transfer_failed", error="HTTP 403: Forbidden")

    assert await job_recovery._recover_job(await _fetch(job_id)) is True
    job = await _fetch(job_id)
    assert job.status == "failed"
    assert job.completed_at is not None
    assert "expired" in job.error
    assert job.result_data["provider_status"] == "completed"
    assert job.result_data["transfer"]["reason"] == "source_url_expired"
    assert job.result_data["transfer"]["attempts"] == 1
    assert job.attempt == 1
    assert (await _fetch_asset(job.output_asset_id)).status == "failed"
    assert await job_recovery.sweep() == 0
    assert len(calls) == 1


async def test_transient_transfer_backoff_survives_reload_and_then_recovers(monkeypatch):
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video.tools import production as vp
    from video.transfer import TransferError, retry_after

    calls, copies = [], []
    _patch_provider(monkeypatch, {"status": "completed", "video_url": "https://cdn.example/video"}, calls)

    async def flaky_copy(*_args):
        copies.append(True)
        if len(copies) == 1:
            raise TransferError("download", 503)
        return 4321

    monkeypatch.setattr("video.jobs.copy_provider_video_to_oss", flaky_copy)
    job_id = await _insert_job(age_seconds=600)
    original = await _fetch(job_id)
    try:
        assert await job_recovery._recover_job(original) is False
        job = await _fetch(job_id)
        assert job.status == "transfer_failed"
        assert job.completed_at is None
        assert 0 < retry_after(job) <= 120
        assert job.result_data["transfer"]["attempts"] == 1
        assert await job_recovery._recover_job(job) is False
        # A caller holding the row from before the failure cannot skip the
        # stored next_retry_at when it reaches the transactional claim.
        await vp._finalize_segment(original, {"status": "completed", "video_url": "https://cdn.example/video"},
                                   job_recovery._recovery_context(job), DUMMY_SETTINGS, DUMMY_TARGET)
        assert len(calls) == len(copies) == 1

        async with get_db_session() as db:
            persisted = await db.get(VideoJob, job_id)
            persisted.result_data = {**persisted.result_data, "transfer": {
                **persisted.result_data["transfer"], "next_retry_at": (NOW() - timedelta(seconds=1)).isoformat()}}
        assert await job_recovery._recover_job(await _fetch(job_id)) is True
        job = await _fetch(job_id)
        assert job.status == "completed"
        assert job.error is None
        assert job.result_data["transfer"]["attempts"] == 2
        assert job.result_data["transfer"]["next_retry_at"] is None
        assert (await _fetch_asset(job.output_asset_id)).status == "ready"
        assert len(calls) == len(copies) == 2
    finally:
        await _retire_test_job(job_id)


@pytest.mark.parametrize("prior_attempts,age_hours,expected_copies", [(7, 1, 1), (1, 25, 0), (8, 1, 0)])
async def test_recovery_has_persistent_attempt_and_elapsed_time_limits(monkeypatch, prior_attempts, age_hours, expected_copies):
    from video.transfer import TransferError

    copies, calls = [], []
    _patch_provider(monkeypatch, {"status": "completed", "video_url": "https://cdn.example/video"}, calls)

    async def forbidden_download(*_args):
        copies.append(True)
        raise TransferError("download", 403)  # No evidence of expiry: allow a bounded retry.

    monkeypatch.setattr("video.jobs.copy_provider_video_to_oss", forbidden_download)
    job_id = await _insert_job(age_seconds=600, status="transfer_failed", result_data={"transfer": {
        "attempts": prior_attempts, "first_attempt_at": (NOW() - timedelta(hours=age_hours)).isoformat(),
        "next_retry_at": None,
    }})
    assert await job_recovery._recover_job(await _fetch(job_id)) is True
    job = await _fetch(job_id)
    assert job.status == "failed"
    assert job.completed_at is not None
    assert job.result_data["transfer"]["reason"] == "retry_limit"
    assert len(copies) == expected_copies
    assert len(calls) == expected_copies  # Limits also work while the provider API is down.
    assert (await _fetch_asset(job.output_asset_id)).status == "failed"


async def _insert_asset(user_id: str) -> str:
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    asset_id = "asset_" + uuid.uuid4().hex[:12]
    async with get_db_session() as db:
        db.add(FileAsset(
            id=asset_id,
            user_id=user_id,
            session_id=None,
            project_id=None,
            name="v.mp4",
            oss_key=f"assets/{user_id}/{asset_id}/v.mp4",
            mime="video/mp4",
            size=0,
            status="pending",
            source="agent",
            transient=False,
            created_at=NOW(),
        ))
    return asset_id


async def _insert_job(*, age_seconds: int, **overrides) -> str:
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video.providers.router import provider_route_fingerprint

    user_id = overrides.pop("user_id", "u_" + uuid.uuid4().hex[:8])
    job_id = "vjob_" + uuid.uuid4().hex[:12]
    stamp = NOW() - timedelta(seconds=age_seconds)
    fields = dict(
        id=job_id,
        user_id=user_id,
        session_id=None,
        project_id=None,
        kind="segment",
        production_id=None,
        segment_id=None,
        idempotency_key=job_id,
        request_hash="",
        status="in_progress",
        provider_task_id="task_" + uuid.uuid4().hex[:8],
        output_asset_id=await _insert_asset(user_id),
        request_data={
            "provider_route_fingerprint": provider_route_fingerprint(DUMMY_TARGET),
            "provider_wire_format": "tokenspace_contents",
        },
        result_data={},
        attempt=1,
        created_at=stamp,
        updated_at=stamp,
    )
    fields.update(overrides)
    async with get_db_session() as db:
        db.add(VideoJob(**fields))
    return job_id


async def _fetch(job_id: str):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return await db.get(VideoJob, job_id)


async def _fetch_asset(asset_id: str):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    async with get_db_session() as db:
        return await db.get(FileAsset, asset_id)


async def _retire_test_job(job_id: str) -> None:
    """Keep an intentionally stranded row out of later shared-DB sweeps."""
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        if job is not None:
            job.status = "cancelled"
            job.updated_at = NOW()


def _patch_provider(monkeypatch, payload, calls=None):

    monkeypatch.setattr("video.providers.generation.configured_target", lambda model_override=None: (DUMMY_TARGET, DUMMY_SETTINGS))

    async def fake_status(target, task_id):
        if calls is not None:
            calls.append(task_id)
        return payload

    monkeypatch.setattr("video.providers.generation.provider_status", fake_status)

    async def fake_copy(url, oss, key, max_bytes):
        return 4321

    monkeypatch.setattr("video.jobs.copy_provider_video_to_oss", fake_copy)

    import core.oss
    monkeypatch.setattr(core.oss, "get_oss", lambda: None)


async def test_stale_in_progress_finalizes_when_provider_done(monkeypatch):
    _patch_provider(monkeypatch, {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"})
    job_id = await _insert_job(age_seconds=600)

    advanced = await job_recovery.sweep()

    assert advanced == 1
    job = await _fetch(job_id)
    assert job.status == "completed"
    asset = await _fetch_asset(job.output_asset_id)
    assert asset.status == "ready"
    assert asset.size == 4321


async def test_legacy_runtime_link_does_not_block_domain_recovery(monkeypatch):
    """The removed orchestration ledger no longer owns linked domain rows."""
    from video.providers.router import provider_route_fingerprint

    _patch_provider(monkeypatch, {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"})
    job_id = await _insert_job(
        age_seconds=600,
        request_data={
            "skill_job_id": "retired_job_123",
            "provider_route_fingerprint": provider_route_fingerprint(DUMMY_TARGET),
            "provider_wire_format": "tokenspace_contents",
        },
    )

    advanced = await job_recovery.sweep()

    assert advanced == 1
    assert (await _fetch(job_id)).status == "completed"


async def test_legacy_direct_job_is_not_polled_through_a_new_relay(monkeypatch):
    """Missing wire metadata predates relay support and means TokenSpace."""

    calls: list[str] = []
    monkeypatch.setattr("video.providers.generation.configured_target",
        lambda model_override=None: (RELAY_TARGET, DUMMY_SETTINGS),
    )

    async def must_not_poll(target, task_id):
        calls.append(task_id)
        raise AssertionError("a legacy TokenSpace task was sent to the relay")

    monkeypatch.setattr("video.providers.generation.provider_status", must_not_poll)
    job_id = await _insert_job(age_seconds=600, request_data={})
    job_recovery._route_mismatch_once.discard(job_id)
    warnings: list[str] = []
    monkeypatch.setattr(job_recovery.log, "warning", warnings.append)

    try:
        assert await job_recovery.sweep() == 0
        assert await job_recovery.sweep() == 0

        assert calls == []
        assert (await _fetch(job_id)).status == "in_progress"
        assert len([message for message in warnings if job_id in message]) == 1
    finally:
        await _retire_test_job(job_id)


async def test_fingerprint_mismatch_is_not_polled_or_mutated(monkeypatch):
    from video.providers.router import provider_route_fingerprint

    calls: list[str] = []
    monkeypatch.setattr("video.providers.generation.configured_target",
        lambda model_override=None: (RELAY_TARGET, DUMMY_SETTINGS),
    )

    async def must_not_poll(_target, task_id):
        calls.append(task_id)
        raise AssertionError("a task fingerprinted for another route was polled")

    monkeypatch.setattr("video.providers.generation.provider_status", must_not_poll)
    job_id = await _insert_job(
        age_seconds=600,
        request_data={
            "provider_route_fingerprint": provider_route_fingerprint(DUMMY_TARGET),
            "provider_wire_format": "tokenspace_contents",
        },
    )
    job_recovery._route_mismatch_once.discard(job_id)

    try:
        assert await job_recovery.sweep() == 0
        assert calls == []
        job = await _fetch(job_id)
        assert job.status == "in_progress"
        assert job.error is None
    finally:
        await _retire_test_job(job_id)


async def test_legacy_matching_relay_wire_without_fingerprint_is_quarantined(monkeypatch):

    calls: list[str] = []
    monkeypatch.setattr("video.providers.generation.configured_target",
        lambda model_override=None: (RELAY_TARGET, DUMMY_SETTINGS),
    )

    async def must_not_poll(_target, task_id):
        calls.append(task_id)
        raise AssertionError("a legacy task without full route identity was polled")

    monkeypatch.setattr("video.providers.generation.provider_status", must_not_poll)
    job_id = await _insert_job(
        age_seconds=600,
        request_data={"provider_wire_format": "bossip_videos"},
    )

    try:
        assert await job_recovery.sweep() == 0
        assert calls == []
        assert (await _fetch(job_id)).status == "in_progress"
    finally:
        await _retire_test_job(job_id)
        job_recovery._route_mismatch_once.discard(job_id)


async def test_matching_route_fingerprint_still_recovers(monkeypatch):
    from video.providers.router import provider_route_fingerprint

    _patch_provider(
        monkeypatch,
        {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"},
    )
    monkeypatch.setattr("video.providers.generation.configured_target",
        lambda model_override=None: (RELAY_TARGET, DUMMY_SETTINGS),
    )
    job_id = await _insert_job(
        age_seconds=600,
        request_data={
            "provider_route_fingerprint": provider_route_fingerprint(RELAY_TARGET),
            "provider_wire_format": "bossip_videos",
        },
    )

    assert await job_recovery.sweep() == 1
    assert (await _fetch(job_id)).status == "completed"


async def test_mismatch_batch_does_not_starve_a_newer_matching_job(monkeypatch):
    from video.providers.router import provider_route_fingerprint

    calls: list[str] = []
    _patch_provider(
        monkeypatch,
        {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"},
        calls,
    )
    monkeypatch.setattr("video.providers.generation.configured_target",
        lambda model_override=None: (RELAY_TARGET, DUMMY_SETTINGS),
    )
    mismatch_ids = [
        await _insert_job(
            age_seconds=700 - offset,
            request_data={"provider_wire_format": "tokenspace_contents"},
        )
        for offset in range(job_recovery.MAX_JOBS_PER_SWEEP)
    ]
    matching_id = await _insert_job(
        age_seconds=600,
        request_data={
            "provider_route_fingerprint": provider_route_fingerprint(RELAY_TARGET),
            "provider_wire_format": "bossip_videos",
        },
    )
    matching_task_id = (await _fetch(matching_id)).provider_task_id
    job_recovery._scan_after = None

    try:
        assert await job_recovery.sweep() == 0
        assert calls == []
        assert await job_recovery.sweep() == 1
        assert calls == [matching_task_id]
        assert (await _fetch(matching_id)).status == "completed"
    finally:
        for job_id in mismatch_ids:
            await _retire_test_job(job_id)
            job_recovery._route_mismatch_once.discard(job_id)
        job_recovery._scan_after = None


async def test_stale_finalizing_reclaimed_and_completed(monkeypatch):
    _patch_provider(monkeypatch, {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"})
    job_id = await _insert_job(age_seconds=600, status="finalizing")

    advanced = await job_recovery.sweep()

    assert advanced == 1
    job = await _fetch(job_id)
    assert job.status == "completed"


async def test_route_mismatch_does_not_reclaim_stale_finalizing(monkeypatch):

    calls: list[str] = []
    monkeypatch.setattr("video.providers.generation.configured_target",
        lambda model_override=None: (RELAY_TARGET, DUMMY_SETTINGS),
    )

    async def must_not_poll(_target, task_id):
        calls.append(task_id)
        raise AssertionError("mismatched stale finalization was polled")

    monkeypatch.setattr("video.providers.generation.provider_status", must_not_poll)
    job_id = await _insert_job(
        age_seconds=600,
        status="finalizing",
        request_data={},
    )
    job_recovery._route_mismatch_once.discard(job_id)

    try:
        assert await job_recovery.sweep() == 0
        job = await _fetch(job_id)
        assert calls == []
        assert job.status == "finalizing"
        assert job.error is None
    finally:
        await _retire_test_job(job_id)


async def test_recent_finalizing_left_alone(monkeypatch):
    calls: list[str] = []
    _patch_provider(monkeypatch, {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"}, calls)
    # Stale enough to be selected (>120s) but younger than the 300s
    # finalization threshold: another process may still be uploading.
    job_id = await _insert_job(age_seconds=200, status="finalizing")

    advanced = await job_recovery.sweep()

    assert advanced == 0
    assert calls == []
    assert (await _fetch(job_id)).status == "finalizing"


async def test_provider_still_running_only_refreshes(monkeypatch):
    _patch_provider(monkeypatch, {"status": "running"})
    job_id = await _insert_job(age_seconds=600)

    advanced = await job_recovery.sweep()

    assert advanced == 0
    job = await _fetch(job_id)
    assert job.status == "in_progress"
    assert (await _fetch_asset(job.output_asset_id)).status == "pending"


async def test_unchanged_provider_poll_only_refreshes_a_due_heartbeat(monkeypatch):
    from video.jobs import update_job

    calls = []
    _patch_provider(monkeypatch, {"status": "running"}, calls)
    running = await _fetch(await _insert_job(age_seconds=1))
    assert not await job_recovery._recover_job(running)
    assert (await _fetch(running.id)).updated_at == running.updated_at

    due = await _fetch(await _insert_job(age_seconds=job_recovery.STALE_AFTER_SECONDS - 1))
    assert not await job_recovery._recover_job(due)
    assert (await _fetch(due.id)).updated_at > due.updated_at

    queued = await _fetch(await _insert_job(age_seconds=1, status="queued"))
    assert not await job_recovery._recover_job(queued)
    assert (await _fetch(queued.id)).status == "in_progress"
    # A slow response from the same provider cannot undo another worker's settlement.
    await update_job(queued.id, status="completed")
    assert not await job_recovery._recover_job(queued)
    assert (await _fetch(queued.id)).status == "completed"
    assert len(calls) == 4


async def test_provider_failed_settles_job(monkeypatch):
    _patch_provider(monkeypatch, {"status": "failed", "error": {"message": "boom"}})
    job_id = await _insert_job(age_seconds=600)

    advanced = await job_recovery.sweep()

    assert advanced == 1
    job = await _fetch(job_id)
    assert job.status == "failed"
    assert job.error == "boom"
    assert (await _fetch_asset(job.output_asset_id)).status == "failed"


async def test_other_provider_http_error_remains_retryable(monkeypatch):
    import httpx

    from video.providers.router import provider_route_fingerprint

    calls: list[str] = []
    monkeypatch.setattr("video.providers.generation.configured_target",
        lambda model_override=None: (DUMMY_TARGET, DUMMY_SETTINGS),
    )

    async def unavailable(_target, task_id):
        calls.append(task_id)
        request = httpx.Request("GET", f"https://api.example/tasks/{task_id}")
        response = httpx.Response(503, request=request, json={"error": "unavailable"})
        raise httpx.HTTPStatusError(
            "service unavailable",
            request=request,
            response=response,
        )

    monkeypatch.setattr("video.providers.generation.provider_status", unavailable)
    job_id = await _insert_job(
        age_seconds=600,
        request_data={
            "provider_route_fingerprint": provider_route_fingerprint(DUMMY_TARGET),
            "provider_wire_format": "tokenspace_contents",
        },
    )
    job_recovery._failed_once.discard(job_id)
    warnings: list[str] = []
    monkeypatch.setattr(job_recovery.log, "warning", warnings.append)

    try:
        assert await job_recovery.sweep() == 0
        assert await job_recovery.sweep() == 0
        assert calls == [(await _fetch(job_id)).provider_task_id] * 2
        assert len([message for message in warnings if job_id in message]) == 1
        job = await _fetch(job_id)
        assert job.status == "in_progress"
        assert job.error is None
    finally:
        await _retire_test_job(job_id)


async def test_fresh_job_untouched(monkeypatch):
    calls: list[str] = []
    _patch_provider(monkeypatch, {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"}, calls)
    job_id = await _insert_job(age_seconds=10)

    advanced = await job_recovery.sweep()

    assert advanced == 0
    assert calls == []
    assert (await _fetch(job_id)).status == "in_progress"


async def test_ambiguous_submitting_untouched(monkeypatch):
    calls: list[str] = []
    _patch_provider(monkeypatch, {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"}, calls)
    job_id = await _insert_job(age_seconds=600, status="submitting", provider_task_id=None)

    advanced = await job_recovery.sweep()

    assert advanced == 0
    assert calls == []
    assert (await _fetch(job_id)).status == "submitting"


async def test_recovery_settles_a_paid_job_with_no_production_attached(monkeypatch):
    """Generation is standalone now, so a stranded job has nothing to mirror.

    The point of the sweep is unchanged and is the only thing that matters:
    provider output that was already paid for must never be lost because the
    process that submitted it went away.
    """
    _patch_provider(monkeypatch, {"status": "succeeded", "video_url": "https://cdn.example/v.mp4"})
    user_id = "u_" + uuid.uuid4().hex[:8]
    job_id = await _insert_job(age_seconds=600, user_id=user_id)

    advanced = await job_recovery.sweep()

    assert advanced == 1
    job = await _fetch(job_id)
    assert job.status == "completed"
    assert job.output_asset_id
    assert job.production_id is None and job.segment_id is None
    assert job.result_data["completion_delivery_pending"] is True


async def test_status_without_job_id_lists_every_shot_of_the_conversation_for_recovery():
    # Measured 2026-10-26: five shots completed upstream, a continuation fetched
    # the one its wake named and asked for the storyboard again.
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from video.tools import production as vp

    uid, sid = "u_list_" + uuid.uuid4().hex[:6], "session_list_" + uuid.uuid4().hex[:6]
    done = []
    for shot in range(1, 6):
        job_id = await _insert_job(age_seconds=600 - shot, user_id=uid, session_id=sid, status="completed",
                                   prompt=f"镜头{shot}：抽象流体色彩缓慢旋转",
                                   request_data={"shot": shot, "duration": 10, "ratio": "9:16"},
                                   attached_message_id="message_1" if shot == 1 else None)
        done.append(job_id)
    failed = await _insert_job(age_seconds=10, user_id=uid, session_id=sid, status="failed",
                               prompt="镜头6：粒子汇聚", request_data={"shot": 6}, error="provider refused")
    await _insert_job(age_seconds=10, user_id="someone_else", session_id=sid, status="completed",
                      prompt="other user's shot")
    await _insert_job(age_seconds=10, user_id=uid, session_id="another_session", status="completed",
                      prompt="other conversation")
    async with get_db_session() as db:
        for job_id in done:
            job = await db.get(VideoJob, job_id)
            (await db.get(FileAsset, job.output_asset_id)).status = "ready"

    result = await vp.execute_generate(vp.VideoGenerateArgs(action="status"),
                                       SimpleNamespace(user_id=uid, session_id=sid))

    rows = result.metadata["jobs"]
    assert [row["shot"] for row in rows] == [1, 2, 3, 4, 5, 6]
    assert [row["job_id"] for row in rows] == [*done, failed]
    assert all(row["asset_id"] for row in rows[:5]) and rows[5]["asset_id"] is None
    assert "镜头3：抽象流体色彩缓慢旋转" in result.output and "error=provider refused" in result.output
    assert "other user's shot" not in result.output and "other conversation" not in result.output
    assert "never resubmit a completed" in result.output
    assert "shown_in_chat=true" in result.output.splitlines()[1]


def test_completion_wake_points_the_continuation_at_every_shot():
    prompt = job_recovery.RESUME_PROMPT.format(job_id="vjob_x")
    assert "vjob_x" in prompt and "不填 job_id" in prompt and "不要重新提交" in prompt
    assert "不要再向用户索要" in prompt


async def test_attaching_a_clip_by_asset_marks_its_job_shown_so_later_wakes_do_not_repeat_it(monkeypatch):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from assets.agent_tools import delivery as asset_delivery
    from video.tools import production as vp
    from tool.framework.tool import ToolResult

    uid, sid = "u_shown_" + uuid.uuid4().hex[:6], "session_shown_" + uuid.uuid4().hex[:6]
    job_id = await _insert_job(age_seconds=60, user_id=uid, session_id=sid, status="completed",
                               request_data={"shot": 1}, prompt="镜头1")
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        asset = await db.get(FileAsset, job.output_asset_id)
        asset.status = "ready"
        asset_id = asset.id
    async def found(identity, ctx):
        async with get_db_session() as db:
            return await db.get(FileAsset, identity)
    async def attached(asset, ctx, **kwargs):
        return ToolResult(title="attached", output="attached=true", metadata={"asset_id": asset.id})
    monkeypatch.setattr(asset_delivery, "find_owned_ready_asset", found)
    monkeypatch.setattr(asset_delivery, "attach_owned_asset", attached)
    ctx = SimpleNamespace(user_id=uid, session_id=sid, message_id="message_reply")

    await vp.execute_generate(vp.VideoGenerateArgs(action="attach", asset_id=asset_id), ctx)

    async with get_db_session() as db:
        assert (await db.get(VideoJob, job_id)).attached_message_id == "message_reply"
    listing = await vp.execute_generate(vp.VideoGenerateArgs(action="status"), ctx)
    assert "shown_in_chat=true" in listing.output


@pytest.mark.parametrize("kind", ["segment", "compose"])
async def test_explicit_media_wait_deadline_returns_pending_without_resubmitting(kind, monkeypatch):
    import asyncio
    from video import ready
    from video.tools import compose, production
    from tool.framework.tool import ToolContext

    ctx = ToolContext(session_id=f"media-deadline-{kind}", user_id="owner")
    job_id = await _insert_job(age_seconds=1, kind=kind, session_id=ctx.session_id, user_id=ctx.user_id)
    monkeypatch.setattr(ready, "watch", lambda job: None)
    model, execute = ((production.VideoGenerateArgs, production.execute_generate) if kind == "segment"
                      else (compose.VideoComposeArgs, compose.execute_compose))
    args = model(action="await_ready", job_id=job_id, wait_seconds=0.01)
    result = await asyncio.wait_for(execute(args, ctx), timeout=1)
    assert result.metadata["still_running"]
    assert result.metadata["pending_job_ids"] == [job_id]
    assert (await _fetch(job_id)).status == "in_progress"


async def test_await_ready_cancels_only_the_wait_and_accounts_for_suspended_time(monkeypatch):
    import asyncio
    from core.timing import current
    from tool.framework.tool import ToolContext
    from trajectory.latency import RunTiming
    from video import ready

    ctx = ToolContext(session_id="cancel-media-wait", user_id="owner")
    job_id = await _insert_job(age_seconds=1, session_id=ctx.session_id, user_id=ctx.user_id)
    started = asyncio.Event()
    monkeypatch.setattr(ready, "watch", lambda job: started.set())
    timing = RunTiming()
    token = current.set(timing)
    try:
        waiter = asyncio.create_task(ready.wait_for_ready("segment", [job_id], ctx))
        await asyncio.wait_for(started.wait(), 1)
        ctx.abort.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 1)
    finally:
        current.reset(token)
    assert timing.network_snapshot()["background_job_wait_ms"] > 0
    assert not timing.external.active
    assert (await _fetch(job_id)).status == "in_progress"


async def test_settled_watcher_wakes_all_remaining_waiters(monkeypatch):
    import asyncio
    from tool.framework.tool import ToolContext
    from video import ready
    from video.jobs import update_job

    ctx = ToolContext(session_id="shared-segment", user_id="owner")
    cancelled_ctx = ToolContext(session_id=ctx.session_id, user_id=ctx.user_id)
    job_id = await _insert_job(age_seconds=1, session_id=ctx.session_id, user_id=ctx.user_id)
    settle, both_waiting = asyncio.Event(), asyncio.Event()
    watcher_tasks = []

    async def settle_later(key):
        await settle.wait()
        await update_job(key, status="completed")

    watch = ready.watch
    def shared_watch(row):
        watcher_tasks.append(watch(row))
        if len(watcher_tasks) == 2:
            both_waiting.set()
        return watcher_tasks[-1]

    monkeypatch.setattr(ready, "_watch_segment", settle_later)
    monkeypatch.setattr(ready, "watch", shared_watch)
    monkeypatch.setattr(ready, "POLL_SECONDS", 30)
    cancelled = asyncio.create_task(ready.wait_for_ready("segment", [job_id], cancelled_ctx))
    waiting = asyncio.create_task(ready.wait_for_ready("segment", [job_id], ctx))
    try:
        await asyncio.wait_for(both_waiting.wait(), 2)
        assert watcher_tasks[0] is watcher_tasks[1]
        cancelled_ctx.abort.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(cancelled, 1)
        assert not watcher_tasks[0].done()
        settle.set()
        assert [row.id for row in await asyncio.wait_for(waiting, 2)] == [job_id]
    finally:
        settle.set()
        for waiter in (cancelled, waiting):
            waiter.cancel()
        await asyncio.gather(cancelled, waiting, *watcher_tasks, return_exceptions=True)


async def test_await_ready_returns_first_actionable_owned_shot(monkeypatch):
    import asyncio
    from tool.framework.tool import ToolContext, ToolResult
    from video.tools.production import _update_job
    from video import ready

    ctx = ToolContext(session_id="ready-group", user_id="owner")
    pending, finished = [await _insert_job(age_seconds=1, session_id=ctx.session_id, user_id=ctx.user_id)
                         for _ in range(2)]
    foreign = await _insert_job(age_seconds=1, session_id="other", user_id=ctx.user_id)
    watching = asyncio.Event()
    monkeypatch.setattr(ready, "watch", lambda job: watching.set())
    monkeypatch.setattr(ready, "POLL_SECONDS", 0.01)
    refused = await ready.wait_for_ready("segment", [pending, foreign], ctx)
    assert isinstance(refused, ToolResult) and refused.metadata["error"] and not watching.is_set()
    task = asyncio.create_task(ready.wait_for_ready("segment", [pending, finished, pending], ctx))
    await asyncio.wait_for(watching.wait(), 1)
    assert not task.done()
    await _update_job(finished, status="failed", result_data={"completion_delivery_pending": True})
    jobs = await asyncio.wait_for(task, 2)
    assert [job.id for job in jobs] == [finished]
    await ready.acknowledge_failure(jobs[0])
    assert (await _fetch(finished)).result_data["completion_delivery_pending"] is False
    assert (await _fetch(pending)).status == "in_progress"


async def test_managed_completion_defers_wake_to_idle_recovery(monkeypatch):
    from video import compose_recovery

    job = await _fetch(await _insert_job(age_seconds=1, session_id="active-run",
                                        request_data={"submit_run_id": "r1"}))
    async def busy(_sid):
        return True

    inbox_checks = []
    async def check_inbox(_job):
        inbox_checks.append(_job.id)
        return True

    monkeypatch.setattr(compose_recovery, "_session_busy", busy)
    monkeypatch.setattr(job_recovery, "_continuation_queued", check_inbox)
    assert not await job_recovery.resume_conversation(job)
    assert inbox_checks == []


@pytest.mark.parametrize("reviewed", [False, True])
async def test_idle_background_receipts_coalesce_under_session_lock(monkeypatch, reviewed):
    from agent import inbox
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.session import Session
    from sqlalchemy import select

    uid, sid = "u_coalesce_ready", f"session_coalesce_ready_{uuid.uuid4().hex}"
    scope = f"light:{sid}:3"
    data = {"submit_run_id": "r1"}
    if reviewed:
        data["background_review"] = {"group": scope}
    async with get_db_session() as db:
        db.add(Session(id=sid, user_id=uid, workspace_id="w", project_id="p", agent="build",
                       status="idle", light_production={"run": {"job_prefix": scope}} if reviewed else {},
                       created_at=NOW(), updated_at=NOW()))
    jobs = [await _fetch(await _insert_job(age_seconds=40, session_id=sid, user_id=uid,
                status="completed", completed_at=NOW(), request_data=data,
                result_data={"completion_delivery_pending": True})) for _ in range(2)]
    wakes = []
    async def wake(session_id, user_id):
        wakes.append((session_id, user_id))
    monkeypatch.setattr(inbox, "wake_inbox_session", wake)
    assert await job_recovery.resume_conversation(jobs[0])
    async with get_db_session() as db:
        prompt = await db.scalar(select(AgentInboxItem.prompt).where(AgentInboxItem.session_id == sid))
    assert (f"{scope}:shotN" in prompt) == reviewed
    assert (f"{scope}:final" in prompt) == reviewed
    request = dict(delivery="followup", prompt="another ready shot", system=True,
                   origin_ref={}, client_id="vjob:" + jobs[1].id)
    assert await job_recovery._accept_idle_completion(jobs[1], request) is None
    assert wakes == [(sid, uid)]


async def test_delivered_template_cut_consumes_only_its_own_late_receipt():
    from db.base import get_db_session
    from db.models.session import Session

    uid, sid, scope = "u_finished_cut", "session_finished_cut", "light:version3"
    async with get_db_session() as db:
        db.add(Session(id=sid, user_id=uid, workspace_id="w", project_id="p", status="idle", agent="build",
                       light_production={"run": {"job_prefix": scope}}, created_at=NOW(), updated_at=NOW()))
    await _insert_job(age_seconds=2, session_id=sid, user_id=uid, kind="compose", status="completed",
                      idempotency_key=scope + ":final", attached_message_id="delivered")
    async def accept(prefix):
        job = await _fetch(await _insert_job(age_seconds=5, session_id=sid, user_id=uid, status="completed",
                               idempotency_key=prefix + ":shot1", result_data={"completion_delivery_pending": True}))
        receipt = await job_recovery._accept_idle_completion(job, dict(delivery="followup", prompt="ready",
                  client_id="vjob:" + job.id, system=True, origin_ref={}))
        return receipt, (await _fetch(job.id)).result_data["completion_delivery_pending"]
    assert await accept(scope) == (None, False)
    receipt, pending = await accept("another-project")
    assert receipt.created and pending


async def test_await_current_batch_uses_owner_session_run_and_waits_for_all_segments(monkeypatch):
    import asyncio
    from tool.framework.tool import ToolContext
    from video import ready
    from video.jobs import update_job
    from video.tools.production import VideoGenerateArgs, execute_generate

    ctx = ToolContext(user_id="owner", session_id="batch", run_id="run123")
    owned = dict(session_id=ctx.session_id, user_id=ctx.user_id, request_data={"submit_run_id": ctx.run_id})
    finished = await _insert_job(age_seconds=5, **owned, status="completed")
    pending = await _insert_job(age_seconds=1, **owned)
    for overrides in ({"session_id": "another-chat"}, {"user_id": "another-owner"},
                      {"request_data": {"submit_run_id": "earlier"}}, {"kind": "compose"}):
        await _insert_job(age_seconds=1, **{**owned, **overrides})
    event = asyncio.Event()
    monkeypatch.setattr(ready, "watch", lambda job: event.set())
    monkeypatch.setattr(ready, "POLL_SECONDS", 0.01)
    async def attached(*args, **kwargs):
        return True
    monkeypatch.setattr("video.jobs.attach_completed", attached)
    args = VideoGenerateArgs(action="await_ready")
    task = asyncio.create_task(execute_generate(args, ctx))
    await asyncio.wait_for(event.wait(), 2)
    assert not task.done()
    await update_job(pending, status="completed")
    result = await asyncio.wait_for(task, 2)
    assert [r["job_id"] for r in result.metadata["jobs"]] == [finished, pending]
    assert result.metadata["pending_job_ids"] == [] and not result.metadata.get("error")
    ctx.run_id = ""
    assert (await execute_generate(args, ctx)).metadata["error"]


async def test_delivered_segment_retries_only_failed_settlement(monkeypatch):
    from decimal import Decimal
    from unittest.mock import AsyncMock
    from video import jobs
    calls = []
    _patch_provider(monkeypatch, {"status": "completed", "video_url": "https://cdn.example/video"}, calls)
    copy = AsyncMock(return_value=4096)
    settle = AsyncMock(side_effect=[RuntimeError("temporary billing outage"), Decimal("0.6")])
    monkeypatch.setattr(jobs, "copy_provider_video_to_oss", copy)
    monkeypatch.setattr("billing.media.settle_generation", settle)
    jid = await _insert_job(age_seconds=600)
    try:
        assert await job_recovery._recover_job(await _fetch(jid))
        row = await _fetch(jid)
        assert row.status == "completed" and row.result_data["settlement_pending"]
        assert await jobs.retry_segment_settlements(10) == 1
        assert await jobs.retry_segment_settlements(10) == 0
        row = await _fetch(jid)
        assert "settlement_pending" not in row.result_data and row.result_data["credits"] == "0.6"
        assert len(calls) == copy.await_count == 1
    finally:
        await _retire_test_job(jid)
