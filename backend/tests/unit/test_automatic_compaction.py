"""Compaction follows the conversation model and never commits partial summaries."""
import asyncio
import json

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import select, update

from agent.context import compaction
from core.config import ModelConfig, PRODUCT_CHAT_MODEL
from db.base import get_db_session
from db.models.message import Message
from db.models.part import Part
from session.agent_event_log import load_canonical_model_surface
from session.session import get_messages
from tests.support.proxy_tokenizer import production_tokenizer  # noqa: F401
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_full_history import _seed
from tests.unit.test_long_history_context import long_chat, _send  # noqa: F401
from tests.unit.test_run_fencing_api import loop_harness  # noqa: F401

# These budgets are sized with the production tokenizer (tests/support/proxy_tokenizer.py).
pytestmark = pytest.mark.usefixtures("production_tokenizer")


def _window(monkeypatch, limit):
    """One context window for the compaction threshold and the output allowance it reserves.

    The product chat model declares a 1.05M window; a smaller one also caps
    its output allowance at half the window (agent.model.capabilities).
    """
    monkeypatch.setattr(compaction, "get_model_context_limit", limit)
    monkeypatch.setattr("agent.model.capabilities.get_model_context_limit", limit)


@pytest.mark.parametrize("trigger", ["automatic", "provider-overflow", "manual"])
async def test_compaction_and_continuation_use_the_fixed_model(
    state, long_chat, monkeypatch, trigger,
):
    from agent.agent import AgentDef
    from api import sessions as api
    from core.config import get_config
    from session.session import get_session
    from tests.unit.test_long_history_context import USER, _drain_tasks

    monkeypatch.setattr(long_chat.loop, "get_agent", lambda name: AgentDef(
        name=name, description="Regression agent", model="test/retired-agent-model",
    ))
    get_config().mcp_filter_model = "test/unrelated-helper"
    # Give the fixed model a different limit from the historical models.
    _window(monkeypatch, lambda model: 60000 if model == PRODUCT_CHAT_MODEL else 128000)
    ids = await _seed("s1", "u1", turns=5)
    if trigger == "automatic":
        # The old user turn exceeds 80% of the agent's window, but fits the
        # session model's window. No stored usage is needed to trigger it.
        async with get_db_session() as db:
            first_part = (await db.scalars(select(Part).where(Part.message_id == ids[0]))).one()
            first_part.data = {**first_part.data, "text": "Archived evidence:" + " segment" * 49_000}
    calls = []

    async def provider(**kwargs):
        calls.append(("model", kwargs["model_id"]))
        if trigger == "provider-overflow" and len(calls) == 1:
            yield {"type": "error", "error": "maximum context length exceeded"}
        else:
            yield {"type": "text_delta", "text": "Done."}
            yield {"type": "finish", "reason": "stop", "usage": {"input": 500, "output": 10}}

    async def summary(**kwargs):
        calls.append(("summary", kwargs["model_id"]))
        yield {"type": "text_delta", "text": "Earlier work summarized."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 500, "output": 10}}

    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.model.llm.stream_llm", summary)
    if trigger == "manual":
        tasks = BackgroundTasks()
        await api.summarize_session("s1", tasks, current_user=USER)
        await asyncio.wait_for(tasks(), timeout=20)
        await _drain_tasks(long_chat)
        expected = ["summary"]
    else:
        await _send(long_chat, "Continue the current task")
        expected = (["summary", "model"] if trigger == "automatic"
                    else ["model", "summary", "model"])
    assert calls == [(kind, PRODUCT_CHAT_MODEL) for kind in expected]
    assert (await get_session("s1", user_id="u1")).model != PRODUCT_CHAT_MODEL


@pytest.mark.parametrize(("previous_input", "fresh_input"), [
    (0, 127000), (12000, 127000), (127000, 127000), (127000, 1000),
])
async def test_automatic_compaction_uses_fresh_usage_and_does_not_repeat_after_success(
    state, long_chat, monkeypatch, previous_input, fresh_input,
):
    _window(monkeypatch, lambda _: 128000)
    ids = await _seed("s1", "u1", turns=5)
    async with get_db_session() as db:
        await db.execute(update(Message).where(Message.id == ids[-1]).values(
            tokens={"input": previous_input, "output": 1},
        ))
    calls = []

    async def summary(**kwargs):
        calls.append("summary")
        yield {"type": "text_delta", "text": "Earlier work summarized."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 500, "output": 10}}

    async def provider(**kwargs):
        calls.append("model")
        if len(calls) == 1:
            yield {"type": "tool_call", "tool": "read", "args": {}, "call_id": "grow-context"}
            yield {"type": "finish", "reason": "tool_calls", "usage": {"input": fresh_input, "output": 10}}
        else:
            yield {"type": "text_delta", "text": "Task completed."}
            yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 20}}

    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.model.llm.stream_llm", summary)
    await _send(long_chat, "Continue with the current request")
    # Legacy rows carry no request anchor. Only the new tool step's measured
    # usage can trigger a summary before the next model call.
    assert calls == (["model", "summary", "model"] if fresh_input == 127000 else ["model", "model"])
    surface = await load_canonical_model_surface("s1", user_id="u1")
    assert sum(bool(msg.summary and msg.finish == "stop") for msg in surface.messages) == (fresh_input == 127000)
    assert any(part.text == "Task completed." for part in surface.messages[-1].parts if part.type == "text")


@pytest.mark.parametrize("raised", [False, True], ids=["error-event", "exception"])
async def test_provider_overflow_compacts_and_resumes(state, long_chat, monkeypatch, raised):
    from agent.model.retry import ContextOverflowError

    await _seed("s1", "u1", turns=5)
    calls = []

    async def provider(**kwargs):
        calls.append("model")
        if len(calls) == 1:
            if raised:
                raise ContextOverflowError("maximum context length exceeded")
            yield {"type": "error", "error": "maximum context length exceeded"}
        else:
            yield {"type": "text_delta", "text": "Recovered and completed."}
            yield {"type": "finish", "reason": "stop", "usage": {"input": 1000, "output": 10}}

    async def summary(**kwargs):
        calls.append("summary")
        yield {"type": "text_delta", "text": "A compact summary of earlier work."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 500, "output": 10}}

    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.model.llm.stream_llm", summary)
    await _send(long_chat, "Continue the task")
    assert calls == ["model", "summary", "model"]


async def _failing_summary(calls):
    # What the provider adapter reports when a summary answers with a tool call.
    calls.append("summary")
    yield {"type": "error", "error": RuntimeError("Compaction response did not finish normally: tool_calls")}


# A 200k window with gpt-4o's 32k output allowance: the threshold is 160k, and
# a request fits the window up to 168k.
@pytest.mark.parametrize(("measured", "answered"), [(162000, True), (169000, False)],
                         ids=["within-the-window", "over-the-window"])
async def test_failed_pressure_compaction_continues_while_the_request_fits(
    state, long_chat, monkeypatch, measured, answered,
):
    """A summary that fails past the 80% threshold leaves the turn on its original context."""
    from agent.model import llm
    from agent.context.pressure import PRESSURE_FAILED_NOTE

    _window(monkeypatch, lambda _: 200000)
    # The product model declares 128k of output; this case sizes the window with 32k.
    monkeypatch.setattr(llm, "_get_max_output_tokens", lambda _model: 32_000)
    await _seed("s1", "u1", turns=5)
    calls, requests = [], []

    async def provider(**kwargs):
        calls.append("model")
        requests.append(kwargs["messages"])
        if len(requests) == 1:
            yield {"type": "tool_call", "tool": "read", "args": {}, "call_id": "grow-context"}
            yield {"type": "finish", "reason": "tool_calls", "usage": {"input": measured, "output": 10}}
        elif len(requests) == 2:
            # Still past the threshold: the run does not summarize again.
            yield {"type": "tool_call", "tool": "read", "args": {}, "call_id": "still-large"}
            yield {"type": "finish", "reason": "tool_calls", "usage": {"input": measured + 500, "output": 10}}
        else:
            yield {"type": "text_delta", "text": "Task completed."}
            yield {"type": "finish", "reason": "stop", "usage": {"input": measured + 1000, "output": 20}}

    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.model.llm.stream_llm", lambda **kwargs: _failing_summary(calls))
    await _send(long_chat, "Continue with the current request")
    surface = (await load_canonical_model_surface("s1", user_id="u1")).messages
    if not answered:
        # Over the window the request cannot go out: the turn ends as before.
        assert calls == ["model", "summary"]
        return
    assert calls == ["model", "summary", "model", "model"]
    # The model is told to go on, not left with the summary request as the newest input.
    after_failure = [message for message in requests[1] if message["role"] == "user"][-1]
    assert PRESSURE_FAILED_NOTE in json.dumps(after_failure["content"], ensure_ascii=False)
    assert any(part.text == "Task completed." for part in surface[-1].parts if part.type == "text")
    assert not any(message.summary and message.finish for message in surface)


async def test_failed_compaction_after_a_provider_overflow_ends_the_turn(state, long_chat, monkeypatch):
    await _seed("s1", "u1", turns=5)
    calls = []

    async def provider(**kwargs):
        calls.append("model")
        yield {"type": "error", "error": "maximum context length exceeded"}

    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    monkeypatch.setattr("agent.model.llm.stream_llm", lambda **kwargs: _failing_summary(calls))
    await _send(long_chat, "Continue the task")
    assert calls == ["model", "summary"]


# A 200k window with a 32k output allowance: the configured 80% is the threshold.
@pytest.mark.parametrize("tokens,auto,expected", [(159999, True, False), (160000, True, True),
                                                (199000, False, False)])
async def test_configured_auto_threshold_and_disable_switch(long_chat, tokens, auto, expected):
    from agent.context.budget import ContextBudget
    from agent.context.pressure import ContextPressure
    from core.config import get_config

    config = get_config().compaction
    config.auto = auto
    pressure = ContextPressure(config, session_id="s1", user_id="u1", run_fence=None, generation=1)
    sized = ContextBudget(input_tokens=tokens, output_tokens=32_000, context_limit=200_000,
                          threshold=config.input_threshold(200_000, 32_000),
                          estimated_input_tokens=tokens, estimator="test")
    assert pressure.wants_compaction(sized) is expected


async def test_chunks_use_the_conversation_model_and_its_budget(monkeypatch):
    from core.config import get_config

    config = get_config().model_copy(deep=True)
    config.mcp_filter_model = "test/small-summary"
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr(compaction, "get_model_context_limit", lambda model: (
        10000 if model == "test/small-summary" else 30000
    ))
    requests = []

    async def provider(**kwargs):
        requests.append(kwargs)
        yield {"type": "text_delta", "text": "A brief chunk summary."}
        yield {"type": "finish", "reason": "stop", "usage": {}}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    messages = [{"role": "user", "content": f"Message {n}: " + "x" * 12000} for n in range(10)]
    await compaction._chunked_summarize(messages, "test/large-main", 25700, "s", "u")
    assert len(requests) > 1
    for request in requests:
        assert request["model_id"] == "test/large-main"
        assert compaction._compaction_input_tokens(request["messages"]) <= 25700
    assert json.loads("".join(request["messages"][0]["content"] for request in requests)) == messages


def test_oversized_tool_message_is_split_without_losing_arguments_or_results():
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "type": "function",
            "function": {"name": "read", "arguments": json.dumps({"quoted": '"中文\\' * 1000})}}]},
        {"role": "tool", "tool_call_id": "c", "content": "Large tool result " * 1000},
    ]
    requests = compaction._chunk_requests(messages, 500)
    assert len(requests) > 1
    assert all(compaction._compaction_input_tokens(request) <= 500 for request in requests)
    assert all(message["role"] == "user" for request in requests for message in request)
    assert json.loads("".join(request[0]["content"] for request in requests)) == messages


async def test_all_chunks_and_final_summary_use_the_same_model(state, monkeypatch):
    from agent.context.budget import RequestPrefix
    from core.config import get_config

    config = get_config().model_copy(deep=True)
    config.mcp_filter_model = "test/unrelated-helper"
    monkeypatch.setattr("core.config.get_config", lambda: config)
    ids = await _seed("s1", "u1", turns=10, tool_output="Important source data " * 400)
    await compaction.create_compaction("s1", auto=False, user_id="u1", model_id="test/main")
    monkeypatch.setattr(compaction, "get_model_context_limit", lambda _model: 6000)
    calls = []
    prefix = RequestPrefix(system=["Summarize the supplied conversation."], cache_key="session-affinity")

    async def provider(**kwargs):
        calls.append((kwargs["billing_kind"], kwargs["model_id"]))
        assert kwargs["system"] == prefix.system and kwargs["cache_key"] == prefix.cache_key
        if kwargs["billing_kind"] == "compaction":
            merged = kwargs["messages"][0]["content"]
            assert "<platform_context>" in merged
        yield {"type": "text_delta", "text": "Earlier work used the <platform_context> marker."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 500, "output": 10}}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    await compaction.process_compaction(
        "s1", await get_messages("s1", user_id="u1"), "test/main", auto=False, user_id="u1", prefix=prefix,
    )
    assert len(calls) > 2
    assert calls[:-1] == [("compaction_chunk", "test/main")] * (len(calls) - 1)
    assert calls[-1] == ("compaction", "test/main")
    surface = await load_canonical_model_surface("s1", user_id="u1", repair_tail=False)
    assert ids[0] not in {message.id for message in surface.messages}
    assert any(message.summary and message.finish for message in surface.messages)
    assert set(ids) <= {message.id for message in await get_messages("s1", user_id="u1")}


@pytest.mark.parametrize("failure", ["error-event", "exception", "empty", "truncated", "interrupted"])
async def test_failed_chunk_never_replaces_original_history(state, monkeypatch, failure):
    ids = await _seed("s1", "u1", turns=10, tool_output="Important source data " * 400)
    await compaction.create_compaction("s1", auto=False, user_id="u1")
    monkeypatch.setattr(compaction, "get_model_context_limit", lambda _model: 6000)
    calls = []

    async def provider(**kwargs):
        calls.append(kwargs["billing_kind"])
        if kwargs["billing_kind"] == "compaction_chunk":
            if failure == "error-event":
                yield {"type": "error", "error": "Summary service unavailable"}
            elif failure == "exception":
                raise RuntimeError("Summary service unavailable")
            elif failure in {"truncated", "interrupted"}:
                yield {"type": "text_delta", "text": "Only a partial chunk summary"}
                if failure == "truncated":
                    yield {"type": "finish", "reason": "length", "usage": {}}
            else:
                yield {"type": "finish", "reason": "stop", "usage": {}}
        else:
            yield {"type": "text_delta", "text": "A plausible but incomplete final summary."}
            yield {"type": "finish", "reason": "stop", "usage": {}}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    assert await compaction.process_compaction(
        "s1", await get_messages("s1", user_id="u1"), "test/main", auto=False, user_id="u1",
    ) == "stop"
    # A chunk cut at the output limit is asked for once more, shorter.
    assert calls == ["compaction_chunk"] * (2 if failure == "truncated" else 1)
    surface = await load_canonical_model_surface("s1", user_id="u1", repair_tail=False)
    assert set(ids) <= {message.id for message in surface.messages}
    assert not any(message.summary and message.finish for message in surface.messages)


@pytest.mark.parametrize("failure", ["length", "no-finish", "whitespace"])
async def test_incomplete_final_summary_keeps_the_original_context(state, monkeypatch, failure):
    ids = await _seed("s1", "u1", turns=5)
    await compaction.create_compaction("s1", auto=False, user_id="u1")

    async def provider(**kwargs):
        yield {"type": "text_delta", "text": "   " if failure == "whitespace" else "Only a partial summary"}
        if failure != "no-finish":
            yield {"type": "finish", "reason": "length" if failure == "length" else "stop", "usage": {}}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    assert await compaction.process_compaction(
        "s1", await get_messages("s1", user_id="u1"), "openai/gpt-4o", auto=False, user_id="u1",
    ) == "stop"
    surface = await load_canonical_model_surface("s1", user_id="u1", repair_tail=False)
    assert set(ids) <= {message.id for message in surface.messages}
    summary_attempt = (await get_messages("s1", user_id="u1"))[-1]
    assert summary_attempt.error and not summary_attempt.finish


@pytest.mark.parametrize("phase", ["final", "chunk"])
async def test_stop_interrupts_a_silent_summary_and_preserves_history(state, monkeypatch, phase):
    ids = await _seed("s1", "u1", turns=5,
                      tool_output="Source facts " * 800 if phase == "chunk" else None)
    await compaction.create_compaction("s1", auto=True, user_id="u1")
    if phase == "chunk":
        monkeypatch.setattr(compaction, "get_model_context_limit", lambda _model: 6000)
    started, closed, abort = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def silent_provider(**kwargs):
        calls.append(kwargs["billing_kind"])
        started.set()
        try:
            await asyncio.Event().wait()  # No next token to wake an `async for`.
            yield {"type": "finish", "reason": "stop", "usage": {}}
        finally:
            closed.set()

    monkeypatch.setattr("agent.model.llm.stream_llm", silent_provider)
    task = asyncio.create_task(compaction.process_compaction(
        "s1", await get_messages("s1", user_id="u1"), "openai/gpt-4o",
        user_id="u1", abort=abort,
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        abort.set()
        assert await asyncio.wait_for(task, timeout=2) == "interrupted"
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert closed.is_set()
    assert calls == ["compaction_chunk" if phase == "chunk" else "compaction"]
    surface = await load_canonical_model_surface("s1", user_id="u1", repair_tail=False)
    assert set(ids) <= {message.id for message in surface.messages}
    attempt = (await get_messages("s1", user_id="u1"))[-1]
    assert attempt.finish == "aborted" and not attempt.summary and not attempt.error


async def test_abort_api_stops_compaction_and_next_input_can_run(state, long_chat, monkeypatch):
    from agent.model import llm
    from api import sessions as api
    from core.config import get_config
    from tests.unit.test_long_history_context import USER, _drain_tasks
    from session.session import get_session

    cfg = get_config()
    cfg.models = [ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=30000)]
    cfg.compaction.max_tokens = 1024
    # Stop during a summary is under test: pruning would first bring the
    # request under the threshold and no summary would start.
    cfg.compaction.prune = False
    monkeypatch.setattr(llm, "_get_max_output_tokens", lambda _model: 2048)
    # Real source size must still cross the threshold after the aborted
    # attempt, even though that attempt has no provider usage of its own.
    await _seed("s1", "u1", turns=5, tool_output="1 " * 2500)
    started, closed = asyncio.Event(), asyncio.Event()
    summaries = []

    async def summary(**kwargs):
        summaries.append(kwargs)
        if len(summaries) == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        yield {"type": "text_delta", "text": "Original facts preserved. Resume the newest task."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 500, "output": 20}}

    async def provider(**kwargs):
        yield {"type": "text_delta", "text": "Task resumed after the stop."}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 500, "output": 20}}

    monkeypatch.setattr("agent.model.llm.stream_llm", summary)
    monkeypatch.setattr(long_chat.processor, "stream_llm", provider)
    await api.send_message_async("s1", api.PromptBody(text="First task"), current_user=USER)
    await asyncio.wait_for(started.wait(), timeout=5)
    await asyncio.wait_for(api.abort_session("s1", current_user=USER), timeout=3)
    await _drain_tasks(long_chat)
    assert closed.is_set()
    assert (await get_session("s1", user_id="u1")).status == "idle"
    await _send(long_chat, "Resume with the latest task", asynchronous=True)
    assert len(summaries) == 2
    assert (await get_messages("s1", user_id="u1"))[-1].finish == "stop"


async def test_cancelling_the_summary_consumer_closes_the_provider(monkeypatch):
    started, closed = asyncio.Event(), asyncio.Event()

    async def provider(**_kwargs):
        try:
            started.set()
            await asyncio.Event().wait()
            yield {"type": "text_delta", "text": "Must not escape the cancelled turn"}
        finally:
            closed.set()

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)

    async def consume():
        async for _event in compaction._summary_stream(abort=asyncio.Event()):
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)
    assert closed.is_set()


def test_chunk_text_preserves_image_references_without_serializing_pixels():
    import base64
    from pathlib import Path
    from agent.context.budget import RequestPrefix, measure_request

    png = Path(__file__).parents[2] / "light/remake_assets/this-order/lettering/趁热吃.png"
    uri = "data:image/png;base64," + base64.b64encode(png.read_bytes()).decode()
    history = [{"role": ("user", "assistant")[i % 2],
                "content": f"message {i} " + "Record the agreed parameters and summarize pending tasks. " * 8}
               for i in range(180)]

    def split(source):
        return compaction._chunk_requests(source, 5000, measure=lambda request:
            measure_request("openai/gpt-4o", request, RequestPrefix(), max_output_tokens=1000).input_tokens)

    original = len(split(history))
    history[-2].update(content="Keep the original red logo.",
                       _images=[uri, {"asset_id": "asset-logo", "key": "private/object/key", "mime": "image/png"}])
    history[-1]["content"] = [{"type": "text", "text": "Second view"}, {"type": "image_url", "image_url": {"url": uri}}]
    requests = split(history)
    assert len(requests) <= original + 1
    source = "".join(request[0]["content"] for request in requests)
    assert "asset-logo" in source and "original red logo" in source and "Second view" in source
    assert "base64" not in source and "private/object/key" not in source
    assert history[-2]["_images"][0] == uri


@pytest.mark.parametrize("outcome", ["complete", "provider-error", "cancel", "nonconverging", "limit"])
async def test_summary_reduces_adjacent_parts_until_the_final_request_fits(state, monkeypatch, outcome):
    import re
    from agent.context.budget import RequestPrefix, measure_request
    from core.config import get_config

    ids = await _seed("s1", "u1", turns=5, tool_output="stable source")
    await compaction.create_compaction("s1", auto=False, user_id="u1")
    monkeypatch.setattr(compaction, "get_model_context_limit", lambda _: 6000)
    prefix = RequestPrefix(system=["Keep evidence in order."])
    if outcome == "limit":
        monkeypatch.setattr(get_config().compaction, "max_requests", 3)
    abort = asyncio.Event()
    chunks = merges = 0
    finals = []
    usage = {"input": 50, "output": 530, "total": 580}

    async def build_messages(_):
        return [{"role": "user", "content": "Historical project notes for compaction. " * 250}
                for _ in range(60)]

    async def provider(**kwargs):
        nonlocal chunks, merges
        messages = kwargs["messages"]
        assert measure_request("test/main", messages, prefix, max_output_tokens=kwargs["max_output_tokens"]).input_tokens <= 4500
        if messages[0]["content"].startswith("Here are summaries"):
            markers = re.findall(r"source-\d+", messages[0]["content"])
            if kwargs["billing_kind"] == "compaction":
                finals.append(markers)
                reply = "Finished. " + " ".join(markers)
            else:
                merges += 1
                if outcome == "cancel":
                    abort.set()
                    await asyncio.Event().wait()
                if outcome == "provider-error":
                    yield {"type": "error", "error": "provider unavailable", "usage": usage}
                    return
                reply = " ".join(markers) + " checkpoint notes" * 260
        else:
            chunks += 1
            length = 3100 if outcome == "nonconverging" else 260
            reply = f"source-{chunks} " + "checkpoint notes " * length
        yield {"type": "text_delta", "text": reply}
        yield {"type": "finish", "reason": "stop", "usage": usage}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    await asyncio.wait_for(compaction.process_compaction(
        "s1", await get_messages("s1", user_id="u1"), "test/main", auto=False, user_id="u1",
        prefix=prefix, build_messages=build_messages, abort=abort), timeout=20)
    attempt = next(m for m in await get_messages("s1", user_id="u1") if m.agent == "compaction" and m.role == "assistant")
    surface = await load_canonical_model_surface("s1", user_id="u1", repair_tail=False)
    if outcome == "limit":
        assert (chunks, merges, finals) == (0, 0, []) and "request limit" in attempt.error["message"]
    elif outcome == "cancel":
        assert merges == 1 and not finals and attempt.finish == "aborted"
        assert attempt.tokens.total == chunks * 580
    elif outcome == "nonconverging":
        assert chunks > 1 and merges == 0 and not finals and "cannot be combined" in attempt.error["message"]
        assert attempt.tokens.total == chunks * 580
    else:
        assert 0 < merges < chunks and attempt.tokens.total == (chunks + merges + len(finals)) * 580
    if outcome == "complete":
        assert finals == [[f"source-{n}" for n in range(1, chunks + 1)]]
        assert attempt.finish == "stop" and any(m.id == attempt.id for m in surface.messages)
    else:
        assert not finals and set(ids) <= {m.id for m in surface.messages}
        assert not any(m.summary and m.finish == "stop" for m in surface.messages)


@pytest.mark.parametrize("oversized", [False, True], ids=["visual-request", "reference-only-chunks"])
async def test_summary_fetches_images_only_for_a_direct_visual_request(state, monkeypatch, oversized):
    from unittest.mock import AsyncMock
    from agent.context import image_window

    await _seed("s1", "u1", turns=5)
    await compaction.create_compaction("s1", auto=False, user_id="u1")
    monkeypatch.setattr(compaction, "get_model_context_limit", lambda _: 20000)
    uri = "data:image/png;base64,YQ=="
    attached = "data:image/png;base64,Yg=="
    ref = {"asset_id": "asset-one", "mime": "image/png", "key": "private/source"}

    async def build_messages(_):
        return [{"role": "user", "content": "Read the description. " * (8000 if oversized else 5),
                 "_images": [ref, attached]}]

    monkeypatch.setattr(image_window, "_IMAGE_CACHE", {"asset-one": uri})
    resolver = AsyncMock(wraps=image_window.resolve_images)
    monkeypatch.setattr("agent.context.image_window.resolve_images", resolver)
    requests = []

    async def provider(**kwargs):
        requests.append(kwargs["messages"])
        yield {"type": "text_delta", "text": "A concise summary."}
        yield {"type": "finish", "reason": "stop", "usage": {}}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    await compaction.process_compaction("s1", await get_messages("s1", user_id="u1"), "test/main",
                                        auto=False, user_id="u1", build_messages=build_messages)
    assert requests
    if oversized:
        assert resolver.await_count == 0 and len(requests) > 1
        data = "".join(request[0]["content"] for request in requests)
        assert "asset-one" in data and "private/source" not in data
    else:
        assert resolver.await_count == 1 and requests[0][0]["_images"] == [uri, attached]
        assert uri not in requests[0][0]["content"]
