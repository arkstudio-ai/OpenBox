"""agent_tuning.unified_model_channel_rules: the Responses channel follows the Chat Completions rules.

Off, the recorded wire (tests/unit/test_model_adapter_wire.py) is unchanged.
On, the Responses channel differs only where the two channels used to
(4bb0d546:docs/kernel-refactor/model-adapter.md, "有意保留的差别"):

- a chat reply cut at ``max_output_tokens`` is kept and marked truncated,
  exactly as LiteLLM keeps a ``length`` reply; a cut without text, or with
  cut tool arguments, fails with the same message LiteLLM gives;
- a request that cannot be built is an ``error`` event instead of raising;
- an unfinished compaction fails with the same wording as LiteLLM's;
- the gateway observation (timing log, first-progress and idle deadlines)
  wraps the request.
Every other recorded case stays byte-identical with the switch on.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from agent.model import llm
from agent.extensions import use
from agent.model.adapter import TRUNCATED_REPLY_NOTE
from agent.model.responses import ResponsesAdapter
from core.config import AgentTuningConfig, OpenBoxConfig
from tests.unit.test_model_adapter_wire import (
    COMPLETED,
    CREATED,
    NATIVE_CASES,
    PROVIDER,
    R_USAGE,
    RESPONSES_CASES,
    _Client,
    _native,
    _Response,
    _Wrapper,
    _events,
    _golden,
    _registry,
    _run_native,
    _run_responses,
    _sse,
)

GPT = "openai/gpt-5.4"
#: The recorded cases whose outcome the switch changes; all others must match the recording.
DIVERGENT = {"incomplete_max_output", "compaction_no_completed"}


@pytest.fixture
def unified(monkeypatch):
    def install(on: bool = True, **fields):
        config = OpenBoxConfig(agent_tuning=AgentTuningConfig(unified_model_channel_rules=on, **fields))
        monkeypatch.setattr("core.config.get_config", lambda: config)
    install()
    return install


def _fresh(case: dict) -> dict:
    case = dict(case)
    case["responses"] = [_Response(r.status_code, r._lines, r._body, r.headers) for r in case["responses"]]
    return case


def _same_as_recording(name: str, observed: dict) -> None:
    observed = json.loads(json.dumps(observed, ensure_ascii=False))
    assert observed == _golden()[name]


@pytest.mark.parametrize("name", sorted(set(RESPONSES_CASES) - DIVERGENT))
async def test_on_leaves_every_other_recorded_case_unchanged(unified, monkeypatch, name):
    _same_as_recording(f"responses/{name}", await _run_responses(_fresh(RESPONSES_CASES[name]), monkeypatch))


@pytest.mark.parametrize("name", NATIVE_CASES)
async def test_on_leaves_native_tool_search_unchanged(unified, monkeypatch, name):
    _same_as_recording(f"native/{name}", await _run_native(name, monkeypatch))


def _incomplete(*, output=(), reason="max_output_tokens"):
    return {"type": "response.incomplete", "response": {
        "id": "resp_1", "usage": R_USAGE, "output": list(output),
        "incomplete_details": {"reason": reason}}}


async def _run(monkeypatch, lines, *, purpose="chat", tools=False):
    case = {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": tools,
            "purpose": purpose, "responses": [_Response(200, lines)]}
    return await _run_responses(case, monkeypatch)


def _kinds(events):
    return [event["type"] for event in events]


async def test_streamed_reply_cut_at_the_output_limit_is_kept_as_truncated(unified, monkeypatch):
    result = await _run(monkeypatch, _sse(
        CREATED,
        {"type": "response.output_text.delta", "delta": "Hello"},
        {"type": "response.output_text.delta", "delta": " world"},
        _incomplete()))
    events = result["events"]
    assert [e["text"] for e in events if e["type"] == "text_delta"] == ["Hello", " world", TRUNCATED_REPLY_NOTE]
    assert events[-1]["type"] == "finish"
    assert events[-1]["reason"] == "stop" and events[-1]["truncated"] is True
    assert events[-1]["usage"]["output"] == 9
    # The capture ends as LiteLLM's does for a "length" finish.
    assert result["wrapper"][-1] == {"finish": "completed", "reason": "length", "error": None}
    # Same shape as the Chat Completions channel's recorded truncated reply.
    litellm_case = _golden()["litellm/chat_length_truncated"]["events"]
    assert _kinds(events)[-2:] == _kinds(litellm_case)[-2:] == ["text_delta", "finish"]
    assert events[-2] == litellm_case[-2]
    assert events[-1]["truncated"] == litellm_case[-1]["truncated"]


async def test_batched_reply_in_the_incomplete_response_is_kept(unified, monkeypatch):
    result = await _run(monkeypatch, _sse(CREATED, _incomplete(output=[
        {"type": "reasoning", "summary": [{"text": "plan"}]},
        {"type": "message", "content": [{"type": "output_text", "text": "Batched"}]},
    ])))
    events = result["events"]
    assert [(e["type"], e.get("text")) for e in events if e["type"] in {"text_delta", "reasoning_delta"}] == [
        ("reasoning_delta", "plan"), ("text_delta", "Batched"), ("text_delta", TRUNCATED_REPLY_NOTE)]
    assert events[-1]["truncated"] is True


async def test_cut_without_text_fails_as_litellm_does(unified, monkeypatch):
    result = await _run(monkeypatch, RESPONSES_CASES["incomplete_max_output"]["responses"][0]._lines)
    assert result["events"][-1] == {"type": "error", "error": {
        "type": "RuntimeError", "message": "模型回复未完整结束（length）。请重试；已收到的片段不作为最终答复。"}}


async def test_cut_tool_arguments_are_never_dispatched(unified, monkeypatch):
    result = await _run(monkeypatch, _sse(
        CREATED,
        {"type": "response.output_text.delta", "delta": "Calling"},
        {"type": "response.output_item.added",
         "item": {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read"}},
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": '{"pa'},
        _incomplete()), tools=True)
    events = result["events"]
    assert not [e for e in events if e["type"] == "tool_call"]
    expected = _golden()["litellm/chat_length_with_tool_call"]["events"][-1]
    assert events[-1] == expected


async def test_compaction_cut_at_the_output_limit_reads_as_litellm(unified, monkeypatch):
    result = await _run(monkeypatch, _sse(
        CREATED, {"type": "response.output_text.delta", "delta": "partial"}, _incomplete()),
        purpose="compaction")
    assert result["events"][-1] == _golden()["litellm/compaction_length"]["events"][-1]
    assert result["events"][-1]["error"]["type"] == "OutputLimitReached"


async def test_unfinished_compaction_reads_as_litellm(unified, monkeypatch):
    result = await _run_responses(_fresh(RESPONSES_CASES["compaction_no_completed"]), monkeypatch)
    assert result["events"][-1] == {"type": "error", "error": {
        "type": "RuntimeError", "message": "Compaction response did not finish normally: missing finish"}}
    recorded = _golden()["responses/compaction_no_completed"]
    assert result["sent"] == recorded["sent"]
    assert result["events"][:-1] == recorded["events"][:-1]


@pytest.mark.parametrize("on", [False, True])
@pytest.mark.parametrize("details", ["max_output_tokens", ["max_output_tokens"], 7])
async def test_incomplete_details_that_are_not_an_object_read_as_none(unified, monkeypatch, on, details):
    """Both switch states used to call ``.get`` on them and fail with an AttributeError."""
    unified(on)
    result = await _run(monkeypatch, _sse(
        CREATED, {"type": "response.output_text.delta", "delta": "x"},
        {"type": "response.incomplete", "response": {"id": "resp_1", "usage": R_USAGE,
                                                     "incomplete_details": details}}))
    error = result["events"][-1]
    assert error["type"] == "error"
    if on:
        # As for incomplete_details without a reason: the shared end-of-stream rule.
        assert error["error"] == {"type": "RuntimeError", "message": "模型回复传输中断，未收到完整结束标记。请重试；已收到的片段不作为最终答复。"}
    else:
        assert error["error"] == {"type": "Exception", "message": f"response.incomplete: {details}"}
    # The capture is finished once, as failed.
    assert [entry for entry in result["wrapper"] if "finish" in entry] == [
        {"finish": "failed", "reason": None, "error": {
            "type": "RuntimeError",
            "message": error["error"]["message"] if on else f"response.incomplete: {details}"}}]


async def test_other_incomplete_reasons_follow_the_shared_rule(unified, monkeypatch):
    result = await _run(monkeypatch, _sse(
        CREATED, {"type": "response.output_text.delta", "delta": "x"}, _incomplete(reason="content_filter")))
    assert result["events"][-1]["error"]["message"] == (
        "模型回复未完整结束（content_filter）。请重试；已收到的片段不作为最终答复。")


@pytest.mark.parametrize("on", [False, True])
async def test_request_build_error(unified, monkeypatch, on):
    unified(on)

    def broken(self, request, run=None):
        raise ValueError("cannot build")

    monkeypatch.setattr(ResponsesAdapter, "build_request", broken)
    case = {"model": GPT, "messages": [{"role": "user", "content": "hi"}], "tools": False, "responses": []}
    if not on:
        with pytest.raises(ValueError, match="cannot build"):
            await _run_responses(case, monkeypatch)
        return
    result = await _run_responses(case, monkeypatch)
    assert result["events"] == [{"type": "error", "error": {"type": "ValueError", "message": "cannot build"}}]
    assert result["sent"] == []


def _unresolvable(_model):
    raise ValueError("no provider binding")


@pytest.mark.parametrize("on", [False, True])
async def test_facade_request_resolution_error(unified, monkeypatch, on):
    """The facade half: resolving the request (``agent.model.llm._model_request``) fails before any adapter runs."""
    unified(on)
    sent: list = []
    monkeypatch.setattr("agent.model.gateway.responses_client", lambda: _Client([], sent))
    monkeypatch.setattr(llm, "provider_kwargs", _unresolvable)
    wrapper = _Wrapper()

    async def run(channel):
        with use(_registry(wrapper)):
            return [event async for event in channel(GPT, ["s"], [{"role": "user", "content": "hi"}], {})]

    if not on:
        with pytest.raises(ValueError, match="no provider binding"):
            await run(llm._stream_responses_api)
    else:
        events = _events(await run(llm._stream_responses_api))
        assert events == [{"type": "error", "error": {"type": "ValueError", "message": "no provider binding"}}]
        # The event the Chat Completions channel gives for the same failure.
        assert _events(await run(llm._stream_litellm_direct)) == events
    assert sent == [] and wrapper.log == []


@pytest.mark.parametrize("on", [False, True])
async def test_stream_llm_settles_an_unresolvable_responses_request(unified, monkeypatch, on):
    """Through ``stream_llm``: on, the error event settles the meter and reaches the caller; off, it raises."""
    unified(on)
    from tests.support.model_routes import route_to_responses
    route_to_responses(monkeypatch)
    monkeypatch.setattr(llm, "provider_kwargs", _unresolvable)
    metered: list = []

    class Meter:
        finished = False

        async def finish(self, usage):
            self.finished = True
            metered.append(("finish", usage))
            return None

    class Metering:
        name = "test.meter"

        async def start(self, **kwargs):
            metered.append(("start", kwargs["kind"]))
            return Meter()

        def long_context_cutoff(self, _model_id):
            return None

    registry = _registry(_Wrapper())
    registry.set_model_meter(Metering())
    ctx = SimpleNamespace(session_id=None, user_id=None, message_id="m1", abort=None, workspace_id=None,
                          _native_tool_plan=None, _native_portable_tools=None, _native_portable_system=None,
                          _native_record_capability=None)

    async def run():
        with use(registry):
            return [event async for event in llm.stream_llm(
                SimpleNamespace(name="build"), ["s"], [{"role": "user", "content": "hi"}], {}, GPT, ctx)]

    if not on:
        with pytest.raises(ValueError, match="no provider binding"):
            await run()
    else:
        events = _events(await run())
        assert events == [{"type": "error", "error": {"type": "ValueError", "message": "no provider binding"}}]
    # Settled exactly once either way: by the error event (on) or by the facade's finally (off).
    assert metered == [("start", "chat"), ("finish", None)]


class _Observations:
    def __init__(self, monkeypatch):
        import agent.model.gateway as gateway
        self.finished: list = []
        record = self.finished
        real = gateway.Observation

        class Recording(real):
            def finish(self, outcome, error=None):
                record.append((outcome, type(error).__name__ if error else None))
                return super().finish(outcome, error)

        monkeypatch.setattr(gateway, "Observation", Recording)


@pytest.mark.parametrize("on", [False, True])
async def test_gateway_observation_wraps_the_request(unified, monkeypatch, on):
    unified(on)
    observations = _Observations(monkeypatch)
    await _run_responses(_fresh(RESPONSES_CASES["streamed_text"]), monkeypatch)
    await _run_responses(_fresh(RESPONSES_CASES["http_500"]), monkeypatch)
    assert observations.finished == ([("completed", None), ("failed", None)] if on else [])


class _Stalled(_Response):
    async def aiter_lines(self):
        yield "data: " + json.dumps(CREATED)
        await asyncio.sleep(5)
        yield "data: [DONE]"


async def test_gateway_observation_applies_the_idle_deadline(unified, monkeypatch):
    from agent.model.adapter import ChannelRun

    monkeypatch.setattr(ChannelRun, "progress_limits",
                        lambda self: SimpleNamespace(first_progress=0.2, idle=0.2))
    observations = _Observations(monkeypatch)
    sent: list = []
    monkeypatch.setattr("agent.model.gateway.responses_client", lambda: _Client([_Stalled(200)], sent))
    monkeypatch.setattr(llm, "provider_kwargs",
                        lambda _model: {"api_key": "k", "api_base": "https://gw.invalid/v1"})
    with use(_registry(_Wrapper())):
        events = [event async for event in llm._stream_responses_api(
            GPT, ["s"], [{"role": "user", "content": "hi"}], {})]
    assert _events(events)[-1]["error"]["type"] == "GatewayTimeout"
    assert observations.finished == [("failed", "GatewayTimeout")]


@pytest.mark.parametrize("event,progress", [
    ({"type": "response.created", "response": {"id": "resp_1"}}, False),
    ({"type": "response.in_progress", "response": {"id": "resp_1"}}, False),
    ({"type": "response.output_item.added", "item": {"type": "reasoning", "id": "rs_1"}}, False),
    ({"type": "response.output_item.added", "item": {"type": "message", "id": "msg_1"}}, False),
    ({"type": "response.content_part.added", "item_id": "msg_1"}, False),
    ({"type": "response.reasoning_summary_part.added", "item_id": "rs_1"}, False),
    ({"type": "response.output_item.done", "item": {"type": "reasoning", "id": "rs_1"}}, False),
    ({"type": "malformed_sse", "message": "{not json"}, False),
    ({"type": "response.output_text.delta", "delta": ""}, False),
    ({"type": "response.output_text.delta", "delta": "Hi"}, True),
    ({"type": "response.refusal.delta", "delta": "No"}, True),
    ({"type": "response.reasoning_summary_text.delta", "delta": "plan"}, True),
    ({"type": "response.reasoning_text.delta", "delta": "think"}, True),
    ({"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": "{"}, True),
    ({"type": "response.output_item.added", "item": {"type": "function_call", "name": "read"}}, True),
    (COMPLETED, True),
    ({"type": "response.incomplete", "response": {"id": "resp_1"}}, True),
])
def test_only_model_output_is_progress(event, progress):
    """Like the Chat rule: content, reasoning and tool-call deltas (and the end), not lifecycle events."""
    from agent.model.responses import _sse_progress

    assert _sse_progress(event) is progress


class _SilentReasoning(_Response):
    """A reasoning model: lifecycle events, then a silence longer than the idle deadline, then text."""

    async def aiter_lines(self):
        for event in (CREATED, {"type": "response.in_progress", "response": {"id": "resp_1"}},
                      {"type": "response.output_item.added", "item": {"type": "reasoning", "id": "rs_1"}}):
            yield "data: " + json.dumps(event)
        await asyncio.sleep(0.3)
        for event in ({"type": "response.output_text.delta", "delta": "Done"}, COMPLETED):
            yield "data: " + json.dumps(event)
        yield "data: [DONE]"


async def test_a_silent_reasoning_phase_keeps_the_first_progress_deadline(unified, monkeypatch):
    """output_item.added used to count as first progress and put the silence under the idle deadline."""
    from agent.model.adapter import ChannelRun

    monkeypatch.setattr(ChannelRun, "progress_limits",
                        lambda self: SimpleNamespace(first_progress=2.0, idle=0.1))
    observations = _Observations(monkeypatch)
    monkeypatch.setattr("agent.model.gateway.responses_client", lambda: _Client([_SilentReasoning(200)], []))
    monkeypatch.setattr(llm, "provider_kwargs",
                        lambda _model: {"api_key": "k", "api_base": "https://gw.invalid/v1"})
    with use(_registry(_Wrapper())):
        events = _events([event async for event in llm._stream_responses_api(
            GPT, ["s"], [{"role": "user", "content": "hi"}], {})])
    assert [e["text"] for e in events if e["type"] == "text_delta"] == ["Done"]
    assert events[-1]["type"] == "finish" and events[-1]["reason"] == "stop"
    assert observations.finished == [("completed", None)]


async def _run_native_stream(monkeypatch, lines_for):
    """One native Tool Search request whose SSE lines ``lines_for(native_plan)`` builds."""
    tools, native_plan, budget = _native()
    monkeypatch.setattr("agent.model.gateway.responses_client",
                        lambda: _Client([_Response(200, lines_for(native_plan))], []))
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: dict(PROVIDER))
    recorded: list = []

    async def record(status, reason=""):
        recorded.append([status, reason])

    with use(_registry(_Wrapper())):
        events = [event async for event in llm._stream_responses_api(
            GPT, ["native system"], [{"role": "user", "content": "go"}], {"bash": tools["bash"]},
            native_plan=native_plan, native_portable_tools=tools, native_portable_system=["portable system"],
            native_record_capability=record, native_discovery_state=budget, tool_choice="auto")]
    return _events(events), recorded


def _search_call(**fields):
    return {"id": "tsc_1", "type": "tool_search_call", "execution": "server", "status": "completed",
            "arguments": {"query": "read"}, **fields}


def _search_output(native_plan):
    deferred = next(dict(t) for t in native_plan.tools if t.get("name") == "read")
    return {"id": "tso_1", "type": "tool_search_output", "execution": "server", "status": "completed",
            "tools": [deferred]}


async def test_a_cut_reply_with_native_tool_search_finalizes_and_stays_supported(unified, monkeypatch):
    """The normalizer used to see no terminal event, raise, and record the route unsupported for good."""
    events, recorded = await _run_native_stream(monkeypatch, lambda _plan: _sse(
        CREATED, {"type": "response.output_text.delta", "delta": "Partial answer"}, _incomplete()))
    assert [e["text"] for e in events if e["type"] == "text_delta"] == ["Partial answer", TRUNCATED_REPLY_NOTE]
    assert events[-1]["type"] == "finish" and events[-1]["truncated"] is True
    assert recorded == [["supported", "request_completed"]]


async def test_a_search_in_the_incomplete_response_is_delivered_in_order(unified, monkeypatch):
    events, recorded = await _run_native_stream(monkeypatch, lambda plan: _sse(CREATED, _incomplete(output=[
        _search_call(), _search_output(plan),
        {"type": "message", "status": "incomplete", "content": [{"type": "output_text", "text": "Using read"}]},
    ])))
    assert [e["type"] for e in events if e["type"] != "usage"] == [
        "native_search_started", "native_search_result", "native_tool_revealed",
        "text_delta", "text_delta", "finish"]
    assert events[-1]["truncated"] is True
    assert recorded == [["supported", "request_completed"]]


async def test_a_search_call_the_limit_cut_never_ran(unified, monkeypatch):
    events, recorded = await _run_native_stream(monkeypatch, lambda _plan: _sse(
        CREATED, {"type": "response.output_text.delta", "delta": "Looking"},
        _incomplete(output=[_search_call(status="incomplete")])))
    assert not [e for e in events if e["type"].startswith("native_")]
    assert events[-1]["type"] == "finish" and events[-1]["truncated"] is True
    assert recorded == [["supported", "request_completed"]]


async def test_a_reply_cut_during_a_native_search_fails_without_marking_the_route(unified, monkeypatch):
    """Like cut tool arguments, it is not a usable answer; it is not the route's protocol failure either."""
    events, recorded = await _run_native_stream(monkeypatch, lambda _plan: _sse(
        CREATED, {"type": "response.output_text.delta", "delta": "Looking"},
        {"type": "response.output_item.done", "item": _search_call()}, _incomplete()))
    assert events[-1] == {"type": "error", "error": {
        "type": "RuntimeError", "message": "模型回复未完整结束（length）。请重试；已收到的片段不作为最终答复。"}}
    assert recorded == []
