"""Prompt fragments derived from the same exposure plan as provider tools."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable, Mapping

from agent.tools.exposure import (
    AGENT_RESIDENT_IDS,
    _infer_identity,
    build_eligible_catalog,
    portable_plan,
    preferred_editor_id,
)
from agent.tools.exposure_budget import apply_exposure_budget
from core import config as core_config
from core.config import agent_tuning_enabled
from core.log import create_logger

if TYPE_CHECKING:
    from permission.permission import CataloguePermissions

log = create_logger("agent.prompt_visibility")


_TOOL_POLICY = (
    "The tool definitions supplied with this request determine which tools are directly callable. "
    "Treat instructions about tools as conditional on those definitions. "
    "Do not call or simulate unavailable tools.",
    "For recurring reminders and monitoring, use the scheduling tool when available. "
    "Do not implement scheduling with crontab or systemd.",
    "Use the available web tools for current facts or supplied URLs instead of a custom scraper.",
    "Use desktop controls only for UI outside a semantically controllable web page.",
    "For browser interactions, prefer the combined browser action tool when its shell and image tools "
    "are also available: it returns page state and a screenshot together. "
    "Group known dependent actions and inspect once before deciding the next action.",
    "Use the task-list tool when available for genuinely complex multi-step work.",
)


# --- A3: tool names visible, schemas deferred (switch ``tool_name_listing``)
# docs/KERNEL_DSH_COMPARISON_20261128.md section 21 "关于 A3". In portable
# mode the eligible platform built-ins that are deferred by default are
# listed by name with a one-line purpose; their schemas stay deferred and
# are fetched with capability_search. The rules of
# 4bb0d546:docs/TOOL_SCHEMA_DEFERRED_LOADING_PLAN.md still hold:
# - the input is the static whitelist after permission filtering, so denied
#   tools never appear and per-step narrowing never changes the text;
# - only platform-plane built-ins are listed; sandbox MCP tools and the
#   knowledge loaders (whose text can carry sandbox Skill names) never are;
# - the listing's characters count against the resident budget, with the
#   resident definitions of the same static whitelist (fit_listing): the full
#   listing only while both stay within ``resident_hard_chars`` (24K); else
#   names only, while both stay within ``active_hard_chars`` (32K, the visible
#   gate that actually refuses requests). Production has memory on, whose six
#   definitions already put the resident set near 25K, above the 24K line the
#   budgeter only warns about; names-only (~0.7K) keeps A3 useful there
#   without ever crossing the 32K gate. Otherwise the listing is left out.

#: Appended to the error for a call to a tool whose schema is not
#: materialized. Generic on purpose: the same words for a hidden, a denied
#: and an unknown name, so it never confirms that a tool exists, and nothing
#: is fetched on the model's behalf (deferred-loading plan 2.3 and 2.4).
UNMATERIALIZED_TOOL_HINT = (
    "To use a tool that is not listed, request it by exact name with capability_search; "
    "if it is available to you, its definition is supplied on the next step."
)

_LISTING_HEADER = (
    "Built-in tools you can load by name (name: purpose). A tool below may have no definition in "
    "this request: request it by exact name with capability_search, then call it on the next step, "
    "once its definition is supplied. Never call a tool whose definition is not supplied."
)

#: Logical slots portable_plan always materializes when eligible
#: (agent/tool_exposure.py). A test keeps this in step with the planner.
_ALWAYS_DIRECT_IDS = frozenset({
    "capability_search", "skill_search", "memory_prepare", "memory_search",
    "memory_read_sources", "memory_read_more", "current_task_state",
})
#: Never listed: the discovery tool itself, and the Skill loaders, whose
#: descriptions can carry sandbox Skill names.
_NEVER_LISTED_IDS = frozenset({"capability_search", "skill", "skill_search"})

LISTING_HINT_CHARS = 120
#: Above this the listing falls back to names only (deterministic, so the
#: text stays stable). Today's build listing is far below it.
LISTING_MAX_CHARS = 6_000

#: Set once a listing has been left out for the budget, so the warning is
#: logged once per process rather than on every step.
_omission_logged = False

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SENTENCE_END = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\betc)(?<!\bvs)[.!?](?=\s|$)|[。！？]")


def _one_line(tool) -> str:
    """First sentence of the tool's hint or description, at most LISTING_HINT_CHARS."""
    raw = str(getattr(tool, "discovery_hint", "") or getattr(tool, "description", "") or "").strip()
    first_line = raw.splitlines()[0] if raw else ""
    text = " ".join(_CONTROL.sub(" ", first_line).split())
    end = _SENTENCE_END.search(text)
    if end:
        text = text[:end.end()]
    if len(text) <= LISTING_HINT_CHARS:
        return text
    for separator in (": ", "; ", " — "):
        head = text.split(separator, 1)[0]
        if 24 <= len(head) <= LISTING_HINT_CHARS:
            return head
    cut = text.rfind(" ", 0, LISTING_HINT_CHARS - 1)
    return text[:cut if cut > 0 else LISTING_HINT_CHARS - 1].rstrip(",;: ") + "…"


def _direct_ids(agent_name: str, editor_id: str | None) -> frozenset[str]:
    """Ids portable_plan always materializes for ``agent_name``: its residents, the slots, the editor."""
    direct = AGENT_RESIDENT_IDS.get(agent_name, frozenset()) | _ALWAYS_DIRECT_IDS
    return direct | {editor_id} if editor_id else direct


def deferred_builtin_listing(
    tools: Mapping[str, object],
    *,
    agent_name: str,
    editor_id: str | None,
) -> tuple[tuple[str, str], ...]:
    """(name, one-line purpose) for each eligible platform built-in deferred by default.

    ``tools`` must be the agent's static whitelist after permission
    filtering (never one step's narrowed set). Resident tools, the model's
    editor and the always-direct discovery slots are already visible and are
    left out. Nothing is listed when capability_search is not eligible: the
    names would then point at tools the model cannot fetch.
    """
    if "capability_search" not in tools:
        return ()
    direct = _direct_ids(agent_name, editor_id)
    rows = []
    for name, tool in tools.items():
        canonical, provider_name, source, plane = _infer_identity(name, tool)
        if source != "builtin" or plane != "platform":
            continue
        if canonical in direct or canonical in _NEVER_LISTED_IDS:
            continue
        rows.append((provider_name, _one_line(tool)))
    return tuple(sorted(rows))


def resident_definition_chars(
    tools: Mapping[str, object],
    *,
    agent_name: str,
    editor_id: str | None,
) -> int:
    """``resident_chars`` of the exposure budgeter for the resident definitions in ``tools``.

    ``tools`` is the static whitelist the listing is built from, so the
    result, and the listing chosen with it, does not change with one step's
    narrowing. Only the definitions portable_plan always materializes are
    serialized, measured exactly as the budgeter measures them.
    """
    direct = _direct_ids(agent_name, editor_id)
    resident = {name: tool for name, tool in tools.items() if _infer_identity(name, tool)[0] in direct}
    if not resident:
        return 0
    catalog = build_eligible_catalog(resident)
    plan = portable_plan(catalog, agent_name=agent_name, editor_id=editor_id)
    return apply_exposure_budget(catalog, plan).resident_chars


def _names_only(rows: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    return tuple((name, "") for name, _hint in rows)


def fit_listing(
    listing: Iterable[tuple[str, str]],
    *,
    resident_chars: int,
    hard_chars: int,
    names_hard_chars: int | None = None,
) -> tuple[tuple[str, str], ...]:
    """The full listing, names only, or ().

    Full while resident + listing <= ``hard_chars``; names only while
    resident + names <= ``names_hard_chars`` (defaults to ``hard_chars``).
    A resident set already above ``hard_chars`` is the budgeter's to report
    (``resident_hard`` warning); the full listing never adds to it.
    """
    rows = tuple(listing)
    if rows and resident_chars + rendered_listing_chars(rows) <= hard_chars:
        return rows
    names = _names_only(rows)
    limit = hard_chars if names_hard_chars is None else names_hard_chars
    if names and resident_chars + rendered_listing_chars(names) <= limit:
        return names
    return ()


def tool_name_listing(
    tools: Mapping[str, object],
    *,
    agent_name: str,
    model_id: str,
    workspace_id: str | None = None,
    exposure_config=None,
    prompt_chars: int = 0,
) -> tuple[tuple[str, str], ...]:
    """The A3 listing for ``tools`` fitted to the resident budget; () when ``tool_name_listing`` is off.

    Rows with an empty purpose are the names-only form. When even the names
    do not fit beside the resident definitions, nothing is listed and a
    warning with the measured sizes is logged once per process.
    ``exposure_config`` is the ``ToolExposureConfig`` the step is budgeted
    with (default: the loaded config's). ``prompt_chars`` is the other
    resident prompt text measured with the definitions (the A4 catalogue,
    ``rendered_prompt_chars``).
    """
    global _omission_logged
    if not agent_tuning_enabled("tool_name_listing", workspace_id):
        return ()
    editor_id = preferred_editor_id(model_id, tools)
    rows = deferred_builtin_listing(tools, agent_name=agent_name, editor_id=editor_id)
    if not rows:
        return ()
    resident_chars = (resident_definition_chars(tools, agent_name=agent_name, editor_id=editor_id)
                      + max(0, prompt_chars))
    exposure = exposure_config or core_config.get_config().tool_exposure
    hard_chars = exposure.resident_hard_chars
    names_hard_chars = max(hard_chars, exposure.active_hard_chars)
    fitted = fit_listing(rows, resident_chars=resident_chars, hard_chars=hard_chars,
                         names_hard_chars=names_hard_chars)
    if not fitted and not _omission_logged:
        _omission_logged = True
        log.warning(
            "tool_name_listing omitted: resident definitions %d + names-only listing %d > "
            "active_hard_chars %d (agent=%s); logged once per process",
            resident_chars, rendered_listing_chars(_names_only(rows)), names_hard_chars, agent_name,
        )
    return fitted


def render_tool_listing(listing: Iterable[tuple[str, str]]) -> list[str]:
    """Lines of the listing block; empty when there is nothing to list."""
    rows = tuple(listing)
    if not rows:
        return []
    lines = [_LISTING_HEADER, *(f"- {name}: {hint}" if hint else f"- {name}" for name, hint in rows)]
    if len("\n".join(lines)) > LISTING_MAX_CHARS:
        lines = [_LISTING_HEADER, *(f"- {name}" for name, _hint in rows)]
    return lines


def rendered_listing_chars(listing: Iterable[tuple[str, str]]) -> int:
    """Characters the listing adds to the visibility fragment: its lines and one separator."""
    lines = render_tool_listing(listing)
    return len("\n".join(lines)) + 1 if lines else 0


# --- A3 in a narrowed step -------------------------------------------------
# The listing comes from the static whitelist, but guided production, the
# review repair and task recovery narrow a step's tools, and with them its
# discovery frontier (the catalogue capability_search reveals from). Listed
# names outside it come back "Not available to you"; in repair and recovery
# only ``question`` is callable, so nothing can be fetched at all. A step
# therefore lists only the names it can fetch (or already calls), and none
# when capability_search is not callable. Ordinary steps fetch or call every
# eligible built-in, so their listing is the static one and stays byte-stable.

def fetchable_names(catalog, discovery_ids: Iterable[str]) -> frozenset[str]:
    """Provider names of the step's discovery frontier (canonical ids in ``catalog``)."""
    entries = getattr(catalog, "entries", {}) or {}
    return frozenset(entries[tool_id].provider_name for tool_id in discovery_ids if tool_id in entries)


def step_tool_listing(
    listing: Iterable[tuple[str, str]],
    *,
    step_tool_names: Iterable[str],
    fetchable: Iterable[str],
) -> tuple[tuple[str, str], ...]:
    """The rows of ``listing`` this step can fetch or already calls; () when capability_search is not callable."""
    visible = frozenset(step_tool_names)
    if "capability_search" not in visible:
        return ()
    usable = visible | frozenset(fetchable)
    return tuple(row for row in listing if row[0] in usable)


# --- A4: a tool's resident prompt text (the built-in Skill catalogue) -------
# In portable mode a tool may add prompt text beside the listing through
# ``ToolInfo.resident_prompt`` (the Skill tool's catalogue). It used to be part
# of the resident ``skill`` definition, which shares the 32,000-char definition
# gate with every tool of the step: with a browser workflow and a video job
# active it left about 1,500 characters, too few to fetch computer,
# desktop_publish, image_gen or cron. As prompt text it counts toward the
# resident budget with the listing (``resident_prompt_chars``) and leaves the
# gate to definitions. Read from the static whitelist, so it is stable.

async def resident_prompt_texts(
    tools: Mapping[str, object],
    *,
    ruleset: CataloguePermissions,
    workspace_id: str | None,
) -> tuple[tuple[str, str], ...]:
    """(provider name, text) for each of ``tools`` with resident prompt text, by name.

    A tool whose hook fails adds nothing (the prompt is still built) and is
    logged; the hook is the tool's own and never imported here.
    """
    texts = []
    for name, tool in tools.items():
        hook = getattr(tool, "resident_prompt", None)
        if hook is None:
            continue
        provider_name = _infer_identity(name, tool)[1]
        try:
            text = await hook(ruleset, workspace_id)
        except Exception as exc:
            log.warning("resident prompt text skipped tool=%s error_type=%s", provider_name, type(exc).__name__)
            continue
        if text:
            texts.append((provider_name, str(text)))
    return tuple(sorted(texts))


def rendered_prompt_chars(prompts: Iterable[tuple[str, str]]) -> int:
    """Characters the resident prompt texts add to the visibility fragment, separators included."""
    return sum(len(text) + 1 for _name, text in prompts)


@dataclass(frozen=True, slots=True)
class StepToolPrompt:
    """Static definitions and the directory text charged to the step's prompt budget."""

    tools: Mapping[str, object]
    listing: tuple[tuple[str, str], ...]
    resident: tuple[tuple[str, str], ...]
    chars: int

    @classmethod
    async def prepare(cls, tools, *, portable, permissions, workspace_id, agent_name, model_id, config):
        resident = (await resident_prompt_texts(tools, ruleset=permissions, workspace_id=workspace_id)
                    if portable else ())
        chars = rendered_prompt_chars(resident)
        listing = tool_name_listing(tools, agent_name=agent_name, model_id=model_id, workspace_id=workspace_id,
                                    exposure_config=config, prompt_chars=chars)
        return cls(tools, listing, resident, chars + rendered_listing_chars(listing) if portable else 0)


def build_tool_visibility_fragment(
    visible_tool_names: Iterable[str] = (),
    *,
    strategy: str,
    deferred_count: int = 0,
    listing: Iterable[tuple[str, str]] = (),
    stable: bool = False,
    resident_prompts: Iterable[tuple[str, str]] = (),
) -> str:
    """Describe tool access using the provider payload as the portable frontier.

    Portable search can list deferred tools by name. Native search and portable
    search both carry the static permission-filtered resident prompts.
    ``stable`` (see ``stable_tool_visibility``) says that
    ``visible_tool_names`` is the session's static set, which one step may
    narrow.
    """
    if strategy == "native_openai":
        return "\n".join(["<tool_visibility>", *_TOOL_POLICY,
            "Use the provider's native tool search to discover deferred capabilities. "
            "Only call tools whose definitions have been supplied or returned by that search.",
            *(text for _name, text in resident_prompts), "</tool_visibility>"])

    visible = frozenset(visible_tool_names)
    if not visible:
        return (
            "<tool_visibility>\n"
            "No tools are materialized for this request. Answer in text only. "
            "Any generic instruction elsewhere that names a tool is conditional and does not apply.\n"
            "</tool_visibility>"
        )

    if strategy == "portable":
        # Reprinting the active schema names here rewrote the system message
        # every time the portable planner added or removed an optional tool.
        lines = ["<tool_visibility>", *_TOOL_POLICY]
    elif stable:
        lines = [
            "<tool_visibility>",
            "Tools you can be given in this session: " + ", ".join(sorted(visible)) + ". "
            + STABLE_NARROWING_SENTENCE,
            "Any generic instruction elsewhere that names a tool outside this list is conditional; "
            "do not call or simulate an unavailable tool.",
        ]
    else:
        lines = [
            "<tool_visibility>",
            "The only tools directly callable in this request are: " + ", ".join(sorted(visible)) + ".",
            "Any generic instruction elsewhere that names a tool outside this list is conditional; "
            "do not call or simulate an unavailable tool.",
        ]
    if deferred_count and "capability_search" in visible:
        lines.append(
            "Other eligible capabilities may exist. Use capability_search with one concise task "
            "phrase or exact names; returned typed schemas become callable on the next step."
        )
    if strategy == "portable":
        # The listing is a stable directory of names, not this step's
        # frontier: it does not depend on ``visible`` or ``deferred_count``.
        return "\n".join([*lines, *render_tool_listing(listing), *(text for _name, text in resident_prompts),
                          "</tool_visibility>"])
    if "cron" in visible:
        lines.append("For recurring reminders or monitoring, call cron; do not write crontab/systemd code.")
    if {"web_search", "web_fetch"} & visible:
        lines.append("Use the visible web tools for current facts or supplied URLs instead of a custom scraper.")
    if "computer" in visible:
        lines.append("Use computer only for desktop UI outside a semantically controllable web page.")
    if {"browser_action", "bash", "view_image"} <= visible:
        lines.append("For browser interactions, prefer browser_action: it returns page state and a screenshot "
                     "together. Group known dependent actions; inspect once before deciding the next action.")
    if "todo_write" in visible:
        lines.append("Use todo_write for genuinely complex multi-step work, not trivial answers.")
    lines.append("</tool_visibility>")
    return "\n".join(lines)


# Use the session's static, permission-filtered tool set for the system prompt.
# Step-local changes (review, recovery, or report-only mode) travel with the
# trailing platform context so they do not rewrite the shared system prefix.

#: In the stable fragment of the eager strategies, after the static names.
STABLE_NARROWING_SENTENCE = (
    "A step may offer fewer; the platform context then names the tools callable in it."
)
STEP_NO_TOOLS = (
    "No tools are callable in this step. Answer in text only; an instruction that names a tool does not "
    "apply now."
)
STEP_NO_FETCH = (
    "No other tool can be fetched in this step: use only the tools whose definitions are supplied."
)
STEP_ONLY_TOOLS = "In this step only these tools are callable: "
#: A3 under B6: the static listing stays in the system prompt; a narrowed
#: step names what of it can be fetched.
STEP_LISTED_FETCHABLE = "Of the built-in tools listed in the system prompt, this step can fetch only: "
STEP_LISTED_NONE = "None of the built-in tools listed in the system prompt can be fetched in this step."


def static_tool_names(tools: Mapping[str, object], synthetic: Iterable[str] = ()) -> frozenset[str]:
    """Provider names of the static ``tools`` (lookup name -> ToolInfo) and the turn's synthetic tools."""
    return frozenset(_infer_identity(name, tool)[1] for name, tool in tools.items()) | frozenset(synthetic)


def static_deferred_count(tools: Mapping[str, object], *, agent_name: str, model_id: str) -> int:
    """How many of the static ``tools`` portable_plan defers by default (resident, slots and editor are not)."""
    direct = _direct_ids(agent_name, preferred_editor_id(model_id, tools))
    return sum(1 for name, tool in tools.items() if _infer_identity(name, tool)[0] not in direct)


def step_visibility_note(
    static_names: Iterable[str],
    step_names: Iterable[str],
    *,
    strategy: str,
    static_deferred_count: int,
    deferred_count: int,
) -> str:
    """The platform-context line for what this step changes about the static fragment; "" for nothing."""
    static, visible = frozenset(static_names), frozenset(step_names)
    if not visible:
        return STEP_NO_TOOLS if static else ""
    if strategy == "portable":
        fetch_in_static = bool(static_deferred_count) and "capability_search" in static
        fetch_now = bool(deferred_count) and "capability_search" in visible
        return STEP_NO_FETCH if fetch_in_static and not fetch_now else ""
    return STEP_ONLY_TOOLS + ", ".join(sorted(visible)) + "." if visible != static else ""


def step_listing_note(
    listing: Iterable[tuple[str, str]],
    step_names: Iterable[str],
    *,
    fetchable: Iterable[str],
) -> str:
    """The platform-context line for the listed names a narrowed step cannot fetch; "" when it can fetch them all.

    Nothing when capability_search is not callable either: ``step_visibility_note``
    then says that nothing can be fetched.
    """
    rows = tuple(listing)
    visible = frozenset(step_names)
    narrowed = step_tool_listing(rows, step_tool_names=visible, fetchable=fetchable)
    if not rows or "capability_search" not in visible or narrowed == rows:
        return ""
    names = [name for name, _hint in narrowed if name not in visible]
    return STEP_LISTED_FETCHABLE + ", ".join(names) + "." if names else STEP_LISTED_NONE


def stable_tool_visibility(
    static_tools: Mapping[str, object],
    step_tool_names: Iterable[str],
    *,
    strategy: str,
    deferred_count: int,
    agent_name: str,
    model_id: str,
    synthetic_names: Iterable[str] = (),
    listing: Iterable[tuple[str, str]] = (),
    resident_prompts: Iterable[tuple[str, str]] = (),
    fetchable: Iterable[str] = (),
) -> tuple[str, str]:
    """Build the shared system fragment and this step's platform-context lines.

    ``static_tools`` is the loop's ``prompt_tools`` (never one step's
    narrowing); ``step_tool_names``, ``deferred_count`` and ``fetchable``
    (``fetchable_names``) are this step's provider tools, deferred frontier
    and discovery frontier. The fragment depends on the static set only
    (with the static listing and resident prompt texts); the lines, ""
    when the step offers what the fragment says, are the step's narrowing.
    """
    static = static_tool_names(static_tools, synthetic_names)
    step_names = frozenset(step_tool_names)
    static_deferred = (static_deferred_count(static_tools, agent_name=agent_name, model_id=model_id)
                       if strategy == "portable" else 0)
    fragment = build_tool_visibility_fragment(static, strategy=strategy, deferred_count=static_deferred,
                                              listing=listing, stable=True, resident_prompts=resident_prompts)
    notes = [step_visibility_note(static, step_names, strategy=strategy,
                                  static_deferred_count=static_deferred, deferred_count=deferred_count)]
    if strategy == "portable":
        notes.append(step_listing_note(listing, step_names, fetchable=fetchable))
    return fragment, " ".join(note for note in notes if note)
