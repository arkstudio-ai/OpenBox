"""Deciding which tools a step may call.

Three things happen here that used to be interleaved in the loop body: the
agent's declared toolset is looked up, tools the sandbox offers are merged in,
and anything the permission rules deny is removed *before the model sees the
schema*.

That last step is the point. Denying a tool at call time still lets the model
propose it, burn a turn and get refused; removing it from the schema means the
option never exists. Mirrors opencode's PermissionNext.disabled() feeding
resolveTools().
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Literal

from agent.tools.catalogue_sources import tool_catalog
from core.log import create_logger
from permission.permission import Rule, disabled_tools
from tool.framework.registry import get_tools_for_agent

log = create_logger("agent.tool_resolution")

CatalogueAvailability = Literal["available", "stale", "unavailable"]


@dataclass(frozen=True)
class ResolvedStepTools:
    """Resolved definitions plus the authority of the sandbox directory."""

    tools: dict
    catalogue_availability: CatalogueAvailability
    deferred: bool = False


class _CatalogueSnapshotSandbox:
    """Freeze all directory reads to one aggregate catalogue generation."""

    def __init__(self, sandbox, snapshot: dict):
        self._sandbox = sandbox
        self._snapshot = snapshot

    def __getattr__(self, name):
        return getattr(self._sandbox, name)

    async def list_skills(self) -> list[dict]:
        return deepcopy(self._snapshot.get("skills", []))

    async def list_mcp_tools(self) -> list[dict]:
        return deepcopy(self._snapshot.get("mcp_tools", []))

    async def list_mcp_resources(self) -> list[dict]:
        return deepcopy(self._snapshot.get("mcp_resources", []))


async def _catalogue_view(sandbox) -> tuple[object | None, CatalogueAvailability]:
    """Resolve one coherent sandbox view, retaining old-client compatibility."""
    if sandbox is None:
        return None, "available"
    get_state = getattr(sandbox, "get_catalogue_projection_state", None)
    if not callable(get_state):
        # A pre-projection client has no explicit outage signal. Materialize
        # all three legacy lists here so a swallowed error cannot masquerade as
        # an authoritative empty sandbox catalogue. The multi-request view is
        # necessarily stale/non-destructive because it has no atomic ETag.
        try:
            snapshot = {
                "skills": await sandbox.list_skills(),
                "mcp_tools": await sandbox.list_mcp_tools(),
                "mcp_resources": await sandbox.list_mcp_resources(),
            }
        except Exception as exc:
            log.debug(
                "Legacy sandbox catalogue unavailable error_type=%s",
                type(exc).__name__,
            )
            return None, "unavailable"
        if not all(isinstance(snapshot[key], list) for key in snapshot):
            return None, "unavailable"
        return _CatalogueSnapshotSandbox(sandbox, snapshot), "stale"
    try:
        state = await get_state()
    except Exception as exc:
        log.debug(
            "Sandbox catalogue status unavailable error_type=%s",
            type(exc).__name__,
        )
        return None, "unavailable"
    availability = getattr(state, "availability", "unavailable")
    snapshot = getattr(state, "snapshot", None)
    required_lists = ("skills", "mcp_tools", "mcp_resources")
    if (
        availability not in {"available", "stale"}
        or not isinstance(snapshot, dict)
        or not all(isinstance(snapshot.get(key), list) for key in required_lists)
    ):
        return None, "unavailable"
    return _CatalogueSnapshotSandbox(sandbox, snapshot), availability


def agent_ruleset(agent_def) -> list[Rule]:
    """Permission rules declared on the agent, as Rule objects.

    Entries that are not dicts are skipped rather than raising: an agent
    definition is user-editable config, and one malformed rule should not take
    the whole run down.
    """
    return [
        Rule(
            permission=r.get("permission", "*"),
            pattern=r.get("pattern", "*"),
            action=r.get("action", "ask"),
        )
        for r in (agent_def.permission or [])
        if isinstance(r, dict)
    ]


def strip_denied(tools: dict, config_rules: list, agent_def) -> dict:
    """Drop tools denied by config or agent rules. Pure; returns a new dict."""
    merged = list(config_rules) + agent_ruleset(agent_def)
    denied = set(disabled_tools(list(tools.keys()), merged))
    return {name: t for name, t in tools.items() if name not in denied}


async def merge_sandbox_tools(
    tools: dict,
    sandbox,
    ruleset: list | None = None,
    *,
    agent_id: str = "",
    catalogue_availability: CatalogueAvailability = "available",
) -> dict:
    """Add the MCP tools a sandbox exposes.

    Every failure here is downgraded to a debug log: a sandbox without MCP
    configured is the normal case, not an error, and a run with fewer tools is
    far better than a run that cannot start.
    """
    if not sandbox or catalogue_availability == "unavailable":
        return tools

    try:
        catalog = tool_catalog("mcp")
        if catalog is None:
            return tools
        mcp_tools = await catalog.discover(
            sandbox,
            ruleset,
            agent_id=agent_id,
        )
        meta_names = {"mcp_find_tool", "mcp_call_tool"}
        if meta_names <= mcp_tools.keys() and meta_names & tools.keys():
            # A partial meta pair is not useful and could route one half to an
            # unrelated platform tool. Preserve the platform namespace and
            # fail this MCP catalogue closed.
            log.error("MCP meta-tool namespace collides with an existing tool")
        else:
            for name, tool in mcp_tools.items():
                if name in tools:
                    log.error("MCP provider name collides with an existing tool: %s", name)
                    continue
                tools[name] = tool
        try:
            if await sandbox.list_mcp_resources():
                rt = catalog.resource_tool()
                if rt.id in tools:
                    log.error("MCP resource tool collides with an existing tool")
                else:
                    tools[rt.id] = rt
        except Exception as e:
            log.debug(
                "MCP resources not available error_type=%s",
                type(e).__name__,
            )
    except Exception as e:
        log.debug(
            "MCP tools not available error_type=%s",
            type(e).__name__,
        )

    return tools


async def attach_skill_listing(tools, sandbox, ruleset=None, **kwargs):
    """Compatibility entry for callers building just the Skill listing."""
    catalog = tool_catalog("skill")
    if catalog is None:
        return {name: tool for name, tool in tools.items() if name not in {"skill", "skill_search"}}
    return await catalog.listing(tools, sandbox, ruleset, **kwargs)


async def resolve_step_tools(
    agent_def,
    sandbox,
    config_rules: list,
    *,
    user_id: str | None = None,
    project_id: str | None = None,
    workdir: str | None = None,
    scope_key=None,
    include_discovery: bool = True,
    return_catalogue_state: bool = False,
    defer_remote: bool = False,
    compact_skills: bool = False,
    workspace_id: str | None = None,
) -> dict | ResolvedStepTools:
    """The full set of tools a step may call, schema included.

    ``workspace_id`` only selects agent_tuning switches; it is not part of the
    Skill scope and never changes which tools or Skills are permitted.
    """
    explicit_scope = (
        scope_key is not None
        or user_id is not None
        or project_id is not None
        or workdir is not None
    )
    skills = tool_catalog("skill")
    if explicit_scope and skills is not None:
        scope_key = skills.scope(scope_key, user_id, project_id, workdir)

    tools = get_tools_for_agent(agent_def.tools)
    if skills is None:
        tools = {name: tool for name, tool in tools.items() if name not in {"skill", "skill_search"}}
    # Registered tool packs withhold what they do not offer this step (agent/extensions.py).
    from agent.extensions import admit_pack_tools
    tools = admit_pack_tools(tools, user_id=user_id)
    if "capability_search" in tools:
        # B4 (agent_tuning.batch_tool_fetch): the discovery slot asks for every
        # needed tool by name in one call. Same schema and execution path.
        from tool.framework.capability_search import BATCH_FETCH_DESCRIPTION, batch_fetch_enabled

        if batch_fetch_enabled(workspace_id):
            tools["capability_search"] = replace(tools["capability_search"],
                                                 description=BATCH_FETCH_DESCRIPTION)
    if not include_discovery:
        # The logical discovery slot is explicit in AgentDef but has no role
        # in legacy/shadow provider wire. Keeping it out preserves the eager
        # migration baseline byte-for-byte.
        tools.pop("capability_search", None)
    # An explicit empty tool allowlist is a hard boundary. Sandbox discovery
    # must not repopulate it with MCP/resource wrappers after the registry has
    # correctly resolved it to nothing.
    if not agent_def.tools:
        resolved = ResolvedStepTools(tools, "available")
        return resolved if return_catalogue_state else resolved.tools
    if defer_remote and include_discovery and "capability_search" in tools:
        # No directory IO until the model actually requests a capability or
        # Skill. This is structural, not a classifier for user expressions.
        from agent.tools.deferred import deferred_tools
        async def load():
            return await resolve_step_tools(
                agent_def, sandbox, config_rules, user_id=user_id,
                project_id=project_id, workdir=workdir, scope_key=scope_key,
                include_discovery=include_discovery, return_catalogue_state=True,
                compact_skills=True, workspace_id=workspace_id,
            )
        tools = strip_denied(tools, config_rules, agent_def)
        tools = deferred_tools(tools, load)
        if "skill" in tools and "skill_search" in tools:
            # A4/A7: host-local text only. The built-in catalogue comes from
            # the backend checkout, so this step still reads no sandbox
            # directory; the same text is used once the directory is resolved.
            # The Skill tool supplies the text through its ToolInfo, so the
            # kernel does not import the tool's package. The A4 catalogue
            # itself is not in the definition: it is the tool's
            # ``resident_prompt``, which the loop puts in the prompt.
            describe = tools["skill"].deferred_description
            description = None if describe is None else await describe(
                list(config_rules) + agent_ruleset(agent_def), workspace_id,
            )
            if description is not None:
                tools["skill"] = replace(tools["skill"], description=description)
        resolved = ResolvedStepTools(tools, "unavailable", deferred=True)
        return resolved if return_catalogue_state else resolved.tools
    ruleset = list(config_rules) + agent_ruleset(agent_def)
    # Installation/restoration remains main's explicit management operation.
    # The durable user library is metadata, not an instruction to reinstall
    # a Skill that a user or fleet administrator intentionally uninstalled.
    catalogue_sandbox, catalogue_availability = await _catalogue_view(sandbox)
    # The same rules that strip tools also decide which skills are worth listing.
    tools = await merge_sandbox_tools(
        tools,
        catalogue_sandbox,
        ruleset,
        agent_id=str(getattr(agent_def, "name", "") or ""),
        catalogue_availability=catalogue_availability,
    )
    # Resolve whole-tool denials before deciding whether the search companion
    # exists. Otherwise a denied `skill_search` could be stripped only after
    # the listing had already discarded names, breaking the atomic fallback.
    tools = strip_denied(tools, config_rules, agent_def)
    if skills is not None:
        tools = await skills.from_snapshot(tools, sandbox, catalogue_sandbox, catalogue_availability,
            ruleset, scope_key=scope_key, compact=compact_skills, workspace_id=workspace_id)
    resolved = ResolvedStepTools(tools, catalogue_availability)
    return resolved if return_catalogue_state else resolved.tools
