"""The retry policy (``agent.model.retry.RetryPolicy``) applied to model calls.

``run_provider_attempts`` retries one persisted step. It is the only place a
model request is sent again: the adapters and the transport never retry.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import replace

from agent.model.retry import PROVIDER_RETRY_POLICY, RetryPolicy, is_context_overflow, is_retryable
from agent.step_result import StepOutcome, StepResult
from agent.timing import span as latency_span

#: Provider events that persist provider-side state the moment they arrive.
#: A response that carried one is never replayed.
_REPLAY_UNSAFE_EVENTS = frozenset({
    "native_search_started", "native_search_result", "native_tool_revealed", "finish",
})


async def run_provider_attempts(
    attempt,
    on_retry,
    *,
    policy: RetryPolicy = PROVIDER_RETRY_POLICY,
    sleep=asyncio.sleep,
    abort: asyncio.Event | None = None,
    before_attempt=None,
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
        if result.interrupted and interrupted_retries >= policy.stream_replays:
            return replace(result, outcome=StepOutcome.ERROR), retries
        if result.outcome is not StepOutcome.RETRY or retries >= policy.attempts:
            return result, retries
        if result.interrupted:
            # A productive stream is eligible for bounded replay even when it ran longer than the outage budget.
            started += time.monotonic() - attempt_started
        delay = policy.delay(retries + 1, getattr(result, "retry_error", None))
        # Preserve the failure and completed tools for a later retry.
        if time.monotonic() - started + delay >= policy.window_seconds:
            return result, retries
        retries += 1
        if result.interrupted:
            interrupted_retries += 1
        await on_retry(retries, policy.attempts, delay, result)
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
