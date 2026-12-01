"""The Skill directory and its request-scoped tool definitions."""
from __future__ import annotations

from typing import TYPE_CHECKING

from core.log import create_logger

if TYPE_CHECKING:
    from permission.permission import CataloguePermissions

log = create_logger("skill.tool_catalog")


async def attach_skill_listing(
    tools: dict,
    sandbox,
    ruleset: CataloguePermissions = None,
    *,
    scope_key=None,
    skill_registry=None,
    compact: bool = False,
    workspace_id: str | None = None,
) -> dict:
    """Advertise Skills and conditionally materialize their search companion.

    Separate from merge_sandbox_tools because skills are not a sandbox tool:
    they are discovered on the backend host as well as in the container. This
    is a structural split, not a bug fix — run_loop gets its sandbox from
    get_client, which returns a client or raises, so `sandbox` is never None
    here today and the old placement was unreachable rather than wrong.
    """
    search_is_eligible = "skill_search" in tools
    # The registry entry is only an AgentDef companion marker. Never expose its
    # empty static index; the per-step permission-filtered index replaces it
    # below only when the complete listing exceeds the hard cap.
    tools.pop("skill_search", None)
    if "skill" not in tools:
        return tools
    try:
        from skill.skill_tool import (
            SkillListingCompanionRequired,
            build_skill_tools_with_listing,
        )

        skill, search = await build_skill_tools_with_listing(
            sandbox,
            ruleset,
            enable_search=search_is_eligible,
            scope_key=scope_key,
            registry=skill_registry,
            compact=compact,
            workspace_id=workspace_id,
        )
        tools["skill"] = skill
        if search is not None:
            tools["skill_search"] = search
    except SkillListingCompanionRequired:
        # The listing and its search index are an atomic capability. Keeping
        # ``skill`` here would either send an over-budget directory or hide a
        # permission-filtered tail behind a guessable loader. Remove both
        # definitions and fail this capability closed for the step.
        tools.pop("skill", None)
        tools.pop("skill_search", None)
        log.error(
            "Skill capability disabled: directory exceeds its hard cap "
            "without an eligible skill_search companion"
        )
    except Exception as e:
        from skill.provider import SkillCatalogueUnavailable

        if isinstance(e, SkillCatalogueUnavailable):
            # Cold failure has no trustworthy directory. Keeping a static
            # loader would advertise guessable names outside the selected
            # snapshot and turn partial discovery into a live view.
            tools.pop("skill", None)
            tools.pop("skill_search", None)
            log.error("Skill capability unavailable: %s", str(e)[:300])
            return tools
        if scope_key is not None:
            # Malformed provider output is also non-authoritative. Scoped
            # Agent resolution must not fall back to the static legacy loader,
            # which would make unadvertised/guessable names loadable.
            tools.pop("skill", None)
            tools.pop("skill_search", None)
            log.error(
                "Skill capability rejected malformed provider output error_type=%s",
                type(e).__name__,
            )
            return tools
        log.debug(f"Failed to enrich skill tool: {e}")
    return tools


class SkillToolCatalog:
    name = "skill"
    insert_before = "web_fetch"

    def tools(self):
        from skill.skill_tool import skill_tool, skill_search_tool
        return [skill_tool, skill_search_tool]

    def deferred_description(self, tool_id):
        from skill.skill_tool import COMPACT_SKILL_DESCRIPTION, skill_search_tool
        return COMPACT_SKILL_DESCRIPTION if tool_id == "skill" else skill_search_tool.description

    def resident_prompt_for_scope(self, scope):
        from skill.precedence import precedence_for
        from skill.provider import project_skill_roots, skill_registry_for
        from skill.skill_tool import portable_skill_prompt, workspace_snapshot

        async def resident(ruleset, workspace_id):
            snapshot = None
            # The only source that can shadow a checkout Skill is the host
            # project under legacy precedence. Keep deferred steps desktop-free.
            if (scope.workdir and precedence_for(workspace_id) == "legacy"
                    and any(root.is_dir() for root in project_skill_roots(scope.workdir))):
                snapshot = await workspace_snapshot(skill_registry_for(None), scope, workspace_id)
            return await portable_skill_prompt(ruleset, workspace_id, snapshot=snapshot)

        return resident

    def scope(self, scope_key, user_id, project_id, workdir):
        from skill.provider import ScopeKey

        if scope_key is None:
            return ScopeKey(user_id=user_id or "", project_id=project_id or "", workdir=workdir or "")
        if not isinstance(scope_key, ScopeKey):
            raise TypeError("scope_key must be a ScopeKey")
        if any(value is not None and value != actual for value, actual in (
            (user_id, scope_key.user_id), (project_id, scope_key.project_id), (workdir, scope_key.workdir)
        )):
            raise ValueError("scope_key conflicts with explicit scope fields")
        return scope_key

    async def listing(self, tools, sandbox, ruleset=None, **kwargs):
        return await attach_skill_listing(tools, sandbox, ruleset, **kwargs)

    async def from_snapshot(self, tools, sandbox, view, availability, ruleset, *, scope_key, compact, workspace_id):
        from skill.provider import catalogue_observation, skill_registry_for

        registry = skill_registry_for(sandbox) if scope_key is not None else None
        skill_availability = "available" if getattr(view, "skills_confirmed", False) is True else availability
        with catalogue_observation(sandbox, skill_availability, getattr(view, "_snapshot", None)):
            return await self.listing(tools, sandbox if scope_key is not None else view, ruleset,
                scope_key=scope_key, skill_registry=registry, compact=compact, workspace_id=workspace_id)
