"""Producer API. A business write and its task can share one transaction."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Self
from uuid import UUID, uuid4

from dbos import DBOSClient, WorkflowSerializationFormat
from pydantic import JsonValue
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from .config import TaskQueueSettings
from .registry import TaskRegistry
from .store import SCHEMA, TaskRequest

APPLICATION_NAME = "openbox-task-queue"
_STATUSES = {
    "ENQUEUED": "queued",
    "DELAYED": "queued",
    "PENDING": "running",
    "SUSPENDED": "waiting",
    "SUCCESS": "succeeded",
    "ERROR": "failed",
    "MAX_RECOVERY_ATTEMPTS_EXCEEDED": "failed",
    "CANCELLED": "cancelled",
}


class TaskNotFound(LookupError):
    pass


class TaskConflict(ValueError):
    pass


@dataclass(frozen=True)
class TaskStatus:
    task_id: UUID
    task_type: str
    queue: str
    business_id: str | None
    status: str
    created_at: datetime
    started_at: datetime | None
    result: JsonValue = None


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _validate_identifier(name: str, value: str, limit: int) -> None:
    if not value.strip() or len(value) > limit or "\x00" in value:
        raise ValueError(f"{name} must contain 1 to {limit} characters")


class TaskService:
    def __init__(self, settings: TaskQueueSettings, registry: TaskRegistry) -> None:
        self.registry = registry
        self._url = settings.postgres_url
        self._engine = settings.async_engine()
        self._client = DBOSClient(
            system_database_url=settings.dbos_url,
            dbos_system_schema=SCHEMA,
            application_name=APPLICATION_NAME,
            system_database_pool_size=settings.database_pool_size,
            lazy=True,
            retry_connection_errors=False,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self._engine.dispose()
        await asyncio.to_thread(self._client.destroy)

    async def queue_concurrency(
        self, name: str, *, limit: int | None = None
    ) -> int | None:
        """Read or update a live queue limit shared by all workers."""
        spec = self.registry.queue(name)
        if limit is not None:
            minimum = spec.worker_concurrency or 1
            maximum = spec.max_dynamic_concurrency
            if maximum is None:
                raise ValueError(f"Queue {name} has a fixed concurrency policy")
            if not minimum <= limit <= maximum:
                raise ValueError(
                    f"Queue {name} concurrency must be between {minimum} and {maximum}"
                )
        queue = await self._client.retrieve_queue_async(name)
        if queue is None:
            raise TaskNotFound(
                f"Queue {name} is not registered. Start a worker for it first."
            )
        if limit is not None:
            await queue.set_global_concurrency_async(limit)
        return await queue.get_global_concurrency_async()

    async def submit(
        self,
        task_type: str,
        payload: dict,
        *,
        workspace_id: str,
        idempotency_key: str,
        business_id: str | None = None,
    ) -> UUID:
        """Submit and commit a stand-alone task before returning its ID."""
        async with self._engine.begin() as conn:
            return await self.enqueue(
                conn,
                task_type,
                payload,
                workspace_id=workspace_id,
                idempotency_key=idempotency_key,
                business_id=business_id,
            )

    async def enqueue(
        self,
        conn: AsyncConnection,
        task_type: str,
        payload: dict,
        *,
        workspace_id: str,
        idempotency_key: str,
        business_id: str | None = None,
    ) -> UUID:
        """Enqueue in the caller's open transaction. Report success after it commits."""
        if not conn.in_transaction():
            raise ValueError("TaskService.enqueue requires an open transaction")
        url = conn.engine.url
        if (url.get_backend_name(), url.host, url.port or 5432, url.database) != (
            "postgresql",
            self._url.host,
            self._url.port or 5432,
            self._url.database,
        ):
            raise ValueError(
                "Enqueue must use a transaction in the configured task database"
            )
        _validate_identifier("workspace_id", workspace_id, 128)
        _validate_identifier("idempotency_key", idempotency_key, 256)
        if business_id is not None:
            _validate_identifier("business_id", business_id, 160)

        spec = self.registry.task(task_type)
        values = spec.payload_model.model_validate(payload).model_dump(mode="json")
        request = json.dumps(
            [business_id, values],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        request_hash = _hash(request)
        key_hash = _hash(idempotency_key)
        task_id = uuid4()
        identity = (
            TaskRequest.workspace_id,
            TaskRequest.task_type,
            TaskRequest.idempotency_key_hash,
        )

        await conn.execute(text("SET LOCAL synchronous_commit = on"))
        inserted = await conn.scalar(
            insert(TaskRequest)
            .values(
                id=task_id,
                workspace_id=workspace_id,
                task_type=task_type,
                queue=spec.queue,
                business_id=business_id,
                idempotency_key_hash=key_hash,
                request_hash=request_hash,
            )
            .on_conflict_do_nothing(index_elements=identity)
            .returning(TaskRequest.id)
        )
        if inserted is None:
            existing = (
                await conn.execute(
                    select(TaskRequest.id, TaskRequest.request_hash).where(
                        TaskRequest.workspace_id == workspace_id,
                        TaskRequest.task_type == task_type,
                        TaskRequest.idempotency_key_hash == key_hash,
                    )
                )
            ).one()
            if existing.request_hash != request_hash:
                raise TaskConflict(
                    "Idempotency key already refers to a different request"
                )
            return existing.id

        await conn.run_sync(
            lambda transaction: self._client.enqueue_in_transaction(
                transaction,
                {
                    "queue_name": spec.queue,
                    "workflow_name": spec.name,
                    "workflow_id": str(task_id),
                    "serialization_type": WorkflowSerializationFormat.PORTABLE,
                },
                str(task_id),
                values,
            )
        )
        return task_id

    async def status(self, task_id: UUID, *, workspace_id: str) -> TaskStatus:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(TaskRequest).where(
                        TaskRequest.id == task_id,
                        TaskRequest.workspace_id == workspace_id,
                    )
                )
            ).one_or_none()
        if row is None:
            raise TaskNotFound("Task not found")

        result = None
        if row.cancelled_at is not None:
            status = "cancelled"
        else:
            handle = await self._client.retrieve_workflow_async(str(task_id))
            workflow = await handle.get_status()
            status = _STATUSES[workflow.status]
            if status == "succeeded":
                result = workflow.output
        return TaskStatus(
            task_id,
            row.task_type,
            row.queue,
            row.business_id,
            status,
            row.created_at,
            row.started_at,
            result,
        )

    async def cancel(self, task_id: UUID, *, workspace_id: str) -> None:
        """Cancel until the handler starts. The worker checks this same row before acting."""
        async with self._engine.begin() as conn:
            match = (
                TaskRequest.id == task_id,
                TaskRequest.workspace_id == workspace_id,
            )
            row = (
                await conn.execute(
                    select(
                        TaskRequest.task_type,
                        TaskRequest.started_at,
                        TaskRequest.cancelled_at,
                    )
                    .where(*match)
                    .with_for_update()
                )
            ).one_or_none()
            if row is None:
                raise TaskNotFound("Task not found")
            if not self.registry.task(row.task_type).cancel_from_queue:
                raise TaskConflict("Cancel this task through its business entry point")
            if row.started_at is not None:
                raise TaskConflict("The task handler has already started")
            if row.cancelled_at is None:
                await conn.execute(
                    update(TaskRequest).where(*match).values(cancelled_at=func.now())
                )
