"""How often a plain conversation's turn asks which Task executes it (review 7, Q2).

Each transaction of the turn that needs the answer reads it once
(assistant.scheduling.execution_task_locked): the input claim's steering
expiry and hold check share one read, and so do the release's steering expiry
and convergence. The run-end notice reads the link and the video jobs in one
statement. The answer is not kept across transactions: a running
conversation can be linked between two of them (test_assistant_scheduling).
Measured on the SQL budget scenario (tests/unit/test_kernel_turn_sql_budget.py).
"""
import pytest

from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import (  # noqa: F401  (fixtures)
    WARMUP_TURNS, _harness, _text_provider, _tool_provider, EchoArgs, counted, no_network,
    settle_inbox_wake, sqlite_only,
)

# Statements naming assistant_tasks in one turn. Before review 7: 10 and 16.
# A text turn: the admission's hold check, the two read-only hold reads of the
# run start and the step claim, the claim's steering expiry (its hold check
# reuses it), the model request's hold check, the result settlement, the
# release's steering expiry (its convergence reuses it), and the run-end
# notice. A tool turn adds a second step (hold read, claim, request check) and
# the tool dispatch's two hold reads.
TASK_LOOKUPS = {"text": 8, "tool": 13}


@pytest.mark.parametrize("kind", ["text", "tool"])
async def test_a_plain_turn_asks_for_its_task_once_per_transaction(kind, counted, no_network, monkeypatch):
    from session.session import create_user_message, update_session
    from tool.framework.tool import ToolResult, define_tool

    harness = _harness(monkeypatch, "baseline")
    await update_session("s1", user_id="u1", title="budget", model="openai/gpt-4o")
    if kind == "tool":
        async def echo(args, ctx):
            return ToolResult(title="echo", output=args.text or "ok")
        harness.tools["echo"] = define_tool(
            "echo", description="Echo text.", parameters=EchoArgs, execute=echo, sandbox_required=False)
    monkeypatch.setattr(harness.processor, "stream_llm", _tool_provider() if kind == "tool" else _text_provider())

    per_turn = []
    for turn in range(1, WARMUP_TURNS + 2):
        await create_user_message("s1", f"第 {turn} 轮：请简单回答。", model="openai/gpt-4o", user_id="u1")
        start = len(counted.text)
        assert await harness.loop.run_loop("s1", user_id="u1") is not None
        await settle_inbox_wake()
        per_turn.append(sum("assistant_tasks" in statement for statement in counted.text[start:]))
    assert not no_network
    assert per_turn[-1] == TASK_LOOKUPS[kind], per_turn
