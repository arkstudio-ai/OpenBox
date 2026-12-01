"""The OpenAI Responses API adapter (GPT-5.x reasoning), over httpx.

The Chat Completions API does NOT return reasoning content for GPT-5.x. This
adapter calls the Responses API endpoint directly, parsing the SSE event
stream into the kernel's standard events. It is also the only adapter that can
carry OpenAI's native Tool Search (``agent.native_tool_search``).
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
from collections.abc import Mapping
from contextlib import aclosing
from typing import Any, AsyncIterator

from agent.model.adapter import (
    COMPACTION_PURPOSES,
    TRUNCATED_REPLY_NOTE,
    ChannelRun,
    ModelRequest,
    OutputLimitReached,
    WireRequest,
    classify_model_error,
    finish_event,
    incomplete_reply,
    is_run_revoked,
    joined_system,
    message_images,
    parse_tool_arguments,
    provider_http_error,
    sent_tool_choice,
    settle_finish,
    tool_call_args_delta,
    tool_call_event,
    tool_call_start,
)
from agent.timing import ProviderStream, provider_wait
from agent.model.image_tokens import route_image_profile
from agent.model.tool_payload import measure_wire_input, request_tool_definitions
from core.log import create_logger

log = create_logger("agent.llm")

RESPONSES_API_VERSION = "2025-03-01-preview"


#: What the Responses API actually accepts for an item id: `fc_`, then up to 61
#: more characters, the last of which must be alphanumeric. Total length 4..64.
#:
#: This is a POSITIVE pattern on purpose. The rules were previously enumerated
#: as "not too long" and then "no illegal characters", and each time a
#: conversation that had changed providers found a third rule we had not
#: listed. The API's own error message is no help — a trailing underscore is
#: reported as "Expected an ID that contains letters, numbers, underscores, or
#: dashes, but this value contained additional characters", which describes a
#: charset violation the value does not have. The rule below was established by
#: probing the API directly (see tests): `fc_abcDEF_` is rejected while
#: `fc_abcDEF-`, `fc__abcDEF` and `fc_abcDEF` are all accepted.
#:
#: Anything that does not match is replaced wholesale rather than repaired, so
#: a rule we still have not discovered cannot slip through.
_FC_ID_OK = re.compile(r"fc_[A-Za-z0-9_-]{0,60}[A-Za-z0-9]")


class _StreamedText:
    """Match the already-visible prefix against the terminal items in wire order."""

    def __init__(self):
        self.chunks = []
        self.pending = []
        self.closed = {}

    @staticmethod
    def block_keys(item_id, index, part):
        return [(axis, value, part or 0) for axis, value in (("id", item_id), ("index", index))
                if value is not None] or [("anonymous", None, part or 0)]

    def append(self, event, part_field):
        item_id, index, part = event.get("item_id"), event.get("output_index"), event.get(part_field)
        if any(key in self.closed for key in self.block_keys(item_id, index, part)):
            raise incomplete_reply(None)
        self.pending.append((len(self.chunks), 0))
        self.chunks.append((item_id, index, part, event["delta"]))

    def finish_block(self, item_id, index, part, text):
        """Match fragments by block, also when item.done confirms several parts at once."""
        if not isinstance(text, str):
            raise incomplete_reply(None)
        keys = self.block_keys(item_id, index, part)
        if any(key in self.closed for key in keys):
            if any(self.closed[key] != text for key in keys if key in self.closed):
                raise incomplete_reply(None)
            self.closed.update(dict.fromkeys(keys, text))
            return ""

        offset, last_match, remaining = 0, None, []
        for pos, consumed in self.pending:
            seen_id, seen_index, seen_part, delta = self.chunks[pos]
            if ((item_id and seen_id and seen_id != item_id)
                    or (index is not None and seen_index is not None and seen_index != index)
                    or (seen_part is not None and seen_part != part)):
                remaining.append((pos, consumed))
                continue
            # Legacy gateways can omit content_index and put several blocks
            # in a single delta. Only such a fragment may span two blocks.
            take = min(len(text) - offset, len(delta) - consumed)
            if not text.startswith(delta[consumed:consumed + take], offset):
                raise incomplete_reply(None)
            if take < len(delta) - consumed:
                if seen_part is not None:
                    raise incomplete_reply(None)
                remaining.append((pos, consumed + take))
            elif not consumed:
                self.chunks[pos] = (seen_id or item_id, seen_index if seen_index is not None else index,
                                    part, delta)
            if take:
                offset += take
                last_match = pos
        tail = text[offset:]
        if tail:
            # The public stream is append-only. A suffix for an earlier
            # block can no longer be delivered once a later block is visible.
            if self.chunks:
                last_id, last_index, last_part, _ = self.chunks[-1]
                if ((last_match is not None and last_match != len(self.chunks) - 1)
                        or (index is not None and last_index is not None and index < last_index)
                        or (item_id and item_id == last_id and last_part is not None and part < last_part)):
                    raise incomplete_reply(None)
            self.chunks.append((item_id, index, part, tail))
        self.pending = remaining
        self.closed.update(dict.fromkeys(keys, text))
        return tail

    def suffixes(self, blocks, *, allow_missing):
        if not blocks and allow_missing:
            return {}
        chunk = consumed = 0
        missing = {}
        for item_id, index, part, text in blocks:
            if any(self.closed[key] != text for key in self.block_keys(item_id, index, part) if key in self.closed):
                raise incomplete_reply(None)
            offset = 0
            while chunk < len(self.chunks) and offset < len(text):
                seen_id, seen_index, seen_part, delta = self.chunks[chunk]
                size = min(len(delta) - consumed, len(text) - offset)
                if ((seen_id and item_id and seen_id != item_id)
                        or (seen_index is not None and seen_index != index)
                        or (seen_part is not None and seen_part != part)
                        or not text.startswith(delta[consumed:consumed + size], offset)):
                    raise incomplete_reply(None)
                offset += size
                consumed += size
                if consumed == len(delta):
                    chunk += 1
                    consumed = 0
            if offset < len(text):
                missing[index, part] = text[offset:]
        if chunk < len(self.chunks):
            raise incomplete_reply(None)
        return missing


def ensure_fc_id(raw_id: str) -> str:
    """A stable, Responses-API-legal id for a function call.

    Must be a pure function of `raw_id`: the same call reaches this twice —
    once as the assistant's `function_call` and once as its
    `function_call_output` — and the API pairs the two by id. Hashing keeps
    that pairing intact where truncation would collide, since ids from a
    provider that packs a signature into them share long common prefixes.

    The hashed form is `fc_` + 32 hex characters, which satisfies the pattern
    by construction: hex digits are alphanumeric, so it can never end on a
    separator, and 35 characters is well inside the limit.
    """
    # Only strip the provider's leading prefix. Reserve the hash-shaped namespace
    # so a literal call id cannot alias another provider's hashed id in history.
    if raw_id.startswith("call_"):
        suffix = raw_id.removeprefix("call_")
        if _FC_ID_OK.fullmatch(f"fc_{suffix}") and not re.fullmatch(r"[0-9a-f]{32}", suffix):
            return f"fc_{suffix}"
    return f"fc_{hashlib.sha256(raw_id.encode()).hexdigest()[:32]}"


def build_responses_input(messages: list[dict], system: list[str] | None = None) -> list[dict]:
    """Convert internal chat history into OpenAI Responses API input items.

    Module-level and pure so it can be tested against directly. It used to live
    inside the stream function, which meant the only way to cover it was to
    re-implement it in the test file — and a test that mirrors the code it
    checks stays green while the real thing drifts. That is exactly how the
    trailing-underscore id bug shipped.

    Every id is re-derived through `ensure_fc_id` rather than trusted: history
    recorded under another provider carries that provider's ids, and Gemini
    packs an encrypted thought signature into them.
    """
    items: list[dict] = []
    if system:
        items.append({"role": "system", "content": joined_system(system)})

    for msg in messages:
        replay_items = msg.get("_responses_input_items")
        if isinstance(replay_items, list):
            # These opaque items came from the exact provider binding's
            # API-hidden transcript store.  They are never constructed from
            # public message content or sent through LiteLLM.
            items.extend(copy.deepcopy(replay_items))
            continue
        role = msg.get("role", "")
        content = msg.get("content", "")

        if role == "tool":
            items.append({
                "type": "function_call_output",
                "call_id": ensure_fc_id(msg.get("tool_call_id", "")),
                "output": content if isinstance(content, str) else json.dumps(content),
            })
            continue

        if role == "assistant" and msg.get("tool_calls"):
            # A turn that said something *and* then called a tool arrives as one
            # message carrying both. Emitting only the calls drops the model's
            # own stated reasoning from the replayed context — silently, since
            # nothing rejects a shorter history. Narration first, in the order
            # it was produced.
            if isinstance(content, str) and content.strip():
                items.append({"role": "assistant", "content": content})
            for tc in msg["tool_calls"]:
                fc_id = ensure_fc_id(tc.get("id", ""))
                items.append({
                    "type": "function_call",
                    "id": fc_id,
                    "call_id": fc_id,
                    "name": tc.get("function", {}).get("name", ""),
                    "arguments": tc.get("function", {}).get("arguments", "{}"),
                })
            continue

        # The Responses API image form differs from Chat Completions.
        images = message_images(msg)
        if role == "user" and images:
            parts: list[dict] = []
            if isinstance(content, str) and content:
                parts.append({"type": "input_text", "text": content})
            parts.extend({"type": "input_image", "image_url": u} for u in images)
            items.append({"role": role, "content": parts})
        else:
            items.append({"role": role, "content": content})

    return items


def responses_event_error(data: dict) -> str | None:
    """Turn terminal Responses SSE failures into an actionable error string.

    These events arrive on an HTTP 200 stream. Ignoring them made a failed
    vision/tool continuation look like a successful empty assistant turn.
    """
    event_type = data.get("type", "")
    if event_type == "error":
        error = data.get("error") or data
    elif event_type == "response.failed":
        error = (data.get("response") or {}).get("error") or data.get("error") or data
    elif event_type == "response.incomplete":
        response = data.get("response") or {}
        error = response.get("incomplete_details") or response.get("error") or data
    else:
        return None
    if isinstance(error, dict):
        code = error.get("code") or error.get("reason") or event_type
        message = error.get("message") or error.get("detail") or json.dumps(error)
        return f"{code}: {message}"
    return f"{event_type}: {error}"


def unified_channel_rules(request: ModelRequest) -> bool:
    """Whether agent_tuning ``unified_model_channel_rules`` is on for this request's workspace."""
    return unified_channel_rules_for(request.trace_ctx)


def unified_channel_rules_for(trace_ctx: Any) -> bool:
    """The same switch for a call whose request is not built yet: the trace context's workspace."""
    from core.config import agent_tuning_enabled
    try:
        return agent_tuning_enabled(
            "unified_model_channel_rules", getattr(trace_ctx, "workspace_id", None) or None)
    except Exception:
        # A configuration that cannot be read keeps today's channel.
        return False


#: SSE deltas that carry model output: text, refusal, reasoning text and
#: function-call arguments, the content, reasoning and tool-call deltas the
#: Chat Completions rule counts (agent.gateway._chat_progress).
_PROGRESS_DELTAS = frozenset({
    "response.output_text.delta",
    "response.refusal.delta",
    "response.reasoning_summary_text.delta",
    "response.reasoning_text.delta",
    "response.function_call_arguments.delta",
})
#: The end of the response, as a finish reason is there.
_TERMINAL_EVENTS = frozenset({"response.completed", "response.incomplete", "response.failed"})


def _sse_progress(data: Mapping[str, Any]) -> bool:
    """Whether one SSE event is model progress for the gateway observation's deadlines.

    Lifecycle events are not: a reasoning model sends response.in_progress
    and an output_item.added for its reasoning item, then thinks without
    sending anything, and that silence belongs to the first-progress
    deadline, not the idle one. A function call's output_item.added names
    the call, as the first Chat tool-call delta does, so it counts.
    """
    kind = str(data.get("type") or "")
    if kind in _PROGRESS_DELTAS:
        return bool(data.get("delta"))
    if kind in {"response.output_text.done", "response.refusal.done"}:
        return bool(data.get("text") or data.get("refusal"))
    if kind == "response.content_part.done":
        return bool(_reply_block(data.get("part") or {}))
    if kind == "response.output_item.done":
        item = data.get("item") or {}
        return item.get("type") == "message" and any(_reply_block(block) for block in item.get("content", []))
    if kind == "response.output_item.added":
        item = data.get("item")
        return isinstance(item, dict) and item.get("type") == "function_call"
    return kind in _TERMINAL_EVENTS


#: The Responses incomplete reason that means the output allowance ran out,
#: as the Chat Completions finish reason the shared end-of-stream rule reads.
_INCOMPLETE_FINISH = {"max_output_tokens": "length"}


def _reply_block(block):
    if block.get("type") == "output_text":
        return block["text"]
    if block.get("type") == "refusal":
        return block.get("refusal", block.get("text"))
    return None


async def _sse_events(lines):
    """Join SSE data fields. Complete JSON lines also work on unframed gateways."""
    fields = []
    framed = None  # infer the format from data boundaries, never from a heartbeat
    previous_data = False
    async for line in lines:
        if not line:
            if framed is None and (previous_data or fields):
                framed = True
            previous_data = False
            if not fields:
                continue
            payload = "\n".join(fields)
            fields.clear()
        elif line == "data" or line.startswith("data:"):
            if framed is None and previous_data and not fields:
                framed = False  # consecutive complete JSON records without a blank separator
            previous_data = True
            payload = line[5:].removeprefix(" ")
            if framed or fields:
                fields.append(payload)
                continue
        else:
            previous_data = False
            continue

        if payload == "[DONE]":
            return
        try:
            event = json.loads(payload)
        except json.JSONDecodeError as exc:
            if not framed and exc.pos >= len(payload.rstrip()):
                # The first data line ends at an open JSON token boundary.
                fields.append(payload)
                continue
            event = None
        yield event if isinstance(event, dict) else {"type": "malformed_sse"}
    if fields and fields != ["[DONE]"]:
        yield {"type": "malformed_sse"}


def _incomplete_details(data: Mapping[str, Any]) -> Mapping[str, Any]:
    """A ``response.incomplete`` event's ``incomplete_details``; anything but an object reads as none."""
    response = data.get("response")
    details = response.get("incomplete_details") if isinstance(response, dict) else None
    return details if isinstance(details, dict) else {}


class _ObservedStream:
    """Enter an HTTP stream under the gateway observation's first-progress deadline."""

    def __init__(self, manager, observation):
        self.manager = manager
        self.observation = observation

    async def __aenter__(self):
        return await self.observation.dispatch(self.manager.__aenter__)

    async def __aexit__(self, *args):
        return await self.manager.__aexit__(*args)


_SENSITIVE_HEADER = re.compile(
    r"(?:authorization|api[-_]?key|token|secret|password|credential|cookie)",
    re.IGNORECASE,
)
_HEADER_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _wire_capability_headers(options: Mapping[str, Any]) -> dict[str, str]:
    """Return only bounded, non-secret beta/version headers for the wire."""

    selected: dict[str, tuple[str, str]] = {}

    def add(name: object, raw_value: object) -> None:
        header_name = str(name).strip()
        lowered = header_name.lower()
        if (
            not header_name
            or not _HEADER_NAME.fullmatch(header_name)
            or _SENSITIVE_HEADER.search(header_name)
            or (
                "beta" not in lowered
                and lowered not in {"openai-version", "api-version"}
            )
        ):
            return
        if isinstance(raw_value, (list, tuple, set)):
            value = ",".join(str(item) for item in raw_value)
        else:
            value = str(raw_value)
        if not value or "\r" in value or "\n" in value or len(value) > 4_096:
            return
        selected[lowered] = (header_name, value)

    for option_name in ("beta_headers", "extra_headers", "default_headers", "headers"):
        value = options.get(option_name)
        if isinstance(value, dict):
            for name, header_value in value.items():
                add(name, header_value)
        elif value not in (None, "") and "beta" in option_name:
            add("OpenAI-Beta", value)

    anthropic_beta = options.get("anthropic_beta")
    if anthropic_beta not in (None, ""):
        add("Anthropic-Beta", anthropic_beta)
    return {
        original: value
        for _lowered, (original, value) in sorted(selected.items())
    }


class ResponsesAdapter:
    """``POST {api_base}/v1/responses`` with ``stream: true`` on the shared HTTP pool."""

    channel = "responses"

    def build_request(self, request: ModelRequest, run: ChannelRun | None = None) -> WireRequest:
        model_id = request.model_id
        provider_kwargs = request.provider_kwargs
        # base_url is conventionally written with the /v1 suffix already (that is
        # what every OpenAI-compatible provider documents), so appending another
        # one produced /v1/v1/responses and a 404 that reads like a missing model.
        root = provider_kwargs.get("api_base", "").rstrip("/")
        if not root.endswith("/v1"):
            root = f"{root}/v1"
        url = f"{root}/responses?api-version={RESPONSES_API_VERSION}"

        variant_kwargs = request.variant_kwargs
        effort = variant_kwargs.get("reasoning_effort", "medium")
        if variant_kwargs:
            log.info(f"Responses API reasoning for {model_id}: effort={effort}")

        # Production serialization is shared with budget measurement and the
        # LiteLLM adapter; do not build a provider-shaped near-copy here.
        api_tools = (
            copy.deepcopy(list(request.native.plan.tools))
            if request.native is not None
            else request_tool_definitions(request.tools, "responses")
        )
        payload: dict[str, Any] = {
            "model": model_id.split("/", 1)[1] if "/" in model_id else model_id,
            "input": build_responses_input(request.messages, request.system),
            "reasoning": {"effort": effort, "summary": "detailed"},
            "stream": True,
            "max_output_tokens": request.output_tokens,
        }
        if request.cache_key:
            # Responses cache affinity is request-level. The value is already a
            # salted tenant/session digest; no raw identity crosses the provider
            # boundary.
            payload["prompt_cache_key"] = request.cache_key
        if api_tools:
            payload["tools"] = api_tools
            # Structured output is enforced by forcing a tool call, not by asking
            # nicely in the prompt; the forced choice must reach this wire too.
            tool_choice = sent_tool_choice(request.tool_choice, api_tools)
            if tool_choice:
                payload["tool_choice"] = tool_choice

        headers = {
            "Authorization": f"Bearer {provider_kwargs.get('api_key', '')}",
            "Content-Type": "application/json",
        }
        headers.update(_wire_capability_headers(provider_kwargs))
        return WireRequest(payload, url=url, headers=headers)

    def classify_error(self, error: BaseException) -> str:
        from agent.model.native_tool_search import NativeFeatureUnsupported
        if isinstance(error, NativeFeatureUnsupported):
            return "native_unsupported"
        return classify_model_error(error)

    async def stream(self, request: ModelRequest, run: ChannelRun) -> AsyncIterator[dict]:
        model_id = request.model_id
        provider_kwargs = request.provider_kwargs
        if not provider_kwargs.get("api_key", ""):
            provider_name = model_id.split("/", 1)[0] if "/" in model_id else "openai"
            log.error("No api_key configured for Responses API provider %s", provider_name)
            yield {
                "type": "error",
                "error": Exception(f"No API key configured for provider '{provider_name}'"),
            }
            return
        if not provider_kwargs.get("api_base", ""):
            log.error("No api_base configured for Responses API")
            yield {"type": "error", "error": Exception("No api_base configured")}
            return

        # agent_tuning.unified_model_channel_rules: the Chat Completions
        # channel's rules (a request that cannot be built is an error event; a
        # reply cut at the output limit is kept, marked truncated; settle_finish
        # words an unfinished compaction; the gateway observation applies).
        unified = unified_channel_rules(request)
        wire = None if unified else self.build_request(request, run)
        native = request.native
        tools = request.tools
        observation = None
        outcome, gateway_error = "cancelled", None
        try:
            if wire is None:
                wire = self.build_request(request, run)
            tool_calls: list[dict] = []
            stream_usage: dict = {}
            completed_response = None
            incomplete_reason: str | None = None
            truncated = False
            received_text = False
            streamed_text = _StreamedText()
            streamed_reasoning = _StreamedText()
            damaged = False
            response_chain_id = ""
            native_call_decisions: dict[str, Any] = {}
            native_normalizer = None
            if native is not None:
                from agent.model.native_tool_search import (
                    NativeProtocolError,
                    OpenAIResponsesNativeNormalizer,
                )

                if native.discovery_state is None:
                    raise NativeProtocolError(
                        "native Responses request has no step discovery budget state"
                    )
                native_normalizer = OpenAIResponsesNativeNormalizer(
                    native.plan,
                    budget_state=native.discovery_state,
                )

            def protocol_error(message: str) -> Exception:
                return NativeProtocolError(message) if native is not None else RuntimeError(message)

            def capture_final_function_call(item: Mapping[str, Any]) -> tuple[int, bool, str]:
                """Upsert authoritative done/summary arguments without silent drift."""

                item_id = str(item.get("id") or item.get("item_id") or "")
                call_id = str(item.get("call_id") or "")
                name = str(item.get("name") or "")
                existing = None
                tc_index = -1
                for index, candidate in enumerate(tool_calls):
                    if (
                        (item_id and candidate.get("item_id") == item_id)
                        or (call_id and candidate.get("call_id") == call_id)
                    ):
                        existing = candidate
                        tc_index = index
                        break
                is_new = existing is None
                if existing is None:
                    existing = {
                        "item_id": item_id,
                        "call_id": call_id,
                        "name": name,
                        "args": "",
                        "finalized": False,
                    }
                    tool_calls.append(existing)
                    tc_index = len(tool_calls) - 1

                def conflict(field: str) -> None:
                    raise protocol_error(f"Responses function call {field} changed before completion")

                for field, final_value in (("item_id", item_id), ("call_id", call_id), ("name", name)):
                    previous = str(existing.get(field) or "")
                    if previous and final_value and previous != final_value:
                        conflict(field)
                    if final_value:
                        existing[field] = final_value

                emitted_delta = ""
                if "arguments" in item:
                    final_args = item.get("arguments")
                    if not isinstance(final_args, str):
                        conflict("arguments")
                    previous_args = str(existing.get("args") or "")
                    if not final_args.startswith(previous_args) or (
                        existing.get("finalized") and final_args != previous_args
                    ):
                        conflict("arguments")
                    emitted_delta = final_args[len(previous_args):]
                    existing["args"] = final_args
                    existing["finalized"] = True
                return tc_index, is_new, emitted_delta

            def final_call_events(item: Mapping[str, Any], *, confirmed: set[int] | None = None) -> list[dict]:
                """Events for a function call the provider reports as complete."""
                tc_index, is_new, final_delta = capture_final_function_call(item)
                if confirmed is not None:
                    if tc_index in confirmed:
                        raise protocol_error("Duplicate function call in Responses terminal output")
                    confirmed.add(tc_index)
                if native is not None:
                    return []
                captured = tool_calls[tc_index]
                events = []
                if is_new and captured.get("name"):
                    events.append(tool_call_start(tc_index, captured["name"], captured.get("call_id", "")))
                if final_delta:
                    events.append(tool_call_args_delta(tc_index, final_delta))
                return events

            def output_events(response: Mapping[str, Any], *, complete: bool):
                """What a final response carries that was not streamed (GPT-5.4 batches everything)."""
                nonlocal received_text
                output = response.get("output") or []
                text_blocks, reasoning_blocks = [], []
                confirmed: set[int] = set()
                call_events = {}
                for index, item in enumerate(output):
                    kind, item_id = item.get("type"), item.get("id")
                    if kind == "message":
                        text_blocks.extend((item_id, index, part, text)
                                           for part, block in enumerate(item.get("content", []))
                                           if (text := _reply_block(block)) is not None)
                    elif kind == "reasoning":
                        reasoning_blocks.extend((item_id, index, part, block["text"])
                                                for part, block in enumerate(item.get("summary", []))
                                                if "text" in block)
                    elif kind == "function_call":
                        if damaged and not isinstance(item.get("arguments"), str):
                            raise incomplete_reply(None)
                        call_events[index] = final_call_events(item, confirmed=confirmed)
                # A nonempty terminal inventory must account for every provisional
                # call. Older gateways may omit the entire inventory on a clean stream.
                if (output or damaged) and len(confirmed) != len(tool_calls):
                    raise incomplete_reply(None)
                if damaged and not (text_blocks or reasoning_blocks or confirmed):
                    raise incomplete_reply(None)
                # Completed inventories must include all previously displayed reply text.
                # A truncated response can omit its last item; legacy gateways can omit
                # the entire inventory. Reasoning summaries are optional on a clean stream.
                tails = streamed_text.suffixes(text_blocks, allow_missing=not damaged and (not complete or not output))
                summaries = streamed_reasoning.suffixes(reasoning_blocks, allow_missing=not damaged)
                for index, item in enumerate(output):
                    if item.get("type") == "function_call":
                        yield from call_events[index]
                    elif item.get("type") == "message":
                        for part in range(len(item.get("content", []))):
                            if text := tails.get((index, part)):
                                received_text = True
                                yield {"type": "text_delta", "text": text}
                    elif item.get("type") == "reasoning":
                        for part in range(len(item.get("summary", []))):
                            if text := summaries.get((index, part)):
                                yield {"type": "reasoning_delta", "text": text}

            def native_events(data: Mapping[str, Any]):
                """The native Tool Search events one SSE object carries, in stream order."""
                for native_event in native_normalizer.feed_sse(data):
                    if not response_chain_id:
                        raise NativeProtocolError(
                            "native Tool Search event preceded response.created"
                        )
                    if native_event.type == "tool_call":
                        native_call_decisions[
                            str(native_event.call_id or "")
                        ] = native_event
                        continue
                    yield {
                        "type": f"native_{native_event.type}",
                        "stream_seq": native_event.stream_seq,
                        "raw_item": dict(native_event.raw_item),
                        "canonical_tool_id": native_event.canonical_tool_id,
                        "wire_tool_name": native_event.wire_tool_name,
                        "same_response_executable": (
                            native_event.same_response_executable
                        ),
                        "response_chain_id": response_chain_id,
                    }

            if request.portable_fallback:
                # The provider declined native tools. Price the actual replacement
                # before opening a second HTTP stream with a different tool set.
                from agent.model.capabilities import get_model_context_limit
                from agent.model.retry import ContextOverflowError
                from core.config import get_config

                config = get_config().compaction
                if config.auto:
                    payload = {"input": wire.body["input"], "tools": wire.body.get("tools", [])}
                    profile = route_image_profile(model_id, provider_kwargs=provider_kwargs)
                    count, _ = await asyncio.to_thread(measure_wire_input, payload, image_profile=profile)
                    if count >= config.input_threshold(get_model_context_limit(model_id), request.output_tokens):
                        raise ContextOverflowError("Portable tool request exceeds the context window budget")

            await run.open(wire.body, capture_level="provider_wire")
            limits = run.progress_limits()
            if unified:
                from agent.model.gateway import Observation
                observation = Observation(model_id, request.purpose,
                    first_seconds=limits.first_progress if limits else None,
                    idle_seconds=limits.idle if limits else None)
            # One pooled client per event loop (agent.gateway); the response, not
            # the client, is closed when this request ends or is cancelled.
            from contextlib import nullcontext
            from agent.model.gateway import responses_client
            timeout = run.transport_timeout(limits)
            async with nullcontext(responses_client()) as client:
                http_stream = ProviderStream(client.stream("POST", wire.url, headers=wire.headers,
                                                           json=wire.body, timeout=timeout))
                if observation is not None:
                    http_stream = _ObservedStream(http_stream, observation)
                async with http_stream as resp:
                    if resp.status_code != 200:
                        outcome = "failed"
                        with provider_wait():
                            body = await resp.aread()
                        body_text = body.decode("utf-8", errors="replace")
                        await run.capture.finish("failed", reason=f"http_{resp.status_code}",
                                                 error=RuntimeError(body_text))
                        if native is not None:
                            from agent.model.native_tool_search import is_explicit_native_unsupported

                            if is_explicit_native_unsupported(resp.status_code, body_text):
                                if native.record_capability is not None:
                                    try:
                                        await native.record_capability(
                                            "unsupported",
                                            f"pre_stream_http_{resp.status_code}",
                                        )
                                    except Exception:
                                        # A private-state write failure must not
                                        # turn a safe pre-stream portable fallback
                                        # into an outage. The callback records the
                                        # process-local sticky state before its DB
                                        # write, so this remains fail-closed within
                                        # the current worker.
                                        log.warning(
                                            "Could not persist native unsupported state",
                                            exc_info=True,
                                        )
                                # Exactly one replay is allowed, and only before
                                # any SSE event. The portable request has no
                                # native plan, so it cannot fall back a second time.
                                await run.capture.route_changed("native_feature_unsupported")
                                outcome = "native_fallback"
                                async for event in native.portable():
                                    if event["type"] == "finish":
                                        event = {**event, "portable_fallback": True}
                                    yield event
                                return
                        log.error(
                            "Responses API error %s: %s",
                            resp.status_code,
                            body_text[:500],
                        )
                        message = f"Responses API {resp.status_code}: {body_text[:200]}"
                        yield {"type": "error",
                               "error": provider_http_error(resp.status_code, message, resp.headers)}
                        return

                    observed = _sse_events(resp.aiter_lines())
                    if observation is not None:
                        observed = observation.chunks(observed, progress=_sse_progress)
                    async with (aclosing(observed) if observation is not None else nullcontext()), \
                            aclosing(run.chunks(observed)) as chunks:
                        async for data in chunks:
                            etype = data.get("type", "")

                            if completed_response is not None:
                                if etype == "response.completed" and data.get("response") == completed_response:
                                    continue
                                raise protocol_error("Unexpected Responses event after completion")
                            if etype == "malformed_sse":
                                if native is not None:
                                    raise NativeProtocolError("native Responses stream emitted malformed JSON")
                                damaged = True
                                continue

                            response = data.get("response") or {}
                            candidate_id = response.get("id")
                            if candidate_id and response_chain_id and candidate_id != response_chain_id:
                                raise protocol_error("Responses stream changed response id before completion")
                            if candidate_id and etype in {"response.created", "response.completed"}:
                                response_chain_id = candidate_id

                            # Fold same-attempt cumulative receipts before handling a
                            # terminal failure, which can still carry billable usage.
                            raw_usage = response.get("usage")
                            if raw_usage:
                                run.merge_usage(stream_usage, raw_usage)
                                if stream_usage:
                                    yield await run.usage(stream_usage)

                            terminal_error = responses_event_error(data)
                            if terminal_error and unified and etype == "response.incomplete":
                                # The shared end-of-stream rule (settle_finish, below)
                                # decides, with what the response did produce.
                                incomplete = _incomplete_details(data)
                                raw_reason = str(incomplete.get("reason") or "") or None
                                incomplete_reason = _INCOMPLETE_FINISH.get(raw_reason, raw_reason)
                                log.warning(f"Responses API stream incomplete: {terminal_error[:500]}")
                                if native_normalizer is not None:
                                    # The incomplete response ends the native stream as
                                    # response.completed does, so a kept reply finalizes
                                    # it instead of reading as a protocol violation.
                                    for event in native_events(data):
                                        yield event
                                for event in output_events(data.get("response") or {}, complete=False):
                                    yield event
                                break
                            if terminal_error:
                                outcome = "failed"
                                await run.capture.finish("failed", error=RuntimeError(terminal_error))
                                log.error(f"Responses API stream failed: {terminal_error[:500]}")
                                incomplete = _incomplete_details(data)
                                error_type = (OutputLimitReached if etype == "response.incomplete"
                                              and incomplete.get("reason") == "max_output_tokens" else Exception)
                                yield {"type": "error", "error": error_type(terminal_error)}
                                return

                            if native_normalizer is not None:
                                for event in native_events(data):
                                    yield event

                            # Reasoning summary text (the readable thinking content)
                            if etype == "response.reasoning_summary_text.delta":
                                delta = data.get("delta", "")
                                if delta:
                                    streamed_reasoning.append(data, "summary_index")
                                    yield {"type": "reasoning_delta", "text": delta}

                            # Output text
                            elif etype in {"response.output_text.delta", "response.refusal.delta"}:
                                delta = data.get("delta", "")
                                if delta:
                                    streamed_text.append(data, "content_index")
                                    received_text = True
                                    yield {"type": "text_delta", "text": delta}

                            elif etype in {"response.output_text.done", "response.refusal.done",
                                           "response.content_part.done", "response.output_item.done"}:
                                item = data.get("item") or {}
                                item_id = item.get("id") or data.get("item_id")
                                part = data.get("content_index", 0)
                                if etype == "response.output_item.done":
                                    if item.get("type") == "function_call":
                                        for event in final_call_events(item):
                                            yield event
                                    blocks = enumerate(item.get("content", [])) if item.get("type") == "message" else ()
                                elif etype == "response.content_part.done":
                                    blocks = [(part, data["part"])]
                                elif etype == "response.refusal.done":
                                    blocks = [(part, {"type": "refusal", "refusal": data["refusal"]})]
                                else:
                                    blocks = [(part, {"type": "output_text", "text": data["text"]})]
                                for part, block in blocks:
                                    text = _reply_block(block)
                                    if text is not None:
                                        tail = streamed_text.finish_block(item_id, data.get("output_index"), part, text)
                                        if tail:
                                            received_text = True
                                            yield {"type": "text_delta", "text": tail}

                            # Function call: output_item.added creates the entry,
                            # then function_call_arguments.delta accumulates args.
                            # IMPORTANT: delta events use "item_id" (= item.id),
                            # NOT "call_id". We key by item_id for matching.
                            elif etype == "response.output_item.added":
                                item = data.get("item", {})
                                if item.get("type") == "function_call":
                                    tc_index = len(tool_calls)
                                    tool_calls.append({
                                        "item_id": item.get("id", ""),
                                        "call_id": item.get("call_id", ""),
                                        "name": item.get("name", ""),
                                        "args": "",
                                        "finalized": False,
                                    })
                                    # Emit tool_call_start so frontend shows card immediately
                                    if item.get("name") and native is None:
                                        yield tool_call_start(tc_index, item["name"], item.get("call_id", ""))

                            elif etype == "response.function_call_arguments.delta":
                                item_id = data.get("item_id", "")
                                delta = data.get("delta", "")
                                existing = None
                                tc_index = -1
                                for i, tc in enumerate(tool_calls):
                                    if tc["item_id"] == item_id:
                                        existing = tc
                                        tc_index = i
                                        break
                                if existing:
                                    if existing.get("finalized"):
                                        raise RuntimeError(
                                            "Responses emitted arguments after function call completion"
                                        )
                                    existing["args"] += delta
                                else:
                                    # Fallback: create entry if output_item.added was missed
                                    tc_index = len(tool_calls)
                                    tool_calls.append({
                                        "item_id": item_id,
                                        "call_id": data.get("call_id", ""),
                                        "name": data.get("name", ""),
                                        "args": delta,
                                        "finalized": False,
                                    })
                                # Stream argument delta to frontend for live preview.
                                # Native deferred calls are not exposed to the public
                                # processor until the ordered Tool Search normalizer
                                # has seen their reveal.  Emitting an args delta here
                                # would reference a pending card that intentionally
                                # was not created above.
                                if delta and native is None:
                                    yield tool_call_args_delta(tc_index, delta)

                            elif etype == "response.function_call_arguments.done":
                                for event in final_call_events(data):
                                    yield event

                            # Response completed — extract usage + non-streamed content
                            # GPT-5.4 does NOT stream tool calls or reasoning; everything
                            # arrives in response.completed.output as a batch.
                            elif etype == "response.completed":
                                completed_response = data.get("response", {})

                                # Extract content from response.output for models
                                # that don't stream individual events (e.g. GPT-5.4).
                                # Only extract items that weren't already streamed.
                                for event in output_events(completed_response, complete=True):
                                    yield event

            if unified and completed_response is None:
                # Raises unless this is a chat reply cut at the output limit
                # with text and no tool calls, which is kept as truncated.
                truncated = settle_finish(request.purpose, incomplete_reason,
                                          received_text=received_text, has_tool_calls=bool(tool_calls))
                if truncated and native_normalizer is not None and native_normalizer.search_pending:
                    # Cut during a native Tool Search, like cut tool arguments:
                    # not a usable answer, and not the route's protocol failure.
                    raise incomplete_reply(incomplete_reason)
            elif request.purpose in COMPACTION_PURPOSES and completed_response is None:
                raise RuntimeError("Compaction response ended before response.completed")
            if native_normalizer is not None:
                native_normalizer.finalize()
            if completed_response is None and not truncated:
                raise incomplete_reply(None)
            calls = []
            for tc in tool_calls:
                call_id = tc.get("call_id") or tc.get("item_id", "")
                if native is None:
                    calls.append(tool_call_event(tc["name"], tc["args"], call_id, tools))
                    continue
                decision = native_call_decisions.get(str(call_id or ""))
                if decision is None:
                    raise NativeProtocolError(
                        "native function call lacks an ordered authorization decision"
                    )
                calls.append({
                    "type": "tool_call",
                    "tool": tc["name"],
                    "wire_tool": tc["name"],
                    "args": parse_tool_arguments(tc["args"]),
                    "arguments_raw": tc["args"],
                    "call_id": call_id,
                    "stream_seq": decision.stream_seq,
                    "native_same_response_executable": (
                        decision.same_response_executable
                    ),
                    "native_error_code": decision.error_code,
                })
            if native is not None and native.record_capability is not None:
                try:
                    await native.record_capability("supported", "request_completed")
                except Exception:
                    # The provider response has already completed; capability
                    # bookkeeping cannot discard or duplicate its tool calls.
                    log.warning(
                        "Could not persist native supported state",
                        exc_info=True,
                    )
            log.info(f"Responses API usage for {model_id}: {stream_usage}")

            await run.complete(incomplete_reason if truncated else "tool_calls" if tool_calls else "stop")
            outcome = "completed"

            if calls:
                for event in calls:
                    yield event
                yield finish_event("tool_calls", stream_usage)
            elif truncated:
                log.warning("Reply for %s stopped at the output limit; kept as truncated", model_id)
                yield {"type": "text_delta", "text": TRUNCATED_REPLY_NOTE}
                yield finish_event("stop", stream_usage, truncated=True)
            else:
                yield finish_event("stop", stream_usage)

        except Exception as e:
            outcome, gateway_error = "failed", e
            if observation is not None:
                observation.annotate_error(e)
            if is_run_revoked(e):
                raise
            if native is not None and native.record_capability is not None:
                from agent.model.native_tool_search import NativeProtocolError

                if isinstance(e, NativeProtocolError):
                    try:
                        await native.record_capability(
                            "unsupported",
                            f"protocol_violation:{type(e).__name__}",
                        )
                    except Exception:
                        log.warning(
                            "Could not persist native protocol fallback",
                            exc_info=True,
                        )
            event = await run.fail(e)
            log.error("Responses API error [%s] (%s): %s", self.classify_error(e), type(e).__name__, e)
            yield event
        finally:
            if observation is not None:
                observation.finish(outcome, gateway_error)
            await run.close()


RESPONSES = ResponsesAdapter()
