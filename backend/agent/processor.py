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
``_run_tool_calls`` (each call a scheduler slot: ``_prepare_tool_call`` resolves,
authorises and hands over the body, then ``_commit_tool_call`` ...), the exception
handlers and ``_finish_response``.
Transport retry policy lives in ``agent/model/provider_retry.py``; overflow compaction goes
through ``agent/context_pressure.py``.
"""
from __future__ import annotations

import asyncio
from contextlib import aclosing
import copy
import functools
import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Mapping

from agent.agent import get_agent
from agent.context.pressure import compact_after_overflow
from agent.doom_loop import DOOM_LOOP_THRESHOLD, is_repeat_of_recent
from agent.run_fence import LeaseLostError
from agent.extensions import Outcome, outcome_of, refusal_of
from agent.hooks import ToolHooks
from agent.model.llm import stream_llm
from agent.tools.runtime import StepToolBinding
from agent.model.stream import iter_until_abort as _iter_until_abort
from agent.model.provider_retry import InterruptedStream, provider_events
from agent.model.retry import ContextOverflowError, is_context_overflow, is_retryable
from agent.tools.result_metadata import ToolDispatchOutcome, persisted_tool_metadata
from agent.step_result import StepOutcome, StepResult  # noqa: F401 - re-exported for the loop and tests
from agent.tools.scheduler import (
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
from tool.framework.tool import ToolContext, ToolInfo, ToolResult, call_interaction

log = create_logger("agent.processor")

#: Tool-call ids we persist are bounded and sanitised. OpenAI's Responses API
#: accepts at most 64 characters and only letters, digits, underscore and dash;
#: history is replayed to whichever provider is configured now, not the one
#: that produced it. Gemini's ids violate both rules — a kilobytes-long base64
#: thought signature — so an unfiltered id poisons the conversation for every
#: later provider.
MAX_CALL_ID = 64
_CALL_ID_ILLEGAL = re.compile(r"[^A-Za-z0-9_-]")
_CALL_ID_DIGEST_SUFFIX = re.compile(r"_[0-9a-f]{12}\Z")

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

STREAM_INTERRUPTED_MESSAGE = "模型服务中途断开。已完成的内容会保留，请稍后重试。"


def _needs_runtime_preparation(tool_info, args, lookup, provider_to_canonical=None) -> bool:
    """Use the frozen tool contract, not the user's wording, to select snapshots."""
    from tool.framework.tool import needs_sandbox
    if needs_sandbox(getattr(tool_info, "sandbox_required", True), args):
        return True
    if getattr(tool_info, "id", None) != "batch":
        return False
    from pydantic import ValidationError
    from tool.framework.batch import canonical_batch_calls
    try:
        return any(
            name == "batch" or needs_sandbox(getattr(child, "sandbox_required", True), params)
            for name, params, child in canonical_batch_calls([("batch", args)], lookup, provider_to_canonical)
        )
    except ValidationError:
        return True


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


def sanitize_call_id(raw: str, *, synthetic: bool = False) -> str:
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
    if not value:
        return "call"
    cleaned = _CALL_ID_ILLEGAL.sub("_", value).rstrip("_-")
    # A literal provider id can itself look like the result of normalization.
    # Keep generated digest suffixes in their own namespace.
    if cleaned == value and len(cleaned) <= MAX_CALL_ID and not _CALL_ID_DIGEST_SUFFIX.search(value):
        return cleaned
    # Existing fallback and diagnostic ids must remain stable on retry. A real
    # provider id with exactly the same seed gets its own readable prefix.
    if not synthetic and value.startswith(("generated:", "conflict:", "duplicate:")):
        cleaned = "provider_" + cleaned
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
    head_budget = MAX_CALL_ID - len(digest) - 1
    head = cleaned[:head_budget].rstrip("_-") or "call"
    return f"{head}_{digest}"


def _tool_call_payload_key(event: dict) -> str:
    """Stable identity for duplicate/collision checks without logging args."""
    return json.dumps(
        {
            "tool": event.get("tool", ""),
            "args": event.get("arguments_raw") if event.get("malformed_arguments") else event.get("args") or {},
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
            raw_id or f"generated:{index}:{payload_key}", synthetic=not raw_id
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


@dataclass(frozen=True, slots=True)
class InputCall:
    """One call a person's input made to a tool (``ToolInfo.input_calls``), ready to record."""

    tool: ToolInfo
    input_part_id: str
    index: int
    arguments: dict
    result: ToolResult


def input_call_id(session_id: str, input_part_id: str, tool_id: str, index: int) -> str:
    """The call id of an input's ``index``-th call to ``tool_id``: the same on every retry of its step."""
    seed = f"{session_id}\0{input_part_id}\0{tool_id}\0{index}"
    return "input_" + hashlib.sha256(seed.encode()).hexdigest()[:48]


async def record_input_calls(
    calls: list[InputCall],
    *,
    ctx: ToolContext,
    binding: StepToolBinding,
    parent_id: str,
    model_id: str,
    agent: str,
) -> str:
    """Record a person's input calls as one finished assistant message of completed tool parts.

    The model reads them as calls already made, before its first request of
    the step: the turn's later requests, pruning and compaction treat them as
    ordinary tool history. Like the model's own calls, each part takes its
    provider identity from the step's binding (a tool the step does not offer
    keeps its id as its wire name) and its ``stream_seq`` from its position in
    the message, and each result is bounded like a dispatched one. The message
    and its parts commit in one fenced transaction, under ``input_call_id``
    call ids, so a retried step finds them instead of recording them again.
    Returns the message id.
    """
    from session.event_append import prepare_agent_event_write
    from session.session import create_assistant_message_locked, save_part_locked
    from db.base import get_db_session
    from tool.framework.tool import bounded_result

    wire_by_canonical = {str(canonical): str(wire) for wire, canonical in binding.provider_to_canonical.items()}
    parts = []
    for sequence, call in enumerate(calls):
        tool_id = call.tool.canonical_id or call.tool.id
        result = await bounded_result(call.result, ctx, narrowable=call.tool.narrowable_output,
                                      runs_in_sandbox=False, duration=0.0)
        failed = bool(result.metadata.get("error") or result.metadata.get("blocked"))
        parts.append(ToolPartData(
            tool=call.tool.id,
            status=ToolStatus.ERROR if failed else ToolStatus.COMPLETED,
            input=dict(call.arguments),
            output=result.output,
            error=result.output if failed else None,
            title=result.title,
            call_id=input_call_id(ctx.session_id, call.input_part_id, tool_id, call.index),
            canonical_tool_id=tool_id,
            wire_tool_name=_persistable_wire_name(wire_by_canonical.get(tool_id) or call.tool.id),
            provider_binding_digest=binding.provider_digest,
            provider_dialect=binding.dialect,
            stream_seq=sequence,
            metadata=persisted_tool_metadata(result.metadata, call.tool),
            session_id=ctx.session_id,
        ))
    async with get_db_session() as db:
        session_row = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id,
                                                      run_fence=ctx.run_fence)
        info = await create_assistant_message_locked(db, session_row, parent_id, model_id=model_id, agent=agent,
                                                     run_fence=ctx.run_fence, finish="tool_calls")
        for part in parts:
            part.message_id = info.id
            await save_part_locked(db, session_row, part, is_new=True, user_id=ctx.user_id, run_fence=ctx.run_fence)
    return info.id


@dataclass
class _ToolCallOutcome:
    """One scheduler slot awaiting model-order result commit."""

    tool_part: ToolPartData
    direct_result: ToolResult | None = None
    hook_prepared: object | None = None
    hook_outcome: object | None = None
    track_completed: bool = False
    is_new: bool = False


async def _history_for_compaction(
    session_id: str,
    user_id: str,
    run_fence: tuple[str, str, int] | None,
) -> list:
    """Load preserved-tail history from the canonical Agent-event Surface."""
    from session.request_checkpoint import load_canonical_model_surface

    surface = await load_canonical_model_surface(
        session_id,
        user_id=user_id,
        run_fence=run_fence,
    )
    return list(surface.messages)


@dataclass(slots=True)
class StreamAttemptParts:
    """Provisional presentation owned by one assistant message across admitted attempts."""

    text_id: str | None = None
    reasoning_id: str | None = None
    cards: dict[int, ToolPartData] = field(default_factory=dict)

    async def close_pending(self, *, user_id: str, run_fence) -> None:
        for card in self.cards.values():
            await save_part(_not_started(card), user_id=user_id, run_fence=run_fence)
        self.cards.clear()


def _not_started(card: ToolPartData) -> ToolPartData:
    from agent.recovery import TOOL_NOT_STARTED
    return card.model_copy(update={
        "status": ToolStatus.ERROR,
        "error": "Tool was not started before recovery. It was not executed.",
        "metadata": {**(card.metadata or {}), "recovery_code": TOOL_NOT_STARTED},
    })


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
        "session_id", "user_id", "agent_def", "system", "llm_messages", "tools",
        "model_id", "ctx", "hooks", "assistant_info", "abort", "doom_loop_history",
        "user_variant", "prompt_tokens", "tool_choice", "binding", "prompt_cache_key", "tool_body_timeout_seconds", "before_tools",
        # first set in _open_step
        "run_ticket", "collected_text", "collected_reasoning", "text_part_id",
        "reasoning_part_id", "text_checkpoint_at", "reasoning_checkpoint_at",
        "pending_tool_calls", "streaming_tool_parts", "finish_event", "finish_reason",
        "completed_tool_parts", "agent_switch", "step_start_time", "provider_event_received",
        "stale_tool_indexes", "streaming_tool_cards", "stream_finished",
        "response_executable", "run_fence", "visible_wire_names",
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
    agent_def,
    system: list[str],
    llm_messages: list[dict],
    tools: Mapping,
    model_id: str,
    ctx: ToolContext,
    hooks: ToolHooks,
    assistant_info,
    abort,
    doom_loop_history: list,
    binding: StepToolBinding,
    user_variant: str | None = None,
    prompt_tokens: int = 0,
    tool_choice: str | None = None,
    prompt_cache_key: str = "",
    tool_body_timeout_seconds: float | None = None,
    before_tools=None,
    attempt_parts: StreamAttemptParts | None = None,
) -> StepResult:
    """Run one LLM turn: stream it, persist its parts, execute its tool calls.

    ``binding`` is the step's execution frontier and wire identity: the loop
    binds it from the step's catalogue (``ToolRuntime.bind_provider``) and its
    retries reuse it. `doom_loop_history` is read, never written — new parts
    come back on the result so the caller stays the only writer.
    """
    from agent.run_fence import RunRevoked
    s = _Step(
        session_id=session_id,
        user_id=user_id,
        agent_def=agent_def,
        system=system,
        llm_messages=llm_messages,
        tools=tools,
        model_id=model_id,
        ctx=ctx,
        hooks=hooks,
        assistant_info=assistant_info,
        abort=abort,
        doom_loop_history=doom_loop_history,
        user_variant=user_variant,
        prompt_tokens=prompt_tokens,
        tool_choice=tool_choice,
        binding=binding,
        prompt_cache_key=prompt_cache_key,
        tool_body_timeout_seconds=tool_body_timeout_seconds,
        before_tools=before_tools,
    )
    await _open_step(s, attempt_parts)
    try:
        await _stream_response(s)
        result = await _close_stream(s)
        if result is not None:
            return result
        await _validate_tool_calls(s)
        await _run_tool_calls(s)
    except InterruptedStream as interrupted:
        if interrupted.usage is not None:
            s.finish_event["usage"] = interrupted.usage
        if attempt_parts is not None:
            attempt_parts.text_id, attempt_parts.reasoning_id = s.text_part_id, s.reasoning_part_id
        return await _on_step_error(s, interrupted.error,
                                    interrupted=attempt_parts is not None and not _stop_requested(s))
    except ContextOverflowError:
        await _on_context_overflow(s)
    except LeaseLostError:
        raise
    except Exception as e:
        if isinstance(e, RunRevoked):
            raise
        if outcome_of(e) is not Outcome.ABORT:
            return await _on_step_error(s, e)
        await _on_scheduling_held(s)
    return await _finish_response(s)


async def _open_step(s: _Step, attempt_parts: StreamAttemptParts | None) -> None:
    """Bind the step's execution frontier and provider identity to the ToolContext."""
    from question.runtime import current_run
    s.run_ticket = current_run.get()

    s.collected_text = ""
    s.collected_reasoning = ""
    s.text_part_id = attempt_parts.text_id if attempt_parts else None
    s.reasoning_part_id = attempt_parts.reasoning_id if attempt_parts else None
    s.text_checkpoint_at = 0.0
    s.reasoning_checkpoint_at = 0.0
    s.pending_tool_calls = []      # collected during the stream, executed after
    s.finish_event = {}
    s.finish_reason = "unknown"
    # The finish event said the reply was cut at the output limit and kept.
    s.completed_tool_parts = []
    s.agent_switch = None
    s.step_start_time = time.time()
    s.provider_event_received = False
    # Tool cards left over from a withdrawn response, by stream index. A
    # replayed response reuses them; whatever it does not reuse is closed.
    s.streaming_tool_cards = attempt_parts.cards if attempt_parts else {}
    s.streaming_tool_parts = {index: card.id for index, card in s.streaming_tool_cards.items()}
    s.stale_tool_indexes = set(s.streaming_tool_parts)
    # True once the provider stream has ended; failures after that point come
    # from tool execution, not from the model response.
    s.stream_finished = False
    executable_ids = s.binding.executable_ids
    s.response_executable = set(executable_ids)
    s.run_fence = getattr(s.ctx, "run_fence", None)
    if s.ctx.message_id != s.assistant_info.id:
        s.ctx._step_state = {}
    s.ctx._step_tool_binding = s.binding
    s.visible_wire_names = tuple(sorted(
        name
        for name, canonical_id in s.binding.provider_to_canonical.items()
        if canonical_id in executable_ids and name in s.tools
    ))
    # Nested dispatchers must observe the same execution frontier as direct
    # calls; the complete eligible catalogue is never placed here.
    s.ctx.available_tools = frozenset(s.response_executable)
    s.ctx._tool_execution_lookup = s.binding.execution_lookup
    if s.text_part_id or s.reasoning_part_id:
        await _withdraw_partial_response(s)


def _stop_requested(s: _Step) -> bool:
    """A revoked run stops dispatching exactly like an aborted one (0 SQL)."""
    from agent.run_fence import is_revoked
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

    async with aclosing(_iter_until_abort(provider_events(_open_provider_stream(s)), s.abort)) as events:
        async for event in events:
            if event.get("trajectory_context") is not None:
                recording.attach(s.ctx, event["trajectory_context"])
            # Only the transport classifier may request withdrawal after progress.
            # Failures while persisting a card or dispatching tools are never replayed.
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
    if s.abort.is_set() and s.finish_reason == "unknown":
        s.finish_reason = "aborted"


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
    if s.reasoning_part_id:
        await _persist_part(s, ReasoningPart(id=s.reasoning_part_id, text="",
            session_id=s.session_id, message_id=s.assistant_info.id), user_id=s.user_id)
    if s.text_part_id:
        await _persist_part(s, TextPart(id=s.text_part_id, text="",
            session_id=s.session_id, message_id=s.assistant_info.id), user_id=s.user_id)
    s.text_checkpoint_at = s.reasoning_checkpoint_at = time.monotonic()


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
        # One attempt owns this dictionary. Closing a stopped stream cannot yield
        # a terminal event, but settlement can still hand its receipt to the step.
        on_usage_settled=lambda usage: s.finish_event.update(usage=usage),
    )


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
    if s.ctx.exposure.native_binding is None or s.ctx.exposure.native_capability_key is None:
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
        binding=s.ctx.exposure.native_binding,
        capability_key_digest=s.ctx.exposure.native_capability_key.digest(),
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
    if s.ctx.exposure.native_binding is None or s.ctx.exposure.native_capability_key is None:
        raise RuntimeError("native reveal arrived without a capability binding")
    catalogue = s.ctx.exposure.catalog
    canonical_id = str(event.get("canonical_tool_id") or "")
    entry = (
        catalogue.entries.get(canonical_id)
        if catalogue is not None
        else None
    )
    native_plan = s.ctx.exposure.native_plan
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
            binding=s.ctx.exposure.native_binding,
            capability_key_digest=s.ctx.exposure.native_capability_key.digest(),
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
        binding=s.ctx.exposure.native_binding,
        capability_key_digest=s.ctx.exposure.native_capability_key.digest(),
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
            capability_key_digest=s.ctx.exposure.native_capability_key.digest(),
            response_chain_id=event["response_chain_id"],
        ),
        ttl_seconds=s.ctx.exposure.native_reveal_ttl_seconds,
        max_reveals=s.ctx.exposure.native_max_persisted_reveals,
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
            wire_to_canonical=s.binding.provider_to_canonical,
            provider_binding_digest=s.binding.provider_digest,
            provider_dialect=s.binding.dialect,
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
    """The response finished: keep its reason, usage and whether it was cut at the output limit."""
    s.finish_reason = event.get("reason", "stop")
    s.finish_event = event


async def _on_error_event(s: _Step, event) -> None:
    """An error envelope: a context overflow asks for compaction, anything else is raised."""
    if event.get("usage") is not None:
        s.finish_event["usage"] = event["usage"]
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
        await _persist_part(s, _not_started(stale_card), user_id=s.user_id)
    s.stale_tool_indexes.clear()
    # Completed streams transfer the pending cards to ordered tool dispatch.
    s.streaming_tool_cards.clear()
    s.stream_finished = True

    if (s.finish_reason in ("stop", "unknown") and not s.pending_tool_calls and not s.collected_text.strip()
            and not s.collected_reasoning.strip() and not int((s.finish_event.get("usage") or {}).get("output") or 0)):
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
            usage=s.finish_event.get("usage") or {},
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
    # safe-looking prefix of calls to cause side effects. A reply without
    # calls has nothing to fence here: _finish_response fences its end.
    if not s.pending_tool_calls:
        return
    await _assert_current(s)
    original_tool_calls = s.pending_tool_calls
    s.pending_tool_calls, duplicate_indexes, has_call_id_conflict = (
        prepare_tool_call_batch(original_tool_calls)
    )
    from tool.framework.batch import check_response_batch
    candidates = [event for event in s.pending_tool_calls if not event.get("malformed_arguments")]
    batch_failure, invalid_batches = check_response_batch(
        ((event["tool"], event.get("args") or {}) for event in candidates),
        s.binding.execution_lookup, s.binding.provider_to_canonical,
    )
    for index, failure in invalid_batches.items():
        candidates[index]["_invalid_batch"] = failure

    if has_call_id_conflict or batch_failure is not None:
        reason = batch_failure.metadata["failure_code"] if batch_failure is not None else "conflicting_provider_call_id"
        log.warning(
            "Rejected assistant tool-call batch before dispatch (count=%d reason=%s)",
            len(original_tool_calls),
            reason,
        )
        for tc_idx, tc_event in enumerate(original_tool_calls):
            collision_id = sanitize_call_id(
                f"conflict:{tc_idx}:{tc_event.get('call_id') or ''}:"
                f"{_tool_call_payload_key(tc_event)}", synthetic=True,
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
                    wire_to_canonical=s.binding.provider_to_canonical,
                    provider_binding_digest=s.binding.provider_digest,
                    provider_dialect=s.binding.dialect,
                ),
                error=batch_failure.output if batch_failure is not None else (
                    "Provider returned conflicting tool calls with the same call id; "
                    "the entire batch was blocked before execution."
                ),
                title=batch_failure.title if batch_failure is not None else "Conflicting tool call ids blocked",
                metadata=batch_failure.metadata if batch_failure is not None else {"blocked": True},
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
                s.binding.execution_lookup.get(s.binding.provider_to_canonical.get(wire_name, wire_name)))
            await record_trace("tool.requested", {"tool": wire_name,
                "provider_call_id": tc_event.get("call_id"), "arguments_raw": tc_event.get("arguments_raw"),
                "requested_arguments": public_value(tc_event.get("args") or {}),
                "schema": schema, "schema_source": schema_source}, context=rejected_trace)
            await record_trace("tool.finished", {"tool": wire_name, "status": "denied",
                "reason": reason, "duration_ms": None,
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
    if not has_call_id_conflict and batch_failure is None:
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
                    f"{_tool_call_payload_key(duplicate_event)}", synthetic=True,
                ),
                **_tool_part_runtime_identity(
                    duplicate_event,
                    stream_seq=_event_stream_seq(
                        duplicate_event,
                        duplicate_index,
                    ),
                    wire_to_canonical=s.binding.provider_to_canonical,
                    provider_binding_digest=s.binding.provider_digest,
                    provider_dialect=s.binding.dialect,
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
                s.binding.execution_lookup.get(s.binding.provider_to_canonical.get(call["tool"])),
                call["args"], s.binding.execution_lookup, s.binding.provider_to_canonical)
                for call in s.pending_tool_calls if not (call.get("malformed_arguments") or call.get("_invalid_batch")))):
        await _assert_current(s)
        await s.before_tools()
    s.ctx.message_id = s.assistant_info.id

    # Every call ends in its fenced commit (_commit_tool_call), and the step
    # ends in _finish_response's fence: no check of its own follows the batch.
    await run_ordered_tool_calls(
        [_scheduled_call(s, tc_event) for tc_event in s.pending_tool_calls],
        s.abort,
        body_timeout_seconds=s.tool_body_timeout_seconds,
    )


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
                wire_to_canonical=s.binding.provider_to_canonical,
                provider_binding_digest=s.binding.provider_digest,
                provider_dialect=s.binding.dialect,
            ),
            session_id=s.session_id,
            message_id=s.assistant_info.id,
        ),
        not bool(existing_part_id),
    )


@dataclass(slots=True)
class _ToolCallSlot:
    """One frozen identity and its mutable preparation before the ordered commit."""

    canonical_id: str | None
    tool: ToolInfo | None
    tool_part: ToolPartData | None = None
    is_new: bool = False
    hook_prepared: object | None = None
    trace_context: object | None = None

    def is_parallel_safe(self) -> bool:
        # A live downgrade of this bound tool must still serialize unstarted calls.
        return getattr(self.tool, "parallel_safe", False) is True


def _scheduled_call(s: _Step, tc_event: dict) -> ScheduledToolCall:
    """One call's scheduler slot: prepare, run, commit, abort, time out."""
    from tool.framework.tool import tool_body_timeout
    canonical_id = s.binding.provider_to_canonical.get(tc_event["tool"])
    tool = s.binding.execution_lookup.get(canonical_id) if canonical_id is not None else None
    state = _ToolCallSlot(canonical_id, tool)
    return ScheduledToolCall(
        prepare=functools.partial(_prepare_tool_call, s, state, tc_event),
        commit=functools.partial(_commit_tool_call, s, state),
        aborted_before_dispatch=functools.partial(_abort_tool_call, s, state, tc_event),
        timed_out=functools.partial(_time_out_tool_call, s, state, tc_event),
        parallel_safe=state.is_parallel_safe,
        body_timeout=lambda: tool_body_timeout(tool, tc_event["args"], s.ctx),
    )


#: The outcomes that stop a tool call where it is: its card closes, and the step aborts.
_STOPS_TOOL_CALL = frozenset({Outcome.ABORT, Outcome.END_TURN})


def _stopped_call(error: BaseException):
    """``error``'s refusal when it stops a tool call (a Task hold, a spent turn budget), else None."""
    refusal = refusal_of(error)
    return refusal if refusal is not None and refusal.outcome in _STOPS_TOOL_CALL else None


def _held_outcome(s: _Step, tool_part, refusal, *, started=False):
    """A call stopped by a held Task or a spent turn budget (``refusal``); the step aborts."""
    s.abort.set()
    tool_part.status = ToolStatus.ERROR
    tool_part.title = refusal.title
    tool_part.error = refusal.tool_error(started)
    tool_part.metadata = {**(tool_part.metadata or {}), "failure_code": refusal.code,
        "execution_outcome": "unknown" if started else "not_started"}
    return _ToolCallOutcome(tool_part)


async def _prepare_tool_call(s: _Step, state: _ToolCallSlot, tc_event: dict) -> ToolCallPreparation:
    """Prepare one call in model order: resolve its card, authorise it, then hand over its body."""
    refused = await _resolve_tool_call(s, state, tc_event)
    if refused is None:
        refused = await _authorise_tool_call(s, state, tc_event)
    if refused is not None:
        return ToolCallPreparation.ready(refused)
    return ToolCallPreparation.dispatch(_tool_call_body(s, state, tc_event))


async def _resolve_tool_call(s: _Step, state: _ToolCallSlot, tc_event: dict) -> _ToolCallOutcome | None:
    """Open the call's card and trace; refuse a malformed, waiting or unmaterialized call.

    The card's save is fenced; a refusal returned before it is fenced by its commit.
    """
    from agent import recording
    from agent.recording import record as record_trace
    tool_name = tc_event["tool"]
    tool_args = tc_event["args"]
    canonical_tool_id = state.canonical_id
    native_error_code = tc_event.get("native_error_code")
    tool_part, is_new = _part_for_call(s,
        tc_event,
        status=ToolStatus.RUNNING,
    )
    state.tool_part = tool_part
    state.is_new = is_new
    from agent.recording import public_value, requested_tool_schema
    tool_info = state.tool
    call_trace = recording.context_of(s.ctx)
    if call_trace is not None:
        call_trace = call_trace.derive(call_id=tool_part.id, part_id=tool_part.id,
                                      message_id=s.assistant_info.id)
    state.trace_context = call_trace
    schema, schema_source = requested_tool_schema(s.ctx, tool_name, tool_info)
    await record_trace("tool.requested", {"tool": tool_name,
        "provider_call_id": tc_event.get("call_id"), "arguments_raw": tc_event.get("arguments_raw"),
        "requested_arguments": public_value(tool_args), "schema": schema,
        "schema_source": schema_source}, context=call_trace)
    s.ctx._requested_part_id = tool_part.id
    recording.note_tool_request(s.ctx, tool_info, tc_event.get("call_id"), tc_event.get("arguments_raw"))
    failure = tc_event.get("_invalid_batch")
    if tc_event.get("malformed_arguments"):
        failure = ToolResult(title="Invalid tool arguments",
            output="The completed call did not contain a valid JSON object. Send a corrected call.",
            metadata={"blocked": True, "failure_code": "invalid_arguments"})
    if failure is not None:
        tool_part.status = ToolStatus.ERROR
        tool_part.title, tool_part.error = failure.title, failure.output
        tool_part.metadata = {**failure.metadata, "execution_outcome": "not_started"}
        return _ToolCallOutcome(tool_part, is_new=is_new)
    if _waits_for_answers(s, tool_part, tool_info, tool_args):
        return _ToolCallOutcome(tool_part, is_new=is_new)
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
            if "capability_search" in s.visible_wire_names:
                from agent.tools.prompt_visibility import UNMATERIALIZED_TOOL_HINT
                tool_part.error += " " + UNMATERIALIZED_TOOL_HINT
        return _ToolCallOutcome(tool_part)
    return None


def _waits_for_answers(s: _Step, tool_part, tool_info, tool_args) -> bool:
    """Close the card of a call that must wait for the pending questions; True when it waits.

    A call that asks the person on its own card may run while another question waits.
    """
    if not (s.questions_waiting and call_interaction(tool_info, tool_args) == "none"):
        return False
    tool_part.status = ToolStatus.ERROR
    tool_part.title = "Waiting for user input"
    tool_part.error = "Not executed: answer the pending questions first, then re-evaluate this operation. No approval was granted."
    tool_part.metadata = {"blocked": True, "failure_code": "pending_question",
                          "execution_outcome": "not_started"}
    return True


async def _authorise_tool_call(s: _Step, state: _ToolCallSlot, tc_event: dict) -> _ToolCallOutcome | None:
    """Ordered guards and permission; a refusal closes the call before its body is dispatched."""
    tool_name = tc_event["tool"]
    tool_args = tc_event["args"]
    canonical_tool_id = state.canonical_id
    tool_part = state.tool_part
    tool_info = state.tool
    # Validation and doom-loop guards are ordered preparation, not
    # body work: later calls never overtake them into permission.
    # Modes the run's own tool results put it in (tool.restrict, agent.extensions.ToolHook:
    # the assistant's proposal repair, then task recovery) refuse calls outside them.
    from agent.extensions import tool_restrictions
    for restriction in tool_restrictions():
        mode = restriction.restrict([*s.doom_loop_history, *s.completed_tool_parts])
        if restriction.admits(mode, canonical_tool_id, tool_args):
            continue
        tool_part.status = ToolStatus.ERROR
        tool_part.title, tool_part.error, failure_code = restriction.refusal(mode)
        tool_part.metadata = {"blocked": True, "failure_code": failure_code}
        return _ToolCallOutcome(tool_part,
            direct_result=ToolResult(title=tool_part.title, output=tool_part.error,
                metadata={**tool_part.metadata, "error": failure_code}),
            track_completed=True)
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
        return _ToolCallOutcome(tool_part)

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
        return _ToolCallOutcome(tool_part)

    if tool_info is None:
        tool_part.status = ToolStatus.ERROR
        tool_part.error = f"Tool '{tool_name}' has no executable binding for this step."
        return _ToolCallOutcome(tool_part)

    if not _staged_hooks(s):
        return None
    from question.question import QuestionSuspended
    try:
        hook_prepared = await s.hooks.prepare_execute(
            str(canonical_tool_id), tool_info.execute, tool_args, s.ctx,
            part_id=tool_part.id, isolate_context=state.is_parallel_safe(), tool=tool_info,
        )
    except QuestionSuspended as suspended:
        # Its approval card outlives this process (question.approvals.authorize at shutdown).
        return _waiting_outcome(s, tool_part, suspended)
    except Exception as exc:
        stopped = _stopped_call(exc)
        if stopped is None:
            raise
        return _held_outcome(s, tool_part, stopped)
    state.hook_prepared = hook_prepared
    if hook_prepared.blocked_result is not None:
        return _ToolCallOutcome(
            tool_part,
            direct_result=hook_prepared.blocked_result,
            track_completed=True,
        )
    return None


def _staged_hooks(s: _Step) -> bool:
    return all(hasattr(s.hooks, name) for name in (
        "prepare_execute",
        "dispatch_execute",
        "finalize_execute",
        "abandon_execute",
    ))


def _tool_call_body(s: _Step, state: _ToolCallSlot, tc_event: dict):
    """The authorised call's body; a question it raises parks the call on its card."""
    tool_args = tc_event["args"]
    canonical_tool_id = state.canonical_id
    tool_part = state.tool_part
    tool_info = state.tool
    hook_prepared = state.hook_prepared
    if hook_prepared is not None:
        async def staged_body() -> _ToolCallOutcome:
            # dispatch_execute checks the lease and the turn at the dispatch boundary.
            from question.question import QuestionSuspended
            try:
                hook_outcome = await s.hooks.dispatch_execute(hook_prepared)
            except QuestionSuspended as suspended:
                return _waiting_outcome(s, tool_part, suspended)
            except Exception as exc:
                stopped = _stopped_call(exc)
                if stopped is None:
                    raise
                return _held_outcome(s, tool_part, stopped, started=getattr(
                    hook_prepared.run_ctx, "_body_started", None) is not None)
            return _ToolCallOutcome(
                tool_part,
                hook_prepared=hook_prepared,
                hook_outcome=hook_outcome,
                track_completed=True,
            )

        return staged_body

    # Test/custom hook compatibility. Production ToolHooks always
    # uses the staged path above, so permission remains ordered.
    # Parallel calls must not share the mutable per-call fields on
    # ToolContext (message/part ids, cleanup callbacks).
    call_ctx = copy.copy(s.ctx) if state.is_parallel_safe() else s.ctx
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

    return compatibility_body


async def _abort_tool_call(s: _Step, state: _ToolCallSlot, tc_event: dict) -> _ToolCallOutcome:
    """The step stopped before this call's body was dispatched."""
    hook_prepared = state.hook_prepared
    if hook_prepared is not None and hasattr(s.hooks, "abandon_execute"):
        await s.hooks.abandon_execute(hook_prepared)
    tool_part = state.tool_part
    is_new = state.is_new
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


async def _time_out_tool_call(s: _Step, state: _ToolCallSlot, tc_event: dict, timeout_seconds: float) -> _ToolCallOutcome:
    """Turn a cancelled body into this call's ordered error slot."""
    hook_prepared = state.hook_prepared
    tool_part = state.tool_part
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


async def _commit_tool_call(s: _Step, state: _ToolCallSlot, outcome: _ToolCallOutcome) -> None:
    """Commit one call's result in model order: ToolPart, agent switch, finish reason.

    The ToolPart's save is the commit's fence; ``finalize_execute`` checks
    the lease before it publishes a body's terminal event.
    """
    from agent.recording import record as record_trace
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

    if state.hook_prepared is None and result is None:
        await record_trace("tool.finished", {"tool": outcome.tool_part.tool,
            "status": "failed", "error": outcome.tool_part.error,
            "reason": "not_executed"}, context=state.trace_context)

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

        failed = bool(result.metadata.get("error") or result.metadata.get("blocked"))
        outcome.tool_part.status = ToolStatus.ERROR if failed else ToolStatus.COMPLETED
        outcome.tool_part.output = result.output
        outcome.tool_part.title = result.title
        outcome.tool_part.error = result.output if failed else None
        outcome.tool_part.metadata = persisted_tool_metadata(result.metadata, state.tool)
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
    # A scheduling hold can close a running card without returning a body result.
    # Publish only after the fenced save of that card.
    part = outcome.tool_part
    if result is None and part.status == ToolStatus.ERROR and getattr(state.hook_prepared, "running_event_open", False):
        error = ToolResult(title=part.title or "", output=part.error or "",
                           metadata={**(part.metadata or {}), "error": True})
        await s.hooks.finalize_execute(state.hook_prepared, ToolDispatchOutcome.for_result(error))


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
    """A durable hold (``Outcome.ABORT``) stops dispatch; the step still closes."""
    s.abort.set()
    s.finish_reason = "aborted"


async def _on_step_error(s: _Step, e: Exception, *, interrupted: bool = False) -> StepResult | None:
    """Checkpoint partial output and classify the failure as RETRY or ERROR."""
    from agent.run_fence import RunRevoked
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
    if retry_msg and (not s.provider_event_received or interrupted):
        return StepResult(
            outcome=StepOutcome.RETRY,
            retry_reason=retry_msg,
            usage=s.finish_event.get("usage") or {},
            retry_error=e,
            interrupted=interrupted,
            error=STREAM_INTERRUPTED_MESSAGE if interrupted else error_message,
            duration=time.time() - s.step_start_time,
        )
    log.error("LLM error in session %s: %s", s.session_id, error_message)
    if (retry_msg and s.provider_event_received and not s.stream_finished
            and not getattr(e, "user_message", None)):
        # A transient provider failure after output began: the raw SDK
        # text ("litellm.ServiceUnavailableError: ...") stays in the log.
        public_message = STREAM_INTERRUPTED_MESSAGE
    details = getattr(e, "public_details", {})
    details = details if isinstance(details, dict) else {}
    s.assistant_info.error = {**details, "message": public_message, **({"code": error_code} if error_code else {})}
    await _persist_message(s, s.assistant_info, user_id=s.user_id)
    return StepResult(
        outcome=StepOutcome.ERROR,
        error=public_message,
        error_details=details,
        error_code=error_code,
        usage=s.finish_event.get("usage") or {},
        duration=time.time() - s.step_start_time,
    )


async def _finish_response(s: _Step) -> StepResult:
    """Persist the final text and reasoning and report the step."""
    parts = []
    if s.reasoning_part_id and s.collected_reasoning:
        parts.append(ReasoningPart(
            id=s.reasoning_part_id,
            text=s.collected_reasoning,
            session_id=s.session_id,
            message_id=s.assistant_info.id,
        ))

    if s.text_part_id and s.collected_text:
        parts.append(TextPart(
            id=s.text_part_id,
            text=s.collected_text,
            # A step that hands control to tools is narration, not the answer.
            # Persisting that distinction prevents a stopped/interrupted run
            # from presenting "I will continue..." as its final response.
            channel="final" if s.finish_reason == "stop" else "commentary",
            # A reply cut at the output limit stays the visible answer; the
            # stored mark is what tells a Task parent it is partial.
            truncated=bool(s.finish_event.get("truncated")),
            session_id=s.session_id,
            message_id=s.assistant_info.id,
        ))
    from agent import recording
    from session.session import save_parts

    with recording.bind(recording.context_of(s.ctx)):
        await save_parts(parts, user_id=s.user_id, run_fence=s.run_fence)
    if not parts or s.run_fence is None:
        # The step ends fenced: a saved reply was its fence, otherwise this check.
        await _assert_current(s)
    return StepResult(
        outcome=StepOutcome.COMPACT if s.finish_reason == "compact" else StepOutcome.CONTINUE,
        finish_reason=s.finish_reason,
        text=s.collected_text,
        reasoning=s.collected_reasoning,
        usage=s.finish_event.get("usage") or {},
        portable_fallback=bool(s.finish_event.get("portable_fallback")),
        completed_tool_parts=s.completed_tool_parts,
        agent_switch=s.agent_switch,
        duration=time.time() - s.step_start_time,
        truncated=bool(s.finish_event.get("truncated")),
    )
