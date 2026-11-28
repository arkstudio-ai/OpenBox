"""The personal assistant's kernel registrations (docs/kernel-refactor/tool-pipeline.md).

This round the assistant registers only what ``define_tool`` and the
continuation path used to import from it:

- two tool guards, in this order: the persisted Task hold
  (``assistant.scheduling.require_runnable``), then the turn budget
  (``assistant.budget.check_tool``);
- the tool admission that counts one tool call against the turn budget
  (``assistant.budget.admit_tool``);
- the tool wrapper that stops a stalled body at the turn deadline
  (``assistant.budget.run_tool_deadline``), inside the sandbox resource scope.

Each method resolves the assistant function when it is called, as the kernel
call sites did, so the same function runs with the same arguments in the same
order and a test that patches the function still reaches it. Every stage opens
its own transaction, as before; none runs in the caller's.
"""
from __future__ import annotations

from assistant.budget import AssistantBudgetExceeded
from assistant.scheduling import TaskSchedulingHeld

#: Where the turn deadline sits among tool wrappers: inside the sandbox resource
#: scope (sandbox.plugin.RESOURCE_SCOPE_ORDER), directly around the body.
TURN_DEADLINE_ORDER = 200


class TaskHoldGuard:
    """A paused, canceled or unavailable Task holds every new tool body of its lineage."""

    name = "assistant.scheduling"
    propagates = (TaskSchedulingHeld,)

    async def check(self, ctx) -> None:
        from assistant.scheduling import require_runnable
        await require_runnable(ctx.session_id, ctx.user_id, abort=ctx.abort)


class TurnBudgetGuard:
    """An exhausted or expired assistant turn budget refuses the next tool body."""

    name = "assistant.budget"
    propagates = (AssistantBudgetExceeded,)

    async def check(self, ctx) -> None:
        from assistant.budget import check_tool
        check_tool(ctx)


class TurnBudgetAdmission:
    """Count this tool call (by its part id) against the assistant turn's tool limit."""

    name = "assistant.budget"
    propagates = (AssistantBudgetExceeded,)

    async def admit(self, call) -> None:
        from assistant.budget import admit_tool
        await admit_tool(call.ctx, call.part_id)


class TurnDeadline:
    """Stop a stalled body at the absolute assistant turn deadline."""

    name = "assistant.budget.deadline"
    order = TURN_DEADLINE_ORDER
    propagates = (AssistantBudgetExceeded,)

    async def wrap(self, call, proceed):
        from assistant.budget import run_tool_deadline
        return await run_tool_deadline(call.ctx, proceed)


class AssistantPlugin:
    name = "assistant"

    def register(self, registry) -> None:
        registry.add_tool_guard(TaskHoldGuard())
        registry.add_tool_guard(TurnBudgetGuard())
        registry.add_tool_admission(TurnBudgetAdmission())
        registry.add_tool_wrapper(TurnDeadline())
