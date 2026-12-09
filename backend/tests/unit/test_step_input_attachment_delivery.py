"""An attachment of input added to a running turn fails without ending that turn.

The boundary that opens a turn keeps its strict contract: if every input
fails for good a closing error ends the turn, and a transient failure leaves
the run to recovery. A later boundary only adds input to a turn that is
already running: a permanent failure settles that one input, and a transient
one keeps it claimed and is retried at the next boundary while the turn goes on.
See docs/plans/v2-review-fixes.md (缺陷 2, 缺陷 3).
"""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from api import sessions as api
from db.base import get_db_session
from db.models.agent_driver import AgentDriverState
from db.models.agent_event import AgentEvent
from db.models.agent_inbox import AgentInboxItem
from db.models.file_asset import FileAsset
from db.models.message import Message
from db.models.session import Session
from sandbox.assets import AssetDeliveryError
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_run_fencing_api import loop_harness  # noqa: F401
from tool.framework.tool import ToolResult, define_tool

USER = {"user_id": "u1", "workspace_id": "w1"}


class _Label(BaseModel):
    label: str


@pytest.fixture
async def turn(state, loop_harness, monkeypatch):
    """A turn whose first tool call receives a steer with a file; ``steps`` tool calls before the answer."""
    from agent import inbox

    async with get_db_session() as db:
        db.add(FileAsset(id="asset-1", user_id="u1", workspace_id="w1", name="brief.png",
                         oss_key="assets/u1/asset-1/brief.png", mime="image/png", size=3, status="ready",
                         source="user", created_at=datetime.now(timezone.utc)))
    deliveries = []
    harness = type("Turn", (), {"deliveries": deliveries, "steps": 1, "failures": []})()

    async def deliver(session_id, user_id, asset_ids, **kwargs):
        deliveries.append(kwargs["delivery_id"])
        if harness.failures:
            raise harness.failures.pop(0)
        return [f"/workspace/uploads/{asset_id}" for asset_id in asset_ids]
    monkeypatch.setattr("sandbox.assets.deliver_asset_ids", deliver)

    async def work(args, ctx):
        if args.label == "first":
            await inbox.accept_inbox_item(session_id="s1", user_id="u1", delivery="steer", prompt="Use this file",
                                          attachments=["asset-1"], client_id="steer", origin="human",
                                          origin_ref={"actor_user_id": "u1"})
        return ToolResult(output="worked")
    loop_harness.tools["work"] = define_tool("work", description="test only", parameters=_Label,
                                             execute=work, sandbox_required=False)
    calls = []

    async def provider(**kwargs):
        calls.append(kwargs)
        if len(calls) <= harness.steps:
            label = "first" if len(calls) == 1 else "again"
            yield {"type": "tool_call", "tool": next(iter(kwargs["tools"])), "call_id": f"call-{len(calls)}",
                   "invalid": False, "args": {"label": label}}
            yield {"type": "finish", "reason": "tool_calls", "usage": {}}
            return
        yield {"type": "text_delta", "text": "Done"}
        yield {"type": "finish", "reason": "stop", "usage": {}}
    monkeypatch.setattr(loop_harness.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    monkeypatch.setattr(api, "_remember_prompt_history", lambda *_: None)
    harness.calls = calls
    return harness


async def _run_turn():
    from agent import inbox

    await api.send_message_async("s1", api.PromptBody(text="Start the work", client_message_id="start"), USER)
    await inbox.quiesce_inbox_tasks(timeout=10)
    async with get_db_session() as db:
        rows = {row.client_id: row for row in await db.scalars(select(AgentInboxItem))}
        replies = list(await db.scalars(select(Message).where(Message.role == "assistant")
                                        .order_by(Message.created_at, Message.id)))
        finished = list(await db.scalars(select(AgentEvent).where(
            AgentEvent.kind == "turn.finished", AgentEvent.turn_id == rows["start"].turn_id)))
        session = await db.get(Session, "s1")
        driver = await db.get(AgentDriverState, "s1")
    return rows, replies, finished, session, driver


async def test_a_permanent_failure_settles_only_the_added_input(turn):
    turn.failures = [AssetDeliveryError(expected_asset_ids=["asset-1"], missing_asset_ids=["asset-1"],
                                        code="asset_source_changed", retryable=False)]

    rows, replies, finished, session, _ = await _run_turn()

    assert (rows["steer"].state, rows["steer"].outcome) == ("settled", "delivery_error")
    assert rows["steer"].result_message_id is None
    assert (rows["start"].state, rows["start"].outcome) == ("settled", "succeeded")
    # No closing error reply in the middle of the turn, and one end of the turn.
    assert [(reply.finish, reply.error) for reply in replies] == [("tool_calls", None), ("stop", None)]
    assert len(finished) == 1 and finished[0].message_id == replies[-1].id
    assert session.status == "idle"


async def test_a_transient_failure_is_retried_at_the_next_boundary_and_the_turn_goes_on(turn):
    turn.steps = 2
    turn.failures = [AssetDeliveryError(expected_asset_ids=["asset-1"], missing_asset_ids=["asset-1"],
                                        retryable=True)]

    rows, replies, finished, session, driver = await _run_turn()

    assert turn.deliveries == [rows["steer"].id, rows["steer"].id]
    assert [(row.state, row.outcome) for row in (rows["start"], rows["steer"])] == [
        ("settled", "succeeded"), ("settled", "succeeded")]
    assert rows["steer"].delivery_last_error is None and rows["steer"].delivery_attempts == 1
    assert [reply.finish for reply in replies] == ["tool_calls", "tool_calls", "stop"]
    assert len(finished) == 1 and len(turn.calls) == 3
    assert session.status == "idle" and (driver.phase, driver.run_id) == ("idle", None)
