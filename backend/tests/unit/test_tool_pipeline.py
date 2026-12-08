"""define_tool's execution path as registered stages (docs/kernel-refactor/tool-pipeline.md).

Pins the order the kernel used to hard-code: the Task hold, then the turn
budget check (both via ``assert_dispatch_allowed``), the turn budget admission,
the body clock, then the body inside the sandbox resource scope and, inside
that, the assistant turn deadline; post-execute finishers after the body.
"""
import asyncio
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

import main
from agent import extensions as ext
from assistant.budget import AssistantBudgetExceeded
from assistant.scheduling import TaskHold, TaskSchedulingHeld
from tool.tool import ToolContext, ToolResult, define_tool
from tests.unit.test_durable_questions import state  # noqa: F401


class Args(BaseModel):
    text: str = ""


def _echo_tool(calls, name="echo"):
    async def body(args, ctx):
        calls.append(("body", args.text, ctx._body_started is not None))
        return ToolResult(title="t", output=args.text)
    return define_tool(name, description="echo", parameters=Args, execute=body, sandbox_required=False)


def test_the_entry_point_registers_the_stages_define_tool_used_to_import():
    registry = main._build_kernel_extensions(None)
    assert [guard.name for guard in registry.tool_guards] == ["assistant.scheduling", "assistant.budget"]
    assert [admission.name for admission in registry.tool_admissions] == ["assistant.budget"]
    # Outermost first: the resource fence wraps the turn deadline, which wraps the body.
    assert [wrapper.name for wrapper in registry.tool_wrappers] == ["sandbox.resource_scope",
                                                                     "assistant.budget.deadline"]
    assert registry.tool_finishers == ()
    with ext.use(registry):
        assert ext.tool_control_exceptions() == (TaskSchedulingHeld, AssistantBudgetExceeded)


def test_tests_install_the_same_stages_as_the_entry_point(kernel_extensions):
    production = main._build_kernel_extensions(None)

    def shape(registry):
        return ([plugin.name for plugin in registry.plugins], [item.name for item in registry.tool_guards],
                [item.name for item in registry.tool_admissions], [item.name for item in registry.tool_wrappers],
                [item.name for item in registry.tool_catalogs], sorted(registry.question_continuations),
                [item.name for item in registry.answer_interpreters], sorted(registry.card_kinds))
    assert shape(kernel_extensions) == shape(production)


async def test_define_tool_runs_the_assistant_and_sandbox_stages_in_the_original_order(monkeypatch):
    calls = []

    async def require_runnable(session_id, user_id, *, abort=None):
        calls.append(("require_runnable", session_id, user_id, abort is ctx.abort))

    def check_tool(context):
        calls.append(("check_tool", context is ctx))

    async def admit_tool(context, part_id):
        calls.append(("admit_tool", part_id, context._body_started))

    def retain_full_output(context, output):
        calls.append(("retain_full_output", context._body_started is not None))

    async def run_tool_resource_scope(context, tool_id, args, operation):
        calls.append(("resource_scope", tool_id, args))
        try:
            return await operation()
        finally:
            calls.append(("resource_scope_closed",))

    async def run_tool_deadline(context, operation):
        calls.append(("deadline",))
        return await operation()

    monkeypatch.setattr("assistant.scheduling.require_runnable", require_runnable)
    monkeypatch.setattr("assistant.budget.check_tool", check_tool)
    monkeypatch.setattr("assistant.budget.admit_tool", admit_tool)
    monkeypatch.setattr("assistant.budget.run_tool_deadline", run_tool_deadline)
    monkeypatch.setattr("sandbox.resource_operation.run_tool_resource_scope", run_tool_resource_scope)
    monkeypatch.setattr("agent.recording.retain_full_output", retain_full_output)
    ctx = ToolContext(session_id="s", user_id="u", part_id="part-1")

    result = await _echo_tool(calls).execute({"text": "hi"}, ctx)

    assert result.output == "hi" and result.metadata["duration"] >= 0
    assert calls == [
        ("require_runnable", "s", "u", True),
        ("check_tool", True),
        ("admit_tool", "part-1", None),
        ("retain_full_output", True),
        ("resource_scope", "echo", {"text": "hi"}),
        ("deadline",),
        ("body", "hi", True),
        ("resource_scope_closed",),
    ]


async def test_tool_hooks_dispatch_runs_the_admission_and_wrappers_inside_the_request_context(monkeypatch):
    """ToolHooks admits once and runs the body in the registered wrappers, the sandbox request context outside."""
    from contextlib import asynccontextmanager
    from agent.hooks import ToolHooks
    calls = []

    async def require_runnable(*_args, **_kwargs):
        return None

    async def admit_tool(context, part_id):
        calls.append(("admit_tool", part_id))

    async def run_tool_resource_scope(context, tool_id, args, operation):
        calls.append(("resource_scope", tool_id, args))
        try:
            return await operation()
        finally:
            calls.append(("resource_scope_closed",))

    async def run_tool_deadline(context, operation):
        calls.append(("deadline",))
        return await operation()

    monkeypatch.setattr("assistant.scheduling.require_runnable", require_runnable)
    monkeypatch.setattr("assistant.budget.admit_tool", admit_tool)
    monkeypatch.setattr("assistant.budget.run_tool_deadline", run_tool_deadline)
    monkeypatch.setattr("sandbox.resource_operation.run_tool_resource_scope", run_tool_resource_scope)

    class Sandbox:
        @asynccontextmanager
        async def request_context(self, *, session_id, tool_call_id, operation):
            calls.append(("request_context", session_id, tool_call_id, operation))
            yield
            calls.append(("request_context_closed",))

    async def body(args, ctx):
        calls.append(("body", args))
        return ToolResult(title="t", output="ok")

    async def allow(*_args):
        return None

    hooks = ToolHooks("s", "u")
    monkeypatch.setattr(hooks, "authorize_tool", allow)
    ctx = ToolContext(session_id="s", user_id="u", part_id="part-1", sandbox=Sandbox())
    result = await hooks.wrap_execute("raw", body, {"text": "hi"}, ctx, part_id="part-1")

    assert result.output == "ok"
    assert calls == [
        ("admit_tool", "part-1"),
        ("request_context", "s", "part-1", "raw"),
        ("resource_scope", "raw", {"text": "hi"}),
        ("deadline",),
        ("body", {"text": "hi"}),
        ("resource_scope_closed",),
        ("request_context_closed",),
    ]


async def test_a_held_task_refuses_before_admission_and_the_body():
    calls = []
    registry = ext.KernelExtensions()

    class Hold:
        name = "hold"
        propagates = (TaskSchedulingHeld,)

        async def check(self, ctx):
            calls.append("hold")
            raise TaskSchedulingHeld(TaskHold("task", "paused", 1))

    class Later:
        name = "later"

        async def check(self, ctx):
            calls.append("later")

    class Admission:
        name = "admission"

        async def admit(self, call):
            calls.append("admit")

    registry.add_tool_guard(Hold())
    registry.add_tool_guard(Later())
    registry.add_tool_admission(Admission())
    with ext.use(registry), pytest.raises(TaskSchedulingHeld):
        await _echo_tool(calls).execute({"text": "x"}, ToolContext(session_id="s"))
    assert calls == ["hold"]


async def test_without_plugins_define_tool_runs_only_the_kernel_steps(monkeypatch):
    async def must_not_run(*_args, **_kwargs):
        raise AssertionError("no assistant stage without the assistant plugin")

    monkeypatch.setattr("assistant.scheduling.require_runnable", must_not_run)
    monkeypatch.setattr("assistant.budget.admit_tool", must_not_run)
    calls = []
    with ext.use(ext.KernelExtensions()):
        result = await _echo_tool(calls).execute({"text": "plain"}, ToolContext(session_id="s"))
        assert ext.tool_control_exceptions() == ()
    assert result.output == "plain" and calls == [("body", "plain", True)]


async def test_wrappers_nest_by_order_then_registration_and_finishers_chain():
    events = []

    class Wrapper:
        def __init__(self, name, order):
            self.name, self.order = name, order

        async def wrap(self, call, proceed):
            events.append(f"enter {self.name}")
            result = await proceed()
            events.append(f"leave {self.name}")
            return result

    class Finisher:
        def __init__(self, name):
            self.name = name

        async def finish(self, call, result):
            events.append(f"finish {self.name}")
            return ToolResult(title=result.title, output=f"{result.output}+{self.name}", metadata=result.metadata)

    registry = ext.KernelExtensions()
    for wrapper in (Wrapper("inner", 300), Wrapper("outer", 100), Wrapper("middle-a", 200),
                    Wrapper("middle-b", 200)):
        registry.add_tool_wrapper(wrapper)
    registry.add_tool_finisher(Finisher("f1"))
    registry.add_tool_finisher(Finisher("f2"))
    calls = []
    with ext.use(registry):
        result = await _echo_tool(calls).execute({"text": "v"}, ToolContext(session_id="s"))
    assert events == ["enter outer", "enter middle-a", "enter middle-b", "enter inner",
                      "leave inner", "leave middle-b", "leave middle-a", "leave outer",
                      "finish f1", "finish f2"]
    # Finishers see the body's result before truncation adds its own metadata.
    assert result.output == "v+f1+f2" and result.metadata["truncated"] is False


async def test_a_failed_body_skips_the_finishers_and_reaches_the_caller():
    finished = []

    class Finisher:
        name = "f"

        async def finish(self, call, result):
            finished.append(result)
            return result

    async def body(args, ctx):
        raise RuntimeError("body failed")

    registry = ext.KernelExtensions()
    registry.add_tool_finisher(Finisher())
    tool = define_tool("fails", description="x", parameters=Args, execute=body, sandbox_required=False)
    with ext.use(registry), pytest.raises(RuntimeError, match="body failed"):
        await tool.execute({}, ToolContext(session_id="s"))
    assert finished == []


async def test_invalid_arguments_never_reach_a_stage():
    calls = []

    class Guard:
        name = "guard"

        async def check(self, ctx):
            calls.append("guard")

    registry = ext.KernelExtensions()
    registry.add_tool_guard(Guard())
    with ext.use(registry):
        result = await _echo_tool(calls).execute({"text": ["not", "text"]}, ToolContext(session_id="s"))
    assert result.metadata["error_code"] == "invalid_arguments" and calls == []


def test_stage_names_are_unique_and_registration_is_closed_once_installed():
    async def check(ctx):
        return None

    async def wrap(call, proceed):
        return await proceed()

    registry = ext.KernelExtensions()
    guard = SimpleNamespace(name="g", check=check)
    registry.add_tool_guard(guard)
    with pytest.raises(ValueError):
        registry.add_tool_guard(SimpleNamespace(name="g", check=check))
    with ext.use(registry), pytest.raises(RuntimeError):
        registry.add_tool_wrapper(SimpleNamespace(name="w", order=1, wrap=wrap))


async def test_batch_reraises_a_stage_refusal_instead_of_reporting_it_as_a_child_error(state, monkeypatch):
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from question.runtime import now
    from tool.batch import batch_tool

    async def held(args, ctx):
        raise TaskSchedulingHeld(TaskHold("task", "paused", 1))

    async def broken(args, ctx):
        raise RuntimeError("ordinary failure")

    tools = {"held": define_tool("held", description="x", parameters=Args, execute=held, sandbox_required=False),
             "broken": define_tool("broken", description="x", parameters=Args, execute=broken,
                                   sandbox_required=False)}

    class Lookup(dict):
        pass

    async with get_db_session() as db:
        db.add(Message(id="m-refusal", session_id="s1", user_id="u1", role="assistant", created_at=now()))
    calls = iter(range(100))

    def batch(tool):
        ctx = ToolContext(session_id="s1", user_id="u1", message_id="m-refusal", part_id=f"parent-{next(calls)}")
        ctx._tool_execution_lookup = Lookup(tools)
        ctx._nested_tool_runtime = NestedToolRuntime(_hooks(), ctx)
        return batch_tool.execute({"invocations": [{"tool": tool, "parameters": {}}]}, ctx)

    broken_result = await batch("broken")
    assert broken_result.output == "[broken] Error in broken\nordinary failure"
    with pytest.raises(TaskSchedulingHeld):
        await batch("held")
    # Without the assistant plugin nothing declares the hold a control exception:
    # ToolHooks and batch both report it like the ordinary failure above.
    with ext.use(ext.KernelExtensions()):
        result = await batch("held")
    assert result.output.startswith("[held] Error in held\n")


def test_builtin_tools_come_from_the_catalog_then_the_packs(monkeypatch):
    from tool import registry as tool_registry

    production = main._build_kernel_extensions(None)
    catalogs = {catalog.name: catalog for catalog in production.tool_catalogs}
    product_tools = {
        "image": ["image_gen", "image_to_pdf"],
        "trends": ["hot_trends"],
        "publish": ["desktop_publish", "douyin_publish"],
        "autopilot": ["autopilot_run"],
    }
    assert set(catalogs) == {
        "builtin", "skill", "mcp", "light", "video", "assistant",
        "image", "trends", "publish", "publish.douyin", "autopilot",
    }
    with ext.use(production):
        ids = [tool.id for tool in ext.catalog_tools()]
        assistant_ids = [tool.id for tool in catalogs["assistant"].tools()]
    # Preserve the public order of the original catalog, including both publishing positions.
    assert ids == [
        "bash", "read", "write", "edit", "apply_patch", "glob", "grep", "task", "batch",
        "question", "todo_write", "todo_read", "plan_enter", "plan_exit", "skill", "skill_search",
        "web_fetch", "web_search", "multiedit", "cron", "view_image", "share_file",
        "image_gen", "image_to_pdf", "example_pick", "light_production_form", "media_template",
        "light_remake", "light_wan_story", "light_gallery", "video_generate", "video_transcribe",
        "video_compose", "music_search", "video_analyze", "footage_analyze", "hot_trends",
        "desktop_publish", "autopilot_run", "computer", "browser_mode", "browser_action",
        "skill_manage", "creator_context", "capability_search", "douyin_publish", "desktop_login",
        *assistant_ids, "desktop_takeover",
    ]
    assert len(ids) == len(set(ids))
    for name, owned_ids in product_tools.items():
        registry = ext.KernelExtensions()
        for plugin in production.plugins:
            if plugin.name != name:
                registry.add(plugin)
        with ext.use(registry):
            assert [tool.id for tool in ext.catalog_tools()] == [item for item in ids if item not in owned_ids]

    class Catalog:
        def __init__(self, name, tools):
            self.name, self._tools = name, tools

        def tools(self):
            return self._tools

    class Pack:
        name, capability = "pack", None

        def tools(self):
            return {"c": SimpleNamespace(id="c")}

        def admit(self, tools, *, user_id):
            return tools

        async def before_call(self, tool_id, args, ctx):
            return None

    registered = []
    monkeypatch.setattr(tool_registry, "register", lambda tool: registered.append(tool.id))
    registry = ext.KernelExtensions()
    registry.add_tool_catalog(Catalog("one", [SimpleNamespace(id="a")]))
    registry.add_tool_catalog(Catalog("two", [SimpleNamespace(id="b")]))
    registry.add_tool_pack(Pack())
    with ext.use(registry):
        tool_registry.register_builtin_tools(load_custom=False)
    assert registered == ["a", "b", "c"]

    class Broken:
        name = "broken"

        def tools(self):
            raise ImportError("a built-in tool failed to import")

    failing = ext.KernelExtensions()
    failing.add_tool_catalog(Broken())
    with ext.use(failing), pytest.raises(ImportError):
        tool_registry.register_builtin_tools(load_custom=False)


def test_the_guard_does_not_run_inside_the_callers_transaction():
    """The stages carry no db/session argument: each opens its own transaction, as before."""
    import inspect
    from assistant import plugin as assistant_plugin
    from sandbox import plugin as sandbox_plugin
    for stage, method in ((assistant_plugin.TaskHoldGuard, "check"), (assistant_plugin.TurnBudgetGuard, "check"),
                          (assistant_plugin.TurnBudgetAdmission, "admit"), (assistant_plugin.TurnDeadline, "wrap"),
                          (sandbox_plugin.ToolResourceScope, "wrap")):
        assert "db" not in inspect.signature(getattr(stage, method)).parameters
        assert asyncio.iscoroutinefunction(getattr(stage, method))


# ---------------------------------------------------------------------------
# Each stage once per call, on every path a call takes
# ---------------------------------------------------------------------------
#
# A call ToolHooks dispatches runs the guards at its two refusal points: when it
# is prepared (before permission is asked) and right before its admissions (a
# hold committed meanwhile still refuses the body). The admissions, the wrappers
# and the finishers run once. A call nobody dispatches runs each stage once.
# Guards see only the context (prepared on the caller's, before the call's part
# id is set on it), so they are counted per run; the others per call.

DISPATCHED = {"guard": 2, "admission": 1, "wrapper": 1, "finisher": 1}
DIRECT = {"guard": 1, "admission": 1, "wrapper": 1, "finisher": 1}


@pytest.fixture
def counted():
    """A registry whose four stages record each call they see."""
    from collections import Counter
    seen = {"guard": Counter(), "admission": Counter(), "wrapper": Counter(), "finisher": Counter()}

    class Guard:
        name = "count.guard"

        async def check(self, ctx):
            seen["guard"]["run"] += 1

    class Admission:
        name = "count.admission"

        async def admit(self, call):
            seen["admission"][call.part_id] += 1

    class Wrapper:
        name, order = "count.wrapper", 100

        async def wrap(self, call, proceed):
            seen["wrapper"][call.part_id] += 1
            return await proceed()

    class Finisher:
        name = "count.finisher"

        async def finish(self, call, result):
            seen["finisher"][call.part_id] += 1
            return result

    class Counting:
        name = "count"

        def register(self, registry):
            registry.add_tool_guard(Guard())
            registry.add_tool_admission(Admission())
            registry.add_tool_wrapper(Wrapper())
            registry.add_tool_finisher(Finisher())

    with ext.use(ext.KernelExtensions().add(Counting())):
        yield seen


def _totals(seen):
    return {stage: sum(counts.values()) for stage, counts in seen.items()}


def _once_per_call(seen, parts):
    """Each of ``parts`` was admitted, wrapped and finished exactly once, and nothing else was."""
    return all(dict(seen[stage]) == dict.fromkeys(parts, 1) for stage in ("admission", "wrapper", "finisher"))


def _hooks():
    from agent.hooks import ToolHooks
    hooks = ToolHooks("s1", "u1")

    async def allow(*_args, **_kwargs):
        return None
    hooks.authorize_tool = allow
    return hooks


def _plain_tool():
    from tool.tool import ToolInfo

    async def body(args, ctx):
        return ToolResult(title="plain", output="plain")
    # The way MCP tools are built: no define_tool pipeline of its own.
    return ToolInfo(id="plain", description="plain", parameters=Args, execute=body)


async def test_a_define_tool_call_dispatched_by_tool_hooks_runs_each_stage_once(counted):
    result = await _hooks().wrap_execute("echo", _echo_tool([]).execute, {"text": "x"},
                                         ToolContext(session_id="s1", user_id="u1"), part_id="part-define")
    assert result.output == "x"
    assert _totals(counted) == DISPATCHED and _once_per_call(counted, ["part-define"])


async def test_a_plain_tool_info_runs_each_stage_once_its_finishers_included(counted):
    result = await _hooks().wrap_execute("plain", _plain_tool().execute, {},
                                         ToolContext(session_id="s1", user_id="u1"), part_id="part-plain")
    assert result.output == "plain"
    assert _totals(counted) == DISPATCHED and _once_per_call(counted, ["part-plain"])


async def test_a_direct_define_tool_call_runs_each_stage_once(counted):
    await _echo_tool([]).execute({"text": "x"}, ToolContext(session_id="s1", user_id="u1", part_id="part-direct"))
    assert _totals(counted) == DIRECT and _once_per_call(counted, ["part-direct"])


async def test_a_batch_child_runs_each_stage_once(state, counted):
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from question.runtime import now
    from tool.batch import batch_tool
    async with get_db_session() as db:
        db.add(Message(id="m-batch", session_id="s1", user_id="u1", role="assistant", created_at=now()))
    ctx = ToolContext(session_id="s1", user_id="u1", message_id="m-batch", part_id="part-batch")
    ctx._tool_execution_lookup = {"echo": _echo_tool([]), "plain": _plain_tool()}
    ctx._nested_tool_runtime = NestedToolRuntime(_hooks(), ctx)
    result = await batch_tool.execute({"invocations": [{"tool": "echo", "parameters": {"text": "a"}},
                                                       {"tool": "plain", "parameters": {}}]}, ctx)
    assert "[echo]" in result.output and "[plain]" in result.output
    # The batch itself is a direct call here; ToolHooks dispatches each child.
    children = [part for part in counted["admission"] if part != "part-batch"]
    assert len(children) == 2 and _once_per_call(counted, ["part-batch", *children])
    assert counted["guard"]["run"] == DIRECT["guard"] + 2 * DISPATCHED["guard"]


async def test_batch_validates_every_child_before_dispatch_and_reuses_repaired_arguments(state, monkeypatch):
    from pydantic import field_validator
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from question import runtime
    from tool.framework.batch import batch_tool

    from bus import bus
    from bus.events import TOOL_RUNNING, TOOL_COMPLETED

    validations, executed, lifecycle = [], [], []
    publish = bus.publish

    def record(event, data):
        if event in (TOOL_RUNNING, TOOL_COMPLETED):
            lifecycle.append((event, data["partId"]))
        return publish(event, data)

    monkeypatch.setattr(bus, "publish", record)

    class Values(BaseModel):
        items: list[int]

        @field_validator("items")
        @classmethod
        def count_validations(cls, value):
            validations.append(value)
            return value

    async def body(args, ctx):
        executed.append(args.items)
        return ToolResult(title="ok")

    local = define_tool("local", parameters=Values, description="test", execute=body, sandbox_required=False)
    hooks = _hooks()
    ctx = ToolContext(session_id="s1", user_id="u1", _authorize_tool=hooks.authorize_tool,
                      _tool_execution_lookup={"local": local})
    async with get_db_session() as db:
        db.add(Message(id="m-schema", session_id="s1", user_id="u1", role="assistant", created_at=runtime.now()))
    ctx.message_id = "m-schema"

    async def run(children, part_id):
        ctx.part_id = part_id
        ctx._nested_tool_runtime = NestedToolRuntime(hooks, ctx)
        return await batch_tool.execute({"invocations": [{"tool": "local", "parameters": args} for args in children]}, ctx)

    assert (await run([{"items": [1]}, {}], "invalid")).metadata["failed_count"] == 2
    assert executed == []
    assert lifecycle == []
    validations.clear()
    assert (await run([{"items": "[2]"}], "valid")).metadata["completed_count"] == 1
    assert validations == executed == [[2]]
    assert [event for event, _ in lifecycle] == [TOOL_RUNNING, TOOL_COMPLETED]
    assert lifecycle[0][1] == lifecycle[1][1]


@pytest.mark.parametrize("interruption", ["hold", "timeout"])
async def test_nested_hold_before_dispatch_can_resume_the_same_slot_once(state, monkeypatch, interruption):
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from db.models.part import Part
    from question.runtime import now
    from sqlalchemy import select

    ctx = ToolContext(session_id="s1", user_id="u1", message_id="m-held", part_id="parent")
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id="s1", user_id="u1", role="assistant", created_at=now()))
    bodies = []
    tool = _echo_tool(bodies)
    ctx._tool_execution_lookup = {tool.id: tool}
    calls = [(tool.id, {"text": "once"})]
    guards = []

    async def hold_on_dispatch(session_id, user_id, *, abort):
        guards.append(session_id)
        if len(guards) == 2:
            if interruption == "timeout":
                await asyncio.Event().wait()
            abort.set()
            raise TaskSchedulingHeld(TaskHold("task", "paused", 1))

    with monkeypatch.context() as patch:
        patch.setattr("assistant.scheduling.require_runnable", hold_on_dispatch)
        if interruption == "hold":
            with pytest.raises(TaskSchedulingHeld):
                await NestedToolRuntime(_hooks(), ctx).execute_batch(calls)
        else:
            patch.setattr(tool, "body_timeout", lambda *_: 0.1)
            stopped, = await NestedToolRuntime(_hooks(), ctx).execute_batch(calls)
            assert stopped.metadata["failure_code"] == "tool_timeout"
            assert not stopped.metadata["outcome_unknown"]
    assert len(guards) == 2 and not bodies
    async with get_db_session(read_only=True) as db:
        part = (await db.scalars(select(Part).where(Part.message_id == ctx.message_id))).one()
        assert part.data["metadata"]["recovery_code"] == "tool_not_started"
        assert not part.data["metadata"]["outcome_unknown"]

    ctx.abort.clear()
    for _ in range(2):
        result, = await NestedToolRuntime(_hooks(), ctx).execute_batch(calls)
        assert result.output == "once"
    assert len(bodies) == 1


async def test_interrupted_batch_body_closes_its_running_event(state, monkeypatch):
    from agent.tools.nested_runtime import NestedToolRuntime
    from bus import bus
    from db.base import get_db_session
    from db.models.message import Message
    from db.models.part import Part
    from question.runtime import now
    from tool.framework.batch import batch_tool

    started = asyncio.Event()
    async def wait_body(_args, _ctx):
        started.set()
        await asyncio.Event().wait()

    tool = define_tool("waiting", description="test", parameters=Args, execute=wait_body, sandbox_required=False)
    hooks = _hooks()
    ctx = ToolContext(session_id="s1", user_id="u1", _tool_execution_lookup={tool.id: tool},
                      _authorize_tool=hooks.authorize_tool)
    ctx.message_id, ctx.part_id = "m-cancel", "parent"
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id="s1", user_id="u1", role="assistant", created_at=now()))
    ctx._nested_tool_runtime = NestedToolRuntime(hooks, ctx)
    events = []
    publish = bus.publish
    def observe(event, data):
        if event in {"tool.running", "tool.error", "tool.completed"}:
            events.append((event, data["partId"]))
        return publish(event, data)
    monkeypatch.setattr(bus, "publish", observe)
    task = asyncio.create_task(batch_tool.execute({"invocations": [{"tool": tool.id}]}, ctx))
    try:
        await asyncio.wait_for(started.wait(), 5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert [event for event, _ in events] == ["tool.running", "tool.error"]
    assert events[0][1] == events[1][1]
    async with get_db_session(read_only=True) as db:
        row = await db.get(Part, events[0][1])
        assert row.data["status"] == "error"
        assert row.data["metadata"]["outcome_unknown"]


@pytest.mark.parametrize("reject", [False, True])
async def test_explicit_batch_checks_the_bound_policy_once(state, reject):
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from question.runtime import now
    from tool.framework.batch import batch_tool

    checks, bodies = [], []
    def check(calls):
        checks.append(calls)
        if reject:
            return ToolResult(title="Batch denied", metadata={"blocked": True, "failure_code": "test_limit"})

    tool = _echo_tool(bodies)
    tool.check_batch = check
    hooks = _hooks()
    ctx = ToolContext(session_id="s1", user_id="u1", _tool_execution_lookup={tool.id: tool},
                      _authorize_tool=hooks.authorize_tool)
    ctx.message_id, ctx.part_id = "m-admission", "parent"
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id="s1", user_id="u1", role="assistant", created_at=now()))
    ctx._nested_tool_runtime = NestedToolRuntime(hooks, ctx)
    children = [{"tool": tool.id, "parameters": {"text": text}} for text in ("A", "B")]
    result = await batch_tool.execute({"invocations": children}, ctx)
    assert checks == [tuple((tool.id, child["parameters"]) for child in children)]
    if reject:
        assert result.metadata["failure_code"] == "test_limit"
        assert bodies == []
        return
    assert result.metadata["completed_count"] == 2
    assert [text for _, text, _ in bodies] == ["A", "B"]


async def test_a_nested_durable_call_runs_each_stage_once(state, counted):
    import db.base as database
    from agent.nested_tool_runtime import NestedToolRuntime
    from db.models.message import Message
    from question import runtime
    async with database.get_db_session() as db:
        db.add(Message(id="m-nested", session_id="s1", user_id="u1", role="assistant", created_at=runtime.now()))
    ctx = ToolContext(session_id="s1", user_id="u1", message_id="m-nested", part_id="part-parent")
    ctx._tool_execution_lookup = {"echo": _echo_tool([]), "plain": _plain_tool()}
    results = await NestedToolRuntime(_hooks(), ctx).execute_batch([("echo", {"text": "a"}), ("plain", {})])
    assert [result.output for result in results] == ["a", "plain"]
    children = list(counted["admission"])
    assert len(children) == 2 and "part-parent" not in children and _once_per_call(counted, children)
    assert counted["guard"]["run"] == 2 * DISPATCHED["guard"]


@pytest.mark.parametrize("stop", [False, True])
async def test_nested_batch_shares_rolling_limit_ordered_commits_and_abort(state, stop):
    from agent.tools.nested_runtime import NestedToolRuntime
    from agent.tools.scheduler import DEFAULT_MAX_PARALLEL_TOOL_CALLS
    from db.base import get_db_session
    from db.models.message import Message
    from question import runtime

    async with get_db_session() as db:
        db.add(Message(id="batch-step", session_id="s1", user_id="u1", role="assistant", created_at=runtime.now()))
    ctx = ToolContext(session_id="s1", user_id="u1", message_id="batch-step", part_id="parent")
    first_wave = asyncio.Event()
    release_first = asyncio.Event()
    release_rest = asyncio.Event()
    prefix_committed = asyncio.Event()
    started = []
    commits = []

    async def body(args, _ctx):
        started.append(args.text)
        if len(started) == DEFAULT_MAX_PARALLEL_TOOL_CALLS:
            first_wave.set()
        await (release_first if args.text == "0" else release_rest).wait()
        return ToolResult(title=args.text, output=args.text)

    async def progress(text):
        commits.append(text)
        prefix_committed.set()

    tool = define_tool("lookup", description="test", parameters=Args, execute=body,
                       sandbox_required=False, parallel_safe=True)
    ctx._tool_execution_lookup = {tool.id: tool}
    ctx._on_output = progress
    dispatcher = NestedToolRuntime(_hooks(), ctx)
    calls = [("lookup", {"text": str(i)}) for i in range(25)]
    run = asyncio.create_task(dispatcher.execute_batch(calls))
    try:
        await asyncio.wait_for(first_wave.wait(), 5)
        if stop:
            ctx.abort.set()
        release_first.set()
        # The first result commits while nine already-dispatched siblings are blocked.
        await asyncio.wait_for(prefix_committed.wait(), 5)
        assert commits[0].startswith("Batch: 1 completed, 0 failed, 24 remaining")
        assert int(started[-1]) <= DEFAULT_MAX_PARALLEL_TOOL_CALLS
    finally:
        release_first.set()
        release_rest.set()
        results = await asyncio.wait_for(run, 10)
    limit = DEFAULT_MAX_PARALLEL_TOOL_CALLS if stop else len(calls)
    assert set(started) == {str(i) for i in range(limit)}
    assert [result.output for result in results[:limit]] == [str(i) for i in range(limit)]
    assert all(result.metadata["failure_code"] == "aborted_before_dispatch" for result in results[limit:])
    # Redelivery reuses both completed and undispatched durable slots.
    ctx.abort.clear()
    await dispatcher.execute_batch(calls)
    assert len(started) == limit


async def test_aborting_a_recovered_batch_keeps_earlier_running_child_for_reconciliation(state):
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.base import get_db_session
    from db.models.message import Message
    from db.models.part import Part
    from models.message import ToolStatus
    from question import runtime

    async with get_db_session() as db:
        db.add(Message(id="batch-recover", session_id="s1", user_id="u1", role="assistant", created_at=runtime.now()))
    ctx = ToolContext(session_id="s1", user_id="u1", message_id="batch-recover", part_id="parent")
    nested = NestedToolRuntime(_hooks(), ctx)
    child = nested._new_call(0, "echo", {"text": "first"})
    child.part.status = ToolStatus.RUNNING
    await nested._save(child, is_new=True)
    ctx.abort.set()
    results = await nested.execute_batch([("echo", child.args), ("echo", {"text": "second"})])
    assert results[0].metadata["outcome_unknown"]
    assert results[1].metadata["failure_code"] == "aborted_before_dispatch"
    async with get_db_session() as db:
        assert (await db.get(Part, child.part.id)).data["status"] == "running"


@pytest.mark.parametrize("failure", ["path", "io"])
async def test_a_read_failure_ends_the_call_as_failed(failure):
    """Defect 14: read reported a bad path or an I/O error as a completed call."""
    from tool.builtin.read import read_tool

    class Files:
        async def read_file(self, **_kwargs):
            raise OSError("volume unavailable")

    hooks = _hooks()
    path = "bad\x00path" if failure == "path" else "/workspace/notes.txt"
    result = await hooks.wrap_execute("read", read_tool.execute, {"file_path": path},
                                      ToolContext(session_id="s1", user_id="u1", sandbox=Files()),
                                      part_id="read-call", tool_info=read_tool)
    assert result.title.startswith("Error reading")
    # Set only when the terminal event is the failed one (ToolDispatchOutcome.for_result).
    assert result.metadata["failure_code"] == "tool_reported_error"


@pytest.mark.parametrize("stop", ["revoked", "lease_lost"])
async def test_a_read_reraises_a_stop_signal(stop):
    """read reported a revoked run or a lost lease during the file read as
    "Error reading ...", and the run went on to its next fence."""
    from agent.driver import LeaseLostError
    from question.runtime import RunRevoked
    from tool.builtin.read import read_tool

    error = (RunRevoked(SimpleNamespace(run_id="read-stop-signal"), "superseded", "read")
             if stop == "revoked" else LeaseLostError("lease lost"))

    class Files:
        async def read_file(self, **_kwargs):
            raise error

    with pytest.raises(type(error)):
        await _hooks().wrap_execute("read", read_tool.execute, {"file_path": "/workspace/notes.txt"},
                                    ToolContext(session_id="s1", user_id="u1", sandbox=Files()),
                                    part_id="read-call", tool_info=read_tool)
