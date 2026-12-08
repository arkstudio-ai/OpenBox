"""Dispatch prompt sections, context sources and model metering."""
from __future__ import annotations

import asyncio
from typing import Any, Mapping, Sequence

from core.log import create_logger
from .contracts import (
    CONTEXT_FAILURE_SKIP, CONTEXT_FAILURE_STATUS, ContextStep, ContextTurn, FULL_HISTORY, Meter,
    PromptRequest, ReadScope, Settlement,
)
from .registry import dispatcher, extensions, require_installed
from .validation import _defining

log = create_logger("agent.extensions")


@dispatcher("declared")
async def render_prompt_sections(request: PromptRequest, *, start: int | None = None,
                                 stop: int | None = None) -> list[str]:
    """Registered sections with ``start <= order < stop``, by order then registration.

    A section that fails is skipped and logged and the prompt is still built,
    unless it is ``required``: then its exception reaches the caller.
    """
    chosen = [(section.order, index, section) for index, section in enumerate(extensions().prompt_sections)
              if (start is None or section.order >= start) and (stop is None or section.order < stop)]
    parts = []
    for _order, _index, section in sorted(chosen, key=lambda item: item[:2]):
        try:
            text = await section.render(request)
        except Exception as exc:
            if getattr(section, "required", False):
                raise
            log.warning("Prompt section skipped section=%s error_type=%s",
                        getattr(section, "name", type(section).__name__), type(exc).__name__)
            continue
        if text:
            parts.append(text)
    return parts


# ---------------------------------------------------------------------------
# Per-turn context: the kernel's call points (agent/loop.py, agent/inbox.py)
# ---------------------------------------------------------------------------


@dispatcher("open")
def claim_context(lease, batch) -> None:
    """A woken run claimed its input: sources may start the turn's work before the run starts.

    Only a head start: a source whose ``claimed`` fails is logged and skipped,
    the others still run, and its run does that work itself once it starts. The
    claimed input and its lease always reach the run (``agent.inbox``).
    """
    for source, claimed in _defining(extensions().context_sources, "claimed"):
        try:
            claimed(lease, batch)
        except Exception:
            log.exception("Context provider head start skipped provider=%s",
                          getattr(source, "name", type(source).__name__))


@dispatcher("propagate")
def open_context_runs(session_id: str) -> tuple:
    """``(source, run)`` for every source that contributes per turn, in registration order.

    When a source's ``open_run`` raises, the runs opened before it are closed
    and the exception reaches the caller: ``run_loop`` opens them inside its
    guarded section, so the run fails and releases what it holds.
    """
    runs = []
    try:
        for source, open_run in _defining(extensions().context_sources, "open_run"):
            runs.append((source, open_run(session_id)))
    except BaseException:
        close_context_runs(runs)
        raise
    return tuple(runs)


@dispatcher("declared")
def prefetch_context(runs: Sequence, turn: ContextTurn) -> None:
    """Let each source start the turn's work early, under its declared failure policy.

    A prefetch is only a head start: under ``skip`` or ``status`` its failure is
    logged and the source's ``contribute`` does the work itself, or fails
    there and the same policy applies. Under ``raise`` it reaches the run.
    """
    for provider, run in runs:
        try:
            run.prefetch(turn)
        except Exception as exc:
            log.warning("Context provider prefetch failed provider=%s policy=%s error_type=%s",
                        provider.name, provider.failure, type(exc).__name__)
            if provider.failure not in (CONTEXT_FAILURE_SKIP, CONTEXT_FAILURE_STATUS):
                raise


async def _contribution(provider, run, step: ContextStep):
    try:
        if provider.time_limit is None:
            return await run.contribute(step)
        return await asyncio.wait_for(run.contribute(step), provider.time_limit)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # the time limit included
        log.warning("Context provider failed provider=%s policy=%s error_type=%s",
                    provider.name, provider.failure, type(exc).__name__)
        if provider.failure == CONTEXT_FAILURE_SKIP:
            return None
        if provider.failure == CONTEXT_FAILURE_STATUS:
            return await run.unavailable(step, exc)
        raise


@dispatcher("declared")
async def gather_context(runs: Sequence, step: ContextStep) -> tuple:
    """Every source's contribution to this step, gathered concurrently, in registration order.

    Each source's failure policy applies to its own exception or time limit;
    an exception the policy lets through (``raise``, or ``unavailable`` failing)
    reaches the caller.
    """
    if not runs:
        return ()
    if len(runs) == 1:
        found = [await _contribution(*runs[0], step)]
    else:
        found = await asyncio.gather(*(_contribution(provider, run, step) for provider, run in runs))
    return tuple(contribution for contribution in found if contribution is not None)


@dispatcher("declared")
async def context_step_finished(runs: Sequence, step: ContextStep, message_id: str) -> None:
    """A step's assistant message is saved: each run that records steps does, in registration order.

    Each provider's failure policy applies: under ``raise`` the exception
    reaches the run; otherwise it is logged and the other runs still record.
    """
    for provider, run in runs:
        finished = getattr(run, "step_finished", None)
        if finished is None:
            continue
        try:
            await finished(step, message_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Context provider step record failed provider=%s policy=%s error_type=%s",
                        provider.name, provider.failure, type(exc).__name__)
            if provider.failure not in (CONTEXT_FAILURE_SKIP, CONTEXT_FAILURE_STATUS):
                raise


@dispatcher("open")
def close_context_runs(runs: Sequence) -> None:
    """End each source's run state; one failure never stops the rest or the run's own release."""
    for provider, run in runs:
        try:
            run.close()
        except Exception:
            log.exception("Context run not closed provider=%s", provider.name)


@dispatcher("propagate")
def context_read_scope(contributions: Sequence) -> ReadScope:
    """The step's read scope: full history only when every contribution allows it."""
    for contribution in contributions:
        scope = contribution.read_scope()
        if not scope.history:
            return scope
    return FULL_HISTORY


@dispatcher("propagate")
def context_isolated(session) -> bool:
    """Whether a registered isolation policy cuts this session off from the person's context."""
    return any(isolated(session) for _source, isolated in _defining(extensions().context_sources, "isolated"))


@dispatcher("propagate")
def withheld_tools(session) -> frozenset[str]:
    """Tool names and ids this session never gets under its persistent isolation policies."""
    withheld: frozenset[str] = frozenset()
    for source, isolated in _defining(extensions().context_sources, "isolated"):
        if isolated(session):
            withheld |= source.withheld
    return withheld


@dispatcher("closed")
def transient_operation(tool: Any, part: Mapping[str, Any]) -> str | None:
    """The transient read a tool part performed, or None.

    Only the declarations whose ``tool_ids`` hold ``tool`` are asked. One that
    fails counts as a transient read of that part (fail closed); the parts of
    tools it does not cover are never touched by its failure.
    """
    if not isinstance(tool, str):
        return None
    for declaration, read in _defining(extensions().context_sources, "operation"):
        if tool not in declaration.tool_ids:
            continue
        try:
            operation = read(tool, part)
        except Exception:
            log.exception("Transient output check failed declaration=%s tool=%s", declaration.name, tool)
            return "unknown"
        if operation:
            return operation
    return None


@dispatcher("propagate")
def guard_transient_part(part: dict, *, verified: bool) -> dict:
    """A request's copy of a history part after every transient-output guard."""
    for _source, guard in _defining(extensions().context_sources, "guard"):
        part = guard(part, verified=verified)
    return part


@dispatcher("propagate")
async def project_history(messages: list, *, ctx=None, session_id: str | None = None, user_id: str | None = None,
                          for_compaction: bool = False, projected=None) -> list:
    """A request's history after every history projection; unchanged when none is registered.

    ``projected(source_name, before, after)``, when given, hears in order of
    each message a source changed (matched by id), for the request record.
    """
    for source, project in _defining(extensions().context_sources, "project"):
        before = messages
        messages = await project(messages, ctx=ctx, session_id=session_id, user_id=user_id,
                                 for_compaction=for_compaction)
        if projected is not None and messages is not before:
            earlier = {message.id: message for message in before}
            for message in messages:
                prior = earlier.get(message.id)
                if prior is not message and prior != message:
                    projected(source.name, prior, message)
    return messages


@dispatcher("propagate")
def history_needs_refresh(messages: Sequence[Any], *, ctx=None) -> bool:
    """Whether a history projection must re-read its evidence close to dispatch."""
    return any(needs_refresh(messages, ctx=ctx)
               for _source, needs_refresh in _defining(extensions().context_sources, "needs_refresh"))


@dispatcher("propagate")
async def settle_participants_locked(db, settlement: Settlement) -> None:
    """Every settlement participant, in registration order, inside the caller's transaction."""
    from .inbox import apply_inbox_locked
    await apply_inbox_locked(db, settlement)


# ---------------------------------------------------------------------------
# Model call metering (agent/llm.py, agent/context_budget.py) and answer gates
# (question/question.py). An exception always reaches the caller unchanged.
# ---------------------------------------------------------------------------


@dispatcher("propagate")
async def start_model_meter(*, model_id: str, session_id: str | None, user_id: str | None,
                            message_id: str | None, kind: str) -> Meter | None:
    """The call's open meter, None when it is not metered; raises when the call is refused."""
    meter = require_installed("A model call").model_meter
    if meter is None:
        return None
    return await meter.start(model_id=model_id, session_id=session_id, user_id=user_id,
                             message_id=message_id, kind=kind)


@dispatcher("propagate")
def model_adapter(channel: str):
    """The adapter registered for ``channel``; None when none is (the built-in one then serves it)."""
    return extensions().model_adapters.get(channel)


@dispatcher("propagate")
def long_context_cutoff(model_id: str) -> int | None:
    meter = extensions().model_meter
    return None if meter is None else meter.long_context_cutoff(model_id)
