"""The personal assistant's kernel registrations (docs/kernel-refactor/tool-pipeline.md).

This round the assistant registers only what ``define_tool`` and the
continuation path used to import from it:

- two tool guards, in this order: the persisted Task hold
  (``assistant.scheduling.require_runnable``), then the turn budget
  (``assistant.budget.check_tool``);
- the tool admission that counts one tool call against the turn budget
  (``assistant.budget.admit_tool``);
- the tool wrapper that stops a stalled body at the turn deadline
  (``assistant.budget.run_tool_deadline``), inside the sandbox resource scope;
- the ``plan_exit`` question continuation (``assistant.plans.apply_review``)
  and three answer interpreters, in this order: Task setup choices, placement,
  confirmation cards.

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


# ---------------------------------------------------------------------------
# Question continuations (question/continuation.py), applied in the caller's
# transaction with its db, exactly where the kernel applied them before.
# ---------------------------------------------------------------------------

#: Answer interpreters of an answered ``kind == "question"`` row, in the order
#: question/continuation.py tried them; the desktop takeover (400) comes last.
TASK_SETUP_ORDER, PLACEMENT_ORDER, CONFIRMATION_ORDER = 100, 200, 300


class PlanReviewContinuation:
    """An exact-plan review (``plan_exit``) the user approved or declined."""

    kind = "plan_exit"

    async def apply_locked(self, db, session, row, answer):
        from assistant.plans import apply_review
        from question.continuation import switch_plan_agent
        events = []
        approved, content, plan_events = await apply_review(db, session, row)
        events.extend(plan_events)
        events.extend(await switch_plan_agent(db, session, row, "build" if approved else "plan", content,
                                              answer.reply_ref))
        return {"title": "Plan approved" if approved else "Plan not approved", "output": content,
                "metadata": {**answer.metadata, "approved": approved,
                             "plan_part_id": row.continuation["plan_part_id"]}}, events


class TaskSetupAnswer:
    """The model or work-type choices of a Task setup card."""

    name = "assistant.task_setup"
    order = TASK_SETUP_ORDER

    async def interpret_locked(self, db, session, row, answer):
        from assistant.model_choices import KIND as SETUP_KIND, result as setup_result
        if setup := (row.continuation or {}).get(SETUP_KIND):
            value = setup_result(setup, answer.answers)
            value["metadata"] = {**answer.metadata, **value["metadata"]}
            return value
        return None


class PlacementAnswer:
    """Where the user placed new work (project choice card)."""

    name = "assistant.placement"
    order = PLACEMENT_ORDER

    async def interpret_locked(self, db, session, row, answer):
        from assistant.placement import KIND as PLACEMENT_KIND, result as placement_result
        if placement := (row.continuation or {}).get(PLACEMENT_KIND):
            value = placement_result(placement, answer.answers)
            value["metadata"] = {**answer.metadata, **value["metadata"]}
            return value
        return None


class ConfirmationAnswer:
    """A confirmation card only records the decision; the next call does the action."""

    name = "assistant.confirmation"
    order = CONFIRMATION_ORDER

    async def interpret_locked(self, db, session, row, answer):
        from assistant.confirmations import CONFIRM, confirmation_card
        card = confirmation_card(row.continuation)
        if not card:
            return None
        metadata = answer.metadata
        # The card only records the user's decision; the action itself is
        # the assistant's next call with exactly the same input.
        confirmed = answer.answers[:1] == [[card.get("confirm", CONFIRM)]]
        metadata["confirmation"] = "confirmed" if confirmed else "declined"
        return {"title": "Confirmed" if confirmed else "Not confirmed",
                "output": ("The user confirmed on the card. Nothing has been done yet: call the same tool "
                           "again now with exactly the same arguments to carry it out." if confirmed else
                           "The user declined on the card (on screen, or by voice in a call). Do not do it; say "
                           "in one line that it was not done. If they ask for it again, call the tool again: it "
                           "shows a new card, which they can confirm on screen or by voice."),
                "metadata": metadata}


class AssistantPlugin:
    name = "assistant"

    def register(self, registry) -> None:
        registry.add_tool_guard(TaskHoldGuard())
        registry.add_tool_guard(TurnBudgetGuard())
        registry.add_tool_admission(TurnBudgetAdmission())
        registry.add_tool_wrapper(TurnDeadline())
        registry.add_question_continuation(PlanReviewContinuation())
        for interpreter in (TaskSetupAnswer(), PlacementAnswer(), ConfirmationAnswer()):
            registry.add_answer_interpreter(interpreter)
        _register_session_kind(registry)


# ---------------------------------------------------------------------------
# Session kind (docs/kernel-refactor/assistant-session-kind.md): the kernel's
# ``kind == "assistant"`` branches, the assistant agent and its prompt, the
# account settings section of the user's own chats, the identity next-step
# suggestions keep to, the reaction reasons, the isolated session's
# birth record and the two tool restrictions. Implementations are in
# assistant/session_kind.py.
# ---------------------------------------------------------------------------


def _register_session_kind(registry) -> None:
    from assistant.session_kind import (
        AccountSettingsSection, AssistantSessionKind, IsolationBirth, ReviewRepair, SuggestionIdentity,
        TaskRecovery,
    )
    from assistant.style import REACTION_REASONS
    registry.add_session_kind(AssistantSessionKind())
    registry.add_prompt_section(AccountSettingsSection())
    registry.add_session_creation(IsolationBirth())
    # The order process_step checked them in: proposal repair first, then task recovery.
    registry.add_tool_restriction(ReviewRepair())
    registry.add_tool_restriction(TaskRecovery())
    registry.add_auxiliary_context(SuggestionIdentity())
    registry.add_reaction_reasons(REACTION_REASONS)
