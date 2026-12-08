"""A run settles its turn exactly once, on the normal and the error path.

The settlement is part of the transaction that ends the run's Driver lease
(``agent.driver.RunLease.release``, ``preserve_for_recovery``); when that
transaction fails, the lease is kept for recovery, which settles the turn.
"""
import pytest

from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import _harness, _text_provider, no_network  # noqa: F401


def _flags(ending) -> dict:
    return {"failed": ending.failed, "interrupted": ending.interrupted, "completed": ending.completed,
            "aborted": ending.aborted}


@pytest.fixture
def finishes(monkeypatch):
    from question import runtime
    calls = []
    settle = runtime.settle_run_locked

    async def counted(db, session, ending, **facts):
        calls.append(_flags(ending))
        return await settle(db, session, ending, **facts)
    monkeypatch.setattr(runtime, "settle_run_locked", counted)
    return calls


async def _turn(monkeypatch):
    from session.session import create_user_message, update_session
    harness = _harness(monkeypatch, "baseline")
    await update_session("s1", user_id="u1", title="finish", model="openai/gpt-4o")
    monkeypatch.setattr(harness.processor, "stream_llm", _text_provider())
    await create_user_message("s1", "请简单回答。", model="openai/gpt-4o", user_id="u1")
    return harness


async def test_a_settled_run_is_not_finished_again_when_it_closes(state, no_network, monkeypatch, finishes):
    from db.models.question import SessionExecution
    from tests.unit.test_durable_questions import read
    harness = await _turn(monkeypatch)
    assert await harness.loop.run_loop("s1", user_id="u1") is not None
    assert finishes == [{"failed": False, "interrupted": False, "completed": True, "aborted": False}]
    assert (await read(SessionExecution, "s1")).run_id is None


async def test_a_run_that_fails_before_settling_is_finished_when_it_closes(state, no_network, monkeypatch,
                                                                          finishes):
    from db.models.question import SessionExecution
    from tests.unit.test_durable_questions import read
    harness = await _turn(monkeypatch)

    async def broken(_run):
        raise RuntimeError("cleanup failed")
    monkeypatch.setattr(harness.loop, "_post_loop_cleanup", broken)
    assert await harness.loop.run_loop("s1", user_id="u1") is None
    assert len(finishes) == 1 and finishes[0]["failed"] is True
    assert (await read(SessionExecution, "s1")).run_id is None


async def test_a_run_end_observer_lookup_error_does_not_leave_the_run_unfinished(state, no_network, monkeypatch,
                                                                                   finishes):
    """A ``KeyError`` from a run-end observer is not the "session deleted" that closing a run tolerates."""
    from agent.extensions import extensions
    from db.models.question import SessionExecution
    from tests.unit.test_durable_questions import read
    harness = await _turn(monkeypatch)

    class _Broken:
        name = "broken"

        async def observe(self, fact):
            raise KeyError("missing")
    monkeypatch.setattr(extensions(), "turn_hooks", (*extensions().turn_hooks, _Broken()))
    assert await harness.loop.run_loop("s1", user_id="u1") is not None
    assert (await read(SessionExecution, "s1")).run_id is None


@pytest.mark.parametrize("error", [KeyError, RuntimeError])
async def test_a_release_whose_settlement_fails_leaves_the_turn_to_recovery(state, no_network, monkeypatch, error):
    """The settlement rolls back with its release: the lease is kept as a recovery marker with the run's facts.

    The run does not raise; recovery settles the turn from the marker
    (``question.runtime.recover_turn_locked``) and frees the session.
    """
    from db.models.agent_driver import AgentDriverState
    from db.models.question import SessionExecution
    from db.models.session import Session
    from question import runtime
    from tests.support import runs
    from tests.unit.test_durable_questions import read
    harness = await _turn(monkeypatch)

    async def cleanup_failed(_run):
        raise RuntimeError("cleanup failed")

    async def preserve_failed(*args, **kwargs):
        raise RuntimeError("database unavailable")

    async def settle_failed(*args, **kwargs):
        raise error("settlement failed")
    monkeypatch.setattr(harness.loop, "_post_loop_cleanup", cleanup_failed)
    monkeypatch.setattr(harness.loop, "_preserve_failed_run", preserve_failed)
    monkeypatch.setattr(runtime, "settle_run_locked", settle_failed)
    assert await harness.loop.run_loop("s1", user_id="u1") is None
    driver = await read(AgentDriverState, "s1")
    turn = (await read(SessionExecution, "s1")).generation
    assert driver.phase != "idle" and driver.turn_epoch == turn
    assert (await read(Session, "s1")).status == "error"

    await runs.recover_expired()
    driver = await read(AgentDriverState, "s1")
    assert driver.run_id is None and driver.phase == "idle"
    execution = await read(SessionExecution, "s1")
    assert execution.run_id is None and execution.resume_error == runtime.INTERRUPTED_ERROR
    assert (await read(Session, "s1")).status == "error"


async def test_a_failing_production_notice_does_not_fail_a_finished_turn(state, no_network, monkeypatch):
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.question import SessionExecution
    from db.models.session import Session
    from notifications import events
    from sqlalchemy import select
    from tests.unit.test_durable_questions import read
    harness = await _turn(monkeypatch)
    async with get_db_session() as db:
        (await db.get(Session, "s1")).light_entry = "menu"
    sent = []

    async def emit(db, **kwargs):
        sent.append(kwargs["kind"])

    async def production_failed(*args, **kwargs):
        raise IndexError("no production view")
    monkeypatch.setattr(events, "emit", emit)
    monkeypatch.setattr(events, "production_finished", production_failed)
    assert await harness.loop.run_loop("s1", user_id="u1") is not None
    assert sent == []
    assert (await read(Session, "s1")).status == "idle"
    assert (await read(SessionExecution, "s1")).run_id is None
    async with get_db_session() as db:
        outcomes = (await db.scalars(select(AgentInboxItem.outcome).where(AgentInboxItem.session_id == "s1"))).all()
    assert "error" not in outcomes
