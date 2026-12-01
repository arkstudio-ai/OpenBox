"""Attempt and time budgets for all transport retries of one persisted step."""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import replace

from agent.model.retry import is_context_overflow, is_retryable, retry_delay
from agent.step_result import StepOutcome, StepResult
from agent.timing import span as latency_span

# A provider can accept a request, stream part of the answer and then fail
# with a transient error (measured 2026-11-17 on MiniMax via Bailian: HTTP 200,
# 2-4k output tokens, then "Internal server error. Please retry your request.").
# Tools only run after the stream has finished, so such a response has caused
# no side effects yet: the step withdraws its partial output and asks again,
# at most this many times, before the failure is allowed to end the run.
MAX_STREAM_REPLAYS = 2
#: Provider events that persist provider-side state the moment they arrive.
#: A response that carried one is never replayed.
_REPLAY_UNSAFE_EVENTS = frozenset({
    "native_search_started", "native_search_result", "native_tool_revealed", "finish",
})


async def run_provider_attempts(
    attempt,
    on_retry,
    *,
    max_retries: int,
    sleep=asyncio.sleep,
    delay_for=retry_delay,
    abort: asyncio.Event | None = None,
    before_attempt=None,
    retry_window_seconds: float = 180.0,
    stop_for: Callable[[Exception], StepResult | None] | None = None,
):
    """Retry one *persisted* Assistant step without creating retry ghosts.

    ``attempt`` runs the step once and returns its ``StepResult``; only a
    ``RETRY`` outcome is retried. ``on_retry`` is the durable/UI checkpoint
    awaited before each backoff. ``stop_for`` maps an exception raised by
    ``before_attempt`` or ``attempt`` to the result that ends the attempts;
    when it returns None (or is not given) the exception propagates.
    Returns ``(result, retries)``.
    """
    retries = interrupted_retries = 0
    started = time.monotonic()
    while True:
        if abort is not None and abort.is_set():
            return StepResult(
                outcome=StepOutcome.CONTINUE,
                finish_reason="aborted",
            ), retries
        try:
            if before_attempt is not None:
                await before_attempt()
            attempt_started = time.monotonic()
            result = await attempt()
        except Exception as exc:
            stopped = stop_for(exc) if stop_for is not None else None
            if stopped is None:
                raise
            return stopped, retries
        if result.interrupted and interrupted_retries >= MAX_STREAM_REPLAYS:
            return replace(result, outcome=StepOutcome.ERROR), retries
        if result.outcome is not StepOutcome.RETRY or retries >= max_retries:
            return result, retries
        if result.interrupted:
            # A productive stream is eligible for bounded replay even when it ran longer than the outage budget.
            started += time.monotonic() - attempt_started
        delay = delay_for(retries + 1, getattr(result, "retry_error", None))
        # An unreachable gateway must not keep a step retrying for many
        # minutes. Preserve its failure and completed tools for a later retry.
        if time.monotonic() - started + delay >= retry_window_seconds:
            return result, retries
        retries += 1
        if result.interrupted:
            interrupted_retries += 1
        await on_retry(retries, max_retries, delay, result)
        # Backoff is application-controlled waiting, not model/network IO.
        # Keep it in internal_ms, but expose it separately from active work.
        with latency_span("provider.retry_backoff"):
            if abort is None:
                await sleep(delay)
                continue

            # Stop must interrupt even a long server-supplied Retry-After. The
            # next provider request is fenced again at the top of this loop, so a
            # takeover that wins while sleeping cannot dispatch a stale request.
            sleep_task = asyncio.create_task(sleep(delay))
            abort_task = asyncio.create_task(abort.wait())
            try:
                done, _ = await asyncio.wait(
                    {sleep_task, abort_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if abort_task in done and abort.is_set():
                    return StepResult(
                        outcome=StepOutcome.CONTINUE,
                        finish_reason="aborted",
                    ), retries
                await sleep_task
            finally:
                for task in (sleep_task, abort_task):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(sleep_task, abort_task, return_exceptions=True)


class InterruptedStream(Exception):
    """A transient transport failure after provisional output, before any irreversible event."""

    def __init__(self, error: Exception, usage: dict | None = None):
        super().__init__(str(error))
        self.error = error
        self.usage = usage


async def provider_events(stream: AsyncIterator[dict]) -> AsyncIterator[dict]:
    """Read one stream. Only transport failures can request a replay of provisional parts."""
    progressed = False
    safe = True

    def interrupted(error: Exception) -> bool:
        return progressed and safe and not is_context_overflow(str(error)) and bool(is_retryable(error))

    async with aclosing(stream):
        while True:
            try:
                event = await anext(stream)
            except StopAsyncIteration:
                return
            except Exception as error:
                if interrupted(error):
                    raise InterruptedStream(error) from error
                raise
            kind = event["type"]
            if kind == "error":
                error = event["error"]
                if interrupted(error):
                    raise InterruptedStream(error, event.get("usage")) from error
            else:
                progressed = True
                if kind in _REPLAY_UNSAFE_EVENTS:
                    safe = False
            yield event
