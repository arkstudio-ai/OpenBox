"""Ratchets for the registered plugin surface, phase state, and agent import direction."""
import ast

from tests.unit.test_kernel_import_direction import BACKEND, _Visitor, canonical_module


def test_registered_interfaces_and_phase_state_stay_bounded():
    from agent.extensions import contracts, validation
    from agent.loop import _Run, _ProviderStep, _StepRequest, _StepReply
    from agent.processor import _Step

    interfaces = validation._INTERFACES
    assert len(interfaces) <= 35
    assert sum(len(i.methods) + len(i.optional) for i in interfaces.values()) <= 154
    for interface in interfaces.values():
        protocol = getattr(contracts, interface.protocol, None)
        if protocol is None:  # Structural ports declared outside this module.
            continue
        declared = {name for cls in protocol.__mro__ if cls.__module__ == contracts.__name__
                    for name, member in vars(cls).items() if not name.startswith("_") and callable(member)}
        assert not declared.difference(interface.methods, interface.optional), interface.protocol
    assert len(_Run.__slots__) <= 104
    assert len(_StepRequest.__slots__) <= 15
    assert len(_StepReply.__slots__) <= 5
    assert len(_ProviderStep.__slots__) <= 17
    assert len(_Step.__slots__) <= 44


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
    "input_origin": 0, "plan_part": 0, "resource_fence": 0, "schema": 0,
    "execution_space": 0, "subagent_authority": 0, "turn_state": 0,
    "model": 1, "vision": 1, "caching": 1, "agent": 1,
    "context": 2, "prompts": 2, "doom_loop": 2, "suggestion_context": 2,
    "tools": 3, "structured_output": 3, "subagent_composition": 3,
    "hooks": 4, "attachment_delivery": 4, "effect_ledger": 4, "recovery": 4,
    "recovery_service": 4, "run_boundaries": 4, "session_title": 4,
    "subagent_runtime": 4, "suggestions": 4, "task_handoff": 4,
    "driver": 4, "inbox": 4, "loop": 4, "processor": 4,
}


def test_all_agent_root_modules_have_a_layer():
    root = BACKEND / "agent"
    roots = {path.relative_to(root).with_suffix("").parts[0] for path in root.rglob("*.py")}
    assert roots == _RANK.keys()


def _agent_module(name):
    parts = canonical_module(name).split(".")
    if parts[0] != "agent" or len(parts) < 2:
        return None
    if len(parts) > 2 and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts[1:3])


def test_old_agent_paths_share_module_identity(monkeypatch):
    from importlib import import_module
    from agent import LEGACY_MODULES

    for old, canonical in LEGACY_MODULES.items():
        current = import_module(canonical)
        assert import_module("agent." + old) is current
    from agent import llm
    from agent.model import llm as model
    marker = object()
    monkeypatch.setattr(llm, "stream_llm", marker)
    assert model.stream_llm is marker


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
