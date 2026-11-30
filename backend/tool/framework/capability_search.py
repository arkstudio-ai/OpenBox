"""Bounded local discovery for eligible but non-materialized tools."""
from __future__ import annotations

import inspect
import re
from itertools import combinations

from pydantic import BaseModel, Field, field_validator

from agent.tools.exposure import EligibleCatalog, RevealBudgetExceeded
from tool.framework.tool import ToolContext, ToolResult, define_tool


MAX_SEARCH_CALLS_PER_STEP = 2
MAX_REVEALS_PER_STEP = 5
MAX_RESULT_CHARS_PER_STEP = 2000

_WORDS = re.compile(r"[\w.-]+", re.UNICODE)


class CapabilitySearchArgs(BaseModel):
    query: str = Field(
        default="",
        max_length=500,
        description="Short description of the capability needed. Use exact names when known.",
    )
    names: list[str] = Field(
        default_factory=list,
        max_length=5,
        description="Optional exact canonical IDs or tool names to reveal together.",
    )

    @field_validator("names")
    @classmethod
    def _bounded_names(cls, value: list[str]) -> list[str]:
        cleaned = []
        for name in value:
            candidate = str(name).strip()
            if not candidate or len(candidate) > 128:
                continue
            if candidate not in cleaned:
                cleaned.append(candidate)
        return cleaned[:5]


def _rank(
    catalogue: EligibleCatalog,
    query: str,
    names: list[str],
    allowed_ids: frozenset[str] | None = None,
) -> list[str]:
    entries = catalogue.entries
    allowed = set(entries) if allowed_ids is None else set(allowed_ids) & set(entries)
    if names:
        by_provider = {
            entry.provider_name: tool_id
            for tool_id, entry in entries.items()
            if tool_id in allowed
        }
        exact = []
        for name in names:
            tool_id = name if name in allowed else by_provider.get(name)
            if tool_id and tool_id not in exact:
                exact.append(tool_id)
        return exact

    terms = [token.lower() for token in _WORDS.findall(query) if len(token) > 1]
    if not terms:
        return []
    ranked: list[tuple[int, str]] = []
    for tool_id, entry in entries.items():
        if tool_id not in allowed:
            continue
        haystack = " ".join((
            tool_id,
            entry.provider_name,
            entry.discovery_hint,
            " ".join(entry.parameter_names),
            entry.pack or "",
        )).lower()
        score = 0
        for term in terms:
            if term == tool_id.lower() or term == entry.provider_name.lower():
                score += 20
            elif tool_id.lower().startswith(term) or entry.provider_name.lower().startswith(term):
                score += 8
            elif term in haystack:
                score += 2
        if score:
            ranked.append((score, tool_id))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    return [tool_id for _score, tool_id in ranked]


# --- B4: fetch several tools by exact name (agent_tuning.batch_tool_fetch) ---
# Once names are visible (the A3 listing), the model names every tool it will
# need in one call and each name is answered in one line, instead of five-line
# search blocks that crowd the result budget. The rules of
# 4bb0d546:docs/TOOL_SCHEMA_DEFERRED_LOADING_PLAN.md 2.3, 2.4 and 4.6 still hold: only
# the step's discovery frontier is revealed; nothing becomes callable in this
# response; a name that is unknown, denied or outside the frontier gets the
# same words, so the answer never confirms that a hidden tool exists; the
# per-step reveal and result limits are unchanged.

#: Description of the logical discovery slot while the switch is on.
BATCH_FETCH_DESCRIPTION = (
    "Fetch OpenBox capabilities whose definitions are not supplied yet. When you know the names "
    "(for example from the built-in tool list), pass the tools the task will need in names, up to 5 "
    "in one call; each name is answered in one line and fetched definitions are supplied on the next "
    "step. Otherwise describe the capability in query."
)
_BATCH_HINT_CHARS = 100


def batch_fetch_enabled(workspace_id: str | None) -> bool:
    from core.config import agent_tuning_enabled

    return agent_tuning_enabled("batch_tool_fetch", workspace_id or None)


def _clip_hint(text: str) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= _BATCH_HINT_CHARS else text[:_BATCH_HINT_CHARS - 1].rstrip() + "…"


def _already_callable(catalogue: EligibleCatalog, ctx: ToolContext, name: str) -> str | None:
    """The provider name of a requested tool this step can already call, else None."""
    available = ctx.available_tools or frozenset()
    entry = catalogue.entries.get(name)
    if entry is None:
        entry = next((item for item in catalogue.entries.values() if item.provider_name == name), None)
    if entry is not None and entry.id in available:
        return entry.provider_name
    return None


async def _commit_largest_fit(commit, selected: list[str], catalogue: EligibleCatalog):
    """Reveal the largest set of the requested tools the next step can hold.

    The commit callback checks that the whole set fits the next step's
    definition budget before it records anything, so a refused attempt has
    no effect. Sets are tried from the largest down, and within one size in
    the order asked (at most 31 attempts for the five names a call carries),
    so a first name too large for the budget no longer blocks the names after
    it. Only a budget refusal is retried: a stale catalogue or a changed
    schema propagates at once. Re-raises the refusal when not even one fits.
    """
    refusal: RevealBudgetExceeded | None = None
    for size in range(len(selected), 0, -1):
        for chosen in combinations(selected, size):
            try:
                outcome = commit(
                    chosen,
                    catalogue.generation,
                    {tool_id: catalogue.entries[tool_id].schema_digest for tool_id in chosen},
                )
                if inspect.isawaitable(outcome):
                    await outcome
            except RevealBudgetExceeded as exc:
                refusal = exc
                continue
            return list(chosen)
    if refusal is not None:
        raise refusal
    return []


async def _execute_batch_fetch(
    args: CapabilitySearchArgs,
    ctx: ToolContext,
    catalogue: EligibleCatalog,
    remaining_ids: int,
    remaining_chars: int,
) -> ToolResult:
    callable_now: list[str] = []
    earlier: list[str] = []
    unavailable: list[str] = []
    candidates: list[str] = []
    for name in args.names:
        # Exact canonical id or provider name, inside the discovery frontier only.
        match = _rank(catalogue, "", [name], ctx._capability_discovery_ids)
        tool_id = match[0] if match else None
        if tool_id is None:
            provider_name = _already_callable(catalogue, ctx, name)
            if provider_name is not None:
                callable_now.append(provider_name)
            else:
                unavailable.append(name)
        elif tool_id in ctx._capability_revealed_ids:
            earlier.append(catalogue.entries[tool_id].provider_name)
        elif tool_id not in candidates:
            candidates.append(tool_id)
    over_limit = candidates[remaining_ids:]
    candidates = candidates[:remaining_ids]

    fetched: list[str] = []
    if candidates:
        commit = ctx._commit_tool_reveal
        if commit is None:
            return ToolResult(
                title="Capability reveal unavailable",
                output="Matches were found, but reveal state could not be committed safely.",
                metadata={"blocked": True},
            )
        fetched = await _commit_largest_fit(commit, candidates, catalogue)
    did_not_fit = [catalogue.entries[tool_id].provider_name for tool_id in candidates if tool_id not in fetched]
    over_limit_names = [catalogue.entries[tool_id].provider_name for tool_id in over_limit]

    lines: list[str] = []
    if fetched:
        lines.append("Fetched; definitions are supplied on the next step:")
        lines.extend(
            f"- {catalogue.entries[tool_id].provider_name}: {_clip_hint(catalogue.entries[tool_id].discovery_hint)}"
            for tool_id in fetched
        )
    if earlier:
        lines.append("Already fetched in this step: " + ", ".join(earlier))
    if callable_now:
        lines.append("Already callable now: " + ", ".join(callable_now))
    if did_not_fit:
        lines.append("Not fetched, the next step's definition budget is full: " + ", ".join(did_not_fit)
                     + ". Finish with the fetched tools first.")
    if over_limit_names:
        lines.append("Not fetched, this step's fetch limit is reached: " + ", ".join(over_limit_names))
    if unavailable:
        # Counted, not echoed: the same words for an unknown, a denied and a
        # hidden name (deferred-loading plan 2.4).
        lines.append(f"Not available to you: {len(unavailable)} of the requested names. "
                     "Do not call them; continue with the tools above.")
    output = "\n".join(lines) or "No eligible capabilities matched these names."
    output = output[:max(100, remaining_chars)]
    ctx._capability_revealed_ids.update(fetched)
    ctx._capability_result_chars += len(output)
    return ToolResult(
        title=f"Fetched {len(fetched)} capabilities" if fetched else "No capabilities fetched",
        output=output,
        # IDs deliberately do not travel through ordinary metadata; the
        # private reveal callback is the sole state transition.
        metadata={"count": len(fetched)},
    )


async def execute_capability_search(
    args: CapabilitySearchArgs,
    ctx: ToolContext,
) -> ToolResult:
    catalogue = ctx._capability_catalog
    if not isinstance(catalogue, EligibleCatalog):
        return ToolResult(
            title="Capability discovery unavailable",
            output="The local capability catalogue is unavailable for this step.",
            metadata={"blocked": True},
        )
    max_search_calls = max(1, int(ctx._capability_max_search_calls))
    max_reveals = max(1, int(ctx._capability_max_reveals))
    max_result_chars = max(100, int(ctx._capability_max_result_chars))
    if ctx._capability_search_calls >= max_search_calls:
        return ToolResult(
            title="Capability search limit reached",
            output="This step already used the capability search limit. Continue with the returned tools.",
            metadata={"blocked": True},
        )
    ctx._capability_search_calls += 1

    remaining_ids = max_reveals - len(ctx._capability_revealed_ids)
    remaining_chars = max_result_chars - ctx._capability_result_chars
    if remaining_ids <= 0 or remaining_chars <= 0:
        return ToolResult(
            title="Capability reveal limit reached",
            output="The bounded capability result budget for this step is exhausted.",
            metadata={"blocked": True},
        )

    if args.names and batch_fetch_enabled(ctx.workspace_id):
        return await _execute_batch_fetch(args, ctx, catalogue, remaining_ids, remaining_chars)

    ranked = _rank(
        catalogue,
        args.query,
        args.names,
        ctx._capability_discovery_ids,
    )
    selected: list[str] = []
    blocks: list[str] = []
    used_chars = 0
    for tool_id in ranked:
        if tool_id in ctx._capability_revealed_ids:
            continue
        entry = catalogue.entries[tool_id]
        block = (
            f"id: {entry.id}\n"
            f"name: {entry.provider_name}\n"
            f"when: {entry.discovery_hint}\n"
            f"parameters: {', '.join(entry.parameter_names) or '(none)'}\n"
            "status: typed schema will be available on the next step"
        )
        separator = 5 if blocks else 0
        if len(block) + separator + used_chars > remaining_chars:
            continue
        selected.append(tool_id)
        blocks.append(block)
        used_chars += len(block) + separator
        if len(selected) >= remaining_ids:
            break

    if not selected:
        return ToolResult(
            title="No matching capabilities",
            output="No eligible capabilities matched this query. Try an exact tool name or a narrower task phrase.",
            metadata={"count": 0},
        )

    commit = ctx._commit_tool_reveal
    if commit is None:
        return ToolResult(
            title="Capability reveal unavailable",
            output="Matches were found, but reveal state could not be committed safely.",
            metadata={"blocked": True},
        )
    outcome = commit(
        tuple(selected),
        catalogue.generation,
        {tool_id: catalogue.entries[tool_id].schema_digest for tool_id in selected},
    )
    if inspect.isawaitable(outcome):
        await outcome

    ctx._capability_revealed_ids.update(selected)
    ctx._capability_result_chars += used_chars
    return ToolResult(
        title=f"Found {len(selected)} capabilities",
        output="\n---\n".join(blocks),
        # IDs deliberately do not travel through ordinary metadata. The typed
        # private callback above is the sole state transition.
        metadata={"count": len(selected)},
    )


capability_search_tool = define_tool(
    "capability_search",
    description=(
        "Find eligible OpenBox capabilities whose full schemas are not visible yet. "
        "Search once with a concise task phrase or exact names; returned typed tools appear next step."
    ),
    parameters=CapabilitySearchArgs,
    execute=execute_capability_search,
    sandbox_required=False,
    parallel_safe=False,
    discovery_hint="Find a registered capability not currently shown.",
)
