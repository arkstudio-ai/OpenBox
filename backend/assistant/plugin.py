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

The last wave (docs/kernel-refactor/plugin-interfaces.md) adds what the rest
of the kernel used to import:

- the outcome classifier: a Task hold aborts, an exhausted turn budget ends the
  turn, a changed plan review fails the turn, any other ``AssistantError``
  fails the step;
- the Task hold check at every kernel hold point (``assistant.scheduling``),
  in the caller's transaction where the kernel already locked the Session;
- the run participant: the Task resume claim inside ``reserve_run``, its rebind
  on takeover, and the steering expiry and Task convergence on release;
- the agent choice of an applied plan decision, the check of every request that
  carries a reviewed plan, a revision request's original proposal on the
  turn's input, and the follow-through reminders.

Its background work warms the cached conversation folds after a restart, so
the first assistant turn reads one instead of replaying the whole conversation.
"""
from __future__ import annotations

from agent.extensions import Claim, HoldPoint, Outcome, Refusal, RunContinuation
from assistant.budget import AssistantBudgetExceeded
from assistant.policy import AssistantError
from assistant.scheduling import TaskSchedulingHeld

#: ``reserve_run(claims=(UNLINKED,))``: refuse the reservation once a Task owns
#: the conversation (the prompt routes of an ordinary session).
UNLINKED = Claim("assistant", "unlinked")

#: The Task hold states that keep a session's saved answers pending (HoldPoint.ANSWER_APPLY):
#: saving an answer never bypasses a Task pause.
ANSWER_DEFERRING_STATES = frozenset({"paused", "resuming"})


#: The ``(plugin, kind)`` of a Task resume claim.
TASK_RESUME = ("assistant", "task_resume")


def resume_claim(command_id: str) -> Claim:
    """``reserve_run(claims=(resume_claim(id),))``: the accepted Task resume command this run applies."""
    return Claim(*TASK_RESUME, command_id)


def _resume_command_id(claims) -> str | None:
    return next((claim.id for claim in claims if (claim.plugin, claim.kind) == TASK_RESUME), None)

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
    #: The tool whose own call asks it (question.ask checks the call's part).
    tools = frozenset({"plan_exit"})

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


# ---------------------------------------------------------------------------
# Typed outcomes, Task holds, run participants and turn policies
# (docs/kernel-refactor/plugin-interfaces.md)
# ---------------------------------------------------------------------------

#: A held tool call's card, as processor._held_outcome wrote it.
HELD_TITLE = "Task scheduling held"
HELD_NOT_STARTED = "Task paused before dispatch."
HELD_STARTED = "Task paused during this tool; verify its outcome."
SPENT_TITLE = "Assistant budget exhausted"


class AssistantOutcomes:
    """What the assistant's exceptions mean to the kernel."""

    name = "assistant"

    def classify(self, error):
        if isinstance(error, TaskSchedulingHeld):
            return Refusal(Outcome.ABORT, error.code, str(error), plugin=self.name, title=HELD_TITLE,
                           not_started=HELD_NOT_STARTED, started=HELD_STARTED)
        if isinstance(error, AssistantBudgetExceeded):
            from assistant.budget import CODE
            return Refusal(Outcome.END_TURN, CODE, str(error), plugin=self.name, title=SPENT_TITLE)
        if isinstance(error, AssistantError):
            from assistant.plans import PlanReviewChanged
            outcome = Outcome.FAIL_TURN if isinstance(error, PlanReviewChanged) else Outcome.FAIL_STEP
            return Refusal(outcome, error.code, str(error), plugin=self.name)
        return None


class TaskHoldCheck:
    """A paused, canceled or unavailable Task holds its lineage at every kernel hold point."""

    name = "assistant.scheduling"
    #: It refuses a linked conversation for UNLINKED; a resume claim it only reads (its exemption).
    claim_kinds = frozenset({(UNLINKED.plugin, UNLINKED.kind)})

    async def held_locked(self, db, session, point, *, lock=False, claims=()):
        from assistant.scheduling import held_task_locked
        hold = await held_task_locked(db, session, lock=lock, resume_command_id=_resume_command_id(claims))
        if point is HoldPoint.ANSWER_APPLY and hold is not None and hold.state not in ANSWER_DEFERRING_STATES:
            # Only a pause keeps saved answers pending; under any other hold they
            # apply, as they always did (the hold still stops the work after them).
            return None
        return hold

    async def require_locked(self, db, session, point, *, lock=False, claims=()):
        from assistant.scheduling import require_runnable_locked
        await require_runnable_locked(db, session, lock=lock, resume_command_id=_resume_command_id(claims))
        if UNLINKED in claims:
            from sqlalchemy import select
            from db.models.assistant import AssistantTask
            if await db.scalar(select(AssistantTask.id).where(AssistantTask.execution_session_id == session.id)):
                raise AssistantError(409, "ASSISTANT_LINK_CHANGED", "Conversation was linked; retry through its task")

    async def held(self, session_id, user_id, point):
        from assistant import scheduling
        if point is HoldPoint.HEARTBEAT:
            # The monitor only requests cancellation; it never admits anything.
            return await scheduling.observe_task_hold(session_id, user_id)
        return await scheduling.task_hold(session_id, user_id)

    async def require(self, session_id, user_id, point, *, abort=None):
        from assistant.scheduling import require_runnable
        await require_runnable(session_id, user_id, abort=abort)


class TaskRunParticipant:
    """Owns Task resume bindings across reservation, takeover, lookup and release."""

    name = "assistant.control"
    #: The resume claim's command is claimed here (reserved_locked).
    claim_kinds = frozenset({TASK_RESUME})

    async def reserved_locked(self, db, session, state, claims):
        command_id = _resume_command_id(claims)
        if command_id is not None:
            from assistant.control import claim_resume_locked
            await claim_resume_locked(db, session, state, command_id)

    async def recovered_locked(self, db, session, state, record):
        from assistant.control import rebind_resume_locked
        await rebind_resume_locked(db, session, state, record)

    async def read_continuation(self, db, session_id: str, run_id: str, generation: int) -> RunContinuation | None:
        from assistant.control import resume_binding_locked
        event = await resume_binding_locked(db, session_id, run_id, generation)
        if event is None:
            return None
        command_id = event.payload["command_id"]
        return RunContinuation(
            continuation_id=command_id,
            trigger_message_id=event.payload.get("trigger_message_id"),
            instruction=(
                "Platform control: the user explicitly resumed this original task after a pause. "
                "Continue from its saved messages and completed work. This is a control event, not new human input. "
                "Re-observe current resources before acting. Preserve completed effects; never repeat an external "
                "operation with an unknown outcome. Existing permissions and constraints still apply. "
                "Control command ID: " + command_id
            ),
        )

    async def released_locked(self, db, session, ending_run):
        from assistant.steering import expire_task_steers_locked
        await expire_task_steers_locked(db, session, ending_run=ending_run)
        from assistant.control import converge_session_locked
        await converge_session_locked(db, session)


class PlanAgentChoice:
    """An applied plan decision switches the turn's mode without inventing a human turn."""

    name = "assistant.plans"

    async def agent_for_turn(self, session, user_message_id):
        from assistant.plans import agent_for_turn
        return await agent_for_turn(session, user_message_id)


#: ``plugin_state`` key: the latest request of the step carries a reviewed plan.
_PLAN_REVIEW_PRESENT = "assistant.plan_review_present"


class PlanReviewProjection:
    """Each request that carries a reviewed ``plan_exit`` is checked against its recorded review.

    A changed review raises ``PlanReviewChanged`` (the turn fails), and a
    request carrying one is rebuilt, and so checked again, close to dispatch.
    """

    name = "assistant.plan_review"

    def needs_refresh(self, messages):
        # Without the step's context: any plan_exit call may carry a review.
        for message in messages:
            for raw in message.parts:
                part = raw if isinstance(raw, dict) else raw.model_dump()
                if part.get("type") == "tool" and (part.get("canonical_tool_id") or part.get("tool")) == "plan_exit":
                    return True
        return False

    def request_needs_refresh(self, ctx):
        from agent.extensions import plugin_state
        return plugin_state(ctx, _PLAN_REVIEW_PRESENT, False)

    async def project(self, messages, *, ctx=None, session_id=None, user_id=None, for_compaction=False):
        if ctx is None:
            return messages
        from agent.extensions import set_plugin_state
        from assistant.plans import validate_context
        set_plugin_state(ctx, _PLAN_REVIEW_PRESENT, await validate_context(messages, ctx))
        return messages


class RevisionBaseline:
    """A revision request's original proposal, on the turn's input (``assistant.review_guard``)."""

    replaces_user_context = False

    def __init__(self, user_message, ctx, fragment: str) -> None:
        self._user_message, self._ctx, self.fragment = user_message, ctx, fragment

    def carries_settings(self) -> bool:
        return False

    def read_scope(self):
        from agent.extensions import FULL_HISTORY
        return FULL_HISTORY

    def render(self) -> None:
        pass

    def system(self, parts: list[str]) -> list[str]:
        return parts

    async def refresh(self) -> None:
        from assistant.review_guard import context_fragment
        self.fragment = await context_fragment(self._user_message, self._ctx) or ""

    async def verify(self, *, model_id: str, step: int, rebuild) -> None:
        pass


class RevisionRun:
    def prefetch(self, turn) -> None:
        pass

    async def contribute(self, step):
        # Ordinary turns return before any query: only an input that carries a
        # revision marker reads its durable baseline.
        from assistant.review_guard import context_fragment
        fragment = await context_fragment(step.turn.user_message, step.ctx)
        return RevisionBaseline(step.turn.user_message, step.ctx, fragment) if fragment else None

    async def unavailable(self, step, error):
        return None

    def close(self) -> None:
        pass


class RevisionContext:
    name = "assistant.revision_baseline"
    failure = "raise"
    time_limit = None

    def open_run(self, session_id: str) -> RevisionRun:
        return RevisionRun()


class FollowThroughReminders:
    """A reply that promised later work nothing will do gets one corrective step."""

    name = "assistant.follow_through"

    async def reminder(self, reply):
        from assistant import follow_through
        reminder = None
        if reply.view is not None and reply.view["mode"] == "ordinary":
            reminder = await follow_through.unfinished_revision(reply.ctx, reply.message_ids)
            if reminder is None:
                reminder = await follow_through.unfinished_batch(reply.ctx, reply.message_ids)
        if reminder is None:
            reminder = await follow_through.unverified_publication(reply.ctx, reply.message_ids)
        if reminder is None and await follow_through.handover_failed(
                session_kind=reply.session_kind, text=reply.text, session_id=reply.session_id,
                user_id=reply.user_id, message_ids=reply.message_ids):
            reminder = follow_through.HANDOVER_REMINDER
        if reminder is None and await follow_through.needs_another_step(
                session_kind=reply.session_kind, text=reply.text, session_id=reply.session_id,
                user_id=reply.user_id, message_ids=reply.message_ids):
            reminder = follow_through.REMINDER
        return reminder


#: The Agent event kinds the assistant appends as evidence: Task, control, request,
#: budget, report and private-main records, and the desktop observations of resource
#: control (assistant/resource_observations.py). No Surface is projected from them.
EVIDENCE_KINDS = frozenset({
    "assistant.submission.accepted",
    "assistant.isolation.created",
    "assistant.task.linked",
    "assistant.queue.claimed",
    "assistant.continuation.queued",
    "assistant.continuation.resolved",
    "assistant.continuation.sources_projected",
    "assistant.budget.started",
    "assistant.budget.request",
    "assistant.budget.tool",
    "assistant.task.changed",
    "assistant.submission.applied",
    "assistant.control.changed",
    "assistant.request.changed",
    "assistant.permission.asked",
    "assistant.permission.closed",
    "assistant.request.displayed",
    "assistant.control.accepted",
    "assistant.control.observed",
    "assistant.control.resumed",
    "assistant.control.blocked",
    "assistant.execution.completed",
    "assistant.result.accepted",
    "assistant.result.processed",
    "assistant.report.failed",
    "assistant.report.sources_read",
    "assistant.report.sources_projected",
    "assistant.result.sources_read",
    "assistant.history.read",
    "assistant.business.read",
    "assistant.message.committed",
    "assistant.context.consumed",
    "assistant.decision.proposed",
    "assistant.decision.recorded",
    "assistant.compaction.requested",
    "assistant.compaction.consumed",
    "assistant.compaction.committed",
    "resource.observed",
})


class AssistantPlugin:
    name = "assistant"
    background_services = frozenset({"fold_warmup"})

    def register(self, registry) -> None:
        registry.add_evidence_kinds(EVIDENCE_KINDS)
        registry.add_tool_guard(TaskHoldGuard())
        registry.add_tool_guard(TurnBudgetGuard())
        registry.add_tool_admission(TurnBudgetAdmission())
        registry.add_tool_wrapper(TurnDeadline())
        registry.add_question_continuation(PlanReviewContinuation())
        from assistant.confirmations import CARD_TOOLS
        registry.add_question_tools(CARD_TOOLS)
        for interpreter in (TaskSetupAnswer(), PlacementAnswer(), ConfirmationAnswer()):
            registry.add_answer_interpreter(interpreter)
        # --- Outcomes: exception outcomes, the Task hold check, the run reservation
        # participant and the two turn policies (docs/kernel-refactor/plugin-interfaces.md).
        registry.add_outcome_classifier(AssistantOutcomes())
        registry.add_hold_check(TaskHoldCheck())
        registry.add_run_participant(TaskRunParticipant())
        registry.add_agent_choice(PlanAgentChoice())
        registry.add_history_projection(PlanReviewProjection())
        registry.add_context_provider(RevisionContext())
        registry.add_follow_through(FollowThroughReminders())
        # --- Interaction: question and approval hooks, the answer-time Task hold and the
        # main session's resume through its Inbox (assistant/interaction.py,
        # docs/kernel-refactor/plugin-interfaces.md). Keep this block separate.
        # Its run participant (the report stop) is a second ``RunParticipant``
        # beside ``TaskRunParticipant``: they define different methods.
        from assistant.interaction import register_interaction
        register_interaction(registry)
        # --- Session kind: the assistant's SessionKindPolicy and the registrations beside it
        # (assistant/session_kind.py, docs/kernel-refactor/assistant-session-kind.md).
        # The three blocks register into different slots (the two run participants
        # define different methods), so their order changes no call point.
        from assistant.inbox_participants import register_inbox
        from assistant.recovery_hooks import register_recovery
        register_inbox(registry)
        register_recovery(registry)
        from assistant.tools import AssistantToolCatalog
        registry.add_tool_catalog(AssistantToolCatalog())
        _register_session_kind(registry)

    async def start_background(self, app) -> None:
        from assistant.fold_warmup import schedule_fold_warmup
        schedule_fold_warmup()

    def stop_background(self, app) -> dict:
        from assistant.fold_warmup import stop_fold_warmup
        return {"fold_warmup": stop_fold_warmup()}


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
