"""A provider stream that breaks off part-way is replayed, not surfaced."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent import processor as P
from agent.context import pressure as context_pressure
from agent.model.provider_retry import run_provider_attempts
from agent.model.retry import PROVIDER_RETRY_POLICY, RetryPolicy
from tool.tool import ToolResult


INTERRUPTED = (
    "litellm.ServiceUnavailableError: litellm.MidStreamFallbackError: "
    "litellm.APIConnectionError: APIConnectionError: OpenAIException - "
    "Internal server error. Please retry your request."
)


class _Info:
    id = "msg_replay"
    error = None


class _Ctx:
    message_id = ""
    part_id = ""


class _NotAborted:
    @staticmethod
    def is_set():
        return False

    @staticmethod
    async def wait():
        await asyncio.Event().wait()


class _Hooks:
    async def wrap_execute(self, tool_name, execute_fn, args, ctx, part_id=""):
        return await execute_fn(args, ctx)


def _error():
    return {"type": "error", "error": RuntimeError(INTERRUPTED)}


async def _run_step(monkeypatch, attempts, *, saved, executed=None, attempts_allowed=5):
    """Run one step against a provider that answers with ``attempts`` in turn.

    ``attempts`` lists the events of each ``stream_llm`` call; None keeps the
    real ``stream_llm`` and adapter (see ``_scripted_completions``).
    """
    calls = []

    def stream_llm(**_kwargs):
        events = attempts[min(len(calls), len(attempts) - 1)]
        calls.append(events)

        async def generate():
            for event in events:
                yield event

        return generate()

    async def capture(part, *_args, **_kwargs):
        saved.append(part.model_copy(deep=True))

    async def execute(args, _ctx):
        if executed is not None:
            executed.append(args)
        return ToolResult(title="ok", output="done")

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(P, "update_message_info", noop)
    monkeypatch.setattr(P, "update_session", noop)
    monkeypatch.setattr(context_pressure, "create_compaction", noop)
    monkeypatch.setattr(P.bus, "publish", lambda *_args, **_kwargs: None)
    async def save_final(parts, **kwargs):
        for part in parts:
            await P.save_part(part, **kwargs)

    monkeypatch.setattr("session.session.save_parts", save_final)
    monkeypatch.setattr(P, "save_part", capture)
    if attempts is not None:
        monkeypatch.setattr(P, "stream_llm", stream_llm)
    # The real adapter builds provider tool definitions, which the stub cannot
    # describe; the adapter tests only need text.
    tool = SimpleNamespace(execute=execute)
    tools = {"read": tool} if attempts is not None else {}
    info = _Info()
    parts = P.StreamAttemptParts()
    async def attempt():
        return await P.process_step(
            session_id="s1",
            user_id="u1",
            session=None,
            agent_def=SimpleNamespace(name="build"),
            system=[],
            llm_messages=[],
            tools=tools,
            model_id="gateway/model-a",
            ctx=_Ctx(),
            hooks=_Hooks(),
            assistant_info=info,
            sandbox=None,
            abort=_NotAborted(),
            doom_loop_history=[],
            attempt_parts=parts,
            execution_lookup={f"canonical:{name}": t for name, t in tools.items()},
            step_executable_ids=frozenset(f"canonical:{name}" for name in tools),
            provider_to_canonical={name: f"canonical:{name}" for name in tools},
            provider_binding_digest="b" * 64,
            provider_dialect="litellm",
        )
    policy = RetryPolicy(attempts=attempts_allowed, initial_delay=0)
    result, _ = await run_provider_attempts(attempt, noop, policy=policy)
    await parts.close_pending(user_id="u1", run_fence=None)
    return result, calls, info


def _texts(saved):
    return [part.text for part in saved if part.type == "text"]


@pytest.mark.asyncio
async def test_interrupted_text_is_withdrawn_and_replayed(monkeypatch):
    saved = []
    result, calls, info = await _run_step(monkeypatch, [
        [{"type": "text_delta", "text": "half an ans"}, _error()],
        [{"type": "text_delta", "text": "the whole answer"},
         {"type": "finish", "reason": "stop", "usage": {"output": 4}}],
    ], saved=saved)

    assert len(calls) == 2
    assert result.outcome is P.StepOutcome.CONTINUE
    assert result.finish_reason == "stop"
    assert result.text == "the whole answer"
    assert info.error is None
    # One text part throughout: shown, emptied, then finished.
    assert len({part.id for part in saved if part.type == "text"}) == 1
    assert _texts(saved)[-2:] == ["", "the whole answer"]
    assert _texts(saved)[0] == "half an ans"


@pytest.mark.asyncio
async def test_replayed_tool_call_reuses_the_card_and_runs_once(monkeypatch):
    saved, executed = [], []
    call = {"type": "tool_call", "tool": "read", "wire_tool": "read",
            "args": {"path": "a"}, "call_id": "call_2"}
    result, calls, _info = await _run_step(monkeypatch, [
        [{"type": "tool_call_start", "index": 0, "tool": "read", "call_id": "call_1"},
         {"type": "tool_call_args_delta", "index": 0, "delta": '{"pa'}, _error()],
        [{"type": "tool_call_start", "index": 0, "tool": "read", "call_id": "call_2"},
         call, {"type": "finish", "reason": "tool_calls", "usage": {}}],
    ], saved=saved, executed=executed)

    assert len(calls) == 2
    assert result.outcome is P.StepOutcome.CONTINUE
    assert executed == [{"path": "a"}]
    tool_parts = [part for part in saved if part.type == "tool"]
    assert len({part.id for part in tool_parts}) == 1
    assert [part.status.value for part in tool_parts] == [
        "pending", "pending", "running", "completed",
    ]


@pytest.mark.asyncio
async def test_card_the_replay_does_not_reuse_is_closed_as_not_started(monkeypatch):
    saved, executed = [], []
    result, _calls, _info = await _run_step(monkeypatch, [
        [{"type": "tool_call_start", "index": 0, "tool": "read", "call_id": "call_1"}, _error()],
        [{"type": "text_delta", "text": "no tool after all"},
         {"type": "finish", "reason": "stop", "usage": {"output": 3}}],
    ], saved=saved, executed=executed)

    assert result.finish_reason == "stop"
    assert executed == []
    tool_parts = [part for part in saved if part.type == "tool"]
    assert [part.status.value for part in tool_parts] == ["pending", "error"]
    assert tool_parts[-1].tool == "read"
    assert tool_parts[-1].metadata["recovery_code"] == "tool_not_started"


@pytest.mark.asyncio
async def test_replays_are_bounded_and_the_user_sees_a_plain_message(monkeypatch):
    saved = []
    result, calls, info = await _run_step(monkeypatch, [
        [{"type": "text_delta", "text": "half"}, _error()],
    ], saved=saved)

    assert len(calls) == PROVIDER_RETRY_POLICY.stream_replays + 1
    assert result.outcome is P.StepOutcome.ERROR
    assert result.error == P.STREAM_INTERRUPTED_MESSAGE
    assert "litellm" not in result.error


@pytest.mark.asyncio
async def test_failure_before_any_output_still_uses_the_loop_retry_budget(monkeypatch):
    saved = []
    result, calls, _info = await _run_step(monkeypatch, [[_error()]], saved=saved, attempts_allowed=0)

    assert len(calls) == 1
    assert result.outcome is P.StepOutcome.RETRY


@pytest.mark.asyncio
async def test_non_transient_failure_is_not_replayed(monkeypatch):
    saved = []
    result, calls, _info = await _run_step(monkeypatch, [
        [{"type": "text_delta", "text": "half"},
         {"type": "error", "error": RuntimeError("模型回复未完整结束（length）。")}],
    ], saved=saved)

    assert len(calls) == 1
    assert result.outcome is P.StepOutcome.ERROR
    assert result.error == "模型回复未完整结束（length）。"


@pytest.mark.parametrize("kind", ["native_search_started", "native_search_result", "native_tool_revealed", "finish"])
async def test_committed_provider_events_never_reopen_a_stream(monkeypatch, kind):
    async def observed(*args):
        pass

    monkeypatch.setattr(P, "_on_native_search", observed)
    monkeypatch.setattr(P, "_on_native_tool_revealed", observed)
    result, sends, _ = await _run_step(monkeypatch, [[{"type": kind}, _error()]], saved=[])
    assert result.outcome is P.StepOutcome.ERROR
    assert len(sends) == 1


# -- Through the real stream_llm and Chat Completions adapter ------------------

def _chunk(content=None, finish=None):
    """One streamed LiteLLM delta; ``finish`` is the provider's terminal marker."""
    return SimpleNamespace(usage=None, choices=[SimpleNamespace(index=0, finish_reason=finish,
        delta=SimpleNamespace(content=content, reasoning_content=None, tool_calls=None))])


CLEAN_END_WITHOUT_FINISH = [_chunk("half an ans")]
COMPLETE = [_chunk("the whole answer"), _chunk(finish="stop")]


def _scripted_completions(monkeypatch, replies):
    """LiteLLM answers each request with the next reply's chunks, then ends its stream cleanly."""
    import litellm
    from unittest.mock import AsyncMock
    from agent.model import llm
    sent = []

    async def acompletion(**kwargs):
        reply = replies[min(len(sent), len(replies) - 1)]
        sent.append(kwargs)

        async def stream():
            for chunk in reply:
                yield chunk
        return stream()

    for setting in ("modify_params", "drop_params", "reasoning_auto_summary"):
        monkeypatch.setattr(litellm, setting, getattr(litellm, setting))
    monkeypatch.setattr(litellm, "acompletion", acompletion)
    monkeypatch.setattr(llm, "_admit", AsyncMock())
    monkeypatch.setattr(llm, "_start_meter", AsyncMock(return_value=None))
    monkeypatch.setattr(llm, "_needs_responses_api", lambda _model: False)
    monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {})
    return sent


async def test_stream_ending_cleanly_without_finish_marker_is_replayed(monkeypatch):
    """A gateway closing the SSE stream after partial text (idle timeout, rolling restart)."""
    saved = []
    sent = _scripted_completions(monkeypatch, [CLEAN_END_WITHOUT_FINISH, COMPLETE])
    result, _calls, info = await _run_step(monkeypatch, None, saved=saved)

    assert len(sent) == 2
    assert result.outcome is P.StepOutcome.CONTINUE
    assert result.text == "the whole answer"
    assert info.error is None
    assert _texts(saved)[-2:] == ["", "the whole answer"]


async def test_stream_ending_without_finish_marker_is_replayed_only_up_to_the_limit(monkeypatch):
    sent = _scripted_completions(monkeypatch, [CLEAN_END_WITHOUT_FINISH])
    result, _calls, _info = await _run_step(monkeypatch, None, saved=[])

    assert len(sent) == PROVIDER_RETRY_POLICY.stream_replays + 1
    assert result.outcome is P.StepOutcome.ERROR
    assert result.error == P.STREAM_INTERRUPTED_MESSAGE


async def test_unusable_finish_reason_still_fails_fast(monkeypatch):
    sent = _scripted_completions(monkeypatch, [[_chunk("half"), _chunk(finish="content_filter")]])
    result, _calls, _info = await _run_step(monkeypatch, None, saved=[])

    assert len(sent) == 1
    assert result.outcome is P.StepOutcome.ERROR
    assert result.error.startswith("模型回复未完整结束（content_filter）")
