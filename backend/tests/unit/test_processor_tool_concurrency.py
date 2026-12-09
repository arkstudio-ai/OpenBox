"""Processor integration for staged policy, parallel bodies and ordered commit."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from agent import processor as processor_mod
from agent.agent import AgentDef
from agent.run_fence import LeaseLostError
from agent.hooks import ToolHooks
from agent.processor import process_step
from models.message import ToolPartData
from tests.support.step_binding import step_binding
from tool.framework.tool import ToolContext, ToolInfo, ToolResult


class Args(BaseModel):
    """The mocked calls' arguments; the dispatcher validates each call against it before the body runs."""
    id: str = ""


def tool_info(tool_id: str, body, *, parallel_safe: bool) -> ToolInfo:
    return ToolInfo(
        id=tool_id,
        description=tool_id,
        parameters=Args,
        execute=body,
        sandbox_required=False,
        parallel_safe=parallel_safe,
    )


def tool_events(calls: list[tuple[str, str]]) -> list[dict]:
    return [
        *[
            {
                "type": "tool_call",
                "tool": tool,
                "args": {"id": call_id},
                "call_id": call_id,
                "invalid": False,
            }
            for call_id, tool in calls
        ],
        {"type": "finish", "reason": "tool_calls", "usage": {}},
    ]


def stream_of(events: list[dict]):
    async def stream(**_kwargs):
        for event in events:
            yield event

    return stream


async def until(predicate) -> None:
    for _ in range(1000):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition did not become true")


async def test_independent_native_calls_keep_the_valid_result_when_a_sibling_has_invalid_args(monkeypatch, processor_spy):
    from pydantic import BaseModel
    from tool.framework.tool import define_tool

    class ReadArgs(BaseModel):
        key: str

    reads = []
    async def read(args, ctx):
        reads.append(args.key)
        return ToolResult(title="Read", output=args.key)

    tool = define_tool("read_item", description="test read", parameters=ReadArgs, execute=read, sandbox_required=False)
    hooks = ToolHooks(session_id="session", user_id="user")
    async def allow(*_args, **_kwargs):
        return None
    hooks.authorize_tool = allow
    events = tool_events([("one", tool.id), ("two", tool.id)])
    events[0]["args"], events[1]["args"] = {"key": "first"}, {}
    await run_step(monkeypatch, tools={tool.id: tool}, hooks=hooks, ctx=ToolContext(),
                   abort=asyncio.Event(), stream=stream_of(events))
    assert reads == ["first"]
    terminal = [part for part in processor_spy[0] if part["status"] in ("completed", "error")]
    assert [(p["status"], p["metadata"].get("error_code")) for p in terminal] == [
        ("completed", None), ("error", "invalid_arguments")]


async def test_blocked_native_result_emits_error_and_persists_error(monkeypatch, processor_spy):
    async def refused(_args, _ctx):
        return ToolResult(title="Declined", output="Approval was declined.", metadata={"blocked": True})
    async def allow(*_args, **_kwargs):
        return None

    tool = tool_info("sample", refused, parallel_safe=False)
    hooks = ToolHooks("session", "user")
    hooks.authorize_tool = allow
    await run_step(monkeypatch, tools={tool.id: tool}, hooks=hooks, ctx=ToolContext(),
                   abort=asyncio.Event(), stream=stream_of(tool_events([("call", tool.id)])))
    saves, events = processor_spy
    part = saves[-1]
    assert part["status"] == "error" and part["error"] == "Approval was declined."
    assert [kind for kind, payload in events if payload.get("partId") == part["id"]
            and kind in {"tool.running", "tool.completed", "tool.error"}] == ["tool.running", "tool.error"]


async def test_native_image_calls_over_limit_are_all_closed_before_dispatch(monkeypatch, processor_spy):
    monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", "2")
    async def body(_args, _ctx):
        pytest.fail("An over-limit native image batch reached the provider")
    await run_step(monkeypatch, tools={"image_gen": tool_info("image_gen", body, parallel_safe=False)},
        hooks=ToolHooks(session_id="session", user_id="user"), ctx=ToolContext(), abort=asyncio.Event(),
        stream=stream_of(tool_events([(f"image-{i}", "image_gen") for i in range(3)])))
    saves, _ = processor_spy
    terminal = [s for s in saves if s["status"] == "error"]
    assert len(terminal) == 3
    assert all(s["metadata"]["failure_code"] == "image_batch_limit_exceeded" for s in terminal)


@pytest.fixture
def processor_spy(monkeypatch):
    saves: list[dict] = []
    bus_events: list[tuple[str, dict]] = []

    async def save(part, *, is_new=False, **_kwargs):
        if isinstance(part, ToolPartData):
            saves.append({
                "id": part.id,
                "tool": part.tool,
                "status": part.status.value,
                "input": dict(part.input),
                "output": part.output,
                "error": part.error,
                "metadata": dict(part.metadata or {}),
                "is_new": is_new,
            })

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(processor_mod, "save_part", save)
    monkeypatch.setattr(processor_mod, "update_session", noop)
    monkeypatch.setattr(processor_mod, "update_message_info", noop)
    monkeypatch.setattr(
        processor_mod.bus,
        "publish",
        lambda event, payload: bus_events.append((event, payload)),
    )
    return saves, bus_events


async def run_step(
    monkeypatch,
    *,
    tools: dict[str, ToolInfo],
    hooks: ToolHooks,
    ctx: ToolContext,
    abort: asyncio.Event,
    stream,
    tool_body_timeout_seconds: float | None = None,
    binding=None,
):
    monkeypatch.setattr(processor_mod, "stream_llm", stream)
    timeout_kwargs = (
        {"tool_body_timeout_seconds": tool_body_timeout_seconds}
        if tool_body_timeout_seconds is not None
        else {}
    )
    return await process_step(
        session_id="session",
        user_id="user",
        agent_def=AgentDef(name="build", description="test"),
        system=[],
        llm_messages=[],
        tools=tools,
        model_id="test/model",
        ctx=ctx,
        hooks=hooks,
        assistant_info=SimpleNamespace(id="assistant", error=None),
        abort=abort,
        doom_loop_history=[],
        binding=binding or step_binding(tools),
        **timeout_kwargs,
    )


@pytest.mark.parametrize("stage", ["prepare", "dispatch", "body"])
async def test_task_hold_preserves_whether_tool_body_started(monkeypatch, processor_spy, stage):
    from assistant.scheduling import TaskHold, TaskSchedulingHeld
    saves, events = processor_spy
    abort = asyncio.Event()
    ctx = ToolContext(abort=abort)
    checks, bodies = [], []
    publish = processor_mod.bus.publish

    def publish_after_save(event, payload):
        if event == "tool.error":
            assert any(part["id"] == payload["partId"] and part["status"] == "error" for part in saves)
        publish(event, payload)

    monkeypatch.setattr(processor_mod.bus, "publish", publish_after_save)

    async def allowed(_call):
        checks.append(True)
        if (stage == "prepare" and len(checks) == 1) or (stage == "dispatch" and len(checks) == 2):
            raise TaskSchedulingHeld(TaskHold("task", "paused", 2))

    async def body(args, _ctx):
        bodies.append(args)
        # A later boundary in a partially executed tool observes the pause.
        raise TaskSchedulingHeld(TaskHold("task", "paused", 2))

    async def authorize(*_args):
        return None

    hooks = ToolHooks("session", "user")
    monkeypatch.setattr(ctx, "assert_dispatch_allowed", allowed)
    monkeypatch.setattr(hooks, "authorize_tool", authorize)
    await run_step(monkeypatch, tools={"controlled": tool_info("controlled", body, parallel_safe=False)},
        hooks=hooks, ctx=ctx, abort=abort, stream=stream_of(tool_events([("c1", "controlled")])))
    terminal = [save for save in saves if save["status"] == "error"]
    assert len(terminal) == 1
    assert terminal[0]["metadata"].get("execution_outcome") == ("unknown" if stage == "body" else "not_started")
    lifecycle = [event for event, payload in events if payload.get("partId") == terminal[0]["id"]
                 and event in {"tool.running", "tool.completed", "tool.error"}]
    assert lifecycle == (["tool.running", "tool.error"] if stage == "body" else [])
    assert len(bodies) == (1 if stage == "body" else 0)
    assert abort.is_set()


@pytest.mark.asyncio
async def test_processor_orders_permission_terminal_sse_parts_and_context(
    monkeypatch,
    processor_spy,
):
    saves, bus_events = processor_spy
    gates = {call_id: asyncio.Event() for call_id in ("c1", "c2", "c3")}
    authorized: list[str] = []
    started: list[tuple[str, str]] = []
    finished: list[str] = []

    async def body(args, ctx):
        call_id = args["id"]
        started.append((call_id, ctx.part_id))
        await gates[call_id].wait()
        finished.append(call_id)
        return ToolResult(title=call_id, output=f"done-{call_id}")

    info = tool_info("parallel", body, parallel_safe=True)
    hooks = ToolHooks("session", "user")

    async def authorize(_tool_id, args):
        authorized.append(args["id"])
        return None

    monkeypatch.setattr(hooks, "authorize_tool", authorize)
    ctx = ToolContext()
    running = asyncio.create_task(run_step(
        monkeypatch,
        tools={"parallel": info},
        hooks=hooks,
        ctx=ctx,
        abort=asyncio.Event(),
        stream=stream_of(tool_events([
            ("c1", "parallel"),
            ("c2", "parallel"),
            ("c3", "parallel"),
        ])),
    ))

    await until(lambda: len(started) == 3)
    assert authorized == ["c1", "c2", "c3"]
    assert len({part_id for _, part_id in started}) == 3

    gates["c3"].set()
    gates["c2"].set()
    await until(lambda: set(finished) == {"c2", "c3"})
    assert not [save for save in saves if save["status"] == "completed"]
    assert not [event for event, _ in bus_events if event == "tool.completed"]

    gates["c1"].set()
    result = await running

    completed = [save for save in saves if save["status"] == "completed"]
    assert [save["input"]["id"] for save in completed] == ["c1", "c2", "c3"]
    terminal = [payload for event, payload in bus_events if event == "tool.completed"]
    assert [payload["title"] for payload in terminal] == ["c1", "c2", "c3"]
    assert [part.input["id"] for part in result.completed_tool_parts] == [
        "c1",
        "c2",
        "c3",
    ]
    assert ctx.part_id == completed[-1]["id"]


async def test_a_call_whose_approval_outlives_the_process_waits_while_its_sibling_completes(
    monkeypatch,
    processor_spy,
):
    """A shutdown parks a call on its approval card (question.approvals.authorize): the step waits for input."""
    from question.question import QuestionSuspended
    saves, bus_events = processor_spy
    gate = asyncio.Event()
    started: list[str] = []

    async def body(args, _ctx):
        started.append(args["id"])
        await gate.wait()
        return ToolResult(title=args["id"], output=f"done-{args['id']}")

    hooks = ToolHooks("session", "user")

    async def authorize(_tool_id, args):
        if args["id"] == "c2":
            await until(lambda: started == ["c1"])
            gate.set()
            raise QuestionSuspended("card-c2")
        return None

    monkeypatch.setattr(hooks, "authorize_tool", authorize)
    result = await run_step(monkeypatch, tools={"parallel": tool_info("parallel", body, parallel_safe=True)},
        hooks=hooks, ctx=ToolContext(), abort=asyncio.Event(),
        stream=stream_of(tool_events([("c1", "parallel"), ("c2", "parallel")])))
    assert result.finish_reason == "waiting_input"
    assert started == ["c1"]
    completed = [save for save in saves if save["status"] == "completed"]
    assert [save["input"]["id"] for save in completed] == ["c1"]
    assert [payload["title"] for event, payload in bus_events if event == "tool.completed"] == ["c1"]
    waiting = result.completed_tool_parts[-1]
    assert (waiting.input["id"], waiting.status.value) == ("c2", "waiting_input")
    assert waiting.metadata["question_id"] == "card-c2"
    # The card's writer saved the waiting part; the step neither errors nor closes it.
    assert not [save for save in saves if save["input"].get("id") == "c2" and save["status"] == "error"]


@pytest.mark.asyncio
async def test_processor_exclusive_tool_is_a_barrier_through_result_commit(
    monkeypatch,
    processor_spy,
):
    saves, _bus_events = processor_spy
    gates = {name: asyncio.Event() for name in ("before", "exclusive", "after")}
    started: list[str] = []

    async def body(args, _ctx):
        name = args["id"]
        started.append(name)
        await gates[name].wait()
        return ToolResult(title=name, output=name)

    safe = tool_info("safe", body, parallel_safe=True)
    exclusive = tool_info("exclusive", body, parallel_safe=False)
    hooks = ToolHooks("session", "user")

    async def allow(*_args):
        return None

    monkeypatch.setattr(hooks, "authorize_tool", allow)
    running = asyncio.create_task(run_step(
        monkeypatch,
        tools={"safe": safe, "exclusive": exclusive},
        hooks=hooks,
        ctx=ToolContext(),
        abort=asyncio.Event(),
        stream=stream_of(tool_events([
            ("before", "safe"),
            ("exclusive", "exclusive"),
            ("after", "safe"),
        ])),
    ))

    await until(lambda: started == ["before"])
    gates["before"].set()
    await until(lambda: started == ["before", "exclusive"])
    assert any(
        save["status"] == "completed" and save["input"]["id"] == "before"
        for save in saves
    )
    gates["exclusive"].set()
    await until(lambda: started == ["before", "exclusive", "after"])
    assert any(
        save["status"] == "completed" and save["input"]["id"] == "exclusive"
        for save in saves
    )
    gates["after"].set()
    await running


@pytest.mark.asyncio
async def test_processor_pairs_every_call_aborted_before_dispatch(
    monkeypatch,
    processor_spy,
):
    saves, _bus_events = processor_spy
    abort = asyncio.Event()
    body_calls: list[str] = []

    async def body(args, _ctx):
        body_calls.append(args["id"])
        return ToolResult(title="unexpected", output="unexpected")

    async def aborting_stream(**_kwargs):
        for event in tool_events([("c1", "parallel"), ("c2", "parallel")]):
            yield event
        abort.set()

    hooks = ToolHooks("session", "user")

    async def should_not_authorize(*_args):
        raise AssertionError("pre-aborted calls must not enter permission")

    monkeypatch.setattr(hooks, "authorize_tool", should_not_authorize)
    await run_step(
        monkeypatch,
        tools={"parallel": tool_info("parallel", body, parallel_safe=True)},
        hooks=hooks,
        ctx=ToolContext(),
        abort=abort,
        stream=aborting_stream,
    )

    errors = [save for save in saves if save["status"] == "error"]
    assert body_calls == []
    assert [save["input"]["id"] for save in errors] == ["c1", "c2"]
    assert all(
        save["metadata"]["failure_code"] == "aborted_before_dispatch"
        and save["is_new"]
        for save in errors
    )


@pytest.mark.asyncio
async def test_processor_abort_drains_started_bodies_and_does_not_refill(
    monkeypatch,
    processor_spy,
):
    saves, _bus_events = processor_spy
    abort = asyncio.Event()
    gates = {call_id: asyncio.Event() for call_id in ("c1", "c2")}
    started: list[str] = []

    async def body(args, _ctx):
        call_id = args["id"]
        started.append(call_id)
        await gates[call_id].wait()
        return ToolResult(title=call_id, output=call_id)

    hooks = ToolHooks("session", "user")

    async def allow(*_args):
        return None

    monkeypatch.setattr(hooks, "authorize_tool", allow)
    real_scheduler = processor_mod.run_ordered_tool_calls

    async def capped_scheduler(calls, signal, **kwargs):
        return await real_scheduler(calls, signal, max_parallel=2, **kwargs)

    monkeypatch.setattr(processor_mod, "run_ordered_tool_calls", capped_scheduler)
    running = asyncio.create_task(run_step(
        monkeypatch,
        tools={"parallel": tool_info("parallel", body, parallel_safe=True)},
        hooks=hooks,
        ctx=ToolContext(),
        abort=abort,
        stream=stream_of(tool_events([
            ("c1", "parallel"),
            ("c2", "parallel"),
            ("c3", "parallel"),
            ("c4", "parallel"),
        ])),
    ))

    await until(lambda: started == ["c1", "c2"])
    abort.set()
    gates["c2"].set()
    await asyncio.sleep(0)
    assert not running.done(), "the first body must reach quiescence before return"
    gates["c1"].set()
    await running

    assert started == ["c1", "c2"]
    terminal = [
        (save["input"]["id"], save["status"], save["metadata"].get("failure_code"))
        for save in saves
        if save["status"] in {"completed", "error"}
    ]
    assert terminal == [
        ("c1", "completed", None),
        ("c2", "completed", None),
        ("c3", "error", "aborted_before_dispatch"),
        ("c4", "error", "aborted_before_dispatch"),
    ]


@pytest.mark.asyncio
async def test_stale_tool_outcome_never_reaches_ordered_finalize(
    monkeypatch,
    processor_spy,
):
    saves, bus_events = processor_spy
    stale = False

    async def assert_current(**_boundary):
        if stale:
            raise LeaseLostError("taken over")

    async def body(_args, _ctx):
        nonlocal stale
        stale = True
        return ToolResult(title="old outcome", output="must not commit")

    hooks = ToolHooks("session", "user")

    async def allow(*_args):
        return None

    monkeypatch.setattr(hooks, "authorize_tool", allow)
    ctx = ToolContext(_assert_current=assert_current)

    with pytest.raises(LeaseLostError, match="taken over"):
        await run_step(
            monkeypatch,
            tools={"exclusive": tool_info("exclusive", body, parallel_safe=False)},
            hooks=hooks,
            ctx=ctx,
            abort=asyncio.Event(),
            stream=stream_of(tool_events([("old", "exclusive")])),
        )

    assert any(save["status"] == "running" for save in saves)
    assert not any(save["status"] == "completed" for save in saves)
    assert not any(event == "tool.completed" for event, _ in bus_events)
    assert not any(event == "session.error" for event, _ in bus_events)


@pytest.mark.asyncio
async def test_processor_timeout_cleans_hook_context_and_commits_explicit_error(
    monkeypatch,
    processor_spy,
):
    saves, bus_events = processor_spy
    lifecycle: list[str] = []
    body_started = asyncio.Event()
    body_cancelled = asyncio.Event()
    request_exited = asyncio.Event()

    class Sandbox:
        @asynccontextmanager
        async def request_context(self, **_kwargs):
            lifecycle.append("request-enter")
            try:
                yield
            finally:
                lifecycle.append("request-exit")
                request_exited.set()

    async def body(_args, _ctx):
        body_started.set()
        lifecycle.append("body-start")
        try:
            await asyncio.Event().wait()
        finally:
            lifecycle.append("body-cancelled")
            body_cancelled.set()

    hooks = ToolHooks("session", "user")

    async def allow(*_args):
        return None

    monkeypatch.setattr(hooks, "authorize_tool", allow)
    previous_output = object()
    previous_nested_authorizer = object()
    ctx = ToolContext(
        sandbox=Sandbox(),
        _on_output=previous_output,
        _authorize_tool=previous_nested_authorizer,
    )
    result = await run_step(
        monkeypatch,
        tools={"hung": tool_info("hung", body, parallel_safe=False)},
        hooks=hooks,
        ctx=ctx,
        abort=asyncio.Event(),
        stream=stream_of(tool_events([("hung-call", "hung")])),
        tool_body_timeout_seconds=0.02,
    )

    assert body_started.is_set()
    assert body_cancelled.is_set()
    assert request_exited.is_set()
    assert lifecycle == [
        "request-enter",
        "body-start",
        "body-cancelled",
        "request-exit",
    ]
    assert ctx._on_output is previous_output
    assert ctx._authorize_tool is previous_nested_authorizer

    terminal = [save for save in saves if save["status"] == "error"]
    assert len(terminal) == 1
    assert terminal[0]["input"]["id"] == "hung-call"
    assert terminal[0]["metadata"]["failure_code"] == "tool_timeout"
    assert "exceeded 0.02 seconds" in terminal[0]["error"]
    assert [part.input["id"] for part in result.completed_tool_parts] == [
        "hung-call"
    ]
    error_events = [
        payload for event, payload in bus_events if event == "tool.error"
    ]
    assert len(error_events) == 1
    assert "exceeded 0.02 seconds" in error_events[0]["error"]


@pytest.mark.asyncio
async def test_processor_external_cancellation_is_not_persisted_as_timeout(
    monkeypatch,
    processor_spy,
):
    saves, bus_events = processor_spy
    body_started = asyncio.Event()
    body_cancelled = asyncio.Event()

    async def body(_args, _ctx):
        body_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            body_cancelled.set()

    hooks = ToolHooks("session", "user")

    async def allow(*_args):
        return None

    monkeypatch.setattr(hooks, "authorize_tool", allow)
    previous_output = object()
    ctx = ToolContext(
        _on_output=previous_output,
    )
    running = asyncio.create_task(run_step(
        monkeypatch,
        tools={"hung": tool_info("hung", body, parallel_safe=False)},
        hooks=hooks,
        ctx=ctx,
        abort=asyncio.Event(),
        stream=stream_of(tool_events([("hung-call", "hung")])),
    ))
    await body_started.wait()
    running.cancel()

    with pytest.raises(asyncio.CancelledError):
        await running
    assert body_cancelled.is_set()
    assert ctx._on_output is previous_output
    assert not any(
        save["metadata"].get("failure_code") == "tool_timeout"
        for save in saves
    )
    assert not any(event == "tool.error" for event, _ in bus_events)


def test_call_slot_resolves_the_wire_alias_once_and_respects_a_live_parallel_downgrade():
    from unittest.mock import Mock

    tool = tool_info("bound", None, parallel_safe=True)
    tool.body_timeout = lambda args, _ctx: args["seconds"]
    aliases, tools = Mock(wraps={"alias": "bound"}), Mock(wraps={"bound": tool})
    step = SimpleNamespace(binding=SimpleNamespace(provider_to_canonical=aliases, execution_lookup=tools),
                           ctx=ToolContext())
    call = processor_mod._scheduled_call(step, {"tool": "alias", "args": {"seconds": 75}})
    assert call.is_parallel_safe() and call.body_timeout() == 75
    tool.parallel_safe = False
    assert not call.is_parallel_safe()
    aliases.get.assert_called_once_with("alias")
    tools.get.assert_called_once_with("bound")


@pytest.mark.parametrize("bad", ["batch", "json"])
async def test_malformed_call_never_dispatches_and_its_sibling_runs(monkeypatch, processor_spy, bad):
    from agent.model.adapter import tool_call_event
    from tool.framework.batch import batch_tool
    from unittest.mock import AsyncMock

    observed = []
    async def body(args, _ctx):
        observed.append(args)
        return ToolResult(title="Read", output="ok")

    read = tool_info("read", body, parallel_safe=True)
    tools = {"read": read, "batch": batch_tool}
    hooks = ToolHooks("session", "user")
    hooks.authorize_tool = AsyncMock(return_value=None)
    events = tool_events([("one", "batch"), ("two", "read")])
    if bad == "json":
        events[0] = tool_call_event("read", "{", "one", tools)
    else:
        events[0]["args"] = {"invocations": []}
    await run_step(monkeypatch, tools=tools, hooks=hooks, ctx=ToolContext(), abort=asyncio.Event(),
                   stream=stream_of(events))
    terminal = [p for p in processor_spy[0] if p["status"] in {"error", "completed"}]
    assert observed == [{"id": "two"}]
    assert [p["status"] for p in terminal] == ["error", "completed"]
    assert terminal[0]["metadata"]["execution_outcome"] == "not_started"
    assert terminal[0]["metadata"]["failure_code"] == ("invalid_arguments" if bad == "json" else "invalid_batch_arguments")
