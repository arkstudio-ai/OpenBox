"""Tool approvals in an assistant Task session are question cards bound to the Task.

docs/plans/durable-approvals.md, 助理 Task 会话: the person answers the card or
says "好"/"不行" in the assistant's conversation (allow once / reject); the
assistant never answers for them; "always" is remembered for the Task's project.
"""
import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from agent.hooks import ToolHooks
from assistant.policy import AssistantError
from bus import bus
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.assistant import AssistantCommand, AssistantTask
from db.models.part import Part
from db.models.permission import PermissionRule
from db.models.question import QuestionCheckpoint, SessionExecution
from db.models.session import Session
from models.message import ToolPartData
from permission import permission as permissions
from permission.permission import Rule
from question import approvals, question as q, runtime
from question.continuation import apply_answers
from session.session import create_assistant_message, save_part
from tests.support import runs
from tests.unit.test_assistant_foundation import assistant_database  # noqa: F401
from tests.unit.test_assistant_steering import running
from tool.framework.tool import ToolContext

ARGS = {"file_path": "review/report.txt"}


@pytest.fixture
async def call(monkeypatch):
    monkeypatch.setattr(permissions, "_approved", {})
    monkeypatch.setattr(permissions, "_loaded_users", set())
    monkeypatch.setattr(approvals, "POLL_SECONDS", 0.02)
    from core.config import get_config
    monkeypatch.setattr(get_config(), "jwt_secret", "assistant-permission-test-only")
    args, created, lease, batch = await running()
    ticket = await runtime.start_run(lease.session_id, lease.user_id, driver_lease=lease)
    fence = (lease.session_id, lease.run_id, lease.generation)
    message = await create_assistant_message(lease.session_id, batch.messages[0].id, agent="build",
        model_id="test/model", user_id=lease.user_id, run_fence=fence)
    part = ToolPartData(session_id=lease.session_id, message_id=message.id, tool="read", status="running",
        input=ARGS)
    await save_part(part, is_new=True, user_id=lease.user_id, run_fence=fence)
    async with get_db_session() as db:
        task = await db.scalar(select(AssistantTask).where(AssistantTask.execution_session_id == lease.session_id))
    ctx = ToolContext(session_id=lease.session_id, user_id=lease.user_id, message_id=message.id,
        part_id=part.id, run_id=lease.run_id, run_generation=lease.generation, project_id=task.project_id)
    hooks = ToolHooks(session_id=lease.session_id, user_id=lease.user_id,
                      config_rules=[Rule(permission="read", pattern="*", action="ask")])
    yield SimpleNamespace(lease=lease, ticket=ticket, ctx=ctx, part=part, task=task, hooks=hooks,
        scope={key: args[key] for key in ("user_id", "workspace_id", "main_id")})
    await lease.release(session_status="idle", ending=runtime.RunEnd(ticket))


def authorize(call, ctx=None):
    """The Task run's call, waiting on its approval card in its own task."""
    token = runtime.current_run.set(call.ticket)
    try:
        return asyncio.create_task(call.hooks.authorize_tool("read", ARGS, ctx=ctx or call.ctx))
    finally:
        runtime.current_run.reset(token)


async def card(call, waiting, *, seen=()):
    """The approval card ``waiting`` asks on (one not in ``seen``)."""
    for _ in range(500):
        pending = [row for row in await q.list_pending(call.lease.user_id)
                   if (row.questions[0].detail or {}).get("kind") == approvals.KIND and row.id not in seen]
        if pending:
            return await q.get_request(pending[0].id, call.lease.user_id)
        assert not waiting.done(), waiting.result()
        await asyncio.sleep(0.01)
    pytest.fail("no approval card appeared")


def on_card(request):
    return {"reply_id": "approval-reply-1", "expected_request_revision": request.assistant["request_revision"],
            "options_hash": request.assistant["options_hash"], "source_ref": {"kind": "card"}}


@pytest.mark.parametrize("action", [approvals.ONCE, approvals.ALWAYS])
async def test_a_task_call_asks_on_a_card_bound_to_its_task(call, action):
    waiting = authorize(call)
    request = await card(call, waiting)
    assert request.assistant["task_id"] == call.task.id
    await q.reply(request.id, [[dict(approvals.OPTIONS)[action]]], call.lease.user_id, **on_card(request))
    assert await waiting is None
    async with get_db_session() as db:
        row = await db.get(QuestionCheckpoint, request.id)
        command = await db.scalar(select(AssistantCommand).where(AssistantCommand.target_id == request.id))
        rules = [(rule.project_id, rule.permission, rule.pattern)
                 for rule in await db.scalars(select(PermissionRule))]
    assert row.applied and command.state == "applied"
    # Remembered for the Task's project, with the scope the card showed.
    always = request.questions[0].detail["always"]
    assert rules == ([(call.task.project_id, "read", pattern) for pattern in always]
                     if action == approvals.ALWAYS else [])


async def test_the_assistant_cannot_answer_an_approval_card(call):
    from assistant.request_answers import answerable
    waiting = authorize(call)
    request = await card(call, waiting)
    async with get_db_session() as db:
        row = await db.get(QuestionCheckpoint, request.id)
        reason, _ = await answerable(db, row, await db.get(Session, row.session_id))
    assert reason is not None
    with pytest.raises(AssistantError):
        await q.reply(request.id, [["允许一次"]], call.lease.user_id, reply_id="assistant-reply-1",
                      expected_request_revision=request.assistant["request_revision"],
                      options_hash=request.assistant["options_hash"],
                      source_ref={"kind": "assistant", "session_id": call.scope["main_id"]})
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)


# -- The run dies (durable-approvals.md, 运行死了) ----------------------------------------
# Recovery is the real one: the Driver lease lapses, ``recover_expired`` repairs the turn and
# parks the card (its countdown goes), and the continuation worker's ``apply_answers`` applies it.


async def die(call, waiting):
    """The run's process is gone: its waiter stops, nothing of it writes again, and its lease lapses."""
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    runtime.current_run.set(None)
    await call.lease.stop_monitor()
    await runs.expire_lease(call.lease.session_id)


async def outcome(call, request_id):
    async with get_db_session() as db:
        row = await db.get(QuestionCheckpoint, request_id)
        session = await db.get(Session, call.lease.session_id)
        execution = await db.get(SessionExecution, call.lease.session_id)
        command = await db.scalar(select(AssistantCommand).where(AssistantCommand.target_id == request_id))
        part = await db.get(Part, call.part.id)
    return SimpleNamespace(card=(row.status, row.applied), grant=row.continuation.get("grant"),
                           deadline=(row.continuation["live_deadline"], row.questions[0]["detail"]["live_deadline"]),
                           session=session.status, resume_error=execution.resume_error,
                           command=command and (command.state, command.receipt.get("error_code")),
                           part=(part.data["status"], part.data.get("title")))


def allowed(state):
    """The call got "allowed, not executed yet" and keeps a one-use grant; the Task's decision applied."""
    assert state.card == ("answered", True)
    assert state.command == ("applied", None)
    assert state.part == ("completed", approvals.ALLOWED_TITLE)
    assert state.grant["consumed_by"] is None and state.grant["input"] == ARGS
    assert state.session != "error" and state.resume_error is None


async def test_a_card_whose_run_died_before_the_answer_waits_and_then_applies(call):
    """Recovery parks the card and tells the clients; an answer on the card as first shown still applies."""
    updates = []
    unsubscribe = bus.subscribe("question.updated", lambda event: updates.append(event["data"]))
    try:
        waiting = authorize(call)
        request = await card(call, waiting)
        await die(call, waiting)
        await runs.recover_expired()
    finally:
        unsubscribe()
    parked = await outcome(call, request.id)
    assert (parked.card, parked.deadline, parked.session) == (("pending", False), (None, None), "waiting_input")
    assert parked.part == ("waiting_input", "Waiting for your answer")
    # The clients' copy loses its countdown and keeps its binding (and with it the reply a client may send).
    [shown] = [update for update in updates if update["id"] == request.id]
    assert (shown["status"], shown["questions"][0]["detail"]["live_deadline"]) == ("pending", None)
    assert shown["assistant"] == request.assistant
    await q.reply(request.id, [["允许一次"]], call.lease.user_id, **on_card(request))
    assert await apply_answers(call.lease.session_id, call.lease.user_id) is not None
    allowed(await outcome(call, request.id))


async def test_an_answer_given_while_the_run_is_dead_applies_after_recovery(call):
    """The person answers the card they still see (countdown and all) before recovery parks it."""
    waiting = authorize(call)
    request = await card(call, waiting)
    await die(call, waiting)
    await q.reply(request.id, [["允许一次"]], call.lease.user_id, **on_card(request))
    await runs.recover_expired()
    parked = await outcome(call, request.id)
    # Parking took the countdown away; it did not change what the person decided on.
    assert (parked.card, parked.deadline, parked.command) == (("answered", False), (None, None), ("accepted", None))
    assert (await q.get_request(request.id, call.lease.user_id)).assistant == request.assistant
    assert await apply_answers(call.lease.session_id, call.lease.user_id) is not None
    allowed(await outcome(call, request.id))


async def test_an_answer_given_live_applies_after_the_run_lost_its_lease(call, monkeypatch):
    """The answer lands in another worker (no local wake) and the waiter stalls past its lease."""
    monkeypatch.setattr(approvals, "POLL_SECONDS", 5)

    class NoLocalWake(dict):
        def get(self, *_args):
            return None

    monkeypatch.setattr(approvals, "_wakers", NoLocalWake())
    waiting = authorize(call)
    request = await card(call, waiting)
    await q.reply(request.id, [["允许一次"]], call.lease.user_id, **on_card(request))
    runtime.current_run.set(None)
    await call.lease.stop_monitor()
    await runs.expire_lease(call.lease.session_id)
    await runs.recover_expired()
    # The stalled waiter wakes after recovery took the session: its fences fail and the answer waits.
    dict.__getitem__(approvals._wakers, request.id).set()
    with pytest.raises(runtime.RunRevoked):
        await waiting
    assert (await outcome(call, request.id)).card == ("answered", False)
    assert await apply_answers(call.lease.session_id, call.lease.user_id) is not None
    allowed(await outcome(call, request.id))


async def test_permission_requests_of_the_previous_release_are_closed_once(call, monkeypatch):
    from assistant import events
    from session.agent_event_log import append_agent_event_locked
    monkeypatch.setattr(events, "_legacy_permissions_closed", False)
    asked = {}
    async with runtime.transaction(call.lease.session_id, call.lease.user_id, fence=False) as (db, session, _):
        for name in ("open", "accepted", "applied"):
            event = await append_agent_event_locked(db, session, kind="assistant.permission.asked",
                payload={"binding": {"task_id": call.task.id}, "request": {"tool": "read"}},
                idempotency_key=f"old-permission-asked:{name}")
            asked[name] = event.id
        # One decision the old release had not applied yet, one it applied ("拒绝").
        for name, state in (("accepted", "accepted"), ("applied", "applied")):
            db.add(AssistantCommand(id=f"old-decision-{name}", actor_user_id=call.lease.user_id,
                workspace_id=call.scope["workspace_id"], assistant_session_id=call.scope["main_id"],
                idempotency_key=f"old-reply-{name}", action="request_reply", target_type="permission",
                target_id=asked[name], payload_digest="0" * 64, source_ref={"kind": "card"}, state=state,
                receipt={"state": state}, created_at=runtime.now(), updated_at=runtime.now()))
    locked = []
    lock_fenced = events.lock_fenced

    async def counted(db, session_id, user_id):
        locked.append(session_id)
        return await lock_fenced(db, session_id, user_id)

    monkeypatch.setattr(events, "lock_fenced", counted)
    # The undecided request closes; the decision not yet applied fails; the decided requests keep their events.
    assert await events.close_legacy_permission_requests() == 2
    assert len(locked) == 1
    assert await events.close_legacy_permission_requests() == 0
    monkeypatch.setattr(events, "_legacy_permissions_closed", False)  # the next process start
    assert await events.close_legacy_permission_requests() == 0
    assert len(locked) == 1
    async with get_db_session() as db:
        closed = (await db.scalars(select(AgentEvent).where(AgentEvent.kind == "assistant.permission.closed"))).all()
        changed = (await db.scalars(select(AgentEvent).where(AgentEvent.kind == "assistant.request.changed"))).all()
        accepted = await db.get(AssistantCommand, "old-decision-accepted")
        applied = await db.get(AssistantCommand, "old-decision-applied")
    assert [(event.payload["request_id"], event.payload["reason"]) for event in closed] == [(asked["open"], "gone")]
    assert [event.payload["request_id"] for event in changed
            if event.payload.get("request_kind") == "permission"] == [asked["open"]]
    assert (accepted.state, accepted.receipt["error_code"], accepted.receipt["retryable"]) == (
        "failed", "PERMISSION_GONE", False)
    assert (applied.state, applied.receipt) == ("applied", {"state": "applied"})
