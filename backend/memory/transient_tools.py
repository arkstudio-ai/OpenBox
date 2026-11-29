"""Which tool results carry memory text that is only ever read fresh.

The assistant gets that text from memory.tool_projection, re-read under the
current permissions; saved chat history, events and anyone else who can open
the chat keep only references. Dependency-free so chat persistence and the
projection share one definition.
"""
from collections.abc import Mapping
from typing import Any

TRANSIENT_TOOL_IDS = frozenset({"memory_search", "memory_read_sources", "memory_read_more", "memory.read_more", "current_task_state"})
#: creator_context's read actions return memory text as well; its saves do not.
LEGACY_READ_ACTIONS = frozenset({"get_user_context", "search_memories", "list_active_memories"})
#: Every tool whose part ``memory_operation`` may find a memory read in.
COVERED_TOOL_IDS = TRANSIENT_TOOL_IDS | {"creator_context", "batch"}


def tool_input(part: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(part, Mapping):
        return {}
    value = part.get("input")
    if not isinstance(value, Mapping):
        state = part.get("state")
        value = state.get("input") if isinstance(state, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def _legacy_read(arguments: Any) -> bool:
    """Whether creator_context arguments ask for a memory read; arguments of another shape never do."""
    action = arguments.get("action") if isinstance(arguments, Mapping) else None
    return isinstance(action, str) and action in LEGACY_READ_ACTIONS


def _transient_tool(tool: Any) -> bool:
    return isinstance(tool, str) and tool in TRANSIENT_TOOL_IDS


def memory_operation(identity: Any, part: Mapping[str, Any]) -> str | None:
    """The memory read a tool part performed, or None when it holds no memory text.

    Never raises: a value of an unexpected shape where a tool or action name
    belongs (a list, an object) names no memory read.
    """
    if _transient_tool(identity):
        return identity
    if identity == "creator_context" and _legacy_read(tool_input(part)):
        return "creator_context"
    if identity == "batch":
        # Older batches flattened child results into an unversioned string.
        # They cannot be safely replayed or shown in a shared chat either.
        calls = tool_input(part).get("invocations")
        if isinstance(calls, list) and any(
            isinstance(call, Mapping) and (
                _transient_tool(call.get("tool")) or
                call.get("tool") == "creator_context" and _legacy_read(call.get("parameters"))
            ) for call in calls
        ):
            return "batch"
    return None
