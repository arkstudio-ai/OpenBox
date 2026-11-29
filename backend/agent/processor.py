"""Single step of the agent loop: one LLM turn and the tool calls it produces.

Split out of `loop.py` along the same seam opencode draws between
`session/prompt.ts` (the outer loop) and `session/processor.ts` (one step), for
the same reason: the loop's job is deciding *whether to keep going*, and a
step's job is *running one turn*. Interleaving them produced a single function
with nine levels of nesting that could not be exercised without a live model,
a live sandbox and a database.

The contract is deliberately narrow. A step never decides the run's fate: it
classifies what happened and returns, and the loop applies policy — retry
budgets, compaction attempts, step ceilings. Notably a retryable LLM error
comes back as RETRY with no sleeping and no counter of its own.

``process_step`` is a short driver over phases that share one ``_Step``
state object: ``_open_step``, ``_stream_response`` (one ``_on_*`` handler per
provider event type), ``_close_stream``, ``_validate_tool_calls``,
``_run_tool_calls`` (each call a scheduler slot: ``_prepare_tool_call``,
``_commit_tool_call`` ...), the exception handlers and ``_finish_response``.
Mid-stream replay is ``agent/provider_retry.py``; overflow compaction goes
through ``agent/context_pressure.py``.
"""
from __future__ import annotations

import asyncio
import copy
import functools
import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Mapping

from agent.agent import get_agent
from agent.context_pressure import compact_after_overflow
from agent.doom_loop import DOOM_LOOP_THRESHOLD, is_repeat_of_recent
from agent.driver import LeaseLostError
from agent.hooks import ToolHooks
from agent.llm import provider_tool_binding, stream_llm
from agent.provider_retry import (  # noqa: F401 - the replay limits are re-exported for tests
    MAX_STREAM_REPLAYS,
    _REPLAY_UNSAFE_EVENTS,
    replay_interrupted_stream,
)
from agent.retry import ContextOverflowError, is_context_overflow, is_retryable, retry_delay
from agent.step_result import StepOutcome, StepResult  # noqa: F401 - re-exported for the loop and tests
from assistant.scheduling import TaskSchedulingHeld
from agent.tool_scheduler import (
    DEFAULT_TOOL_BODY_TIMEOUT_SECONDS,
    ScheduledToolCall,
    ToolCallPreparation,
    run_ordered_tool_calls,
)
from bus import bus
from bus.events import (
    MESSAGE_TEXT_DELTA, PART_DELTA, SESSION_ERROR, SESSION_STATUS,
)
from core.identifier import ascending
from core.log import create_logger
from models.message import (
    ReasoningPart, TextPart, ToolPartData, ToolStatus,
)
from session.session import save_part, update_message_info, update_session
from tool.tool import ToolContext, ToolResult

log = create_logger("agent.processor")

#: Tool-call ids we persist are bounded and sanitised. OpenAI's Responses API
#: accepts at most 64 characters and only letters, digits, underscore and dash;
#: history is replayed to whichever provider is configured now, not the one
#: that produced it. Gemini's ids violate both rules — a kilobytes-long base64
#: thought signature — so an unfiltered id poisons the conversation for every
#: later provider.
MAX_CALL_ID = 64
_CALL_ID_ILLEGAL = re.compile(r"[^A-Za-z0-9_-]")

PERSISTED_TOOL_METADATA_KEYS = frozenset({
    "guided_action_finished",
    "exit_code", "blocked", "truncated", "count", "duration",
    "batch_size", "timings", "lease",
    "child_session_id", "subagent_type", "task_handoff_id",
    "task_outbox_completed", "questions", "answers", "takeover",
    # SQL version references survive replay; temporary memory bodies are
    # rematerialized from current authority before a model receives them.
    "transient_memory_refs",
    # The assistant's memory write receipt, rendered as "已记住 · 撤销".
    "assistant_memory",
    # Validation tools use these to stop an unchanged retry immediately while
    # still replaying the original, structured result in full to the model.
    "validation_failed", "retry_requires_changed_args", "failure_code",
    "do_not_retry", "outcome_unknown", "manual_review", "operation_key",
    "asset_id", "asset_ids", "requested_count", "received_count", "missing_count",
    "completed_count", "failed_count", "remaining_count",
    "max_batch_calls", "requested_calls",
    # Skill body digest and the unchanged-reload marker: later steps decide
    # from these whether a body is still in context (tool/skill_tool.py, A5/A6).
    "skill_sha256", "skill_unchanged",
})

# A browser can disappear at any point in a long model response. The first
# chunk and the final aggregate were previously the only durable copies, so a
# refresh in between could only restore the first few characters until the
# whole turn ended. Checkpoint append-only text at a bounded rate: frequent
# enough for a near-current recovery snapshot, without a database write per
# token.
# UI deltas remain immediate. Durable full-prefix snapshots are coalesced
# between the first chunk and final/error flush, avoiding a SQL transaction
# every half-second while a provider is streaming.
STREAM_CHECKPOINT_INTERVAL = 1.0

# A response that breaks off part-way is replayed at most MAX_STREAM_REPLAYS
# times (agent/provider_retry.py) before the failure is allowed to end the run.
STREAM_INTERRUPTED_MESSAGE = "模型服务中途断开，自动重试后仍未成功。已完成的内容会保留，请稍后重试。"


def _needs_runtime_preparation(tool_info, args, lookup) -> bool:
    """Use the frozen tool contract, not the user's wording, to select snapshots."""
    from tool.tool import needs_sandbox
    if needs_sandbox(getattr(tool_info, "sandbox_required", True), args):
        return True
    if getattr(tool_info, "id", None) != "batch":
        return False
    invocations = args.get("invocations") if isinstance(args, dict) else None
    if not isinstance(invocations, list):
        return True
    for item in invocations:
        child = lookup.get(item.get("tool")) if isinstance(item, dict) else None
        # Unknown/recursive composite calls retain conservative preparation.
        if (getattr(child, "id", None) == "batch"
                or needs_sandbox(getattr(child, "sandbox_required", True),
                                 item.get("parameters") if isinstance(item, dict) else None)):
            return True
    return False


async def _run_parallel_safe_groups(
    items: list,
    *,
    supports_parallel,
    run_one,
    stop_requested=lambda: False,
) -> list:
    """Run ordered calls with unsafe calls acting as full barriers.

    This mirrors Codex's read/write execution gate for a completed provider
    response: consecutive parallel-safe calls share a group, while each unsafe
    call waits for the preceding group and blocks the following one. Results
    stay in provider order even when completion order differs.
    """
    results: list = []
    parallel_group: list = []

    async def flush_parallel_group() -> None:
        nonlocal parallel_group
        if not parallel_group:
            return
        tasks = [asyncio.create_task(run_one(item)) for item in parallel_group]
        parallel_group = []
        try:
            results.extend(await asyncio.gather(*tasks))
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    for item in items:
        if stop_requested():
            break
        if supports_parallel(item):
            parallel_group.append(item)
            continue
        await flush_parallel_group()
        if stop_requested():
            break
        results.append(await run_one(item))

    if not stop_requested():
        await flush_parallel_group()
    return results


def persisted_tool_metadata(metadata: dict | None) -> dict:
    """Keep UI/diagnostic tool metadata while dropping internal payloads."""
    return {
        key: value for key, value in (metadata or {}).items()
        if key in PERSISTED_TOOL_METADATA_KEYS
    }


def unchanged_validation_failure(
    completed_tool_parts: list,
    tool_name: str,
    tool_args: dict,
    *,
    window: int = 20,
) -> str | None:
    """Return the prior failure code when a model retries unchanged arguments.

    Ordinary doom-loop detection intentionally allows two retries.  A handled
    validation response is different: the previous result already contains a
    correction recipe, so executing the exact same mutation again cannot make
    progress.  The history is scoped to one user-initiated run by the outer
    loop, which means a later explicit user retry starts with a clean slate.
    """
    current_key = json.dumps(
        tool_args,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    for part in reversed(completed_tool_parts[-window:]):
        metadata = (
            part.get("metadata")
            if isinstance(part, dict)
            else getattr(part, "metadata", None)
        )
        if not isinstance(metadata, dict) or not metadata.get("retry_requires_changed_args"):
            continue
        previous_tool = part.get("tool") if isinstance(part, dict) else getattr(part, "tool", "")
        if previous_tool != tool_name:
            continue
        previous_args = (
            part.get("input")
            if isinstance(part, dict)
            else getattr(part, "input", None)
        )
        previous_key = json.dumps(
            previous_args or {},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if previous_key == current_key:
            return str(metadata.get("failure_code") or "validation_failed")
    return None


def sanitize_call_id(raw: str) -> str:
    """A provider-portable form of a tool-call id.

    It must stay deterministic and collision-resistant, since the id is what
    pairs a call with its result.  Keeping only the first 64 characters is not
    sufficient: Gemini thought-signature ids commonly share a long prefix, so
    two different calls could otherwise be persisted under the same id.

    The trailing strip is not cosmetic. This function is itself the source of
    the separators it removes: substitution turns `/` and `+` into `_`, and the
    64-character clip can land straight on one. An id ending in `_` is accepted
    everywhere here and then rejected by the OpenAI Responses API the next time
    the conversation is opened on a GPT model — with an error that blames the
    character set instead.
    """
    value = raw or ""
    cleaned = _CALL_ID_ILLEGAL.sub("_", value).rstrip("_-")
    # Never return empty: an id of "" pairs a call with the wrong result, or
    # with nothing at all. Only reachable when the id was entirely separators.
    if not cleaned:
        return "call"

    # Preserve already-portable ids for readable traces.  Rewritten or long
    # ids get a hash suffix so sanitisation/truncation cannot merge distinct
    # provider calls.  The suffix ends in hexadecimal, which also satisfies
    # the Responses API's no-trailing-separator rule.
    if cleaned == value and len(cleaned) <= MAX_CALL_ID:
        return cleaned

    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    head_budget = MAX_CALL_ID - len(digest) - 1
    head = cleaned[:head_budget].rstrip("_-") or "call"
    return f"{head}_{digest}"


def _tool_call_payload_key(event: dict) -> str:
    """Stable identity for duplicate/collision checks without logging args."""
    return json.dumps(
        {
            "tool": event.get("tool", ""),
            "args": event.get("args") or {},
            "invalid": bool(event.get("invalid", False)),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _event_stream_seq(event: Mapping[str, object], fallback: int) -> int:
    """Use the provider's ordered native sequence when one was verified."""

    value = event.get("stream_seq")
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return fallback


def prepare_tool_call_batch(events: list[dict]) -> tuple[list[dict], list[int], bool]:
    """Canonicalise one assistant turn and detect provider-id conflicts.

    Returns ``(unique_events, duplicate_indexes, has_conflict)``.  Identical
    repeated events are idempotent and execute once.  Reusing one non-empty
    provider id for different payloads is a protocol violation: the entire
    batch must fail closed before any executor is entered, otherwise the
    persisted result can later be paired with the wrong call.

    Providers occasionally omit an id.  Those calls receive a deterministic
    per-position id instead of all collapsing to the generic ``call`` value.
    """
    prepared: list[dict] = []
    duplicate_indexes: list[int] = []
    seen: dict[str, tuple[str, int]] = {}
    has_conflict = False

    for index, original in enumerate(events):
        event = dict(original)
        payload_key = _tool_call_payload_key(event)
        raw_id = str(event.get("call_id") or "")
        canonical_id = sanitize_call_id(
            raw_id if raw_id else f"generated:{index}:{payload_key}"
        )
        event["_canonical_call_id"] = canonical_id
        event["_batch_index"] = index

        previous = seen.get(canonical_id)
        if previous is None:
            seen[canonical_id] = (payload_key, index)
            prepared.append(event)
            continue

        previous_payload, _previous_index = previous
        if raw_id and previous_payload != payload_key:
            has_conflict = True
        elif previous_payload == payload_key:
            duplicate_indexes.append(index)
        else:
            # A missing provider id is generated from index+payload and should
            # never collide.  Treat an unexpected collision as hostile input.
            has_conflict = True

    return prepared, duplicate_indexes, has_conflict


def _canonical_for_wire(wire_name: str, wire_to_canonical: Mapping[str, str]) -> str | None:
    """Resolve only the same case repair accepted at the provider boundary."""

    canonical = wire_to_canonical.get(wire_name)
    if canonical is not None:
        return str(canonical)
    lowered = wire_name.lower()
    if lowered != wire_name:
        canonical = wire_to_canonical.get(lowered)
        if canonical is not None:
            return str(canonical)
    return None


def _persistable_wire_name(raw_name: object) -> str:
    """Keep valid provider names exact; bind malformed names opaquely."""

    value = str(raw_name or "")
    if 0 < len(value) <= 128 and not any(ord(char) <= 0x20 or ord(char) == 0x7F for char in value):
        return value
    digest = hashlib.sha256(value.encode()).hexdigest()
    return f"invalid_wire_v1_{digest}"


def _tool_part_runtime_identity(
    event: Mapping[str, object],
    *,
    stream_seq: int,
    wire_to_canonical: Mapping[str, str],
    provider_binding_digest: str,
    provider_dialect: str,
) -> dict[str, object]:
    """Private persistence fields shared by every tool-call outcome path."""

    resolved_name = str(event.get("tool") or "")
    raw_wire_name = str(event.get("wire_tool") or resolved_name)
    canonical = (
        _canonical_for_wire(resolved_name, wire_to_canonical)
        or _canonical_for_wire(raw_wire_name, wire_to_canonical)
    )
    if canonical is None:
        # Unknown/blocked calls still need a complete, non-spoofable identity
        # so a partial rollout cannot later mistake their display name for an
        # authorized canonical tool. They remain outside executable_ids.
        canonical = f"invalid:v1:{hashlib.sha256(raw_wire_name.encode()).hexdigest()}"
    return {
        "canonical_tool_id": canonical,
        "wire_tool_name": _persistable_wire_name(raw_wire_name),
        "provider_binding_digest": provider_binding_digest,
        "provider_dialect": provider_dialect,
        "stream_seq": stream_seq,
    }


@dataclass
class _ToolCallOutcome:
    """One scheduler slot awaiting model-order result commit."""

    tool_part: ToolPartData
    direct_result: ToolResult | None = None
    hook_prepared: object | None = None
    hook_outcome: object | None = None
    track_completed: bool = False
    is_new: bool = False


async def _iter_until_abort(stream, abort: asyncio.Event):
    """Yield stream events until exhaustion OR abort — whichever comes first.

    The old `async for … if abort.is_set(): break` pattern only noticed an
    abort after the NEXT chunk arrived, so a model silently composing a long
    tool call ignored the stop button for the whole silence. Racing each
    __anext__ against abort.wait() reacts immediately, and closing the
    generator tears down the provider's HTTP stream — opencode's AbortSignal
    semantics (its abort cancels the in-flight request, not just a flag).
    """
    import contextlib

    if abort.is_set():
        await stream.aclose()
        return
    abort_task = asyncio.create_task(abort.wait())
    next_task = None
    try:
        while True:
            next_task = asyncio.create_task(anext(stream))
            done, _ = await asyncio.wait({next_task, abort_task}, return_when=asyncio.FIRST_COMPLETED)
            if next_task not in done:
                next_task.cancel()
                with contextlib.suppress(BaseException):
                    await next_task
                with contextlib.suppress(BaseException):
                    await stream.aclose()
                return
            try:
                event = next_task.result()
            except StopAsyncIteration:
                return
            yield event
            if abort.is_set():
                with contextlib.suppress(BaseException):
                    await stream.aclose()
                return
    finally:
        # The consumer can itself be cancelled (shutdown/preemption), not
        # only signalled through `abort`. Do not leave its provider anext
        # running when the owning turn has gone away.
        if next_task is not None:
            if not next_task.done():
                next_task.cancel()
            with contextlib.suppress(BaseException):
                await next_task
        abort_task.cancel()
        with contextlib.suppress(BaseException):
            await abort_task
        with contextlib.suppress(BaseException):
            await stream.aclose()


async def _history_for_compaction(
    session_id: str,
    user_id: str,
    run_fence: tuple[str, str, int] | None,
) -> list:
    """Load preserved-tail history from the canonical Agent-event Surface."""
    from session.agent_event_log import load_canonical_model_surface

    surface = await load_canonical_model_surface(
        session_id,
        user_id=user_id,
        run_fence=run_fence,
        repair_tail=False,
    )
    return list(surface.messages)


class _Step:
    """The state of one ``process_step`` call, shared by its phases.

    Every process_step local whose value passes from one phase to another, or
    that a callback reads (the scheduler's prepare/commit, the stream replay),
    is an attribute here, so callbacks see the latest value as they did as
    closures. An attribute exists from its first assignment on. Temporaries
    used within one phase stay locals of that phase.
    """

    __slots__ = (
        # process_step's arguments
        "session_id", "user_id", "session", "agent_def", "system", "llm_messages", "tools",
        "model_id", "ctx", "hooks", "assistant_info", "sandbox", "abort", "doom_loop_history",
        "user_variant", "prompt_tokens", "tool_choice", "execution_lookup",
        "step_executable_ids", "provider_to_canonical", "provider_binding_digest",
        "provider_dialect", "prompt_cache_key", "tool_body_timeout_seconds", "before_tools",
        # first set in _open_step
        "run_ticket", "collected_text", "collected_reasoning", "text_part_id",
        "reasoning_part_id", "text_checkpoint_at", "reasoning_checkpoint_at",
        "pending_tool_calls", "streaming_tool_parts", "total_usage", "finish_reason",
        "completed_tool_parts", "agent_switch", "step_start_time", "provider_event_received",
        "stale_tool_indexes", "streaming_tool_cards", "stream_finished", "execution_tools",
        "response_executable", "run_fence", "wire_to_canonical", "visible_wire_names",
        # first set in _stream_response
        "questions_waiting",
    )

    def __init__(self, **arguments):
        for name, value in arguments.items():
            setattr(self, name, value)


async def process_step(
    *,
    session_id: str,
    user_id: str,
    session,
    agent_def,
    system: list[str],
    llm_messages: list[dict],
    tools: dict,
    model_id: str,
    ctx: ToolContext,
    hooks: ToolHooks,
    assistant_info,
    sandbox,
    abort,
    doom_loop_history: list,
    user_variant: str | None = None,
    prompt_tokens: int = 0,
    tool_choice: str | None = None,
    execution_lookup: Mapping[str, object] | None = None,
    step_executable_ids: frozenset[str] | set[str] | None = None,
    provider_to_canonical: Mapping[str, str] | None = None,
    provider_binding_digest: str | None = None,
    provider_dialect: str | None = None,
    prompt_cache_key: str = "",
    tool_body_timeout_seconds: float | None = None,
    before_tools=None,
) -> StepResult:
    """Run one LLM turn: stream it, persist its parts, execute its tool calls.

    `doom_loop_history` is read, never written — new parts come back on the
    result so the caller stays the only writer.
    """
    from question.runtime import RunRevoked
    s = _Step(
        session_id=session_id,
        user_id=user_id,
        session=session,
        agent_def=agent_def,
        system=system,
        llm_messages=llm_messages,
        tools=tools,
        model_id=model_id,
        ctx=ctx,
        hooks=hooks,
        assistant_info=assistant_info,
        sandbox=sandbox,
        abort=abort,
        doom_loop_history=doom_loop_history,
        user_variant=user_variant,
        prompt_tokens=prompt_tokens,
        tool_choice=tool_choice,
        execution_lookup=execution_lookup,
        step_executable_ids=step_executable_ids,
        provider_to_canonical=provider_to_canonical,
        provider_binding_digest=provider_binding_digest,
        provider_dialect=provider_dialect,
        prompt_cache_key=prompt_cache_key,
        tool_body_timeout_seconds=tool_body_timeout_seconds,
        before_tools=before_tools,
    )
    await _open_step(s)
    try:
        await _stream_response(s)
        result = await _close_stream(s)
        if result is not None:
            return result
        await _validate_tool_calls(s)
        await _run_tool_calls(s)
    except ContextOverflowError:
        await _on_context_overflow(s)
    except LeaseLostError:
        raise
    except TaskSchedulingHeld:
        await _on_scheduling_held(s)
    except Exception as e:
        if isinstance(e, RunRevoked):
            raise
        return await _on_step_error(s, e)
    return await _finish_response(s)


async def _open_step(s: _Step) -> None:
    """Bind the step's execution frontier and provider identity to the ToolContext."""
    from question.runtime import current_run
    s.run_ticket = current_run.get()

    s.collected_text = ""
    s.collected_reasoning = ""
    s.text_part_id = None
    s.reasoning_part_id = None
    s.text_checkpoint_at = 0.0
    s.reasoning_checkpoint_at = 0.0
    s.pending_tool_calls = []      # collected during the stream, executed after
    s.streaming_tool_parts = {}   # tool-call index -> part id
    s.total_usage = {"input": 0, "output": 0, "total": 0}
    s.finish_reason = "unknown"
    s.completed_tool_parts = []
    s.agent_switch = None
    s.step_start_time = time.time()
    s.provider_event_received = False
    # Tool cards left over from a withdrawn response, by stream index. A
    # replayed response reuses them; whatever it does not reuse is closed.
    s.stale_tool_indexes = set()
    s.streaming_tool_cards = {}
    # True once the provider stream has ended; failures after that point come
    # from tool execution, not from the model response.
    s.stream_finished = False
    s.execution_tools = dict(s.execution_lookup) if s.execution_lookup is not None else dict(s.tools)
    executable_ids = (
        frozenset(s.step_executable_ids)
        if s.step_executable_ids is not None
        else frozenset(s.execution_tools)
    )
    s.response_executable = set(executable_ids)
    s.run_fence = getattr(s.ctx, "run_fence", None)

    s.wire_to_canonical = (
        dict(s.provider_to_canonical)
        if s.provider_to_canonical is not None
        else {name: name for name in s.tools}
    )
    if (s.provider_binding_digest is None) != (s.provider_dialect is None):
        raise ValueError("provider binding digest and dialect must be supplied together")
    if s.provider_binding_digest is None:
        binding = provider_tool_binding(
            s.model_id,
            provider_to_canonical=s.wire_to_canonical,
        )
        s.provider_binding_digest = binding.digest()
        s.provider_dialect = binding.dialect
    assert s.provider_dialect is not None
    s.visible_wire_names = tuple(sorted(
        name
        for name, canonical_id in s.wire_to_canonical.items()
        if canonical_id in executable_ids and name in s.tools
    ))
    # Nested dispatchers must observe the same execution frontier as direct
    # calls; the complete eligible catalogue is never placed here.
    s.ctx.available_tools = frozenset(s.response_executable)
    s.ctx._tool_execution_lookup = s.execution_tools


def _stop_requested(s: _Step) -> bool:
    """A revoked run stops dispatching exactly like an aborted one (0 SQL)."""
    from question.runtime import is_revoked
    return s.abort.is_set() or (s.run_ticket is not None and is_revoked(s.run_ticket.run_id))


async def _persist_part(s: _Step, *args, **kwargs):
    """save_part under the step's run fence and trace context."""
    from agent import recording
    from agent.recording import bind as bind_trace
    run_fence = kwargs.pop("run_fence", getattr(s.ctx, "run_fence", None))
    with bind_trace(recording.context_of(s.ctx)):
        return await save_part(*args, run_fence=run_fence, **kwargs)


async def _persist_message(s: _Step, *args, **kwargs):
    """update_message_info under the step's run fence and trace context."""
    from agent import recording
    from agent.recording import bind as bind_trace
    run_fence = kwargs.pop("run_fence", getattr(s.ctx, "run_fence", None))
    with bind_trace(recording.context_of(s.ctx)):
        return await update_message_info(*args, run_fence=run_fence, **kwargs)


async def _assert_current(s: _Step) -> None:
    """Fence: the run still owns the session."""
    callback = getattr(s.ctx, "assert_run_current", None)
    if callback is not None:
        await callback()


def _generation_payload(s: _Step, payload: dict) -> dict:
    """Tag an SSE payload with the run generation."""
    generation = int(getattr(s.ctx, "run_generation", 0) or 0)
    if generation > 0:
        payload["generation"] = generation
    return payload


async def _stream_response(s: _Step) -> None:
    """Stream the provider response, persisting text, reasoning and tool cards as they arrive."""
    from agent import recording
    s.ctx.message_id = s.assistant_info.id
    s.questions_waiting = False

    # One response, replayed when it breaks off part-way (agent/provider_retry.py).
    provider_events = replay_interrupted_stream(
        functools.partial(_open_provider_stream, s),
        stop_requested=functools.partial(_stop_requested, s),
        on_interrupted=functools.partial(_replay_after_interruption, s),
        max_replays=MAX_STREAM_REPLAYS,
    )
    async for event in _iter_until_abort(provider_events, s.abort):
        if event.get("trajectory_context") is not None:
            recording.attach(s.ctx, event["trajectory_context"])
        # Once any provider event has crossed the stream boundary, this
        # response may already have visible text, persisted native state,
        # or a pending tool card. Replaying the whole request after a
        # transport error could duplicate narration or side effects.  An
        # adapter-level ``error`` envelope is not response progress: when
        # it is the first event, the request is still safe to retry.
        event_type = event["type"]
        if event_type != "error":
            s.provider_event_received = True
        if event_type == "reasoning_delta":
            await _on_reasoning_delta(s, event)

        elif event_type == "text_delta":
            await _on_text_delta(s, event)

        elif event_type in {"native_search_started", "native_search_result"}:
            await _on_native_search(s, event)

        elif event_type == "native_tool_revealed":
            await _on_native_tool_revealed(s, event)

        elif event_type == "tool_call_start":
            await _on_tool_call_start(s, event)

        elif event_type == "tool_call_args_delta":
            await _on_tool_call_args_delta(s, event)

        elif event_type == "tool_call":
            await _on_tool_call(s, event)

        elif event_type == "finish":
            await _on_finish(s, event)

        elif event_type == "error":
            await _on_error_event(s, event)


def _waiting_outcome(s: _Step, tool_part, suspended):
    """A tool call that is waiting for the user's answer."""
    s.questions_waiting = True
    tool_part.status = ToolStatus.WAITING_INPUT
    tool_part.title = "Waiting for your answer"
    tool_part.metadata = {**(tool_part.metadata or {}), "question_id": suspended.request_id,
                          "question_status": "pending"}
    return _ToolCallOutcome(tool_part, direct_result=ToolResult(metadata={"waiting_input": True}),
                            track_completed=True)


async def _withdraw_partial_response(s: _Step) -> None:
    """Take back what an interrupted response already showed.

    Parts cannot be deleted, so the text and reasoning parts are
    emptied in place (a full update, which also resets the client's
    delta buffer) and their ids are reused by the replayed response.
    """
    await _assert_current(s)
    s.collected_text = ""
    s.collected_reasoning = ""
    s.pending_tool_calls = []
    s.finish_reason = "unknown"
    s.total_usage = {"input": 0, "output": 0, "total": 0}
    if s.reasoning_part_id:
        await _persist_part(s, ReasoningPart(id=s.reasoning_part_id, text="",
            session_id=s.session_id, message_id=s.assistant_info.id), user_id=s.user_id)
    if s.text_part_id:
        await _persist_part(s, TextPart(id=s.text_part_id, text="",
            session_id=s.session_id, message_id=s.assistant_info.id), user_id=s.user_id)
    s.stale_tool_indexes.update(s.streaming_tool_parts)


def _open_provider_stream(s: _Step):
    """Open one provider stream for this step's frozen request."""
    return stream_llm(
        agent_def=s.agent_def,
        system=s.system,
        messages=s.llm_messages,
        tools=s.tools,
        model_id=s.model_id,
        ctx=s.ctx,
        hooks=s.hooks,
        variant=s.user_variant,
        tool_choice=s.tool_choice,
        cache_key=s.prompt_cache_key,
        prompt_tokens=s.prompt_tokens,
    )


async def _replay_after_interruption(s: _Step, replays: int, interrupted: Exception) -> None:
    """Before replaying a response that broke off: log, withdraw it, wait."""
    log.warning(
        "Provider stream interrupted in session %s (replay %s/%s): %s",
        s.session_id, replays, MAX_STREAM_REPLAYS, interrupted,
    )
    await _withdraw_partial_response(s)
    await asyncio.sleep(retry_delay(replays, interrupted))


async def _on_reasoning_delta(s: _Step, event) -> None:
    """A reasoning chunk: open the part, publish the delta, checkpoint at a bounded rate."""
    text = event["text"]
    s.collected_reasoning += text

    if not s.reasoning_part_id:
        s.reasoning_part_id = ascending("part")
        reasoning_part = ReasoningPart(
            id=s.reasoning_part_id,
            text=text,
            session_id=s.session_id,
            message_id=s.assistant_info.id,
        )
        await _persist_part(s, reasoning_part, is_new=True, user_id=s.user_id)
        s.reasoning_checkpoint_at = time.monotonic()
    else:
        from bus.events import PART_DELTA
        bus.publish(PART_DELTA, _generation_payload(s, {
            "userId": s.user_id,
            "sessionId": s.session_id,
            "messageId": s.assistant_info.id,
            "partId": s.reasoning_part_id,
            "delta": text,
        }))
        now = time.monotonic()
        if now - s.reasoning_checkpoint_at >= STREAM_CHECKPOINT_INTERVAL:
            await _persist_part(s,
                ReasoningPart(
                    id=s.reasoning_part_id,
                    text=s.collected_reasoning,
                    session_id=s.session_id,
                    message_id=s.assistant_info.id,
                ),
                user_id=s.user_id,
                run_fence=s.run_fence,
            )
            s.reasoning_checkpoint_at = time.monotonic()


async def _on_text_delta(s: _Step, event) -> None:
    """A text chunk: open the part, publish the delta, checkpoint at a bounded rate."""
    text = event["text"]
    s.collected_text += text

    if not s.text_part_id:
        s.text_part_id = ascending("part")
        text_part = TextPart(
            id=s.text_part_id,
            text=text,
            session_id=s.session_id,
            message_id=s.assistant_info.id,
        )
        await _persist_part(s, text_part, is_new=True, user_id=s.user_id)
        s.text_checkpoint_at = time.monotonic()
    else:
        bus.publish(MESSAGE_TEXT_DELTA, _generation_payload(s, {
            "userId": s.user_id,
            "sessionId": s.session_id,
            "messageId": s.assistant_info.id,
            "partId": s.text_part_id,
            "text": text,
        }))
        now = time.monotonic()
        if now - s.text_checkpoint_at >= STREAM_CHECKPOINT_INTERVAL:
            await _persist_part(s,
                TextPart(
                    id=s.text_part_id,
                    text=s.collected_text,
                    session_id=s.session_id,
                    message_id=s.assistant_info.id,
                ),
                user_id=s.user_id,
                run_fence=s.run_fence,
            )
            s.text_checkpoint_at = time.monotonic()


async def _on_native_search(s: _Step, event) -> None:
    """Native tool search started or returned: persist the provider transcript item."""
    if s.ctx._native_binding is None or s.ctx._native_capability_key is None:
        raise RuntimeError("native provider event arrived without a binding")
    from session.internal_parts import (
        PROVIDER_TRANSCRIPT_KIND,
        save_internal_part,
    )

    await _assert_current(s)
    await save_internal_part(
        session_id=s.session_id,
        user_id=s.user_id,
        message_id=s.assistant_info.id,
        kind=PROVIDER_TRANSCRIPT_KIND,
        data=event["raw_item"],
        binding=s.ctx._native_binding,
        capability_key_digest=s.ctx._native_capability_key.digest(),
        response_chain_id=event["response_chain_id"],
        stream_seq=int(event["stream_seq"]),
        idempotency_key=(
            f"{event['response_chain_id']}:{event['stream_seq']}:"
            f"{event['type']}"
        ),
        run_fence=s.run_fence,
    )


async def _on_native_tool_revealed(s: _Step, event) -> None:
    """Native tool search revealed a tool: check it, persist the evidence, commit the reveal."""
    if s.ctx._native_binding is None or s.ctx._native_capability_key is None:
        raise RuntimeError("native reveal arrived without a capability binding")
    catalogue = s.ctx._capability_catalog
    canonical_id = str(event.get("canonical_tool_id") or "")
    entry = (
        catalogue.entries.get(canonical_id)
        if catalogue is not None
        else None
    )
    native_plan = s.ctx._native_tool_plan
    if (
        entry is None
        or native_plan is None
        or str(event.get("wire_tool_name") or "")
        not in native_plan.deferred_wire_names
        or native_plan.wire_to_canonical.get(
            str(event.get("wire_tool_name") or "")
        )
        != canonical_id
    ):
        raise RuntimeError("native reveal is outside the eligible frontier")
    # The provider event is evidence, not authority. Same-response
    # execution is granted only by the server-owned catalogue bit;
    # reject a forged/misparsed elevation before it can persist any
    # reveal evidence.
    if event.get("same_response_executable") and not entry.same_response_safe:
        raise RuntimeError(
            "native reveal attempted unauthorized same-response execution"
        )

    from session.internal_parts import (
        PROVIDER_TRANSCRIPT_KIND,
        ToolRevealEvent,
        commit_tool_reveal,
        save_internal_part,
    )

    provider_item = event["raw_item"].get("provider_item")
    if (
        isinstance(provider_item, dict)
        and provider_item.get("type") == "tool_reference"
    ):
        await _assert_current(s)
        await save_internal_part(
            session_id=s.session_id,
            user_id=s.user_id,
            message_id=s.assistant_info.id,
            kind=PROVIDER_TRANSCRIPT_KIND,
            data=provider_item,
            binding=s.ctx._native_binding,
            capability_key_digest=s.ctx._native_capability_key.digest(),
            response_chain_id=event["response_chain_id"],
            stream_seq=int(event["stream_seq"]),
            idempotency_key=(
                f"{event['response_chain_id']}:{event['stream_seq']}:"
                f"tool_reference:{canonical_id}"
            ),
            run_fence=s.run_fence,
        )

    await _assert_current(s)
    origin = await save_internal_part(
        session_id=s.session_id,
        user_id=s.user_id,
        message_id=s.assistant_info.id,
        kind="provider_tool_reveal",
        data=event["raw_item"],
        binding=s.ctx._native_binding,
        capability_key_digest=s.ctx._native_capability_key.digest(),
        response_chain_id=event["response_chain_id"],
        stream_seq=int(event["stream_seq"]),
        idempotency_key=(
            f"{event['response_chain_id']}:{event['stream_seq']}:"
            f"tool_revealed:{canonical_id}"
        ),
        run_fence=s.run_fence,
    )
    await _assert_current(s)
    await commit_tool_reveal(
        ToolRevealEvent(
            session_id=s.session_id,
            user_id=s.user_id,
            message_id=s.assistant_info.id,
            origin_part_id=origin.id,
            agent_id=s.ctx.agent_id,
            canonical_tool_id=canonical_id,
            schema_digest=entry.schema_digest,
            catalog_generation=catalogue.generation,
            evidence_source="native",
            stream_seq=int(event["stream_seq"]),
            capability_key_digest=s.ctx._native_capability_key.digest(),
            response_chain_id=event["response_chain_id"],
        ),
        ttl_seconds=s.ctx._native_reveal_ttl_seconds,
        max_reveals=s.ctx._native_max_persisted_reveals,
        run_fence=s.run_fence,
    )
    if event.get("same_response_executable"):
        s.response_executable.add(canonical_id)
        s.ctx.available_tools = frozenset(s.response_executable)


async def _on_tool_call_start(s: _Step, event) -> None:
    """A tool call started: show its pending card at once."""
    # LLM just started emitting a tool call — create a pending
    # tool part immediately so the frontend can show the card.
    tc_index = event["index"]
    # A replayed response takes over the card its withdrawn
    # predecessor opened at this index instead of adding another.
    reused_card = tc_index in s.stale_tool_indexes
    s.stale_tool_indexes.discard(tc_index)
    tc_part_id = s.streaming_tool_parts[tc_index] if reused_card else ascending("part")
    s.streaming_tool_parts[tc_index] = tc_part_id
    tool_part = ToolPartData(
        id=tc_part_id,
        tool=event["tool"],
        status=ToolStatus.PENDING,
        input={},
        **_tool_part_runtime_identity(
            event,
            stream_seq=int(tc_index),
            wire_to_canonical=s.wire_to_canonical,
            provider_binding_digest=s.provider_binding_digest,
            provider_dialect=s.provider_dialect,
        ),
        session_id=s.session_id,
        message_id=s.assistant_info.id,
    )
    s.streaming_tool_cards[tc_index] = tool_part
    await _persist_part(s, tool_part, is_new=not reused_card, user_id=s.user_id)


async def _on_tool_call_args_delta(s: _Step, event) -> None:
    """Stream a tool call's argument chunk to its card."""
    # Stream argument chunks to the frontend for live preview.
    tc_index = event["index"]
    tc_part_id = s.streaming_tool_parts.get(tc_index)
    if tc_part_id:
        from bus.events import PART_DELTA
        bus.publish(PART_DELTA, _generation_payload(s, {
            "userId": s.user_id,
            "sessionId": s.session_id,
            "messageId": s.assistant_info.id,
            "partId": tc_part_id,
            "delta": event["delta"],
        }))


async def _on_tool_call(s: _Step, event) -> None:
    """A complete tool call: run it after the stream."""
    s.pending_tool_calls.append(event)


async def _on_finish(s: _Step, event) -> None:
    """The response finished: keep its reason and usage."""
    s.finish_reason = event.get("reason", "stop")
    s.total_usage = event.get("usage", {})


async def _on_error_event(s: _Step, event) -> None:
    """An error envelope: a context overflow asks for compaction, anything else is raised."""
    error = event["error"]
    if is_context_overflow(str(error)):
        await _assert_current(s)
        await compact_after_overflow(s.session_id, user_id=s.user_id,
                                     messages=await _history_for_compaction(
                                         s.session_id, s.user_id, s.run_fence
                                     ),
                                     model_id=s.model_id,
                                     run_fence=s.run_fence)
        s.finish_reason = "compact"
    else:
        raise error


async def _close_stream(s: _Step) -> StepResult | None:
    """Close tool cards a replayed response did not reuse; an empty response is retried."""
    # Cards the replayed response did not pick up again would otherwise
    # stay "pending" forever. Close them the way recovery closes a tool
    # that never started, so history reads them the same way.
    for stale_index in sorted(s.stale_tool_indexes):
        if stale_index < len(s.pending_tool_calls):
            continue
        s.streaming_tool_parts.pop(stale_index, None)
        stale_card = s.streaming_tool_cards.pop(stale_index, None)
        if stale_card is None:
            continue
        from agent.recovery import TOOL_NOT_STARTED
        await _persist_part(s,
            stale_card.model_copy(update={
                "status": ToolStatus.ERROR,
                "error": "Tool was not started before recovery. It was not executed.",
                "metadata": {**(stale_card.metadata or {}), "recovery_code": TOOL_NOT_STARTED},
            }),
            user_id=s.user_id,
        )
    s.stale_tool_indexes.clear()
    s.stream_finished = True

    if (s.finish_reason in ("stop", "unknown") and not s.pending_tool_calls and not s.collected_text.strip()
            and not s.collected_reasoning.strip() and not int((s.total_usage or {}).get("output") or 0)):
        # Nothing at all came back (measured 2026-10-27: headers after 30 s,
        # then a bare stop with 0 output tokens, mid-workflow). That is not
        # an answer: recorded as a stop, it ended the run with "no final
        # answer" before composition. Nothing visible was persisted, so the
        # request is replay-safe; the loop owns the retry budget and backoff,
        # and an exhausted budget closes the step as an error, not a success.
        log.warning("Empty model response session=%s finish=%s", s.session_id, s.finish_reason)
        return StepResult(
            outcome=StepOutcome.RETRY,
            retry_reason="Empty model response",
            error="The model returned an empty response",
            duration=time.time() - s.step_start_time,
        )


async def _validate_tool_calls(s: _Step) -> None:
    """Validate the whole tool-call batch before any executor is entered."""
    from agent import recording
    from agent.recording import record as record_trace
    # Validate the complete batch before entering any executor.  A reused
    # provider call id with different payloads is ambiguous on replay; if
    # even one exists, fail the whole batch closed rather than allowing a
    # safe-looking prefix of calls to cause side effects.
    await _assert_current(s)
    original_tool_calls = s.pending_tool_calls
    s.pending_tool_calls, duplicate_indexes, has_call_id_conflict = (
        prepare_tool_call_batch(original_tool_calls)
    )
    from tool.batch import image_batch_rejection, image_call_count
    image_limit_failure = image_batch_rejection(sum(image_call_count(
        str(s.wire_to_canonical.get(event["tool"], event["tool"])), event.get("args") or {}, s.execution_tools,
    ) for event in s.pending_tool_calls))

    if has_call_id_conflict or image_limit_failure is not None:
        log.warning(
            "Rejected assistant tool-call batch before dispatch (count=%d reason=%s)",
            len(original_tool_calls),
            "image_batch_limit_exceeded" if image_limit_failure is not None else "conflicting_provider_call_id",
        )
        for tc_idx, tc_event in enumerate(original_tool_calls):
            collision_id = sanitize_call_id(
                f"conflict:{tc_idx}:{tc_event.get('call_id') or ''}:"
                f"{_tool_call_payload_key(tc_event)}"
            )
            existing_part_id = s.streaming_tool_parts.get(tc_idx)
            tool_part = ToolPartData(
                id=existing_part_id or ascending("part"),
                tool=tc_event.get("tool", ""),
                status=ToolStatus.ERROR,
                input=tc_event.get("args") or {},
                call_id=collision_id,
                **_tool_part_runtime_identity(
                    tc_event,
                    stream_seq=_event_stream_seq(tc_event, tc_idx),
                    wire_to_canonical=s.wire_to_canonical,
                    provider_binding_digest=s.provider_binding_digest,
                    provider_dialect=s.provider_dialect,
                ),
                error=image_limit_failure.output if image_limit_failure is not None else (
                    "Provider returned conflicting tool calls with the same call id; "
                    "the entire batch was blocked before execution."
                ),
                title=image_limit_failure.title if image_limit_failure is not None else "Conflicting tool call ids blocked",
                metadata=image_limit_failure.metadata if image_limit_failure is not None else {"blocked": True},
                session_id=s.session_id,
                message_id=s.assistant_info.id,
            )
            rejected_trace = recording.context_of(s.ctx)
            if rejected_trace is not None:
                rejected_trace = rejected_trace.derive(call_id=tool_part.id, part_id=tool_part.id,
                                                      message_id=s.assistant_info.id)
            from agent.recording import public_value, requested_tool_schema
            wire_name = tc_event.get("tool", "")
            schema, schema_source = requested_tool_schema(s.ctx, wire_name,
                s.execution_tools.get(s.wire_to_canonical.get(wire_name, wire_name)))
            await record_trace("tool.requested", {"tool": wire_name,
                "provider_call_id": tc_event.get("call_id"), "arguments_raw": tc_event.get("arguments_raw"),
                "requested_arguments": public_value(tc_event.get("args") or {}),
                "schema": schema, "schema_source": schema_source}, context=rejected_trace)
            await record_trace("tool.finished", {"tool": wire_name, "status": "denied",
                "reason": "image_batch_limit_exceeded" if image_limit_failure is not None else "conflicting_provider_call_id", "duration_ms": None,
                "model_output": tool_part.error}, context=rejected_trace)
            await _persist_part(s,
                tool_part,
                is_new=not bool(existing_part_id),
                user_id=s.user_id,
                run_fence=s.run_fence,
            )
        s.pending_tool_calls = []

    # A byte-for-byte duplicate event is an idempotent transport replay,
    # not a second execution.  Usually no second streaming card exists; if
    # one does, close it explicitly so no pending part is stranded.
    if not has_call_id_conflict:
        for duplicate_index in duplicate_indexes:
            duplicate_part_id = s.streaming_tool_parts.get(duplicate_index)
            if not duplicate_part_id:
                continue
            duplicate_event = original_tool_calls[duplicate_index]
            duplicate_part = ToolPartData(
                id=duplicate_part_id,
                tool=duplicate_event.get("tool", ""),
                status=ToolStatus.ERROR,
                input=duplicate_event.get("args") or {},
                call_id=sanitize_call_id(
                    f"duplicate:{duplicate_index}:"
                    f"{duplicate_event.get('call_id') or ''}:"
                    f"{_tool_call_payload_key(duplicate_event)}"
                ),
                **_tool_part_runtime_identity(
                    duplicate_event,
                    stream_seq=_event_stream_seq(
                        duplicate_event,
                        duplicate_index,
                    ),
                    wire_to_canonical=s.wire_to_canonical,
                    provider_binding_digest=s.provider_binding_digest,
                    provider_dialect=s.provider_dialect,
                ),
                error="Duplicate provider tool-call event ignored; the original executes once.",
                title="Duplicate tool call ignored",
                metadata={"blocked": True},
                session_id=s.session_id,
                message_id=s.assistant_info.id,
            )
            await _persist_part(s, duplicate_part, is_new=False, user_id=s.user_id)


async def _run_tool_calls(s: _Step) -> None:
    """Prepare, run and commit the tool calls in model order."""
    # Execute tool calls after the stream. Policy/permission/guards and
    # RUNNING cards are prepared in model order. Only explicitly safe tool
    # bodies overlap; terminal SSE, ToolPart results and ToolContext state
    # commit through contiguous scheduler slots in model order.
    if (s.before_tools is not None and not _stop_requested(s)
            and any(_needs_runtime_preparation(
                s.execution_tools.get(s.wire_to_canonical.get(call["tool"])),
                call["args"], s.execution_tools) for call in s.pending_tool_calls)):
        await _assert_current(s)
        await s.before_tools()
    s.ctx.message_id = s.assistant_info.id

    await run_ordered_tool_calls(
        [_scheduled_call(s, tc_event) for tc_event in s.pending_tool_calls],
        s.abort,
        body_timeout_seconds=s.tool_body_timeout_seconds,
    )
    await _assert_current(s)


def _part_for_call(
    s: _Step,
    tc_event: dict,
    *,
    status: ToolStatus,
) -> tuple[ToolPartData, bool]:
    """The ToolPart of one call, reusing its streaming card."""
    tc_idx = int(tc_event["_batch_index"])
    existing_part_id = s.streaming_tool_parts.get(tc_idx)
    return (
        ToolPartData(
            id=existing_part_id or ascending("part"),
            tool=tc_event["tool"],
            status=status,
            input=tc_event["args"],
            call_id=str(tc_event["_canonical_call_id"]),
            **_tool_part_runtime_identity(
                tc_event,
                stream_seq=_event_stream_seq(tc_event, tc_idx),
                wire_to_canonical=s.wire_to_canonical,
                provider_binding_digest=s.provider_binding_digest,
                provider_dialect=s.provider_dialect,
            ),
            session_id=s.session_id,
            message_id=s.assistant_info.id,
        ),
        not bool(existing_part_id),
    )


def _parallel_classifier(s: _Step, tc_event: dict):
    """Whether a call may run alongside its neighbours (unknown means no)."""
    def classify() -> bool:
        canonical_id = s.wire_to_canonical.get(tc_event["tool"])
        tool_info = s.execution_tools.get(str(canonical_id))
        # Fail closed: absent/unknown/non-boolean values are exclusive.
        return getattr(tool_info, "parallel_safe", False) is True

    return classify


def _scheduled_call(s: _Step, tc_event: dict) -> ScheduledToolCall:
    """One call's scheduler slot: prepare, run, commit, abort, time out."""
    state: dict[str, object] = {}
    from tool.tool import tool_body_timeout
    return ScheduledToolCall(
        prepare=functools.partial(_prepare_tool_call, s, state, tc_event),
        commit=functools.partial(_commit_tool_call, s, state),
        aborted_before_dispatch=functools.partial(_abort_tool_call, s, state, tc_event),
        timed_out=functools.partial(_time_out_tool_call, s, state, tc_event),
        parallel_safe=_parallel_classifier(s, tc_event),
        body_timeout=lambda: tool_body_timeout(
            s.execution_tools.get(str(s.wire_to_canonical.get(tc_event["tool"]))),
            tc_event["args"], s.ctx,
        ),
    )


def _held_outcome(s: _Step, tool_part, *, started=False, error=None):
    """A call stopped by a scheduling hold or an exhausted assistant budget; the step aborts."""
    s.abort.set()
    tool_part.status = ToolStatus.ERROR
    tool_part.title = "Assistant budget exhausted" if error else "Task scheduling held"
    tool_part.error = str(error) if error else "Task paused before dispatch." if not started else "Task paused during this tool; verify its outcome."
    tool_part.metadata = {**(tool_part.metadata or {}), "failure_code": "ASSISTANT_TURN_BUDGET" if error else "ASSISTANT_TASK_HELD",
        "execution_outcome": "unknown" if started else "not_started"}
    return _ToolCallOutcome(tool_part)


async def _prepare_tool_call(s: _Step, state: dict, tc_event: dict) -> ToolCallPreparation:
    """Prepare one call in model order: card, guards, permission; return what to dispatch."""
    from agent import recording
    from agent.recording import record as record_trace
    await _assert_current(s)
    tool_name = tc_event["tool"]
    tool_args = tc_event["args"]
    canonical_tool_id = s.wire_to_canonical.get(tool_name)
    native_error_code = tc_event.get("native_error_code")
    tool_part, is_new = _part_for_call(s,
        tc_event,
        status=ToolStatus.RUNNING,
    )
    state["tool_part"] = tool_part
    state["is_new"] = is_new
    from agent.recording import public_value, requested_tool_schema
    tool_info = s.execution_tools.get(str(canonical_tool_id))
    call_trace = recording.context_of(s.ctx)
    if call_trace is not None:
        call_trace = call_trace.derive(call_id=tool_part.id, part_id=tool_part.id,
                                      message_id=s.assistant_info.id)
    state["trace_context"] = call_trace
    schema, schema_source = requested_tool_schema(s.ctx, tool_name, tool_info)
    await record_trace("tool.requested", {"tool": tool_name,
        "provider_call_id": tc_event.get("call_id"), "arguments_raw": tc_event.get("arguments_raw"),
        "requested_arguments": public_value(tool_args), "schema": schema,
        "schema_source": schema_source}, context=call_trace)
    s.ctx._requested_part_id = tool_part.id
    recording.note_tool_request(s.ctx, tool_info, tc_event.get("call_id"), tc_event.get("arguments_raw"))
    is_question = canonical_tool_id in {"question", "plan_enter", "plan_exit", "desktop_takeover"} or (
        canonical_tool_id == "creator_context" and tool_args.get("action") == "propose_memory"
    )
    if s.questions_waiting and not is_question:
        tool_part.status = ToolStatus.ERROR
        tool_part.title = "Waiting for user input"
        tool_part.error = "Not executed: answer the pending questions first, then re-evaluate this operation. No approval was granted."
        tool_part.metadata = {"blocked": True, "failure_code": "pending_question",
                              "execution_outcome": "not_started"}
        return ToolCallPreparation.ready(_ToolCallOutcome(tool_part, is_new=is_new))
    from question import skip_gate
    if skip_gate.spends(canonical_tool_id, tool_args):
        from db.base import get_db_session
        async with get_db_session() as gate_db:
            skipped = await skip_gate.standing_skip(gate_db, s.session_id, s.user_id)
        if skipped:
            tool_part.status = ToolStatus.ERROR
            tool_part.title = "Waiting for the user"
            tool_part.error = skip_gate.MESSAGE
            tool_part.metadata = {"blocked": True, "failure_code": skip_gate.FAILURE_CODE,
                                  "question_id": skipped, "execution_outcome": "not_started"}
            return ToolCallPreparation.ready(_ToolCallOutcome(tool_part, is_new=is_new))
    await save_part(
        tool_part,
        is_new=is_new,
        user_id=s.user_id,
        run_fence=s.run_fence,
    )

    is_invalid = (
        tc_event.get("invalid", False)
        or canonical_tool_id is None
        or canonical_tool_id not in s.response_executable
        or native_error_code is not None
    )
    if is_invalid:
        tool_part.status = ToolStatus.ERROR
        if native_error_code == "deferred_until_next_step":
            tool_part.title = "Deferred tool available next step"
            tool_part.error = (
                "deferred_until_next_step: the tool was safely revealed, "
                "but its execution policy requires a newly planned step and "
                "a new call id. No executor was entered."
            )
            tool_part.metadata = {
                "blocked": True,
                "failure_code": "deferred_until_next_step",
            }
        else:
            tool_part.error = (
                f"Tool '{tool_name}' is not materialized for this step. "
                f"Available: {', '.join(s.visible_wire_names)}"
            )
            # A3: one generic pointer to capability_search. It reads
            # the same for hidden, denied and unknown names, and
            # nothing is fetched for the model.
            from core.config import agent_tuning_enabled
            if "capability_search" in s.visible_wire_names and agent_tuning_enabled(
                "tool_name_listing", getattr(s.ctx, "workspace_id", None)
            ):
                from agent.prompt_visibility import UNMATERIALIZED_TOOL_HINT
                tool_part.error += " " + UNMATERIALIZED_TOOL_HINT
        return ToolCallPreparation.ready(_ToolCallOutcome(tool_part))

    # Validation and doom-loop guards are ordered preparation, not
    # body work: later calls never overtake them into permission.
    from assistant.review_repair import repair_mode, permits_tool, instruction, REPAIR_ONLY
    review_mode = repair_mode([*s.doom_loop_history, *s.completed_tool_parts])
    if not permits_tool(review_mode, canonical_tool_id):
        tool_part.status = ToolStatus.ERROR
        tool_part.title = "Proposal correction is bounded"
        tool_part.error = instruction("reply")
        tool_part.metadata = {"blocked": True, "failure_code": REPAIR_ONLY}
        return ToolCallPreparation.ready(_ToolCallOutcome(tool_part,
            direct_result=ToolResult(title=tool_part.title, output=tool_part.error,
                metadata={**tool_part.metadata, "error": REPAIR_ONLY}),
            track_completed=True))
    from assistant.task_recovery import recovery_state, permits_tool as recovery_permits, instruction as recovery_instruction, RECOVERY_ONLY
    recovery = recovery_state([*s.doom_loop_history, *s.completed_tool_parts])
    if not recovery_permits(recovery, canonical_tool_id, tool_args):
        tool_part.status = ToolStatus.ERROR
        tool_part.title = "Continue the original task"
        tool_part.error = recovery_instruction(recovery)
        tool_part.metadata = {"blocked": True, "failure_code": RECOVERY_ONLY}
        return ToolCallPreparation.ready(_ToolCallOutcome(tool_part,
            direct_result=ToolResult(title=tool_part.title, output=tool_part.error,
                metadata={**tool_part.metadata, "error": RECOVERY_ONLY}),
            track_completed=True))
    prior_failure = unchanged_validation_failure(
        [*s.doom_loop_history, *s.completed_tool_parts],
        tool_name,
        tool_args,
    )
    if prior_failure:
        log.warning(
            "Blocked unchanged retry after %s: %s",
            prior_failure,
            tool_name,
        )
        tool_part.status = ToolStatus.ERROR
        tool_part.title = "Unchanged validation retry blocked"
        tool_part.error = (
            f"Identical retry blocked after {prior_failure}. Change the arguments using "
            "the previous result's corrected_prompt_template before calling this tool again."
        )
        tool_part.metadata = {
            "blocked": True,
            "failure_code": prior_failure,
        }
        return ToolCallPreparation.ready(_ToolCallOutcome(tool_part))

    if is_repeat_of_recent(s.doom_loop_history, tool_name, tool_args):
        log.warning(
            f"Doom loop detected: {tool_name} called "
            f"{DOOM_LOOP_THRESHOLD} times with same args"
        )
        tool_part.status = ToolStatus.ERROR
        tool_part.error = (
            f"Doom loop detected: '{tool_name}' has been called {DOOM_LOOP_THRESHOLD} "
            "consecutive times with identical arguments. Breaking the loop. "
            "Please try a different approach."
        )
        return ToolCallPreparation.ready(_ToolCallOutcome(tool_part))

    tool_info = s.execution_tools.get(str(canonical_tool_id))
    if tool_info is None:
        tool_part.status = ToolStatus.ERROR
        tool_part.error = f"Tool '{tool_name}' has no executable binding for this step."
        return ToolCallPreparation.ready(_ToolCallOutcome(tool_part))

    parallel_safe = _parallel_classifier(s, tc_event)()
    staged_hooks = all(hasattr(s.hooks, name) for name in (
        "prepare_execute",
        "dispatch_execute",
        "finalize_execute",
        "abandon_execute",
    ))
    if staged_hooks:
        from assistant.budget import AssistantBudgetExceeded
        try:
            hook_prepared = await s.hooks.prepare_execute(
                str(canonical_tool_id), tool_info.execute, tool_args, s.ctx,
                part_id=tool_part.id, isolate_context=parallel_safe,
            )
        except TaskSchedulingHeld:
            return ToolCallPreparation.ready(_held_outcome(s, tool_part))
        except AssistantBudgetExceeded as exc:
            return ToolCallPreparation.ready(_held_outcome(s, tool_part, error=exc))
        state["hook_prepared"] = hook_prepared
        if hook_prepared.blocked_result is not None:
            return ToolCallPreparation.ready(_ToolCallOutcome(
                tool_part,
                direct_result=hook_prepared.blocked_result,
                track_completed=True,
            ))

        async def staged_body() -> _ToolCallOutcome:
            await _assert_current(s)
            from question.question import QuestionSuspended
            from assistant.budget import AssistantBudgetExceeded
            try:
                hook_outcome = await s.hooks.dispatch_execute(hook_prepared)
            except QuestionSuspended as suspended:
                return _waiting_outcome(s, tool_part, suspended)
            except TaskSchedulingHeld:
                return _held_outcome(s, tool_part, started=getattr(
                    hook_prepared.run_ctx, "_body_started", None) is not None)
            except AssistantBudgetExceeded as exc:
                return _held_outcome(s, tool_part, error=exc, started=getattr(
                    hook_prepared.run_ctx, "_body_started", None) is not None)
            return _ToolCallOutcome(
                tool_part,
                hook_prepared=hook_prepared,
                hook_outcome=hook_outcome,
                track_completed=True,
            )

        return ToolCallPreparation.dispatch(staged_body)

    # Test/custom hook compatibility. Production ToolHooks always
    # uses the staged path above, so permission remains ordered.
    # Parallel calls must not share the mutable per-call fields on
    # ToolContext (message/part ids, cleanup callbacks).
    call_ctx = copy.copy(s.ctx) if parallel_safe else s.ctx
    call_ctx.message_id = s.assistant_info.id

    async def compatibility_body() -> _ToolCallOutcome:
        await _assert_current(s)
        from question.question import QuestionSuspended
        try:
            result = await s.hooks.wrap_execute(
                str(canonical_tool_id), tool_info.execute, tool_args, call_ctx,
                part_id=tool_part.id,
            )
        except QuestionSuspended as suspended:
            return _waiting_outcome(s, tool_part, suspended)
        return _ToolCallOutcome(
            tool_part,
            direct_result=result,
            track_completed=True,
        )

    return ToolCallPreparation.dispatch(compatibility_body)


async def _abort_tool_call(s: _Step, state: dict, tc_event: dict) -> _ToolCallOutcome:
    """The step stopped before this call's body was dispatched."""
    hook_prepared = state.get("hook_prepared")
    if hook_prepared is not None and hasattr(s.hooks, "abandon_execute"):
        await s.hooks.abandon_execute(hook_prepared)
    tool_part = state.get("tool_part")
    is_new = bool(state.get("is_new", False))
    if not isinstance(tool_part, ToolPartData):
        tool_part, is_new = _part_for_call(s,
            tc_event,
            status=ToolStatus.ERROR,
        )
    tool_part.status = ToolStatus.ERROR
    tool_part.title = "Tool call aborted before dispatch"
    tool_part.error = "Tool call aborted before dispatch."
    tool_part.metadata = {
        "blocked": True,
        "failure_code": "aborted_before_dispatch",
    }
    return _ToolCallOutcome(tool_part, is_new=is_new)


async def _time_out_tool_call(s: _Step, state: dict, tc_event: dict, timeout_seconds: float) -> _ToolCallOutcome:
    """Turn a cancelled body into this call's ordered error slot."""
    hook_prepared = state.get("hook_prepared")
    tool_part = state.get("tool_part")
    if not isinstance(tool_part, ToolPartData):  # pragma: no cover
        tool_part, _is_new = _part_for_call(s,
            tc_event,
            status=ToolStatus.ERROR,
        )

    if hook_prepared is not None:
        if hasattr(s.hooks, "timeout_execute"):
            hook_outcome = await s.hooks.timeout_execute(
                hook_prepared,
                timeout_seconds,
            )
            return _ToolCallOutcome(
                tool_part,
                hook_prepared=hook_prepared,
                hook_outcome=hook_outcome,
                track_completed=True,
            )
        if hasattr(s.hooks, "abandon_execute"):
            await s.hooks.abandon_execute(hook_prepared)

    # Compatibility hooks do not expose staged terminal events,
    # but their ToolPart still receives the same canonical result.
    duration = f"{timeout_seconds:g}"
    return _ToolCallOutcome(
        tool_part,
        direct_result=ToolResult(
            title=f"{tc_event['tool']} timed out",
            output=(
                "Tool execution exceeded "
                f"{duration} seconds and was cancelled."
            ),
            metadata={
                "error": True,
                "failure_code": "tool_timeout",
            },
        ),
        track_completed=True,
    )


async def _commit_tool_call(s: _Step, state: dict, outcome: _ToolCallOutcome) -> None:
    """Commit one call's result in model order: ToolPart, agent switch, finish reason."""
    from agent.recording import record as record_trace
    await _assert_current(s)
    result = outcome.direct_result
    if result is not None and result.metadata.get("waiting_input"):
        s.finish_reason = "waiting_input"
        s.completed_tool_parts.append(outcome.tool_part)
        # ask() already committed the full waiting part atomically.
        return
    if outcome.hook_prepared is not None:
        result = await s.hooks.finalize_execute(
            outcome.hook_prepared,
            outcome.hook_outcome,
        )
        await _assert_current(s)

    if "hook_prepared" not in state and result is None:
        await record_trace("tool.finished", {"tool": outcome.tool_part.tool,
            "status": "failed", "error": outcome.tool_part.error,
            "reason": "not_executed"}, context=state.get("trace_context"))

    if result is not None:
        requested_switch = result.metadata.get("agent_switch")
        # Preserve the serial processor's contract: each committed
        # result replaces this step-level field, including with
        # None when a later call carries no switch.
        s.agent_switch = requested_switch
        if requested_switch:
            try:
                get_agent(requested_switch)
                await update_session(
                    s.session_id,
                    user_id=s.user_id,
                    agent=requested_switch,
                    run_fence=s.run_fence,
                )
                log.info(f"Agent switched to {requested_switch}")
            except ValueError:
                log.warning(f"Unknown agent for switch: {requested_switch}")

        outcome.tool_part.status = (
            ToolStatus.COMPLETED
            if not result.metadata.get("error")
            else ToolStatus.ERROR
        )
        outcome.tool_part.output = result.output
        outcome.tool_part.title = result.title
        outcome.tool_part.error = (
            result.output if result.metadata.get("error") else None
        )
        outcome.tool_part.metadata = persisted_tool_metadata(result.metadata)
        if outcome.track_completed:
            s.completed_tool_parts.append(outcome.tool_part)
        if result.metadata.get("plan_ready"):
            s.finish_reason = "stop"

    await save_part(
        outcome.tool_part,
        is_new=outcome.is_new,
        user_id=s.user_id,
        run_fence=s.run_fence,
    )


async def _on_context_overflow(s: _Step) -> None:
    """The provider rejected the request as too large: ask for a compaction."""
    await _assert_current(s)
    await compact_after_overflow(s.session_id, user_id=s.user_id,
                                 messages=await _history_for_compaction(
                                     s.session_id, s.user_id, s.run_fence
                                 ),
                                 model_id=s.model_id,
                                 run_fence=s.run_fence)
    s.finish_reason = "compact"


async def _on_scheduling_held(s: _Step) -> None:
    """A durable hold stops dispatch; the step still closes."""
    s.abort.set()
    s.finish_reason = "aborted"


async def _on_step_error(s: _Step, e: Exception) -> StepResult | None:
    """Checkpoint partial output and classify the failure as RETRY or ERROR."""
    from question.runtime import RunRevoked
    if s.reasoning_part_id and s.collected_reasoning:
        try:
            await _persist_part(s, ReasoningPart(id=s.reasoning_part_id, text=s.collected_reasoning,
                session_id=s.session_id, message_id=s.assistant_info.id), user_id=s.user_id, run_fence=s.run_fence)
        except Exception as checkpoint_error:
            if isinstance(checkpoint_error, RunRevoked):
                raise
            log.warning("Could not checkpoint partial reasoning after LLM failure", exc_info=True)
    # Preserve partial prose as process narration before returning early;
    # the normal final-save block below is skipped by both retry and error
    # outcomes, and leaving channel unset makes a legacy client guess.
    if s.text_part_id and s.collected_text:
        try:
            await _persist_part(s,
                TextPart(
                    id=s.text_part_id,
                    text=s.collected_text,
                    channel="commentary",
                    session_id=s.session_id,
                    message_id=s.assistant_info.id,
                ),
                user_id=s.user_id,
                run_fence=s.run_fence,
            )
        except Exception as checkpoint_error:
            if isinstance(checkpoint_error, RunRevoked):
                raise
            log.warning("Could not checkpoint partial text after LLM failure", exc_info=True)
    retry_msg = is_retryable(e)
    error_message = str(e).strip() or type(e).__name__
    # Desktop preparation failures speak to the user in their own words;
    # the exact ledger wording stays in the log line below.
    public_message = getattr(e, "user_message", None)
    public_message = public_message if isinstance(public_message, str) and public_message.strip() else error_message
    error_code = getattr(e, "code", None)
    error_code = error_code if isinstance(error_code, str) and error_code else None
    if retry_msg and not s.provider_event_received:
        # Classify only. Whether to retry at all, and how long to wait, is
        # retry *policy* — it belongs to the caller that owns the attempt
        # counter, not to a single step. A partially consumed response is
        # never replay-safe, even when its transport error is transient.
        return StepResult(
            outcome=StepOutcome.RETRY,
            retry_reason=retry_msg,
            retry_error=e,
            error=error_message,
            duration=time.time() - s.step_start_time,
        )
    log.error("LLM error in session %s: %s", s.session_id, error_message)
    if (retry_msg and s.provider_event_received and not s.stream_finished
            and not getattr(e, "user_message", None)):
        # A transient provider failure after output began: the raw SDK
        # text ("litellm.ServiceUnavailableError: ...") stays in the log.
        public_message = STREAM_INTERRUPTED_MESSAGE
    s.assistant_info.error = {"message": public_message, **({"code": error_code} if error_code else {})}
    await _persist_message(s, s.assistant_info, user_id=s.user_id)
    return StepResult(
        outcome=StepOutcome.ERROR,
        error=public_message,
        error_code=error_code,
        duration=time.time() - s.step_start_time,
    )


async def _finish_response(s: _Step) -> StepResult:
    """Persist the final text and reasoning and report the step."""
    # Save final reasoning part (full text)
    if s.reasoning_part_id and s.collected_reasoning:
        final_reasoning = ReasoningPart(
            id=s.reasoning_part_id,
            text=s.collected_reasoning,
            session_id=s.session_id,
            message_id=s.assistant_info.id,
        )
        await _persist_part(s, final_reasoning, user_id=s.user_id)

    # Save final text part (full text)
    if s.text_part_id and s.collected_text:
        final_text = TextPart(
            id=s.text_part_id,
            text=s.collected_text,
            # A step that hands control to tools is narration, not the answer.
            # Persisting that distinction prevents a stopped/interrupted run
            # from presenting "I will continue..." as its final response.
            channel="final" if s.finish_reason == "stop" else "commentary",
            session_id=s.session_id,
            message_id=s.assistant_info.id,
        )
        await _persist_part(s, final_text, user_id=s.user_id)

    await _assert_current(s)
    return StepResult(
        outcome=StepOutcome.COMPACT if s.finish_reason == "compact" else StepOutcome.CONTINUE,
        finish_reason=s.finish_reason,
        text=s.collected_text,
        reasoning=s.collected_reasoning,
        usage=s.total_usage,
        completed_tool_parts=s.completed_tool_parts,
        agent_switch=s.agent_switch,
        duration=time.time() - s.step_start_time,
    )
