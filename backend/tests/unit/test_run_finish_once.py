"""A run finishes its question ticket exactly once, on the normal and the error path."""
import pytest

from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import _harness, _text_provider, no_network  # noqa: F401


@pytest.fixture
def finishes(monkeypatch):
    from question import runtime
    calls = []
    finish = runtime.finish_run

    async def counted(ticket, **flags):
        calls.append(flags)
        return await finish(ticket, **flags)
    monkeypatch.setattr(runtime, "finish_run", counted)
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
    assert finishes == [{"failed": False, "completed": True, "aborted": False}]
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
