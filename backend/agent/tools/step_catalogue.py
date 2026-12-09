"""Tool access, discovery and reveal planning for one model step."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from agent.extensions import ToolHook, reserved_tools, tool_restrictions, withheld_tools
from agent.subagent_authority import SubagentAuthority, restrict_tools
from agent.timing import span
from agent.tools.catalogue_sources import StepWorkflow, step_workflow
from agent.tools.exposure import EligibleCatalog, RevealBudgetExceeded, step_requested_ids
from agent.tools.prompt_visibility import StepToolPrompt
from agent.tools.resolution import CatalogueAvailability, ResolvedStepTools
from agent.tools.runtime import ToolRuntime
from core.log import create_logger
from tool.framework.step_exposure import StepExposure
from tool.framework.tool import ToolContext, ToolInfo

log = create_logger("agent.step_catalogue")


@dataclass(slots=True)
class TurnToolState:
    """Tool material a run carries from step to step; owner input or model changes invalidate the respective scope.

    The loop's settlement (``agent.loop._apply_step_result``) records each
    step's tool use here and the next step's catalogue reads it:
    ``doom_loop_history`` (the completed tool parts, for doom-loop detection),
    ``fresh_reveals`` (this step's searches, ranked first), ``continued`` (the
    tools a step's results continue) and ``remote_requested`` (a step activated
    the deferred remote catalogue).
    """
    workflows: dict = field(default_factory=dict)
    reuse_scope: tuple[str, str] | None = None
    used_ids: set[str] = field(default_factory=set)
    prompt_skills: frozenset[str] | None = None
    doom_loop_history: list = field(default_factory=list)
    fresh_reveals: frozenset[str] = frozenset()
    continued: frozenset[str] = frozenset()
    remote_requested: bool = False

    def reuse_for(self, scope):
        if scope != self.reuse_scope:
            self.used_ids.clear()
            self.reuse_scope = scope

    def skills_for_prompt(self, runtime: ToolRuntime, *, deferrable: bool) -> frozenset[str]:
        """The model-invocable Skills the base system prompt describes, frozen at the run's first step.

        A deferred catalogue offers none until the model searches or loads a
        Skill; reading the step's loader after that would rewrite the system
        message that heads every cached prefix. A session whose steps defer
        (``deferrable``) names none on every turn, also when a reveal still
        live from an earlier run keeps a step from deferring: the loader's
        definition among the step's tools lists them. Other sessions name the
        loader's, which each of their turns offers alike.
        """
        if self.prompt_skills is None and deferrable:
            self.prompt_skills = frozenset()
        if self.prompt_skills is None:
            # The step's loaders (ToolInfo.exposure "loader"); their workflows run through the shell.
            executable, lookup = runtime.step_executable_ids, runtime.execution_lookup
            names = [lookup[tool_id].model_invocable_names for tool_id in sorted(executable)
                     if getattr(lookup.get(tool_id), "exposure", "default") == "loader"]
            self.prompt_skills = frozenset().union(*names) if "bash" in executable else frozenset()
        return self.prompt_skills


@dataclass(frozen=True, slots=True)
class StepToolScope:
    """Apply the same workflow and access rules to initial and deferred definitions."""

    workflow: StepWorkflow
    inherited: SubagentAuthority | None
    reserved: frozenset[str]
    withheld: frozenset[str]
    allowed: frozenset[str] | None
    restrictions: tuple[tuple[ToolHook, Any], ...]

    @classmethod
    def for_step(cls, session, last_user, inherited, allowed, history):
        active = tuple((rule, state) for rule in tool_restrictions() if (state := rule.restrict(history)))
        return cls(step_workflow(session, last_user), inherited, reserved_tools(session.kind),
                   withheld_tools(session), allowed, active)

    async def prepare_turn(self, turn_id, cache, history=(), *, run_fence=None):
        """Pin a product's chosen source/version through this input; steer opens a new scope."""
        prepare = getattr(self.workflow, "prepare_turn", None)
        if prepare is None:
            return self
        if turn_id not in cache:
            cache.clear()
            # The last user message alone is not the full request when the Inbox
            # delivers two owner messages back-to-back before this model step.
            index = next((i for i in range(len(history) - 1, -1, -1) if history[i].id == turn_id), None)
            grouped = index is not None and index > 0 and history[index - 1].role == "user"
            cache[turn_id] = await prepare(run_fence=run_fence, grouped=grouped)
        workflow = cache[turn_id] if cache[turn_id] is not None else self.workflow
        if refresh := getattr(workflow, "refresh_step", None):
            await refresh()
        return replace(self, workflow=workflow) if workflow is not self.workflow else self

    def tools(self, definitions: Mapping[str, ToolInfo], *, for_prompt: bool = False) -> dict[str, ToolInfo]:
        """The step's tools; ``for_prompt``: the turn's, which the system message lists.

        The kind's view (``allowed``) is chosen per turn, so the prompt set
        honours it and a turn's steps share one system message; only the
        restrictions a step's own history puts it in are left out of it.
        """
        static = restrict_tools(definitions, self.inherited)
        scoped = self.workflow.tools(static, for_prompt=for_prompt)
        tools = {name: tool for name, tool in scoped.items()
                 if tool.id not in self.reserved and name not in self.withheld and tool.id not in self.withheld
                 and (self.allowed is None or (name in self.allowed and tool.id in self.allowed))}
        if for_prompt:
            return tools
        return {name: tool for name, tool in tools.items()
                if all(rule.admits(state, tool.id) for rule, state in self.restrictions)}


@dataclass(slots=True)
class StepCatalogue:
    """The advertised runtime stays fixed when a tool discovers additional entries."""

    runtime: ToolRuntime
    scope: StepToolScope
    prompt: StepToolPrompt
    plan: Callable[..., ToolRuntime]
    availability: CatalogueAvailability
    deferred: bool
    revealed_ids: frozenset[str]
    activated: bool = False
    # The step's discovery state, shared by every context of the step (ToolContext.exposure).
    exposure: StepExposure | None = None

    @classmethod
    async def prepare(cls, eligible, resolved: ResolvedStepTools, scope: StepToolScope, prompt: StepToolPrompt,
                      plan, *, portable, session_id, user_id, agent_id, fresh, continued):
        with span("context.assemble_catalogue"):
            runtime = plan(eligible, resident_prompt_chars=prompt.chars)
        revealed = frozenset()
        source_turn_id = getattr(scope.workflow, "source_turn_id", None)
        if source_turn_id:
            # A bounded edit inherits no continuation hints from a preceding workflow.
            continued = ()
        if portable and not resolved.deferred:
            from session.internal_parts import get_valid_revealed_ids

            try:
                catalog = runtime.eligible_catalog
                with span("context.restore_reveals"):
                    revealed = await get_valid_revealed_ids(
                        session_id=session_id, user_id=user_id, agent_id=agent_id,
                        catalog_generation=catalog.generation,
                        schema_digests={key: entry.schema_digest for key, entry in catalog.entries.items()},
                        catalogue_availability=resolved.catalogue_availability,
                        **({"source_turn_id": source_turn_id} if source_turn_id else {}),
                    )
            except Exception as exc:
                log.warning("Could not restore tool reveal state error_type=%s", type(exc).__name__)
        if portable and (revealed or continued):
            with span("context.replan_catalogue"):
                runtime = plan(runtime.eligible_catalog, resident_prompt_chars=prompt.chars, revealed_ids=revealed,
                               requested_ids=step_requested_ids(fresh, revealed, continued))
        cls.check_budget(runtime)
        return cls(runtime, scope, prompt, plan, resolved.catalogue_availability, resolved.deferred, revealed)

    @staticmethod
    def check_budget(runtime: ToolRuntime) -> None:
        if runtime.budget_result is not None and runtime.budget_result.catalogue_decision == "fail_closed":
            raise RuntimeError("Tool catalogue exceeds the configured provider ceiling")

    def new_exposure(self, limits) -> StepExposure:
        """The step's discovery state, with the budgets of ``limits`` (ToolExposureConfig); held here."""
        self.exposure = StepExposure(
            catalog=self.runtime.eligible_catalog,
            discovery_ids=frozenset(self.runtime.provider_plan.discovery_ids),
            activate_catalog=self.activate if self.deferred else None,
            max_search_calls=limits.max_search_calls_per_step,
            max_reveals=limits.max_reveals_per_step,
            max_result_chars=limits.max_search_result_chars_per_step,
        )
        return self.exposure

    async def activate(self, resolved: ResolvedStepTools, call_ctx: ToolContext) -> None:
        self.activated = True
        discovered = self.plan(self.scope.tools(resolved.tools), used_tool_ids=())
        self.check_budget(discovered)
        catalog = discovered.eligible_catalog
        ids = frozenset(catalog.entries) - self.runtime.step_executable_ids
        self.availability = resolved.catalogue_availability
        # An isolated tool call has its own context. Publish its discovery for
        # sibling searches without widening this step's execution binding.
        for exposure in (self.exposure, call_ctx.exposure):
            exposure.catalog = catalog
            exposure.discovery_ids = ids

    def check_reveal(self, ctx: ToolContext, ids: tuple[str, ...], generation: str) -> EligibleCatalog:
        if self.availability == "unavailable":
            raise RuntimeError("sandbox catalogue is unavailable")
        catalog = ctx.exposure.catalog
        if generation != catalog.generation:
            raise ValueError("stale capability catalogue generation")
        if any(tool_id not in ctx.exposure.discovery_ids for tool_id in ids):
            raise ValueError("capability result is outside the discovery frontier")
        promised = step_requested_ids(ctx.exposure.revealed_ids.union(ids), catalog.entries)
        next_runtime = self.plan(catalog, revealed_ids=self.revealed_ids, requested_ids=promised)
        if not promised <= next_runtime.step_executable_ids:
            raise RevealBudgetExceeded("Requested tool schemas cannot fit the next step's definition budget; no tools were revealed. Narrow the capability request.")
        return catalog
