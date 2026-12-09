"""Delegated work stops with its run: subagents and in-run cron callbacks.

Revocation comes from another worker (the database only), so the lease checks
and the parent's heartbeat must notice without an in-process signal.
"""
import asyncio
import time
from uuid import uuid4

import pytest
from sqlalchemy import select

import db.base as database
from db.models.cron import CronRun
from db.models.message import Message
from db.models.part import Part
from db.models.question import SessionExecution
from db.models.session import Session
from models.message import ToolPartData, ToolStatus
from agent.run_fence import is_revoked
from question import runtime
from tests.support import runs
from tests.unit.test_durable_questions import read, state  # noqa: F401
from tests.unit.test_run_fencing_api import (  # noqa: F401
    acting_as,
    add_session,
    emitted,
    facts,
    loop_harness,
    recording,
    statements,
    supersede_elsewhere,
)
from tool.framework.tool import ToolContext


def endless_provider(monkeypatch, processor) -> asyncio.Event:
    """A provider that starts streaming and never answers; only an abort ends it."""
    started = asyncio.Event()

    async def stream(**kwargs):
        started.set()
        await asyncio.Event().wait()
        yield {}
    monkeypatch.setattr(processor, "stream_llm", stream)
    return started


@pytest.mark.parametrize("partner", [True, False])
async def test_child_delivery_and_provider_follow_the_parent_route(state, loop_harness, monkeypatch, partner):
    from agent import driver
    from agent.subagent_authority import compose_subagent_authority
    from billing.partner import context_for_session, is_partner_session
    from core.config import OpenBoxConfig, PRODUCT_CHAT_MODEL
    from permission.permission import Rule
    from session.session import create_assistant_message, create_user_message, save_part
    from tests.unit.test_delivery_watermark import Oss
    from tool.builtin import task
    from video.tools import production as vp
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    legacy_model = "openai/gpt-5.6-luna"
    config = OpenBoxConfig(model=legacy_model, models=[{"id": legacy_model}, {"id": PRODUCT_CHAT_MODEL}],
                           provider={"openai": {"api_key": "fixture", "base_url": "https://provider.invalid/v1",
                               "subagent_capabilities": ["model", "reasoning", "tool_filter"],
                               "subagent_reasoning_variants": ["high"]}})
    monkeypatch.setattr("core.config.get_config", lambda: config)
    oss = Oss()
    monkeypatch.setattr("core.oss.get_oss", lambda: oss)
    monkeypatch.setenv("BILLING_MODE", "shadow")
    async with database.get_db_session() as db:
        source = await db.get(Session, "s1")
        source.model = legacy_model
        if partner:
            source.api_key_id = "partner-fixture"
    await add_session("ordinary-fork", parent_id="s1")
    async with database.get_db_session() as db:
        assert not await is_partner_session(db, "ordinary-fork")

    requests = []

    async def provider(**kwargs):
        requests.append((kwargs["model_id"], kwargs["variant"]))
        yield {"type": "text_delta", "text": "Completed the child task."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 10, "output": 2}}

    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)
    prompt = await create_user_message("s1", "Delegate the work", user_id="u1")
    lease = await driver.reserve_run("s1", "u1", trigger_message_id=prompt.id)
    parent = await runtime.start_run("s1", "u1", driver_lease=lease)
    token = driver.bind_current_lease(lease)
    try:
        with acting_as(parent):
            assistant = await create_assistant_message("s1", prompt.id, user_id="u1")
            card = ToolPartData(tool="task", status=ToolStatus.RUNNING, input={}, call_id="delegate",
                                session_id="s1", message_id=assistant.id)
            await save_part(card, is_new=True, user_id="u1")
            ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1", message_id=assistant.id,
                              part_id=card.id, run_id=lease.run_id, run_generation=lease.generation)
            ctx._subagent_authority_snapshot = compose_subagent_authority(
                tool_ids=("task",), permission_rules=[Rule(permission="*", pattern="*", action="allow")], guard_rules=(),
            ).to_json()
            result = await task.execute(task.TaskArgs(description="Delegate", prompt="Produce a video", reasoning="high"), ctx)
            child_id = result.metadata["child_session_id"]
    finally:
        driver.reset_current_lease(token)
        await lease.release()
    expected = (legacy_model, "high") if partner else (PRODUCT_CHAT_MODEL, "medium")
    assert requests == [expected]
    assert await context_for_session(child_id) is None

    async def transfer(_url, store, key, _limit, **_route):
        return await store.upload(key, "video/mp4", b"original")

    async def publish(store, link, _limit):
        return await store.upload(link["preview_key"], "video/mp4", b"watermarked")

    publisher = AsyncMock(side_effect=publish)
    monkeypatch.setattr("video.jobs.copy_provider_video_to_oss", transfer)
    monkeypatch.setattr("assets.watermark.publish_video", publisher)
    child_ctx = ToolContext(session_id=child_id, user_id="u1", workspace_id="w1", message_id="video")
    job, _, _ = await vp._create_pending_job(ctx=child_ctx, kind="segment", idempotency_key=uuid4().hex,
                                            model="wan3.0-video", prompt=None, request_data={"duration": 5, "resolution": "720p"},
                                            filename="test.mp4", request_hash=uuid4().hex)
    await vp._update_job(job.id, status="queued")
    completed = await vp._finalize_segment(job, {"video_url": "https://fixture.invalid/render.mp4"}, child_ctx,
                                           SimpleNamespace(max_provider_output_bytes=4096))
    asset = await vp._job_asset(completed)
    assert completed.status == "completed" and asset.status == "ready"
    assert bool(asset.watermark) is not partner
    assert oss.objects[asset.oss_key] == (b"original" if partner else b"watermarked")
    assert publisher.await_count == (0 if partner else 1)


async def test_parent_revoked_by_another_worker_stops_its_subagent_within_the_bound(
        state, loop_harness, monkeypatch):
    from core.config import get_config, ModelConfig, PRODUCT_CHAT_MODEL, ProviderConfig
    config = get_config().model_copy(deep=True)
    # Every Task child runs on the product chat model; the deployment offers it.
    config.model = PRODUCT_CHAT_MODEL
    config.models = [ModelConfig(id=PRODUCT_CHAT_MODEL)]
    config.provider["openai"] = ProviderConfig(api_key="test-key", base_url="https://provider.invalid/v1")
    monkeypatch.setattr("core.config.get_config", lambda: config)
    from session.session import create_assistant_message, create_user_message, save_part, update_part_data
    from tool.builtin import task
    # The parent's lease monitor renews, and so notices that its turn moved, five times a second.
    monkeypatch.setattr("agent.driver.HEARTBEAT_SECONDS", 0.2)
    child_streaming = endless_provider(monkeypatch, loop_harness.processor)
    prompt = await create_user_message("s1", "Delegate the research", user_id="u1")
    from agent import driver
    from agent.subagent_authority import compose_subagent_authority
    from permission.permission import Rule
    lease = await driver.reserve_run("s1", "u1", trigger_message_id=prompt.id)
    parent = await runtime.start_run("s1", "u1", driver_lease=lease)
    lease_token = driver.bind_current_lease(lease)
    parent_abort = lease.abort
    with acting_as(parent):
        assistant = await create_assistant_message("s1", prompt.id, user_id="u1")
        card = ToolPartData(tool="task", status=ToolStatus.RUNNING, input={}, call_id="delegate",
                            session_id="s1", message_id=assistant.id)
        await save_part(card, is_new=True, user_id="u1")
        ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1", message_id=assistant.id,
                          part_id=card.id, abort=parent_abort, run_id=lease.run_id,
                          run_generation=lease.generation)
        ctx._subagent_authority_snapshot = compose_subagent_authority(
            tool_ids=("task",), permission_rules=[Rule(permission="*", pattern="*", action="allow")],
            guard_rules=(),
        ).to_json()
        delegation = asyncio.create_task(task.execute(
            task.TaskArgs(description="Research", prompt="Look it up", subagent_type="explore"), ctx))
    try:
        waiter = asyncio.create_task(child_streaming.wait())
        done, _ = await asyncio.wait({waiter, delegation}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if delegation in done:
            await delegation
        assert waiter in done, "child provider did not start"
        child_id = (await read(Part, card.id)).data["metadata"]["child_session_id"]
        assert (await read(SessionExecution, child_id)).run_id is not None
        await supersede_elsewhere("s1")
        revoked_at = time.monotonic()
        await asyncio.wait_for(asyncio.shield(delegation), timeout=15)
        # Bound: one renewal of the parent's lease plus the child's unwinding.
        assert time.monotonic() - revoked_at < 5
        # Read before the release below, which clears the run's abort signal.
        assert parent_abort.is_set() and is_revoked(parent.run_id)
    finally:
        delegation.cancel()
        await asyncio.gather(delegation, return_exceptions=True)
        driver.reset_current_lease(lease_token)
        await lease.release()
    assert (await read(SessionExecution, child_id)).run_id is None

    # The superseded parent can no longer write its own tool card.
    late = {**(await read(Part, card.id)).data, "title": "late child pointer"}
    with acting_as(parent), pytest.raises(runtime.RunRevoked):
        await update_part_data(card.id, late, user_id="u1")
    assert (await read(Part, card.id)).data.get("title") != "late child pointer"


async def test_parent_superseded_elsewhere_spawns_no_subagent(state, monkeypatch):
    from tool.builtin import task
    spawned = []

    async def run_child(ctx, child_id):
        spawned.append(child_id)
    monkeypatch.setattr(task, "_run_child", run_child)
    parent = await runs.start_run("s1", "u1")
    await supersede_elsewhere("s1")
    ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1")
    with acting_as(parent), pytest.raises(runtime.RunRevoked):
        await task.execute(task.TaskArgs(description="Research", prompt="Look it up",
                                         subagent_type="explore"), ctx)
    assert spawned == []


async def test_cron_timeout_interrupts_the_run_and_releases_its_lease(
        state, recording, loop_harness, emitted, monkeypatch):
    from session.session import create_user_message
    streaming = endless_provider(monkeypatch, loop_harness.processor)
    await add_session("cron-run", kind="cron", parent_id="s1")
    await create_user_message("cron-run", "Scheduled task: check the dashboard", synthetic=True, user_id="u1")
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(loop_harness.loop.run_loop("cron-run", user_id="u1"), timeout=1.5)
    assert streaming.is_set()
    execution = await read(SessionExecution, "cron-run")
    assert execution.run_id is None and execution.lease_until is None
    if recording:
        terminal = [fact["data"] for fact in facts(emitted, "run.finished", "run.interrupted")
                    if fact.get("source_session_id") == "cron-run"]
        assert [(data["status"], data["reason"]) for data in terminal] == [("cancelled", "interrupted")]


async def _cron_result(summary: str) -> str:
    run_id = uuid4().hex
    async with database.get_db_session() as db:
        db.add(CronRun(id=run_id, job_id=uuid4().hex, user_id="u1", session_id="s1", status="ok",
                       task_prompt="Check the dashboard", summary_text=summary, injected=False,
                       started_at=runtime.now()))
    return run_id


async def _injected_rows(run_id: str) -> list:
    """The injected user message, its reply and their parts."""
    async with database.get_db_session() as db:
        user = await db.scalar(select(Message).where(Message.client_message_id == f"cron:{run_id}"))
        if user is None:
            return []
        replies = (await db.scalars(select(Message).where(Message.parent_id == user.id))).all()
        message_ids = [user.id, *(reply.id for reply in replies)]
        parts = (await db.scalars(select(Part).where(Part.message_id.in_(message_ids)))).all()
    return [user, *replies, *parts]


async def test_revoked_run_flush_consumes_no_cron_result(state, recording):
    from cron.injector import flush_pending_cron_results
    run_id = await _cron_result("The dashboard is green")
    ticket = await runs.start_run("s1", "u1")
    await supersede_elsewhere("s1")
    with acting_as(ticket):
        with pytest.raises(runtime.RunRevoked):
            await runtime.assert_current("flush")
        with pytest.raises(runtime.RunRevoked):
            await flush_pending_cron_results("s1", "u1")
    assert not (await read(CronRun, run_id)).injected
    assert await _injected_rows(run_id) == []


async def test_cron_injection_commits_messages_and_consumption_together_with_recording_off(state, monkeypatch):
    import session.session as sessions
    from cron import injector
    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "false")
    run_id = await _cron_result("The dashboard is green")
    job = {"id": "job", "session_id": "s1", "user_id": "u1", "name": "Dashboard", "task_prompt": "Check it"}
    real = sessions.record_projection_in_tx
    projections = []

    async def failing_midway(db, session_id, user_id, event_type, data, **kwargs):
        projections.append(event_type)
        if len(projections) == 3:
            raise RuntimeError("injected failure after the first message")
        return await real(db, session_id, user_id, event_type, data, **kwargs)
    monkeypatch.setattr(sessions, "record_projection_in_tx", failing_midway)
    assert await injector.try_inject_result(run_id, job, "The dashboard is green") is False
    assert await _injected_rows(run_id) == []
    assert not (await read(CronRun, run_id)).injected

    monkeypatch.setattr(sessions, "record_projection_in_tx", real)
    assert await injector.try_inject_result(run_id, job, "The dashboard is green") is True
    assert len(await _injected_rows(run_id)) == 4
    assert (await read(CronRun, run_id)).injected
    # A repeated delivery consumes nothing twice.
    assert await injector.try_inject_result(run_id, job, "The dashboard is green") is True
    assert len(await _injected_rows(run_id)) == 4


async def test_an_in_run_cron_flush_locks_the_session_once(state, statements, monkeypatch):
    """The injection's transaction holds the owned Session row; the flushing run's fence reuses that lock."""
    import re
    from agent.driver import bind_current_lease, reset_current_lease
    from cron import injector
    run_id = await _cron_result("The dashboard is green")
    ticket = await runs.start_run("s1", "u1")
    commit, seen = injector._commit_injection, []

    async def observed(*args, **kwargs):
        statements.clear()
        try:
            return await commit(*args, **kwargs)
        finally:
            seen.extend(statements)
    monkeypatch.setattr(injector, "_commit_injection", observed)
    lease = bind_current_lease(runs.lease_of(ticket))
    try:
        with acting_as(ticket):
            assert await injector.flush_pending_cron_results("s1", "u1") == 1
    finally:
        reset_current_lease(lease)
    assert (await read(CronRun, run_id)).injected
    session_reads = [s for s in seen if re.match(r"\s*SELECT\b.*\bFROM sessions\b", s, re.S)]
    assert len(session_reads) == 1, session_reads
    # The run's own fence still holds its Driver row through the commit.
    assert len([s for s in seen if "agent_driver_states" in s]) >= 1
