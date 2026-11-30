"""Ratchets for the registered plugin surface, phase state, and agent import direction."""
import ast

from tests.unit.test_kernel_import_direction import BACKEND, _Visitor


def test_registered_interfaces_and_phase_state_stay_bounded():
    from agent.extensions import contracts, validation
    from agent.loop import _Run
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
    assert len(_Run.__slots__) <= 148
    assert len(_Step.__slots__) <= 50


def test_compatibility_imports_use_one_registry():
    from agent import extensions as public
    from agent.extensions import contracts, registry
    from agent.extensions.sessions import session_kind

    assert public.SessionKindPolicy is contracts.SessionKindPolicy
    assert public.KernelExtensions is registry.KernelExtensions
    with public.use(public.KernelExtensions()) as installed:
        assert registry.extensions() is installed
        assert session_kind("normal") is public.PLAIN_SESSION_KIND


# Logical ownership also covers the flat module names while callers migrate.
_GROUPS = {
    "extensions": "extensions timing recording step_result",
    "model": "model gateway llm model_adapter model_capabilities model_chat model_resolve model_responses "
             "native_tool_search provider_request provider_retry retry sse_transport stream_deadline usage",
    "context": "context compaction compaction_select context_budget context_pressure context_stall "
               "image_window message_projection request_messages token_accounting",
    "tools": "tools deferred_tools exposure_signals intent_packs nested_tool_runtime prompt_visibility "
             "tool_exposure tool_exposure_budget tool_payload tool_payload_report tool_permission "
             "tool_resolution tool_runtime tool_scheduler",
    "orchestration": "driver inbox loop processor",
}
_RANK = {stem: rank for rank, names in enumerate(_GROUPS.values()) for stem in names.split()}


def _agent_module(name):
    parts = name.split(".")
    if parts[0] != "agent" or len(parts) < 2:
        return None
    if len(parts) > 2 and parts[1] in {"tools", "context", "model", "extensions"}:
        return ".".join(parts[1:3])
    return parts[1]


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
