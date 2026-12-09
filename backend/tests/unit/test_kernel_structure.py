"""Ratchets for the registered plugin surface, phase state, and agent import direction."""
import ast

import pytest

from tests.unit.test_kernel_import_direction import (
    BACKEND,
    NOT_LAYERED,
    _module_name,
    _python_files,
    _visit,
    _Visitor,
    kernel_files,
)


def test_registered_interfaces_and_phase_state_stay_bounded():
    from agent.extensions import contracts, validation
    from agent.loop import _Run, _ProviderStep, _StepInputs, _StepRequest, _StepReply, _StepTools
    from agent.processor import _Step

    interfaces = validation._INTERFACES
    # 39 / 178: v2's surface with the chat router (PR #325), plus the model adapter (plan 重构 19)
    # and the optional ExecutionSpace.kind (缺陷 28); the catalogues' patch_targets and
    # resource_subject went when tools declared their permission subjects, and listing,
    # from_snapshot and discover became the scoped catalogues' tool_ids and bind (重构 12).
    # 36 / 174: the tool guard, admission, wrapper and restriction became ToolHook (重构 15 step 2).
    # 33 / 173: the context provider, isolation, transient output and history projection
    # became ContextSource (step 3).
    # 31 / 171: the agent choice, outcome classifier and follow-through became TurnHook, which
    # also observes the run end and the approval wait that were run and approval members (step 4).
    # 31 / 169: TurnHook's request check and revision fragment became a context source's
    # projection and per-turn contribution when plan mode became one plugin (重构 3).
    # 31 / 170: turn.stopping's ``stopping`` took the loop's cron result flush (重构 17).
    # 31 / 176: the execution space provider opens, refuses, prepares, finishes, fills and
    # releases a session's space: what the loop, the Inbox, session deletion and snapshots
    # imported from the sandbox (重构 20). The kernel imports no sandbox module.
    # 30 / 170: tool approvals became question cards of kind ``approval``, so ApprovalInteraction
    # and its six members went with the assistant's own approval store (durable-approvals.md, D1).
    # 29 / 169: the model adapter registration went; no plugin registered a channel, so the two
    # built-in adapters are the only ones (agent/model/llm.py).
    # 29 / 170: the research evidence ledger left compaction for the web pack's optional
    # ToolPack.stage_summary (重构 7 step 2).
    assert len(interfaces) <= 29
    assert sum(len(i.methods) + len(i.optional) for i in interfaces.values()) <= 170
    for interface in interfaces.values():
        protocol = getattr(contracts, interface.protocol, None)
        if protocol is None:  # Structural ports declared outside this module.
            continue
        declared = {name for cls in protocol.__mro__ if cls.__module__ == contracts.__name__
                    for name, member in vars(cls).items() if not name.startswith("_") and callable(member)}
        assert not declared.difference(interface.methods, interface.optional), interface.protocol
    # 40 / 14 / 12: claiming returns the step's inputs, planning fills one request with its agent,
    # tools and prefix, dispatch returns the provider step with its message and step start, and
    # settlement returns the flow, instead of each setting them on the run; the run's traces, the
    # claimed turn input and the carried tool material are one object each (重构 2).
    # 39: the Driver lease's monitor is the run's only renewal; the question heartbeat task went
    # (run-single-lease.md, step 3). 38: the lease's release settles the turn, so no flag says
    # the ticket was already finished (step 4).
    assert len(_Run.__slots__) <= 38
    assert len(_StepRequest.__slots__) <= 14
    assert len(_StepInputs.__slots__) <= 6
    assert len(_StepTools.__slots__) <= 12
    assert len(_StepReply.__slots__) <= 5
    assert len(_ProviderStep.__slots__) <= 12
    # 41: process_step takes its StepToolBinding and no longer carries the session or sandbox (重构 2).
    assert len(_Step.__slots__) <= 41


def _declares_failure(node) -> bool:
    return any(isinstance(item, ast.Call) and getattr(item.func, "id", None) == "dispatcher"
               for item in node.decorator_list)


def _reads(node, *names) -> bool:
    return any(isinstance(child, ast.Call) and getattr(child.func, "id", None) in names for child in ast.walk(node))


def _loops_over_plugins(node) -> bool:
    return any(isinstance(child, ast.For) and "self.plugins" in ast.unparse(child.iter) for child in ast.walk(node))


def test_every_dispatcher_declares_its_failure_policy():
    """A function of agent/extensions that reads the registry, or a lifecycle loop over the plugins,
    states what it does when a plugin raises (``@dispatcher``); the table in plugin-interfaces.md is built from it."""
    package = BACKEND / "agent/extensions"
    undeclared = []
    for path in sorted(package.glob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in tree.body:
            functions = [node] if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) else []
            if path.name == "registry.py":  # the accessors are not dispatchers; the lifecycle methods are
                functions = [item for item in getattr(node, "body", ()) if isinstance(node, ast.ClassDef)
                             and isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and _loops_over_plugins(item)]
                undeclared += [f"{path.name}:{node.name}.{item.name}" for item in functions
                               if not _declares_failure(item)]
                continue
            undeclared += [f"{path.name}:{item.name}" for item in functions
                           if _reads(item, "extensions", "require_installed") and not _declares_failure(item)]
    assert not undeclared, (
        "These read the plugin registry without declaring a failure policy: " + ", ".join(undeclared)
        + ". Decorate each with @dispatcher(...) (agent/extensions/registry.py, FAILURES) as the body behaves, "
        "then run `cd backend && uv run python scripts/kernel_docs.py --write`.")


def test_the_failure_policy_and_required_registration_tables_are_current():
    from scripts import kernel_docs

    assert kernel_docs.is_current(kernel_docs.PLUGIN_PAGE), (
        "The generated tables in docs/kernel-refactor/plugin-interfaces.md are stale. "
        f"Run `{kernel_docs.COMMAND}` and commit the page.")


def test_compatibility_imports_use_one_registry():
    from agent import extensions as public
    from agent.extensions import contracts, registry
    from agent.extensions.sessions import session_kind

    assert public.SessionKindPolicy is contracts.SessionKindPolicy
    assert public.KernelExtensions is registry.KernelExtensions
    with public.use(public.KernelExtensions()) as installed:
        assert registry.extensions() is installed
        assert session_kind("normal") is public.PLAIN_SESSION_KIND


# The orchestration layer owns the turn. Shared root modules below it are
# independent of the per-step tool, context and model packages.
_RANK = {
    "__init__": 0, "extensions": 0, "timing": 0, "recording": 0, "step_result": 0,
    "input_origin": 0, "resource_fence": 0, "run_fence": 0, "schema": 0,
    "execution_space": 0, "subagent_authority": 0, "turn_state": 0,
    "model": 1, "vision": 1, "caching": 1, "agent": 1,
    "context": 2, "prompts": 2, "doom_loop": 2, "suggestion_context": 2,
    "tools": 3, "structured_output": 3, "subagent_composition": 3,
    "hooks": 4, "attachment_delivery": 4, "effect_ledger": 4, "recovery": 4,
    "recovery_service": 4, "run_boundaries": 4, "session_title": 4,
    "subagent_runtime": 4, "suggestions": 4,
    "driver": 4, "inbox": 4, "loop": 4, "processor": 4,
}


def test_all_agent_root_modules_have_a_layer():
    root = BACKEND / "agent"
    roots = {path.relative_to(root).with_suffix("").parts[0] for path in root.rglob("*.py")}
    assert roots == _RANK.keys()


def _agent_module(name):
    parts = name.split(".")
    if parts[0] != "agent" or len(parts) < 2:
        return None
    if len(parts) > 2 and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts[1:3])


@pytest.mark.parametrize("former", ["agent.llm", "agent.tool_resolution", "session.image_pref",
                                    "tool.tool", "tool.registry", "tool.bash", "tool.video_production"])
def test_the_former_flat_module_paths_are_gone(former):
    """Moved modules are imported by their owning package only (ADR-0003)."""
    from importlib import import_module

    with pytest.raises(ModuleNotFoundError):
        import_module(former)


def reverse_imports():
    edges = set()
    for path in (BACKEND / "agent").rglob("*.py"):
        source = _agent_module(".".join(path.relative_to(BACKEND).with_suffix("").parts))
        source_rank = _RANK[source.split(".")[0]]
        visitor = _Visitor(path)
        visitor.visit(ast.parse(path.read_text(), filename=str(path)))
        for module, _, _ in visitor.found:
            target = _agent_module(module)
            if target and _RANK.get(target.split(".")[0], -1) > source_rank:
                edges.add(f"{source} -> {target}")
    return edges


def test_internal_reverse_imports_stay_bounded():
    expected = set((BACKEND / "tests/unit/kernel_agent_directions.txt").read_text().splitlines())
    assert reverse_imports() == expected


def largest_kernel_cycle() -> list[str]:
    """The kernel modules of the largest strongly connected import component.

    Every import counts, at the top, in a function or under TYPE_CHECKING:
    a lazy import still ties the two modules' changes together.
    """
    modules = {_module_name(path): path for path in kernel_files()}

    def owner(target):  # `from agent.driver import X` and `import agent.driver` both reach agent.driver
        while target and target not in modules:
            target = target.rpartition(".")[0]
        return target

    graph = {module: {owner(target) for target, _, _ in _visit(path).found} - {"", module}
             for module, path in modules.items()}
    index, low, stack, on_stack, largest = {}, {}, [], set(), []

    def connect(module):  # Tarjan; the kernel's import depth is far below the recursion limit
        nonlocal largest
        index[module] = low[module] = len(index)
        stack.append(module)
        on_stack.add(module)
        for target in graph[module]:
            if target not in index:
                connect(target)
                low[module] = min(low[module], low[target])
            elif target in on_stack:
                low[module] = min(low[module], index[target])
        if low[module] == index[module]:
            component = []
            while not component or component[-1] != module:
                component.append(stack.pop())
                on_stack.discard(component[-1])
            largest = max(largest, component, key=len)

    for module in sorted(graph):
        if module not in index:
            connect(module)
    return sorted(largest)


def test_the_largest_kernel_import_cycle_stays_bounded():
    # 80 of 145 kernel modules on 2026-12-09; the run identity and refusal types
    # moved to the leaf agent/run_fence.py. Lower the bound when it shrinks.
    assert len(largest_kernel_cycle()) <= 78


#: Event kinds whose fold step writes transcript rows: Message and Part events
#: (``event_fold.surface_delta``), removals, provider replay and its imports.
_TRANSCRIPT_KINDS = frozenset({
    "message.created", "message.updated", "part.created", "part.updated",
    "step.started", "step.finished", "tool.called", "tool.updated", "tool.result",
    "surface.messages_removed", "provider.transcript", "surface.model_import",
})


def test_only_the_transcript_writer_writes_the_transcript():
    """Message and Part rows and their events are written by session.transcript_writer alone.

    Anything else constructs no ``db.models`` Message or Part row and appends
    none of their event kinds; it hands the writer a change instead.
    """
    offenders = []
    for path in _python_files(BACKEND):
        relative = path.relative_to(BACKEND)
        if relative.parts[0] in NOT_LAYERED or relative.as_posix() == "session/transcript_writer.py":
            continue
        tree = ast.parse(path.read_text(), filename=str(path))
        rows = {alias.asname or alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
                and node.module in {"db.models.message", "db.models.part"}
                for alias in node.names if alias.name in {"Message", "Part"}}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Name) and node.func.id in rows:
                offenders.append(f"{relative}:{node.lineno} constructs a {node.func.id} row")
            offenders.extend(
                f"{relative}:{node.lineno} appends {keyword.value.value}" for keyword in node.keywords
                if keyword.arg == "kind" and isinstance(keyword.value, ast.Constant)
                and keyword.value.value in _TRANSCRIPT_KINDS)
    assert not offenders, "Write the transcript through session.transcript_writer.append:\n" + "\n".join(offenders)
