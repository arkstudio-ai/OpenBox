"""The model adapter interface, and what every provider channel shares.

A model call goes through three layers:

- ``agent.model.llm`` (the facade) resolves the call once into a ``ModelRequest``:
  credentials, the model's profile (``agent.model.profile``), the
  reasoning parameters and the output allowance. Billing and the run checks
  stay there, outside the adapters.
- an adapter (``ModelAdapter``) builds the exact provider request and turns
  the provider's stream into kernel events. There is one per wire:
  ``agent.model.chat`` (Chat Completions through LiteLLM) and
  ``agent.model.responses`` (the OpenAI Responses API over httpx).
- ``ChannelRun``, defined here, is the lifecycle both adapters give a request:
  the call wrapper's capture, the dispatch check, usage, and finishing the
  capture exactly once.

Events an adapter yields (dicts, unchanged from before the split):
``text_delta``, ``reasoning_delta``, ``tool_call_start``,
``tool_call_args_delta``, ``tool_call``, ``usage``, ``finish`` (reason
``stop`` or ``tool_calls``, optionally ``truncated``), ``error``, and the
Responses adapter's ``native_*`` Tool Search events.

The helpers below are the logic the two channels used to carry twice: the
tool-call events and name repair, the end-of-stream rule, usage reporting,
failure wrapping, transport deadlines, ``tool_choice`` and the image parts.
Adapters import nothing above the kernel; what they need from outside
(usage normalisation, the dispatch check) arrives in ``ChannelDeps``.
"""
from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from agent.model.profile import ModelProfile
from agent.model.retry import ContextOverflowError, RetryableError, is_context_overflow
from agent.model.stream_deadline import StreamLimits
from agent.recording import begin_model_call, chunk_blocks
from core.log import create_logger

log = create_logger("agent.llm")

#: Appended to a chat reply the provider stopped at the output limit, so the
#: user and, on later turns, the model can tell the answer is incomplete.
TRUNCATED_REPLY_NOTE = "\n\n[回复达到输出长度上限，在此处被截断。]"
#: The stream ended without the provider's terminal marker.
TRANSPORT_INTERRUPTED = "模型回复传输中断，未收到完整结束标记。请重试；已收到的片段不作为最终答复。"
#: Prefix of the error for a finish reason that is not usable (``incomplete_reply``).
_INCOMPLETE_REPLY = "模型回复未完整结束"
#: Purposes whose output is parsed whole, so a cut response is never usable.
COMPACTION_PURPOSES = frozenset({"compaction", "compaction_chunk"})


class OutputLimitReached(RuntimeError):
    """The provider stopped because the response reached its output limit.

    Raised (as an ``error`` event) where a cut response cannot be used as is,
    so a caller such as compaction can ask again for something shorter.
    """


# -- The request ---------------------------------------------------------------

@dataclass(frozen=True)
class NativeToolSearch:
    """A Responses request that carries OpenAI's native Tool Search plan."""

    plan: Any
    #: The step's discovery budget (the ToolContext); required.
    discovery_state: Any
    #: ``(status, reason)`` -> awaitable; records whether the route supports it.
    record_capability: Callable[[str, str], Awaitable[Any]] | None
    #: The same request without the native plan. Used at most once, and only
    #: when the provider refuses the plan before streaming anything.
    portable: Callable[[], AsyncIterator[dict]]


@dataclass(frozen=True)
class ModelRequest:
    """One model call, resolved once by the facade and handed to an adapter."""

    model_id: str
    system: list[str]
    messages: list[dict]
    tools: Mapping[str, Any]
    profile: ModelProfile
    #: Credentials and provider options. Secret-bearing: never log it, and
    #: kept out of ``repr`` so a logged request or traceback cannot show it.
    provider_kwargs: dict[str, Any] = field(repr=False)
    variant: str | None
    #: ``variant`` lowered to provider parameters (empty when it has none).
    variant_kwargs: dict[str, Any]
    #: The output allowance sent as ``max_tokens`` / ``max_output_tokens``.
    output_tokens: int
    tool_choice: str | None = None
    purpose: str = "chat"
    #: Salted tenant/session digest for request-level cache affinity.
    cache_key: str = ""
    trace_ctx: Any = None
    native: NativeToolSearch | None = None
    portable_fallback: bool = False
    limits: StreamLimits | None = None


@dataclass(frozen=True)
class WireRequest:
    """What an adapter sends: LiteLLM kwargs, or a Responses URL, headers and JSON body.

    Everything that can carry a credential is kept out of ``repr``: the
    LiteLLM kwargs hold ``api_key`` (and an SDK client), the headers hold
    ``Authorization``, and the URL is built from a configured ``api_base``.
    """

    body: dict[str, Any] = field(repr=False)
    url: str = field(default="", repr=False)
    headers: dict[str, str] = field(default_factory=dict, repr=False)
    #: Progress limits the transport deadline was derived from, if any.
    limits: Any = None


@dataclass(frozen=True)
class ChannelDeps:
    """What an adapter needs from outside the model layer, passed in by the facade."""

    #: Provider usage object -> the kernel's usage dict.
    normalize_usage: Callable[[Any], dict]
    #: Raises when the run may not send a model request now.
    dispatch_allowed: Callable[[Any], Awaitable[None]]
    #: ``(read_seconds=...)`` -> the transport timeout object.
    request_timeout: Callable[..., Any]


class ModelAdapter(Protocol):
    """One provider wire.

    ``stream`` is the only entry point the facade uses; ``build_request`` is
    the pure part of it, so the exact request can be inspected without I/O.
    """

    #: The ``ModelProfile.channel`` it serves.
    channel: str

    def build_request(self, request: ModelRequest, run: "ChannelRun") -> WireRequest:
        """The exact provider request for ``request``."""
        ...

    def stream(self, request: ModelRequest, run: "ChannelRun") -> AsyncIterator[dict]:
        """Send the request and yield kernel events; a failure is an ``error`` event."""
        ...

    def classify_error(self, error: BaseException) -> str:
        """A stable code for a failure this adapter yielded (see ``classify_model_error``)."""
        ...


# -- The lifecycle both adapters give one request -------------------------------

class ChannelRun:
    """Capture, dispatch check, usage and the single finish of one provider request."""

    def __init__(self, request: ModelRequest, deps: ChannelDeps, channel: str):
        self.request = request
        self.deps = deps
        self.channel = channel
        self.capture = None

    async def open(self, payload: Mapping[str, Any], *, capture_level: str):
        """Show the call wrapper the request, then check the run may still send it."""
        request = self.request
        self.capture = await begin_model_call(
            request.trace_ctx, purpose=request.purpose, model_id=request.model_id,
            payload=payload, capture_level=capture_level,
        )
        await self.deps.dispatch_allowed(request.trace_ctx)
        return self.capture

    def chunks(self, stream):
        """The provider stream as the call wrapper records it."""
        return self.capture.stream_chunks(stream, chunk_blocks(self.channel))

    def progress_limits(self):
        from agent.model.stream_deadline import limits_for
        request = self.request
        return request.limits or limits_for(request.model_id, request.variant, request.purpose)

    def transport_timeout(self, limits):
        """Stalled transport phases may not outlast the progress deadlines."""
        return self.deps.request_timeout(
            read_seconds=max(limits.first_progress, limits.idle) if limits else 60)

    def merge_usage(self, target: dict, raw: Any) -> None:
        """Fold a usage object into ``target`` unless it counts nothing."""
        normalized = self.deps.normalize_usage(raw)
        if not normalized["total"]:
            # An explicit zero on the first observation is a receipt. Empty
            # usage metadata or a later placeholder must not fabricate counts.
            fields = raw.model_dump(exclude_unset=True) if hasattr(raw, "model_dump") else raw
            if not isinstance(fields, Mapping):
                fields = getattr(raw, "__dict__", {})
            counts = ("input", "output", "input_tokens", "output_tokens", "prompt_tokens", "completion_tokens")
            if target or not (any(fields.get(key) is not None for key in counts)
                              or "cache_read" in normalized or "cache_write" in normalized):
                return
        # Some cumulative chunks repeat the input total without its breakdown.
        if target.get("input") == normalized["input"]:
            for bucket, fields in (("cache_read", ("cache_read", "cache_read_explicit")),
                                   ("cache_write", ("cache_write", "cache_write_1h"))):
                if bucket in target and bucket not in normalized:
                    normalized.update({key: target[key] for key in fields if key in target})
            normalized["cache"] = max(normalized["cache"],
                normalized.get("cache_read", 0) + normalized.get("cache_write", 0))
        target.clear()
        target.update(normalized)

    async def usage(self, usage: dict) -> dict:
        """Record usage and return the ``usage`` event for it."""
        await self.capture.capture_usage(usage)
        return {"type": "usage", "usage": dict(usage)}

    async def complete(self, reason: str | None) -> None:
        await self.capture.finish("completed", reason=reason)

    async def fail(self, error: BaseException) -> dict:
        """Finish the capture as failed and return the ``error`` event."""
        if self.capture is not None:
            await self.capture.finish("failed", error=error)
        return {"type": "error", "error": error}

    async def close(self) -> None:
        """A consumer that stops early leaves a cancelled capture, never an open one."""
        if self.capture is not None and not self.capture.finished:
            await self.capture.finish("cancelled", reason="stream_closed")


def is_run_revoked(error: BaseException) -> bool:
    """A revoked run's exception passes through an adapter unchanged."""
    from question.runtime import RunRevoked
    return isinstance(error, RunRevoked)


# -- Shared request building ---------------------------------------------------

def joined_system(system: list[str] | None) -> str:
    return "\n\n".join(system or ())


def message_images(message: Mapping[str, Any]) -> list[str]:
    """Resolved image data URIs carried out of band on a message (``_images``).

    An unresolved reference (a dict left when nothing resolved it) is not an
    image the provider can read, so it is dropped and the turn stays text.
    """
    return [url for url in (message.get("_images") or []) if isinstance(url, str)]


def sent_tool_choice(tool_choice: str | None, definitions: list) -> str | None:
    """``tool_choice`` only means something when tools are sent; several providers reject it otherwise."""
    return tool_choice if tool_choice and definitions else None


# -- Shared stream events -------------------------------------------------------

def tool_call_start(index: int, tool: str, call_id: str) -> dict:
    """Shown as soon as a call's name is known, so the card appears immediately."""
    return {"type": "tool_call_start", "index": index, "tool": tool, "call_id": call_id}


def tool_call_args_delta(index: int, delta: str) -> dict:
    return {"type": "tool_call_args_delta", "index": index, "delta": delta}


def repair_tool_name(tool_name: str, available_tools: Mapping[str, Any]) -> str | None:
    """Repair a misnamed tool call (matching opencode's experimental_repairToolCall).

    Tries case-insensitive matching first, returns None if not repairable.
    """
    if tool_name in available_tools:
        return tool_name

    lower = tool_name.lower()
    if lower != tool_name and lower in available_tools:
        log.info(f"Repairing tool call: {tool_name} -> {lower}")
        return lower

    return None


def parse_tool_arguments(arguments_raw: str) -> dict:
    """A completed tool invocation requires a JSON object, including for no arguments."""
    def invalid_constant(_value: str):
        raise ValueError("Non-finite JSON number")

    try:
        args = json.loads(arguments_raw, parse_constant=invalid_constant)
    except (TypeError, ValueError) as exc:
        raise ValueError("Model tool arguments must be a JSON object") from exc
    if not isinstance(args, dict):
        raise ValueError("Model tool arguments must be a JSON object")
    return args


def tool_call_event(tool_name: str, arguments_raw: str, call_id: str,
                    tools: Mapping[str, Any] | None) -> dict:
    """Turn a completed call into one dispatch decision, preserving its wire identity."""
    try:
        args = parse_tool_arguments(arguments_raw)
    except ValueError:
        return {"type": "tool_call", "tool": tool_name, "wire_tool": tool_name,
                "args": {}, "arguments_raw": arguments_raw, "call_id": call_id,
                "invalid": True, "malformed_arguments": True}
    # Native Tool Search has already authorized the exact wire name.
    repaired = tool_name if tools is None else repair_tool_name(tool_name, tools)
    if repaired is None:
        log.warning(f"Unknown tool call: {tool_name}")
        return {
            "type": "tool_call", "tool": tool_name, "wire_tool": tool_name,
            "args": args, "arguments_raw": arguments_raw, "call_id": call_id, "invalid": True,
        }
    return {
        "type": "tool_call", "tool": repaired, "wire_tool": tool_name,
        "args": args, "arguments_raw": arguments_raw, "call_id": call_id,
    }


def finish_event(reason: str, usage: dict, *, truncated: bool = False) -> dict:
    event = {"type": "finish", "reason": reason, "usage": usage}
    if truncated:
        event["truncated"] = True
    return event


def incomplete_reply(finish_reason: str | None) -> RuntimeError:
    """The one error for a stream that ended without a usable terminal state."""
    if not finish_reason:
        return RuntimeError(TRANSPORT_INTERRUPTED)
    return RuntimeError(f"{_INCOMPLETE_REPLY}（{finish_reason}）。请重试；已收到的片段不作为最终答复。")


#: Finish reasons of a response that ended as the model intended.
COMPLETE_FINISHES = frozenset({"stop", "tool_calls", "function_call"})
#: Finish reasons of a response cut at the output allowance.
LENGTH_FINISHES = frozenset({"length", "max_tokens"})


def settle_finish(purpose: str, finish_reason: str | None, *, received_text: bool,
                  has_tool_calls: bool) -> bool:
    """The end-of-stream rule for a provider finish reason; True keeps a cut chat reply.

    A chat reply cut at the output limit is kept and marked truncated. Tool
    arguments cut the same way are never dispatched, and other purposes parse
    their output, so those still fail; compaction accepts only ``stop``.
    """
    if purpose in COMPACTION_PURPOSES and finish_reason != "stop":
        error_type = OutputLimitReached if finish_reason in LENGTH_FINISHES else RuntimeError
        raise error_type(
            f"Compaction response did not finish normally: {finish_reason or 'missing finish'}"
        )
    truncated = (purpose == "chat" and finish_reason in LENGTH_FINISHES
                 and received_text and not has_tool_calls)
    if finish_reason not in COMPLETE_FINISHES and not truncated:
        raise incomplete_reply(finish_reason)
    return truncated


def provider_http_error(status_code: int, message: str, headers: Mapping[str, str]) -> Exception:
    """An HTTP failure before streaming: retryable for 408, 429 and 5xx."""
    if status_code == 408 or status_code == 429 or status_code >= 500:
        return RetryableError(message, status_code=status_code, headers=dict(headers))
    return Exception(message)


# -- Error classification ----------------------------------------------------------

#: Statuses of a provider that is overloaded or failing, not of a bad request.
_UNAVAILABLE_STATUSES = frozenset({500, 502, 503, 504, 524, 529})
#: Transient failures named only in the message text. Ported from opencode's
#: RETRYABLE_MESSAGE_PATTERNS: OpenAI-compatible gateways wrap the real cause in
#: their own prose rather than surfacing it as a status code.
_TRANSIENT_MESSAGES: tuple[tuple[str, re.Pattern], ...] = (
    ("rate_limit", re.compile(
        r"\b429\b|rate[ _-]?limit|rate increased too quickly|too many requests", re.I)),
    ("unavailable", re.compile(
        r"\b(500|502|503|504|524)\b|overloaded|service[ _-]?unavailable"
        r"|internal (server )?error|server[ _-]?error|bad[ _-]?gateway"
        r"|provider[ _-]?returned[ _-]?error", re.I)),
    ("network", re.compile(
        r"terminated|fetch failed|failed to fetch|network error|upstream connect"
        r"|connection (error|refused|reset|lost|aborted)|socket hang up"
        r"|reset before headers|getaddrinfo|remote (end )?closed"
        r"|enotfound|eai_again|econnrefused|econnreset|etimedout", re.I)),
    ("timeout", re.compile(
        r"^timeout$|\b(request|response|connection|network|stream|read)[ _-]?"
        r"(timeout|timed out|time out)\b|read timeout", re.I)),
    ("unavailable", re.compile(
        r"try your request again|retry your request|resource[ _-]?exhausted", re.I)),
)


def _refused_credentials(error: BaseException) -> bool:
    """The provider refused the key or the permission, whatever status the SDK gave the error.

    LiteLLM raises a missing or unusable key as an ``AuthenticationError``
    with status 500 (no response arrived), which read as an unavailable
    provider: the call was retried five times over about 50 s before failing.
    """
    try:
        from openai import AuthenticationError, PermissionDeniedError
    except ImportError:
        return False
    return isinstance(error, (AuthenticationError, PermissionDeniedError))


def _status_code(error: BaseException) -> int | None:
    """Best-effort HTTP status extraction across SDK exception shapes."""
    value = getattr(error, "status_code", None)
    if value is None:
        value = getattr(getattr(error, "response", None), "status_code", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def classify_model_error(error: BaseException) -> str:
    """A stable code for a model-call failure.

    The retry policy decides from it (``agent.model.retry.RETRY_LABELS``):
    rate_limit, unavailable, network, timeout and interrupted are transient;
    output_limit, deadline, context_overflow, incomplete, auth,
    invalid_request and provider_error are not.
    """
    from agent.model.stream_deadline import ModelResponseDeadline

    if isinstance(error, OutputLimitReached):
        return "output_limit"
    if isinstance(error, ModelResponseDeadline):
        return "deadline"
    message = str(error)
    if isinstance(error, ContextOverflowError) or is_context_overflow(message):
        return "context_overflow"
    if message == TRANSPORT_INTERRUPTED:
        return "interrupted"
    if message.startswith(_INCOMPLETE_REPLY):
        # A finish reason the caller cannot use (length, content_filter):
        # asking again would end the same way.
        return "incomplete"
    # httpx commonly raises these with an empty message.
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(error, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return "network"
    if _refused_credentials(error):
        return "auth"
    status = _status_code(error)
    if status == 429:
        return "rate_limit"
    if status in _UNAVAILABLE_STATUSES or isinstance(error, RetryableError):
        return "unavailable"
    for code, pattern in _TRANSIENT_MESSAGES:
        if pattern.search(message):
            return code
    if status in (401, 403):
        return "auth"
    if status is not None and 400 <= status < 500:
        return "invalid_request"
    return "provider_error"
