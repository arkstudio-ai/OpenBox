"""A scheduled result reaches its conversation only once no turn is open there.

Appended after a waiting card, the result's synthetic User became the newest
User of the turn the answer resumes: the continuation failed in tail repair
("assistant tail has no User turn anchor") and the session went to error. The
injection now decides under the Session lock (cron/injector.py
``_commit_injection``, question.runtime ``turn_closed_locked``), and the run
that ends waiting for an answer leaves queued results for the run that closes
its turn (cron/plugin.py ``PendingResults``).
"""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

import db.base as database
from db.models.agent_driver import AgentDriverState
from db.models.cron import CronRun
from db.models.message import Message
from db.models.session import Session
from question import question as q
from question import runtime
from question.continuation import apply_answers
from session.session import create_user_message
from tests.unit.test_durable_questions import read, state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import _harness

JOB = {"id": "j1", "session_id": "s1", "user_id": "u1", "name": "daily", "task_prompt": "report"}


@pytest.fixture
def loop_with_question(monkeypatch):
    """The real loop; its first reply asks a question, every later one answers in text."""
    from tool.builtin.question_tool import question_tool
    harness = _harness(monkeypatch, "baseline")
    harness.tools["question"] = question_tool
    harness.calls = []

    async def provider(*args, **kwargs):
        harness.calls.append(kwargs.get("messages"))
        if len(harness.calls) == 1:
            yield {"type": "tool_call", "tool": "question", "call_id": "call_q",
                   "args": {"questions": [{"question": "Choose?", "options": [{"label": "Yes"}, {"label": "No"}]}]}}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
        else:
            yield {"type": "text_delta", "text": "Got it."}
            yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(harness.processor, "stream_llm", provider)
    return harness


async def _cron_result(run_id="cr1"):
    async with database.get_db_session() as db:
        db.add(CronRun(id=run_id, job_id="j1", user_id="u1", session_id="s1", status="ok", task_prompt="report",
                       summary_text="Daily report: all green.", started_at=datetime.now(timezone.utc)))


async def _ask(harness):
    await create_user_message("s1", "Work", user_id="u1")
    await harness.loop.run_loop("s1", "u1")
    assert (await read(Session, "s1")).status == "waiting_input"
    [card] = await q.list_pending("u1")
    return card.id


async def _transcript():
    async with database.get_db_session() as db:
        rows = (await db.execute(select(Message.role, Message.agent, Message.client_message_id)
                                 .where(Message.session_id == "s1").order_by(Message.id))).all()
    return [("cron " if agent == "cron" or (client or "").startswith("cron:") else "") + role
            for role, agent, client in rows]


async def test_a_result_that_arrives_while_a_card_waits_follows_the_answered_turn(state, loop_with_question):
    from cron.injector import try_inject_result
    harness = loop_with_question
    card = await _ask(harness)
    await _cron_result()

    assert await try_inject_result("cr1", JOB, "Daily report: all green.") is False
    assert not (await read(CronRun, "cr1")).injected

    await q.reply(card, [["Yes"]], "u1")
    generation = await apply_answers("s1", "u1")
    assert await harness.loop.run_loop("s1", "u1", expected_generation=generation) is not None

    # The answer reached the model, and the run that closed its turn appended the result after its reply.
    assert len(harness.calls) == 2 and (await read(Session, "s1")).status == "idle"
    assert (await read(CronRun, "cr1")).injected
    assert await _transcript() == ["user", "assistant", "assistant", "cron user", "cron assistant"]
    await create_user_message("s1", "Hello again", user_id="u1")
    assert await harness.loop.run_loop("s1", "u1") is not None
    assert len(harness.calls) == 3 and (await read(Session, "s1")).status == "idle"


async def test_a_run_that_ends_on_a_question_leaves_queued_results_for_the_answer(state, loop_with_question):
    harness = loop_with_question
    await _cron_result()  # queued while a run held the session
    card = await _ask(harness)
    assert not (await read(CronRun, "cr1")).injected

    await q.reply(card, [["Yes"]], "u1")
    generation = await apply_answers("s1", "u1")
    assert await harness.loop.run_loop("s1", "u1", expected_generation=generation) is not None

    assert len(harness.calls) == 2 and (await read(Session, "s1")).status == "idle"
    assert (await read(CronRun, "cr1")).injected
    assert await _transcript() == ["user", "assistant", "assistant", "cron user", "cron assistant"]


async def test_a_new_message_instead_of_the_answer_closes_the_turn_and_takes_the_result(state, loop_with_question):
    from cron.injector import try_inject_result
    harness = loop_with_question
    await _ask(harness)
    await _cron_result()
    assert await try_inject_result("cr1", JOB, "Daily report: all green.") is False

    await create_user_message("s1", "Never mind, do something else", user_id="u1")
    assert await harness.loop.run_loop("s1", "u1") is not None

    assert len(harness.calls) == 2 and (await read(Session, "s1")).status == "idle"
    assert (await read(CronRun, "cr1")).injected


async def test_a_result_waits_while_a_run_holds_the_session_whatever_its_status_shows(state):
    """The status is a hint: the injection's transaction asks the Driver row."""
    from agent.driver import reserve_run
    from cron.injector import try_inject_result
    await create_user_message("s1", "Work", user_id="u1")
    lease = await reserve_run("s1", "u1")
    await lease.stop_monitor()
    async with database.get_db_session() as db:
        (await db.get(Session, "s1")).status = "idle"
    await _cron_result()
    try:
        assert await try_inject_result("cr1", JOB, "Daily report: all green.") is False
        assert not (await read(CronRun, "cr1")).injected
    finally:
        await lease.release(session_status="idle")
    assert await try_inject_result("cr1", JOB, "Daily report: all green.") is True


async def test_a_session_broken_before_this_fix_recovers_on_the_next_message(state, loop_with_question, monkeypatch):
    """A result injected after a waiting card by an earlier release: no manual repair is needed.

    The answer's continuation still fails once (its trigger is the result's
    User), recovery closes that turn when the failed run's lease lapses, and
    the person's next message runs.
    """
    from agent.recovery_service import recover_agent_work_once
    from cron import injector
    harness = loop_with_question
    card = await _ask(harness)
    await _cron_result()

    async def no_gate(*args, **kwargs):
        return True
    with monkeypatch.context() as earlier_release:
        earlier_release.setattr(runtime, "turn_closed_locked", no_gate)
        assert await injector._do_inject("cr1", JOB, "Daily report: all green.", "s1", "u1")

    await q.reply(card, [["Yes"]], "u1")
    generation = await apply_answers("s1", "u1")
    assert await harness.loop.run_loop("s1", "u1", expected_generation=generation) is None
    assert (await read(Session, "s1")).status == "error"
    async with database.get_db_session() as db:
        await db.execute(update(AgentDriverState).where(AgentDriverState.session_id == "s1").values(
            lease_expires_at=runtime.now() - timedelta(seconds=1)))
    await recover_agent_work_once()

    await create_user_message("s1", "Try again", user_id="u1")
    assert await harness.loop.run_loop("s1", "u1") is not None
    assert len(harness.calls) == 2 and (await read(Session, "s1")).status == "idle"
