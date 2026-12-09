"""Compaction and pruning orchestration of a run: when to prune, when to compact.

``agent/compaction.py`` does the work (pruning tool output, creating and
processing a compaction). This module decides when, at every point where a
run looks at its context size, which used to be spread over ``run_loop``:

- before a step whose request is sized up front (``size_preflight``, then
  ``compact_for_step`` when the request is under pressure, inside the
  stage-summary band, or a compaction was asked for);
- while the request a step will send is frozen (``size_candidate``);
- just before that request is dispatched (``check_dispatch``);
- when the provider reports that the context overflowed
  (``compact_after_overflow``, from ``process_step``), and after a provider
  asked for compaction itself (``count_provider_compaction``);
- after a settled, answered turn of a kind that rolls its history
  (``roll_history``, the kind's ``RollingSummary``) and
  at the end of every run (``prune_after_run``).

``ContextPressure`` keeps the counters these decisions share across the
steps of one run (4bb0d546:docs/kernel-refactor/core-split.md). The three
sizing points ask for a compaction through ``maybe_compact``, and
``compact_for_step`` runs every compaction with one failure policy: a failed
pressure compaction whose request still fits the window is logged and the turn
goes on with its original context; one the provider's overflow asked for ends
the turn.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

from agent.context.compaction import (
    create_compaction,
    process_compaction,
    prune_tool_outputs,
)
from agent.context.budget import AttemptMeasurement, ContextBudget, RequestPrefix, measure_request
from agent.extensions import RollingSummary
from agent.step_result import StepOutcome, StepResult
from agent.turn_state import COMPACTION_RESUME_ORIGIN, STAGE_RESUME_ORIGIN
from bus import bus
from bus.events import SESSION_ERROR
from core.log import create_logger
from models.message import MessageWithParts, SessionStatus, TokenUsage
from session.session import create_user_message, get_session, set_session_status, update_session_context

# The moved code keeps the logger it had in agent/loop.py.
log = create_logger("agent.loop")

#: Provider-requested compactions in a row before the step ends as an error.
MAX_PROVIDER_COMPACTIONS = 3

#: ``size_candidate`` results the caller turns into its own control flow.
CANDIDATE_READY = "ready"
CANDIDATE_PRUNED = "pruned"              # reload the candidate and size it again
CANDIDATE_COMPACT = "compact"            # a compaction was created; dispatch nothing
CANDIDATE_EXHAUSTED = "exhausted"        # still over budget after the allowed compactions

#: ``compact_for_step`` results.
COMPACTION_EXHAUSTED = "exhausted"       # the run fails; SESSION_ERROR is published
COMPACTION_NEXT_STEP = "next_step"       # measure the next request again
COMPACTION_STOP = "stop"                 # the turn ends (aborted, or compaction finished it)

#: ``maybe_compact`` results.
COMPACT_NOT_NEEDED = "not_needed"        # send the request as it is
COMPACT_REQUESTED = "requested"          # a compaction request was written; the next step runs it
COMPACT_EXHAUSTED = "exhausted"          # still over budget after the allowed compactions
COMPACT_UNAVAILABLE = "unavailable"      # nothing to compact, and the request does not fit the window

PRESSURE_FAILED_NOTE = "Context compaction failed. Continue the current task using the original context."
STAGE_SKIPPED_NOTE = "The optional stage summary was skipped. Continue the current task using the original context."


class ContextPressure:
    """The compaction state of one run, shared by its steps.

    ``config`` is the run's ``config.compaction``; it is read when a
    decision is made, so it behaves as the inline code did.
    """

    def __init__(self, config, *, session_id: str, user_id: str, run_fence, generation: int):
        self.config = config
        self.session_id = session_id
        self.user_id = user_id
        self.run_fence = run_fence
        self.generation = generation
        self.compact_fail_count = 0          # consecutive proactive compaction failures
        self.provider_compact_fail_count = 0
        self.stage_summary_paused = False
        # A pressure compaction failed while the request still fit the window:
        # for the rest of the run only a request over the window compacts.
        self.pressure_paused = False
        # The sized request that asked for the pending compaction; None when a
        # provider overflow (compact_after_overflow) or a manual request did.
        self.pressure_requested: ContextBudget | None = None
        self.stage_threshold: int | None = None
        # The request one step sizes while it freezes it (size_candidate).
        self.candidate_pruned = False
        self.previous_usage: TokenUsage | None = None
        self.measurement = AttemptMeasurement()

    # -- decisions ---------------------------------------------------------

    def begin_step(self, model_id: str, *, stage_summary_allowed: bool, previous_usage: TokenUsage | None) -> None:
        """Fix this step's optional stage-summary band for its model."""
        # Imported per call, as run_loop did: tests patch the module function.
        from agent.context.budget import stage_summary_threshold

        self.previous_usage = previous_usage
        self.measurement.last = None
        self.candidate_pruned = False
        self.stage_threshold = (
            stage_summary_threshold(model_id)
            if self.config.auto and self.config.stage_summary and not self.stage_summary_paused
            and stage_summary_allowed
            else None
        )

    async def _measure(self, model_id: str, messages: list[dict], prefix: RequestPrefix) -> ContextBudget:
        return await asyncio.to_thread(measure_request, model_id, messages, prefix,
                                       previous_usage=self.previous_usage, memo=self.measurement)

    def needs_stage_summary(self, sized) -> bool:
        """Whether a sized request falls in the optional stage-summary band."""
        return (
            self.stage_threshold is not None and not self.stage_summary_paused
            and self.stage_threshold <= sized.input_tokens < sized.threshold
        )

    def wants_compaction(self, sized) -> bool:
        """Automatic compaction is on and the request is under pressure or in the band."""
        if not self.config.auto:
            return False
        if self.pressure_paused:
            return not sized.fits_window
        return sized.under_pressure or self.needs_stage_summary(sized)

    def retries_exhausted(self, stage_summary: bool) -> bool:
        """Proactive compaction failed more often than the configuration allows."""
        return not stage_summary and self.compact_fail_count >= self.config.max_retries + 1

    def reset_compaction_failures(self) -> None:
        """The request fits: proactive compaction starts its failure count afresh."""
        self.compact_fail_count = 0

    def count_provider_compaction(self, finish_reason: str, *, candidate_compaction: bool) -> bool:
        """Count a provider-requested compaction; True once too many came in a row."""
        if finish_reason == "compact":
            if not candidate_compaction:
                self.provider_compact_fail_count += 1
            return self.provider_compact_fail_count >= MAX_PROVIDER_COMPACTIONS
        self.provider_compact_fail_count = 0
        return False

    async def maybe_compact(self, sized, *, reason: str, model_id: str, messages: list) -> str:
        """Ask for a compaction when a sized request needs one: the decision of all three sizing points.

        ``reason`` names the sizing point for the log. A compaction that cannot
        even be requested (nothing to summarize) is a failed one: the request
        goes as it is while it fits the window.
        """
        if not self.wants_compaction(sized):
            return COMPACT_NOT_NEEDED
        stage_summary = self.needs_stage_summary(sized)
        if self.retries_exhausted(stage_summary):
            return COMPACT_EXHAUSTED
        request = await create_compaction(
            self.session_id, auto=True, user_id=self.user_id, messages=messages,
            model_id=model_id, run_fence=self.run_fence, stage_summary=stage_summary,
        )
        if request is not None:
            self.pressure_requested = sized
            return COMPACT_REQUESTED
        if stage_summary:
            self.stage_summary_paused = True
            return COMPACT_NOT_NEEDED
        if not sized.fits_window:
            return COMPACT_UNAVAILABLE
        log.warning("Session %s: no compaction could be requested at %s sizing (%s of %s tokens); "
                    "continuing without one", self.session_id, reason, sized.input_tokens, sized.context_limit)
        self.pressure_paused = True
        return COMPACT_NOT_NEEDED

    # -- before a step: the request sized up front -------------------------

    async def size_preflight(
        self,
        *,
        model_id: str,
        messages: list[dict],
        prefix: RequestPrefix,
        may_prune: bool,
        rebuild: Callable[[], Awaitable[list[dict]]],
    ) -> tuple[Any, list[dict]]:
        """Price a request, pruning old tool output once when it is under pressure.

        ``rebuild`` reloads the surface after pruning and returns the new
        messages. Each projection is measured against the same prior request
        anchor, including the projection rebuilt after pruning.
        """
        budget = await self._measure(model_id, messages, prefix)

        if may_prune and self.config.auto and budget.under_pressure:
            await prune_tool_outputs(self.session_id, user_id=self.user_id, aggressive=True,
                                     run_fence=self.run_fence)
            messages = await rebuild()
            budget = await self._measure(model_id, messages, prefix)

        await update_session_context(
            self.session_id, context=budget.input_tokens, limit=budget.context_limit, user_id=self.user_id,
        )
        return budget, messages

    async def compact_for_step(
        self,
        *,
        budget,
        pending,
        msgs: list[MessageWithParts],
        model_id: str,
        prefix: RequestPrefix,
        instructions: str | None,
        abort: asyncio.Event,
        assert_current: Callable[[], Awaitable[None]],
        build_messages: Callable[[list], Awaitable[list[dict]]],
        reload_messages: Callable[[], Awaitable[list[MessageWithParts]]],
        load_messages: Callable[[], Awaitable[list[MessageWithParts]]],
        after_compaction: Callable[[], Awaitable[None]],
        resume_agent: str,
        resume_variant: str | None,
    ) -> str:
        """Compact before the next step: an asked-for compaction, or pressure.

        ``pending`` is the (message, part) of a compaction already asked for,
        or None. ``reload_messages`` reloads the run's surface after a new
        compaction request; ``load_messages`` reads the surface the summary
        produced, for remeasuring; ``after_compaction`` runs once the Session
        is busy again (the loop's step trace).

        A failed pressure compaction whose request still fits the window is
        logged and the turn goes on with its original context; a failed one
        the provider asked for (it reported an overflow) ends the turn.
        """
        auto = True
        stage_summary = budget is not None and self.needs_stage_summary(budget)
        if pending:
            part = pending[1]
            auto = part.get("auto", True) if isinstance(part, dict) else part.auto
            stage_summary = part.get("stage_summary", False) if isinstance(part, dict) else part.stage_summary
        if self.retries_exhausted(stage_summary):
            bus.publish(SESSION_ERROR, {
                "userId": self.user_id, "sessionId": self.session_id, "generation": self.generation,
                "error": {"code": "COMPACTION_FAILED", "message": "Context remains above the configured budget after compaction."},
            })
            return COMPACTION_EXHAUSTED
        if not pending:
            requested = await self.maybe_compact(budget, reason="preflight", model_id=model_id, messages=msgs)
            if requested == COMPACT_UNAVAILABLE:
                raise RuntimeError("Could not create compaction request")
            if requested != COMPACT_REQUESTED:
                return COMPACTION_NEXT_STEP
            msgs = await reload_messages()
        sized, self.pressure_requested = self.pressure_requested, None
        if not stage_summary:
            self.compact_fail_count += 1
        await set_session_status(self.session_id, SessionStatus.COMPACTING, user_id=self.user_id,
                                 generation=self.generation, run_fence=self.run_fence)
        compact_result = await process_compaction(
            self.session_id, msgs, model_id, auto=auto, user_id=self.user_id, run_fence=self.run_fence,
            prefix=prefix, build_messages=build_messages, abort=abort,
            instructions=instructions,
        )
        await assert_current()
        if abort.is_set():
            return COMPACTION_STOP
        after_messages = await build_messages(await load_messages())
        after_budget = await asyncio.to_thread(measure_request, model_id, after_messages, prefix)
        await update_session_context(self.session_id, context=after_budget.input_tokens,
                                     limit=after_budget.context_limit, user_id=self.user_id)
        await set_session_status(self.session_id, SessionStatus.BUSY, user_id=self.user_id,
                                 generation=self.generation, run_fence=self.run_fence)
        await after_compaction()

        async def resume(text: str, entrypoint: str) -> None:
            await create_user_message(
                session_id=self.session_id, user_id=self.user_id, agent=resume_agent, text=text,
                model=model_id, variant=resume_variant, synthetic=True,
                origin="system_recovery", origin_ref={"entrypoint": entrypoint}, run_fence=self.run_fence,
            )

        if stage_summary and (compact_result != "continue"
                              or self.stage_threshold is not None and after_budget.input_tokens >= self.stage_threshold):
            self.stage_summary_paused = True
            if compact_result != "continue":
                await resume(STAGE_SKIPPED_NOTE, STAGE_RESUME_ORIGIN)
        if compact_result == "continue" or stage_summary:
            return COMPACTION_NEXT_STEP  # Next iteration remeasures the actual next request.
        # "stop" from an automatic compaction is a failed summary; an
        # interrupted one ("interrupted") ends the turn as Stop does. A failed
        # summary leaves the context as the sizing that asked for it saw it.
        if auto and sized is not None and compact_result == "stop" and sized.fits_window:
            log.warning("Session %s: compaction failed with the request at %s of %s tokens; "
                        "continuing the turn without it", self.session_id, sized.input_tokens, sized.context_limit)
            self.pressure_paused = True
            await resume(PRESSURE_FAILED_NOTE, COMPACTION_RESUME_ORIGIN)
            return COMPACTION_NEXT_STEP
        return COMPACTION_STOP

    # -- while the step's request is frozen --------------------------------

    async def size_candidate(
        self,
        *,
        model_id: str,
        messages: list[dict],
        prefix: RequestPrefix,
        surface_messages: list[MessageWithParts],
    ) -> str:
        """Size the request being frozen; prune once, or create a compaction.

        Returns ``CANDIDATE_READY`` to go on, ``CANDIDATE_PRUNED`` after
        pruning (rebuild the candidate), ``CANDIDATE_COMPACT`` when a
        compaction was created instead, or ``CANDIDATE_EXHAUSTED``.
        """
        sized = await self._measure(model_id, messages, prefix)
        if self.config.auto and sized.under_pressure and not self.candidate_pruned:
            await prune_tool_outputs(self.session_id, user_id=self.user_id, aggressive=True, run_fence=self.run_fence)
            self.candidate_pruned = True
            return CANDIDATE_PRUNED
        await update_session_context(self.session_id, context=sized.input_tokens,
            limit=sized.context_limit, user_id=self.user_id)
        requested = await self.maybe_compact(sized, reason="candidate", model_id=model_id,
                                             messages=surface_messages)
        if requested == COMPACT_EXHAUSTED:
            return CANDIDATE_EXHAUSTED
        if requested == COMPACT_REQUESTED:
            return CANDIDATE_COMPACT
        if requested == COMPACT_UNAVAILABLE:
            raise RuntimeError("Could not create compaction request")
        self.compact_fail_count = 0
        return CANDIDATE_READY

    # -- just before dispatch ----------------------------------------------

    async def check_dispatch(
        self,
        prepared,
        *,
        prefix: RequestPrefix,
        load_messages: Callable[[], Awaitable[list[MessageWithParts]]],
    ) -> tuple[Any, StepResult | None, bool]:
        """Apply the current limits to the final, authorized provider request.

        Returns ``(budget, result, stage_summary)``: ``result`` is None to
        dispatch, or the step's COMPACT / ERROR result when a compaction was
        created (or could not be) instead.
        """
        final_budget = await self._measure(
            prepared.model_id, prepared.llm_messages,
            replace(prefix, system=prepared.system, tools=prepared.tools,
                          variant=prepared.user_variant,
                          cache_key=prepared.prompt_cache_key,
                          native_plan=prepared.native_plan, tool_choice=prepared.tool_choice),
        )
        self.measurement.last = None  # A transport retry has its own admission and estimate.
        stage_summary = self.needs_stage_summary(final_budget)
        if not self.wants_compaction(final_budget):
            return final_budget, None, stage_summary
        requested = await self.maybe_compact(final_budget, reason="dispatch", model_id=prepared.model_id,
                                             messages=list(await load_messages()))
        if requested == COMPACT_REQUESTED:
            return final_budget, StepResult(outcome=StepOutcome.COMPACT, finish_reason="compact"), stage_summary
        if requested == COMPACT_NOT_NEEDED:
            return final_budget, None, stage_summary
        if requested == COMPACT_EXHAUSTED:
            return final_budget, StepResult(outcome=StepOutcome.ERROR, error_code="COMPACTION_FAILED",
                error="Context remains above the configured budget after compaction."), stage_summary
        return final_budget, StepResult(outcome=StepOutcome.ERROR, error="Could not create compaction request",
                                        error_code="COMPACTION_FAILED"), stage_summary

    # -- after the run -----------------------------------------------------

    async def prune_after_run(self, surface=None) -> None:
        """Prune old tool output once the run's steps are done, from ``surface`` when the caller just read it."""
        await prune_tool_outputs(
            self.session_id,
            user_id=self.user_id,
            run_fence=self.run_fence,
            surface=surface,
        )


async def compact_after_overflow(
    session_id: str,
    *,
    user_id: str,
    model_id: str,
    run_fence,
    messages: list[MessageWithParts],
) -> None:
    """The provider rejected the request as too large: ask for a compaction.

    The step then ends as ``compact``; the next step runs the compaction
    (``compact_for_step`` with the pending request).
    """
    await create_compaction(session_id, auto=True, user_id=user_id,
                            messages=messages,
                            model_id=model_id,
                            run_fence=run_fence)


async def roll_history(
    plan: RollingSummary,
    *,
    session_id: str,
    user_id: str,
    run_fence,
    generation: int,
    model_id: str,
    prefix: RequestPrefix,
    build_messages: Callable[[list], Awaitable[list[dict]]],
    load_messages: Callable[[], Awaitable[list[MessageWithParts]]],
    abort: asyncio.Event,
    budget: ContextVar,
    instructions: str,
) -> None:
    """After a settled, answered ordinary turn, fold old history as the kind's ``plan`` says.

    The summary has its own deadline; the user's Stop ends it early, and so
    does input that arrives meanwhile. ``budget`` is the kind's turn budget
    context variable, cleared while this maintenance runs; ``instructions``
    are the kind's summary rules. The caller keeps the error policy.
    """
    messages = await load_messages()
    if len(messages) <= plan.messages:
        return
    if not await rolling_summary_due(session_id, user_id, retry_minutes=plan.retry_minutes):
        return
    current = await get_session(session_id, user_id=user_id)
    previous = current.status if current is not None else SessionStatus.IDLE
    # Not "auto": no continuation input follows the summary.
    request = await create_compaction(
        session_id, auto=False, user_id=user_id, messages=list(messages),
        model_id=model_id, run_fence=run_fence, tail_turns=plan.tail_turns,
        preserve_tokens=plan.tail_tokens,
    )
    if request is None:
        return
    messages = await load_messages()
    stop = asyncio.Event()

    async def relay_stop():
        await abort.wait()
        stop.set()

    async def yield_to_input():
        # Whatever the user says while this runs waits behind it: stop and let it through.
        from db.base import get_db_session
        while not stop.is_set():
            await asyncio.sleep(2)
            try:
                async with get_db_session() as db:
                    if await input_waiting(db, session_id, user_id):
                        log.info("Rolling summary yields to waiting input for session %s", session_id)
                        stop.set()
            except Exception:
                pass

    await set_session_status(session_id, SessionStatus.COMPACTING, user_id=user_id,
                             generation=generation, run_fence=run_fence)
    monitors = []
    deadline = asyncio.get_running_loop().call_later(plan.seconds, stop.set)
    budget_token = budget.set(None)
    try:
        monitors.append(asyncio.create_task(relay_stop()))
        monitors.append(asyncio.create_task(yield_to_input()))
        await process_compaction(
            session_id, list(messages), model_id, auto=False, user_id=user_id,
            run_fence=run_fence, prefix=prefix, build_messages=build_messages,
            abort=stop, notify=False, instructions=instructions,
        )
    finally:
        budget.reset(budget_token)
        deadline.cancel()
        for task in monitors:
            task.cancel()
        try:
            await asyncio.gather(*monitors, return_exceptions=True)
        finally:
            await set_session_status(session_id, previous, user_id=user_id,
                                     generation=generation, run_fence=run_fence)


async def rolling_summary_due(session_id: str, user_id: str, *, retry_minutes: int) -> bool:
    """Whether a rolling summary should run now.

    It holds the conversation's run while it works, so everything the user
    says meanwhile waits behind it. Input already waiting goes first (the next
    quiet turn summarises), and an attempt that was cut short is not repeated
    for ``retry_minutes``.
    """
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.message import Message
    async with get_db_session() as db:
        if await input_waiting(db, session_id, user_id):
            return False
        last = (await db.execute(select(Message.finish, Message.created_at).where(
            Message.session_id == session_id, Message.user_id == user_id, Message.role == "assistant",
            Message.agent == "compaction").order_by(Message.created_at.desc()).limit(1))).first()
    if last is None or last.finish == "stop":
        return True
    created = last.created_at if last.created_at.tzinfo else last.created_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created > timedelta(minutes=retry_minutes)


async def input_waiting(db, session_id: str, user_id: str) -> bool:
    """Whether accepted input waits for this session's next turn."""
    from sqlalchemy import select
    from db.models.agent_inbox import AgentInboxItem
    return (await db.execute(select(AgentInboxItem.id).where(
        AgentInboxItem.session_id == session_id, AgentInboxItem.user_id == user_id,
        AgentInboxItem.state == "accepted").limit(1))).scalar_one_or_none() is not None


def _find_pending_compaction(msgs: list[MessageWithParts]) -> tuple | None:
    """Scan messages for a pending compaction part that needs processing.

    Returns (message, compaction_part_dict) or None.
    Checks the last user message for a compaction part without a completed
    summary response from the assistant.
    """
    if not msgs:
        return None

    # Walk backwards to find the last user message with a compaction part
    for msg in reversed(msgs):
        role = msg.role if isinstance(msg.role, str) else msg.role.value
        if role != "user":
            continue

        for part in (msg.parts or []):
            p = part if isinstance(part, dict) else (part.model_dump() if hasattr(part, "model_dump") else {})
            if isinstance(p, dict) and p.get("type") == "compaction":
                # Check if there's already a completed summary after this message
                found_msg = False
                for m2 in msgs:
                    if m2.id == msg.id:
                        found_msg = True
                        continue
                    if found_msg:
                        r2 = m2.role if isinstance(m2.role, str) else m2.role.value
                        if r2 == "assistant" and m2.summary:
                            return None  # Already processed
                return (msg, p)
        break  # Only check the last user message

    return None
