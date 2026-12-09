"""Offline wall-time benchmark of one agent turn (not collected by default).

The same harness as the SQL budget gate (tests/unit/test_kernel_turn_sql_budget.py):
the real run_loop and persistence on the migration-backed SQLite database, a
provider that answers at once, no sandbox, stubbed system prompt and tool
catalogue. It times what the gate only counts. Wall time varies between runs
by 10-15 % (docs/KERNEL_DSH_COMPARISON_20261128.md, section 13), so compare
medians over several runs, and keep the gate on the deterministic counts.

Run explicitly, once per scenario and kind:
    cd backend && TRAJECTORY_RECORDING_ENABLED=false LITELLM_MODE=PRODUCTION \
        LITELLM_LOCAL_MODEL_COST_MAP=True KERNEL_TURN_BENCH_TURNS=100 \
        KERNEL_TURN_BENCH_OUT=<file.jsonl> \
        python -m pytest tests/unit/bench_kernel_turn.py -q -p no:cacheprovider -s

Per turn it records the statements, the commits, the local time before the
first provider call ("pre_model_ms") and the whole turn ("turn_ms"), and
prints the medians of turns 1-5 and of the last ten turns.
"""
import json
import os
import statistics
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event

import db.base as database
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import (  # noqa: F401
    EchoArgs, _harness, _text_provider, _tool_provider, no_network, settle_inbox_wake, sqlite_only)

TURNS = int(os.environ.get("KERNEL_TURN_BENCH_TURNS", "100"))


def _median(values):
    return round(statistics.median(values), 1) if values else None


@pytest.mark.parametrize("kind", ["text", "tool"])
@pytest.mark.parametrize("scenario", ["baseline", "production"])
async def test_turn_wall_time(scenario, kind, state, no_network, monkeypatch):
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
    clock = SimpleNamespace(first_call=None)

    def timed(*args, **kwargs):
        if clock.first_call is None:
            clock.first_call = time.perf_counter()
        return provider(*args, **kwargs)
    monkeypatch.setattr(harness.processor, "stream_llm", timed)

    seen = SimpleNamespace(statements=0, commits=0)

    def on_statement(*_args):
        seen.statements += 1

    def on_commit(_conn):
        seen.commits += 1
    engine = database._engine.sync_engine
    event.listen(engine, "before_cursor_execute", on_statement)
    event.listen(engine, "commit", on_commit)
    rows = []
    try:
        for turn in range(1, TURNS + 1):
            await create_user_message("s1", f"第 {turn} 轮：请简单回答。", model="openai/gpt-4o", user_id="u1")
            statements, commits = seen.statements, seen.commits
            clock.first_call = None
            started = time.perf_counter()
            assert await harness.loop.run_loop("s1", user_id="u1") is not None
            finished = time.perf_counter()
            await settle_inbox_wake()
            rows.append({
                "scenario": scenario, "kind": kind, "turn": turn,
                "statements": seen.statements - statements, "commits": seen.commits - commits,
                "pre_model_ms": (clock.first_call - started) * 1000 if clock.first_call else None,
                "turn_ms": (finished - started) * 1000,
            })
    finally:
        event.remove(engine, "before_cursor_execute", on_statement)
        event.remove(engine, "commit", on_commit)
    assert not no_network, f"the offline benchmark tried to reach the network: {no_network}"
    out = os.environ.get("KERNEL_TURN_BENCH_OUT")
    if out:
        with Path(out).open("a", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row) + "\n")
    first, last = rows[:5], rows[-10:]
    print(f"\n[kernel turn bench] {scenario}/{kind}: SQL/commits (last turn) "
          f"{rows[-1]['statements']}/{rows[-1]['commits']}; pre-model ms turns 1-5 "
          f"{_median([r['pre_model_ms'] for r in first])}, last 10 {_median([r['pre_model_ms'] for r in last])}; "
          f"turn ms turns 1-5 {_median([r['turn_ms'] for r in first])}, last 10 "
          f"{_median([r['turn_ms'] for r in last])}")
