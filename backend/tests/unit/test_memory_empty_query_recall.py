"""A turn with no text of its own does not route or search memory, and the model sees the same.

The newest user message of a cron run or a plan accept/reject has only
synthetic text, so recall's query is "". The legacy path asked the router and
then failed the empty search ("query must not be empty") on every step: a
warning, a router (JEV) call and debug-run rows each time, and a contribution
with no recall that also dropped the legacy user context. The turn now skips
both; the request it sends must stay byte for byte what the failure produced.
(A real failed read is now disclosed with a recall block; the skip is not a
failure, so the comparison takes that block off the failed run's requests.)
"""
import logging

from sqlalchemy import func, select

from db.models.memory_v2 import MemoryDebugRun
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import (  # noqa: F401
    EchoArgs, _harness, _tool_provider, no_network)

PROMPT = "Scheduled task: check the build and report."


def _without_disclosure(request: dict) -> dict:
    """A request as the failed read produced it before failures were disclosed: no leading recall block."""
    messages = []
    for message in request["messages"]:
        content = message.get("content")
        if message.get("role") == "user" and isinstance(content, str) and content.startswith("<memory_context>\n"):
            message = {**message, "content": content.split("</memory_context>\n\n", 1)[1]}
        messages.append(message)
    return {**request, "messages": messages}


async def _synthetic_turn(harness, session_id, monkeypatch):
    """One cron-like turn (a tool step, then a reply); every request and the prompt's memory flags."""
    import db.base as database
    from db.models.session import Session
    from question import runtime
    from session.session import create_user_message

    async with database.get_db_session() as db:
        if await db.get(Session, session_id) is None:
            db.add(Session(id=session_id, user_id="u1", workspace_id="w1", project_id="p1", title="Regression test",
                           agent="build", status="idle", model="openai/gpt-4o",
                           created_at=runtime.now(), updated_at=runtime.now()))
    requests = []
    provider = _tool_provider()

    async def recording(*args, **kwargs):
        requests.append({"system": kwargs["system"], "messages": kwargs["messages"],
                         "tools": sorted(kwargs["tools"]), "tool_choice": kwargs.get("tool_choice")})
        async for event in provider(*args, **kwargs):
            yield event
    monkeypatch.setattr(harness.processor, "stream_llm", recording)
    await create_user_message(session_id, PROMPT, synthetic=True, origin="system_recovery",
                              origin_ref={"entrypoint": "cron"}, model="openai/gpt-4o", user_id="u1")
    assert await harness.loop.run_loop(session_id, user_id="u1") is not None
    return requests


def _warnings(monkeypatch) -> list[str]:
    """Warnings of the loop's logger (OpenBox loggers do not propagate to caplog)."""
    lines = []
    handler = logging.Handler(logging.WARNING)
    handler.emit = lambda record: lines.append(record.getMessage())
    logger = logging.getLogger("openbox.agent.loop")
    logger.addHandler(handler)
    monkeypatch.setattr(logger, "disabled", False)
    return lines


async def test_an_empty_query_skips_recall_and_sends_the_same_request(state, no_network, monkeypatch):
    import db.base as database
    from memory import recall_ahead
    from tool.framework.tool import ToolResult, define_tool

    from core.config import get_config

    harness = _harness(monkeypatch, "production")
    get_config().memory.debug_view = True  # the recall's debug-run rows are kept
    warnings = _warnings(monkeypatch)

    async def echo(args, ctx):
        return ToolResult(title="echo", output="ok")
    harness.tools["echo"] = define_tool("echo", description="Echo text.", parameters=EchoArgs,
                                        execute=echo, sandbox_required=False)

    async def system(*args, include_user_memory=True, memory_packet=False, **kwargs):
        # Stands in for the real prompt: the legacy user context and settings sections follow these flags.
        return ["Test conversation", f"include_user_memory={include_user_memory}", f"memory_packet={memory_packet}"]
    monkeypatch.setattr(harness.loop, "_build_system_prompt", system)

    async def debug_runs():
        async with database.get_db_session() as db:
            return await db.scalar(select(func.count()).select_from(MemoryDebugRun))

    # Before: the router is asked and the empty search fails the recall. A
    # failed recall is not run again for the rest of its turn, so the second
    # step only repeats the notice.
    with monkeypatch.context() as before:
        before.setattr(recall_ahead, "nothing_to_recall", lambda *args: False, raising=False)
        failed = await _synthetic_turn(harness, "s3", monkeypatch)
    failures = [line for line in warnings if "Memory prefetch unavailable" in line]
    assert len(failures) == 1 and "query must not be empty" in failures[0]
    assert harness.routed == [""] and await debug_runs() == 1
    warnings.clear()

    skipped = await _synthetic_turn(harness, "s1", monkeypatch)
    assert not [line for line in warnings if "Memory prefetch unavailable" in line]
    assert harness.routed == [""], "the router was asked again"
    assert await debug_runs() == 1, "debug-run rows were written for the skipped recall"

    assert len(skipped) == len(failed) == 2
    # A real failure is now disclosed (test_memory_legacy_read_failure); that block is all it adds.
    from memory.orchestrator import UNAVAILABLE_NOTICE
    assert all(UNAVAILABLE_NOTICE in str(request) for request in failed)
    assert [_without_disclosure(request) for request in failed] == skipped
    assert skipped[0]["system"][1:3] == ["include_user_memory=False", "memory_packet=False"]
    assert PROMPT in skipped[0]["messages"][-1]["content"]
    assert "<memory_context>" not in str(skipped)


def test_only_the_legacy_routed_recall_of_an_empty_query_is_skipped():
    from core.config import MemoryConfig
    from memory.recall_ahead import nothing_to_recall

    routed = MemoryConfig(retrieval_v2=True, route_jev=True)
    assert nothing_to_recall("", "u1", routed) and nothing_to_recall(" \n", "u1", routed)
    assert not nothing_to_recall("记得我的偏好吗", "u1", routed)
    # Semantic recall reads an empty query without failing; unrouted legacy recall asks no router.
    assert not nothing_to_recall("", "u1", MemoryConfig(retrieval_v2=True, route_jev=True, semantic_recall=True))
    assert not nothing_to_recall("", "u1", MemoryConfig(retrieval_v2=True, route_jev=False))
