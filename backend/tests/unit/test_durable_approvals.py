"""Permission approvals as durable question cards (docs/plans/durable-approvals.md, 验收).

The live rows run a waiting call in this process on the migration-backed
question fixture (``test_durable_questions.state``); a lost process is a
cancelled waiter whose Driver lease then lapses. One row kills a real worker
process while its call waits (``test_kernel_process_death.killed_worker``).
"""
import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

import db.base as database
import permission.permission as permission_mod
from agent.hooks import ToolHooks
from bus import bus
from bus.events import QUESTION_REPLIED
from db.models.part import Part
from db.models.permission import PermissionRule
from db.models.question import QuestionCheckpoint, SessionExecution
from db.models.session import Session
from permission.permission import Rule
from question import approvals, question as q, runtime
from question.continuation import apply_answers, expire_questions
from tests.support import runs
from tests.unit.test_durable_questions import read, state  # noqa: F401
from tests.unit.test_kernel_process_death import _expire_driver, killed_worker  # noqa: F401
from tool.framework.tool import ToolContext

ARGS = {"command": "echo ok"}
ASK = [Rule(permission="bash", pattern="*", action="ask")]
#: The waiter's fallback poll as shipped; ``_fresh_grants`` shortens it for the rows below.
SHIPPED_POLL_SECONDS = approvals.POLL_SECONDS


@pytest.fixture(autouse=True)
def _fresh_grants(monkeypatch):
    permission_mod._approved.clear()
    permission_mod._loaded_users.clear()
    # Without the bus a waiter only polls its card; poll often.
    monkeypatch.setattr(approvals, "POLL_SECONDS", 0.02)
    yield
    permission_mod._approved.clear()
    permission_mod._loaded_users.clear()


def hooks(session_id="s1"):
    return ToolHooks(session_id=session_id, user_id="u1", config_rules=ASK)


def context(part_id, session_id="s1", project_id="p1"):
    return ToolContext(session_id=session_id, user_id="u1", project_id=project_id,
                       message_id=f"m-{part_id}", part_id=part_id)


async def call(part_id, session_id="s1"):
    """A running tool call the model made, as the processor writes it before authorizing."""
    from session import transcript_writer
    async with database.get_db_session() as db:
        owner = await db.get(Session, session_id)
        await transcript_writer.append(db, owner, transcript_writer.MessageCreated(
            id=f"m-{part_id}", role="assistant", created_at=runtime.now(),
            parts=(transcript_writer.PartCreated(
                {"id": part_id, "type": "tool", "tool": "bash", "status": "running"}),),
        ))


async def started(session_id="s1", **kwargs):
    ticket = await runs.start_run(session_id, "u1", **kwargs)
    runtime.current_run.set(ticket)
    return ticket


def authorize(part_id, session_id="s1", **kwargs):
    return asyncio.create_task(hooks(session_id).authorize_tool(
        "bash", ARGS, ctx=context(part_id, session_id), **kwargs))


async def card(waiting=None) -> QuestionCheckpoint:
    """The one approval card waiting for the person."""
    for _ in range(500):
        pending = [row for row in await q.list_pending("u1")
                   if (row.questions[0].detail or {}).get("kind") == approvals.KIND]
        if pending:
            assert len(pending) == 1
            return await read(QuestionCheckpoint, pending[0].id)
        if waiting is not None and waiting.done():
            pytest.fail(f"the call finished without asking: {waiting.result()}")
        await asyncio.sleep(0.01)
    pytest.fail("no approval card appeared")


async def answer(row, action):
    if action == approvals.REJECT:
        await q.reject(row.id, "u1")
    else:
        await q.reply(row.id, [[dict(approvals.OPTIONS)[action]]], "u1")


async def rules_saved():
    async with database.get_db_session() as db:
        return [(rule.project_id, rule.execution_space_kind, rule.permission, rule.pattern)
                for rule in await db.scalars(select(PermissionRule))]


async def die(waiting, session_id="s1"):
    """The waiting process is gone: nothing of it writes again, and its lease lapses."""
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    # Recovery runs outside the dead run.
    runtime.current_run.set(None)
    await runs.expire_lease(session_id)
    await runs.recover_expired()


# -- While the run lives ----------------------------------------------------------


@pytest.mark.parametrize("action", [approvals.ONCE, approvals.ALWAYS])
async def test_live_allow_runs_the_same_call_and_always_saves_its_rule_with_the_card(state, action):
    await started()
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)
    detail = row.questions[0]["detail"]
    assert (detail["tool"], detail["patterns"], detail["live_deadline"] is not None) == ("bash", ["echo ok"], True)
    assert row.part_id == "c1" and not row.continuation["live_only"] and row.expires_at is None
    # The waiting call's part is not touched: the conversation reads as it did before cards.
    assert (await read(Part, "c1")).data["status"] == "running"
    await answer(row, action)
    assert await waiting is None
    row = await read(QuestionCheckpoint, row.id)
    assert row.applied and row.status == "answered"
    # The live waiter took the answer; the continuation outbox has nothing left.
    assert not (await read(SessionExecution, "s1")).resume_pending
    assert await apply_answers("s1", "u1") is None
    saved = await rules_saved()
    if action == approvals.ONCE:
        assert saved == []
        assert await hooks().authorize_tool("bash", ARGS, ctx=context("c2"), check_only=True) is not None
    else:
        assert saved == [("p1", "none", "bash", "*")]
        assert await hooks().authorize_tool("bash", ARGS, ctx=context("c2"), check_only=True) is None
        elsewhere = await hooks().authorize_tool("bash", ARGS, ctx=context("c2", project_id="p2"), check_only=True)
        assert elsewhere is not None and elsewhere.metadata["approval_required"]


async def test_live_reject_blocks_the_call(state):
    await started()
    await call("c1")
    ran = []

    async def body(_args, _ctx):
        ran.append(True)

    waiting = asyncio.create_task(hooks().wrap_execute("bash", body, ARGS, context("c1")))
    await answer(await card(waiting), approvals.REJECT)
    result = await waiting
    assert result.title == "Permission rejected" and result.metadata["blocked"] and ran == []
    assert await rules_saved() == []


async def test_live_deadline_expires_the_card_and_expire_questions_leaves_the_call(state, monkeypatch):
    monkeypatch.setattr(approvals, "LIVE_DEADLINE_SECONDS", 0.2)
    await started()
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)
    result = await waiting
    assert result.title == "Permission unavailable" and result.metadata["permission_expired"]
    row = await read(QuestionCheckpoint, row.id)
    assert (row.status, row.applied) == ("expired", True)
    before = (await read(Part, "c1")).data
    await expire_questions()
    assert (await read(Part, "c1")).data == before
    assert any(event == "question.cancelled" and data["id"] == row.id for event, data in state)


async def test_a_waiter_reads_its_card_when_woken_and_otherwise_only_at_the_fallback_poll(monkeypatch):
    """A reply's event wakes the waiter (from this worker, or another one over the Redis bus); between
    wakes it reads the card every ``POLL_SECONDS``, not every second (about 300 reads a card)."""
    monkeypatch.setattr(approvals, "POLL_SECONDS", SHIPPED_POLL_SECONDS)
    reads, status = [], {"now": "pending"}

    async def read_status(row_id):
        reads.append(row_id)
        return status["now"]

    monkeypatch.setattr(approvals, "_status", read_status)
    waiting = asyncio.create_task(approvals._wait("a1", asyncio.Event(), runtime.now() + timedelta(minutes=5)))
    await asyncio.sleep(1.2)
    assert reads == ["a1"]
    status["now"] = "answered"
    bus.publish(QUESTION_REPLIED, {"id": "a1"})
    assert await asyncio.wait_for(waiting, 1) == "answered"
    assert reads == ["a1", "a1"]


async def test_without_a_wake_the_fallback_poll_still_ends_the_wait(monkeypatch):
    """A worker without Redis never hears another worker's reply: the poll alone finds it."""
    monkeypatch.setattr(approvals, "POLL_SECONDS", 0.05)
    status = {"now": "pending"}

    async def read_status(_row_id):
        return status["now"]

    monkeypatch.setattr(approvals, "_status", read_status)
    waiting = asyncio.create_task(approvals._wait("a1", asyncio.Event(), runtime.now() + timedelta(minutes=5)))
    await asyncio.sleep(0.1)
    status["now"] = "rejected"
    assert await asyncio.wait_for(waiting, 1) == "rejected"


async def test_an_answer_saved_by_another_worker_is_applied_by_the_waiter_only(state, monkeypatch):
    # Process B saves the answer while A's run waits: B's continuation worker must not apply it.
    monkeypatch.setattr(approvals, "POLL_SECONDS", 5)
    await started()
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)
    await answer(row, approvals.ONCE)
    assert (await read(SessionExecution, "s1")).resume_pending
    assert await apply_answers("s1", "u1") is None
    assert not (await read(QuestionCheckpoint, row.id)).applied
    approvals._wakers[row.id].set()
    assert await waiting is None
    assert (await read(QuestionCheckpoint, row.id)).applied
    assert (await read(Part, "c1")).data["status"] == "running"


async def test_an_approval_card_cannot_be_folded(state):
    from fastapi import HTTPException

    from api.questions import _question_action
    await started()
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)
    with pytest.raises(HTTPException) as refused:
        await _question_action(q.fold(row.id, "u1"))
    assert (refused.value.status_code, refused.value.detail["code"]) == (409, "QUESTION_NOT_FOLDABLE")
    row = await read(QuestionCheckpoint, row.id)
    assert (row.status, row.expires_at) == ("pending", None) and "folded_at" not in row.continuation
    await answer(row, approvals.ONCE)
    assert await waiting is None


async def test_a_shutdown_leaves_the_card_waiting_for_the_restarted_process(state, monkeypatch):
    from session import status
    ticket = await started()
    await call("c1")
    ctx = context("c1")
    waiting = asyncio.create_task(hooks().authorize_tool("bash", ARGS, ctx=ctx))
    row = await card(waiting)
    monkeypatch.setattr(status, "_shutting_down", True)
    ctx.abort.set()  # session.status.abort_all
    with pytest.raises(q.QuestionSuspended) as suspended:
        await waiting
    assert suspended.value.request_id == row.id
    row = await read(QuestionCheckpoint, row.id)
    assert (row.status, row.applied, row.continuation["live_deadline"]) == ("pending", False, None)
    assert row.questions[0]["detail"]["live_deadline"] is None
    part = (await read(Part, "c1")).data
    assert part["status"] == "waiting_input" and part["metadata"]["question_id"] == row.id
    # The loop ends the interrupted run; its turn waits on the card.
    runtime.current_run.set(None)
    assert await runs.finish_run(ticket, interrupted=True)
    assert (await read(Session, "s1")).status == "waiting_input"
    assert (await read(Part, "c1")).data["status"] == "waiting_input"
    await answer(row, approvals.ONCE)
    generation = await apply_answers("s1", "u1")
    assert generation is not None
    assert (await read(Part, "c1")).data["output"] == approvals.ALLOWED_OUTPUT
    assert (await read(QuestionCheckpoint, row.id)).continuation["grant"]["consumed_by"] is None


@pytest.mark.parametrize("case", ["stop", "nested"])
async def test_an_abort_while_shutting_down_still_ends_a_stopped_or_live_only_card(state, monkeypatch, case):
    from session import status
    ticket = await started()
    await call("c1")
    ctx = context("c1")
    waiting = asyncio.create_task(hooks().authorize_tool("bash", ARGS, ctx=ctx, nested=case == "nested"))
    row = await card(waiting)
    monkeypatch.setattr(status, "_shutting_down", True)
    if case == "stop":
        await runtime.cancel_session("s1", "u1", expected_run_id=ticket.run_id)
    ctx.abort.set()
    assert (await waiting).title == "Permission unavailable"
    assert (await read(QuestionCheckpoint, row.id)).status == "cancelled"


async def test_stop_cancels_the_card_without_a_grant(state):
    ticket = await started()
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)
    await runtime.cancel_session("s1", "u1", expected_run_id=ticket.run_id)
    result = await waiting
    assert result.title == "Permission unavailable"
    assert (await read(QuestionCheckpoint, row.id)).status == "cancelled"
    with pytest.raises(q.QuestionGone):
        await answer(row, approvals.ALWAYS)
    assert await rules_saved() == []


# -- After the run died -----------------------------------------------------------


@pytest.mark.parametrize("action", [approvals.ONCE, approvals.ALWAYS, approvals.REJECT])
async def test_a_dead_runs_card_waits_and_its_answer_resumes_the_turn(state, action):
    await started()
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)
    await die(waiting)
    assert (await read(Session, "s1")).status == "waiting_input"
    part = (await read(Part, "c1")).data
    assert part["status"] == "waiting_input" and part["metadata"]["question_id"] == row.id
    row = await read(QuestionCheckpoint, row.id)
    assert row.status == "pending" and row.questions[0]["detail"]["live_deadline"] is None
    await answer(row, action)
    generation = await apply_answers("s1", "u1")
    assert generation is not None
    part = (await read(Part, "c1")).data
    assert part["status"] == "completed"
    if action == approvals.REJECT:
        assert (part["title"], part["output"]) == (approvals.REJECTED_TITLE, approvals.REJECTED_OUTPUT)
        assert await rules_saved() == []
        return
    assert part["output"] == (approvals.ALWAYS_OUTPUT if action == approvals.ALWAYS else approvals.ALLOWED_OUTPUT)
    assert await rules_saved() == ([("p1", "none", "bash", "*")] if action == approvals.ALWAYS else [])
    await started(expected_generation=generation)
    if action == approvals.ONCE:
        # "Allow once" answered that call: other arguments ask again and leave the grant.
        await call("c-other")
        other = asyncio.create_task(hooks().authorize_tool("bash", {"command": "echo other"},
                                                           ctx=context("c-other")))
        asked = await card(other)
        assert asked.part_id == "c-other"
        await answer(asked, approvals.REJECT)
        assert (await other).title == "Permission rejected"
        assert (await read(QuestionCheckpoint, row.id)).continuation["grant"]["consumed_by"] is None
    # The resumed turn calls again: the grant answers it without a card, once.
    await call("c2")
    assert await authorize("c2") is None
    # A saved "always" rule answers before the grant is looked at.
    assert (await read(QuestionCheckpoint, row.id)).continuation["grant"]["consumed_by"] == (
        None if action == approvals.ALWAYS else "c2")
    await call("c3")
    third = authorize("c3")
    if action == approvals.ALWAYS:
        assert await third is None
    else:
        assert (await card(third)).part_id == "c3"
        # The waiter must not outlive this test's database.
        third.cancel()
        await asyncio.gather(third, return_exceptions=True)


async def test_a_grant_for_a_tool_without_subjects_answers_only_the_same_arguments(state):
    # A tool that declares no subjects asks as a whole: every call has the same checks.
    asks = [Rule(permission="lookup", pattern="*", action="ask")]

    def lookup(part_id, query):
        return asyncio.create_task(ToolHooks(session_id="s1", user_id="u1", config_rules=asks).authorize_tool(
            "lookup", {"query": query}, ctx=context(part_id)))

    await started()
    await call("c1")
    waiting = lookup("c1", "first")
    row = await card(waiting)
    assert [check["patterns"] for check in row.continuation["checks"]] == [["*"]]
    await die(waiting)
    await answer(row, approvals.ONCE)
    await started(expected_generation=await apply_answers("s1", "u1"))
    await call("c2")
    other = lookup("c2", "second")
    asked = await card(other)
    assert asked.part_id == "c2" and asked.continuation["checks"] == row.continuation["checks"]
    await answer(asked, approvals.REJECT)
    assert (await other).title == "Permission rejected"
    await call("c3")
    assert await lookup("c3", "first") is None
    assert (await read(QuestionCheckpoint, row.id)).continuation["grant"]["consumed_by"] == "c3"


async def test_an_answer_the_waiter_could_not_apply_before_losing_its_lease_is_applied_once(state, monkeypatch):
    monkeypatch.setattr(approvals, "POLL_SECONDS", 5)
    await started()
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)
    await answer(row, approvals.ONCE)
    runtime.current_run.set(None)
    await runs.expire_lease()
    await runs.recover_expired()
    approvals._wakers[row.id].set()
    with pytest.raises(runtime.RunRevoked):
        await waiting
    assert not (await read(QuestionCheckpoint, row.id)).applied
    generation = await apply_answers("s1", "u1")
    assert generation is not None
    applied = await read(QuestionCheckpoint, row.id)
    assert applied.applied and (await read(Part, "c1")).data["output"] == approvals.ALLOWED_OUTPUT
    # Delivered again before the turn resumes, the outbox has nothing left to apply.
    assert await apply_answers("s1", "u1") == generation
    assert (await read(QuestionCheckpoint, row.id)).updated_at == applied.updated_at


async def test_a_new_message_supersedes_a_dead_runs_card(state):
    from session.session import create_user_message
    await started()
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)
    await die(waiting)
    await create_user_message("s1", "Never mind", user_id="u1")
    assert (await read(QuestionCheckpoint, row.id)).status == "superseded"
    with pytest.raises(q.QuestionGone):
        await answer(row, approvals.ONCE)
    assert await rules_saved() == []


async def test_a_nested_call_asks_live_and_its_card_ends_with_the_run(state):
    await started()
    await call("c1")
    waiting = authorize("c1", nested=True)
    row = await card(waiting)
    assert row.part_id is None and row.continuation["live_only"]
    await answer(row, approvals.ONCE)
    assert await waiting is None
    waiting = authorize("c1", nested=True)
    row = await card(waiting)
    await die(waiting)
    row = await read(QuestionCheckpoint, row.id)
    assert (row.status, row.applied) == ("cancelled", True)
    assert not (await read(SessionExecution, "s1")).resume_pending
    assert await q.list_pending("u1") == []


async def test_a_sub_agent_card_ends_with_its_run_as_permission_unavailable(state):
    async with database.get_db_session() as db:
        db.add(Session(id="s3", user_id="u1", workspace_id="w1", project_id="p1", parent_id="s1",
                       title="Sub-agent", agent="build", status="idle",
                       created_at=runtime.now(), updated_at=runtime.now()))
    await started("s3")
    await call("c1", "s3")
    waiting = authorize("c1", "s3")
    row = await card(waiting)
    assert row.part_id == "c1" and row.continuation["live_only"]
    await die(waiting, "s3")
    assert (await read(QuestionCheckpoint, row.id)).status == "cancelled"
    part = (await read(Part, "c1")).data
    assert (part["status"], part["title"]) == ("error", approvals.UNAVAILABLE_TITLE)
    assert not (await read(SessionExecution, "s3")).resume_pending


async def _sub_agent(session_id="s3", **fields):
    async with database.get_db_session() as db:
        db.add(Session(id=session_id, user_id="u1", workspace_id="w1", project_id="p1",
                       title="Sub-agent", agent="build", status="idle",
                       created_at=runtime.now(), updated_at=runtime.now(), **fields))


async def test_a_live_only_card_answered_before_its_dead_run_is_recovered_does_not_resume_the_turn(state):
    await _sub_agent(parent_id="s1")
    await started("s3")
    await call("c1", "s3")
    waiting = authorize("c1", "s3")
    row = await card(waiting)
    assert row.continuation["live_only"]
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    runtime.current_run.set(None)
    # The process died; Driver recovery has not run yet when the answer arrives.
    await runs.expire_lease("s3")
    await answer(row, approvals.ONCE)
    assert (await read(SessionExecution, "s3")).resume_pending
    assert await apply_answers("s3", "u1") is None
    row = await read(QuestionCheckpoint, row.id)
    assert (row.status, row.applied) == ("cancelled", True)
    part = (await read(Part, "c1")).data
    assert (part["status"], part["title"]) == ("error", approvals.UNAVAILABLE_TITLE)
    assert not (await read(SessionExecution, "s3")).resume_pending
    await runs.recover_expired()
    assert not (await read(SessionExecution, "s3")).resume_pending
    assert (await read(Session, "s3")).status != "queued"
    assert await rules_saved() == []


async def test_a_partner_sessions_card_only_lives_with_its_run(state):
    # A /v1 partner cannot answer cards: its approval still fails when the run ends.
    await _sub_agent("s4", api_key_id="key-1")
    await started("s4")
    await call("c1", "s4")
    waiting = authorize("c1", "s4")
    row = await card(waiting)
    assert row.part_id == "c1" and row.continuation["live_only"]
    await die(waiting, "s4")
    assert (await read(QuestionCheckpoint, row.id)).status == "cancelled"
    assert (await read(Part, "c1")).data["title"] == approvals.UNAVAILABLE_TITLE


# -- A worker process killed while its call waits --------------------------------


async def _seed_owner():
    from db.models.project import Project
    from db.models.user import User
    from db.models.workspace import Workspace, WorkspaceMember
    async with database.get_db_session() as db:
        db.add(User(id="u1", username="u1", created_at=runtime.now(), updated_at=runtime.now()))
        await db.flush()
        db.add(Workspace(id="w1", name="Test workspace", owner_user_id="u1",
                         created_at=runtime.now(), updated_at=runtime.now()))
        await db.flush()
        # Answering a card requires active membership, as in production.
        db.add(WorkspaceMember(user_id="u1", workspace_id="w1", role="owner", status="active",
                               created_at=runtime.now(), updated_at=runtime.now()))
        await db.flush()
        db.add(Project(id="p1", name="Test project", user_id="u1", workspace_id="w1",
                       created_at=runtime.now(), updated_at=runtime.now()))
        await db.flush()
        db.add(Session(id="s1", user_id="u1", workspace_id="w1", project_id="p1", title="Approval",
                       agent="build", status="idle", created_at=runtime.now(), updated_at=runtime.now()))


async def approval_worker(directory: Path):
    """``test_kernel_process_death`` worker: the run's call waits on its card, and the process dies."""
    from bus import bus
    from tests.unit.test_kernel_process_death import _die, _provider_call
    await _seed_owner()
    await started()
    await call("c1")

    def publish(event, data):
        if event == "question.asked":
            _provider_call(directory, session="s1", card=data["id"])
            _die()

    bus.publish = publish
    await hooks().authorize_tool("bash", ARGS, ctx=context("c1"))


async def test_a_killed_workers_card_is_answered_after_recovery(killed_worker):
    from agent.recovery_service import recover_agent_work_once
    asked = await killed_worker("approval")
    row = await read(QuestionCheckpoint, asked["card"])
    assert row.status == "pending" and row.part_id == "c1"
    await _expire_driver("s1")
    assert (await recover_agent_work_once()).repaired_sessions == 1
    assert (await read(Session, "s1")).status == "waiting_input"
    assert (await read(Part, "c1")).data["status"] == "waiting_input"
    await answer(row, approvals.ONCE)
    generation = await apply_answers("s1", "u1")
    assert (await read(Part, "c1")).data["output"] == approvals.ALLOWED_OUTPUT
    await started(expected_generation=generation)
    await call("c2")
    assert await authorize("c2") is None
