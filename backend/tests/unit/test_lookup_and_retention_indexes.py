"""Three reads that scanned their whole table use an index (revision ix791c1803e3).

Each read runs through the function production calls; SQLite's query plan of
the statement it sent names the index.
"""
import io
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from alembic import command
from alembic.config import Config
import sqlalchemy as sa
from sqlalchemy import event

import db.models  # noqa: F401
from db.base import Base, get_db_session, get_engine

REVISION = "ix791c1803e3"
PREVIOUS = "mg09c4e7a2b1"
INDEXES = {
    "ix_video_jobs_session_status": ("video_jobs", ["session_id", "status"]),
    "ix_memory_index_state_scope": ("memory_index_state", ["user_id", "workspace_id", "index_generation"]),
    "ix_model_request_contents_created": ("model_request_contents", ["created_at"]),
}


@contextmanager
def _sent(prefix: str):
    """The statements starting with ``prefix`` this process sends, with their parameters."""
    sent = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith(prefix):
            sent.append((statement, parameters))

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", capture)


async def _plan(statement, parameters) -> str:
    async with get_engine().connect() as connection:
        rows = (await connection.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)).all()
    return " | ".join(row[-1] for row in rows)


async def test_the_run_end_video_check_searches_the_session_index():
    from notifications.events import task_finished

    session = SimpleNamespace(id="session-1", parent_id=None, kind="normal", light_entry=None,
                              workspace_id="workspace-1", title="session")
    ticket = SimpleNamespace(run_id="run-1", generation=1, session_id="session-1", user_id="user-1")
    with _sent("SELECT") as sent:
        async with get_db_session() as db:
            await task_finished(db, session, ticket)
    # One read asks for the watching Task and the video job in flight together.
    [(statement, parameters)] = [item for item in sent if "video_jobs" in item[0]]
    assert "SEARCH video_jobs USING INDEX ix_video_jobs_session_status (session_id=?)" in await _plan(
        statement, parameters)


async def test_the_memory_index_lag_searches_the_scope_index():
    from memory.policy import MemoryAccessScope
    from memory.retrieval import index_lag

    with _sent("SELECT") as sent:
        async with get_db_session() as db:
            lag = await index_lag(db, MemoryAccessScope("user-1", "workspace-1", "project-1"), "generation-1")
    assert lag == {"pending": 0, "oldest_age_seconds": None}
    [(statement, parameters)] = [item for item in sent if "memory_index_state" in item[0]]
    assert "INDEX ix_memory_index_state_scope (user_id=? AND workspace_id=? AND index_generation=?)" in await _plan(statement, parameters)


async def test_the_retention_prune_searches_the_time_index():
    from session.request_checkpoint import prune_model_request_contents

    with _sent("DELETE") as sent:
        assert await prune_model_request_contents(30) == 0
    [(statement, parameters)] = sent
    assert "INDEX ix_model_request_contents_created (created_at<?)" in await _plan(statement, parameters)


def _config(database_path: Path, monkeypatch, url: str | None = None) -> Config:
    backend_dir = Path(__file__).resolve().parents[2]
    config = Config(str(backend_dir / "alembic.ini"), output_buffer=io.StringIO())
    config.set_main_option("script_location", str(backend_dir / "db" / "migrations"))
    monkeypatch.setenv("DATABASE_URL", url or f"sqlite+aiosqlite:///{database_path}")
    return config


def _indexes(database_path: Path) -> dict[str, tuple[str, list[str]]]:
    engine = sa.create_engine(f"sqlite:///{database_path}")
    try:
        inspector = sa.inspect(engine)
        return {index["name"]: (table, index["column_names"]) for table in {table for table, _ in INDEXES.values()}
                for index in inspector.get_indexes(table) if index["name"] in INDEXES}
    finally:
        engine.dispose()


def _store_before_the_indexes(database_path: Path, *statements: str) -> None:
    engine = sa.create_engine(f"sqlite:///{database_path}")
    try:
        with engine.begin() as connection:
            Base.metadata.create_all(connection)
            for name in INDEXES:
                connection.exec_driver_sql(f"DROP INDEX {name}")
            for statement in statements:
                connection.exec_driver_sql(statement)
    finally:
        engine.dispose()


def test_the_migration_builds_the_model_indexes_and_drops_them(tmp_path, monkeypatch):
    model = {index.name: (table.name, [column.name for column in index.columns])
             for table in Base.metadata.tables.values() for index in table.indexes if index.name in INDEXES}
    assert model == INDEXES

    database_path = tmp_path / "indexes.db"
    # A body a build before the prune stored 40 days ago and never refreshed, however often cited.
    _store_before_the_indexes(database_path, "CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)",
                              f"INSERT INTO alembic_version VALUES ('{PREVIOUS}')",
                              "INSERT INTO model_request_contents VALUES ('user-1', 'digest', 'system', '\"x\"', "
                              "datetime('now', '-40 days'))")
    config = _config(database_path, monkeypatch)

    command.upgrade(config, REVISION)
    assert _indexes(database_path) == INDEXES
    engine = sa.create_engine(f"sqlite:///{database_path}")
    try:
        with engine.connect() as connection:
            age = connection.scalar(sa.text("SELECT julianday('now') - julianday(created_at) FROM model_request_contents"))
    finally:
        engine.dispose()
    assert abs(age) < 1 / 24  # its retention period starts at the upgrade
    command.downgrade(config, PREVIOUS)
    assert _indexes(database_path) == {}


def test_postgresql_builds_the_indexes_concurrently(tmp_path, monkeypatch):
    config = _config(tmp_path / "unused.db", monkeypatch, "postgresql+asyncpg://offline/openbox")
    command.upgrade(config, f"{PREVIOUS}:{REVISION}", sql=True)
    script = config.output_buffer.getvalue()
    assert script.index("UPDATE model_request_contents SET created_at = CURRENT_TIMESTAMP") < script.index("COMMIT")
    assert script.index("COMMIT") < script.index("CREATE INDEX CONCURRENTLY")
    for name, (table, columns) in INDEXES.items():
        assert f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({', '.join(columns)})" in script


async def test_desktop_startup_builds_the_indexes_on_an_old_store(tmp_path, monkeypatch):
    from db.base import close_engine, ensure_engine

    store = tmp_path / ".openbox" / "skill_jobs.db"
    store.parent.mkdir()
    _store_before_the_indexes(store)
    monkeypatch.chdir(tmp_path)
    await close_engine()
    try:
        await ensure_engine(SimpleNamespace(jwt_secret=""))
    finally:
        await close_engine()
    assert _indexes(store) == INDEXES
