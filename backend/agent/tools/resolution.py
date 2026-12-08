"""Deciding which tools a step may call.

Three things happen here that used to be interleaved in the loop body: the
agent's declared toolset is looked up, the scoped catalogues (the sandbox's
MCP tools, the Skill directory) bind theirs, and anything the permission rules
deny is removed *before the model sees the schema*.

That last step is the point. Denying a tool at call time still lets the model
propose it, burn a turn and get refused; removing it from the schema means the
option never exists. Mirrors opencode's PermissionNext.disabled() feeding
resolveTools().
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Literal

from agent.tools.catalogue_sources import catalogues_with
from core.log import create_logger
from core.timing import span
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


@dataclass(frozen=True)
class CatalogueStep:
    """What a scoped catalogue binds a step's tools from (``ToolCatalog.bind``)."""

    #: The run's sandbox.
    sandbox: object
    #: One coherent snapshot of the sandbox directory, or None.
    view: object | None
    availability: CatalogueAvailability
    #: The config and agent rules the step's tools are stripped by.
    rules: list
    #: The permissions a directory listing is filtered by.
    permissions: object
    #: What this catalogue's ``scope()`` returned; None when the caller named no scope.
    scope: object
    compact: bool
    workspace_id: str | None
    agent_id: str


class _CatalogueSnapshotSandbox:
    """Freeze all directory reads to one aggregate catalogue generation."""

    def __init__(self, sandbox, snapshot: dict, *, skills_confirmed: bool):
        self.skills_confirmed = skills_confirmed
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
            with span("catalogue.legacy_client"):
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
        return _CatalogueSnapshotSandbox(sandbox, snapshot, skills_confirmed=True), "stale"
    try:
        with span("catalogue.projection_client"):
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
    skills_confirmed = availability == "available" or getattr(state, "skills_confirmed", False) is True
    return _CatalogueSnapshotSandbox(sandbox, snapshot, skills_confirmed=skills_confirmed), availability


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
    permissions = {name: subjects.whole_tool(name) for name, tool in tools.items()
                   if (subjects := getattr(tool, "permission_subjects", None)) is not None}
    denied = set(disabled_tools(list(tools.keys()), merged, permissions))
    return {name: t for name, t in tools.items() if name not in denied}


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
    catalogue_permissions=None,
    workspace_id: str | None = None,
) -> dict | ResolvedStepTools:
    """The full set of tools a step may call, schema included.

    ``workspace_id`` is handed to the scoped catalogues; it is not part of
    the Skill scope and never changes which tools or Skills are permitted.
    """
    explicit_scope = (
        scope_key is not None
        or user_id is not None
        or project_id is not None
        or workdir is not None
    )
    # Each scoped catalogue checks the scope the caller named before any directory is read.
    scoped = [(catalog, catalog.scope(scope_key, user_id, project_id, workdir) if explicit_scope else None)
              for catalog in catalogues_with("bind")]

    tools = get_tools_for_agent(agent_def.tools)
    # Registered tool packs withhold what they do not offer this step (agent/extensions.py).
    from agent.extensions import admit_pack_tools
    tools = admit_pack_tools(tools, user_id=user_id)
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
                compact_skills=True, workspace_id=workspace_id, catalogue_permissions=catalogue_permissions,
            )
        tools = strip_denied(tools, config_rules, agent_def)
        tools = deferred_tools(tools, load)
        for tool_id, tool in tools.items():
            if tool.deferred_description is not None:
                description = await tool.deferred_description(
                    catalogue_permissions or list(config_rules) + agent_ruleset(agent_def), workspace_id)
                if description is not None:
                    tools[tool_id] = replace(tool, description=description)
        resolved = ResolvedStepTools(tools, "unavailable", deferred=True)
        return resolved if return_catalogue_state else resolved.tools
    ruleset = list(config_rules) + agent_ruleset(agent_def)
    # Installation/restoration remains main's explicit management operation.
    # The durable user library is metadata, not an instruction to reinstall
    # a Skill that a user or fleet administrator intentionally uninstalled.
    catalogue_sandbox, catalogue_availability = await _catalogue_view(sandbox)
    # Whole-tool denials are stripped before each scoped catalogue binds and
    # again after: a catalogue sees only the permitted tools (the Skill listing
    # decides from them whether its search companion exists, so a denied
    # `skill_search` cannot be stripped after the listing discarded names),
    # and nothing it adds escapes the rules. They bind in registration order.
    tools = strip_denied(tools, config_rules, agent_def)
    for catalog, scope in scoped:
        step = CatalogueStep(
            sandbox=sandbox, view=catalogue_sandbox, availability=catalogue_availability, rules=ruleset,
            permissions=catalogue_permissions or ruleset, scope=scope, compact=compact_skills,
            workspace_id=workspace_id, agent_id=str(getattr(agent_def, "name", "") or ""))
        tools = strip_denied(await catalog.bind(tools, step), config_rules, agent_def)
    resolved = ResolvedStepTools(tools, catalogue_availability)
    return resolved if return_catalogue_state else resolved.tools
