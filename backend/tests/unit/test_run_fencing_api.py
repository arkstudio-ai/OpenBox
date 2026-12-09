"""Run fencing is enforced by the execution runtime, whether recording is on or off.

These tests drive question.runtime against the migration-backed durable
question schema, so OBX_QUESTION_TEST_DATABASE_URL runs the same statements on
PostgreSQL. The fixtures and helpers here are shared by the other
test_run_fencing modules.
"""
import asyncio
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import orjson
import pytest
from sqlalchemy import event, select, update

import db.base as database
from db.models.agent_driver import AgentDriverState
from db.models.question import SessionExecution
from db.models.session import Session
from agent.run_fence import is_revoked
from question import runtime
from tests.support import runs
from session import status
from tests.unit.test_durable_questions import read, state  # noqa: F401
from trajectory.types import TrajectoryError


@pytest.fixture(params=[False, True], ids=["recording-off", "recording-on"])
def recording(request, monkeypatch):
    """Fencing must not depend on recording; recording on hands facts to the spool emitter."""
    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "true" if request.param else "false")
    monkeypatch.delenv("TRAJECTORY_RECORD_USER_IDS", raising=False)
    return request.param


@pytest.fixture
def statements(state):
    """SQL statements sent while the test runs (transaction control excluded)."""
    seen = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)
    engine = database._engine.sync_engine
    event.listen(engine, "before_cursor_execute", listener)
    yield seen
    event.remove(engine, "before_cursor_execute", listener)


@pytest.fixture
def loop_harness(state, monkeypatch):
    """The real agent loop with a scripted provider and no sandbox."""
    from agent import loop, processor
    from agent.agent import AgentDef
    from agent.tools.resolution import ResolvedStepTools
    from core.config import get_config
    config = get_config().model_copy(deep=True)
    config.tool_exposure.mode = "legacy_eager"
    config.model = "openai/gpt-4o"
    config.models = []
    config.permission = {"*": "allow"}
    config.jwt_secret = ""
    monkeypatch.setattr("core.config.get_config", lambda: config)
    harness = SimpleNamespace(loop=loop, processor=processor, tools={})

    async def no_sandbox(*args, **kwargs):
        return None

    async def system(*args, **kwargs):
        return ["Test conversation"]

    async def tools(*args, **kwargs):
        return ResolvedStepTools(tools=dict(harness.tools), catalogue_availability="available")
    monkeypatch.setattr("sandbox.sandbox_manager.get_client", no_sandbox)
    monkeypatch.setattr("sandbox.entitlement.subscription_sandbox_enabled", lambda: False)
    monkeypatch.setattr(loop, "_build_system_prompt", system)
    monkeypatch.setattr(loop, "resolve_step_tools", tools)
    monkeypatch.setattr(loop, "get_agent", lambda _name: AgentDef(name="build", description="test"))
    return harness


@contextmanager
def acting_as(ticket):
    """Bind a run the way run_loop binds it for everything the run awaits."""
    token = runtime.current_run.set(ticket)
    try:
        yield ticket
    finally:
        runtime.current_run.reset(token)


async def supersede_elsewhere(session_id: str = "s1") -> None:
    """Another worker accepted new input: the row moves on and this process is not told."""
    async with database.get_db_session() as db:
        await db.execute(update(SessionExecution).where(SessionExecution.session_id == session_id).values(
            generation=SessionExecution.generation + 1, run_id=None, lease_until=None))


async def expire_lease(session_id: str = "s1") -> None:
    await runs.expire_lease(session_id)


async def add_session(session_id: str, *, user_id: str = "u1", **fields) -> None:
    async with database.get_db_session() as db:
        db.add(Session(id=session_id, user_id=user_id, workspace_id="w1", project_id="p1", title=session_id,
                       agent="build", status="idle", created_at=runtime.now(), updated_at=runtime.now(),
                       **fields))


@pytest.fixture
def emitted(monkeypatch) -> list[dict]:
    """Every event the spool emitter accepts, decoded, in order: the facts recording writes.

    A fact bound to a transaction reaches the emitter only when that transaction
    commits; the trajectory worker keeps the first copy of a repeated event id.
    """
    from trajectory.emitter import EVENT, Emitter
    events = []
    emit_bytes, enqueue_encoded = Emitter.emit_bytes, Emitter.enqueue_encoded

    def emitted_now(self, event_json, **routing):
        events.append(orjson.loads(event_json))
        return emit_bytes(self, event_json, **routing)

    def emitted_after_commit(self, kind, payload, routing):
        if kind == EVENT:
            events.append(orjson.loads(payload))
        return enqueue_encoded(self, kind, payload, routing)
    monkeypatch.setattr(Emitter, "emit_bytes", emitted_now)
    monkeypatch.setattr(Emitter, "enqueue_encoded", emitted_after_commit)
    return events


def facts(events: list[dict], *types: str) -> list[dict]:
    return [fact for fact in events if fact["type"] in types]


def published(events: list, kind: str) -> list:
    return [data for published_kind, data in events if published_kind == kind]


def test_run_revoked_is_not_an_ordinary_error_and_revokes_its_run():
    ticket = runtime.RunTicket("s1", "u1", 0, uuid4().hex)
    error = runtime.RunRevoked(ticket, "superseded", "write")
    # Plain `except ValueError` handlers (question APIs, agent switches) must not swallow it.
    assert not isinstance(error, (ValueError, TrajectoryError))
    assert (error.ticket, error.reason, error.boundary) == (ticket, "superseded", "write")
    # A handler that swallows it still leaves the run revoked for its next boundary.
    assert is_revoked(ticket.run_id)


def test_write_rule_outlives_the_run_while_the_start_rule_needs_the_live_lease():
    from agent.driver import DriverHold
    ticket = runtime.RunTicket("s1", "u1", 3, "run")
    live = DriverHold("run", 7, "running", 3, "prompt", False, True)
    replaced = DriverHold("other", 8, "running", 3, "prompt", False, True)
    expired = DriverHold("run", 7, "running", 3, "prompt", False, False)
    maintenance = DriverHold("repair", 9, "finalizing", None, None, False, True)
    # (session generation, the session's Driver hold): live, finished, replaced,
    # superseded, expired, and under a maintenance generation.
    cases = ((3, live), (3, None), (3, replaced), (4, None), (3, expired), (3, maintenance))
    assert [runtime.write_verdict(turn, hold and hold.serving_run_id, ticket) for turn, hold in cases] == [
        None, None, "replaced", "superseded", None, None]
    assert [runtime.start_verdict(turn, hold, ticket) for turn, hold in cases] == [
        None, "lease_lost", "replaced", "superseded", "lease_lost", "lease_lost"]
    assert runtime.write_verdict(None, None, ticket) == runtime.start_verdict(None, None, ticket) == "deleted"


async def test_lease_check_is_one_statement_and_classifies_refusals(state, statements):
    ticket = await runs.start_run("s1", "u1")
    statements.clear()
    with acting_as(ticket):
        await runtime.assert_current("tool", progress=True)
        # The adapter's own request check reuses the loop's check just before it.
        await runtime.assert_current("request")
    assert len(statements) == 1 and statements[0].lstrip().upper().startswith("UPDATE")
    assert (await read(AgentDriverState, "s1")).run_progress

    await expire_lease()
    with acting_as(ticket), pytest.raises(runtime.RunRevoked) as refused:
        await runtime.assert_current("step")
    assert (refused.value.reason, refused.value.boundary) == ("lease_lost", "step")
    statements.clear()
    with acting_as(ticket), pytest.raises(runtime.RunRevoked):
        await runtime.assert_current("tool", progress=True)
    assert statements == []  # An in-process revocation is refused for free.

    await runs.recover_expired()
    second = await runs.start_run("s1", "u1")
    await supersede_elsewhere()
    with acting_as(second), pytest.raises(runtime.RunRevoked) as refused:
        await runtime.assert_current("spawn")
    assert refused.value.reason == "superseded"
    # The database's start rule alone refuses it too (a context without the run's lease).
    with pytest.raises(runtime.RunRevoked) as refused:
        await runtime.check_start(second, "tool")
    assert refused.value.reason == "superseded"


async def taken_over(monkeypatch):
    """A run whose process stalled past its lease while another process recovered the session.

    Returns the stalled run's lease and ticket, and the recovering process's lease.
    """
    from agent import driver
    monkeypatch.setattr("agent.driver.ABORT_POLL_SECONDS", 3600.0)  # Count the boundaries' statements only.
    old = await driver.reserve_run("s1", "u1")
    ticket = await runtime.start_run("s1", "u1", driver_lease=old)
    await asyncio.sleep(0.05)  # The monitor's first poll.
    async with database.get_db_session() as db:
        await db.execute(update(AgentDriverState).where(AgentDriverState.session_id == "s1").values(
            lease_expires_at=runtime.now() - timedelta(seconds=1)))
    [record] = await driver.recover_expired_driver_records()
    monkeypatch.setattr(driver, "WORKER_ID", "another-process")
    new = await driver.reserve_recovered_run(record, initial_phase="finalizing")
    await asyncio.sleep(0.05)  # Its monitor's first poll.
    return old, ticket, new


@pytest.mark.parametrize("boundary", ["model request", "tool dispatch"])
async def test_a_takeover_refuses_the_old_runs_request_and_dispatch_in_one_statement_each(
        state, statements, monkeypatch, boundary):
    """验收「两个后端争同一会话」: the stalled run's next side effect is refused by the statement that checks it."""
    from agent import loop
    from agent.context.budget import RequestPrefix
    from agent.run_fence import LeaseLostError
    from tool.framework.tool import ToolContext
    old, ticket, new = await taken_over(monkeypatch)
    ctx = ToolContext(session_id="s1", user_id="u1", _assert_current=old.assert_current,
                      _assert_all_current=old.assert_tool_current)
    try:
        with acting_as(ticket):
            statements.clear()
            with pytest.raises(LeaseLostError):
                if boundary == "model request":
                    request = loop._StepRequest()
                    request.contributions, request.system, request.single_candidate = (), [], False
                    scope = loop.KindStep(session=None, session_id="s1", user_id="u1", run_id=old.run_id,
                                          generation=old.generation)
                    await loop._prepare_provider_attempt(
                        request, loop._ProviderStep(), ctx, scope=scope, model_id="test/model",
                        assert_current=old.assert_current, message_id="assistant", turn_id="user", step=1,
                        prefix=RequestPrefix(), budget=None, pressure=None, view=None, admit=None,
                        project=None, request_context=None)
                else:
                    await ctx.assert_run_current(progress=True)
            assert len(statements) == 1
            # The refused run marked nothing on the row the other process now holds.
            driver = await read(AgentDriverState, "s1")
            assert (driver.run_id, driver.owner_id, driver.run_progress) == (new.run_id, "another-process", False)
            assert old.abort.is_set()
    finally:
        await new.release(session_status="idle")
        await old.release()


async def test_a_sandbox_request_after_the_lease_moved_makes_one_check_and_a_stop_still_goes(
        state, statements, monkeypatch):
    """验收「租约转移后的沙箱写入」: the request is refused before it is sent; stopping a command is cleanup."""
    from unittest.mock import AsyncMock
    import httpx
    from agent.driver import bind_current_lease, reset_current_lease
    from agent.run_fence import LeaseLostError
    from sandbox.client import SandboxClient
    old, ticket, new = await taken_over(monkeypatch)
    # What the run fence is checked before: the tenant and resource checks of every request.
    shared, resource = AsyncMock(), AsyncMock()
    monkeypatch.setattr("sandbox.privacy.require_shared_runtime", shared)
    monkeypatch.setattr("sandbox.resource_operation.authorize_request", resource)
    client = SandboxClient("127.0.0.1", 9, "key")
    token = bind_current_lease(old)
    try:
        with acting_as(ticket):
            statements.clear()
            with pytest.raises(LeaseLostError):
                await client._authorize_request(httpx.Request("POST", "http://sandbox/execute"))
            assert len(statements) == 1
            assert not resource.await_count
            await client._authorize_request(httpx.Request("POST", "http://sandbox/kill"))
            assert len(statements) == 1 and resource.await_count == 1
    finally:
        reset_current_lease(token)
        await new.release(session_status="idle")
        await old.release()


async def test_driver_poll_observes_committed_abort_without_writing(state, statements):
    from agent.driver import reserve_run
    from db.models.agent_driver import AgentDriverState

    lease = await reserve_run("s1", "u1")
    await lease.stop_monitor()  # This test drives each polling tick itself.
    engine = database.get_engine().sync_engine
    commits = []

    def count_commit(_conn):
        commits.append(True)

    event.listen(engine, "commit", count_commit)
    try:
        statements.clear()
        for _ in range(2):
            assert not await lease.abort_was_requested(observe_hold=False)
        assert len(statements) == 2 and all(sql.startswith("SELECT") for sql in statements)
        if engine.dialect.name == "postgresql":
            assert not commits
    finally:
        event.remove(engine, "commit", count_commit)

    request_abort = update(AgentDriverState).where(AgentDriverState.session_id == "s1").values(
        abort_requested_at=runtime.now())
    try:
        # An observation must not change transaction isolation for the next borrower.
        with pytest.raises(RuntimeError, match="roll back abort"):
            async with database.get_db_session() as db:
                await db.execute(request_abort)
                raise RuntimeError("roll back abort")
        assert not await lease.abort_was_requested(observe_hold=False)
        async with database.get_db_session() as db:
            await db.execute(request_abort)
        assert await lease.abort_was_requested(observe_hold=False)
    finally:
        await lease.release(session_status="idle")


async def test_transaction_applies_the_write_rule_to_the_bound_session_only(state):
    from session.session import create_user_message
    ticket = await runs.start_run("s1", "u1")
    with acting_as(ticket):
        async with runtime.transaction("s1", "u1") as (_, session, _):
            session.title = "written while owned"
    await create_user_message("s1", "Replacement", user_id="u1")
    with acting_as(ticket):
        with pytest.raises(runtime.RunRevoked) as refused:
            async with runtime.transaction("s1", "u1") as (_, session, _):
                session.title = "late write"
        assert (refused.value.reason, refused.value.boundary) == ("superseded", "write")
        # Another session is not fenced by this run's ticket.
        async with runtime.transaction("s2", "u2") as (_, other, _):
            other.title = "unrelated write"
    assert (await read(Session, "s1")).title == "written while owned"
    assert (await read(Session, "s2")).title == "unrelated write"


async def test_auxiliary_ticket_may_outlive_its_run_but_never_its_turn(state):
    from session.session import create_user_message
    ticket = await runs.start_run("s1", "u1")
    await runs.finish_run(ticket, completed=True)

    async def identities():
        await runtime.assert_current("request")
        return runtime.current_run.get(), runtime.auxiliary_run.get()
    with acting_as(ticket):
        run, auxiliary = await runtime.run_auxiliary(ticket, "title", identities())
        assert runtime.current_run.get() == ticket
    assert run is None and (auxiliary.run_id, auxiliary.purpose) == (ticket.run_id, "title")
    # A later run of the same turn does not end the auxiliary work.
    later = await runs.start_run("s1", "u1")
    await runtime.run_auxiliary(ticket, "suggestions", runtime.assert_current("request"))
    await runs.finish_run(later)

    await create_user_message("s1", "A new turn", user_id="u1")
    with pytest.raises(runtime.RunRevoked) as refused:
        await runtime.run_auxiliary(ticket, "title", runtime.assert_current("request"))
    assert refused.value.reason == "superseded"


async def test_session_fields_are_fenced_but_token_counters_are_not(state):
    from models.message import TokenUsage
    from session.session import update_session, update_session_tokens
    ticket = await runs.start_run("s1", "u1")
    with acting_as(ticket):
        await update_session("s1", user_id="u1", agent="plan")
    await supersede_elsewhere()
    with acting_as(ticket):
        with pytest.raises(runtime.RunRevoked):
            await update_session("s1", user_id="u1", agent="explore")
        # Consumption that already happened is still counted.
        await update_session_tokens("s1", TokenUsage(input=5, output=2, total=7), user_id="u1")
    saved = await read(Session, "s1")
    assert saved.agent == "plan" and saved.token_usage["total"] == 7


async def test_session_cache_breakdown_requires_receipts_for_every_step(state):
    from models.message import TokenUsage
    from session.session import update_session_tokens
    async def add(read_tokens):
        await update_session_tokens("s1", TokenUsage(input=100, total=100, cache=read_tokens or 0,
                                    cache_read=read_tokens), user_id="u1")
        return (await read(Session, "s1")).token_usage

    assert (await add(0))["cache_read"] == 0
    assert (await add(40))["cache_read"] == 40
    assert "cache_read" not in await add(None)
    partial = await add(10)
    assert partial["cache"] == 50 and "cache_read" not in partial


async def test_revoke_signals_only_that_run_and_arms_nothing_for_later_runs(state):
    first_run, second_run = uuid4().hex, uuid4().hex
    first = status.register_run("s1", first_run)
    runtime.revoke(first_run, "superseded")
    assert first.is_set()
    status.clear_abort("s1", first)

    second = status.register_run("s1", second_run)
    runtime.revoke(first_run, "superseded")  # A late revocation of the replaced run.
    assert not second.is_set()
    status.clear_abort("s1", second)

    runtime.revoke(uuid4().hex, "superseded")  # No run of this process holds a signal.
    assert not status.register_run("s1", uuid4().hex).is_set()


async def test_driver_monitor_extends_the_lease_and_stops_a_run_superseded_elsewhere(state, monkeypatch):
    """The lease's monitor is the run's only renewal; it keeps the execution row's copies for older processes."""
    from agent import driver
    from db.models.agent_driver import AgentDriverState
    monkeypatch.setattr(driver, "HEARTBEAT_SECONDS", 0.2)
    ticket = await runs.start_run("s1", "u1", monitor=True)
    lease = runs.lease_of(ticket)

    async def lease_and_mirror():
        # One statement: a renewal writes both rows in one transaction.
        async with database.get_db_session() as db:
            row = (await db.execute(select(
                AgentDriverState.lease_expires_at, SessionExecution.lease_until,
                SessionExecution.run_id, SessionExecution.run_generation,
            ).join(SessionExecution, SessionExecution.session_id == AgentDriverState.session_id)
                .where(AgentDriverState.session_id == "s1"))).one()
        return runtime.utc(row[0]), (runtime.utc(row[1]), row[2], row[3])

    granted, mirror = await lease_and_mirror()
    assert mirror == (granted, ticket.run_id, ticket.generation)
    # Shorten the lease, so the renewal's extension shows even at a database
    # clock's whole-second resolution.
    shortened = runtime.now() + timedelta(seconds=5)
    async with database.get_db_session() as db:
        await db.execute(update(AgentDriverState).where(AgentDriverState.session_id == "s1")
                         .values(lease_expires_at=shortened))
    renewed = asyncio.Event()
    renew = driver.RunLease.renew

    async def observed_renew(self, **kwargs):
        result = await renew(self, **kwargs)
        renewed.set()
        return result

    monkeypatch.setattr(driver.RunLease, "renew", observed_renew)
    try:
        await asyncio.wait_for(renewed.wait(), timeout=5)
        extended, mirror = await lease_and_mirror()
        assert extended > shortened and mirror == (extended, ticket.run_id, ticket.generation)
        assert not lease.abort.is_set()
        await supersede_elsewhere()
        await asyncio.wait_for(lease.abort.wait(), timeout=5)
    finally:
        await lease.release()
    assert is_revoked(ticket.run_id)
    with acting_as(ticket), pytest.raises(runtime.RunRevoked) as refused:
        await runtime.assert_current("tool")
    assert refused.value.reason == "superseded"
