"""Run registered task handlers in a standalone DBOS executor."""

import asyncio
import logging
import signal
from threading import Event
from uuid import UUID

from dbos import DBOS, WorkflowSerializationFormat
from pydantic import JsonValue
from sqlalchemy import Engine, create_engine, func, select, update

from .config import TaskQueueSettings
from .registry import TaskContext, TaskRegistry, TaskSpec
from .service import APPLICATION_NAME
from .store import SCHEMA, TaskBase, TaskRequest

log = logging.getLogger(__name__)

# A registered handler can checkpoint individual effects and choose retries for each step.
step = DBOS.step


def initialize(settings: TaskQueueSettings) -> None:
    """Bootstrap a new installation or upgrade DBOS before starting consumers."""
    DBOS.migrate(settings.dbos_url, schema=SCHEMA)
    engine = create_engine(settings.dbos_url)
    try:
        TaskBase.metadata.create_all(engine)
    finally:
        engine.dispose()


def _bind_workflow(spec: TaskSpec, engine: Engine) -> None:
    @step(name="openbox_tasks.begin")
    def begin(task_id: str) -> tuple[str, str | None] | None:
        with engine.begin() as conn:
            row = conn.execute(
                update(TaskRequest)
                .where(
                    TaskRequest.id == UUID(task_id),
                    TaskRequest.task_type == spec.name,
                    TaskRequest.cancelled_at.is_(None),
                )
                .values(started_at=func.coalesce(TaskRequest.started_at, func.now()))
                .returning(TaskRequest.workspace_id, TaskRequest.business_id)
            ).one_or_none()
            return (row.workspace_id, row.business_id) if row else None

    @DBOS.workflow(
        name=spec.name, serialization_type=WorkflowSerializationFormat.PORTABLE
    )
    async def run(task_id: str, payload: dict) -> JsonValue:
        # DBOS keeps the task input and the checkpoint. The row lock in begin()
        # serializes the first effect with a concurrent cancellation.
        owner = await asyncio.to_thread(begin, task_id)
        if owner is None:
            return None
        ctx = TaskContext(UUID(task_id), owner[0], owner[1])
        return await spec.handler(ctx, spec.payload_model.model_validate(payload))


def run_worker(
    settings: TaskQueueSettings, registry: TaskRegistry, queues: list[str] | None = None
) -> None:
    if not settings.executor_id:
        raise ValueError("OPENBOX_TASK_EXECUTOR_ID is required for worker recovery")
    if not settings.application_version:
        raise ValueError("OPENBOX_TASK_VERSION must not be empty")
    configured = {queue.name: queue for queue in registry.queues}
    names = list(dict.fromkeys(queues)) if queues else list(configured)
    if not set(names) <= configured.keys():
        raise ValueError("Worker can only listen to registered queues")

    stop = Event()
    previous = {
        signum: signal.signal(signum, lambda *_: stop.set())
        for signum in (signal.SIGINT, signal.SIGTERM)
    }
    options = {"options": "-c synchronous_commit=on"}
    engine = create_engine(
        settings.dbos_url,
        connect_args=options,
        pool_size=settings.database_pool_size,
        max_overflow=0,
        pool_pre_ping=True,
    )
    try:
        with engine.connect() as conn:
            conn.execute(select(TaskRequest.id).limit(1))
        for spec in registry.tasks:
            _bind_workflow(spec, engine)
        DBOS(
            config={
                "name": APPLICATION_NAME,
                "application_version": settings.application_version,
                "executor_id": settings.executor_id,
                "system_database_url": settings.dbos_url,
                "dbos_system_schema": SCHEMA,
                "sys_db_pool_size": settings.database_pool_size,
                "db_engine_kwargs": {"connect_args": options},
                "run_migrations": False,
            }
        )
        DBOS.listen_queues(names)
        DBOS.launch()
        for name in names:
            queue = configured[name]
            DBOS.register_queue(
                name,
                global_concurrency=queue.concurrency,
                worker_concurrency=queue.worker_concurrency,
                on_conflict=(
                    "never_update"
                    if queue.max_dynamic_concurrency is not None
                    else "update_if_latest_version"
                ),
            )
        log.info(
            "Task worker ready executor=%s queues=%s",
            settings.executor_id,
            ",".join(names),
        )
        stop.wait()
    finally:
        DBOS.destroy(destroy_registry=True, workflow_completion_timeout_sec=20)
        engine.dispose()
        for signum, handler in previous.items():
            signal.signal(signum, handler)
