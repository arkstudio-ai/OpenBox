"""Subprocess worker for the direct-video restart recovery integration test.

This is intentionally a test helper rather than a pytest module.  Each phase
runs in a fresh interpreter so no coroutine, module global, or monkeypatch can
accidentally bridge the simulated backend restart.
"""
from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import os
import socket
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


USER_ID = "restart-e2e-user"
MODEL = "restart-e2e-seedance"
PROMPT = "restart-e2e shot: a locked-off half-body presenter"
IDEMPOTENCY_KEY = "restart-e2e:shot1:v1"
TASK_ID = "mock-provider-task-1"
RESULT_PREFIX = "RESTART_E2E_RESULT="


def _assert_loopback(url: str) -> None:
    """Make an accidental real-provider call impossible in this helper."""
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        raise RuntimeError("restart E2E provider must be a loopback HTTP endpoint")


def _install_loopback_network_guard() -> None:
    """Fail closed if production code tries any non-loopback socket."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex

    def checked_address(sock: socket.socket, address) -> None:
        if sock.family not in {socket.AF_INET, socket.AF_INET6}:
            return
        host = str(address[0])
        try:
            is_loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            is_loopback = host == "localhost"
        if not is_loopback:
            raise RuntimeError(f"restart E2E blocked non-loopback connection to {host}")

    def guarded_connect(sock: socket.socket, address):
        checked_address(sock, address)
        return original_connect(sock, address)

    def guarded_connect_ex(sock: socket.socket, address):
        checked_address(sock, address)
        return original_connect_ex(sock, address)

    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex


def _patch_runtime(provider_url: str):
    from core import config
    from video.tools import production

    _assert_loopback(provider_url)
    provider = "restart-e2e-mock"
    config._config = config.OpenBoxConfig(
        provider={provider: config.ProviderConfig(base_url=provider_url, api_key="restart-e2e-secret")},
        video_generation=config.VideoGenerationConfig(
            model=MODEL,
            models=[config.VideoModelConfig(id=MODEL, provider=provider, channel="ark", resolutions=["720p"])],
            default_resolution="720p",
            daily_job_limit=0,
            dedupe=False,
        ),
    )
    return production


async def _open_database(path: Path, *, create: bool) -> None:
    from db.base import Base, init_engine

    engine = init_engine(f"sqlite+aiosqlite:///{path}")
    import db.models  # noqa: F401

    if create:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)


async def _snapshot() -> dict:
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        job = (
            await db.execute(
                select(VideoJob).where(
                    VideoJob.user_id == USER_ID,
                    VideoJob.kind == "segment",
                    VideoJob.idempotency_key == IDEMPOTENCY_KEY,
                )
            )
        ).scalar_one()
        asset = await db.get(FileAsset, job.output_asset_id)
        return {
            "pid": os.getpid(),
            "job_id": job.id,
            "job_status": job.status,
            "provider_task_id": job.provider_task_id,
            "idempotency_key": job.idempotency_key,
            "attempt": job.attempt,
            "job_asset_id": job.output_asset_id,
            "route_fingerprint": (job.request_data or {}).get(
                "provider_route_fingerprint"
            ),
            "asset_status": asset.status,
            "asset_size": asset.size,
        }


async def _submit(database: Path, provider_url: str) -> dict:
    await _open_database(database, create=True)
    video = _patch_runtime(provider_url)

    from tool.framework.tool import ToolContext

    result = await video.execute_generate(
        video.VideoGenerateArgs(
            action="submit",
            prompt=PROMPT,
            model=MODEL,
            idempotency_key=IDEMPOTENCY_KEY,
        ),
        ToolContext(user_id=USER_ID),
    )
    assert result.metadata.get("job_id"), (result.title, result.output)
    snapshot = await _snapshot()
    snapshot.update(
        {
            "phase": "submit",
            "tool_status": result.metadata.get("status"),
        }
    )
    return snapshot


async def _recover(database: Path, provider_url: str) -> dict:
    await _open_database(database, create=False)
    video = _patch_runtime(provider_url)

    # Model a reconnect racing startup recovery: the persisted in-progress row
    # must win before the sweep has had a chance to poll the provider.
    from tool.framework.tool import ToolContext

    replay_before_recovery = await video.execute_generate(
        video.VideoGenerateArgs(
            action="submit",
            prompt=PROMPT,
            model=MODEL,
            idempotency_key=IDEMPOTENCY_KEY,
        ),
        ToolContext(user_id=USER_ID),
    )

    # The integration boundary under test is provider polling plus durable DB
    # finalization. OSS byte transfer is orthogonal and must not leave loopback.
    async def local_copy(url, _oss, _key, _max_bytes, *, route=None):
        if url != "https://mock.invalid/recovered.mp4":
            raise AssertionError(f"unexpected mock result URL: {url}")
        return 777

    from video import jobs
    jobs.copy_provider_video_to_oss = local_copy
    import core.oss

    core.oss.get_oss = lambda: object()

    from video import job_recovery

    # Avoid making the test sleep for the production two-minute staleness
    # window.  A negative threshold means the just-restarted process owns the
    # row immediately; it does not alter any production state transition.
    job_recovery.STALE_AFTER_SECONDS = -1
    job_recovery.schedule_startup_recovery()
    await job_recovery._startup_task
    after_startup = await _snapshot()

    # A client can retry the same submit after reconnecting.  The exhausted
    # approval and completed row must still resolve to the existing job without
    # another provider POST.
    replay = await video.execute_generate(
        video.VideoGenerateArgs(
            action="submit",
            prompt=PROMPT,
            model=MODEL,
            idempotency_key=IDEMPOTENCY_KEY,
        ),
        ToolContext(user_id=USER_ID),
    )
    second_sweep = await job_recovery.sweep()
    final = await _snapshot()
    final.update(
        {
            "phase": "recover",
            "pre_recovery_replay_status": replay_before_recovery.metadata.get(
                "status"
            ),
            "pre_recovery_replay_idempotent_reuse": (
                replay_before_recovery.metadata.get("idempotent_reuse")
            ),
            "startup_job_status": after_startup["job_status"],
            "replay_status": replay.metadata.get("status"),
            "replay_idempotent_reuse": replay.metadata.get("idempotent_reuse"),
            "second_sweep": second_sweep,
        }
    )
    return final


async def _ims_interruption(database: Path, provider_url: str, phase: str) -> dict:
    from core import oss
    from tool.framework.tool import ToolContext
    from video import ims_client
    from video.tools.compose import VideoComposeArgs, execute_compose

    await _open_database(database, create=phase == "ims-submit")
    _patch_runtime(provider_url)
    ctx = ToolContext(user_id=USER_ID, workspace_id="workspace", session_id="cut", run_id=phase)
    class Bucket:
        bucket = "mock-bucket"
        host = "mock-bucket.oss-cn-shanghai.aliyuncs.com"
    oss.get_oss = Bucket

    async def accepted(**kwargs):
        # The simulated provider has accepted the request. Kill the worker before
        # its API call returns, leaving the job in the real submitting state.
        job_id = json.loads(kwargs["user_data"])["openbox_job"]
        with database.with_suffix(".receipts").open("a") as receipts:
            receipts.write(json.dumps({"JobId": "paid-ims", "UserData": kwargs["user_data"],
                                       "MediaURL": json.loads(kwargs["output_media_config"])["MediaURL"]}) + "\n")
        print(RESULT_PREFIX + json.dumps({"pid": os.getpid(), "job_id": job_id}), flush=True)
        os._exit(0)

    ims_client.submit_media_producing_job = accepted
    if phase == "ims-reconcile":
        from datetime import timedelta
        from db.models.video_job import VideoJob
        from db.base import get_db_session
        from video.compose_recovery import sweep

        row = json.loads(database.with_suffix(".receipts").read_text())
        async def lookup(action, params):
            assert action == "ListMediaProducingJobs"
            return {"MediaProducingJobList": [row]}
        ims_client._rpc = lookup
        async with get_db_session() as db:
            original = await db.get(VideoJob, json.loads(row["UserData"])["openbox_job"])
            original.updated_at = original.updated_at - timedelta(minutes=5)
        assert await sweep() == 1
    key = "ims-recover" if phase == "ims-reconcile" else phase
    result = await execute_compose(VideoComposeArgs(
        action="submit", idempotency_key=key, timeline={"shots": [
            {"asset": f"oss://{Bucket.bucket}/assets/{USER_ID}/approved.mp4", "duration_sec": 4},
        ]}), ctx)
    return {"pid": os.getpid(), **result.metadata}


async def _main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("submit", "recover", "ims-submit", "ims-recover", "ims-reconcile"))
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--provider-url", required=True)
    args = parser.parse_args()
    _install_loopback_network_guard()
    if args.phase.startswith("ims-"):
        result = await _ims_interruption(args.database, args.provider_url, args.phase)
    else:
        worker = _submit if args.phase == "submit" else _recover
        result = await worker(args.database, args.provider_url)
    from db.base import close_engine

    await close_engine()
    print(RESULT_PREFIX + json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(_main())
