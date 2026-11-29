"""A row held for its transaction is read once in it, and afresh in the next one."""
import gc

from sqlalchemy import event

import db.base as database
from db.base import hold_for_transaction
from db.models.question import SessionExecution
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)


def _selects():
    seen = []

    def on_statement(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "session_executions" in statement:
            seen.append(statement)
    return seen, on_statement


async def _seed_execution():
    from question.runtime import now
    async with database.get_db_session() as db:
        db.add(SessionExecution(session_id="s1", user_id="u1", generation=3, run_progress=False,
                                resume_pending=False, updated_at=now()))


async def test_a_held_row_is_not_selected_again_in_its_transaction(state):
    await _seed_execution()
    seen, on_statement = _selects()
    engine = database._engine.sync_engine
    event.listen(engine, "before_cursor_execute", on_statement)
    try:
        async with database.get_db_session() as db:
            hold_for_transaction(db, await db.get(SessionExecution, "s1"))
            gc.collect()
            assert (await db.get(SessionExecution, "s1")).generation == 3
        assert len(seen) == 1
        # Without the hold the identity map lets the dropped row go.
        seen.clear()
        async with database.get_db_session() as db:
            await db.get(SessionExecution, "s1")
            gc.collect()
            await db.get(SessionExecution, "s1")
        assert len(seen) == 2
    finally:
        event.remove(engine, "before_cursor_execute", on_statement)


async def test_the_hold_ends_with_the_transaction(state):
    await _seed_execution()
    async with database.get_db_session() as db:
        hold_for_transaction(db, await db.get(SessionExecution, "s1"))
        await db.commit()
        assert database._HELD_ROWS not in db.sync_session.info
        gc.collect()
        # Another writer commits; the next transaction of the same session sees it.
        async with database.get_db_session() as other:
            (await other.get(SessionExecution, "s1")).generation = 4
        assert (await db.get(SessionExecution, "s1")).generation == 4
