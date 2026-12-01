"""The generic parallel dispatcher must not corrupt shared desktop state."""

import pytest

from tool.batch import BatchArgs, Invocation, execute as execute_batch
from tool.computer import computer_tool
from tool.tool import ToolContext, ToolResult, define_tool


@pytest.mark.asyncio
async def test_generic_batch_rejects_computer(monkeypatch):
    import tool.registry as registry

    monkeypatch.setitem(registry._tools, "computer", computer_tool)
    ctx = ToolContext(available_tools=frozenset({"batch", "computer"}))

    result = await execute_batch(
        BatchArgs(invocations=[
            Invocation(tool="computer", parameters={"action": "screenshot"}),
        ]),
        ctx,
    )

    assert "not safe for parallel execution" in result.output
    assert "computer(action='batch'" in result.output


@pytest.mark.asyncio
async def test_nested_tool_cannot_escape_agent_allowlist(monkeypatch):
    import tool.registry as registry

    called = False

    async def dangerous(_args, _ctx):
        nonlocal called
        called = True
        return ToolResult(title="bad", output="ran")

    tool = define_tool(
        "not_exposed",
        description="test",
        parameters=BatchArgs,
        execute=dangerous,
    )
    monkeypatch.setitem(registry._tools, "not_exposed", tool)
    ctx = ToolContext(available_tools=frozenset({"batch"}))

    result = await execute_batch(
        BatchArgs(invocations=[Invocation(tool="not_exposed", parameters={})]),
        ctx,
    )

    assert "not available to the current agent" in result.output
    assert called is False


@pytest.mark.asyncio
async def test_nested_tool_runs_permission_callback(monkeypatch):
    import tool.registry as registry

    called = False

    async def harmless(_args, _ctx):
        nonlocal called
        called = True
        return ToolResult(title="ok", output="ran")

    tool = define_tool(
        "nested_test",
        description="test",
        parameters=BatchArgs,
        execute=harmless,
    )
    monkeypatch.setitem(registry._tools, "nested_test", tool)

    async def deny(tool_id, args):
        assert tool_id == "nested_test"
        assert args == {}
        return ToolResult(title="Permission denied", output="blocked", metadata={"blocked": True})

    ctx = ToolContext(
        available_tools=frozenset({"batch", "nested_test"}),
        _authorize_tool=deny,
    )
    result = await execute_batch(
        BatchArgs(invocations=[Invocation(tool="nested_test", parameters={})]),
        ctx,
    )

    assert "Permission denied" in result.output
    assert called is False


async def test_nested_pause_propagates_to_the_parent_execution(monkeypatch):
    import tool.registry as registry
    from assistant.scheduling import TaskHold, TaskSchedulingHeld

    async def interrupted(_args, _ctx):
        raise TaskSchedulingHeld(TaskHold("task", "paused", 2))

    async def allow(*_args):
        return None

    nested = define_tool("nested_test", description="test", parameters=BatchArgs,
        execute=interrupted, sandbox_required=False, parallel_safe=True)
    monkeypatch.setitem(registry._tools, "nested_test", nested)
    ctx = ToolContext(available_tools=frozenset({"batch", "nested_test"}), _authorize_tool=allow)
    with pytest.raises(TaskSchedulingHeld):
        await execute_batch(BatchArgs(invocations=[Invocation(tool="nested_test", parameters={"invocations": []})]), ctx)


async def test_batch_uses_the_frozen_alias_for_deadline_payment_limit_and_dispatch(monkeypatch):
    from agent.tools.runtime import StepToolBinding
    from image.tools.generate import image_gen_tool
    from tool.framework.batch import batch_tool, image_call_count
    from tool.framework.tool import tool_body_timeout

    lookup = {"image_gen": image_gen_tool, "batch": batch_tool}
    aliases = {"provider_image": "image_gen", "provider_batch": "batch"}
    binding = StepToolBinding(lookup, frozenset(lookup), aliases, "digest", "test")
    dispatched = []

    class Dispatcher:
        async def execute_batch(self, invocations):
            dispatched.extend(invocations)
            return [ToolResult() for _ in invocations]

    ctx = ToolContext(_step_tool_binding=binding, _tool_execution_lookup={}, _nested_tool_runtime=Dispatcher())
    raw = {"invocations": [{"tool": "provider_image", "parameters": {"prompt": "sunset"}}]}
    expected = 60 + tool_body_timeout(image_gen_tool, {"prompt": "sunset"}, ctx)
    assert tool_body_timeout(batch_tool, raw, ctx) == expected
    assert tool_body_timeout(batch_tool, {"invocations": [{"tool": "image_gen"}]}, ctx) == expected
    assert image_call_count("provider_batch", raw, lookup, aliases) == 1
    query = {"action": "models"}
    preview = {"action": "validate", "prompt": "check"}
    image_name = raw["invocations"][0]["tool"]
    assert image_call_count(image_name, query, lookup, aliases) == 0
    mixed = {"invocations": [*raw["invocations"], {"tool": image_name, "parameters": query},
                             {"tool": image_name, "parameters": preview}]}
    assert image_call_count("provider_batch", mixed, lookup, aliases) == 1

    monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", "1")
    over_limit = BatchArgs(invocations=raw["invocations"] * 2)
    assert (await execute_batch(over_limit, ctx)).metadata["failure_code"] == "image_batch_limit_exceeded"
    assert dispatched == []
    await execute_batch(BatchArgs(**raw), ctx)
    assert dispatched == [("image_gen", {"prompt": "sunset"})]


@pytest.mark.parametrize("nested", [False, True])
async def test_batch_counts_returned_receipts_separately_from_provider_outcomes(nested):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from pydantic import BaseModel

    class Item(BaseModel):
        index: int

    replies = [ToolResult(title=str(i), metadata=state) for i, state in enumerate([
        {"error": True, "pending": True, "do_not_retry": True}, {"pending": True},
        {"error": True, "outcome_unknown": True}, {"error": True}, {},
    ])]

    async def body(params, _ctx):
        return replies[Item.model_validate(params).index]

    job = define_tool("job", description="Read job", parameters=Item, execute=body, sandbox_required=False)
    dispatcher = SimpleNamespace(execute_batch=AsyncMock(return_value=replies)) if nested else None
    ctx = ToolContext(_nested_tool_runtime=dispatcher, _tool_execution_lookup={"job": job},
                      _authorize_tool=AsyncMock(return_value=None))
    result = await execute_batch(BatchArgs(invocations=[
        Invocation(tool="job", parameters={"index": index}) for index in range(len(replies))]), ctx)
    assert result.metadata == {"returned_count": 5, "completed_count": 1, "failed_count": 1, "pending_count": 2,
        "unknown_count": 1, "remaining_count": 3, "pending": True, "error": True,
        "outcome_unknown": True, "do_not_retry": True}
    assert "1 completed, 1 failed, 3 remaining (2 pending, 1 outcome unknown, 5 calls returned)" in result.title
