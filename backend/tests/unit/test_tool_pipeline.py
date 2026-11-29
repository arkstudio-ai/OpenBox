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


async def test_batch_reraises_a_stage_refusal_instead_of_reporting_it_as_a_child_error(monkeypatch):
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

    def context():
        ctx = ToolContext(session_id="s", user_id="u")
        ctx._tool_execution_lookup = Lookup(tools)
        return ctx

    async def authorize(*_args):
        return None

    def batch(tool):
        ctx = context()
        ctx._authorize_tool = authorize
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
    from tool.builtin_catalog import BuiltinTools

    production = main._build_kernel_extensions(None)
    assert [catalog.name for catalog in production.tool_catalogs] == ["builtin"]
    listed = BuiltinTools().tools()
    assert [tool.id for tool in listed[:5]] == ["bash", "read", "write", "edit", "apply_patch"]
    assert listed[-1].id == "desktop_takeover" and len({tool.id for tool in listed}) == len(listed)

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
