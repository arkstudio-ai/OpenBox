"""Retry loops of one provider step: the step's retry budget and mid-stream replay.

``agent/retry.py`` classifies errors (``is_retryable``, ``is_context_overflow``)
and computes backoff (``retry_delay``). This module owns the two loops that
apply them, which used to be written inline in ``run_loop`` and
``process_step``:

- ``run_provider_attempts`` retries a whole persisted step while the provider
  produced nothing (``StepOutcome.RETRY``), within an attempt and time budget;
- ``replay_interrupted_stream`` replays a response that broke off part-way,
  before any of its tool calls ran.

Neither knows about products. Callers pass in what is specific to them: the
exceptions that end the attempts without a retry, the logging, withdrawing a
partial response and the wait before a replay.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable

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
    retries = 0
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
            result = await attempt()
        except Exception as exc:
            stopped = stop_for(exc) if stop_for is not None else None
            if stopped is None:
                raise
            return stopped, retries
        if result.outcome is not StepOutcome.RETRY or retries >= max_retries:
            return result, retries
        delay = delay_for(retries + 1, getattr(result, "retry_error", None))
        # An unreachable gateway must not keep a step retrying for many
        # minutes. Preserve its failure and completed tools for a later retry.
        if time.monotonic() - started + delay >= retry_window_seconds:
            return result, retries
        retries += 1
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


async def replay_interrupted_stream(
    open_stream: Callable[[], AsyncIterator[dict]],
    *,
    stop_requested: Callable[[], bool],
    on_interrupted: Callable[[int, Exception], Awaitable[None]],
    max_replays: int = MAX_STREAM_REPLAYS,
) -> AsyncIterator[dict]:
    """Stream one response, replaying it when it breaks off part-way.

    Only a transient failure of a response that was already under way
    is handled here. A request that produced nothing keeps using the
    loop's retry budget, and every other error is passed through.
    ``open_stream`` opens a fresh provider stream; ``on_interrupted(replays,
    error)`` runs before each replay (withdraw the partial output, wait).
    """
    replays = 0
    while True:
        progressed = False
        replay_safe = True
        interrupted: Exception | None = None
        llm_stream = open_stream()

        def replayable(error: Exception) -> bool:
            return bool(
                progressed
                and replay_safe
                and replays < max_replays
                and not stop_requested()
                and not is_context_overflow(str(error))
                and is_retryable(error)
            )

        try:
            async for event in llm_stream:
                kind = event["type"]
                if kind == "error":
                    if replayable(event["error"]):
                        interrupted = event["error"]
                        break
                elif kind in _REPLAY_UNSAFE_EVENTS:
                    replay_safe = False
                progressed = progressed or kind != "error"
                yield event
        except Exception as error:
            # The same break-off can surface as a raised transport
            # error (a read timeout or reset) instead of an envelope.
            if not replayable(error):
                raise
            interrupted = error
        finally:
            await llm_stream.aclose()
        if interrupted is None:
            return
        replays += 1
        await on_interrupted(replays, interrupted)
