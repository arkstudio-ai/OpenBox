"""Real SQL transactions for human-input lifecycle, not an in-memory mock."""
import asyncio
import importlib
import os
from contextlib import asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import db.base as database
from db.models.message import Message
from db.models.part import Part
from db.models.question import QuestionCheckpoint, SessionExecution
from db.models.session import Session
from question import question as q
from question import runtime
from tests.support import runs
from question.continuation import apply_answers, expire_questions, QuestionContinuationWorker
from tests.support.step_binding import step_binding


@pytest.fixture
async def state(tmp_path, monkeypatch):
    monkeypatch.setattr("session.status._abort_signals", {})
    monkeypatch.setattr("session.status._pending_aborts", {})
    url = os.environ.get("OBX_QUESTION_TEST_DATABASE_URL")
    admin = None
    schema = None
    if url:
        parsed = make_url(url)
        if parsed.host not in {"127.0.0.1", "localhost"} or not (parsed.database or "").startswith("openbox_questions"):
            raise ValueError("Question regressions require an isolated local openbox_questions* database")
        admin = create_async_engine(url)
        schema = f"qtest_{uuid4().hex}"
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
        @asynccontextmanager
        async def separate_worker_lock(_session_id):
            yield
        # Simulate independent workers: only PostgreSQL row locks, not the
        # process-local asyncio lock, can serialize these transactions.
        monkeypatch.setattr(runtime, "session_exposure_lock", separate_worker_lock)
    else:
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'questions.db'}")
    monkeypatch.setattr(database, "_engine", engine)
    monkeypatch.setattr(database, "_session_factory", async_sessionmaker(engine, expire_on_commit=False))
    def migrate(connection):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        # Exercise the shipped migration, not just the ORM's create_all.
        existing = [t for t in database.Base.metadata.sorted_tables
                    if t.name not in {"question_checkpoints", "session_executions", "session_trajectories"}
                    and not t.name.startswith("trajectory_")]
        database.Base.metadata.create_all(connection, tables=existing)
        migration = importlib.import_module("db.migrations.versions.d9e1f3a5b7c2_durable_questions")
        trajectory_migration = importlib.import_module(
            "db.migrations.versions.f6a8c0e2b4d6_session_trajectories")
        retirement = importlib.import_module(
            "db.migrations.versions.d3b5f7a9c1e2_retire_session_trajectories")
        shared_context = importlib.import_module(
            "db.migrations.versions.ph62e3f4a5b6_assistant_shared_context")
        with Operations.context(MigrationContext.configure(connection)):
            # Reconstruct the pre-trajectory cron table before exercising the
            # additive migration. No fixture rows have been inserted yet.
            from alembic import op
            op.drop_column("cron_runs", "trace_context")
            op.drop_column("file_assets", "description_updated_at")
            op.drop_column("file_assets", "description")
            migration.upgrade()
            trajectory_migration.upgrade()
            # The business schema keeps the identity columns; the trajectory
            # tables themselves are retired to their legacy names.
            retirement.upgrade()
            shared_context.upgrade()
        for model in (QuestionCheckpoint, SessionExecution):
            assert {c["name"] for c in inspect(connection).get_columns(model.__tablename__)} == set(model.__table__.columns.keys())
    async with engine.begin() as connection:
        await connection.run_sync(migrate)
        await connection.execute(text("CREATE TABLE kv_store (key VARCHAR(512) PRIMARY KEY, value TEXT NOT NULL, updated_at TIMESTAMP WITH TIME ZONE NOT NULL)"))
    events = []
    monkeypatch.setattr("bus.bus.publish", lambda event, data: events.append((event, data)))
    # With events recorded instead of dispatched, no reply wakes a waiting approval: it only polls its card.
    monkeypatch.setattr("question.approvals.POLL_SECONDS", 0.02)
    async with database.get_db_session() as db:
        from db.models.user import User
        from db.models.workspace import Workspace
        from db.models.project import Project
        db.add_all([User(id=uid, username=uid, created_at=runtime.now(), updated_at=runtime.now()) for uid in ("u1", "u2")])
        await db.flush()
        db.add(Workspace(id="w1", name="Test workspace", owner_user_id="u1", created_at=runtime.now(), updated_at=runtime.now()))
        await db.flush()
        from db.models.workspace import WorkspaceMember
        # Memory commands require an active membership, as in production.
        db.add(WorkspaceMember(user_id="u1", workspace_id="w1", role="owner", status="active",
                               created_at=runtime.now(), updated_at=runtime.now()))
        await db.flush()
        db.add(Project(id="p1", name="Test project", user_id="u1", workspace_id="w1", created_at=runtime.now(), updated_at=runtime.now()))
        await db.flush()
        for sid, user in (("s1", "u1"), ("s2", "u2")):
            db.add(Session(id=sid, user_id=user, workspace_id="w1", project_id="p1", title="Regression test",
                           agent="build", status="idle", created_at=runtime.now(), updated_at=runtime.now()))
    try:
        yield events
    finally:
        # A finished run leaves its suggestions (or title) work running in the
        # background (agent.loop._background_tasks). On PostgreSQL it would still
        # hold row locks in this schema while DROP SCHEMA waits for them: a deadlock.
        from agent import loop
        background = [task for task in loop._background_tasks if not task.done()]
        if background:
            await asyncio.wait(background, timeout=10)
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


async def checkpoint(*, part_id="p1", questions=None, continuation=None, tool="question", expires_at=None):
    from session import transcript_writer
    async with database.get_db_session() as db:
        owner = await db.get(Session, "s1")
        message_id = f"m-{part_id}"
        await transcript_writer.append(db, owner, transcript_writer.MessageCreated(
            id=message_id, role="assistant", finish="waiting_input", created_at=runtime.now(),
            parts=(transcript_writer.PartCreated(
                {"id": part_id, "type": "tool", "tool": tool, "status": "running"}),),
        ))
    # Bound a hung fixture while leaving time for SQLite to persist the checkpoint under suite load.
    with pytest.raises(q.QuestionSuspended) as suspended:
        await asyncio.wait_for(q.ask("s1", questions or [q.Question(question="Choose?", options=[q.QuestionOption(label="Yes")])],
                                    {"messageID": message_id, "callID": part_id}, "u1",
                                    continuation=continuation, expires_at=expires_at), timeout=5)
    return suspended.value.request_id


async def read(model, key):
    async with database.get_db_session() as db:
        return await db.get(model, key)


async def test_ask_persists_and_returns_without_a_waiter(state):
    request_id = await checkpoint()
    pending = await q.list_pending("u1")
    assert [item.id for item in pending] == [request_id]
    assert (await read(Session, "s1")).status == "waiting_input"
    assert (await read(Part, "p1")).data["status"] == "waiting_input"
    assert (await read(SessionExecution, "s1")).run_id is None
    assert not hasattr(q, "_pending")


async def test_waiting_releases_execution_and_quota(state, monkeypatch):
    from unittest.mock import AsyncMock
    terminal = AsyncMock(wraps=runtime._record_run_terminal)
    monkeypatch.setattr(runtime, "_record_run_terminal", terminal)
    ticket = await runs.start_run("s1", "u1")
    token = runtime.current_run.set(ticket)
    try:
        await checkpoint()
        assert (await read(Session, "s1")).status == "busy"
        await runs.finish_run(ticket)
    finally:
        runtime.current_run.reset(token)
    assert (await read(Session, "s1")).status == "waiting_input"
    assert (await read(SessionExecution, "s1")).run_id is None
    assert terminal.await_count == 1 and terminal.await_args.kwargs["status"] == "waiting"
    from db.repository.session_repo import PgSessionRepo
    assert await PgSessionRepo().count_busy("u1") == 0


async def test_user_stop_records_one_cancellation_even_when_the_old_worker_finishes(state, monkeypatch):
    from unittest.mock import AsyncMock
    terminal = AsyncMock(wraps=runtime._record_run_terminal)
    monkeypatch.setattr(runtime, "_record_run_terminal", terminal)
    ticket = await runs.start_run("s1", "u1")
    await runtime.cancel_session("s1", "u1", expected_run_id=ticket.run_id)
    await runs.finish_run(ticket, completed=True)
    assert (await read(Session, "s1")).status == "idle"
    assert terminal.await_count == 1 and terminal.await_args.kwargs["status"] == "cancelled"


async def test_answer_is_durable_idempotent_and_completed_tool_not_replayed(state):
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    assert (await read(SessionExecution, "s1")).resume_pending
    assert (await read(Session, "s1")).status == "queued"
    assert await q.list_pending("u1") == []
    await q.reply(request_id, [["Yes"]], "u1")
    with pytest.raises(q.QuestionConflict):
        await q.reply(request_id, [["No"]], "u1")
    generation = await apply_answers("s1", "u1")
    assert generation == 0
    part = await read(Part, "p1")
    assert part.data["status"] == "completed"
    assert part.data["metadata"]["answers"] == [["Yes"]]
    before = len([e for e in state if e[0] == "part.updated"])
    await apply_answers("s1", "u1")
    assert len([e for e in state if e[0] == "part.updated"]) == before
    ticket = await runs.start_run("s1", "u1", expected_generation=generation)
    assert ticket
    assert await runs.start_run("s1", "u1", expected_generation=generation) is None


async def test_parallel_questions_resume_only_after_all_answers(state):
    first = await checkpoint()
    second = await checkpoint(part_id="p2")
    await q.reply(first, [["Yes"]], "u1")
    assert await apply_answers("s1", "u1") is None
    assert (await read(Session, "s1")).status == "waiting_input"
    await q.reply(second, [["Yes"]], "u1")
    assert await apply_answers("s1", "u1") == 0


async def test_answer_while_run_finishes_does_not_launch_concurrently(state):
    ticket = await runs.start_run("s1", "u1")
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    assert await apply_answers("s1", "u1") is None
    await runs.finish_run(ticket)
    assert (await read(Session, "s1")).status == "queued"
    assert await apply_answers("s1", "u1") == 0


async def test_new_message_supersedes_old_ask_even_without_new_ask(state):
    request_id = await checkpoint()
    from session.session import create_user_message
    await create_user_message("s1", "New requirements", user_id="u1")
    assert (await read(QuestionCheckpoint, request_id)).status == "superseded"
    assert (await read(Part, "p1")).data["metadata"]["question_status"] == "superseded"
    with pytest.raises(q.QuestionGone, match="superseded"):
        await q.reply(request_id, [["Yes"]], "u1")
    assert await q.list_pending("u1") == []


async def test_failed_message_transaction_keeps_question(state):
    request_id = await checkpoint()
    with pytest.raises(RuntimeError):
        async with runtime.transaction("s1", "u1") as (db, _, execution):
            await runtime.invalidate_locked(db, execution)
            raise RuntimeError("message insert failed")
    assert (await read(QuestionCheckpoint, request_id)).status == "pending"
    await q.reply(request_id, [["Yes"]], "u1")


async def test_cancelled_and_old_generation_cannot_resume(state):
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    await runtime.cancel_session("s1", "u1")
    assert not (await read(SessionExecution, "s1")).resume_pending
    assert await runs.start_run("s1", "u1", expected_generation=0) is None
    with pytest.raises(q.QuestionGone):
        await q.reply(request_id, [["Yes"]], "u1")


async def test_a_resume_refused_after_stop_leaves_the_session_idle(state):
    """Stop on the queued answer, then the worker's continuation: its reservation's "busy" must not stay.

    A Session left busy beside an idle Driver row counts against the user's
    run quota and keeps scheduled results queued.
    """
    from agent.loop import run_loop
    from db.models.agent_driver import AgentDriverState
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    generation = await apply_answers("s1", "u1")
    assert (await read(Session, "s1")).status == "queued"
    await runtime.cancel_session("s1", "u1")

    assert await run_loop("s1", "u1", expected_generation=generation) is None
    assert (await read(AgentDriverState, "s1")).phase == "idle"
    assert (await read(Session, "s1")).status == "idle"
    assert [data["status"] for kind, data in state if kind == "session.status"][-1] == "idle"


async def test_old_run_cannot_create_questions_or_clear_new_run(state):
    from db.models.agent_driver import AgentDriverState
    first = await runs.start_run("s1", "u1")
    from session.session import create_user_message
    await create_user_message("s1", "New input", user_id="u1")
    await runs.lease_of(first).release()  # The superseded run stops; the new input starts the next.
    second = await runs.start_run("s1", "u1")
    token = runtime.current_run.set(first)
    try:
        with pytest.raises(q.QuestionGone):
            await q.ask("s1", [q.Question(question="old")], user_id="u1")
        await runs.finish_run(first)
    finally:
        runtime.current_run.reset(token)
    driver = await read(AgentDriverState, "s1")
    assert (driver.run_id, driver.turn_epoch) == (second.run_id, second.generation)
    assert (await read(SessionExecution, "s1")).run_id == second.run_id


async def test_tenant_isolation_precedes_mutation(state):
    request_id = await checkpoint()
    assert await q.list_pending("u2") == []
    with pytest.raises(KeyError):
        await q.reply(request_id, [["Yes"]], "u2")
    with pytest.raises(KeyError):
        await q.reject(request_id, "u2")
    assert (await read(QuestionCheckpoint, request_id)).status == "pending"


async def test_multi_question_validation_and_draft_revision(state):
    questions = [q.Question(question="Duration", options=[q.QuestionOption(label="30s")]),
                 q.Question(question="Extras", multiple=True, custom=False,
                            options=[q.QuestionOption(label="Captions"), q.QuestionOption(label="Music")])]
    request_id = await checkpoint(questions=questions)
    for invalid in ([["30s"]], [["30s"], []], [["30s", "60s"], ["Music"]], [["30s"], ["Unknown"]]):
        with pytest.raises(ValueError):
            await q.reply(request_id, invalid, "u1")
    draft = [q.DraftAnswer(custom="45 seconds", use_custom=True), q.DraftAnswer(selected=["Music"])]
    saved = await q.save_draft(request_id, draft, 0, "u1")
    assert saved.draft_revision == 1
    assert (await q.list_pending("u1"))[0].draft == draft
    with pytest.raises(q.QuestionConflict):
        await q.save_draft(request_id, draft, 0, "u1")
    await q.reply(request_id, [["45 seconds"], ["Captions", "Music"]], "u1")
    with pytest.raises(q.QuestionGone):
        await q.save_draft(request_id, draft, 1, "u1")


async def test_expiry_never_approves(state):
    request_id = await checkpoint(expires_at=runtime.now() - timedelta(seconds=1))
    with pytest.raises(q.QuestionGone, match="expired"):
        await q.reply(request_id, [["Yes"]], "u1")
    await expire_questions()
    assert (await read(QuestionCheckpoint, request_id)).status == "expired"
    assert not (await read(SessionExecution, "s1")).resume_pending
    assert (await read(Session, "s1")).status == "idle"


async def test_new_worker_recovers_committed_answer(state, monkeypatch):
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    started = []
    async def fake_run(session_id, user_id, expected_generation):
        started.append((session_id, user_id, expected_generation))
        ticket = await runs.start_run(session_id, user_id, expected_generation=expected_generation)
        await runs.finish_run(ticket)
    monkeypatch.setattr("agent.loop.run_loop", fake_run)
    worker = QuestionContinuationWorker()
    await worker.tick()
    await asyncio.gather(*worker.runs.values())
    await worker.tick()
    assert started == [("s1", "u1", 0)]
    await worker.stop()


async def test_expired_pre_start_claim_redelivers_but_progress_is_not_replayed(state):
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    await apply_answers("s1", "u1")
    first = await runs.start_run("s1", "u1", expected_generation=0)
    await runs.expire_lease()
    await runs.recover_expired()
    assert (await read(SessionExecution, "s1")).resume_pending
    second = await runs.start_run("s1", "u1", expected_generation=0)
    assert first.run_id != second.run_id
    await runs.make_progress(second)
    await runs.expire_lease()
    await runs.recover_expired()
    assert not (await read(SessionExecution, "s1")).resume_pending
    assert (await read(Session, "s1")).status == "error"


async def test_plan_confirmation_is_applied_once(state):
    request_id = await checkpoint(tool="plan_enter", continuation={"kind": "plan_enter"})
    await q.reply(request_id, [["Yes"]], "u1")
    await apply_answers("s1", "u1")
    await apply_answers("s1", "u1")
    assert (await read(Session, "s1")).agent == "plan"
    async with database.get_db_session() as db:
        rows = (await db.scalars(select(Message).where(Message.client_message_id == f"ask:{request_id}"))).all()
    assert len(rows) == 1


async def test_memory_confirmation_uses_saved_proposal_without_recreating_it(state):
    from db.models.memory import UserMemory
    from memory.service import PENDING_NOTE_TYPE, USER_NOTE_TYPE
    async with database.get_db_session() as db:
        db.add(UserMemory(id="memory-1", user_id="u1", workspace_id="w1", scope="LONG_TERM",
                          type=PENDING_NOTE_TYPE, value={"summary": "old"}, owner="SYSTEM_INFERRED",
                          status="CANDIDATE", created_at=runtime.now(), updated_at=runtime.now()))
    request_id = await checkpoint(tool="creator_context", continuation={"kind": "memory_proposal", "memory_id": "memory-1", "workspace_id": "w1"})
    await q.reply(request_id, [["My edited wording"]], "u1")
    await apply_answers("s1", "u1")
    await apply_answers("s1", "u1")
    memory = await read(UserMemory, "memory-1")
    assert memory.type == USER_NOTE_TYPE
    assert memory.value["summary"] == "My edited wording"


async def test_forget_card_forgets_only_after_the_person_confirms(state):
    from db.models.memory import UserMemory
    from memory import service as memories
    note = await memories.create_note(user_id="u1", workspace_id="w1", project_id="p1", summary="用户对菠萝过敏。")
    request_id = await checkpoint(tool="memory_forget", continuation={
        "kind": "memory_forget", "memory_id": note["id"], "expected_revision": note["revision"]})
    assert (await read(UserMemory, note["id"])).status == "ACTIVE"
    await q.reply(request_id, [["忘记"]], "u1")
    await apply_answers("s1", "u1")
    await apply_answers("s1", "u1")
    forgotten = await read(UserMemory, note["id"])
    assert forgotten.status == "DEPRECATED" and forgotten.deleted_at is not None


@pytest.mark.parametrize("change", ["kept", "edited_meanwhile"])
async def test_forget_card_changes_nothing_unless_confirmed_on_the_shown_memory(state, change):
    from db.models.memory import UserMemory
    from memory import service as memories
    note = await memories.create_note(user_id="u1", workspace_id="w1", project_id="p1", summary="用户对菠萝过敏。")
    request_id = await checkpoint(tool="memory_forget", continuation={
        "kind": "memory_forget", "memory_id": note["id"], "expected_revision": note["revision"]})
    if change == "edited_meanwhile":
        await memories.edit_note(user_id="u1", workspace_id="w1", memory_id=note["id"],
                                 expected_revision=note["revision"], summary="用户对芒果过敏。")
    await q.reply(request_id, [["保留" if change == "kept" else "忘记"]], "u1")
    await apply_answers("s1", "u1")
    assert (await read(UserMemory, note["id"])).status == "ACTIVE"


@pytest.mark.parametrize("decision", ["忘记", "保留", None])
async def test_forget_tool_asks_on_a_card_and_refuses_unknown_memories(state, decision):
    from memory import service as memories
    from memory.tools import MemoryForgetArgs, execute_memory_forget
    from tool.framework.tool import ToolContext
    note = await memories.create_note(user_id="u1", workspace_id="w1", project_id="p1", summary="用户对菠萝过敏。")
    ctx = ToolContext(user_id="u1", workspace_id="w1", project_id="p1", session_id="s1", message_id="m-p9", part_id="p9")
    missing = await execute_memory_forget(MemoryForgetArgs(memory_id="mem_missing"), ctx)
    assert '"not_found"' in missing.output
    async with database.get_db_session() as db:
        owner = await db.get(Session, "s1")
        from session.event_append import ensure_surface_seed_locked
        await ensure_surface_seed_locked(db, owner)
        db.add(Message(id="m-p9", session_id="s1", user_id="u1", role="assistant", created_at=runtime.now()))
        await db.flush()
        db.add(Part(id="p9", session_id="s1", message_id="m-p9", user_id="u1", type="tool",
                    data={"id": "p9", "type": "tool", "tool": "memory_forget", "status": "running"}, created_at=runtime.now()))
    with pytest.raises(q.QuestionSuspended):
        await execute_memory_forget(MemoryForgetArgs(memory_id=note["id"]), ctx)
    [pending] = await q.list_pending("u1")
    assert "用户对菠萝过敏。" in pending.questions[0].question
    assert [option.label for option in pending.questions[0].options] == ["忘记", "保留"]
    # The detailed card is private even though another workspace member can
    # open both chat history APIs. Exercise the real HTTP serialization.
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from api import questions, sessions
    from auth.middleware import get_current_user
    from auth.workspace import get_workspace
    from db.models.agent_event import AgentEvent
    from db.models.workspace import WorkspaceMember
    import json
    async with database.get_db_session() as db:
        db.add(WorkspaceMember(user_id="u2", workspace_id="w1", role="member", status="active",
                               created_at=runtime.now(), updated_at=runtime.now()))
        assert "菠萝" not in json.dumps((await db.get(Part, "p9")).data, ensure_ascii=False)
        assert all("菠萝" not in json.dumps(e.payload, ensure_ascii=False)
                   for e in (await db.scalars(select(AgentEvent).where(AgentEvent.session_id == "s1"))).all())
    app = FastAPI()
    app.include_router(sessions.router, prefix="/api")
    app.include_router(questions.router, prefix="/api")
    actor = {"user_id": "u2", "workspace_id": "w1"}
    app.dependency_overrides[get_current_user] = lambda: actor
    app.dependency_overrides[get_workspace] = lambda: {"id": "w1"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for suffix in ("message", "history"):
            response = await client.get(f"/api/session/s1/{suffix}")
            assert response.status_code == 200 and "菠萝" not in response.text
        assert (await client.get(f"/api/question/{pending.id}")).status_code == 404
        actor["user_id"] = "u1"
        card = await client.get(f"/api/question/{pending.id}")
        assert card.status_code == 200 and "菠萝" in card.text
        if decision is None:
            await q.reject(pending.id, "u1")
        else:
            await q.reply(pending.id, [[decision]], "u1")
        await apply_answers("s1", "u1")
        actor["user_id"] = "u2"
        for suffix in ("message", "history"):
            response = await client.get(f"/api/session/s1/{suffix}")
            assert response.status_code == 200 and "菠萝" not in response.text
        async with database.get_db_session() as db:
            assert "菠萝" not in json.dumps((await db.get(Part, "p9")).data, ensure_ascii=False)
            assert all("菠萝" not in json.dumps(e.payload, ensure_ascii=False)
                       for e in (await db.scalars(select(AgentEvent).where(AgentEvent.session_id == "s1"))).all())


@pytest.mark.parametrize("question_count", [1, 2])
async def test_real_tool_processor_suspends_and_resumes_from_saved_result(state, monkeypatch, question_count):
    from agent import processor
    from agent.agent import AgentDef
    from agent.hooks import ToolHooks
    from permission.permission import Rule
    from session.session import create_assistant_message, create_user_message
    from tool.builtin.question_tool import question_tool
    from tool.framework.tool import ToolContext, ToolResult, define_tool
    from pydantic import BaseModel
    class EffectArgs(BaseModel):
        label: str
    effects = []
    async def effect(args, ctx):
        effects.append(args.label)
        return ToolResult(output="Already performed")
    effect_tool = define_tool("effect", description="test only", parameters=EffectArgs,
        execute=effect, sandbox_required=False, parallel_safe=False)
    user = await create_user_message("s1", "Ask me before proceeding", user_id="u1")
    ticket = await runs.start_run("s1", "u1")
    token = runtime.current_run.set(ticket)
    async def stream(**kwargs):
        yield {"type": "tool_call", "tool": "effect", "call_id": "before", "invalid": False, "args": {"label": "before"}}
        for i in range(question_count):
            yield {"type": "tool_call", "tool": "question", "call_id": f"ask-{i}", "invalid": False,
                   "args": {"questions": [{"question": f"Duration {i}?", "options": [{"label": "30s"}]}]}}
        yield {"type": "tool_call", "tool": "effect", "call_id": "after", "invalid": False, "args": {"label": "after"}}
        yield {"type": "finish", "reason": "tool_calls", "usage": {}}
    monkeypatch.setattr(processor, "stream_llm", stream)
    assistant = await create_assistant_message("s1", user.id, user_id="u1")
    try:
        tools = {"question": question_tool, "effect": effect_tool}
        result = await processor.process_step(session_id="s1", user_id="u1",
            agent_def=AgentDef(name="build", description="test"), system=[], llm_messages=[],
            tools=tools, model_id="test/model",
            ctx=ToolContext(session_id="s1", user_id="u1", workspace_id="w1"),
            hooks=ToolHooks("s1", "u1", config_rules=[Rule(permission="*", pattern="*", action="allow")]),
            assistant_info=assistant, abort=asyncio.Event(), doom_loop_history=[], binding=step_binding(tools))
        assert result.finish_reason == "waiting_input"
        await runs.finish_run(ticket)
    finally:
        runtime.current_run.reset(token)
    pending = await q.list_pending("u1")
    assert len(pending) == question_count
    assert effects == ["before"]
    part_id = pending[0].tool["callID"]
    assert (await read(Part, part_id)).data["status"] == "waiting_input"
    for question in pending:
        await q.reply(question.id, [["30s"]], "u1")
    assert await apply_answers("s1", "u1") == ticket.generation
    assert (await read(Part, part_id)).data["metadata"]["answers"] == [["30s"]]
    assert effects == ["before"]  # Applying answers never replays earlier tools.


async def test_waiting_question_is_not_restarted_by_a_bare_run_request(state):
    await checkpoint()
    assert await runs.start_run("s1", "u1") is None


async def test_replacement_and_answer_race_cannot_revive_old_generation(state):
    from session.session import create_user_message
    request_id = await checkpoint()
    await asyncio.gather(q.reply(request_id, [["Yes"]], "u1"),
                         create_user_message("s1", "Changed requirements", user_id="u1"), return_exceptions=True)
    row = await read(QuestionCheckpoint, request_id)
    assert row.status == "superseded"
    assert await apply_answers("s1", "u1") is None
    assert not (await read(SessionExecution, "s1")).resume_pending


async def test_two_workers_claim_one_resume_and_quota_keeps_answer_queued(state, monkeypatch):
    from core.config import get_config
    monkeypatch.setattr(get_config(), "max_concurrent_agents", 1)
    async with database.get_db_session() as db:
        db.add(Session(id="busy-session", user_id="u1", workspace_id="w1", project_id="p1",
            agent="build", status="busy", created_at=runtime.now(), updated_at=runtime.now()))
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    await apply_answers("s1", "u1")
    assert await runs.start_run("s1", "u1", expected_generation=0) is None
    assert (await read(SessionExecution, "s1")).resume_pending
    async with database.get_db_session() as db:
        (await db.get(Session, "busy-session")).status = "idle"
    claims = await asyncio.gather(*(runs.start_run("s1", "u1", expected_generation=0) for _ in range(2)))
    assert sum(ticket is not None for ticket in claims) == 1


async def test_shutdown_redelivers_only_claims_that_made_no_progress(state):
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    await apply_answers("s1", "u1")
    first = await runs.start_run("s1", "u1", expected_generation=0)
    await runs.finish_run(first, interrupted=True)
    assert (await read(SessionExecution, "s1")).resume_pending
    second = await runs.start_run("s1", "u1", expected_generation=0)
    await runs.make_progress(second)
    await runs.finish_run(second, interrupted=True)
    assert not (await read(SessionExecution, "s1")).resume_pending
    assert (await read(Session, "s1")).status == "error"


async def test_transient_worker_failure_preserves_delivery_intent(state, monkeypatch):
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    async def temporary_failure(*args):
        raise RuntimeError("temporarily unavailable")
    monkeypatch.setattr("question.continuation.apply_answers", temporary_failure)
    worker = QuestionContinuationWorker()
    await worker.tick()
    execution = await read(SessionExecution, "s1")
    assert execution.resume_pending
    assert execution.next_attempt_at is not None
    assert (await read(QuestionCheckpoint, request_id)).answers == [["Yes"]]
    await worker.stop()


async def test_expired_lease_cannot_authorize_more_work(state):
    from db.models.agent_driver import AgentDriverState
    ticket = await runs.start_run("s1", "u1")
    await runs.expire_lease()
    with pytest.raises(runtime.RunRevoked) as refused:
        await runtime.check_start(ticket, "request", progress=True)
    assert refused.value.reason == "lease_lost"
    assert not (await read(AgentDriverState, "s1")).run_progress


async def test_question_migration_can_round_trip_without_touching_history(state):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    migration = importlib.import_module("db.migrations.versions.d9e1f3a5b7c2_durable_questions")
    def round_trip(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            assert "question_checkpoints" not in inspect(connection).get_table_names()
            migration.upgrade()
    async with database._engine.begin() as connection:
        await connection.run_sync(round_trip)
    assert (await read(Session, "s1")).user_id == "u1"


async def test_deleting_session_cancels_pending_and_delivery(state, monkeypatch):
    from session.session import delete_session
    async def release(*args, **kwargs):
        pass
    monkeypatch.setattr("sandbox.sandbox_manager.release", release)
    request_id = await checkpoint()
    await q.reply(request_id, [["Yes"]], "u1")
    assert await delete_session("s1", "u1")
    assert not (await read(SessionExecution, "s1")).resume_pending
    assert (await read(QuestionCheckpoint, request_id)).status == "cancelled"
    assert await q.list_pending("u1") == []
    with pytest.raises(KeyError):
        await q.reply(request_id, [["Yes"]], "u1")


async def test_http_answer_and_draft_contracts_use_authenticated_durable_state(state):
    import httpx
    from fastapi import FastAPI
    from api.questions import router
    from auth.middleware import get_current_user
    app = FastAPI()
    app.include_router(router, prefix="/api/agent")
    user_id = "u1"
    app.dependency_overrides[get_current_user] = lambda: {"user_id": user_id}
    request_id = await checkpoint()
    path = f"/api/agent/question/{request_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local-test") as client:
        assert (await client.get("/api/agent/question")).json()[0]["id"] == request_id
        draft = {"draft": [{"selected": [], "custom": "30s", "use_custom": True}], "revision": 0}
        assert (await client.put(f"{path}/draft", json=draft)).json()["draft_revision"] == 1
        assert (await client.put(f"{path}/draft", json=draft)).status_code == 409
        assert (await client.post(path, json={"answers": [["Yes", "No"]]})).status_code == 422
        user_id = "u2"
        assert (await client.post(path, json={"answers": [["Yes"]]})).status_code == 404
        user_id = "u1"
        assert (await client.post(path, json={"answers": [["Yes"]]})).status_code == 200
        assert (await client.post(path, json={"answers": [["Yes"]]})).status_code == 200
        assert (await client.post(path, json={"answers": [["No"]]})).status_code == 409
        assert (await client.put(f"{path}/draft", json={**draft, "revision": 1})).status_code == 410
        assert (await client.get("/api/agent/question")).json() == []


async def test_a_removed_member_can_neither_see_nor_answer_cards_in_their_sessions(state):
    """Every card (approvals too) is read and answered through the same lookup; an answer
    would resume the run on the workspace's desktop."""
    import httpx
    from fastapi import FastAPI
    from sqlalchemy import update
    from api.questions import router
    from auth.middleware import get_current_user
    from db.models.workspace import WorkspaceMember
    app = FastAPI()
    app.include_router(router, prefix="/api/agent")
    app.dependency_overrides[get_current_user] = lambda: {"user_id": "u1"}
    request_id = await checkpoint()

    async def membership(status):
        async with database.get_db_session() as db:
            await db.execute(update(WorkspaceMember).where(WorkspaceMember.user_id == "u1").values(status=status))
    await membership("removed")
    path = f"/api/agent/question/{request_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local-test") as client:
        assert (await client.get("/api/agent/question")).json() == []
        assert (await client.get(path)).status_code == 404
        assert (await client.post(path, json={"answers": [["Yes"]]})).status_code == 404
        assert (await client.post(f"{path}/reject")).status_code == 404
        assert (await client.post(f"{path}/fold")).status_code == 404
        draft = {"draft": [{"selected": ["Yes"]}], "revision": 0}
        assert (await client.put(f"{path}/draft", json=draft)).status_code == 404
        assert (await read(QuestionCheckpoint, request_id)).status == "pending"
        assert not (await read(SessionExecution, "s1")).resume_pending
        # Readmitted, the person finds the same card waiting.
        await membership("active")
        assert [item["id"] for item in (await client.get("/api/agent/question")).json()] == [request_id]
        assert (await client.post(path, json={"answers": [["Yes"]]})).status_code == 200


async def test_modified_memory_proposal_requires_fresh_approval(state):
    from db.models.memory import UserMemory
    from memory.service import PENDING_NOTE_TYPE
    async with database.get_db_session() as db:
        db.add(UserMemory(id="changed-memory", user_id="u1", workspace_id="w1", scope="LONG_TERM",
            type=PENDING_NOTE_TYPE, value={"summary": "changed after asking"}, owner="SYSTEM_INFERRED",
            status="CANDIDATE", created_at=runtime.now(), updated_at=runtime.now()))
    request_id = await checkpoint(tool="creator_context", questions=[q.Question(question="Remember?", detail={"summary": "original"})],
        continuation={"kind": "memory_proposal", "memory_id": "changed-memory"})
    await q.reply(request_id, [["记住"]], "u1")
    with pytest.raises(ValueError, match="changed"):
        await apply_answers("s1", "u1")
    assert (await read(UserMemory, "changed-memory")).type == PENDING_NOTE_TYPE
    assert not (await read(QuestionCheckpoint, request_id)).applied


async def test_complete_loop_releases_wait_and_new_worker_continues_with_answer(state, monkeypatch):
    from agent import loop, processor
    from agent.agent import AgentDef
    from agent.tools.resolution import ResolvedStepTools
    from core.config import get_config
    from session.session import create_user_message, get_messages
    from tool.builtin.question_tool import question_tool
    config = get_config().model_copy(deep=True)
    config.tool_exposure.mode = "legacy_eager"
    config.model = "openai/gpt-4o"
    config.models = []
    config.permission = {"*": "allow"}
    config.jwt_secret = ""
    monkeypatch.setattr("core.config.get_config", lambda: config)
    async def no_sandbox(*args, **kwargs):
        return None
    async def system(*args, **kwargs):
        return ["Test conversation"]
    async def tools(*args, **kwargs):
        return ResolvedStepTools(tools={"question": question_tool}, catalogue_availability="available")
    monkeypatch.setattr("sandbox.sandbox_manager.get_client", no_sandbox)
    monkeypatch.setattr("sandbox.entitlement.subscription_sandbox_enabled", lambda: False)
    monkeypatch.setattr(loop, "_build_system_prompt", system)
    monkeypatch.setattr(loop, "resolve_step_tools", tools)
    monkeypatch.setattr(loop, "get_agent", lambda _name: AgentDef(name="build", description="test"))
    calls = []
    async def stream(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            name = next(iter(kwargs["tools"]))
            yield {"type": "tool_call", "tool": name, "call_id": "approval", "invalid": False,
                "args": {"questions": [{"question": "Duration?", "options": [{"label": "30s"}]}]}}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
        else:
            yield {"type": "text_delta", "text": "Continuing with your 30s answer."}
            yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(processor, "stream_llm", stream)
    # The finished turn's suggestions call the model too.
    from unittest.mock import AsyncMock
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock())
    await create_user_message("s1", "Prepare a video; ask me for duration first", user_id="u1")
    await asyncio.wait_for(loop.run_loop("s1", user_id="u1"), timeout=5)
    assert (await read(Session, "s1")).status == "waiting_input", state
    assert (await read(SessionExecution, "s1")).run_id is None
    assert len(calls) == 1
    request_id = (await q.list_pending("u1"))[0].id
    await q.reply(request_id, [["30s"]], "u1")
    worker = QuestionContinuationWorker()
    try:
        await worker.tick()
        await asyncio.wait_for(asyncio.gather(*worker.runs.values()), timeout=5)
    finally:
        await worker.stop()
    assert len(calls) == 2, state
    assert "30s" in str(calls[1]["messages"])
    assert (await read(Session, "s1")).status == "idle", state
    messages = await get_messages("s1", user_id="u1")
    assert messages[-1].finish == "stop"
    assert await q.list_pending("u1") == []


@pytest.mark.parametrize("tool,kind", [("question", "question"), ("plan_enter", "plan_enter"), ("creator_context", "memory_proposal")])
async def test_skip_is_durable_but_never_grants_approval(state, tool, kind):
    request_id = await checkpoint(tool=tool, continuation={"kind": kind, "memory_id": "not-approved"})
    await q.reject(request_id, "u1")
    await q.reject(request_id, "u1")
    assert (await read(QuestionCheckpoint, request_id)).status == "rejected"
    assert await q.list_pending("u1") == []
    assert await apply_answers("s1", "u1") == 0
    assert (await read(Part, "p1")).data["metadata"]["rejected"] is True
    assert (await read(Session, "s1")).agent == "build"


async def test_questions_are_bounded_and_content_cannot_change_under_one_id(state):
    with pytest.raises(ValueError, match="1 and 4"):
        await q.ask("s1", [q.Question(question="?")] * 5, user_id="u1")
    with pytest.raises(ValueError, match="persisted tool"):
        await q.ask("s1", [q.Question(question="?")], user_id="u1")
    request_id = await checkpoint()
    with pytest.raises(q.QuestionConflict):
        await q.ask("s1", [q.Question(question="Different question")],
                    {"messageID": "m-p1", "callID": "p1"}, "u1")
    assert (await read(QuestionCheckpoint, request_id)).questions[0]["question"] == "Choose?"


async def test_desktop_takeover_part_may_file_a_question(state):
    # Regression: desktop_takeover files a durable question from its OWN part.
    # It must be on the question-family allowlist, or the captcha handoff card
    # is never delivered and the tool errors "must be called directly". The
    # tool's own unit test mocks ask(), so only a real transaction catches this.
    request_id = await checkpoint(part_id="pt", tool="desktop_takeover")
    pending = await q.list_pending("u1")
    assert request_id in [item.id for item in pending]
    assert (await read(Part, "pt")).data["status"] == "waiting_input"


async def test_a_non_question_tool_part_is_still_rejected(state):
    # The same guard still blocks a question filed from an unrelated tool's
    # part (e.g. a batch-wrapped call, whose part is the batch tool): the
    # allowlist did not simply open up.
    async with database.get_db_session() as db:
        db.add(Message(id="m-pb", session_id="s1", user_id="u1", role="assistant",
                       finish="waiting_input", created_at=runtime.now()))
        await db.flush()
        db.add(Part(id="pb", session_id="s1", message_id="m-pb", user_id="u1", type="tool",
                    data={"id": "pb", "type": "tool", "tool": "bash", "status": "running"},
                    created_at=runtime.now()))
    with pytest.raises(ValueError, match="must be called directly"):
        await q.ask("s1", [q.Question(question="Choose?", options=[q.QuestionOption(label="Yes")])],
                    {"messageID": "m-pb", "callID": "pb"}, "u1")


async def test_a_fork_taken_while_a_question_waits_leaves_no_unanswerable_question(state):
    """The child has no checkpoint for the copied card, so it is closed there; the source still waits."""
    from session.fork import fork_session
    from session.session import create_user_message, get_messages
    await create_user_message("s1", "Ask me", user_id="u1")
    request_id = await checkpoint()
    child = await fork_session("s1", user_id="u1")
    tools = [part.model_dump() for message in await get_messages(child.id, user_id="u1")
             for part in message.parts if getattr(part, "type", None) == "tool"]
    assert len(tools) == 1
    assert tools[0]["status"] == "error"
    # The label both clients already show for a card that can no longer be answered.
    assert tools[0]["metadata"]["question_status"] == "cancelled"
    assert tools[0]["metadata"]["recovery_code"] == "question_not_answered"
    assert tools[0]["metadata"]["question_id"] == request_id
    from session.request_checkpoint import load_canonical_model_surface
    await load_canonical_model_surface(child.id, user_id="u1")  # the child still reads for a run
    assert (await read(Part, "p1")).data["status"] == "waiting_input"
    assert [item.id for item in await q.list_pending("u1")] == [request_id]
