"""Both model channels, pinned end to end against recorded output.

For each scripted case this records what a channel sends (the exact
``litellm.acompletion`` kwargs, or the Responses URL, headers and JSON body),
everything the call wrapper is told (``begin_model_call`` payload, usage,
finish), and the events the channel yields. ``fixtures/model_adapter_wire.json``
holds what the code produced when the cases were written; a refactor of the
model layer must reproduce it exactly. ``OPENBOX_WIRE_UPDATE=1`` rewrites the
file, so an intended change is a reviewable diff.

No network: LiteLLM's ``acompletion`` and the Responses HTTP pool are replaced
by scripted streams.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, Field

from agent import llm
from agent.extensions import KernelExtensions, _NullCallWrapper, use
from tool.tool import ToolInfo, ToolResult

GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "model_adapter_wire.json"
UPDATE = os.environ.get("OPENBOX_WIRE_UPDATE") == "1"


# -- Recording call wrapper ---------------------------------------------------

class _Call:
    def __init__(self, log: list):
        self.log = log
        self.finished = False
        self.context = None

    async def stream_chunks(self, stream, block_builder):
        async for chunk in stream:
            yield chunk

    async def chunk(self, raw, *, blocks=None):
        self.log.append({"chunk": True})

    async def capture_usage(self, usage):
        self.log.append({"usage": dict(usage)})

    async def finish(self, status, *, reason=None, error=None):
        self.finished = True
        self.log.append({"finish": status, "reason": reason, "error": _error(error)})

    async def route_changed(self, reason):
        self.log.append({"route_changed": reason})


class _Wrapper(_NullCallWrapper):
    def __init__(self):
        self.log: list = []

    async def begin_model_call(self, ctx, *, purpose, model_id, payload, capture_level):
        self.log.append({"begin": {"purpose": purpose, "model": model_id,
                                   "capture_level": capture_level, "payload": _plain(payload)}})
        return _Call(self.log)

    def chunk_blocks(self, kind):
        self.log.append({"chunk_blocks": kind})
        return lambda _chunk: []

    async def capture_billing(self, context, meter, usage, credits, purpose):
        self.log.append({"billing": {"usage": _plain(usage), "credits": str(credits), "purpose": purpose}})

    def bind_model_billing(self, ctx, meter):
        return None

    def active_request(self, ctx):
        return None

    def __getattr__(self, name):  # tool-body hooks are not used by the channels
        raise AttributeError(name)


def _error(error) -> Any:
    if error is None:
        return None
    out = {"type": type(error).__name__, "message": str(error)}
    for field in ("status_code",):
        if getattr(error, field, None) is not None:
            out[field] = getattr(error, field)
    if getattr(error, "headers", None):
        out["headers"] = dict(error.headers)
    return out


def _plain(value: Any) -> Any:
    """JSON-safe copy; non-JSON request values keep a stable description."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, BaseException):
        return _error(value)
    if type(value).__name__ == "AsyncOpenAI":
        return {"AsyncOpenAI": {"base_url": str(value.base_url), "api_key": value.api_key,
                                "max_retries": value.max_retries, "timeout": repr(value.timeout),
                                "organization": value.organization}}
    return repr(value)


def _events(events: list[dict]) -> list:
    return [_plain(event) for event in events]


# -- Tools and messages -------------------------------------------------------

class _ReadArgs(BaseModel):
    path: str = Field(description="file to read")
    limit: int | None = Field(default=None, description="line cap")


class _Nested(BaseModel):
    name: str


class _WriteArgs(BaseModel):
    title: str
    items: list[_Nested] = Field(default_factory=list)


async def _run(_args, _ctx):
    return ToolResult(output="ok")


def _tools() -> dict[str, ToolInfo]:
    return {
        "read": ToolInfo(id="read", description="Read a file", parameters=_ReadArgs, execute=_run),
        "write": ToolInfo(id="write", description="Write a file", parameters=_WriteArgs, execute=_run,
                          source="custom"),
    }


IMAGE = "data:image/png;base64,iVBORw0KGgo="
HISTORY = [
    {"role": "user", "content": "look", "_images": [IMAGE, {"unresolved": True}]},
    {"role": "assistant", "content": "Reading it.", "tool_calls": [
        {"id": "call_abc", "type": "function", "function": {"name": "read", "arguments": '{"path":"a"}'}},
        {"id": "toolu_" + "x" * 80, "type": "function", "function": {"name": "write", "arguments": "{}"}},
    ]},
    {"role": "tool", "tool_call_id": "call_abc", "content": "file body"},
    {"role": "tool", "tool_call_id": "toolu_" + "x" * 80, "content": {"ok": True}},
    {"role": "user", "content": "next", "_synthetic": True},
]
TRAILING_ASSISTANT = [
    {"role": "user", "content": "hi"},
    {"role": "assistant", "content": "partial"},
]


# -- LiteLLM channel ----------------------------------------------------------

def _chunk(delta=None, finish=None, usage=None):
    from litellm.types.utils import ModelResponseStream
    row = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m",
           "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage is not None:
        row["usage"] = usage
    return ModelResponseStream(**row)


class _Stream:
    def __init__(self, chunks, *, hidden_usage=None):
        self._chunks = list(chunks)
        self._hidden_params = {"usage": hidden_usage} if hidden_usage else {}
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._chunks:
            raise StopAsyncIteration
        item = self._chunks.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        self.closed = True


USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}


def _text_reply(finish="stop", *, reasoning=True, usage=USAGE):
    rows = []
    if reasoning:
        rows.append(_chunk({"role": "assistant", "reasoning_content": "thinking"}))
    rows += [_chunk({"role": "assistant", "content": "Hello"}), _chunk({"content": " world"})]
    if finish is not None:
        rows.append(_chunk({}, finish))
    if usage is not None:
        rows.append(_chunk(None, usage=usage))
    return rows


def _tool_reply():
    def call(index, **fields):
        return _chunk({"tool_calls": [{"index": index, "type": "function", **fields}]})
    return [
        _chunk({"role": "assistant", "content": "Calling."}),
        call(0, id="call_1", function={"name": "READ", "arguments": '{"pa'}),
        call(0, function={"arguments": 'th":"x"}'}),
        call(1, id="call_2", function={"name": "missing", "arguments": "{}"}),
        call(2, id="call_3", function={"name": "write", "arguments": "{}"}),
        _chunk({}, "tool_calls"),
        _chunk(None, usage=USAGE),
    ]


LITELLM_CASES: dict[str, dict] = {
    "qwen_reasoning_text": {"model": "openai/qwen3.8-flash", "messages": [{"role": "user", "content": "hi"}],
                            "tools": True, "reply": _text_reply()},
    "qwen_variant_none_cache_key": {"model": "openai/qwen3.8-flash", "messages": HISTORY, "tools": True,
                                    "variant": "none", "cache_key": "k" * 64, "tool_choice": "required",
                                    "reply": _tool_reply()},
    "qwen_sdk_client": {"model": "openai/qwen3.8-flash", "messages": TRAILING_ASSISTANT, "tools": False,
                        "provider": {"api_key": "test-key", "api_base": "https://gw.invalid/v1",
                                     "organization": "org"},
                        "reply": _text_reply(reasoning=False)},
    "deepseek_gateway_max": {"model": "openai/deepseek-v4-flash", "messages": HISTORY, "tools": False,
                             "variant": "max", "reply": _text_reply()},
    "deepseek_native_off": {"model": "deepseek/deepseek-v4-flash", "messages": HISTORY, "tools": True,
                            "variant": "off", "tool_choice": "auto", "reply": _text_reply()},
    "claude_budget_max": {"model": "anthropic/claude-sonnet-4-20250514", "messages": HISTORY, "tools": True,
                          "variant": "max", "cache_key": "k" * 64, "reply": _text_reply()},
    "claude_adaptive_output_cap": {"model": "anthropic/claude-opus-5", "messages": TRAILING_ASSISTANT,
                                   "tools": True, "max_output_tokens": 5000, "reply": _text_reply()},
    "bedrock_markers": {"model": "bedrock/anthropic.claude-3-5-sonnet", "messages": HISTORY, "tools": False,
                        "reply": _text_reply(reasoning=False)},
    "gemini_budget": {"model": "gemini/gemini-3.1-pro", "messages": [{"role": "user", "content": "hi"}],
                      "tools": True, "variant": "high", "reply": _text_reply()},
    "gpt4o_plain": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}], "tools": True,
                    "tool_choice": "required", "reply": _text_reply(reasoning=False)},
    "unknown_route": {"model": "openrouter/meta-llama-4", "messages": [{"role": "user", "content": "hi"}],
                      "tools": False, "reply": _text_reply(reasoning=False)},
    "tool_calls": {"model": "openai/qwen3.8-flash", "messages": [{"role": "user", "content": "go"}],
                   "tools": True, "reply": _tool_reply()},
    "chat_length_truncated": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                              "tools": False, "reply": _text_reply("length")},
    "chat_length_with_tool_call": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                                   "tools": True, "reply": _tool_reply()[:-2] + [_chunk({}, "length")]},
    "compaction_length": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                          "tools": False, "purpose": "compaction", "reply": _text_reply("length")},
    "compaction_tool_calls_finish": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                                     "tools": False, "purpose": "compaction", "reply": _text_reply("tool_calls")},
    "compaction_stop": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                        "tools": False, "purpose": "compaction_chunk", "reply": _text_reply()},
    "missing_finish": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                       "tools": False, "reply": _text_reply(None)},
    "content_filter": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                       "tools": False, "reply": _text_reply("content_filter")},
    "asset_description": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}],
                          "tools": False, "purpose": "asset_description", "reply": _text_reply()},
    "hidden_usage": {"model": "anthropic/claude-sonnet-4-20250514", "messages": [{"role": "user", "content": "hi"}],
                     "tools": False, "reply": _text_reply(usage=None), "hidden_usage": USAGE},
    "stream_raises": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}], "tools": False,
                      "reply": _text_reply()[:2] + [httpx.ReadError("connection reset")]},
    "dispatch_raises": {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "hi"}], "tools": False,
                        "raise": RuntimeError("Provider returned error 503")},
}


async def _run_litellm(case: dict, monkeypatch) -> dict:
    import litellm
    sent: list = []

    async def acompletion(**kwargs):
        sent.append(_plain(kwargs))
        if case.get("raise"):
            raise case["raise"]
        return _Stream(case["reply"], hidden_usage=case.get("hidden_usage"))

    for setting in ("modify_params", "drop_params", "reasoning_auto_summary"):
        monkeypatch.setattr(litellm, setting, getattr(litellm, setting))
    monkeypatch.setattr(litellm, "acompletion", acompletion)
    monkeypatch.setattr(llm, "_get_provider_kwargs", lambda _model: dict(case.get("provider") or {}))
    wrapper = _Wrapper()
    with use(_registry(wrapper)):
        events = [event async for event in llm._stream_litellm_direct(
            case["model"], ["System one", "System two"], case["messages"],
            _tools() if case["tools"] else {}, variant=case.get("variant"),
            tool_choice=case.get("tool_choice"), purpose=case.get("purpose", "chat"),
            cache_key=case.get("cache_key", ""), max_output_tokens=case.get("max_output_tokens"),
        )]
    return {"sent": sent, "wrapper": wrapper.log, "events": _events(events)}


def _registry(wrapper) -> KernelExtensions:
    registry = KernelExtensions()
    registry.set_call_wrapper(wrapper)
    return registry


# -- Responses channel --------------------------------------------------------

class _Response:
    def __init__(self, status: int, lines=(), body: bytes = b"", headers=None):
        self.status_code = status
        self._lines = list(lines)
        self._body = body
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def aread(self):
        return self._body

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _Client:
    def __init__(self, responses, sent):
        self._responses = list(responses)
        self._sent = sent
        self.is_closed = False

    def stream(self, method, url, **kwargs):
        self._sent.append(_plain({"method": method, "url": url, **kwargs}))
        return self._responses.pop(0)


def _sse(*events) -> list[str]:
    return [f"data: {json.dumps(event, separators=(',', ':'))}" if isinstance(event, dict) else event
            for event in events] + ["data: [DONE]"]


R_USAGE = {"input_tokens": 50, "output_tokens": 9, "total_tokens": 59,
           "input_tokens_details": {"cached_tokens": 10}}
CREATED = {"type": "response.created", "response": {"id": "resp_1"}}
COMPLETED = {"type": "response.completed", "response": {"id": "resp_1", "usage": R_USAGE, "output": []}}


def _streamed_text():
    return _sse(CREATED,
                {"type": "response.reasoning_summary_text.delta", "delta": "plan"},
                {"type": "response.output_text.delta", "delta": "Hi"},
                {"type": "response.output_text.delta", "delta": " there"},
                "event: keepalive",
                COMPLETED)


def _streamed_calls():
    return _sse(
        CREATED,
        {"type": "response.output_item.added",
         "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "READ"}},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"path":'},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '"x"}'},
        {"type": "response.function_call_arguments.done", "item_id": "fc_1", "call_id": "call_1",
         "name": "READ", "arguments": '{"path":"x"}'},
        {"type": "response.output_item.done", "item": {"type": "function_call", "id": "fc_1",
                                                        "call_id": "call_1", "name": "READ",
                                                        "arguments": '{"path":"x"}'}},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_2", "call_id": "call_2",
         "name": "missing", "delta": "{}"},
        {"type": "response.output_item.done", "item": {"type": "message", "content": []}},
        {"type": "response.completed", "response": {"id": "resp_1", "usage": R_USAGE, "output": [
            {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "READ",
             "arguments": '{"path":"x"}'},
            {"type": "function_call", "id": "fc_3", "call_id": "call_3", "name": "write", "arguments": "{}"},
        ]}},
    )


def _batched():
    return _sse(CREATED, {"type": "response.completed", "response": {"id": "resp_1", "usage": R_USAGE, "output": [
        {"type": "reasoning", "summary": [{"text": "plan a"}, {"text": ""}, {"text": "plan b"}]},
        {"type": "message", "content": [{"type": "output_text", "text": "Batched"},
                                        {"type": "refusal", "text": "no"}]},
        {"type": "function_call", "id": "fc_9", "call_id": "call_9", "name": "read", "arguments": '{"path":"b"}'},
    ]}})


GPT = "openai/gpt-5.4"
PROVIDER = {"api_key": "test-key", "api_base": "https://gw.invalid",
            "extra_headers": {"OpenAI-Beta": "responses-v1", "Authorization": "Bearer nope", "X-Trace": "t"},
            "anthropic_beta": ["a", "b"]}
RESPONSES_CASES: dict[str, dict] = {
    "streamed_text": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": True,
                      "responses": [_Response(200, _streamed_text())]},
    "history_variant_cache": {"model": "openai/gpt-5.2", "messages": HISTORY, "tools": True, "variant": "max",
                              "tool_choice": "required", "cache_key": "k" * 64, "max_output_tokens": 4000,
                              "provider": {**PROVIDER, "api_base": "https://gw.invalid/v1/"},
                              "responses": [_Response(200, _streamed_calls())]},
    "plain_gpt5_default_effort": {"model": "openai/gpt-5", "messages": TRAILING_ASSISTANT, "tools": False,
                                  "tool_choice": "required", "responses": [_Response(200, _batched())]},
    "variant_none": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                     "variant": "none", "responses": [_Response(200, _streamed_text())]},
    "replay_items": {"model": GPT, "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "_responses_input_items": [{"type": "reasoning", "id": "rs_1"}]},
        {"role": "user", "content": "more"}], "tools": False, "responses": [_Response(200, _streamed_text())]},
    "http_429": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                 "responses": [_Response(429, body=b"slow down", headers={"retry-after": "3"})]},
    "http_400": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                 "responses": [_Response(400, body="bad request ☃".encode())]},
    "http_500": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                 "responses": [_Response(500, body=b"upstream")]},
    "incomplete_max_output": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                              "responses": [_Response(200, _sse(CREATED, {
                                  "type": "response.incomplete", "response": {
                                      "id": "resp_1", "usage": R_USAGE,
                                      "incomplete_details": {"reason": "max_output_tokens"}}}))]},
    "failed_event": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                     "responses": [_Response(200, _sse(CREATED, {
                         "type": "response.failed", "response": {"error": {"code": "server_error",
                                                                           "message": "boom"}}}))]},
    "error_event": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                    "responses": [_Response(200, _sse({"type": "error", "error": "plain"}))]},
    "no_completed": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                     "responses": [_Response(200, _sse(CREATED, {"type": "response.output_text.delta",
                                                                  "delta": "cut"}))]},
    "compaction_no_completed": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                                "purpose": "compaction",
                                "responses": [_Response(200, _sse(CREATED, {"type": "response.output_text.delta",
                                                                             "delta": "cut"}))]},
    "malformed_sse": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                      "responses": [_Response(200, ["data: {not json"] + _streamed_text())]},
    "response_id_changed": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                            "responses": [_Response(200, _sse(CREATED, {
                                "type": "response.completed", "response": {"id": "resp_2", "output": []}}))]},
    "arguments_after_done": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": True,
                             "responses": [_Response(200, _sse(
                                 CREATED,
                                 {"type": "response.output_item.done", "item": {
                                     "type": "function_call", "id": "fc_1", "call_id": "c1", "name": "read",
                                     "arguments": "{}"}},
                                 {"type": "response.function_call_arguments.delta", "item_id": "fc_1",
                                  "delta": "x"}))]},
    "arguments_conflict": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": True,
                           "responses": [_Response(200, _sse(
                               CREATED,
                               {"type": "response.function_call_arguments.delta", "item_id": "fc_1",
                                "call_id": "c1", "name": "read", "delta": "{}"},
                               {"type": "response.output_item.done", "item": {
                                   "type": "function_call", "id": "fc_1", "call_id": "c1", "name": "read",
                                   "arguments": '{"path":"other"}'}}))]},
    "missing_api_key": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                        "provider": {"api_base": "https://gw.invalid/v1"}, "responses": []},
    "missing_api_base": {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False,
                         "provider": {"api_key": "k"}, "responses": []},
}


async def _run_responses(case: dict, monkeypatch) -> dict:
    sent: list = []
    client = _Client(case["responses"], sent)
    monkeypatch.setattr("agent.gateway.responses_client", lambda: client)
    provider = case.get("provider") or {"api_key": "test-key", "api_base": "https://gw.invalid/v1"}
    monkeypatch.setattr(llm, "_get_provider_kwargs", lambda _model: dict(provider))
    wrapper = _Wrapper()
    with use(_registry(wrapper)):
        events = [event async for event in llm._stream_responses_api(
            case["model"], ["System one", "System two"], case["messages"],
            _tools() if case["tools"] else {}, variant=case.get("variant"),
            tool_choice=case.get("tool_choice"), purpose=case.get("purpose", "chat"),
            cache_key=case.get("cache_key", ""), max_output_tokens=case.get("max_output_tokens"),
        )]
    return {"sent": sent, "wrapper": wrapper.log, "events": _events(events)}


# -- Responses channel with OpenAI native Tool Search -------------------------

def _native():
    from agent.native_tool_search import build_openai_responses_native_plan
    from agent.tool_exposure import ExposurePlan, build_eligible_catalog

    def tool(tool_id):
        return ToolInfo(id=tool_id, description=f"describe {tool_id}", parameters=_ReadArgs, execute=_run,
                        canonical_id=tool_id, provider_name=tool_id)

    tools = {"capability_search": tool("capability_search"), "bash": tool("bash"), "read": tool("read")}
    plan = ExposurePlan(direct_ids=("bash", "capability_search"), deferred_ids=("read",),
                        discovery_ids=("read",), reasons={"bash": "resident", "capability_search": "resident"},
                        strategy="portable", schema_chars=0)
    native_plan = build_openai_responses_native_plan(build_eligible_catalog(tools), plan)
    budget = SimpleNamespace(_capability_search_calls=0, _capability_revealed_ids=set(),
                             _capability_result_chars=0, _capability_max_search_calls=2,
                             _capability_max_reveals=5, _capability_max_result_chars=2_000)
    return tools, native_plan, budget


def _native_success(native_plan):
    deferred = next(dict(t) for t in native_plan.tools if t.get("name") == "read")
    return _sse(CREATED, {"type": "response.completed", "response": {"id": "resp_1", "usage": R_USAGE, "output": [
        {"id": "tsc_1", "type": "tool_search_call", "execution": "server", "status": "completed",
         "arguments": {"query": "read"}},
        {"id": "tso_1", "type": "tool_search_output", "execution": "server", "status": "completed",
         "tools": [deferred]},
        {"id": "fc_1", "type": "function_call", "call_id": "call_native_1", "name": "read",
         "arguments": '{"path":"n"}'},
    ]}})


NATIVE_CASES = ("native_success", "native_unsupported_fallback", "native_protocol_violation")


async def _run_native(name: str, monkeypatch, *, lines=None) -> dict:
    tools, native_plan, budget = _native()
    if lines is not None:
        responses = [_Response(200, lines)]
    elif name == "native_success":
        responses = [_Response(200, _native_success(native_plan))]
    elif name == "native_unsupported_fallback":
        responses = [_Response(400, body=b'{"error":{"param":"tools[1].defer_loading","code":"unknown_parameter"}}'),
                     _Response(200, _streamed_text())]
    else:
        responses = [_Response(200, _sse({"type": "response.output_item.done", "item": {
            "id": "tsc_1", "type": "tool_search_call", "execution": "server", "status": "completed",
            "arguments": {"query": "read"}}}))]
    sent: list = []
    client = _Client(responses, sent)
    monkeypatch.setattr("agent.gateway.responses_client", lambda: client)
    monkeypatch.setattr(llm, "_get_provider_kwargs", lambda _model: dict(PROVIDER))
    recorded: list = []

    async def record(status, reason=""):
        recorded.append([status, reason])

    wrapper = _Wrapper()
    with use(_registry(wrapper)):
        events = [event async for event in llm._stream_responses_api(
            GPT, ["native system"], [
                {"role": "user", "content": "hi"},
                {"role": "assistant", "content": "", "_responses_input_items": [{"type": "reasoning", "id": "r"}]},
                {"role": "user", "content": "go"}],
            {"bash": tools["bash"]}, native_plan=native_plan, native_portable_tools=tools,
            native_portable_system=["portable system"], native_record_capability=record,
            native_discovery_state=budget, tool_choice="auto", cache_key="c" * 64,
        )]
    return {"sent": sent, "wrapper": wrapper.log, "recorded": recorded, "events": _events(events)}


# -- stream_llm facade --------------------------------------------------------

class _Meter:
    finished = False

    def __init__(self, log):
        self.log = log

    async def finish(self, usage):
        self.finished = True
        self.log.append({"meter_finish": _plain(usage)})
        return "0.25"


FACADE_CASES = {
    "litellm_text": {"channel": "litellm", "model": "openai/qwen3.8-flash", **LITELLM_CASES["qwen_reasoning_text"]},
    "litellm_error": {"channel": "litellm", **LITELLM_CASES["dispatch_raises"]},
    "responses_calls": {"channel": "responses", **RESPONSES_CASES["history_variant_cache"],
                        "responses": [_Response(200, _streamed_calls())]},
}


async def _run_facade(case: dict, monkeypatch) -> dict:
    from billing.service import UsageMeter
    log: list = []

    async def start(**kwargs):
        log.append({"meter_start": kwargs})
        return _Meter(log)

    monkeypatch.setattr(UsageMeter, "start", start)
    if case["channel"] == "litellm":
        inner = await _prepare_litellm(case, monkeypatch)
    else:
        inner = await _prepare_responses(case, monkeypatch)
    ctx = SimpleNamespace(session_id=None, user_id=None, message_id="m1", abort=None,
                          _native_tool_plan=None, _native_portable_tools=None, _native_portable_system=None,
                          _native_record_capability=None)
    wrapper = _Wrapper()
    registry = _registry(wrapper)
    # The meter the facade called directly before billing became a plugin; the
    # recording (made before that change) pins it to the same calls.
    from billing.plugin import CreditMeter
    registry.set_model_meter(CreditMeter())
    with use(registry):
        events = [event async for event in llm.stream_llm(
            SimpleNamespace(name="build"), ["System"], case["messages"], _tools() if case["tools"] else {},
            case["model"], ctx, variant=case.get("variant"), tool_choice=case.get("tool_choice"),
            cache_key=case.get("cache_key", ""), max_output_tokens=case.get("max_output_tokens"),
        )]
    return {"sent": inner, "wrapper": wrapper.log, "meter": log, "events": _events(events)}


async def _prepare_litellm(case, monkeypatch):
    import litellm
    sent: list = []

    async def acompletion(**kwargs):
        sent.append(_plain(kwargs))
        if case.get("raise"):
            raise case["raise"]
        return _Stream(case["reply"])

    for setting in ("modify_params", "drop_params", "reasoning_auto_summary"):
        monkeypatch.setattr(litellm, setting, getattr(litellm, setting))
    monkeypatch.setattr(litellm, "acompletion", acompletion)
    monkeypatch.setattr(llm, "_get_provider_kwargs", lambda _model: {})
    return sent


async def _prepare_responses(case, monkeypatch):
    sent: list = []
    client = _Client(case["responses"], sent)
    monkeypatch.setattr("agent.gateway.responses_client", lambda: client)
    provider = case.get("provider") or {"api_key": "test-key", "api_base": "https://gw.invalid/v1"}
    monkeypatch.setattr(llm, "_get_provider_kwargs", lambda _model: dict(provider))
    return sent


# -- Golden comparison --------------------------------------------------------

def _golden() -> dict:
    return json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {}


_RESULTS: dict[str, Any] = {}


def _check(name: str, observed: dict) -> None:
    # Key order is part of the wire (a JSON body is sent in insertion order),
    # so the recording keeps it and the comparison is on the JSON text.
    observed = json.loads(json.dumps(observed, ensure_ascii=False))
    if UPDATE:
        golden = _golden()
        golden[name] = observed
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        ordered = {key: golden[key] for key in sorted(golden)}
        GOLDEN.write_text(json.dumps(ordered, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        return
    expected = _golden().get(name)
    assert expected is not None, f"no recording for {name}; run with OPENBOX_WIRE_UPDATE=1"
    assert observed == expected
    assert json.dumps(observed, ensure_ascii=False) == json.dumps(expected, ensure_ascii=False)


@pytest.fixture(autouse=True)
def _hermetic_config(monkeypatch):
    from core.config import OpenBoxConfig
    monkeypatch.setattr("core.config.get_config", lambda: OpenBoxConfig())


@pytest.mark.parametrize("name", sorted(LITELLM_CASES))
async def test_litellm_channel_is_unchanged(name, monkeypatch):
    _check(f"litellm/{name}", await _run_litellm(LITELLM_CASES[name], monkeypatch))


@pytest.mark.parametrize("name", sorted(RESPONSES_CASES))
async def test_responses_channel_is_unchanged(name, monkeypatch):
    case = dict(RESPONSES_CASES[name])
    case["responses"] = [_Response(r.status_code, r._lines, r._body, r.headers) for r in case["responses"]]
    _check(f"responses/{name}", await _run_responses(case, monkeypatch))


@pytest.mark.parametrize("name", NATIVE_CASES)
async def test_native_responses_channel_is_unchanged(name, monkeypatch):
    _check(f"native/{name}", await _run_native(name, monkeypatch))


@pytest.mark.parametrize("name", sorted(FACADE_CASES))
async def test_stream_llm_facade_is_unchanged(name, monkeypatch):
    case = dict(FACADE_CASES[name])
    if "responses" in case:
        case["responses"] = [_Response(r.status_code, r._lines, r._body, r.headers) for r in case["responses"]]
    _check(f"stream_llm/{name}", await _run_facade(case, monkeypatch))

def _end(output, usage=None):
    return {"type": "response.completed", "response": {
        "id": "resp_1", "output": output, "usage": R_USAGE if usage is None else usage}}


def _message(item_id, *parts):
    return {"type": "message", "id": item_id,
            "content": [{"type": "output_text", "text": text} for text in parts]}


async def _play(monkeypatch, *events):
    return await _run_responses({"model": GPT, "tools": True, "messages": HISTORY,
                                 "responses": [_Response(200, _sse(CREATED, *events))]}, monkeypatch)


def _assert_failed_before_dispatch(result):
    assert result["events"][-1]["type"] == "error"
    assert not any(e["type"] in {"tool_call", "finish"} for e in result["events"])
    assert [entry["finish"] for entry in result["wrapper"] if "finish" in entry] == ["failed"]


@pytest.mark.parametrize("raw", ["", "{", "null", "[]", '"text"', '{"value":NaN}'])
@pytest.mark.parametrize("route", ["chat", "responses", "native"])
async def test_invalid_final_batch_never_dispatches_its_valid_first_call(monkeypatch, route, raw):
    args = ["{}", raw]
    if route == "chat":
        reply = [_chunk({"tool_calls": [{"index": i, "id": f"c{i}", "type": "function",
                                          "function": {"name": "read", "arguments": value}}]})
                 for i, value in enumerate(args)]
        result = await _run_litellm({**LITELLM_CASES["qwen_reasoning_text"],
                                     "reply": [*reply, _chunk({}, "tool_calls")]}, monkeypatch)
    else:
        calls = [{"type": "function_call", "id": f"fc_{i}", "call_id": f"c{i}",
                  "name": "bash", "arguments": value} for i, value in enumerate(args)]
        if route == "native":
            result = await _run_native("native_success", monkeypatch, lines=_sse(CREATED, _end(calls)))
            assert ["supported", "request_completed"] not in result["recorded"]
        else:
            result = await _play(monkeypatch, _end(calls))
    _assert_failed_before_dispatch(result)


async def test_terminal_tool_arguments_complete_a_prefix_once(monkeypatch):
    call = {"type": "function_call", "id": "fc_x", "name": "read", "call_id": "c"}
    completed = {**call, "arguments": '{"path":"abc"}'}
    result = await _play(monkeypatch,
        {"type": "response.output_item.added", "item": call},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_x", "delta": '{"path":'},
        {"type": "response.output_item.done", "item": completed}, _end([completed]))
    assert [e["args"] for e in result["events"] if e["type"] == "tool_call"] == [{"path": "abc"}]
    assert len([e for e in result["events"] if e["type"] == "tool_call_args_delta"]) == 2


@pytest.mark.parametrize("damaged", [False, True])
async def test_recover_only_unseen_text_and_reasoning_in_terminal_order(monkeypatch, damaged):
    reason = {"type": "reasoning", "id": "r", "summary": [{"text": "plan"}, {"text": " more"}]}
    final = _end([reason, _message("a", "Hello", " world"), _message("b", "!")])
    result = await _play(monkeypatch,
        {"type": "response.reasoning_summary_text.delta", "item_id": "r", "summary_index": 0, "delta": "pl"},
        {"type": "response.output_text.delta", "output_index": 1, "content_index": 0, "delta": "He"},
        *(["data:{broken"] if damaged else []), final, final)
    assert [e["text"] for e in result["events"] if e["type"] == "text_delta"] == ["He", "llo", " world", "!"]
    assert [e["text"] for e in result["events"] if e["type"] == "reasoning_delta"] == ["pl", "an", " more"]
    assert result["events"][-1]["type"] == "finish"


@pytest.mark.parametrize(("seen_id", "seen_part", "output"), [
    ("a", 0, []), ("a", 0, [_message("a", "other")]),
    ("wrong", 0, [_message("a", "ok")]), ("a", 1, [_message("a", "ok")]),
])
async def test_damaged_or_conflicting_text_has_no_successful_finish(monkeypatch, seen_id, seen_part, output):
    result = await _play(monkeypatch, {"type": "response.output_text.delta", "item_id": seen_id,
                                       "content_index": seen_part, "delta": "ok"}, "data: {bad", _end(output))
    _assert_failed_before_dispatch(result)


@pytest.mark.parametrize("reported", [False, True])
async def test_usage_keeps_missing_and_measured_zero_distinct_on_wire(monkeypatch, reported):
    usage = {"input_tokens": 50, "output_tokens": 9}
    if reported:
        usage["input_tokens_details"] = {"cached_tokens": 0, "cache_write_tokens": 0}
    result = await _play(monkeypatch, _end([_message("a", "ok")], usage))
    readings = [result["events"][-1]["usage"], *(r["usage"] for r in result["wrapper"] if "usage" in r)]
    assert len(readings) >= 2
    for reading in readings:
        for key in ("cache_read", "cache_write"):
            if reported:
                assert reading[key] == 0
            else:
                assert key not in reading


async def test_damaged_stream_requires_terminal_confirmation_of_every_tool(monkeypatch):
    call = {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "read", "arguments": "{}"}
    observed = {"type": "response.output_item.done", "item": call}
    missing = await _play(monkeypatch, observed, "data: [broken", _end([_message("a", "ok")]))
    _assert_failed_before_dispatch(missing)
    confirmed = await _play(monkeypatch, observed, "data: [broken", _end([call]))
    assert [e["call_id"] for e in confirmed["events"] if e["type"] == "tool_call"] == ["c1"]


@pytest.mark.parametrize(("field", "value"), [("name", "write"), ("call_id", "new"), ("id", "fc_new")])
async def test_terminal_call_identity_cannot_change(monkeypatch, field, value):
    call = {"type": "function_call", "id": "fc_1", "call_id": "c1", "name": "read", "arguments": "{}"}
    result = await _play(monkeypatch, {"type": "response.output_item.done", "item": call},
                         _end([{**call, field: value}]))
    _assert_failed_before_dispatch(result)
