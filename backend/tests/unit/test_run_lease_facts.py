"""The Driver row carries the facts of the run it leases (docs/plans/run-single-lease.md).

``turn_epoch``, ``run_origin`` and ``run_progress`` are written with the run
(step 1), are what readers judge a run by (step 2), and are what the release
or the recovery of the run settles its turn from (step 4); the execution row's
copies are still written for processes of the previous release. Uses the
migration-backed durable question schema, so OBX_QUESTION_TEST_DATABASE_URL
runs the same statements on PostgreSQL.
"""
import importlib
import os
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import BaseModel
from sqlalchemy import inspect, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

import db.base as database
from db.models.agent_driver import AgentDriverState
from db.models.question import SessionExecution
from question import runtime
from tests.unit.test_durable_questions import read, state  # noqa: F401
from tests.unit.test_run_fencing_api import acting_as, emitted, loop_harness, statements  # noqa: F401
from tests.unit.test_run_fencing_api import facts as trace_facts
from tool.framework.tool import ToolContext, ToolResult, define_tool

MIGRATION = "db.migrations.versions.rl7c4e1a9d35_run_facts_on_driver"
NO_FACTS = (None, None, False)


async def facts(session_id: str = "s1") -> tuple:
    row = await read(AgentDriverState, session_id)
    return row.turn_epoch, row.run_origin, row.run_progress


async def drive(session_id: str = "s1", **values) -> None:
    async with database.get_db_session() as db:
        await db.execute(update(AgentDriverState).where(AgentDriverState.session_id == session_id).values(**values))


# The schema just before the migration, as far as the migration touches it.
PREVIOUS_SCHEMA = (
    "CREATE TABLE agent_driver_states (session_id VARCHAR(64) PRIMARY KEY, user_id VARCHAR(64) NOT NULL, "
    "generation INTEGER NOT NULL DEFAULT 0, run_id VARCHAR(64), owner_id VARCHAR(160), "
    "phase VARCHAR(24) NOT NULL DEFAULT 'idle', trigger_message_id VARCHAR(64), lease_expires_at TIMESTAMP WITH TIME ZONE, "
    "abort_requested_at TIMESTAMP WITH TIME ZONE, started_at TIMESTAMP WITH TIME ZONE, "
    "updated_at TIMESTAMP WITH TIME ZONE NOT NULL)",
    "CREATE TABLE session_executions (session_id VARCHAR(64) PRIMARY KEY, user_id VARCHAR(64) NOT NULL, "
    "generation INTEGER NOT NULL DEFAULT 0, run_id VARCHAR(64), run_generation INTEGER, lease_until TIMESTAMP WITH TIME ZONE, "
    "run_origin VARCHAR(16), run_progress BOOLEAN NOT NULL DEFAULT false, "
    "resume_pending BOOLEAN NOT NULL DEFAULT false, resume_error TEXT, "
    "next_attempt_at TIMESTAMP WITH TIME ZONE, updated_at TIMESTAMP WITH TIME ZONE NOT NULL, trace_context TEXT)",
    "CREATE INDEX ix_session_executions_resume ON session_executions (resume_pending, lease_until)",
)
# (session, Driver phase, Driver run_id) and the execution row's (run_id, run_generation, origin, progress).
RUNS = (
    ("asking", "running", "r-asking", ("r-asking", 2, "question", True)),
    ("prompted", "reserved", "r-prompted", ("r-prompted", 5, "prompt", False)),
    ("idle", "idle", None, (None, None, None, False)),
    # A maintenance generation has a run_id of its own, never the execution row's.
    ("repairing", "finalizing", "m-repair", ("r-crashed", 1, "question", False)),
    # Reserved, but start_run has not run yet.
    ("unstarted", "reserved", "r-unstarted", (None, None, None, False)),
)


@pytest.fixture
async def bare_database(tmp_path):
    """An empty database: SQLite, or a fresh schema of OBX_QUESTION_TEST_DATABASE_URL."""
    url = os.environ.get("OBX_QUESTION_TEST_DATABASE_URL")
    admin = schema = None
    if url:
        parsed = make_url(url)
        if parsed.host not in {"127.0.0.1", "localhost"} or not (parsed.database or "").startswith("openbox_questions"):
            raise ValueError("Question regressions require an isolated local openbox_questions* database")
        admin, schema = create_async_engine(url), f"qtest_{uuid4().hex}"
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'previous.db'}")
    try:
        yield engine
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


def _driver_columns(connection) -> set[str]:
    return {column["name"] for column in inspect(connection).get_columns("agent_driver_states")}


def _execution_indexes(connection) -> set[str]:
    return {index["name"] for index in inspect(connection).get_indexes("session_executions")}


async def test_migration_gives_live_runs_their_facts_and_round_trips(bare_database):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module(MIGRATION)
    assert migration.down_revision == "mr6d2b9e4a17"

    def exercise(connection):
        for ddl in PREVIOUS_SCHEMA:
            connection.exec_driver_sql(ddl)
        moment = runtime.now()
        for session_id, phase, run_id, (execution_run, run_generation, origin, progress) in RUNS:
            connection.execute(text(
                "INSERT INTO agent_driver_states (session_id, user_id, generation, run_id, phase, updated_at) "
                "VALUES (:sid, 'u1', 7, :run, :phase, :now)"), dict(sid=session_id, run=run_id, phase=phase, now=moment))
            connection.execute(text(
                "INSERT INTO session_executions (session_id, user_id, generation, run_id, run_generation, "
                "run_origin, run_progress, updated_at) VALUES (:sid, 'u1', 9, :run, :gen, :origin, :progress, :now)"),
                dict(sid=session_id, run=execution_run, gen=run_generation, origin=origin, progress=progress,
                     now=moment))
        backfilled = text("SELECT session_id, turn_epoch, run_origin, run_progress, generation, run_id "
                          "FROM agent_driver_states ORDER BY session_id")
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            assert {"turn_epoch", "run_origin", "run_progress"} <= _driver_columns(connection)
            assert "ix_session_executions_resume_due" in _execution_indexes(connection)
            assert [tuple(row) for row in connection.execute(backfilled)] == [
                ("asking", 2, "question", True, 7, "r-asking"),
                ("idle", None, None, False, 7, None),
                ("prompted", 5, "prompt", False, 7, "r-prompted"),
                ("repairing", None, None, False, 7, "m-repair"),
                ("unstarted", None, None, False, 7, "r-unstarted"),
            ]
            # A row written by a release that does not know the columns.
            connection.execute(text(
                "INSERT INTO agent_driver_states (session_id, user_id, generation, phase, updated_at) "
                "VALUES ('later', 'u1', 1, 'idle', :now)"), dict(now=moment))
            assert connection.execute(text(
                "SELECT turn_epoch, run_origin, run_progress FROM agent_driver_states "
                "WHERE session_id = 'later'")).one() == NO_FACTS

            migration.downgrade()
            assert not {"turn_epoch", "run_origin", "run_progress"} & _driver_columns(connection)
            assert _execution_indexes(connection) == {"ix_session_executions_resume"}
            assert connection.execute(text(
                "SELECT count(*) FROM agent_driver_states WHERE generation >= 1")).scalar_one() == len(RUNS) + 1

            migration.upgrade()
            assert connection.execute(text(
                "SELECT turn_epoch FROM agent_driver_states WHERE session_id = 'asking'")).scalar_one() == 2

    async with bare_database.begin() as connection:
        await connection.run_sync(exercise)


async def test_readiness_requires_the_driver_facts(bare_database):
    def missing(connection):
        for ddl in PREVIOUS_SCHEMA:
            connection.exec_driver_sql(ddl)
        return set(database._missing_readiness_schema(connection))

    async with bare_database.begin() as connection:
        assert {"agent_driver_states.turn_epoch", "agent_driver_states.run_origin",
                "agent_driver_states.run_progress"} <= await connection.run_sync(missing)


async def test_desktop_startup_adds_and_backfills_the_driver_facts(tmp_path, monkeypatch):
    import db.models  # noqa: F401
    from sqlalchemy import create_engine
    from db.base import Base, close_engine, ensure_engine
    store = tmp_path / ".openbox" / "skill_jobs.db"
    store.parent.mkdir()
    legacy = create_engine(f"sqlite:///{store}")
    try:
        with legacy.begin() as connection:
            Base.metadata.create_all(connection)
            # A store from before the migration, left by a process that died mid-run.
            connection.exec_driver_sql("DROP INDEX ix_session_executions_resume_due")
            for column in ("turn_epoch", "run_origin", "run_progress"):
                connection.exec_driver_sql(f"ALTER TABLE agent_driver_states DROP COLUMN {column}")
            moment = runtime.now()
            connection.execute(text(
                "INSERT INTO agent_driver_states (session_id, user_id, generation, run_id, phase, updated_at) "
                "VALUES ('crashed', 'owner', 3, 'r-crashed', 'running', :now)"), dict(now=moment))
            connection.execute(text(
                "INSERT INTO session_executions (session_id, user_id, generation, run_id, run_generation, "
                "run_origin, run_progress, resume_pending, updated_at) "
                "VALUES ('crashed', 'owner', 4, 'r-crashed', 4, 'question', 0, 0, :now)"), dict(now=moment))
    finally:
        legacy.dispose()
    monkeypatch.chdir(tmp_path)
    await close_engine()
    engine = await ensure_engine(SimpleNamespace(jwt_secret=None))
    try:
        async with engine.connect() as connection:
            indexes = await connection.run_sync(_execution_indexes)
            row = (await connection.execute(text(
                "SELECT turn_epoch, run_origin, run_progress FROM agent_driver_states"))).one()
    finally:
        await close_engine()
    assert "ix_session_executions_resume_due" in indexes
    assert tuple(row) == (4, "question", False)


async def test_a_started_run_names_its_turn_on_the_driver_row(state):
    from agent.driver import reserve_run

    lease = await reserve_run("s1", "u1")
    assert await facts() == NO_FACTS
    ticket = await runtime.start_run("s1", "u1", driver_lease=lease)
    execution = await read(SessionExecution, "s1")
    assert await facts() == (ticket.generation, "prompt", False)
    assert (execution.run_generation, execution.run_origin, execution.run_progress) == (
        ticket.generation, "prompt", False)
    await lease.release(session_status="idle", ending=runtime.RunEnd(ticket, completed=True))
    assert await facts() == NO_FACTS

    # An answer's continuation starts its run with the question origin.
    async with runtime.transaction("s1", "u1", fence=False) as (_db, _session, execution):
        execution.resume_pending = True
        resumed = execution.generation
    lease = await reserve_run("s1", "u1")
    ticket = await runtime.start_run("s1", "u1", expected_generation=resumed, driver_lease=lease)
    assert ticket is not None and await facts() == (resumed, "question", False)
    await lease.release(session_status="idle", ending=runtime.RunEnd(ticket, completed=True))


async def test_a_lease_lost_at_start_admits_nothing(state, monkeypatch):
    from agent.driver import RunLease, reserve_run
    from agent.run_fence import LeaseLostError

    lease = await reserve_run("s1", "u1")
    await lease.stop_monitor()  # Only the admission may notice the loss.
    # The check before the admission passed; another worker took the row before it committed.
    async def passes(self, **_boundary):
        return None
    monkeypatch.setattr(RunLease, "assert_current", passes)
    await drive(owner_id="another-worker")
    try:
        with pytest.raises(LeaseLostError):
            await runtime.start_run("s1", "u1", driver_lease=lease)
        assert lease._lost and lease.abort.is_set()
        # The whole admission rolled back, down to the execution row it created.
        assert await read(SessionExecution, "s1") is None
        assert await facts() == NO_FACTS
    finally:
        await lease.preserve_for_recovery(session_status=None)


@pytest.mark.parametrize("refusal", ["answer_waiting", "stale_resume"])
async def test_a_refused_admission_checks_the_lease_before_it_writes(state, refusal):
    """No check runs before the admission's transaction: a refusal checks the lease inside it."""
    from datetime import datetime, timezone
    from agent.driver import reserve_run
    from agent.run_fence import LeaseLostError
    from db.models.session import Session

    lease = await reserve_run("s1", "u1")
    await lease.stop_monitor()
    async with database.get_db_session() as db:
        # A saved answer waits to resume the turn, so a new prompt is refused.
        db.add(SessionExecution(session_id="s1", user_id="u1", generation=4, run_progress=False,
                                resume_pending=refusal == "answer_waiting",
                                updated_at=datetime.now(timezone.utc)))
    # Another worker took the session over with a run of its own.
    await drive(owner_id="another-worker", run_id="another-run", generation=lease.generation + 1)
    try:
        with pytest.raises(LeaseLostError):
            await runtime.start_run("s1", "u1", driver_lease=lease,
                                    expected_generation=None if refusal == "answer_waiting" else 3)
        # The refusal wrote nothing: the status stays the reservation's.
        assert (await read(Session, "s1")).status == "busy"
    finally:
        await lease.preserve_for_recovery(session_status=None)


class LabelArgs(BaseModel):
    label: str


async def test_the_request_and_dispatch_boundaries_mark_the_driver_row(state, loop_harness, monkeypatch):
    from unittest.mock import AsyncMock
    from session.session import create_user_message

    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    seen = {}

    async def effect(args, ctx):
        seen["dispatch"] = await facts()
        return ToolResult(title="effect", output="done")
    loop_harness.tools["effect"] = define_tool("effect", description="test only", parameters=LabelArgs,
                                               execute=effect, sandbox_required=False)
    requests = []

    async def stream(**kwargs):
        requests.append(await facts())
        if len(requests) == 1:
            # Only the dispatch boundary can mark it again before the tool body runs.
            await drive(run_progress=False)
            yield {"type": "tool_call", "tool": next(iter(kwargs["tools"])), "call_id": "effect-call",
                   "invalid": False, "args": {"label": "work"}}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
        else:
            yield {"type": "text_delta", "text": "Done."}
            yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", stream)
    await create_user_message("s1", "Use the tool", user_id="u1")
    await loop_harness.loop.run_loop("s1", user_id="u1")

    turn = (await read(SessionExecution, "s1")).generation
    assert requests == [(turn, "prompt", True), (turn, "prompt", True)]
    assert seen["dispatch"] == (turn, "prompt", True)
    assert await facts() == NO_FACTS  # The release clears them with the run.


async def test_each_progress_mark_is_the_boundarys_one_lease_statement(state, statements, monkeypatch):
    import asyncio
    from agent.driver import reserve_run

    monkeypatch.setattr("agent.driver.ABORT_POLL_SECONDS", 3600.0)  # Count the boundaries' statements only.
    lease = await reserve_run("s1", "u1")
    ticket = await runtime.start_run("s1", "u1", driver_lease=lease)
    await asyncio.sleep(0.05)  # The monitor's first poll.
    ctx = ToolContext(session_id="s1", user_id="u1",
                      _assert_current=lease.assert_current, _assert_all_current=lease.assert_tool_current)
    try:
        statements.clear()
        await lease.assert_current(progress=True)
        assert len(statements) == 1 and statements[0].lstrip().upper().startswith("UPDATE")
        assert (await facts())[2]

        await drive(run_progress=False)
        with acting_as(ticket):
            statements.clear()
            await ctx.assert_run_current()
            assert len(statements) == 1 and statements[0].lstrip().upper().startswith("SELECT")
            assert not (await facts())[2]
            statements.clear()
            await ctx.assert_run_current(progress=True)
            assert len(statements) == 1 and statements[0].lstrip().upper().startswith("UPDATE")
            assert (await facts())[2]

            # A turn superseded elsewhere refuses the dispatch and marks nothing.
            await drive(run_progress=False)
            async with database.get_db_session() as db:
                await db.execute(update(SessionExecution).where(SessionExecution.session_id == "s1").values(
                    generation=SessionExecution.generation + 1))
            with pytest.raises(runtime.RunRevoked) as refused:
                await ctx.assert_run_current(progress=True)
            assert refused.value.reason == "superseded"
            assert not (await facts())[2]

        # Without a monitor the boundary renews instead, and the renewal marks it.
        await lease.stop_monitor()
        await lease.assert_current(progress=True)
        assert (await facts())[2]
    finally:
        await lease.release(session_status="idle")


async def test_maintenance_and_new_reservations_serve_no_turn(state):
    from agent.driver import (recover_expired_driver_records, reserve_aborted_run_settlement,
                              reserve_recovered_run, reserve_run)

    lease = await reserve_run("s1", "u1")
    ticket = await runtime.start_run("s1", "u1", driver_lease=lease)
    await lease.assert_current(progress=True)
    # The process dies: its lease expires with the facts of its run.
    await lease.stop_monitor()
    await drive(lease_expires_at=runtime.now() - timedelta(seconds=1))
    [record] = await recover_expired_driver_records()
    assert await facts() == (ticket.generation, "prompt", True)

    repair = await reserve_recovered_run(record, initial_phase="finalizing")
    assert await facts() == NO_FACTS
    await repair.release(session_status="idle")

    settlement = await reserve_aborted_run_settlement(
        "s1", "u1", settled_run_id=repair.run_id, settled_generation=repair.generation)
    assert await facts() == NO_FACTS
    await settlement.release(session_status="idle")

    # A value that somehow outlived its run never reaches the next one.
    await drive(turn_epoch=99, run_origin="question", run_progress=True)
    fresh = await reserve_run("s1", "u1")
    assert await facts() == NO_FACTS
    await fresh.release(session_status="idle")


async def test_a_recovery_marker_keeps_the_facts_that_a_release_clears(state):
    from agent.driver import reserve_run

    lease = await reserve_run("s1", "u1")
    ticket = await runtime.start_run("s1", "u1", driver_lease=lease)
    await lease.assert_current(progress=True)
    assert await lease.preserve_for_recovery(session_status="error")
    assert await facts() == (ticket.generation, "prompt", True)

    lease = await reserve_run("s2", "u2")
    await runtime.start_run("s2", "u2", driver_lease=lease)
    await lease.assert_current(progress=True)
    assert await lease.release(session_status="idle")
    assert await facts("s2") == NO_FACTS


@pytest.mark.parametrize("first", ["driver", "question"])
async def test_a_run_that_dies_waiting_on_its_question_rests_waiting_input(state, first):
    """验收「步骤之间崩溃」: the Driver recovery alone settles a dead run's turn, whichever pass comes first.

    Before step 4 the question worker's expired-run recovery wrote the status
    too, and the later pass won (``error`` when the Driver recovery came last).
    """
    from agent.driver import recover_expired_driver_records, reserve_run
    from agent.recovery import repair_expired_sessions
    from db.models.question import QuestionCheckpoint
    from db.models.session import Session
    from question.continuation import QuestionContinuationWorker
    from tests.unit.test_durable_questions import checkpoint

    lease = await reserve_run("s1", "u1")
    ticket = await runtime.start_run("s1", "u1", driver_lease=lease)
    await lease.set_phase("running")
    with acting_as(ticket):
        request_id = await checkpoint()
    # The process dies: its lease is never released, and expires.
    await lease.stop_monitor()
    await drive(lease_expires_at=runtime.now() - timedelta(seconds=1))

    async def driver_recovery():
        await repair_expired_sessions(await recover_expired_driver_records())

    async def question_sweep():
        worker = QuestionContinuationWorker()
        try:
            await worker.tick()
        finally:
            await worker.stop()

    passes = (driver_recovery, question_sweep)
    for recover in passes if first == "driver" else reversed(passes):
        await recover()
    assert (await read(Session, "s1")).status == "waiting_input"
    assert (await read(QuestionCheckpoint, request_id)).status == "pending"
    execution = await read(SessionExecution, "s1")
    # The card still waits: no interruption error, no redelivery, and no mirror of the dead run.
    assert (execution.run_id, execution.resume_error, execution.resume_pending) == (None, None, False)
    assert await facts() == NO_FACTS


async def test_a_run_that_dies_before_its_running_phase_ends_once_before_its_replay(
        state, loop_harness, emitted, monkeypatch):
    """A takeover that clears a dead run's facts records the run's end first: one terminal fact per run.started.

    The run dies between ``start_run`` and its running phase, so its marker
    stays ``reserved`` and recovery replays the prompt
    (``agent.recovery.resume_reserved_prompts``) as a new run of the same
    turn. The rollback signal of the design (two ``run.started`` under one
    turn without a terminal fact between them) must not fire on it.
    """
    import asyncio
    from unittest.mock import AsyncMock
    from agent import recovery
    from agent.driver import recover_expired_driver_records, reserve_run
    from db.models.session import Session
    from session.session import create_user_message

    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "true")
    monkeypatch.delenv("TRAJECTORY_RECORD_USER_IDS", raising=False)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    message = await create_user_message("s1", "Work", user_id="u1")
    lease = await reserve_run("s1", "u1", trigger_message_id=message.id)
    dead = await runtime.start_run("s1", "u1", driver_lease=lease)
    # The process dies before the run's running phase: its lease expires while
    # the marker is still reserved, with the facts of the run it started.
    await lease.stop_monitor()
    await drive(lease_expires_at=runtime.now() - timedelta(seconds=1))
    [record] = await recover_expired_driver_records()
    assert (record.phase, record.run_id, record.turn_epoch) == ("reserved", dead.run_id, dead.generation)

    async def stream(**kwargs):
        yield {"type": "text_delta", "text": "Done."}
        yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", stream)
    assert await recovery.resume_reserved_prompts([record]) == (["s1"], [])
    await asyncio.wait_for(asyncio.gather(*list(recovery._resume_tasks)), timeout=10)

    runs_ = [(fact["type"], fact["run_id"], fact["data"]["status"] if fact["type"] != "run.started" else None)
             for fact in trace_facts(emitted, "run.started", "run.finished", "run.interrupted")]
    replay = runs_[2][1] if len(runs_) > 2 else None
    assert runs_ == [
        ("run.started", dead.run_id, None),
        ("run.interrupted", dead.run_id, "unknown"),
        ("run.started", replay, None),
        ("run.finished", replay, "completed"),
    ] and replay != dead.run_id
    turns = {fact["turn_id"] for fact in trace_facts(emitted, "run.started")}
    assert len(turns) == 1  # The replay serves the dead run's turn.
    assert (await read(Session, "s1")).status == "idle"
    assert await facts() == NO_FACTS


@pytest.mark.parametrize("phase", ["reserved", "running"])
async def test_an_answer_whose_continuation_dies_before_any_step_is_delivered_again(
        state, loop_harness, monkeypatch, phase):
    """The answer's continuation dies after ``start_run`` (which cleared ``resume_pending``), before any step.

    Its marker names the asked turn's User, which already has a reply: the one
    that asked. A ``reserved`` marker used to go to the replay path, which
    took that reply for the trigger's answer, settled the run and left the
    session idle: the answer never reached the model. Both phases now go to
    the repair, which saves the answer for redelivery.
    """
    import asyncio
    from unittest.mock import AsyncMock
    from agent import recovery
    from agent.driver import reserve_run
    from agent.recovery_service import recover_agent_work_once
    from db.models.session import Session
    from question import question as q
    from question.continuation import apply_answers
    from session.session import create_user_message
    from tool.builtin.question_tool import question_tool

    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    loop_harness.tools["question"] = question_tool
    requests = []

    async def stream(**kwargs):
        requests.append(kwargs["messages"])
        if len(requests) == 1:
            yield {"type": "tool_call", "tool": "question", "call_id": "call_q",
                   "args": {"questions": [{"question": "Choose?", "options": [{"label": "Yes"}, {"label": "No"}]}]}}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
        else:
            yield {"type": "text_delta", "text": "Done."}
            yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", stream)
    asked = await create_user_message("s1", "Work", user_id="u1")
    await loop_harness.loop.run_loop("s1", "u1")
    [card] = await q.list_pending("u1")
    await q.reply(card.id, [["Yes"]], "u1")
    generation = await apply_answers("s1", "u1")
    # What the continuation's run_loop does before its running phase, then the process dies.
    lease = await reserve_run("s1", "u1", trigger_message_id=asked.id)
    assert await runtime.start_run("s1", "u1", driver_lease=lease, expected_generation=generation)
    if phase == "running":
        await lease.set_phase("running")
    await lease.stop_monitor()
    await drive(lease_expires_at=runtime.now() - timedelta(seconds=1))

    await recover_agent_work_once()
    await asyncio.wait_for(asyncio.gather(*list(recovery._resume_tasks)), timeout=10)
    execution = await read(SessionExecution, "s1")
    assert execution.resume_pending and (await read(Session, "s1")).status == "queued"

    assert await loop_harness.loop.run_loop("s1", "u1", expected_generation=execution.generation) is not None
    assert len(requests) == 2
    assert any(message.get("role") == "tool" and "Yes" in str(message.get("content")) for message in requests[1])
    assert (await read(Session, "s1")).status == "idle"


async def test_the_resume_sweep_skips_an_answered_session_while_its_driver_row_is_live(state, monkeypatch):
    """验收「重启后回答提问」: the candidate query reads liveness from the Driver row, not the execution row."""
    import asyncio
    from agent.driver import reserve_run
    from question import question as q
    from question.continuation import QuestionContinuationWorker
    from tests.unit.test_durable_questions import checkpoint

    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    # Another holder of the session (a repair, a Stop settlement, a run of another worker).
    holder = await reserve_run("s1", "u1")
    await holder.stop_monitor()
    candidates, started = [], []
    resume_candidate = QuestionContinuationWorker._resume_candidate

    async def observed(self, session_id, *args):
        candidates.append(session_id)
        return await resume_candidate(self, session_id, *args)

    async def run_loop(session_id, user_id, expected_generation):
        started.append((session_id, expected_generation))
    monkeypatch.setattr(QuestionContinuationWorker, "_resume_candidate", observed)
    monkeypatch.setattr("agent.loop.run_loop", run_loop)
    worker = QuestionContinuationWorker()
    try:
        await worker.tick()
        await asyncio.gather(*worker.runs.values())
        assert candidates == [] and started == []
        assert (await read(SessionExecution, "s1")).resume_pending

        await holder.release()
        await worker.tick()
        await asyncio.gather(*worker.runs.values())
        assert candidates == ["s1"] and started == [("s1", 0)]
    finally:
        await worker.stop()
