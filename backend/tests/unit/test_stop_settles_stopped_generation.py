"""Stop during streaming closes what the stopped generation owned.

A Stop revokes the run before it waits for it, so the run's next fenced
write fails and it releases without its own finalization. Stop's maintenance
generation then settles that generation's claimed input as ``aborted`` and
closes its unfinished reply and open tool cards; the orphan scan does the
same for rows an earlier build left claimed.
See docs/plans/v2-review-fixes.md (缺陷 1).
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel
from sqlalchemy import select, update

from api import sessions as api
from db.base import get_db_session
from db.models.agent_driver import AgentDriverState
from db.models.agent_inbox import AgentInboxItem
from db.models.message import Message
from db.models.part import Part
from tests.unit.event_log_parity import verify_agent_event_parity
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_run_fencing_api import loop_harness  # noqa: F401
from tool.framework.tool import ToolResult, define_tool

USER = {"user_id": "u1", "workspace_id": "w1"}


class _Label(BaseModel):
    label: str


@pytest.fixture
def streaming(loop_harness, monkeypatch):
    """The first provider call streams (text, or a slow tool call) and then hangs until Stop."""
    started = asyncio.Event()
    calls = []
    scenario = SimpleNamespace(started=started, calls=calls, tool=False)

    async def slow(args, ctx):
        started.set()
        await ctx.abort.wait()
        return ToolResult(output="stopped halfway")
    loop_harness.tools["slow"] = define_tool("slow", description="test only", parameters=_Label,
                                             execute=slow, sandbox_required=False)

    async def provider(**kwargs):
        calls.append(str(kwargs["messages"]))
        if len(calls) == 1 and scenario.tool:
            yield {"type": "tool_call", "tool": next(iter(kwargs["tools"])), "call_id": "slow-call",
                   "invalid": False, "args": {"label": "work"}}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
            return
        if len(calls) == 1:
            yield {"type": "text_delta", "text": "Partial answer"}
            started.set()
            await asyncio.Event().wait()
        yield {"type": "text_delta", "text": "Done"}
        yield {"type": "finish", "reason": "stop", "usage": {}}

    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    monkeypatch.setattr(api, "_remember_prompt_history", lambda *_: None)
    return scenario


async def _rows():
    async with get_db_session() as db:
        return {row.client_id: row for row in await db.scalars(select(AgentInboxItem))}


async def _replies():
    async with get_db_session() as db:
        return list(await db.scalars(select(Message).where(
            Message.session_id == "s1", Message.role == "assistant").order_by(Message.created_at, Message.id)))


async def _tool_parts():
    async with get_db_session() as db:
        return [part.data for part in await db.scalars(select(Part).where(
            Part.session_id == "s1", Part.type == "tool"))]


async def _assert_stopped_generation_closed(client_id):
    row = (await _rows())[client_id]
    assert (row.state, row.outcome) == ("settled", "aborted")
    replies = await _replies()
    assert [reply.finish for reply in replies] == ["aborted"]
    assert row.result_message_id == replies[-1].id
    assert all(part["status"] not in {"pending", "running"} for part in await _tool_parts())
    async with get_db_session() as db:
        driver = await db.get(AgentDriverState, "s1")
        assert (driver.phase, driver.run_id) == ("idle", None)
    parity = await verify_agent_event_parity("s1", user_id="u1", require_closed=True)
    assert parity.projection_matches
    assert not (parity.open_step_ids or parity.open_tool_part_ids or parity.unfinished_message_ids)
    # Only the interruption note stays open: it opens the next prompt's turn.
    assert not [turn for turn in parity.open_turn_ids if turn.endswith(f":{row.turn_id}")]


async def _stop_during_first_step(scenario, client_id):
    await api.send_message_async("s1", api.PromptBody(text="Write a long story", client_message_id=client_id), USER)
    await asyncio.wait_for(scenario.started.wait(), timeout=5)
    await api.abort_session("s1", USER)


async def test_stop_while_streaming_settles_the_claimed_input_and_closes_the_reply(state, streaming):
    await _stop_during_first_step(streaming, "story")

    await _assert_stopped_generation_closed("story")
    history = (await api.get_history("s1", current_user=USER))["messages"]
    assert [message["finish"] for message in history if message["role"] == "assistant"] == ["aborted"]
    assert history[-1]["client_message_id"].startswith("tabort:")


async def test_stop_while_a_tool_runs_closes_its_card(state, streaming):
    streaming.tool = True
    await _stop_during_first_step(streaming, "tool")

    await _assert_stopped_generation_closed("tool")
    [card] = await _tool_parts()
    assert card["status"] == "error"


async def test_synchronous_send_returns_the_stopped_reply(state, streaming):
    waiting = asyncio.create_task(api.send_message("s1", api.PromptBody(
        text="Write a long story", client_message_id="sync-story"), USER))
    await asyncio.wait_for(streaming.started.wait(), timeout=5)

    await api.abort_session("s1", USER)

    answer = await asyncio.wait_for(waiting, timeout=5)
    assert answer["finish"] == "aborted"
    await _assert_stopped_generation_closed("sync-story")


async def test_orphan_scan_settles_a_generation_an_earlier_stop_left_claimed(state, streaming, monkeypatch):
    from agent import inbox

    with monkeypatch.context() as earlier_build:
        earlier_build.setattr("agent.recovery.settle_stopped_generation", AsyncMock(return_value=()))
        await _stop_during_first_step(streaming, "stuck")
    assert (await _rows())["stuck"].state == "claimed"
    assert [reply.finish for reply in await _replies()] == [None]
    assert await inbox.settle_orphaned_claims() == 0  # still within the claim window
    async with get_db_session() as db:
        await db.execute(update(AgentInboxItem).values(
            claim_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))

    assert await inbox.settle_orphaned_claims() == 1

    await _assert_stopped_generation_closed("stuck")
