"""Intent packs: platform tools preloaded when a request plainly needs them (B3).

An intent pack names a few platform tools whose definitions the portable
planner sends on the first step, before any discovery, when the current user
turn asks for that kind of work (an explicit trigger) or durable product state
needs the controls (an active trigger). 4bb0d546:docs/TOOL_SCHEMA_DEFERRED_LOADING_PLAN.md
sections 4.4 and 4.5; docs/KERNEL_DSH_COMPARISON_20261128.md section 21, B3.

The kernel owns the mechanism only:

- the routing input (``IntentRequest``): the user's task text with knowledge
  loader directives removed, lower-cased, its URLs and attachment kinds; never
  Skill names or bodies, never sandbox data;
- the order packs are attributed and compete for budget (``IntentPackTable``);
- the rule that only platform-plane built-ins are preloaded. A sandbox or MCP
  tool never enters a pack, whatever a declaration names
  (agent/tool_exposure.py checks every member against the eligible catalogue).

Which tools form a pack and when it applies is declared by the domain package
that owns those tools, through the optional ``intent_packs()`` method of its
ToolPack (agent/extensions.py). The kernel never imports a domain package; the
entry point registers them (main.py ``_build_kernel_extensions``). The
declarations are read while ``agent_tuning.domain_intent_packs`` is on; with
it off the planner keeps the kernel's built-in table, which goes with the
switch.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Iterable

from core.log import create_logger

if TYPE_CHECKING:
    from agent.tools.exposure import ExposureSignals

log = create_logger("agent.intent_packs")

_PACK_NAME = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
#: Default table position: after every pack that states one.
DEFAULT_ORDER = 1_000


@dataclass(frozen=True)
class IntentRequest:
    """What an explicit trigger sees of the current user turn.

    ``text`` is the user's own task text with knowledge-loader directives
    removed ("only load the video skill" names no video work), lower-cased.
    ``urls`` are the URLs it contains; ``attachment_kinds`` the lower-cased
    kinds of its attachments (image, video, pdf, ...).
    """

    text: str = ""
    urls: tuple[str, ...] = ()
    attachment_kinds: frozenset[str] = frozenset()


@dataclass(frozen=True)
class IntentPack:
    """One pack: its members, most important first, and when it is preloaded.

    ``when_requested`` decides from the current user turn; ``when_active``
    from durable product state (an open todo list, an unfinished video
    production). Product-state packs are pinned: the budgeter keeps their lead
    control even past the soft target. ``order`` is the pack's position in the
    table: a tool that belongs to several preloaded packs is attributed to the
    one placed last, the more specific workflow. ``precedence`` ranks packs
    whose members compete for the same budget, lowest first; packs without one
    follow in table order.
    """

    name: str
    members: tuple[str, ...]
    when_requested: Callable[[IntentRequest], bool] | None = None
    when_active: Callable[["ExposureSignals"], bool] | None = None
    order: int = DEFAULT_ORDER
    precedence: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _PACK_NAME.fullmatch(self.name):
            raise ValueError(f"invalid intent pack name: {self.name!r}")
        members = tuple(self.members)
        if not members or any(not isinstance(tool_id, str) or not tool_id for tool_id in members):
            raise ValueError(f"intent pack {self.name!r} needs non-empty tool ids")
        if len(set(members)) != len(members):
            raise ValueError(f"intent pack {self.name!r} lists a tool twice")
        object.__setattr__(self, "members", members)


def _holds(predicate, value, pack: str) -> bool:
    if predicate is None:
        return False
    try:
        return bool(predicate(value))
    except Exception as exc:
        # A broken trigger preloads nothing; discovery still finds the tools.
        log.warning("Intent pack trigger failed pack=%s error_type=%s", pack, type(exc).__name__)
        return False


@dataclass(frozen=True)
class IntentPackTable:
    """The packs one plan routes with, in table order.

    ``builtin_only`` admits only members whose catalogue entry is a
    platform-plane built-in; the kernel's legacy table checked the plane only.
    """

    packs: tuple[IntentPack, ...] = ()
    precedence_order: tuple[str, ...] = ()
    builtin_only: bool = True

    @classmethod
    def of(cls, packs: Iterable[IntentPack], *, builtin_only: bool = True) -> "IntentPackTable":
        indexed = list(enumerate(packs))
        seen: set[str] = set()
        unique = []
        for index, pack in indexed:
            if pack.name in seen:
                log.error("Intent pack declared twice, later one ignored pack=%s", pack.name)
                continue
            seen.add(pack.name)
            unique.append((index, pack))
        ordered = tuple(pack for _index, pack in sorted(unique, key=lambda item: (item[1].order, item[0])))
        ranked = sorted((pack.precedence, position, pack.name) for position, pack in enumerate(ordered)
                        if pack.precedence is not None)
        precedence = tuple(name for _precedence, _position, name in ranked)
        precedence += tuple(pack.name for pack in ordered if pack.name not in precedence)
        return cls(ordered, precedence, builtin_only)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(pack.name for pack in self.packs)

    def members(self, pack: str | None) -> tuple[str, ...]:
        for candidate in self.packs:
            if candidate.name == pack:
                return candidate.members
        return ()

    def rank(self, tool_id: str, pack: str | None) -> int:
        """Position of a tool in its pack (most important first); unknown last."""
        members = self.members(pack)
        return members.index(tool_id) if tool_id in members else len(members)

    def precedence(self, pack: str | None) -> int:
        order = self.precedence_order
        return order.index(pack) if pack in order else len(order)

    def requested(self, request: IntentRequest) -> tuple[str, ...]:
        """Packs the current user turn asks for, in table order."""
        return tuple(pack.name for pack in self.packs if _holds(pack.when_requested, request, pack.name))

    def active(self, signals: "ExposureSignals") -> tuple[str, ...]:
        """Packs durable product state needs, in table order."""
        return tuple(pack.name for pack in self.packs if _holds(pack.when_active, signals, pack.name))


@dataclass(frozen=True)
class ResidentCandidate:
    """A deferred built-in worth keeping resident when the budget allows (B4).

    ``rank`` orders candidates across domains, most used first (lower is
    promoted first). Promotion is ``agent_tuning.resident_tool_promotion``;
    the budgeter keeps a candidate only while the resident definitions, the
    A3 listing and the promoted tools stay within ``resident_hard_chars``.
    """

    tool_id: str
    rank: int


class IntentToolPack:
    """A ToolPack (agent/extensions.py) that only declares intent packs.

    It adds no tools (tool/registry.py still registers them), withholds none
    and checks no call: a domain package uses it to state when its tools are
    preloaded without taking over their registration, and which of them are
    worth keeping resident (``resident_candidates``).
    """

    capability: str | None = None

    def __init__(self, name: str, *packs: IntentPack,
                 resident: tuple[ResidentCandidate, ...] = ()) -> None:
        self.name = name
        self._packs = tuple(packs)
        self._resident = tuple(resident)

    def resident_candidates(self) -> tuple[ResidentCandidate, ...]:
        return self._resident

    def tools(self) -> dict:
        return {}

    def admit(self, tools: dict, *, user_id: str | None) -> dict:
        return tools

    async def before_call(self, tool_id: str, args: dict, ctx) -> None:
        return None

    def intent_packs(self) -> tuple[IntentPack, ...]:
        return self._packs


#: (registry, table) of the last lookup. The installed registry is sealed, so
#: its declarations are read once per registry rather than on every step.
_registered: tuple[object, IntentPackTable] | None = None


def registered_intent_packs() -> IntentPackTable:
    """The intent packs the installed tool packs declare (``ToolPack.intent_packs()``).

    A tool pack without the method declares none. One whose declaration fails
    contributes none (logged); the others still apply. Without an installed
    registry the table is empty: nothing is preloaded and discovery finds
    every deferred tool.
    """
    global _registered
    from agent.extensions import extensions

    registry = extensions()
    if _registered is not None and _registered[0] is registry:
        return _registered[1]
    declared: list[IntentPack] = []
    for tool_pack in registry.tool_packs:
        declare = getattr(tool_pack, "intent_packs", None)
        if declare is None:
            continue
        try:
            packs = tuple(declare())
            if not all(isinstance(pack, IntentPack) for pack in packs):
                raise TypeError("intent_packs() must return IntentPack values")
        except Exception as exc:
            log.error("Intent packs not declared tool_pack=%s error_type=%s",
                      getattr(tool_pack, "name", type(tool_pack).__name__), type(exc).__name__)
            continue
        declared.extend(packs)
    table = IntentPackTable.of(declared, builtin_only=True)
    _registered = (registry, table)
    return table


def registered_resident_candidates() -> tuple[str, ...]:
    """Tool ids the installed tool packs would keep resident, most used first.

    Optional ``ToolPack.resident_candidates()``; a failing declaration
    contributes nothing. A tool named twice keeps its best rank.
    """
    from agent.extensions import extensions

    best: dict[str, tuple[int, int]] = {}
    position = 0
    for tool_pack in extensions().tool_packs:
        declare = getattr(tool_pack, "resident_candidates", None)
        if declare is None:
            continue
        try:
            candidates = tuple(declare())
            if not all(isinstance(item, ResidentCandidate) for item in candidates):
                raise TypeError("resident_candidates() must return ResidentCandidate values")
        except Exception as exc:
            log.error("Resident candidates not declared tool_pack=%s error_type=%s",
                      getattr(tool_pack, "name", type(tool_pack).__name__), type(exc).__name__)
            continue
        for item in candidates:
            position += 1
            key = (item.rank, position)
            if item.tool_id not in best or key < best[item.tool_id]:
                best[item.tool_id] = key
    return tuple(tool_id for tool_id, _key in sorted(best.items(), key=lambda pair: pair[1]))
