"""Classify outcomes and dispatch holds, turn hooks and recovery."""
from __future__ import annotations

from typing import Any, Mapping

from core.log import create_logger
from .contracts import (
    ApprovalResolved, ApprovalWaiting, ChatRoute, HoldPoint, Outcome, REFUSALS, RecoveryPhase, Refusal, RunFinished,
    StepRefused, StoppedReply, TurnInputRefused, UnhandledClaim,
)
from .registry import dispatcher, extensions
from .validation import _defining, _label

log = create_logger("agent.extensions")


@dispatcher("open")
async def run_recovery_phase(phase: RecoveryPhase) -> dict[str, int]:
    """Keep each scanner's committed progress and isolate failures within the phase."""
    counts: dict[str, int] = {}
    registry = extensions()
    hooks = registry.recovery_hooks if phase == RecoveryPhase.BEFORE_EFFECTS else registry.recovery_groups.get(phase, ())
    for hook in hooks:
        try:
            count = int(await hook.recover() or 0)
        except Exception:
            log.exception("Plugin recovery deferred hook=%s phase=%s", hook.name, phase)
        else:
            counts[hook.name] = counts.get(hook.name, 0) + count
    return counts


@dispatcher("open")
async def run_recovery_hooks() -> int:
    """Existing recovery hooks run after the Inbox wake and before external effects."""
    return sum((await run_recovery_phase(RecoveryPhase.BEFORE_EFFECTS)).values())


@dispatcher("propagate")
def effect_adapters() -> Mapping[str, Any]:
    """``EffectAdapter`` by name; the ledger calls its ``validate_locked`` and ``reconcile`` itself."""
    return extensions().effect_adapters


# ---------------------------------------------------------------------------
# Typed outcomes, Task holds and turn hooks: the kernel's call points
# (docs/kernel-refactor/plugin-interfaces.md has the per-site table). The run
# participants' call points are with the interaction ones below.
# ---------------------------------------------------------------------------


@dispatcher("open")
def refusal_of(error: BaseException) -> Refusal | None:
    """How the kernel reads ``error``: the kernel's own refusal, else the first classifier's answer.

    A classifier that raises has no opinion: it is logged and the next one is
    asked, so its failure never replaces ``error`` in the handler that asked.
    """
    if isinstance(error, TurnInputRefused):
        return Refusal(Outcome.FAIL_TURN, error.code, error.message, plugin="kernel")
    if isinstance(error, StepRefused):
        return Refusal(Outcome.FAIL_STEP, error.code, str(error), plugin="kernel")
    for classifier, classify in _defining(extensions().turn_hooks, "classify"):
        try:
            refusal = classify(error)
        except Exception:
            log.exception("Outcome classifier failed classifier=%s error_type=%s",
                          getattr(classifier, "name", type(classifier).__name__), type(error).__name__)
            continue
        if refusal is not None:
            return refusal
    return None


@dispatcher("open")
def outcome_of(error: BaseException) -> Outcome | None:
    refusal = refusal_of(error)
    return None if refusal is None else refusal.outcome


@dispatcher("open")
def refused(error: BaseException) -> Refusal | None:
    """``error`` as a refusal a site closes its own operation on (``REFUSALS``), else None."""
    refusal = refusal_of(error)
    return refusal if refusal is not None and refusal.outcome in REFUSALS else None


@dispatcher("propagate")
def handled_claim_kinds() -> frozenset[tuple[str, str]]:
    """The ``(plugin, kind)`` of every claim a registered hold check or run participant carries out."""
    registry = extensions()
    return frozenset(kind for item in (*registry.hold_checks, *registry.run_participants)
                     for kind in getattr(item, "claim_kinds", ()))


@dispatcher("propagate")
def require_handled_claims(claims) -> None:
    """UnhandledClaim when a claim's ``(plugin, kind)`` is carried out by no registered check or participant."""
    handled = handled_claim_kinds()
    unhandled = [claim for claim in claims if (claim.plugin, claim.kind) not in handled]
    if unhandled:
        raise UnhandledClaim("No registered hold check or run participant carries out the claim "
                             + ", ".join(f"{claim.plugin}/{claim.kind}" for claim in unhandled)
                             + "; nothing would act on it (agent.extensions.Claim)")


@dispatcher("propagate")
async def hold_locked(db, session, point: HoldPoint, *, lock: bool = False, claims=()) -> Any:
    """The first registered hold of ``session`` at ``point``, inside the caller's transaction; None when free."""
    for check in extensions().hold_checks:
        hold = await check.held_locked(db, session, point, lock=lock, claims=tuple(claims))
        if hold is not None:
            return hold
    return None


@dispatcher("propagate")
async def require_unheld_locked(db, session, point: HoldPoint, *, lock: bool = False, claims=()) -> None:
    """Every hold check at ``point`` in the caller's transaction; a held one raises its plugin's exception."""
    for check in extensions().hold_checks:
        await check.require_locked(db, session, point, lock=lock, claims=tuple(claims))


@dispatcher("propagate")
async def hold_of(session_id: str, user_id: str, point: HoldPoint) -> Any:
    """The first registered hold at ``point``, each check in its own transaction; None when free."""
    for check in extensions().hold_checks:
        hold = await check.held(session_id, user_id, point)
        if hold is not None:
            return hold
    return None


@dispatcher("propagate")
async def require_unheld(session_id: str, user_id: str, point: HoldPoint, *, abort=None) -> None:
    """Every hold check at ``point`` in its own transaction; a held one sets ``abort`` and raises."""
    for check in extensions().hold_checks:
        await check.require(session_id, user_id, point, abort=abort)


@dispatcher("propagate")
async def choose_agent(session, user_message_id: str) -> str | None:
    """step.pre: the first registered agent choice for this turn, or None to keep the turn's own agent."""
    for _hook, agent_for_turn in _defining(extensions().turn_hooks, "agent_for_turn"):
        agent = await agent_for_turn(session, user_message_id)
        if agent is not None:
            return agent
    return None


@dispatcher("propagate")
async def chat_route(session) -> ChatRoute | None:
    """The registered chat router's route for this conversation; None keeps the product route."""
    router = extensions().chat_router
    return None if router is None else await router.route(session)


@dispatcher("propagate")
async def follow_through_reminder(reply: StoppedReply) -> str | None:
    """turn.stopping: the first registered reminder for this stopped reply, or None."""
    for _hook, remind in _defining(extensions().turn_hooks, "reminder"):
        reminder = await remind(reply)
        if reminder is not None:
            return reminder
    return None


@dispatcher("propagate")
async def validate_request_context(messages, ctx) -> bool:
    """request: recheck each turn hook against this exact provider request prefix."""
    needs_recheck = False
    for _hook, check in _defining(extensions().turn_hooks, "validate_request"):
        if await check(messages, ctx):
            needs_recheck = True
    return needs_recheck


@dispatcher("propagate")
async def revision_fragments(last_user, ctx):
    for _hook, render in _defining(extensions().turn_hooks, "revision_fragment"):
        if fragment := await render(last_user, ctx):
            yield fragment


@dispatcher("open")
async def observe(fact: RunFinished | ApprovalWaiting | ApprovalResolved) -> None:
    """observe: tell every turn hook a fact that is already durable; a failure is logged, never raised.

    A run's end, an approval asked or its wait ended stand whatever a notice
    does: a notice that cannot be sent must not turn a finished turn into a
    failed one, nor stop a permission request's wait.
    """
    for hook, see in _defining(extensions().turn_hooks, "observe"):
        try:
            await see(fact)
        except Exception:
            log.exception("Turn hook failed to observe hook=%s fact=%s", _label(hook), type(fact).__name__)
