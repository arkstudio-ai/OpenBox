"""Synthetic tasks for the local Docker profile."""

import asyncio
import logging
import time
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .registry import QueueSpec, TaskContext, TaskRegistry, TaskSpec
from .worker import step

log = logging.getLogger(__name__)


class WorkPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str = Field(min_length=1, max_length=100)
    seconds: float = Field(default=1, ge=0, le=60)


class EchoPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(max_length=100)


@step(name="demo.capture")
async def capture(task_id: str) -> str:
    log.info("Demo checkpoint task=%s", task_id)
    return str(uuid4())


@step(name="demo.wait")
async def wait(task_id: str, seconds: float) -> dict:
    log.info("Demo work started task=%s", task_id)
    started_at = time.time()
    await asyncio.sleep(seconds)
    return {"started_at": started_at, "finished_at": time.time()}


async def work(ctx: TaskContext, payload: WorkPayload) -> dict:
    checkpoint = await capture(str(ctx.task_id))
    timing = await wait(str(ctx.task_id), payload.seconds)
    return {"label": payload.label, "checkpoint": checkpoint, **timing}


async def echo(_ctx: TaskContext, payload: EchoPayload) -> dict:
    return {"message": payload.message}


def register(registry: TaskRegistry) -> None:
    registry.add_queue(QueueSpec("demo-work", concurrency=15, worker_concurrency=10))
    registry.add_queue(QueueSpec("demo-echo", concurrency=2))
    registry.add_task(TaskSpec("demo.work.v1", "demo-work", WorkPayload, work))
    registry.add_task(TaskSpec("demo.echo.v1", "demo-echo", EchoPayload, echo))
