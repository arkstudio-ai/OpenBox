"""The generic parallel dispatcher must not corrupt shared desktop state."""

import pytest
from pydantic import BaseModel

from tool.framework.batch import BatchArgs, Invocation, execute as execute_batch
from tool.builtin.computer import computer_tool
from tool.framework.tool import ToolContext, ToolResult, define_tool
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.trajectory_producer_support import recording_spool  # noqa: F401


class NoArgs(BaseModel):
    pass


async def _install_batch_dispatcher(ctx, hooks=None):
    """Give ``ctx`` the production batch dispatcher, which saves each child under the step's message."""
    from agent.hooks import ToolHooks
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from question.runtime import now

    ctx.message_id, ctx.part_id = "m-batch", "parent"
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id=ctx.session_id, user_id=ctx.user_id,
                       role="assistant", created_at=now()))
    if hooks is None:
        hooks = ToolHooks(ctx.session_id, ctx.user_id)

        async def allow(*_args, **_kwargs):
            return None
        hooks.authorize_tool = allow
    ctx._nested_tool_runtime = NestedToolRuntime(hooks, ctx)
    return ctx


async def _batch_ctx(hooks=None, **fields):
    return await _install_batch_dispatcher(ToolContext(session_id="s1", user_id="u1", **fields), hooks)


@pytest.mark.parametrize("count", [0, 26])
async def test_batch_length_is_validated_before_any_child_dispatch(count):
    from tool.framework.batch import batch_tool, check_response_batch

    invoked = []
    async def child(_args, _ctx):
        invoked.append(True)
        return ToolResult(title="unexpected")

    tool = define_tool("child", description="test", parameters=NoArgs, execute=child, sandbox_required=False)
    ctx = ToolContext(_tool_execution_lookup={tool.id: tool})
    args = {"invocations": [{"tool": tool.id}] * count}
    assert check_response_batch([("batch", args)], {"batch": batch_tool, tool.id: tool})[1][0].metadata["blocked"]
    assert (await batch_tool.execute(args, ctx)).metadata["error_code"] == "invalid_arguments"
    assert not invoked
    schema = BatchArgs.model_json_schema()["properties"]["invocations"]
    assert (schema["minItems"], schema["maxItems"]) == (1, 25)


@pytest.mark.asyncio
async def test_generic_batch_rejects_computer(state, monkeypatch):
    import tool.framework.registry as registry

    monkeypatch.setitem(registry._tools, "computer", computer_tool)
    ctx = await _batch_ctx(available_tools=frozenset({"batch", "computer"}))

    result = await execute_batch(
        BatchArgs(invocations=[
            Invocation(tool="computer", parameters={"action": "screenshot"}),
        ]),
        ctx,
    )

    assert "not safe for parallel execution" in result.output
    assert "computer(action='batch'" in result.output


@pytest.mark.asyncio
async def test_nested_tool_cannot_escape_agent_allowlist(state, monkeypatch):
    import tool.framework.registry as registry

    called = False

    async def dangerous(_args, _ctx):
        nonlocal called
        called = True
        return ToolResult(title="bad", output="ran")

    tool = define_tool(
        "not_exposed",
        description="test",
        parameters=NoArgs,
        execute=dangerous,
    )
    monkeypatch.setitem(registry._tools, "not_exposed", tool)
    ctx = await _batch_ctx(available_tools=frozenset({"batch"}))

    result = await execute_batch(
        BatchArgs(invocations=[Invocation(tool="not_exposed", parameters={})]),
        ctx,
    )

    assert "not available to the current agent" in result.output
    assert called is False


@pytest.mark.asyncio
async def test_nested_tool_runs_permission_callback(state, monkeypatch):
    import tool.framework.registry as registry
    from agent.hooks import ToolHooks

    called = False

    async def harmless(_args, _ctx):
        nonlocal called
        called = True
        return ToolResult(title="ok", output="ran")

    tool = define_tool(
        "nested_test",
        description="test",
        parameters=NoArgs,
        execute=harmless,
    )
    monkeypatch.setitem(registry._tools, "nested_test", tool)

    async def deny(tool_id, args):
        assert tool_id == "nested_test"
        assert args == {}
        return ToolResult(title="Permission denied", output="blocked", metadata={"blocked": True})

    hooks = ToolHooks("s1", "u1")
    hooks.authorize_tool = deny
    ctx = await _batch_ctx(hooks, available_tools=frozenset({"batch", "nested_test"}))
    result = await execute_batch(
        BatchArgs(invocations=[Invocation(tool="nested_test", parameters={})]),
        ctx,
    )

    assert "Permission denied" in result.output
    assert called is False


async def test_nested_pause_propagates_to_the_parent_execution(state, monkeypatch):
    import tool.framework.registry as registry
    from assistant.scheduling import TaskHold, TaskSchedulingHeld

    async def interrupted(_args, _ctx):
        raise TaskSchedulingHeld(TaskHold("task", "paused", 2))

    nested = define_tool("nested_test", description="test", parameters=NoArgs,
        execute=interrupted, sandbox_required=False, parallel_safe=True)
    monkeypatch.setitem(registry._tools, "nested_test", nested)
    ctx = await _batch_ctx(available_tools=frozenset({"batch", "nested_test"}))
    with pytest.raises(TaskSchedulingHeld):
        await execute_batch(BatchArgs(invocations=[Invocation(tool="nested_test", parameters={})]), ctx)


async def test_batch_uses_the_frozen_alias_for_deadline_payment_limit_and_dispatch(monkeypatch):
    from agent.tools.runtime import StepToolBinding
    from image.tools.generate import image_gen_tool
    from tool.framework.batch import batch_tool, check_response_batch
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
    monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", "1")
    def admitted(calls):
        return check_response_batch(calls, lookup, aliases) == (None, {})

    assert admitted([("provider_batch", raw)])
    query = {"action": "models"}
    preview = {"action": "validate", "prompt": "check"}
    image_name = raw["invocations"][0]["tool"]
    assert admitted([("provider_batch", raw), (image_name, query)])
    mixed = {"invocations": [*raw["invocations"], {"tool": image_name, "parameters": query},
                             {"tool": image_name, "parameters": preview}]}
    assert admitted([("provider_batch", mixed)])

    over_limit = BatchArgs(invocations=raw["invocations"] * 2)
    assert (await execute_batch(over_limit, ctx)).metadata["failure_code"] == "image_batch_limit_exceeded"
    assert dispatched == []
    await execute_batch(BatchArgs(**raw), ctx)
    assert dispatched == [("image_gen", {"prompt": "sunset"})]


@pytest.mark.parametrize("bound", [True, False], ids=["step-binding", "registry"])
async def test_repaired_batch_uses_the_same_children_for_policy_deadline_and_dispatch(monkeypatch, bound):
    import json
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from agent.processor import _needs_runtime_preparation
    from tool.framework import registry
    from tool.framework.batch import batch_tool, check_response_batch
    from tool.framework.tool import tool_body_timeout

    seen = []
    tool = replace(batch_tool, id="local", body_timeout=lambda args, ctx: 900, check_batch=seen.append)
    lookup = {"local": tool, "batch": batch_tool}
    monkeypatch.setattr(registry, "_tools", {} if bound else lookup)
    dispatcher = AsyncMock()
    dispatcher.execute_batch.return_value = [ToolResult(title="accepted")]
    ctx = ToolContext(_tool_execution_lookup=lookup if bound else None, _nested_tool_runtime=dispatcher)
    children = [{"tool": "local", "parameters": {"value": 42}}]
    wire = {"invocations": json.dumps(children)}

    assert check_response_batch([("batch", wire)], ctx._tool_execution_lookup) == (None, {})
    assert seen == [(("local", {"value": 42}),)]
    assert tool_body_timeout(batch_tool, wire, ctx) == tool_body_timeout(batch_tool, {"invocations": children}, ctx) == 960
    assert (await batch_tool.execute(wire, ctx)).metadata["completed_count"] == 1
    dispatcher.execute_batch.assert_awaited_once_with([("local", {"value": 42})])
    assert _needs_runtime_preparation(batch_tool, wire, lookup) is False
    assert wire["invocations"] == json.dumps(children)
    invalid = check_response_batch([("batch", {"invocations": "invalid"})], ctx._tool_execution_lookup)[1][0]
    assert invalid.metadata["failure_code"] == "invalid_batch_arguments"


@pytest.mark.parametrize("nested", [False, True])
async def test_batch_counts_returned_receipts_separately_from_provider_outcomes(state, nested):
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
    if nested:
        ctx = ToolContext(_nested_tool_runtime=SimpleNamespace(execute_batch=AsyncMock(return_value=replies)),
                          _tool_execution_lookup={"job": job})
    else:
        ctx = await _batch_ctx(_tool_execution_lookup={"job": job})
    result = await execute_batch(BatchArgs(invocations=[
        Invocation(tool="job", parameters={"index": index}) for index in range(len(replies))]), ctx)
    assert result.metadata == {"returned_count": 5, "completed_count": 1, "failed_count": 1, "pending_count": 2,
        "unknown_count": 1, "remaining_count": 3, "pending": True, "error": True,
        "outcome_unknown": True, "do_not_retry": True}
    assert "1 completed, 1 failed, 3 remaining (2 pending, 1 outcome unknown, 5 calls returned)" in result.title


async def test_batch_commits_terminal_hooks_in_model_order(state, monkeypatch):
    import asyncio
    from agent.hooks import ToolHooks

    second_returned = asyncio.Event()
    body_order, commits = [], []

    async def first(_args, _ctx):
        await asyncio.wait_for(second_returned.wait(), 2)
        body_order.append("first")
        return ToolResult(title="first")

    async def second(_args, _ctx):
        body_order.append("second")
        second_returned.set()
        return ToolResult(title="second")

    tools = {name: define_tool(name, description=name, parameters=NoArgs, execute=body,
                               sandbox_required=False, parallel_safe=True)
             for name, body in (("first", first), ("second", second))}
    finalize = ToolHooks.finalize_execute

    async def observe(self, prepared, outcome):
        commits.append(prepared.tool_id)
        return await finalize(self, prepared, outcome)

    monkeypatch.setattr(ToolHooks, "finalize_execute", observe)
    ctx = await _batch_ctx(available_tools=frozenset(tools), _tool_execution_lookup=tools)
    args = BatchArgs(invocations=[Invocation(tool=name, parameters={}) for name in tools])
    result = await execute_batch(args, ctx)
    assert body_order == ["second", "first"]
    assert commits == ["first", "second"]
    assert result.metadata["completed_count"] == 2


async def test_batch_timeout_uses_terminal_hook_and_preserves_uncertainty(state, monkeypatch):
    import asyncio
    from agent.hooks import ToolHooks

    async def waiting(_args, _ctx):
        await asyncio.Event().wait()

    tool = define_tool("waiting", description="wait", parameters=NoArgs, execute=waiting,
                       sandbox_required=False, body_timeout=lambda *_: 0.02)
    finalize = ToolHooks.finalize_execute
    terminals = []

    async def observe(self, prepared, outcome):
        terminals.append((prepared.tool_id, outcome.terminal_event, outcome.result.metadata["failure_code"]))
        return await finalize(self, prepared, outcome)

    monkeypatch.setattr(ToolHooks, "finalize_execute", observe)
    ctx = await _batch_ctx(available_tools=frozenset({"waiting"}), _tool_execution_lookup={"waiting": tool})
    result = await execute_batch(BatchArgs(invocations=[Invocation(tool="waiting", parameters={})]), ctx)
    assert terminals == [("waiting", "error", "tool_timeout")]
    assert result.metadata["unknown_count"] == 1
    assert result.metadata["do_not_retry"]


async def test_batch_preserves_a_finished_sibling_when_an_earlier_slot_raises(state, monkeypatch):
    import asyncio
    from agent.hooks import ToolHooks
    from assistant.scheduling import TaskHold, TaskSchedulingHeld

    returned = asyncio.Event()

    async def held(_args, _ctx):
        await asyncio.wait_for(returned.wait(), 2)
        raise TaskSchedulingHeld(TaskHold("task", "paused", 2))

    async def charged(_args, _ctx):
        return ToolResult(title="paid receipt")

    tools = {name: define_tool(name, description=name, parameters=NoArgs, execute=body,
                               sandbox_required=False, parallel_safe=True)
             for name, body in (("held", held), ("charged", charged))}
    dispatch = ToolHooks.dispatch_execute
    terminals = []
    finalize = ToolHooks.finalize_execute

    async def signal_receipt(self, prepared):
        outcome = await dispatch(self, prepared)
        if prepared.tool_id == "charged":
            returned.set()
        return outcome

    async def observe(self, prepared, outcome):
        terminals.append((prepared.tool_id, outcome.result.title))
        return await finalize(self, prepared, outcome)

    monkeypatch.setattr(ToolHooks, "dispatch_execute", signal_receipt)
    monkeypatch.setattr(ToolHooks, "finalize_execute", observe)
    ctx = await _batch_ctx(_tool_execution_lookup=tools)
    calls = BatchArgs(invocations=[Invocation(tool=name, parameters={}) for name in tools])
    with pytest.raises(TaskSchedulingHeld):
        await execute_batch(calls, ctx)
    # The raising slot had started, so its outcome is unknown; the sibling keeps its receipt.
    assert terminals == [("held", "Tool outcome unknown"), ("charged", "paid receipt")]


async def test_a_batch_records_each_child_call_under_the_batch_call(state, recording_spool):
    from tool.framework.batch import batch_tool
    from trajectory import TraceContext
    from trajectory.capture import call_state, set_call_state

    async def body(_args, _ctx):
        return ToolResult(title="done")

    tools = {name: define_tool(name, description=name, parameters=NoArgs, execute=body,
                               sandbox_required=False, parallel_safe=True) for name in ("first", "second")}
    ctx = await _batch_ctx(available_tools=frozenset(tools), _tool_execution_lookup=tools)
    hooks = ctx._nested_tool_runtime.hooks
    set_call_state(ctx, "context", TraceContext("u1", "s1", turn_id="turn", run_id="run", step_id="step"))
    args = {"invocations": [{"tool": name, "parameters": {}} for name in tools]}
    result = await hooks.wrap_execute("batch", batch_tool.execute, args, ctx, part_id="parent",
                                      tool_info=batch_tool, provider_call_id="provider-batch")

    assert result.metadata["completed_count"] == 2
    calls = {}
    for event in recording_spool.events("tool.requested", "tool.started", "tool.finished"):
        calls.setdefault(event["call_id"], []).append(event)
    parent = calls.pop("parent")
    # Each child is its own call under the batch call; the batch stays a step-level call.
    assert sorted(recorded[0]["data"]["tool"] for recorded in calls.values()) == ["first", "second"]
    for recorded in calls.values():
        assert [event["type"] for event in recorded] == ["tool.requested", "tool.started", "tool.finished"]
        assert {event["parent_call_id"] for event in recorded} == {"parent"}
        assert recorded[0]["data"]["provider_call_id"] is None
    assert [event["type"] for event in parent] == ["tool.requested", "tool.started", "tool.finished"]
    assert all(event.get("parent_call_id") is None for event in parent)
    assert parent[0]["data"]["provider_call_id"] == "provider-batch"
    # The batch's own context is still the batch call's, not its last child's.
    assert call_state(ctx, "context").call_id == "parent"
