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
- after a settled, answered assistant turn (``roll_assistant_history``) and
  at the end of every run (``prune_after_run``).

``ContextPressure`` keeps the counters these decisions share across the
steps of one run. Behaviour is unchanged from the inline code it replaces
(4bb0d546:docs/kernel-refactor/core-split.md).
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

from agent.context.compaction import (
    STAGE_RESUME_ORIGIN,
    create_compaction,
    process_compaction,
    prune_tool_outputs,
)
from agent.context.budget import RequestPrefix
from agent.step_result import StepOutcome, StepResult
from bus import bus
from bus.events import SESSION_ERROR
from core.log import create_logger
from models.message import MessageWithParts, SessionStatus
from session.session import create_user_message, get_session, set_session_status, update_session_context

# The moved code keeps the logger it had in agent/loop.py.
log = create_logger("agent.loop")

# The personal assistant keeps one conversation for good. After an ordinary
# turn has answered, history beyond this many model-visible messages is folded
# into a rolling summary, keeping the newest turns verbatim, so the model
# surface each step projects stays bounded (PERSONAL_ASSISTANT_DESIGN_V2.md 8.6).
ASSISTANT_ROLLING_MESSAGES = 120
ASSISTANT_ROLLING_TAIL_TURNS = 8
ASSISTANT_ROLLING_TAIL_TOKENS = 16_000
ASSISTANT_ROLLING_SECONDS = 180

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
        self.stage_threshold: int | None = None
        # The request one step sizes while it freezes it (size_candidate).
        self.candidate_pruned = False
        self.candidate_prune_tokens: int | None = None
        self.candidate_observed = 0

    # -- decisions ---------------------------------------------------------

    def begin_step(self, model_id: str, *, stage_summary_allowed: bool) -> None:
        """Fix this step's optional stage-summary band for its model."""
        # Imported per call, as run_loop did: tests patch the module function.
        from agent.context.budget import stage_summary_threshold

        self.stage_threshold = (
            stage_summary_threshold(model_id)
            if self.config.auto and self.config.stage_summary and not self.stage_summary_paused
            and stage_summary_allowed
            else None
        )

    def needs_stage_summary(self, sized) -> bool:
        """Whether a sized request falls in the optional stage-summary band."""
        return (
            self.stage_threshold is not None and not self.stage_summary_paused
            and self.stage_threshold <= sized.input_tokens < sized.threshold
        )

    def wants_compaction(self, sized) -> bool:
        """Automatic compaction is on and the request is under pressure or in the band."""
        return self.config.auto and (sized.under_pressure or self.needs_stage_summary(sized))

    def retries_exhausted(self, stage_summary: bool) -> bool:
        """Proactive compaction failed more often than the configuration allows."""
        return not stage_summary and self.compact_fail_count >= self.config.max_retries + 1

    def reset_compaction_failures(self) -> None:
        """The request fits: proactive compaction starts its failure count afresh."""
        self.compact_fail_count = 0

    def begin_candidate(self, observed: int) -> None:
        """A new step's request is about to be frozen; it starts from ``observed``."""
        self.candidate_pruned = False
        self.candidate_prune_tokens = None
        self.candidate_observed = observed

    def count_provider_compaction(self, finish_reason: str, *, candidate_compaction: bool) -> bool:
        """Count a provider-requested compaction; True once too many came in a row."""
        if finish_reason == "compact":
            if not candidate_compaction:
                self.provider_compact_fail_count += 1
            return self.provider_compact_fail_count >= MAX_PROVIDER_COMPACTIONS
        self.provider_compact_fail_count = 0
        return False

    # -- before a step: the request sized up front -------------------------

    async def size_preflight(
        self,
        *,
        model_id: str,
        messages: list[dict],
        prefix: RequestPrefix,
        observed: int,
        may_prune: bool,
        rebuild: Callable[[], Awaitable[list[dict]]],
    ) -> tuple[Any, list[dict]]:
        """Price a request, pruning old tool output once when it is under pressure.

        ``rebuild`` reloads the surface after pruning and returns the new
        messages. Returns the budget (never below the ``observed`` usage, less
        what pruning saved) and the messages it was measured on; the context
        size is reported to the Session.
        """
        from agent.context.budget import measure_request

        raw_budget = await asyncio.to_thread(measure_request, model_id, messages, prefix)
        budget = replace(raw_budget, input_tokens=max(raw_budget.input_tokens, observed))

        if may_prune and self.config.auto and budget.under_pressure:
            await prune_tool_outputs(self.session_id, user_id=self.user_id, aggressive=True,
                                     run_fence=self.run_fence)
            messages = await rebuild()
            after_prune = await asyncio.to_thread(measure_request, model_id, messages, prefix)
            saved = max(0, raw_budget.input_tokens - after_prune.input_tokens)
            budget = replace(after_prune, input_tokens=max(after_prune.input_tokens, observed - saved))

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
        """
        from agent.context.budget import measure_request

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
        if not stage_summary:
            self.compact_fail_count += 1
        if not pending:
            request = await create_compaction(
                self.session_id, auto=auto, user_id=self.user_id, messages=msgs,
                model_id=model_id, run_fence=self.run_fence,
                stage_summary=stage_summary,
            )
            if request is None:
                if stage_summary:
                    self.stage_summary_paused = True
                    return COMPACTION_NEXT_STEP
                raise RuntimeError("Could not create compaction request")
            msgs = await reload_messages()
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
        if stage_summary and (compact_result != "continue"
                              or self.stage_threshold is not None and after_budget.input_tokens >= self.stage_threshold):
            self.stage_summary_paused = True
            if compact_result != "continue":
                await create_user_message(
                    session_id=self.session_id, user_id=self.user_id, agent=resume_agent,
                    text="The optional stage summary was skipped. Continue the current task using the original context.",
                    model=model_id, variant=resume_variant, synthetic=True,
                    origin="system_recovery", origin_ref={"entrypoint": STAGE_RESUME_ORIGIN},
                    run_fence=self.run_fence,
                )
        if compact_result == "continue" or stage_summary:
            return COMPACTION_NEXT_STEP  # Next iteration remeasures the actual next request.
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
        from agent.context.budget import measure_request

        measured = await asyncio.to_thread(
            measure_request, model_id, messages, prefix,
        )
        if self.candidate_prune_tokens is not None:
            saved = max(0, self.candidate_prune_tokens - measured.input_tokens)
            self.candidate_observed = max(0, self.candidate_observed - saved)
            self.candidate_prune_tokens = None
        sized = replace(measured, input_tokens=max(measured.input_tokens, self.candidate_observed))
        if self.config.auto and sized.under_pressure and not self.candidate_pruned:
            await prune_tool_outputs(self.session_id, user_id=self.user_id, aggressive=True, run_fence=self.run_fence)
            self.candidate_pruned, self.candidate_prune_tokens = True, measured.input_tokens
            return CANDIDATE_PRUNED
        await update_session_context(self.session_id, context=sized.input_tokens,
            limit=sized.context_limit, user_id=self.user_id)
        stage_summary = self.needs_stage_summary(sized)
        if self.config.auto and (sized.under_pressure or stage_summary):
            if self.retries_exhausted(stage_summary):
                return CANDIDATE_EXHAUSTED
            request = await create_compaction(self.session_id, auto=True, user_id=self.user_id,
                messages=surface_messages, model_id=model_id, run_fence=self.run_fence,
                stage_summary=stage_summary)
            if request is not None:
                return CANDIDATE_COMPACT
            if not stage_summary:
                raise RuntimeError("Could not create compaction request")
            self.stage_summary_paused = True
        self.compact_fail_count = 0
        return CANDIDATE_READY

    # -- just before dispatch ----------------------------------------------

    async def check_dispatch(
        self,
        prepared,
        *,
        model_id: str,
        load_messages: Callable[[], Awaitable[list[MessageWithParts]]],
    ) -> tuple[Any, StepResult | None, bool]:
        """Measure the frozen request once more before it is sent.

        Returns ``(budget, result, stage_summary)``: ``result`` is None to
        dispatch, or the step's COMPACT / ERROR result when a compaction was
        created (or could not be) instead.
        """
        from agent.context.budget import measure_request

        final_budget = await asyncio.to_thread(
            measure_request, prepared.model_id, prepared.llm_messages,
            RequestPrefix(system=prepared.system, tools=prepared.tools,
                          variant=prepared.user_variant,
                          cache_key=prepared.prompt_cache_key,
                          native_plan=prepared.native_plan),
        )
        stage_summary = self.needs_stage_summary(final_budget)
        if self.config.auto and (final_budget.under_pressure or stage_summary):
            request = await create_compaction(
                self.session_id, auto=True, user_id=self.user_id,
                messages=list(await load_messages()), model_id=model_id, run_fence=self.run_fence,
                stage_summary=stage_summary,
            )
            if request is not None:
                return final_budget, StepResult(outcome=StepOutcome.COMPACT, finish_reason="compact"), stage_summary
            if not stage_summary:
                return final_budget, StepResult(outcome=StepOutcome.ERROR, error="Could not create compaction request",
                                                error_code="COMPACTION_FAILED"), stage_summary
            self.stage_summary_paused = True
        return final_budget, None, stage_summary

    # -- after the run -----------------------------------------------------

    async def prune_after_run(self) -> None:
        """Prune old tool output once the run's steps are done."""
        await prune_tool_outputs(
            self.session_id,
            user_id=self.user_id,
            run_fence=self.run_fence,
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


async def roll_assistant_history(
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
    """After a settled, answered ordinary assistant turn, fold old history.

    The summary has its own deadline; the user's Stop ends it early, and so
    does input that arrives meanwhile. ``budget`` is the assistant budget's
    context variable, cleared while this maintenance runs; ``instructions``
    are the assistant's summary rules. The caller keeps the error policy.
    """
    messages = await load_messages()
    if len(messages) <= ASSISTANT_ROLLING_MESSAGES:
        return
    from agent.context.compaction import input_waiting, rolling_summary_due
    if not await rolling_summary_due(session_id, user_id):
        return
    # Not "auto": no continuation input follows the summary.
    request = await create_compaction(
        session_id, auto=False, user_id=user_id, messages=list(messages),
        model_id=model_id, run_fence=run_fence, tail_turns=ASSISTANT_ROLLING_TAIL_TURNS,
        preserve_tokens=ASSISTANT_ROLLING_TAIL_TOKENS,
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

    relay = asyncio.create_task(relay_stop())
    yielding = asyncio.create_task(yield_to_input())
    deadline = asyncio.get_running_loop().call_later(ASSISTANT_ROLLING_SECONDS, stop.set)
    # Maintenance, not the settled turn's budget.
    budget_token = budget.set(None)
    current = await get_session(session_id, user_id=user_id)
    previous = current.status if current is not None else SessionStatus.IDLE
    try:
        await set_session_status(session_id, SessionStatus.COMPACTING, user_id=user_id,
                                 generation=generation, run_fence=run_fence)
        await process_compaction(
            session_id, list(messages), model_id, auto=False, user_id=user_id,
            run_fence=run_fence, prefix=prefix, build_messages=build_messages,
            abort=stop, notify=False, instructions=instructions,
        )
    finally:
        budget.reset(budget_token)
        deadline.cancel()
        relay.cancel()
        yielding.cancel()
        await set_session_status(session_id, previous, user_id=user_id,
                                 generation=generation, run_fence=run_fence)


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
