"""Opt-in queue integration test against two workers and a disposable PostgreSQL volume."""

import asyncio
import os
import subprocess
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from dbos import DBOSClient
from sqlalchemy import text
from task_queue.config import TaskQueueSettings
from task_queue.registry import load_registry
from task_queue.service import APPLICATION_NAME, TaskConflict, TaskNotFound, TaskService
from task_queue.store import SCHEMA

_ROOT = Path(__file__).resolve().parents[3]
_MANIFEST = _ROOT / "docker-compose.task-queue.yml"
_WORKSPACE = "docker-test"
_WORK = "demo.work.v1"
_ECHO = "demo.echo.v1"

pytestmark = pytest.mark.skipif(
    os.environ.get("OPENBOX_TASK_DOCKER_TEST") != "1",
    reason="Set OPENBOX_TASK_DOCKER_TEST=1 to run the local Docker queue test",
)


@pytest.fixture
def compose(tmp_path):
    override = tmp_path / "compose.test.yml"
    override.write_text(f"""services:
  postgres:
    ports: [\"127.0.0.1::5432\"]
    restart: \"no\"
  task-worker:
    restart: \"no\"
  task-worker-peer:
    extends:
      file: {_MANIFEST}
      service: task-worker
    environment:
      OPENBOX_TASK_EXECUTOR_ID: task-worker-2
    restart: \"no\"
""")
    args = [
        "docker",
        "compose",
        "-p",
        f"openbox-task-test-{uuid4().hex[:12]}",
        "-f",
        str(_MANIFEST),
        "-f",
        str(override),
    ]
    # Never use a caller's configured database or executor identity in this stack.
    env = {k: v for k, v in os.environ.items() if not k.startswith("OPENBOX_TASK_")}
    env["OPENBOX_TASK_WORKER_IMAGE"] = os.getenv(
        "OPENBOX_TASK_TEST_IMAGE", "openbox-task-worker:local"
    )
    env["OPENBOX_TASK_MODULES"] = "task_queue.demo,video.h3_queue"

    def run(*command: str, timeout: int = 40) -> str:
        proc = subprocess.run(
            [*args, *command],
            cwd=_ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode:
            pytest.fail(
                f"Docker Compose {command} failed:\n{proc.stdout}\n{proc.stderr}"
            )
        return proc.stdout + proc.stderr

    try:
        run(
            "up",
            "-d",
            "--no-build",
            "task-worker",
            "task-worker-peer",
        )
        yield run
    finally:
        run("down", "--volumes", "--remove-orphans")


def _settings(compose) -> TaskQueueSettings:
    port = compose("port", "postgres", "5432").strip().rsplit(":", 1)[1]
    return TaskQueueSettings(
        f"postgresql+asyncpg://task_queue:task_queue@127.0.0.1:{port}/task_queue",
        modules=("task_queue.demo", "video.h3_queue"),
    )


async def _until(check, *, seconds: float = 40):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        value = await check()
        if value:
            return value
        await asyncio.sleep(0.2)
    pytest.fail("Timed out waiting for the expected queue state")


async def _ready(compose, service: str) -> bool:
    return "Task worker ready" in await asyncio.to_thread(
        compose, "logs", "--no-color", service
    )


async def _completed(tasks: TaskService, ids) -> list | None:
    snapshots = [
        await tasks.status(task_id, workspace_id=_WORKSPACE) for task_id in ids
    ]
    assert all(task.status != "failed" for task in snapshots), snapshots
    return snapshots if all(task.status == "succeeded" for task in snapshots) else None


async def _rollback_probe(tasks: TaskService, settings: TaskQueueSettings) -> None:
    engine = settings.async_engine()
    try:
        async with engine.connect() as conn:
            transaction = await conn.begin()
            task_id = await tasks.enqueue(
                conn,
                _ECHO,
                {"message": "rolled back"},
                workspace_id=_WORKSPACE,
                idempotency_key="rollback",
            )
            await transaction.rollback()
            assert not await conn.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM openbox_tasks.workflow_status WHERE workflow_uuid=:id)"
                ),
                {"id": str(task_id)},
            )
        with pytest.raises(TaskNotFound):
            await tasks.status(task_id, workspace_id=_WORKSPACE)
    finally:
        await engine.dispose()


async def _checkpoint(settings: TaskQueueSettings, task_id) -> str | None:
    client = DBOSClient(
        system_database_url=settings.dbos_url,
        dbos_system_schema=SCHEMA,
        application_name=APPLICATION_NAME,
        lazy=True,
        retry_connection_errors=False,
    )
    try:
        for step in await client.list_workflow_steps_async(str(task_id)):
            if step["function_name"] == "demo.capture":
                return step["output"]
        return None
    finally:
        await asyncio.to_thread(client.destroy)


async def test_docker_queue_capacity_idempotency_and_crash_recovery(compose):
    settings = _settings(compose)
    registry = load_registry(settings.modules)
    await _until(lambda: _ready(compose, "task-worker"))
    await _until(lambda: _ready(compose, "task-worker-peer"))
    async with TaskService(settings, registry) as tasks:
        assert await tasks.queue_concurrency("metaso-video") == 15
        assert await tasks.queue_concurrency("jusuanhub-video") == 15
        assert await tasks.queue_concurrency("metaso-video", limit=1) == 1
        assert await tasks.queue_concurrency("jusuanhub-video") == 15
        assert await tasks.queue_concurrency("jusuanhub-video", limit=2) == 2
        with pytest.raises(ValueError, match="between 1 and 15"):
            await tasks.queue_concurrency("metaso-video", limit=16)
        await _rollback_probe(tasks, settings)
        payload = {"message": "separate queue"}
        echo, duplicate = await asyncio.gather(
            *[
                tasks.submit(
                    _ECHO, payload, workspace_id=_WORKSPACE, idempotency_key="echo"
                )
                for _ in range(2)
            ]
        )
        assert echo == duplicate
        with pytest.raises(TaskConflict):
            await tasks.submit(
                _ECHO,
                {"message": "different"},
                workspace_id=_WORKSPACE,
                idempotency_key="echo",
            )
        with pytest.raises(TaskNotFound):
            await tasks.status(echo, workspace_id="other-workspace")
        with pytest.raises(TaskNotFound):
            await tasks.cancel(echo, workspace_id="other-workspace")

        ids = await asyncio.gather(
            *[
                tasks.submit(
                    _WORK,
                    {"label": f"work-{n}", "seconds": 8},
                    workspace_id=_WORKSPACE,
                    idempotency_key=f"work-{n}",
                )
                for n in range(17)
            ]
        )
        (echo_result,) = await _until(lambda: _completed(tasks, [echo]))
        assert echo_result.result == payload
        results = await _until(lambda: _completed(tasks, ids))
        timings = [job.result for job in results]
        peak = max(
            sum(
                other["started_at"] <= current["started_at"] < other["finished_at"]
                for other in timings
            )
            for current in timings
        )
        assert peak == 15
        assert len({item["checkpoint"] for item in timings}) == 17
        for worker in ("task-worker", "task-worker-peer"):
            logs = compose("logs", "--no-color", worker)
            assert any(f"Demo work started task={task_id}" in logs for task_id in ids)

        await asyncio.to_thread(compose, "stop", "task-worker-peer")
        interrupted = await tasks.submit(
            _WORK,
            {"label": "interrupt", "seconds": 10},
            workspace_id=_WORKSPACE,
            idempotency_key="interrupt",
        )
        checkpoint = await _until(lambda: _checkpoint(settings, interrupted))
        with pytest.raises(TaskConflict):
            await tasks.cancel(interrupted, workspace_id=_WORKSPACE)
        await asyncio.to_thread(compose, "kill", "-s", "SIGKILL", "task-worker")
        queued = await tasks.submit(
            _ECHO,
            {"message": "survives"},
            workspace_id=_WORKSPACE,
            idempotency_key="queued",
        )
        cancelled = await tasks.submit(
            _WORK,
            {"label": "cancelled"},
            workspace_id=_WORKSPACE,
            idempotency_key="cancelled",
        )
        await tasks.cancel(cancelled, workspace_id=_WORKSPACE)
        await tasks.cancel(cancelled, workspace_id=_WORKSPACE)
        assert (await tasks.status(queued, workspace_id=_WORKSPACE)).status == "queued"

    # Replace both containers while keeping only the database volume and the executor ID.
    compose("kill", "-s", "SIGKILL", "postgres")
    compose("up", "-d", "--no-deps", "--force-recreate", "--wait", "postgres")
    compose("up", "-d", "--no-deps", "--force-recreate", "task-worker")
    await _until(lambda: _ready(compose, "task-worker"))
    async with TaskService(_settings(compose), registry) as tasks:
        assert await tasks.queue_concurrency("metaso-video") == 1
        assert await tasks.queue_concurrency("jusuanhub-video") == 2
        resumed, delivered = await _until(
            lambda: _completed(tasks, [interrupted, queued])
        )
        assert resumed.result["checkpoint"] == checkpoint
        assert delivered.result == {"message": "survives"}
        stopped = await tasks.status(cancelled, workspace_id=_WORKSPACE)
        assert stopped.status == "cancelled" and stopped.started_at is None
        new_logs = compose("logs", "--no-color", "task-worker")
        assert f"Demo work started task={interrupted}" in new_logs
        assert f"Demo checkpoint task={interrupted}" not in new_logs
        assert f"Demo work started task={cancelled}" not in new_logs
