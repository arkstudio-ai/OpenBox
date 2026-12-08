"""The model adapter interface, the model profile and the logic both channels share.

The wire itself is pinned by test_model_adapter_wire.py; these check the
pieces: what the profile says about a model, the shared end-of-stream and
tool-call rules, error codes, and that closing the facade stream closes the
adapter's at once.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from agent import llm
from agent.model_adapter import (
    TRANSPORT_INTERRUPTED,
    ModelAdapter,
    OutputLimitReached,
    classify_model_error,
    provider_http_error,
    settle_finish,
    tool_call_event,
)
from agent.model.capabilities import prompt_cache_markers
from agent.model.profile import model_profile
from agent.model_chat import CHAT_COMPLETIONS
from agent.model_responses import RESPONSES


@pytest.fixture(autouse=True)
def _default_config(monkeypatch):
    from core.config import OpenBoxConfig
    config = OpenBoxConfig()
    monkeypatch.setattr("core.config.get_config", lambda: config)
    return config


# -- The profile ------------------------------------------------------------------

@pytest.mark.parametrize("model_id,row", [
    ("openai/gpt-5.4", dict(channel="litellm", tool_dialect="litellm", max_output=128_000,
                            openai_compatible=True, reasoning_in_extra_body=True, cache_mode="key",
                            prompt_family="codex", prefers_patch=True)),
    ("openai/gpt-5-mini", dict(channel="litellm", max_output=64_000)),
    ("azure/gpt-5.2-pro", dict(channel="litellm", max_output=128_000, openai_compatible=True)),
    ("openai/qwen3.8-flash", dict(channel="litellm", max_output=32_000, reasoning_in_extra_body=True,
                                  cache_mode="key", prompt_family="qwen", slow=True)),
    ("deepseek/deepseek-v4-flash", dict(channel="litellm", openai_compatible=False, reasoning_in_extra_body=True,
                                        cache_mode="none", vision=False)),
    ("anthropic/claude-opus-5", dict(channel="litellm", reasoning_in_extra_body=False, cache_mode="markers",
                                     context_limit=1_000_000, prompt_family="anthropic")),
    ("openai/claude-opus-5", dict(cache_mode="key")),
    ("bedrock/anthropic.claude-3-5-sonnet", dict(cache_mode="markers")),
    ("gemini/gemini-3.1-pro", dict(reasoning_in_extra_body=False, cache_mode="none")),
    ("openrouter/meta-llama-4", dict(channel="litellm", cache_mode="none", max_output=32_000, slow=False)),
])
def test_seeded_profile_rows(model_id, row):
    profile = model_profile(model_id)
    assert {field: getattr(profile, field) for field in row} == row
    assert profile.declared == frozenset()


def test_the_channel_is_declared_and_never_read_from_the_id(_default_config):
    """No GPT-5 name sends a request through the Responses API; a declared channel does (待拍板 6)."""
    from core.config import ModelConfig
    _default_config.models = [ModelConfig(id="openai/gpt-5.4", channel="responses"),
                              ModelConfig(id="openai/qwen3.8-flash", channel="responses")]
    for model_id in ("openai/gpt-5.4", "openai/qwen3.8-flash"):
        profile = model_profile(model_id)
        assert (profile.channel, profile.tool_dialect, profile.cache_mode) == ("responses", "responses", "key")
        assert "channel" in profile.declared
    assert model_profile("openai/gpt-5.6-luna").channel == "litellm"


def test_the_pinned_route_states_chat_completions():
    from core.config import PRODUCT_CHAT_MODEL
    profile = model_profile(PRODUCT_CHAT_MODEL)
    assert (profile.channel, profile.max_output, profile.context_limit) == ("litellm", 128_000, 1_050_000)
    assert {"channel", "max_output", "context_limit", "reasoning"} <= profile.declared


def test_configuration_wins_where_it_exists(_default_config):
    from core.config import ModelConfig
    _default_config.models = [ModelConfig(id="deepseek/deepseek-v4-flash", max_tokens=4000,
                                          context_limit=64_000, vision=True),
                              ModelConfig(id="openai/gpt-5.4", max_tokens=500_000)]
    lowered = model_profile("deepseek/deepseek-v4-flash")
    assert (lowered.max_output, lowered.context_limit, lowered.vision) == (4000, 64_000, True)
    # A declared allowance is sent as declared, above the id's allowance too.
    assert model_profile("openai/gpt-5.4").max_output == 500_000


def test_seeding_is_logged_once_per_model(monkeypatch):
    from agent.model import capabilities
    lines = []
    monkeypatch.setattr(capabilities.log, "info", lambda message, *args: lines.append(message % args))
    capabilities._SEEDED.discard("openrouter/once-model")
    model_profile("openrouter/once-model")
    model_profile("openrouter/once-model")
    assert len(lines) == 1 and "openrouter/once-model" in lines[0] and "max_output" in lines[0]


@pytest.mark.parametrize("model_id,expected", [
    ("gpt-5.4-pro", 128_000), ("gpt-5.2-pro", 128_000), ("openai/gpt-5-pro", 128_000),
    ("openai/gpt-5.4-mini", 128_000), ("openai/gpt-5", 64_000), ("openai/gpt-5-nano", 64_000),
    ("openai/gpt-5.1-codex", 64_000), ("anthropic/claude-opus-5", 32_000), ("gpt-4o", 32_000),
])
def test_builtin_output_allowance(model_id, expected):
    assert model_profile(model_id).max_output == expected


def test_former_name_checks_follow_the_profile(monkeypatch):
    """Vision, prompt family, editor, image tokens, deadlines, caching and tool dialect read the profile.

    The profile below says the opposite of what the id's rules would, so a
    caller that still tested the id would answer differently.
    """
    from dataclasses import replace

    from agent.caching import apply_caching
    from agent.model import capabilities
    from agent.model.image_tokens import TileProfile, route_image_profile
    from agent.model.stream_deadline import limits_for
    from agent.prompts.system import PROMPT_ANTHROPIC, get_system_prompt
    from agent.tools.exposure import preferred_editor_id
    from agent.vision import supports_vision

    model = "openai/gpt-5.4"
    seeded = capabilities.seed_profile
    tiles = TileProfile(1, 2)
    monkeypatch.setattr(capabilities, "seed_profile", lambda model_id, declared=None: replace(
        seeded(model_id, declared), vision=False, prompt_family="anthropic", prefers_patch=False,
        image_token_rule=tiles, slow=True, cache_mode="markers", tool_dialect="responses"))

    assert supports_vision(model) is False
    assert get_system_prompt(model) == PROMPT_ANTHROPIC
    assert preferred_editor_id(model, {"edit", "apply_patch"}) == "edit"
    assert route_image_profile(model, provider_kwargs={"api_base": llm.OPENAI_DEFAULT_API_BASE}) is tiles
    assert limits_for(model, None, "chat").total == 600
    assert "cache_control" in str(apply_caching([{"role": "system", "content": "s"}], model))
    assert llm.provider_tool_binding(model, provider_to_canonical={}).dialect == "responses"


async def test_a_registered_adapter_serves_the_channel_a_profile_names(monkeypatch):
    """``add_model_adapter(channel, adapter)``: the profile's channel picks the adapter, never the id."""
    from agent.extensions import IncompleteRegistration, KernelExtensions, use
    from agent.model import profile as profiles
    from tool.framework.tool import ToolContext

    sent = []

    class Echo:
        channel = "echo"

        async def stream(self, request, run):
            sent.append((request.model_id, request.profile.channel, request.output_tokens))
            yield {"type": "text_delta", "text": "hi"}
            yield {"type": "finish", "reason": "stop", "usage": {}}

    channels = {"test/echo": "echo", "openai/gpt-5.4": "echo", "test/lost": "nowhere"}
    declared = profiles.declared_fields
    monkeypatch.setattr(profiles, "declared_fields", lambda model_id: {
        **declared(model_id), **({"channel": channels[model_id]} if model_id in channels else {})})
    registry = KernelExtensions()
    registry.add_model_adapter("echo", Echo())
    with pytest.raises(ValueError, match="already registered"):
        registry.add_model_adapter("echo", Echo())
    with pytest.raises(IncompleteRegistration):
        registry.add_model_adapter("mute", object())
    ctx = ToolContext(session_id="s", user_id="u")
    with use(registry):
        for model_id in ("test/echo", "openai/gpt-5.4"):
            reply = await llm.complete(model_id, ctx, [{"role": "user", "content": "x"}], billing_kind="chat",
                                       metered=False, max_output_tokens=512)
            assert (reply.text, reply.finish_reason) == ("hi", "stop")
        with pytest.raises(ValueError, match="no model adapter serves channel 'nowhere'"):
            await llm.complete("test/lost", ctx, [], billing_kind="chat", metered=False)
    assert sent == [("test/echo", "echo", 512), ("openai/gpt-5.4", "echo", 512)]


@pytest.mark.parametrize("model_id,expected", [
    ("anthropic/claude-sonnet", True), ("bedrock/anthropic.claude", True), ("bedrock/amazon.nova", True),
    ("claude-3-5-sonnet", True), ("openai/claude-opus-5", False), ("openrouter/anthropic/claude", False),
    ("vertex_ai/claude-3", False), ("gpt-4o", False), ("openai/gpt-5", False), ("deepseek-chat", False),
    ("/claude", True),
])
def test_prompt_cache_markers_follow_the_transport_slot(model_id, expected):
    assert prompt_cache_markers(model_id) is expected


# -- The interface ---------------------------------------------------------------

def test_both_channels_implement_the_adapter_interface():
    for adapter, channel in ((CHAT_COMPLETIONS, "litellm"), (RESPONSES, "responses")):
        assert adapter.channel == channel
        for method in ModelAdapter.__dict__:
            if not method.startswith("_") and callable(ModelAdapter.__dict__[method]):
                assert callable(getattr(adapter, method)), (channel, method)


def _request(model_id, **fields):
    defaults = dict(variant=None, tool_choice=None, trace_ctx=None, purpose="chat", cache_key="",
                    max_output_tokens=None)
    return llm._model_request(model_id, ["sys"], [{"role": "user", "content": "hi"}], {},
                              **{**defaults, **fields})


def test_build_request_is_what_the_responses_adapter_sends(monkeypatch):
    monkeypatch.setattr(llm, "provider_kwargs",
                        lambda _model: {"api_key": "k", "api_base": "https://gw.invalid"})
    request = _request("openai/gpt-5.4", cache_key="c" * 64, variant="high")
    wire = RESPONSES.build_request(request)
    assert wire.url == "https://gw.invalid/v1/responses?api-version=2025-03-01-preview"
    assert wire.body == {"model": "gpt-5.4", "input": [{"role": "system", "content": "sys"},
                                                       {"role": "user", "content": "hi"}],
                         "reasoning": {"effort": "high", "summary": "detailed"}, "stream": True,
                         "max_output_tokens": 128_000, "prompt_cache_key": "c" * 64}
    assert wire.headers["Authorization"] == "Bearer k"


@pytest.mark.parametrize("model_id,adapter", [("openai/gpt-4o", CHAT_COMPLETIONS), ("openai/gpt-5.4", RESPONSES)])
def test_reprs_keep_credentials_out(monkeypatch, model_id, adapter):
    """A logged request, or a traceback that shows its locals, must not show the key or the Authorization header."""
    from agent.model_adapter import ChannelRun

    secret = "sk-repr-test-secret"
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {
        "api_key": secret, "api_base": f"https://user:{secret}@gw.invalid/v1",
        "extra_headers": {"X-Api-Key": secret}})
    request = _request(model_id)
    wire = adapter.build_request(request, ChannelRun(request, llm._channel_deps(), adapter.channel))
    # The wire does carry the credential (LiteLLM kwargs, or the header and URL)...
    assert secret in repr(wire.body) + repr(wire.headers) + wire.url
    # ...but neither object's repr shows it.
    for value in (request, wire):
        assert secret not in repr(value)
    assert model_id in repr(request)


@pytest.mark.parametrize("variant,options_max_tokens,sent", [
    # Anthropic draws thinking.budget_tokens out of max_tokens and requires
    # max_tokens to exceed it; a configured options.max_tokens below the
    # budget is raised to the budget plus THINKING_OUTPUT_RESERVE (8,000).
    ("medium", 4096, 10_000 + 8_000),
    ("high", 4096, 16_000 + 8_000),
    ("max", 4096, 32_000 + 8_000),
    ("max", 32_000, 32_000 + 8_000),
    # Above the budget, the configured value is sent as it is.
    ("high", 20_000, 20_000),
])
def test_provider_max_tokens_is_raised_above_the_thinking_budget(monkeypatch, variant, options_max_tokens, sent):
    from agent.model_adapter import ChannelRun

    monkeypatch.setattr(llm, "provider_kwargs",
                        lambda _model: {"api_key": "k", "max_tokens": options_max_tokens})
    request = _request("anthropic/claude-3-7-sonnet", variant=variant)
    budget = request.variant_kwargs["thinking"]["budget_tokens"]
    wire = CHAT_COMPLETIONS.build_request(request, ChannelRun(request, llm._channel_deps(), "litellm"))
    assert wire.body["thinking"] == {"type": "enabled", "budget_tokens": budget}
    assert wire.body["max_tokens"] == sent > budget


def test_a_request_is_resolved_through_the_facade_names(monkeypatch):
    """Replacing agent.llm's resolution names still changes what is sent."""
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {"api_key": "patched"})
    monkeypatch.setattr(llm, "_get_variant_kwargs", lambda *_args: {"reasoning_effort": "low"})
    from dataclasses import replace
    profile = replace(model_profile("openai/gpt-4o"), max_output=123)
    monkeypatch.setattr(llm, "model_profile", lambda _model: profile)
    request = _request("openai/gpt-4o")
    assert (request.provider_kwargs, request.variant_kwargs, request.output_tokens) == (
        {"api_key": "patched"}, {"reasoning_effort": "low"}, 123)
    assert request.profile is profile


# -- Shared rules ------------------------------------------------------------------

@pytest.mark.parametrize("purpose,finish,text,calls,outcome", [
    ("chat", "stop", True, False, False),
    ("chat", "tool_calls", False, True, False),
    ("chat", "function_call", False, True, False),
    ("chat", "length", True, False, True),
    ("chat", "max_tokens", True, False, True),
    ("chat", "length", False, False, RuntimeError),
    ("chat", "length", True, True, RuntimeError),
    ("title", "length", True, False, RuntimeError),
    ("chat", "content_filter", True, False, RuntimeError),
    ("chat", None, True, False, RuntimeError),
    ("compaction", "stop", True, False, False),
    ("compaction", "length", True, False, OutputLimitReached),
    ("compaction_chunk", "tool_calls", True, False, RuntimeError),
    ("compaction", None, True, False, RuntimeError),
])
def test_end_of_stream_rule(purpose, finish, text, calls, outcome):
    if isinstance(outcome, type):
        with pytest.raises(outcome) as raised:
            settle_finish(purpose, finish, received_text=text, has_tool_calls=calls)
        if purpose == "chat" and finish is None:
            assert str(raised.value) == TRANSPORT_INTERRUPTED
    else:
        assert settle_finish(purpose, finish, received_text=text, has_tool_calls=calls) is outcome


def test_tool_call_event_repairs_case_and_marks_unknown_names():
    tools = {"read": object()}
    assert tool_call_event("READ", '{"path":"a"}', "c1", tools) == {
        "type": "tool_call", "tool": "read", "wire_tool": "READ", "args": {"path": "a"},
        "arguments_raw": '{"path":"a"}', "call_id": "c1"}
    unknown = tool_call_event("nope", "{}", "c2", tools)
    assert unknown["invalid"] is True and unknown["args"] == {} and unknown["arguments_raw"] == "{}"


def test_error_codes_follow_the_retry_classification():
    from agent.retry import ContextOverflowError, RetryableError, is_retryable
    from agent.stream_deadline import ModelResponseDeadline

    def status_error(status):
        response = httpx.Response(status, request=httpx.Request("POST", "https://x.invalid"))
        return httpx.HTTPStatusError("refused", request=response.request, response=response)

    cases = {
        "output_limit": OutputLimitReached("cut"),
        "deadline": ModelResponseDeadline("first_progress"),
        "context_overflow": RuntimeError("prompt is too long: 300000 tokens"),
        "rate_limit": provider_http_error(429, "Responses API 429: slow", {}),
        "unavailable": provider_http_error(503, "Responses API 503: down", {}),
        "network": httpx.ConnectError("refused"),
        "timeout": httpx.ReadTimeout("slow"),
        "interrupted": RuntimeError(TRANSPORT_INTERRUPTED),
        "auth": status_error(401),
        "invalid_request": status_error(422),
        "provider_error": provider_http_error(400, "Responses API 400: bad", {}),
    }
    assert {code: classify_model_error(error) for code, error in cases.items()} == {code: code for code in cases}
    assert classify_model_error(ContextOverflowError("x")) == "context_overflow"
    incomplete = RuntimeError("模型回复未完整结束（length）。请重试")
    assert classify_model_error(incomplete) == "incomplete"
    # A transient code is exactly one the retry policy retries.
    for code in ("rate_limit", "unavailable", "network", "timeout", "interrupted"):
        assert is_retryable(cases[code])
    for code in ("output_limit", "deadline", "context_overflow", "auth", "invalid_request", "provider_error"):
        assert is_retryable(cases[code]) is None
    assert is_retryable(incomplete) is None
    assert isinstance(cases["rate_limit"], RetryableError)
    assert not isinstance(cases["provider_error"], RetryableError)


def test_responses_adapter_names_a_refused_native_plan():
    from agent.native_tool_search import NativeFeatureUnsupported
    assert RESPONSES.classify_error(NativeFeatureUnsupported("no")) == "native_unsupported"
    assert CHAT_COMPLETIONS.classify_error(Exception("x")) == "provider_error"


# -- Closing ------------------------------------------------------------------------

class _Hanging:
    status_code = 200
    headers: dict = {}

    def __init__(self):
        self.exited = asyncio.Event()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.exited.set()
        return False

    async def aiter_lines(self):
        yield 'data: {"type":"response.created","response":{"id":"r"}}'
        yield 'data: {"type":"response.output_text.delta","delta":"first"}'
        await asyncio.Event().wait()


async def test_closing_the_facade_stream_closes_the_responses_request_at_once(monkeypatch):
    from agent.extensions import KernelExtensions, use

    finished = []

    class Call:
        context = None
        finished = False

        async def stream_chunks(self, stream, _blocks):
            async for chunk in stream:
                yield chunk

        async def capture_usage(self, usage):
            pass

        async def finish(self, status, *, reason=None, error=None):
            self.finished = True
            finished.append((status, reason))

    from agent.extensions import _NullCallWrapper

    class Wrapper(_NullCallWrapper):
        async def begin_model_call(self, *_args, **_kwargs):
            return Call()

        def chunk_blocks(self, _kind):
            return lambda _chunk: []

    response = _Hanging()
    client = SimpleNamespace(stream=lambda *_args, **_kwargs: response)
    monkeypatch.setattr("agent.gateway.responses_client", lambda: client)
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {"api_key": "k", "api_base": "https://x.invalid"})
    registry = KernelExtensions()
    registry.set_call_wrapper(Wrapper())
    with use(registry):
        stream = llm._stream_responses_api("openai/gpt-5.4", [], [{"role": "user", "content": "hi"}], {})
        assert (await anext(stream))["text"] == "first"
        await stream.aclose()
    assert response.exited.is_set()
    assert finished == [("cancelled", "stream_closed")]


def test_old_import_paths_still_resolve():
    from agent.llm import (  # noqa: F401
        OUTPUT_TOKEN_MAX, RESPONSES_API_VERSION, THINKING_OUTPUT_RESERVE, TRUNCATED_REPLY_NOTE, _FC_ID_OK,
        OutputLimitReached as LegacyOutputLimitReached, ReasoningProfile, _detect_provider,
        provider_kwargs, _get_variant_kwargs, _model_family,
        _stream_litellm_direct, _stream_responses_api, build_litellm_messages,
        build_responses_input, ensure_fc_id, history_has_tool_calls,
        provider_api_base, provider_tool_binding, reasoning_profile, request_output_tokens,
        request_timeout, resolved_subagent_provider_binding, responses_event_error, stream_llm,
        validate_reasoning_variant,
    )
    assert LegacyOutputLimitReached is OutputLimitReached
