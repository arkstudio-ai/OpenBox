"""The Driver row carries the facts of the run it leases (docs/plans/run-single-lease.md, step 1).

``turn_epoch``, ``run_origin`` and ``run_progress``; nothing reads them yet.
OBX_QUESTION_TEST_DATABASE_URL runs the same statements on PostgreSQL.
"""
import importlib
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

import db.base as database
from question import runtime

MIGRATION = "db.migrations.versions.rl7c4e1a9d35_run_facts_on_driver"
NO_FACTS = (None, None, False)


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
