"""Provider-neutral tool catalogue and schema-exposure planning.

Registration, authorization and provider visibility are deliberately separate
concepts.  This module starts *after* agent allowlists and whole-tool
permissions have produced an eligible mapping; it never reads Skill content
and never performs database, provider or sandbox I/O.
"""
from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Iterable, Literal, Mapping

from agent.tools.intent_packs import (
    IntentPackTable,
    IntentRequest,
    registered_intent_packs,
    registered_resident_candidates,
)
from tool.framework.tool import ToolInfo


ToolSource = Literal["builtin", "custom", "mcp", "synthetic"]
ToolPlane = Literal["platform", "sandbox"]

SAME_RESPONSE_SAFE_TOOL_IDS_V1 = frozenset({
    "read",
    "glob",
    "grep",
    "todo_read",
})

MEMORY_READ_IDS = frozenset({
    "memory_prepare", "memory_search", "memory_read_sources", "memory_read_more", "current_task_state",
})
# Explicit memory reads and discovery slots must also work for custom presets
# without a searchable catalogue, so a tool declaring one of these exposures
# (ToolInfo.exposure) is direct for every agent allowed to call it. The
# caller's admission still filters them.
ALWAYS_DIRECT_EXPOSURES = frozenset({"resident", "discovery"})

BUILD_RESIDENT_IDS = MEMORY_READ_IDS | {
    "capability_search",
    "skill_search",
    "bash",
    "read",
    "write",
    "glob",
    "grep",
    "skill",
    "question",
    "task",
    "memory_forget",
}

_TURN_RESEARCH_TOOLS = frozenset({
    "web_search", "web_fetch", "view_image", "browser_action", "todo_write", "todo_read", "share_file",
})


class RevealBudgetExceeded(ValueError):
    """The requested tools do not fit the next step's definition budget; nothing was revealed."""

AGENT_RESIDENT_IDS: Mapping[str, frozenset[str]] = MappingProxyType({
    "build": BUILD_RESIDENT_IDS,
    "plan": MEMORY_READ_IDS | {"bash", "read", "glob", "grep", "question", "plan_exit"},
    "explore": frozenset({"bash", "read", "glob", "grep"}),
    "general": MEMORY_READ_IDS | {"bash", "read", "glob", "grep", "skill", "skill_search"},
})

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SPACE = re.compile(r"\s+")
_URL = re.compile(r'https?://[^\s<>"]+', re.IGNORECASE)


def _frozen_mapping(values: Mapping) -> Mapping:
    return MappingProxyType(dict(values))


def _clean_hint(value: str, *, sandbox: bool) -> str:
    cleaned = _SPACE.sub(" ", _CONTROL_CHARS.sub("", value or "")).strip()
    if sandbox:
        cleaned = html.escape(cleaned, quote=True)
    # A hint is a bounded routing aid, never the full operational contract.
    return cleaned[:200]


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    provider_name: str
    discovery_hint: str
    parameter_names: tuple[str, ...]
    source: ToolSource
    plane: ToolPlane
    pack: str | None
    schema_digest: str
    schema_chars: int
    same_response_safe: bool = False

    def __post_init__(self) -> None:
        if not self.id or not self.provider_name:
            raise ValueError("catalogue identities must be non-empty")
        if self.source not in {"builtin", "custom", "mcp", "synthetic"}:
            raise ValueError("unknown tool source")
        if self.plane not in {"platform", "sandbox"}:
            raise ValueError("unknown tool plane")
        if self.plane == "sandbox" and self.pack is not None:
            raise ValueError("sandbox-plane tools cannot belong to an intent pack")
        if self.plane == "sandbox" and self.same_response_safe:
            raise ValueError("sandbox-plane tools cannot execute on native reveal")
        if self.schema_chars < 0:
            raise ValueError("schema_chars must be non-negative")


@dataclass(frozen=True)
class EligibleCatalog:
    tools: Mapping[str, ToolInfo]
    entries: Mapping[str, CatalogEntry]
    generation: str

    def __post_init__(self) -> None:
        tool_ids = tuple(self.tools)
        entry_ids = tuple(self.entries)
        if tool_ids != entry_ids:
            raise ValueError("eligible tools and catalogue entries must have identical stable ids")
        object.__setattr__(self, "tools", _frozen_mapping(self.tools))
        object.__setattr__(self, "entries", _frozen_mapping(self.entries))

    def companions(self, tool_id: str) -> frozenset[str]:
        """The tools a call of ``tool_id`` needs in the same request (``ToolInfo.companions``)."""
        return frozenset(getattr(self.tools.get(tool_id), "companions", None) or ())


@dataclass(frozen=True)
class ExposurePlan:
    direct_ids: tuple[str, ...]
    deferred_ids: tuple[str, ...]
    discovery_ids: tuple[str, ...]
    reasons: Mapping[str, str]
    strategy: str
    schema_chars: int
    # The intent packs this plan was routed with, so the budgeter ranks pack
    # members by that snapshot even if the registry is later replaced.
    pack_table: IntentPackTable = field(default_factory=registered_intent_packs)

    def __post_init__(self) -> None:
        direct = set(self.direct_ids)
        deferred = set(self.deferred_ids)
        if direct & deferred:
            raise ValueError("a tool cannot be direct and deferred in one plan")
        object.__setattr__(self, "reasons", _frozen_mapping(self.reasons))


@dataclass(frozen=True)
class ExposureSignals:
    user_task_text: str = ""
    urls: tuple[str, ...] = ()
    attachment_kinds: tuple[str, ...] = ()
    has_open_todos: bool = False
    has_active_video_production: bool = False
    has_active_video_job: bool = False
    browser_workflow_active: bool = False
    deliverable_asset_ids: tuple[str, ...] = ()
    signal_errors: tuple[str, ...] = ()
    only_standalone_video_jobs: bool = False
    opening_greeting: bool = False
    workflow_direct: frozenset[str] | None = None
    # Tools the product workflow's trusted state needs this step (StepWorkflow.required_tool_ids).
    required_tool_ids: frozenset[str] = frozenset()


def _normalized_schema(tool: ToolInfo) -> dict:
    # Local import avoids an import cycle while agent.model.llm constructs adapters.
    from agent.model.llm import _tool_parameters_schema

    return _tool_parameters_schema(tool)


def _infer_identity(lookup_name: str, tool: ToolInfo) -> tuple[str, str, ToolSource, ToolPlane]:
    execute = getattr(tool, "execute", None)
    canonical = (
        getattr(tool, "canonical_id", None)
        or getattr(execute, "_mcp_canonical_id", None)
        or tool.id
        or lookup_name
    )
    provider_name = getattr(tool, "provider_name", None) or lookup_name
    source = str(getattr(tool, "source", "builtin") or "builtin")
    plane = str(getattr(tool, "plane", "platform") or "platform")

    if getattr(execute, "_mcp_canonical_id", None) or lookup_name.startswith("mcp_"):
        source = "mcp"
        plane = "sandbox"
    return str(canonical), str(provider_name), source, plane  # type: ignore[return-value]


def build_eligible_catalog(tools: Mapping[str, ToolInfo]) -> EligibleCatalog:
    """Project a permission-filtered ToolInfo mapping into a stable catalogue."""
    projected: list[tuple[str, ToolInfo, CatalogEntry]] = []
    for lookup_name, tool in tools.items():
        canonical_id, provider_name, source, plane = _infer_identity(lookup_name, tool)
        schema = _normalized_schema(tool)
        properties = schema.get("properties", {})
        parameter_names = tuple(sorted(properties)) if isinstance(properties, dict) else ()
        description = str(tool.description or "")
        digest_payload = json.dumps(
            {"description": description, "parameters": schema},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        schema_digest = hashlib.sha256(digest_payload.encode("utf-8")).hexdigest()
        # Budget the actual provider envelope, including function wrappers and
        # array punctuation. Summing singleton arrays is a conservative bound
        # for the combined array, independent of the selected provider dialect.
        from agent.model.tool_payload import build_tool_definitions
        schema_chars = max(len(json.dumps(
            build_tool_definitions({provider_name: tool}, dialect),
            ensure_ascii=False, separators=(",", ":"),
        )) for dialect in ("litellm", "responses"))
        explicit_hint = str(getattr(tool, "discovery_hint", "") or "")
        hint = _clean_hint(
            explicit_hint or description,
            sandbox=plane == "sandbox",
        )
        pack = getattr(tool, "pack", None)
        # Production allowlist is the sole source of same-response authority.
        # Custom/platform metadata cannot impersonate an audited built-in even
        # by choosing the same canonical id.
        same_response_safe = (
            source == "builtin"
            and canonical_id in SAME_RESPONSE_SAFE_TOOL_IDS_V1
        )
        if plane == "sandbox":
            pack = None
            same_response_safe = False

        entry = CatalogEntry(
            id=canonical_id,
            provider_name=provider_name,
            discovery_hint=hint,
            parameter_names=parameter_names,
            source=source,  # type: ignore[arg-type]
            plane=plane,  # type: ignore[arg-type]
            pack=pack,
            schema_digest=schema_digest,
            schema_chars=schema_chars,
            same_response_safe=same_response_safe,
        )
        projected.append((canonical_id, tool, entry))

    projected.sort(key=lambda item: item[0])
    canonical_ids = [item[0] for item in projected]
    if len(canonical_ids) != len(set(canonical_ids)):
        raise ValueError("duplicate canonical tool identity")
    provider_names = [item[2].provider_name for item in projected]
    if len(provider_names) != len(set(provider_names)):
        raise ValueError("duplicate provider tool name")

    stable_tools = {canonical: tool for canonical, tool, _entry in projected}
    for canonical, _, entry in projected:
        if entry.provider_name != canonical and entry.provider_name in stable_tools:
            raise ValueError(f"provider tool name {entry.provider_name!r} collides with another canonical tool identity")
    stable_entries = {canonical: entry for canonical, _tool, entry in projected}
    generation_source = "\n".join(
        f"{entry.id}:{entry.provider_name}:{entry.schema_digest}"
        for entry in stable_entries.values()
    )
    generation = hashlib.sha256(generation_source.encode("utf-8")).hexdigest()
    return EligibleCatalog(stable_tools, stable_entries, generation)


def legacy_eager_plan(catalog: EligibleCatalog, *, strategy: str = "legacy_eager") -> ExposurePlan:
    ids = tuple(catalog.entries)
    return ExposurePlan(
        direct_ids=ids,
        deferred_ids=(),
        discovery_ids=(),
        reasons={tool_id: strategy for tool_id in ids},
        strategy=strategy,
        schema_chars=sum(catalog.entries[tool_id].schema_chars for tool_id in ids),
    )


def strip_skill_directives(text: str) -> str:
    """Remove knowledge-loader syntax before task-intent routing.

    This is deliberately narrow and deterministic. It prevents a request such
    as "only load/summarize video-production skill" from turning the skill's
    name into a media capability trigger.
    """
    lines = []
    for line in (text or "").splitlines():
        # A user often writes "do not load a skill. Create a video" on one
        # line. Treating the whole line as one directive erased the real task
        # and made explicit media requests lose their intent pack. Strong
        # sentence boundaries let us remove only the knowledge-loading clause;
        # commas remain inside one segment so "only load X, do not execute a
        # video" stays a single negative instruction and cannot self-trigger.
        segments = re.split(r"(?<=[。！？!?;；])|(?<=\.)\s+", line)
        kept: list[str] = []
        for segment in segments:
            stripped = segment.strip()
            if not stripped:
                continue
            if re.fullmatch(
                r"(?:/[\w.-]+|skill[:\s]+[\w.-]+)[。！？!?;；.]?",
                stripped,
                re.IGNORECASE,
            ):
                continue
            mentions_loader = bool(
                re.search(r"skill|技能", stripped, re.IGNORECASE)
                and re.search(
                    r"加载|总结|阅读|load|summari[sz]e|read",
                    stripped,
                    re.IGNORECASE,
                )
            )
            knowledge_only = mentions_loader and bool(
                re.search(
                    r"只|仅|不要|不执行|only|without|do\s+not",
                    stripped,
                    re.IGNORECASE,
                )
            )
            workflow_action = bool(
                re.search(
                    r"生成|创建|制作|渲染|转写|审批|generate|create|make|render|transcribe|approve",
                    stripped,
                    re.IGNORECASE,
                )
            )
            if knowledge_only or (mentions_loader and not workflow_action):
                continue
            kept.append(stripped)
        if kept:
            lines.append(" ".join(kept))
    return "\n".join(lines)


def intent_request(signals: ExposureSignals) -> IntentRequest:
    """The routing input of one user turn: knowledge-loader directives removed, lower-cased."""
    text = strip_skill_directives(signals.user_task_text).lower()
    urls = signals.urls or tuple(_URL.findall(text))
    return IntentRequest(
        text=text,
        urls=tuple(urls),
        attachment_kinds=frozenset(kind.lower() for kind in signals.attachment_kinds),
    )


def route_product_state_packs(
    signals: ExposureSignals, table: IntentPackTable | None = None,
) -> tuple[str, ...]:
    """Return packs required to resume durable product state safely."""
    return (table or registered_intent_packs()).active(signals)


def route_explicit_intent_packs(
    signals: ExposureSignals, table: IntentPackTable | None = None,
) -> tuple[str, ...]:
    """Return packs requested by the current user text or attachments."""
    return (table or registered_intent_packs()).requested(intent_request(signals))


def route_intent_packs(
    signals: ExposureSignals, table: IntentPackTable | None = None,
) -> tuple[str, ...]:
    """Compatibility union of explicit intent and durable product state."""
    active_table = table or registered_intent_packs()
    packs = set(route_explicit_intent_packs(signals, active_table))
    packs.update(route_product_state_packs(signals, active_table))
    return tuple(name for name in active_table.names if name in packs)


def _pack_member_allowed(entry: CatalogEntry | None) -> bool:
    return entry is not None and entry.plane == "platform" and entry.source == "builtin"


def preferred_editor_id(model_id: str, eligible_ids: Iterable[str]) -> str | None:
    """Select one schema-compatible editor for the current model (``ModelProfile.prefers_patch``)."""
    from agent.model.profile import model_profile
    eligible = set(eligible_ids)
    order = ("apply_patch", "edit") if model_profile(model_id or "").prefers_patch else ("edit", "apply_patch")
    return next((tool_id for tool_id in order if tool_id in eligible), None)


def continuation_ids(parts, materialized_ids: Iterable[str], previous: frozenset[str] = frozenset()) -> frozenset[str]:
    """Keep the most recently used capabilities available for their next operation.

    Completing the first image of a storyboard does not finish image creation.
    Bookkeeping must not evict that capability. This is only a routing hint:
    the next step still intersects permissions and enforces the hard budget.
    """
    visible = set(materialized_ids)
    bookkeeping = BUILD_RESIDENT_IDS | {"todo_write", "todo_read", "plan_enter", "plan_exit"}
    used = frozenset(
        part.tool for part in parts
        if getattr(part, "tool", None) in visible and part.tool not in bookkeeping
    )
    return used or previous


def step_requested_ids(
    fresh_reveals: Iterable[str], valid_reveals: Iterable[str], continued: frozenset[str] = frozenset(),
) -> frozenset[str]:
    """Honor the last step's discovery promise before reserving space for previous work."""
    return frozenset(fresh_reveals).intersection(valid_reveals) or continued


def resident_reasons(
    tools: Mapping[str, ToolInfo],
    *,
    agent_name: str,
    editor_id: str | None = None,
    greeting: bool = False,
) -> dict[str, str]:
    """What portable_plan materializes before any reveal, request or signal: id -> reason.

    ``tools`` maps canonical ids to definitions (``EligibleCatalog.tools``).
    "resident": the agent's resident table, a sole tool that asks for it and
    every tool that declares an always-direct exposure; "model_editor": the
    model's editor. A greeting drops the table and the editor.
    """
    eligible = set(tools)
    reasons = dict.fromkeys(() if greeting else set(AGENT_RESIDENT_IDS.get(agent_name, frozenset())) & eligible,
                            "resident")
    # A workflow can keep its sole eligible tool available without a discovery step.
    if len(eligible) == 1 and getattr(next(iter(tools.values())), "resident_when_sole", False) is True:
        reasons.update(dict.fromkeys(eligible, "resident"))
    # The memory reads and the logical discovery slots, not workflow
    # capabilities. Their presence in the eligible catalogue already proves
    # that the AgentDef and permission pass allowed them. Keep them resident
    # for config-defined agents too: a name-based resident table must not make
    # an explicitly allowlisted custom agent unable to discover its own
    # deferred tools.
    reasons.update({tool_id: "resident" for tool_id, tool in tools.items()
                    if getattr(tool, "exposure", "default") in ALWAYS_DIRECT_EXPOSURES})
    if not greeting and editor_id and editor_id in eligible:
        reasons[editor_id] = "model_editor"
    return reasons


def portable_plan(
    catalog: EligibleCatalog,
    *,
    agent_name: str,
    signals: ExposureSignals = ExposureSignals(),
    revealed_ids: Iterable[str] = (),
    requested_ids: Iterable[str] = (),
    used_tool_ids: Iterable[str] = (),
    editor_id: str | None = None,
) -> ExposurePlan:
    """Plan direct/deferred definitions without performing any I/O."""
    eligible = set(catalog.entries)
    if signals.workflow_direct is not None:
        # The product supplies a fixed starting set. Reveals can only promote already eligible tools.
        reasons = {name: "revealed" for name in eligible.intersection(revealed_ids)}
        reasons.update(dict.fromkeys(eligible.intersection(requested_ids), "requested"))
        reasons.update(dict.fromkeys(eligible.intersection(signals.workflow_direct), "resident"))
        return _portable_selection(catalog, set(reasons), reasons, registered_intent_packs())
    # A new text-only greeting needs no file or delegation schemas. Discovery and
    # active product packs below still expose tools if this workspace requires them.
    greeting = signals.opening_greeting and "capability_search" in eligible and agent_name == "build"
    reasons = resident_reasons(catalog.tools, agent_name=agent_name, editor_id=editor_id, greeting=greeting)
    direct = set(reasons)

    # A persisted reveal is the lowest-priority materialization source. Do it
    # before intent/state routing so current product state cannot be demoted
    # to a trim-eligible historical reveal.
    for tool_id in revealed_ids:
        if tool_id in eligible and tool_id not in direct:
            direct.add(tool_id)
            reasons[tool_id] = "revealed"

    table = registered_intent_packs()
    for pack_name in route_explicit_intent_packs(signals, table):
        for tool_id in table.members(pack_name):
            entry = catalog.entries.get(tool_id)
            if not _pack_member_allowed(entry):
                continue
            direct.add(tool_id)
            if reasons.get(tool_id) not in {"resident", "model_editor"}:
                reasons[tool_id] = f"intent:{pack_name}"

    # Product state is applied after text intent so recovery always wins when
    # both routes select the same tool. The budgeter treats these definitions
    # as required and never silently trims an in-progress workflow's controls.
    for pack_name in route_product_state_packs(signals, table):
        for tool_id in table.members(pack_name):
            entry = catalog.entries.get(tool_id)
            if not _pack_member_allowed(entry):
                continue
            direct.add(tool_id)
            if reasons.get(tool_id) not in {"resident", "model_editor"}:
                reasons[tool_id] = f"product:{pack_name}"

    # A discovery request from the immediately preceding step takes priority
    # over speculative intent packs. It is still intersected with the current
    # eligible catalogue and constrained by the provider's hard wire budget.
    # It also replaces a product-state reason: a pack's non-lead controls only
    # fill the soft target, so keeping that reason trimmed the very tool the
    # model had just been told it could load.
    requested = tuple(requested_ids)
    for tool_id in tuple(requested):
        # A tool with companions (browser_action) refuses every call unless they
        # are in the same request, so asking for it asks for them (as turn
        # reuse does below).
        needed = catalog.companions(tool_id)
        if needed and needed <= eligible:
            requested += tuple(sorted(needed - set(requested)))
    for tool_id in requested:
        if tool_id in eligible:
            direct.add(tool_id)
            if reasons.get(tool_id) not in {"resident", "model_editor"}:
                reasons[tool_id] = "requested"

    # A research turn often switches between search, reading and report
    # assembly. Keep previously used definitions in spare budget so switching
    # steps does not keep rewriting the provider's cache prefix. Current
    # permission, product state, intent and discovery take precedence.
    reusable_ids = _TURN_RESEARCH_TOOLS.intersection(used_tool_ids)
    for tool_id in tuple(reusable_ids):
        if (needed := catalog.companions(tool_id)) <= eligible:
            reusable_ids |= needed
    for tool_id in reusable_ids:
        entry = catalog.entries.get(tool_id)
        if entry and entry.source == "builtin" and entry.plane == "platform" and tool_id not in direct:
            direct.add(tool_id)
            reasons[tool_id] = "turn_reuse"

    # Only trusted workflow state can require a tool already allowed for this step.
    for tool_id in signals.required_tool_ids & eligible:
        entry = catalog.entries[tool_id]
        if entry.source == "builtin" and entry.plane == "platform":
            direct.add(tool_id)
            reasons[tool_id] = "required"

    # B4: the tool packs' most-used deferred built-ins ride along. The budgeter keeps them only while the
    # resident definitions, the A3 listing and they fit resident_hard_chars,
    # and never in place of another selection. Only an agent that could fetch
    # them through discovery anyway gets them.
    if not greeting and "capability_search" in direct:
        for position, tool_id in enumerate(registered_resident_candidates(), start=1):
            entry = catalog.entries.get(tool_id)
            if entry and entry.source == "builtin" and entry.plane == "platform" and tool_id not in direct:
                direct.add(tool_id)
                reasons[tool_id] = f"promoted:{position}"

    return _portable_selection(catalog, direct, reasons, table)


def _portable_selection(catalog, direct, reasons, table):
    eligible = set(catalog.entries)
    direct_ids = tuple(sorted(direct))
    deferred_ids = tuple(sorted(eligible - direct))
    # A resident search definition with no deferred frontier is harmless, but
    # must not advertise a discoverable catalogue that does not exist.
    discovery_ids = deferred_ids if "capability_search" in direct else ()
    return ExposurePlan(
        direct_ids=direct_ids,
        deferred_ids=deferred_ids,
        discovery_ids=discovery_ids,
        reasons={tool_id: reasons[tool_id] for tool_id in direct_ids},
        strategy="portable",
        schema_chars=sum(catalog.entries[tool_id].schema_chars for tool_id in direct_ids),
        pack_table=table,
    )


def provider_tools_for_plan(
    catalog: EligibleCatalog,
    plan: ExposurePlan,
    *,
    native: bool = False,
) -> dict[str, ToolInfo]:
    """Return the provider-name mapping for one immutable exposure plan."""
    ids = (*plan.direct_ids, *plan.deferred_ids) if native else plan.direct_ids
    return {
        catalog.entries[tool_id].provider_name: catalog.tools[tool_id]
        for tool_id in ids
        if tool_id in catalog.entries
    }


def step_executable_ids(plan: ExposurePlan) -> frozenset[str]:
    """Only direct definitions execute before a verified native reveal."""
    return frozenset(plan.direct_ids)
