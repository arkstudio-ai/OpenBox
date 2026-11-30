"""Ratchets for the registered plugin surface, phase state, and agent import direction."""
import ast

from tests.unit.test_kernel_import_direction import BACKEND, _Visitor


def test_registered_interfaces_and_phase_state_stay_bounded():
    from agent.extensions import contracts, validation
    from agent.loop import _Run, _ProviderStep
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
    assert len(_Run.__slots__) <= 128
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
    "extensions": 0, "timing": 0, "recording": 0, "step_result": 0,
    "model": 1, "context": 2, "tools": 3,
    "driver": 4, "inbox": 4, "loop": 4, "processor": 4,
}


def _agent_module(name):
    from agent import LEGACY_MODULES

    parts = name.split(".")
    if parts[0] != "agent" or len(parts) < 2:
        return None
    if parts[1] in LEGACY_MODULES:
        return LEGACY_MODULES[parts[1]].removeprefix("agent.")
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
        source_rank = _RANK.get(source.split(".")[0])
        if source_rank is None:
            continue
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
