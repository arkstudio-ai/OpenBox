"""Dispatch catalogues, tool packs and the tool hooks."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping

from core.log import create_logger
from .contracts import HoldPoint, Outcome, ToolCall, ToolHook
from .registry import dispatcher, extensions
from .runs import outcome_of, require_unheld
from .validation import _defining

log = create_logger("agent.extensions")


@dispatcher("propagate")
def catalog_tools() -> list:
    """The installed catalogs' tools, in registration order; a catalog's exception reaches the caller."""
    found = []
    before = {}
    for catalog in extensions().tool_catalogs:
        anchor = getattr(catalog, "insert_before", None)
        if anchor is None:
            found.extend(catalog.tools())
        else:
            before.setdefault(anchor, []).extend(catalog.tools())
    if not before:
        return found
    ordered = []
    for tool in found:
        ordered.extend(before.pop(tool.id, ()))
        ordered.append(tool)
    # A product may run alone without the platform tool marking its position.
    for tools in before.values():
        ordered.extend(tools)
    return ordered


@dispatcher("propagate")
def spending_tools() -> Mapping[str, tuple[frozenset[str], str | None]]:
    """The calls that spend credits: ``(actions, the action a call that names none means)`` by tool."""
    return extensions().spending_tools


@dispatcher("propagate")
def pack_tools() -> list:
    """The installed packs' tools, in registration order; a pack's exception reaches the caller.

    ``register_builtin_tools`` calls this at startup, so a pack that cannot list
    its tools stops startup, as an import error of one of its tools did when
    the registry imported them itself.
    """
    found = []
    for pack in extensions().tool_packs:
        found.extend(pack.tools().values())
    return found


@dispatcher("propagate")
def stage_summaries() -> tuple:
    """The installed packs' ``StageSummary`` declarations, in registration order."""
    return tuple(pack.stage_summary for pack in extensions().tool_packs
                 if getattr(pack, "stage_summary", None) is not None)


@dispatcher("closed")
def admit_pack_tools(tools: dict, *, user_id: str | None) -> dict:
    """A step's resolved tools after every pack withheld what it does not offer now.

    A pack whose ``admit`` fails withholds its own tools and every id it
    declares in ``withholds`` (fail closed).
    """
    for pack in extensions().tool_packs:
        try:
            tools = pack.admit(tools, user_id=user_id)
        except Exception:
            log.exception("Tool pack withheld after a failure pack=%s", pack.name)
            withheld: set = set()
            try:
                withheld |= set(pack.tools())
            except Exception:
                log.exception("Tool pack lists no tools after a failure pack=%s", pack.name)
            try:
                withheld |= set(getattr(pack, "withholds", ()))
            except Exception:
                log.exception("Tool pack declares no withheld tools after a failure pack=%s", pack.name)
            tools = {tool_id: tool for tool_id, tool in tools.items() if tool_id not in withheld}
    return tools


@dispatcher("propagate")
async def check_before_call(tool_id: str, args: dict, ctx) -> Any:
    """The first pack refusal of this call, or None. A pack's exception reaches the caller, never allows."""
    for pack in extensions().tool_packs:
        refusal = await pack.before_call(tool_id, args, ctx)
        if refusal is not None:
            return refusal
    return None


# ---------------------------------------------------------------------------
# Tool hooks: the kernel's call points (tool/framework/tool.py, agent/hooks.py,
# agent/processor.py, agent/tools/step_catalogue.py)
# ---------------------------------------------------------------------------
#
# A hook's exception always reaches the caller unchanged: a hook that fails
# refuses the call, it never lets it through.


@dispatcher("propagate")
async def before_tool_call(call: ToolCall) -> None:
    """``tool.before``: the hold checks at ``HoldPoint.TOOL``, then every hook's ``before``, in registration order."""
    registry = extensions()
    if registry.hold_checks:
        ctx = call.ctx
        await require_unheld(ctx.session_id, ctx.user_id, HoldPoint.TOOL, abort=ctx.abort)
    for _hook, before in _defining(registry.tool_hooks, "before"):
        await before(call)


@dispatcher("propagate")
async def admit_tool_call(call: ToolCall) -> None:
    """``tool.admit``: every hook's ``admit``, in registration order, before the body clock starts."""
    for _hook, admit in _defining(extensions().tool_hooks, "admit"):
        await admit(call)


@dispatcher("propagate")
async def run_tool_call(call: ToolCall, body: Callable[[], Any]) -> Any:
    """``tool.around``: ``body()`` inside every hook's ``around``, the lowest ``order`` outermost."""
    proceed = body
    wrappers = sorted(_defining(extensions().tool_hooks, "around"), key=lambda item: item[0].order)
    for _hook, around in reversed(wrappers):  # sorted is stable: equal orders keep registration
        proceed = _wrapped(around, call, proceed)
    return await proceed()


def _wrapped(around: Callable, call: ToolCall, proceed: Callable[[], Any]) -> Callable[[], Any]:
    async def run():
        return await around(call, proceed)
    return run


@dispatcher("propagate")
def tool_restrictions() -> tuple[ToolHook, ...]:
    """``tool.restrict``: the hooks that put a run in a mode narrowing its tools, in registration order."""
    return tuple(hook for hook, _restrict in _defining(extensions().tool_hooks, "restrict"))


@dataclass(slots=True, eq=False)
class _StagedCall:
    ctx: Any
    part_id: str
    #: The call's arguments as the dispatcher validated them, or None.
    arguments: Any = None
    open: bool = True
    claimed: bool = False


_staged_call: ContextVar[_StagedCall | None] = ContextVar("staged_tool_call", default=None)


@contextmanager
def staged_tool_call(ctx, part_id: str, arguments=None) -> Iterator[_StagedCall]:
    """A dispatcher runs this call's stages itself around the body it calls in this block.

    The body claims the call (``claim_staged_call``) when it has a pipeline of
    its own (``define_tool``): it then runs only the body, on ``arguments``.
    """
    state = _StagedCall(ctx, part_id, arguments)
    token = _staged_call.set(state)
    try:
        yield state
    finally:
        state.open = False
        _staged_call.reset(token)


def claim_staged_call(ctx) -> _StagedCall | None:
    """``define_tool``: the staged call when a dispatcher staged exactly this call and nothing claimed it yet.

    Claiming it means the body runs alone. None means nobody staged this call
    (a direct call, or a body's own nested call): the body runs every stage itself.
    """
    state = _staged_call.get()
    if (state is None or not state.open or state.claimed or state.ctx is not ctx
            or state.part_id != getattr(ctx, "part_id", None)):
        return None
    state.claimed = True
    return state


#: The outcomes that stop a tool call where it is (a held Task, a spent turn
#: budget), wherever the exception is raised: in a stage or in the body itself.
STOPS_TOOL_CALL = frozenset({Outcome.ABORT, Outcome.END_TURN})


@dispatcher("open")
def stops_tool_call(error: BaseException) -> bool:
    """Whether a generic tool error handler re-raises ``error`` instead of reporting it as the tool's error.

    True for any exception whose outcome stops the call (``STOPS_TOOL_CALL``),
    so a plugin's hold or spent budget reaches the loop however it was raised.
    """
    return outcome_of(error) in STOPS_TOOL_CALL


# ---------------------------------------------------------------------------
# Plugin-private state on a ToolContext
# ---------------------------------------------------------------------------
#
# ``ToolContext._plugin_state`` maps a plugin's keys to its values; the kernel
# never reads it. A write replaces the whole mapping instead of mutating it, so
# ``copy.copy(ctx)`` copies keep the semantics of separate attributes: a write
# on a copy never changes the original.


def plugin_state(ctx, key: str, default: Any = None) -> Any:
    state = getattr(ctx, "_plugin_state", None)
    if not state:
        return default
    return state.get(key, default)


def set_plugin_state(ctx, key: str, value: Any) -> None:
    state = getattr(ctx, "_plugin_state", None) or {}
    ctx._plugin_state = {**state, key: value}
