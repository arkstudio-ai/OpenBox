"""Execution fixes: released stale leases, one terminal fact per run, isolated sweeps.

Also the after-commit contract of runtime facts and the effects of releasing a
superseded run's lease on notifications and late job results. Uses the
migration-backed durable question schema (PostgreSQL multi-worker mode too).
"""
import asyncio
import itertools
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import event, update
from sqlalchemy.orm import Session as SyncSession

import db.base as database
from db.models.message import Message
from db.models.part import Part
from db.models.question import QuestionCheckpoint, SessionExecution
from db.models.session import Session
from db.models.video_job import VideoJob
from question import question as q
from agent.run_fence import is_revoked
from question import runtime
from tests.support import runs
from question.continuation import QuestionContinuationWorker, apply_answers, expire_questions
from session.session import create_assistant_message, create_user_message, delete_messages_from, delete_session
from tests.unit.test_durable_questions import checkpoint, read, state  # noqa: F401
from tests.unit.test_run_fencing_api import (  # noqa: F401
    acting_as,
    add_session,
    emitted,
    expire_lease,
    facts,
    loop_harness,
    published,
    recording,
)

PAST = timedelta(seconds=1)
OPERATIONS = ("cancel", "invalidate", "finish", "recover", "delete")


async def test_regenerated_run_uses_the_product_chat_model_without_rewriting_the_prompt(
        state, loop_harness, monkeypatch):
    from agent.driver import reserve_run
    from core.config import PRODUCT_CHAT_MODEL

    original_model = "openai/gemini-3.8-flash-tiered"
    selected_model = PRODUCT_CHAT_MODEL
    prompt = await create_user_message("s1", "Continue editing", model=original_model, user_id="u1")
    previous = await create_assistant_message("s1", prompt.id, model_id=original_model, user_id="u1")
    lease = await reserve_run("s1", "u1")
    await delete_messages_from("s1", previous.id, user_id="u1", replacement_run_id=lease.run_id,
                               replacement_generation=lease.generation)
    requests = []

    async def provider(**kwargs):
        requests.append(kwargs["model_id"])
        yield {"type": "text_delta", "text": "Continued editing."}
        yield {"type": "finish", "reason": "stop", "usage": {}}

    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock())
    await loop_harness.loop.run_loop("s1", user_id="u1", lease=lease)
    assert requests == [selected_model]
    assert (await read(Message, prompt.id)).model == original_model


async def ask_in(session_id: str, *, expires_at=None) -> str:
    """A pending durable question in a session of its own."""
    await add_session(session_id)
    message_id, part_id = f"m-{session_id}", f"p-{session_id}"
    async with database.get_db_session() as db:
        db.add(Message(id=message_id, session_id=session_id, user_id="u1", role="assistant",
                       finish="waiting_input", created_at=runtime.now()))
        await db.flush()
        db.add(Part(id=part_id, session_id=session_id, message_id=message_id, user_id="u1", type="tool",
                    data={"id": part_id, "type": "tool", "tool": "question", "status": "running"},
                    created_at=runtime.now()))
    with pytest.raises(q.QuestionSuspended) as suspended:
        await q.ask(session_id, [q.Question(question="Choose?", options=[q.QuestionOption(label="Yes")])],
                    {"messageID": message_id, "callID": part_id}, "u1", expires_at=expires_at)
    return suspended.value.request_id


def resumed_runs(monkeypatch) -> list:
    """Replace the resumed agent loop with a run that starts and finishes at once."""
    started = []

    async def run(session_id, user_id, expected_generation):
        ticket = await runs.start_run(session_id, user_id, expected_generation=expected_generation)
        started.append(session_id)
        if ticket:
            await runs.finish_run(ticket)
    monkeypatch.setattr("agent.loop.run_loop", run)
    return started


async def sweep(times: int = 1) -> None:
    worker = QuestionContinuationWorker()
    try:
        for _ in range(times):
            await worker.tick()
            await asyncio.gather(*worker.runs.values())
    finally:
        await worker.stop()


async def test_stop_then_lease_expiry_keeps_the_session_usable_and_every_sweep_running(
        state, recording, monkeypatch):
    from agent.driver import reserve_run
    from session.abort import abort_session_turn
    monkeypatch.setattr("sandbox.sandbox_manager.release", AsyncMock())
    started = resumed_runs(monkeypatch)
    prompt = await create_user_message("s1", "A long task", user_id="u1")
    lease = await reserve_run("s1", "u1")
    ticket = await runtime.start_run("s1", "u1", driver_lease=lease)
    with acting_as(ticket):
        await create_assistant_message("s1", prompt.id, user_id="u1")

    async def driver_notices_the_stop():
        await lease.abort.wait()
        await lease.release(session_status="idle")
    unwinding = asyncio.create_task(driver_notices_the_stop())
    assert await abort_session_turn("s1", "u1", reason="user_stop")
    await unwinding
    # The stopped run unwinds late; its finish no longer owns the session.
    await runs.finish_run(ticket, completed=True)
    expiring = await ask_in("s3", expires_at=runtime.now() - PAST)
    answered = await ask_in("s4")
    await q.reply(answered, [["Yes"]], "u1")
    await expire_lease("s1")

    await sweep(times=2)
    assert (await read(SessionExecution, "s1")).run_id is None
    assert (await read(Session, "s1")).status == "idle"
    assert not published(state, "session.error")
    assert (await read(QuestionCheckpoint, expiring)).status == "expired"
    assert started == ["s4"]

    # The session stays usable: prompt, regenerate, a second stop and delete.
    retry = await create_user_message("s1", "Try again", user_id="u1")
    rerun = await runs.start_run("s1", "u1")
    assert rerun is not None
    with acting_as(rerun):
        reply = await create_assistant_message("s1", retry.id, user_id="u1")
    await runs.finish_run(rerun, completed=True)
    assert await delete_messages_from("s1", reply.id, user_id="u1") == retry.id
    await abort_session_turn("s1", "u1", reason="user_stop", was_active=False)
    await abort_session_turn("s1", "u1", reason="user_stop", was_active=False)
    assert await delete_session("s1", "u1")


async def test_stop_then_immediate_send_runs_the_new_turn_untouched_by_the_stopped_run(
        state, recording, loop_harness, monkeypatch):
    from session import status as run_status
    from session.abort import abort_session_turn
    tickets = []
    real_start = runtime.start_run

    async def start(*args, **kwargs):
        ticket = await real_start(*args, **kwargs)
        tickets.append(ticket)
        return ticket

    async def no_suggestions(*args, **kwargs):
        return None
    monkeypatch.setattr(runtime, "start_run", start)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", no_suggestions)
    streaming = asyncio.Event()
    requests = []

    async def provider(**kwargs):
        requests.append(kwargs["model_id"])
        if len(requests) == 1:
            yield {"type": "text_delta", "text": "Working on the long task"}
            streaming.set()
            await asyncio.Event().wait()  # Only the stop ends this response.
        yield {"type": "text_delta", "text": "Here is the new answer"}
        yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)

    await create_user_message("s1", "A long task", user_id="u1")
    stopped = asyncio.create_task(loop_harness.loop.run_loop("s1", user_id="u1"))
    await asyncio.wait_for(streaming.wait(), timeout=10)
    assert await abort_session_turn("s1", "u1", reason="user_stop")
    # The user sends again at once, while the stopped run may still be unwinding.
    await create_user_message("s1", "Something else instead", user_id="u1")
    answer = await asyncio.wait_for(loop_harness.loop.run_loop("s1", user_id="u1"), timeout=10)
    await asyncio.wait_for(stopped, timeout=10)

    assert answer is not None and len(tickets) == 2
    first, second = tickets
    assert is_revoked(first.run_id) and not is_revoked(second.run_id)
    assert (await read(SessionExecution, "s1")).run_id is None
    assert (await read(Session, "s1")).status == "idle"
    assert not published(state, "session.error")
    statuses = [data["status"] for data in published(state, "session.status") if data["sessionId"] == "s1"]
    assert statuses[-1] == "idle" and "error" not in statuses
    # Neither run leaves an abort signal behind for a later run to trip over.
    assert first.run_id not in run_status._run_signals and second.run_id not in run_status._run_signals
    assert "s1" not in run_status._abort_signals and "s1" not in run_status._pending_aborts


async def test_deleting_the_session_under_its_run_ends_the_run_as_an_abort(state, loop_harness, monkeypatch):
    """A deleted session revokes its run: the run stops without an error for a chat that is gone.

    Recording off only: with the legacy db sink the recorder itself rejects the
    run's late step facts for a deleted session (the worker drops them in wave 2).
    """
    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "false")
    monkeypatch.setattr("sandbox.sandbox_manager.release", AsyncMock())
    streaming = asyncio.Event()

    async def provider(**kwargs):
        yield {"type": "text_delta", "text": "Working on it"}
        streaming.set()
        await asyncio.Event().wait()  # Only the deletion's stop ends this response.
        yield {}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)
    await create_user_message("s1", "A long task", user_id="u1")
    run = asyncio.create_task(loop_harness.loop.run_loop("s1", user_id="u1"))
    await asyncio.wait_for(streaming.wait(), timeout=10)
    assert await delete_session("s1", "u1")

    assert await asyncio.wait_for(run, timeout=10) is None
    assert not published(state, "session.error")
    assert "error" not in [data["status"] for data in published(state, "session.status")]
    assert (await read(Session, "s1")).is_deleted
    assert (await read(SessionExecution, "s1")).run_id is None


async def _apply(operation: str, session_id: str, ticket) -> None:
    if operation == "cancel":
        await runtime.cancel_session(session_id, "u1")
    elif operation == "invalidate":
        await create_user_message(session_id, "Replacement", user_id="u1")
    elif operation == "finish":
        await runs.finish_run(ticket, completed=True)
    elif operation == "recover":
        await expire_lease(session_id)
        await runs.recover_expired()
    else:
        assert await delete_session(session_id, "u1")


async def test_every_ordering_records_exactly_one_terminal_fact_per_run(state, recording, monkeypatch):
    import trajectory
    monkeypatch.setattr("sandbox.sandbox_manager.release", AsyncMock())
    original = trajectory.record
    terminals = []

    async def counted(kind, data, **kwargs):
        if kind in {"run.finished", "run.interrupted"}:
            terminals.append(kwargs["event_id"])
        return await original(kind, data, **kwargs)
    monkeypatch.setattr(trajectory, "record", counted)
    for index, order in enumerate(itertools.permutations(OPERATIONS)):
        session_id = f"order-{index}"
        await add_session(session_id)
        await create_user_message(session_id, "Work", user_id="u1")
        ticket = await runs.start_run(session_id, "u1")
        deleted = False
        for operation in order:
            try:
                await _apply(operation, session_id, ticket)
            except (LookupError, ValueError):
                # Only a deleted session refuses the operations that follow.
                assert deleted, (order, operation)
            deleted = deleted or operation == "delete"
        facts = [event_id for event_id in terminals if event_id.endswith(ticket.run_id)]
        assert len(facts) == (1 if recording else 0), (order, facts)
        assert (await read(SessionExecution, session_id)).run_id is None, order
        # Whichever path ended the run, this process no longer keeps its start time.
        assert ticket.run_id not in runtime._trace_run_started, order


@pytest.mark.parametrize("ending", ["error", "cancelled"])
async def test_a_run_ended_by_an_error_records_its_end_after_its_step_and_tool_facts(
        state, loop_harness, emitted, monkeypatch, ending):
    """The release or preservation that ends a run records its terminal fact; the step it left open ends first.

    ``error``: an unexpected error after the attempt's tool settled escapes
    the step before its ``step.finished`` (``_on_run_error``). ``cancelled``:
    the run's task is cancelled while its tool runs (``_on_run_cancelled``).
    """
    from pydantic import BaseModel
    from tool.framework.tool import ToolResult, define_tool

    class LabelArgs(BaseModel):
        label: str

    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "true")
    monkeypatch.delenv("TRAJECTORY_RECORD_USER_IDS", raising=False)
    running, hold = asyncio.Event(), asyncio.Event()

    async def effect(args, ctx):
        running.set()
        if ending == "cancelled":
            await hold.wait()
        return ToolResult(title="effect", output="done")
    loop_harness.tools["effect"] = define_tool("effect", description="test only", parameters=LabelArgs,
                                               execute=effect, sandbox_required=False)

    async def stream(**kwargs):
        yield {"type": "tool_call", "tool": next(iter(kwargs["tools"])), "call_id": "effect-call",
               "invalid": False, "args": {"label": "work"}}
        yield {"type": "finish", "reason": "tool_calls", "usage": {}}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", stream)
    if ending == "error":
        attempt = loop_harness.loop._attempt_provider_step

        async def failing_after_the_tool(*args, **kwargs):
            await attempt(*args, **kwargs)
            raise RuntimeError("lost after the tool settled")
        monkeypatch.setattr(loop_harness.loop, "_attempt_provider_step", failing_after_the_tool)
    await create_user_message("s1", "Use the tool", user_id="u1")
    run = asyncio.create_task(loop_harness.loop.run_loop("s1", user_id="u1"))
    await asyncio.wait_for(running.wait(), timeout=10)
    if ending == "cancelled":
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        assert await asyncio.wait_for(run, timeout=10) is None

    [started] = facts(emitted, "run.started")
    own = [fact for fact in emitted if fact.get("run_id") == started["run_id"]
           and fact["type"].split(".")[0] in ("run", "step", "tool", "request")]
    kinds = [fact["type"] for fact in own]
    assert kinds[-1] == "run.finished" and kinds.count("run.finished") == 1, kinds
    status = "failed" if ending == "error" else "cancelled"
    assert own[-1]["data"]["status"] == status
    assert [(fact["data"]["status"], fact["data"].get("reason")) for fact in own if fact["type"] == "step.finished"] == [
        (status, "run_ended_before_step_result")]
    assert "tool.finished" in kinds


async def test_a_run_whose_setup_fails_leaves_no_run_or_trace_binding_in_its_task(state, monkeypatch):
    from agent import driver, loop
    from trajectory import current

    async def broken_trace(_ticket):
        raise RuntimeError("trace setup unavailable")

    monkeypatch.setattr(runtime, "get_run_trace", broken_trace)
    assert runtime.current_run.get() is None and current() is None
    with pytest.raises(RuntimeError, match="trace setup unavailable"):
        await loop.run_loop("s1", user_id="u1")
    assert runtime.current_run.get() is None and current() is None
    assert driver.current_run_fence() is None
    assert (await read(SessionExecution, "s1")).run_id is None
    state = await driver.get_driver_state("s1")
    assert runtime.utc(state.lease_expires_at) <= runtime.now()


async def test_run_start_times_are_bounded_and_taken_by_terminal_paths_that_record_nothing(monkeypatch):
    from collections import OrderedDict

    starts = OrderedDict()
    monkeypatch.setattr(runtime, "_trace_run_started", starts)
    for index in range(runtime._RUN_STARTS_LIMIT + 2):
        runtime._remember_run_start(f"run-{index}")
    assert len(starts) == runtime._RUN_STARTS_LIMIT == 10_000
    assert next(iter(starts)) == "run-2"  # the oldest went first
    runtime._remember_run_start("run-2")
    assert next(reversed(starts)) == "run-2" and next(iter(starts)) == "run-3"
    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "false")
    await runtime._record_run_terminal(None, SimpleNamespace(trace_context=None),
                                       runtime.RunTicket("s1", "u1", 0, "run-5"), status="failed")
    assert "run-5" not in starts and len(starts) == runtime._RUN_STARTS_LIMIT - 1


async def test_a_poisoned_mirror_is_ignored_by_recovery_and_cleared_quietly_by_new_input(state, emitted, monkeypatch):
    """The execution row's run copies are written only for processes of the previous release.

    A leftover copy without a live Driver row is no run: recovery leaves the
    session alone, and new input clears it without a second terminal fact.
    """
    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "true")
    await create_user_message("s1", "Work", user_id="u1")
    ticket = await runs.start_run("s1", "u1")
    await runtime.cancel_session("s1", "u1")
    await runs.lease_of(ticket).release()  # The cancelled run stops and lets go of its lease.
    assert len(_terminal_facts(emitted, ticket.run_id)) == 1

    async def poison(lease_until):
        # Rows stopped before this release kept the lease after invalidation, and
        # a restarted process remembers no terminal fact recorded for them.
        monkeypatch.setattr(runtime, "_terminal_runs", runtime._Recent())
        async with database.get_db_session() as db:
            await db.execute(update(SessionExecution).where(SessionExecution.session_id == "s1").values(
                run_id=ticket.run_id, run_generation=ticket.generation, lease_until=lease_until))

    await poison(runtime.now() - PAST)
    await runs.recover_expired()
    execution = await read(SessionExecution, "s1")
    # Nothing of this release reads the copy; the next start or new input overwrites it.
    assert execution.run_id == ticket.run_id and execution.resume_error is None
    assert (await read(Session, "s1")).status == "idle"
    assert not published(state, "session.error")
    assert len(_terminal_facts(emitted, ticket.run_id)) == 1

    await poison(runtime.now() + timedelta(seconds=60))
    await create_user_message("s1", "Next request", user_id="u1")
    assert (await read(SessionExecution, "s1")).run_id is None
    assert len(_terminal_facts(emitted, ticket.run_id)) == 1
    assert await runs.start_run("s1", "u1") is not None


def _terminal_facts(events: list[dict], run_id: str) -> list[dict]:
    return [fact for fact in facts(events, "run.finished", "run.interrupted") if fact.get("run_id") == run_id]


async def test_recovery_isolates_a_failing_candidate(state, monkeypatch):
    await add_session("s3")
    failing = await runs.start_run("s1", "u1")
    healthy = await runs.start_run("s3", "u1")
    await expire_lease("s1")
    await expire_lease("s3")
    real = runtime.waiting_status

    async def broken(db, execution, fallback="idle"):
        if execution.session_id == "s1":
            raise RuntimeError("injected recovery failure")
        return await real(db, execution, fallback)
    monkeypatch.setattr(runtime, "waiting_status", broken)
    await runs.recover_expired()
    # The takeover ended the failing candidate's run before its repair failed
    # (question.runtime.end_expired_run_locked), so no run stays open behind it;
    # its maintenance marker, without the run's facts, waits for the next pass.
    from db.models.agent_driver import AgentDriverState
    failed = await read(SessionExecution, "s1")
    assert (failed.run_id, failed.resume_error) == (None, None)
    marker = await read(AgentDriverState, "s1")
    assert (marker.phase, marker.turn_epoch) == ("finalizing", None)
    assert (await read(SessionExecution, "s3")).run_id is None
    assert (await read(Session, "s3")).status == "error"
    assert healthy.run_id != failing.run_id


async def test_question_expiry_isolates_each_session(state, monkeypatch):
    import question.question as questions
    broken = await ask_in("s3", expires_at=runtime.now() - PAST)
    healthy = await ask_in("s4", expires_at=runtime.now() - PAST)
    real = questions.record_checkpoint

    async def failing(db, row, execution, event_type, data=None):
        if row.session_id == "s3":
            raise RuntimeError("injected expiry failure")
        return await real(db, row, execution, event_type, data)
    monkeypatch.setattr(questions, "record_checkpoint", failing)
    await expire_questions()
    assert (await read(QuestionCheckpoint, broken)).status == "pending"
    assert (await read(QuestionCheckpoint, healthy)).status == "expired"


@pytest.mark.parametrize("failing_phase", ["question expiry", "question resume"])
async def test_tick_phases_run_even_when_another_phase_fails(state, monkeypatch, failing_phase):
    expiring = await ask_in("s3", expires_at=runtime.now() - PAST)
    answered = await ask_in("s4")
    await q.reply(answered, [["Yes"]], "u1")
    started = resumed_runs(monkeypatch)

    async def broken(*_worker):
        raise RuntimeError(f"injected {failing_phase} failure")
    if failing_phase == "question expiry":
        monkeypatch.setattr("question.continuation.expire_questions", broken)
    else:
        monkeypatch.setattr(QuestionContinuationWorker, "_resume_answered", broken)
    await sweep()
    assert started == ([] if failing_phase == "question resume" else ["s4"])
    expected = "pending" if failing_phase == "question expiry" else "expired"
    assert (await read(QuestionCheckpoint, expiring)).status == expected


@pytest.mark.parametrize("restarted", [False, True], ids=["same-process", "after-restart"])
@pytest.mark.parametrize("second_run", ["regenerate", "plan_accept"])
async def test_two_completed_runs_in_one_turn_finish_cleanly_with_one_turn_finished(
        state, emitted, monkeypatch, second_run, restarted):
    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "true")
    prompt = await create_user_message("s1", "Write a plan", user_id="u1")
    first = await runs.start_run("s1", "u1")
    with acting_as(first):
        reply = await create_assistant_message("s1", prompt.id, user_id="u1")
    await runs.finish_run(first, completed=True)
    if restarted:
        # A deploy between the two runs: this process remembers no earlier fact
        # of the turn, while the worker already holds turn_finish for it.
        monkeypatch.setattr(runtime, "_terminal_runs", runtime._Recent())
        monkeypatch.setattr(runtime, "_finished_turns", runtime._Recent())
    if second_run == "regenerate":
        await delete_messages_from("s1", reply.id, user_id="u1")
    else:
        await create_user_message("s1", "The plan has been approved. Execute the plan",
                                  synthetic=True, user_id="u1")
    second = await runs.start_run("s1", "u1")
    await runs.finish_run(second, completed=True)

    assert (await read(SessionExecution, "s1")).run_id is None
    assert (await read(Session, "s1")).status == "idle"
    assert not published(state, "session.error")
    finished_runs = facts(emitted, "run.finished")
    assert {fact["run_id"] for fact in finished_runs} == {first.run_id, second.run_id}
    assert {fact["turn_id"] for fact in finished_runs} == {prompt.id}
    turn_finished = facts(emitted, "turn.finished")
    assert {fact["turn_id"] for fact in turn_finished} == {prompt.id}
    # One fact per turn: a restarted process may repeat it under the same event id,
    # of which the worker keeps the first copy.
    assert len({fact["event_id"] for fact in turn_finished}) == 1
    if not restarted:
        assert len(turn_finished) == 1


class AfterCommitEmitter:
    """Stands in for the spool emitter: a fact leaves only when its transaction commits."""

    def __init__(self, *, available: bool):
        self.available = available
        self.calls: list[tuple[str, bool]] = []
        self.delivered: list[str] = []

    async def record(self, kind, data, *, context=None, db=None, **ids):
        self.calls.append((kind, db is not None))
        if context is None or not self.available:
            return None  # An unavailable emitter drops the fact and never raises.
        if db is None:
            self.delivered.append(kind)
        else:
            db.sync_session.info.setdefault("fixture_pending_facts", []).append(kind)
        return None

    def committed(self, session):
        if not session.in_nested_transaction():
            self.delivered.extend(session.info.pop("fixture_pending_facts", ()))

    def rolled_back(self, session, previous_transaction):
        if not previous_transaction.nested:
            session.info.pop("fixture_pending_facts", None)


@pytest.fixture(params=[True, False], ids=["emitter-available", "emitter-failing"])
def emitter(request, state, monkeypatch):
    import trajectory
    sink = AfterCommitEmitter(available=request.param)
    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "true")
    monkeypatch.setattr(trajectory, "record", sink.record)
    event.listen(SyncSession, "after_commit", sink.committed)
    event.listen(SyncSession, "after_soft_rollback", sink.rolled_back)
    yield sink
    event.remove(SyncSession, "after_commit", sink.committed)
    event.remove(SyncSession, "after_soft_rollback", sink.rolled_back)


RUNTIME_FACTS = {"turn.started", "run.started", "run.finished", "run.interrupted", "run.cancel_requested",
                 "turn.finished", "question.asked", "question.resolved", "question.cancelled",
                 "part.committed", "tool.finished", "input.injected"}


async def test_transitions_emit_only_committed_facts_and_ignore_emitter_failures(state, emitter):
    # ask, reply and apply
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    assert await apply_answers("s1", "u1") == 0
    assert (await read(Part, "p1")).data["status"] == "completed"
    # start and finish
    resumed = await runs.start_run("s1", "u1", expected_generation=0)
    await runs.finish_run(resumed, completed=True)
    assert (await read(Session, "s1")).status == "idle"
    # recover, then cancel
    await runs.start_run("s1", "u1")
    await expire_lease()
    await runs.recover_expired()
    assert (await read(Session, "s1")).status == "error"
    await runs.start_run("s1", "u1")
    await runtime.cancel_session("s1", "u1")
    execution = await read(SessionExecution, "s1")
    assert execution.run_id is None and execution.generation == 1

    # A rolled back invalidation discards the facts it produced.
    pending = await checkpoint(part_id="p2")
    delivered = list(emitter.delivered)
    with pytest.raises(RuntimeError):
        async with runtime.transaction("s1", "u1", fence=False) as (db, _, execution):
            await runtime.invalidate_locked(db, execution)
            raise RuntimeError("message insert failed")
    assert (await read(QuestionCheckpoint, pending)).status == "pending"
    assert emitter.delivered == delivered

    runtime_calls = [with_db for kind, with_db in emitter.calls if kind in RUNTIME_FACTS]
    assert runtime_calls and all(runtime_calls)  # Every transition fact is bound to its transaction.
    if emitter.available:
        assert {"question.asked", "question.resolved", "input.injected", "run.started", "run.finished",
                "run.interrupted", "run.cancel_requested"} <= set(emitter.delivered)
        assert "question.cancelled" not in emitter.delivered
    else:
        assert emitter.delivered == []


async def test_superseded_run_gets_no_auth_prompt_and_its_late_job_result_is_flagged(state, emitted, monkeypatch):
    from notifications import events
    from trajectory.jobs import record_job_in_tx
    monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "true")
    prompts = []

    async def emit(db, **fields):
        prompts.append(fields["kind"])
    monkeypatch.setattr(events, "emit", emit)
    account = SimpleNamespace(id=uuid4().hex, workspace_id="w1", platform="douyin")
    await create_user_message("s1", "Publish the clip", user_id="u1")
    ticket = await runs.start_run("s1", "u1")
    submitted = await runtime.get_run_trace(ticket)
    job_id = uuid4().hex
    async with database.get_db_session() as db:
        await events.auth_blocked(db, account, session_id="s1", user_id="u1")
        db.add(VideoJob(id=job_id, user_id="u1", session_id="s1", kind="segment", idempotency_key=job_id,
                        status="in_progress", model="fixture", attempt=1,
                        request_data={"_trajectory_context": submitted.to_dict()}, result_data={},
                        created_at=runtime.now(), updated_at=runtime.now()))
    assert prompts == ["platform_auth_expired"]

    await create_user_message("s1", "Never mind", user_id="u1")
    async with database.get_db_session() as db:
        await events.auth_blocked(db, account, session_id="s1", user_id="u1")
    assert prompts == ["platform_auth_expired"]  # The superseded run is not interrupted for auth.
    async with database.get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        job.status = "completed"
        await record_job_in_tx(db, job)
    late = facts(emitted, "operation.late_result")
    assert [fact["data"]["original_run_id"] for fact in late] == [ticket.run_id]
