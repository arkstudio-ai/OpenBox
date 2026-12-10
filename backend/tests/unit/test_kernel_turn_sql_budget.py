"""Kernel guard: SQL statements and commits per agent turn stay within budget.

The real run_loop and persistence run against the migration-backed SQLite
database of the durable-question fixtures. The provider answers instantly;
there is no sandbox, and the system prompt and tool catalogue are stubbed. The
statement and commit counts are deterministic, unlike wall time, so they are
the gate (docs/KERNEL_DSH_COMPARISON_20261128.md, sections 13 and 25.2, 0-3).
Timer-driven SQL (abort polling, hold observation, streaming checkpoints) is
held off so that only the turn's own work is counted. The local Inbox wake a
finished run schedules is a task of its own; the turn waits for it, so its
statements count with the turn that scheduled it however soon run_loop
returns. Part of `make check-kernel`.

Two scenarios, each measured on a text-only turn and on a turn with one tool call:

- baseline: long-term memory off and trajectory recording off.
- production: the memory flags production runs with (write, extraction, index
  sync, recall, JEV routing, rerank, wiki, backfill; semantic_recall off) and
  trajectory recording on. Offline stand-ins: the JEV router answers
  "retrieve" without a network call, the user has no stored memories (so no
  embedding, Qdrant or rerank call is made), and recording goes to the test
  spool directory. Any outbound HTTP attempt fails the test.

Updating the budget: run
    cd backend && uv run --extra test pytest tests/unit/test_kernel_turn_sql_budget.py -q -s
which prints the measured counts. When a change saves SQL, lower BUDGET to the
new numbers in the same change. Raise a number only with the reason in the
change description. To see which statements changed, set
KERNEL_SQL_BUDGET_DUMP=<directory> before and after the change and diff the
per-turn files it writes.
"""
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import event

import db.base as database
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)

# (SQL statements, commits) for the measured turn. First measured 2026-11-28 on
# kernel-refactor/round1 (a9da02c8) at 236/66, 374/109, 275/74, 414/118; lowered
# 2026-11-29 by the round 2 wave 2 performance work
# (4bb0d546:docs/kernel-refactor/performance-round2.md), and for the tool turns by the
# hold read define_tool no longer repeats inside a dispatched call (each tool
# stage once per call). Event appends now allocate their sequence inside INSERT,
# and model reads check only the seed version on a warm log. Raised by one
# statement and one commit 2026-12-08: the run-end notice reads its session in
# a transaction of its own after the run's end committed, so a failing notice
# no longer fails a finished turn (docs/plans/v2-review-fixes.md, 缺陷 18).
# Lowered 2026-12-08: model-context reads take no write lock and commit
# nothing; only the step start repairs the tail, in its own transaction
# (重构 23). Raised 2026-12-08 by one statement per model request, no commit:
# each request checkpoint reads which of the bodies it cites (system, tool set,
# additions) its owner has already stored, inside the checkpoint's transaction,
# and inserts only new ones; in the measured turn every body is already stored
# (重构 6). Raised 2026-12-09 by one statement per run, no commit: start_run
# writes the turn the run serves onto the Driver row in its admission
# transaction (docs/plans/run-single-lease.md, step 1); the progress marks
# replaced the Driver checks they follow and cost nothing. Raised 2026-12-09
# by one statement per run, no commit: finish_run takes the run's turn off its
# Driver row before the release (step 2, readers judge runs by that row).
# Lowered 2026-12-09 by step 4 of that plan, by 7 statements and 5 commits on
# a text turn and 9 and 7 on a tool turn: the release settles the turn in its
# own transaction (finish_run's transaction, its status read, and the
# finalizer's session read are gone), each step and model request checks the
# lease and the turn in one statement instead of two, and the request boundary
# no longer marks progress on the execution row as well. Lowered 2026-12-09
# by one commit per model request: the context bar's refresh reads and writes
# the token counters in one transaction (it lost tokens added in between).
# Lowered 2026-12-09 by the lease checks that repeated a fence with no work in
# between, each its own transaction: 7 statements and 7 commits on a text turn,
# 14 and 14 on a tool turn (docs/plans/v2-review6-fixes.md, P1). Lowered
# 2026-12-09 by 3 statements per run, no commit: the prune at the run's end
# uses the surface the card cleanup read when it wrote nothing (P3). Lowered
# 2026-12-09 by 14 statements and 10 commits on a text turn, 20 and 15 on a
# tool turn (P6): surface reads and tail repairs take the seed markers from
# the fold instead of probing, _start_run no longer rewrites the "busy" its
# admission wrote, a run-end notice checks its recipient once, a Task hold
# reads a Session without a Task in one statement, and plain reads (the
# Session, kv_store, the next-step Inbox check, the publication check, the
# Task hold) release their snapshot without a commit. Lowered 2026-12-09 by 3
# statements (N1): the run-end notice checks a session recipient in one
# statement instead of four (notifications.store.receivable). Lowered
# 2026-12-09 by one statement and one commit per recorded run: the run binds
# the recording identity its admission stored instead of reading it back
# (docs/plans/v2-review7-fixes.md, Q3). Lowered 2026-12-10 by 3 statements on a
# text turn and 4 on a tool turn, no commit: a transaction reads which Task
# executes its conversation once (an input claim's steering expiry and hold
# check, a release's steering expiry and convergence), and the run-end notice
# reads the Task link and the video jobs in one statement (Q2,
# tests/unit/test_assistant_task_lookups.py). Lowered 2026-12-10 for the
# production turns by 7 statements and 1 commit (R4): the recall and its
# lasting background use the scope the recall resolved instead of resolving it
# twice more (one in a transaction of its own), the extraction receipt reads
# the authority it hashes in its scope check's statement (1 instead of 5), and
# the receipt, its job and cursor share one reading of the database clock.
# Lowered 2026-12-10 by one commit per run (docs/plans/v2-review8-fixes.md,
# C2): the scheduled results' flush reads what is pending and its Session in
# one statement that commits nothing, so the flush the run's RunFinished now
# adds costs no more than the commit it saves at turn.stopping.
BUDGET = {
    ("baseline", "text"): (154, 27),
    ("baseline", "tool"): (247, 49),
    ("production", "text"): (185, 33),
    ("production", "tool"): (279, 56),
}
# Turns run before the measured one; the counts do not grow with history.
WARMUP_TURNS = 2

PRODUCTION_MEMORY = dict(v2_write=True, auto_extract=True, index_sync=True, retrieval_v2=True,
                         route_jev=True, rerank=True, wiki=True, backfill=True, semantic_recall=False)


async def settle_inbox_wake() -> None:
    """Wait for the local Inbox wake run_loop leaves behind (agent.inbox.schedule_inbox_wake)."""
    pending = [task for task in asyncio.all_tasks()
               if task.get_name().startswith("agent-inbox-dispatch:") and not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.fixture(autouse=True)
def sqlite_only(monkeypatch):
    """The budget is measured on SQLite; a PostgreSQL run would count other statements."""
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)


@pytest.fixture
def counted(state):
    """SQL statements (transaction control excluded) and commits sent while the test runs."""
    seen = SimpleNamespace(statements=0, commits=0, text=[])

    def on_statement(conn, cursor, statement, parameters, context, executemany):
        seen.statements += 1
        seen.text.append(" ".join(statement.split()))

    def on_commit(conn):
        seen.commits += 1
    engine = database._engine.sync_engine
    event.listen(engine, "before_cursor_execute", on_statement)
    event.listen(engine, "commit", on_commit)
    yield seen
    event.remove(engine, "before_cursor_execute", on_statement)
    event.remove(engine, "commit", on_commit)


@pytest.fixture
def no_network(monkeypatch):
    """Every outbound HTTP request fails at once and is recorded."""
    attempts = []

    async def refuse(self, request, *args, **kwargs):
        attempts.append(str(request.url))
        raise httpx.ConnectError("network is off in the SQL budget test", request=request)
    monkeypatch.setattr(httpx.AsyncClient, "send", refuse)
    return attempts


def _harness(monkeypatch, scenario: str):
    """The real agent loop with a scripted provider and no sandbox.

    The configuration starts from the defaults, not from openbox.json or the
    environment, so every checkout measures the same thing.
    """
    import litellm
    from agent import loop, processor
    from agent.model import llm
    from agent.agent import AgentDef
    from agent.tools.resolution import ResolvedStepTools
    from core.config import MemoryConfig, OpenBoxConfig

    config = OpenBoxConfig()
    config.tool_exposure.mode = "legacy_eager"
    config.model = "openai/gpt-4o"
    config.models = []
    config.permission = {"*": "allow"}
    config.jwt_secret = ""
    if scenario == "production":
        config.memory = MemoryConfig(**PRODUCTION_MEMORY)
        monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "true")
    else:
        config.memory = MemoryConfig()
        monkeypatch.setenv("TRAJECTORY_RECORDING_ENABLED", "false")
    monkeypatch.delenv("TRAJECTORY_RECORD_USER_IDS", raising=False)
    monkeypatch.setattr("core.config._config", config)
    monkeypatch.setattr("core.config.get_config", lambda: config)
    harness = SimpleNamespace(loop=loop, processor=processor, tools={}, routed=[])

    async def no_sandbox(*args, **kwargs):
        return None

    async def system(*args, **kwargs):
        return ["Test conversation"]

    async def tools(*args, **kwargs):
        return ResolvedStepTools(tools=dict(harness.tools), catalogue_availability="available")

    async def no_title(**kwargs):
        raise RuntimeError("title generation is out of scope")
    monkeypatch.setattr("sandbox.sandbox_manager.get_client", no_sandbox)
    monkeypatch.setattr("sandbox.entitlement.subscription_sandbox_enabled", lambda: False)
    monkeypatch.setattr(loop, "_build_system_prompt", system)
    monkeypatch.setattr(loop, "resolve_step_tools", tools)
    monkeypatch.setattr(loop, "get_agent", lambda _name: AgentDef(name="build", description="test"))
    monkeypatch.setattr(litellm, "acompletion", no_title)
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {})
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    # Timer-driven SQL (the abort poll every 0.5 s, hold observation, streaming
    # checkpoints, lease-check reuse) depends on wall time, not on the turn's
    # work; a slow machine would add statements. Stretch the timers so only the
    # work is counted. Section 13 of the plan estimates the timer-driven part.
    monkeypatch.setattr("agent.driver.ABORT_POLL_SECONDS", 3600.0)
    monkeypatch.setattr("agent.driver.HOLD_OBSERVE_SECONDS", 3600.0)
    monkeypatch.setattr("agent.processor.STREAM_CHECKPOINT_INTERVAL", 3600.0)
    monkeypatch.setattr("question.runtime.VERIFIED_REUSE_SECONDS", 3600.0)
    from trajectory.emitter import Emitter
    enqueue = Emitter._enqueue

    def recorded(self, *args, **kwargs):  # every event and control line the spool receives
        harness.recorded += 1
        return enqueue(self, *args, **kwargs)
    harness.recorded = 0
    monkeypatch.setattr(Emitter, "_enqueue", recorded)
    if scenario == "production":
        async def route(state, memory_config, **kwargs):
            harness.routed.append(state["utterance"])
            sure = {"retrieve": 0.95, "skip": 0.03, "unknown": 0.02}
            return {"model": memory_config.jev_model, "usage": {"input_tokens": 32, "output_tokens": 0},
                    "answers": {"memory_needed": {"choice": "retrieve", "probabilities": sure, "confidence": 0.95},
                                "task_needed": {"choice": "skip", "confidence": 0.95,
                                                "probabilities": {"read": 0.03, "skip": 0.95, "unknown": 0.02}}}}
        monkeypatch.setattr("memory.routing.evaluate_context_needs", route)
    return harness


class EchoArgs(BaseModel):
    text: str = ""


def _text_provider():
    async def provider(*args, **kwargs):
        yield {"type": "text_delta", "text": "好的，已收到。"}
        yield {"type": "finish", "reason": "stop", "usage": {}}
    return provider


def _tool_provider():
    calls = {"n": 0}

    async def provider(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] % 2 == 1:
            yield {"type": "tool_call", "tool": "echo", "args": {"text": "hi"}, "call_id": f"call_{calls['n']}"}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
        else:
            yield {"type": "text_delta", "text": "工具已执行。"}
            yield {"type": "finish", "reason": "stop", "usage": {}}
    return provider


@pytest.mark.parametrize("kind", ["text", "tool"])
@pytest.mark.parametrize("scenario", ["baseline", "production"])
async def test_turn_sql_within_budget(scenario, kind, counted, no_network, monkeypatch):
    from session.session import create_user_message, update_session
    from tool.framework.tool import ToolResult, define_tool

    harness = _harness(monkeypatch, scenario)
    await update_session("s1", user_id="u1", title="budget", model="openai/gpt-4o")
    if kind == "tool":
        async def echo(args, ctx):
            return ToolResult(title="echo", output=args.text or "ok")
        harness.tools["echo"] = define_tool(
            "echo", description="Echo text.", parameters=EchoArgs, execute=echo, sandbox_required=False)
        provider = _tool_provider()
    else:
        provider = _text_provider()
    monkeypatch.setattr(harness.processor, "stream_llm", provider)

    per_turn = []
    dump = os.environ.get("KERNEL_SQL_BUDGET_DUMP")
    for turn in range(1, WARMUP_TURNS + 2):
        await create_user_message("s1", f"第 {turn} 轮：请简单回答。", model="openai/gpt-4o", user_id="u1")
        statements, commits = counted.statements, counted.commits
        assert await harness.loop.run_loop("s1", user_id="u1") is not None
        await settle_inbox_wake()
        per_turn.append((counted.statements - statements, counted.commits - commits))
        if dump:
            # One statement per line, for diffing a turn before and after a change.
            path = Path(dump) / f"{scenario}-{kind}-turn{turn}.sql"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(counted.text[statements:counted.statements]) + "\n", encoding="utf-8")
    measured = per_turn[-1]
    budget = BUDGET[(scenario, kind)]
    print(f"\n[kernel SQL budget] {scenario}/{kind}: per turn (statements, commits) = {per_turn}; "
          f"measured {measured}, budget {budget}")
    assert not no_network, f"the offline scenario tried to reach the network: {no_network}"
    # A scenario that silently stopped recalling or recording would pass its budget
    # without measuring it.
    if scenario == "production":
        assert len(harness.routed) == len(per_turn), (
            f"memory recall routed {len(harness.routed)} of {len(per_turn)} turns; the production "
            "scenario no longer reaches recall. Fix the scenario setup before trusting its budget.")
        assert harness.recorded, "trajectory recording emitted nothing; fix the scenario setup."
    else:
        assert not harness.routed and not harness.recorded, "the baseline scenario recalled or recorded"
    assert measured[0] <= budget[0] and measured[1] <= budget[1], (
        f"{scenario} {kind} turn: {measured[0]} SQL statements / {measured[1]} commits, "
        f"budget {budget[0]} / {budget[1]}. The change adds SQL to every turn. To find the new statements, "
        "run this test with KERNEL_SQL_BUDGET_DUMP=<dir> on the change and on its parent and diff "
        f"{scenario}-{kind}-turn{len(per_turn)}.sql. Remove them, or raise BUDGET with the reason in the "
        "change description.")
    if measured != budget:
        print(f"[kernel SQL budget] {scenario}/{kind} is below budget: lower BUDGET to {measured} "
              "in this change.")


# A production text turn whose history holds a memory tool result of an
# earlier turn (memory.plugin.MemoryToolProjection). The run re-reads that
# result's citations once, then reuses them; only a result of the current
# turn, which carries memory text, makes the kernel rebuild a request close
# to dispatch (refresh_before_dispatch). Measured 2026-12-09 at 225/44 before
# that (two builds per request, each re-reading the result); now the production
# text turn plus the run's one re-read: the Session, scope and Driver check in
# one transaction and the result's citations in another
# (docs/plans/v2-review7-fixes.md, R2). Lowered 2026-12-10 with BUDGET (R4, N1, Q2, Q3,
# and review 8's C2).
AFTER_MEMORY_READ_BUDGET = (189, 35)


async def test_turn_after_an_earlier_memory_read(counted, no_network, monkeypatch):
    from agent import loop
    from memory.tools import _transient_boundary
    from session.session import create_user_message, update_session
    from tool.framework.tool import ToolResult, define_tool

    harness = _harness(monkeypatch, "production")
    await update_session("s1", user_id="u1", title="budget", model="openai/gpt-4o")

    async def memory_search(args, ctx):
        # Citations of records the user does not have: the re-read finds none.
        references = [{"kind": "memory", "id": f"memory-{index}", "revision": 1} for index in range(3)]
        refs = await _transient_boundary(ctx, "memory_search", references)
        return ToolResult(title="memory_search", output="{}", metadata={"transient_memory_refs": refs})
    harness.tools["memory_search"] = define_tool(
        "memory_search", description="Search memory.", parameters=EchoArgs, execute=memory_search,
        sandbox_required=False, persisted_metadata=frozenset({"transient_memory_refs"}))
    calls = {"n": 0}

    async def provider(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            yield {"type": "tool_call", "tool": "memory_search", "args": {"text": "偏好"}, "call_id": "call_memory"}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
        else:
            yield {"type": "text_delta", "text": "好的，已收到。"}
            yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(harness.processor, "stream_llm", provider)
    builds = []
    prepare = loop._prepare_provider_attempt

    async def counted_prepare(*args, refresh_memory=True, **kwargs):
        builds.append(refresh_memory)
        return await prepare(*args, refresh_memory=refresh_memory, **kwargs)
    monkeypatch.setattr(loop, "_prepare_provider_attempt", counted_prepare)

    per_turn = []
    for turn in range(1, WARMUP_TURNS + 2):
        await create_user_message("s1", f"第 {turn} 轮：请简单回答。", model="openai/gpt-4o", user_id="u1")
        statements, commits = counted.statements, counted.commits
        builds.clear()
        assert await harness.loop.run_loop("s1", user_id="u1") is not None
        await settle_inbox_wake()
        per_turn.append((counted.statements - statements, counted.commits - commits))
    measured = per_turn[-1]
    print(f"\n[kernel SQL budget] production/text after a memory read: per turn = {per_turn}; "
          f"measured {measured}, budget {AFTER_MEMORY_READ_BUDGET}")
    assert not no_network, f"the offline scenario tried to reach the network: {no_network}"
    assert calls["n"] == WARMUP_TURNS + 2
    # One request build for the turn's one model request: the earlier turn's
    # citations need no second build before dispatch.
    assert builds == [False], builds
    assert measured[0] <= AFTER_MEMORY_READ_BUDGET[0] and measured[1] <= AFTER_MEMORY_READ_BUDGET[1], (
        f"production text turn after a memory read: {measured}, budget {AFTER_MEMORY_READ_BUDGET}")
    if measured != AFTER_MEMORY_READ_BUDGET:
        print(f"[kernel SQL budget] lower AFTER_MEMORY_READ_BUDGET to {measured} in this change.")
