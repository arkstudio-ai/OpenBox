"""Business task registration, independent of the worker and its storage."""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib import import_module
from uuid import UUID

from pydantic import BaseModel, JsonValue

_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,95}")


@dataclass(frozen=True)
class TaskContext:
    task_id: UUID
    workspace_id: str
    business_id: str | None


@dataclass(frozen=True)
class QueueSpec:
    name: str
    concurrency: int
    worker_concurrency: int | None = None
    max_dynamic_concurrency: int | None = None


@dataclass(frozen=True)
class TaskSpec[Payload: BaseModel]:
    name: str
    queue: str
    payload_model: type[Payload]
    handler: Callable[[TaskContext, Payload], Awaitable[JsonValue]]
    cancel_from_queue: bool = True


class TaskRegistry:
    def __init__(self) -> None:
        self._queues: dict[str, QueueSpec] = {}
        self._tasks: dict[str, TaskSpec] = {}

    @property
    def queues(self) -> tuple[QueueSpec, ...]:
        return tuple(self._queues.values())

    @property
    def tasks(self) -> tuple[TaskSpec, ...]:
        return tuple(self._tasks.values())

    def add_queue(self, spec: QueueSpec) -> None:
        if not _NAME.fullmatch(spec.name) or spec.name in self._queues:
            raise ValueError(f"Invalid or duplicate queue name: {spec.name}")
        if spec.concurrency < 1 or (
            spec.worker_concurrency is not None
            and not 1 <= spec.worker_concurrency <= spec.concurrency
        ):
            raise ValueError(f"Invalid concurrency for queue: {spec.name}")
        if (
            spec.max_dynamic_concurrency is not None
            and spec.concurrency > spec.max_dynamic_concurrency
        ):
            raise ValueError(
                f"Default concurrency exceeds the maximum for queue: {spec.name}"
            )
        self._queues[spec.name] = spec

    def add_task(self, spec: TaskSpec) -> None:
        if not _NAME.fullmatch(spec.name) or spec.name in self._tasks:
            raise ValueError(f"Invalid or duplicate task name: {spec.name}")
        if spec.queue not in self._queues:
            raise ValueError(f"Unknown queue: {spec.queue}")
        self._tasks[spec.name] = spec

    def task(self, name: str) -> TaskSpec:
        if name not in self._tasks:
            raise ValueError(f"Unknown task type: {name}")
        return self._tasks[name]

    def queue(self, name: str) -> QueueSpec:
        if name not in self._queues:
            raise ValueError(f"Unknown queue: {name}")
        return self._queues[name]


def load_registry(modules: tuple[str, ...]) -> TaskRegistry:
    registry = TaskRegistry()
    for module in modules:
        import_module(module).register(registry)
    if not registry.tasks:
        raise ValueError("Configure at least one task in OPENBOX_TASK_MODULES")
    return registry
