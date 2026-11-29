"""Lock contention on the question and approval paths the interaction hooks run in.

Two concurrent answers, an answer against a cancellation, an answer and its
application against a Task pause, two workers applying one answer, and two
concurrent approvals. Each race holds the first side inside its transaction,
after its first locks, until the second side has started and is blocked on a
lock (or finished, if it needs none), then lets the first go; every race runs
in both orders. A lock-order inversion between the two sides shows up as
PostgreSQL's deadlock error or as the time limit; each case then checks the
outcome is one of the serial ones.

Run against PostgreSQL with ASSISTANT_TEST_DATABASE_URL (a local
openbox_assistant_test* database). There the process-local Session guard is
replaced by a no-op, so only database row locks serialize the two sides, as
for two API workers. On the default SQLite file each case still runs,
serialized by the guard and BEGIN IMMEDIATE.
"""
import asyncio
import os
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select

from assistant.control import accept_control_command
from assistant.policy import AssistantError
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.assistant import AssistantCommand, AssistantTask
from db.models.message import Message
from db.models.part import Part
from db.models.question import QuestionCheckpoint, SessionExecution
from question import question as q, runtime
from question.continuation import apply_answers
from tests.unit.test_assistant_foundation import accounts, assistant_database  # noqa: F401
from tests.unit.test_assistant_permissions import call, register  # noqa: F401
from tests.unit.test_assistant_requests import pending, signing_key  # noqa: F401

POSTGRES = (os.environ.get("ASSISTANT_TEST_DATABASE_URL") or "").startswith("postgresql")
#: How long the second side gets to start and block before the first is let go.
SETTLE = 0.4
LIMIT = 30


@pytest.fixture(autouse=True)
def separate_workers(monkeypatch):
    """On PostgreSQL only row locks may serialize the two sides (two API workers share no asyncio lock)."""
    if POSTGRES:
        @asynccontextmanager
        async def no_guard(_session_id):
            yield
        monkeypatch.setattr(runtime, "session_exposure_lock", no_guard)


class Held:
    """Keeps the first matching call of ``owner.name`` waiting, inside its caller's transaction."""

    def __init__(self, monkeypatch, owner, name, when=lambda *args, **kwargs: True):
        self.entered, self.release, self.used = asyncio.Event(), asyncio.Event(), False
        original = getattr(owner, name)

        async def held(*args, **kwargs):
            if not self.used and when(*args, **kwargs):
                self.used = True
                self.entered.set()
                await self.release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(owner, name, held)


async def race(first, second, held: Held):
    """``first()`` runs until ``held``; ``second()`` starts and blocks; then ``first`` goes on."""
    one = asyncio.ensure_future(first())
    try:
        await asyncio.wait_for(held.entered.wait(), LIMIT)
    except BaseException:
        one.cancel()
        raise
    two = asyncio.ensure_future(second())
    await asyncio.sleep(SETTLE)
    # The second side is waiting for a lock the first holds: the two really contend.
    waited = not two.done()
    held.release.set()
    results = await asyncio.wait_for(asyncio.gather(one, two, return_exceptions=True), LIMIT)
    assert waited, f"the second side did not wait for the first: {results[1]!r}"
    for result in results:
        # A deadlock, a lost lock or a stray error is never one of the serial outcomes.
        if isinstance(result, BaseException) and not isinstance(
                result, (q.QuestionConflict, q.QuestionGone, AssistantError)):
            raise result
    return results


def hold_reply(monkeypatch):
    """A Task question's reply, holding the actor, execution Session and Task locks (before it resolves)."""
    import assistant.requests as requests
    return Held(monkeypatch, requests, "_fresh")


async def question_commands(request_id):
    async with get_db_session() as db:
        return list((await db.scalars(select(AssistantCommand).where(
            AssistantCommand.target_type == "question", AssistantCommand.target_id == request_id))).all())


async def plain_question():
    """A pending question in an ordinary conversation (no Task): the kernel's own reply path."""
    from session import session as sessions
    from session.agent_event_log import (append_message_events_locked, append_part_event_locked,
                                         ensure_surface_seed_locked)
    from db.models.session import Session
    owner, _, workspace = await accounts()
    created = await sessions.create_session(user_id=owner, workspace_id=workspace, title="Plain")
    async with get_db_session() as db:
        session = await db.get(Session, created.id)
        await ensure_surface_seed_locked(db, session)
        message = Message(id=f"m-{created.id}", session_id=created.id, user_id=owner, role="assistant",
                          finish="waiting_input", created_at=runtime.now())
        db.add(message)
        await db.flush()
        part = Part(id=f"p-{created.id}", session_id=created.id, message_id=message.id, user_id=owner, type="tool",
                    data={"id": f"p-{created.id}", "type": "tool", "tool": "question", "status": "running"},
                    created_at=runtime.now())
        db.add(part)
        await db.flush()
        await append_message_events_locked(db, session, message, operation="created", run_fence=None)
        await append_part_event_locked(db, session, part, message, operation="created", run_fence=None)
    with pytest.raises(q.QuestionSuspended) as suspended:
        await q.ask(created.id, [q.Question(question="Choose?", options=[q.QuestionOption(label="Blue"),
                                                                         q.QuestionOption(label="Green")])],
                    {"messageID": message.id, "callID": part.id}, owner)
    return owner, created.id, suspended.value.request_id


# -- Two concurrent answers ----------------------------------------------------


@pytest.mark.parametrize("winner", ["first", "second"])
async def test_two_replies_to_a_task_question_accept_exactly_one(monkeypatch, winner):
    scope, _, request, binding = await pending()
    user = scope["user_id"]
    blue = lambda: q.reply(request.id, [["Blue"]], user, **binding)  # noqa: E731
    green = lambda: q.reply(request.id, [["Green"]], user, **{**binding, "reply_id": "device-2"})  # noqa: E731
    first, second = (blue, green) if winner == "first" else (green, blue)
    results = await race(first, second, hold_reply(monkeypatch))
    receipts = [r for r in results if isinstance(r, dict)]
    assert len(receipts) == 1 and receipts[0]["state"] == "accepted"
    assert [type(r) for r in results if not isinstance(r, dict)] == [q.QuestionConflict]
    assert results[0] is receipts[0]  # the side that held the locks first won
    [command] = await question_commands(request.id)
    async with get_db_session() as db:
        row = await db.get(QuestionCheckpoint, request.id)
    assert row.status == "answered" and row.answers == command.source_ref["decision"]["answers"]
    assert await apply_answers(request.session_id, user) == request.generation


@pytest.mark.parametrize("winner", ["answer", "skip"])
async def test_two_replies_to_an_ordinary_question_accept_exactly_one(monkeypatch, winner):
    owner, session_id, request_id = await plain_question()
    # The kernel's own reply transaction, held once it locked the Session and checked the row.
    import question.question as module
    held = Held(monkeypatch, module, "validate_attachment_ownership")
    answer = lambda: q.reply(request_id, [["Blue"]], owner)  # noqa: E731
    skip = lambda: q.reject(request_id, owner)  # noqa: E731
    first, second = (answer, skip) if winner == "answer" else (skip, answer)
    results = await race(first, second, held)
    assert results[0]["applied"] is True
    assert isinstance(results[1], q.QuestionConflict)
    async with get_db_session() as db:
        row = await db.get(QuestionCheckpoint, request_id)
    assert row.status == ("answered" if winner == "answer" else "rejected")
    assert await apply_answers(session_id, owner) == row.generation


# -- An answer against a cancellation -----------------------------------------


@pytest.mark.parametrize("first_side", ["reply", "cancel"])
async def test_reply_and_cancel_leave_a_cancelled_card_and_no_live_decision(monkeypatch, first_side):
    scope, _, request, binding = await pending()
    user = scope["user_id"]
    reply = lambda: q.reply(request.id, [["Blue"]], user, **binding)  # noqa: E731
    cancel = lambda: runtime.cancel_session(request.session_id, user)  # noqa: E731
    if first_side == "reply":
        results = await race(reply, cancel, hold_reply(monkeypatch))
        assert results[0]["state"] == "accepted" and results[1] is None
        [command] = await question_commands(request.id)
        # The cancellation that followed failed the accepted decision in its own transaction.
        assert command.state == "failed" and command.receipt["error_code"] == "QUESTION_GONE"
    else:
        held = Held(monkeypatch, runtime, "invalidate_locked")
        results = await race(cancel, reply, held)
        assert results[0] is None and isinstance(results[1], (q.QuestionGone, AssistantError))
        assert await question_commands(request.id) == []
    async with get_db_session() as db:
        row = await db.get(QuestionCheckpoint, request.id)
        execution = await db.get(SessionExecution, request.session_id)
    assert row.status == "cancelled" and not row.applied
    assert not execution.resume_pending
    assert await apply_answers(request.session_id, user) is None


# -- An answer and its application against a Task pause --------------------------


async def _pause(scope, task_id):
    async with get_db_session() as db:
        revision = (await db.get(AssistantTask, task_id)).control_revision
    return await accept_control_command(**scope, task_id=task_id, idempotency_key="pause-race",
                                        action="pause", expected_revision=revision, expected_run=None)


def hold_pause(monkeypatch):
    """A pause, holding the actor, main Session, execution Session and Task locks (before the Driver rows)."""
    import assistant.control as control
    return Held(monkeypatch, control, "session_tree_locked")


@pytest.mark.parametrize("first_side", ["reply", "pause"])
async def test_reply_and_pause_never_apply_an_answer_to_a_paused_task(monkeypatch, first_side):
    scope, created, request, binding = await pending()
    user = scope["user_id"]
    reply = lambda: q.reply(request.id, [["Blue"]], user, **binding)  # noqa: E731
    pause = lambda: _pause(scope, created["task_id"])  # noqa: E731
    if first_side == "reply":
        results = await race(reply, pause, hold_reply(monkeypatch))
        assert results[0]["state"] == "accepted" and results[1]["action"] == "pause"
    else:
        results = await race(pause, reply, hold_pause(monkeypatch))
        assert results[0]["action"] == "pause"
        # A paused Task refuses new replies (assistant.scheduling.require_runnable_locked).
        assert isinstance(results[1], AssistantError) and results[1].code == "ASSISTANT_TASK_HELD"
    # Whatever was saved waits: the hold at answer apply keeps it unapplied.
    assert await apply_answers(request.session_id, user) is None
    async with get_db_session() as db:
        row = await db.get(QuestionCheckpoint, request.id)
        execution = await db.get(SessionExecution, request.session_id)
    assert not row.applied
    assert execution.resume_pending == (first_side == "reply")
    commands = await question_commands(request.id)
    assert [c.state for c in commands] == (["accepted"] if first_side == "reply" else [])


@pytest.mark.parametrize("first_side", ["apply", "pause"])
async def test_apply_and_pause_apply_the_answer_only_before_the_pause(monkeypatch, first_side):
    scope, created, request, binding = await pending()
    user = scope["user_id"]
    receipt = await q.reply(request.id, [["Blue"]], user, **binding)
    apply = lambda: apply_answers(request.session_id, user)  # noqa: E731
    pause = lambda: _pause(scope, created["task_id"])  # noqa: E731
    if first_side == "apply":
        # Held once it locked the execution Session, before it locks the Task (the answer-time hold check).
        import assistant.scheduling as scheduling
        held = Held(monkeypatch, scheduling, "held_task_locked", when=lambda *a, **k: k.get("lock") is True)
        results = await race(apply, pause, held)
        assert results[0] == request.generation and results[1]["action"] == "pause"
    else:
        results = await race(pause, apply, hold_pause(monkeypatch))
        assert results[0]["action"] == "pause" and results[1] is None
    async with get_db_session() as db:
        row = await db.get(QuestionCheckpoint, request.id)
        command = await db.get(AssistantCommand, receipt["command_id"])
        execution = await db.get(SessionExecution, request.session_id)
    assert row.applied == (first_side == "apply")
    assert command.state == ("applied" if first_side == "apply" else "accepted")
    # Applied, the turn is queued to resume; held, the answer waits for the resume.
    assert execution.resume_pending


# -- Two workers applying one answer ---------------------------------------------


async def test_two_workers_apply_one_task_answer_once(monkeypatch):
    scope, _, request, binding = await pending()
    user = scope["user_id"]
    receipt = await q.reply(request.id, [["Blue"]], user, **binding)

    async def changes():
        async with get_db_session() as db:
            events = (await db.scalars(select(AgentEvent.payload).where(
                AgentEvent.session_id == request.session_id, AgentEvent.kind == "assistant.request.changed"))).all()
        return len([payload for payload in events if payload.get("request_id") == request.id])
    before = await changes()
    import assistant.scheduling as scheduling
    held = Held(monkeypatch, scheduling, "held_task_locked", when=lambda *a, **k: k.get("lock") is True)
    apply = lambda: apply_answers(request.session_id, user)  # noqa: E731
    results = await race(apply, apply, held)
    # The second worker finds the row applied: it applies nothing and reports the same turn to resume.
    assert results == [request.generation, request.generation]
    async with get_db_session() as db:
        command = await db.get(AssistantCommand, receipt["command_id"])
        part = await db.get(Part, request.tool["callID"])
    assert command.state == "applied" and part.data["status"] == "completed"
    assert await changes() == before + 1  # one "question.applied" change, not two


# -- Two concurrent approvals ------------------------------------------------------


@pytest.mark.parametrize("winner", ["first", "second"])
async def test_two_approvals_of_a_task_permission_accept_exactly_one(monkeypatch, call, winner):
    from permission import permission as permissions
    request, binding = await register(call)
    user = call.lease.user_id
    once = lambda: permissions.reply(request.id, "once", user_id=user, **binding)  # noqa: E731
    deny = lambda: permissions.reply(request.id, "reject", user_id=user,  # noqa: E731
                                     **{**binding, "reply_id": "another-device"})
    first, second = (once, deny) if winner == "first" else (deny, once)
    import assistant.permission_requests as approvals
    # Held once the reply locked the actor, execution Session and Task, before it records a decision.
    held = Held(monkeypatch, approvals, "fresh")
    results = await race(first, second, held)
    assert isinstance(results[0], dict) and results[0]["state"] in {"accepted", "applying"}
    assert isinstance(results[1], AssistantError) and results[1].status == 409
    async with get_db_session() as db:
        commands = (await db.scalars(select(AssistantCommand).where(
            AssistantCommand.target_type == "permission", AssistantCommand.target_id == request.id))).all()
    assert [c.idempotency_key for c in commands] == [results[0]["reply_id"]]
