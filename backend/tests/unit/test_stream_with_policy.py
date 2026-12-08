"""Model calls outside a persisted step retry transient failures under the same policy."""
from __future__ import annotations

from contextlib import aclosing

import pytest

from agent.model.adapter import TRANSPORT_INTERRUPTED
from agent.model.provider_retry import stream_with_policy
from agent.model.retry import RetryPolicy
from agent.model.stream_deadline import ModelResponseDeadline

NO_WAIT = RetryPolicy(initial_delay=0, presend_delay=(0, 0))


def _attempts(*scripts):
    """``open_stream`` for ``stream_with_policy``; attempt ``n`` yields ``scripts[n]``."""
    opened = []

    def open_stream():
        events = scripts[min(len(opened), len(scripts) - 1)]
        opened.append(events)

        async def stream():
            for event in events:
                yield event
        return stream()
    return open_stream, opened


def _text(value):
    return {"type": "text_delta", "text": value}


def _failed(error):
    return {"type": "error", "error": error}


FINISH = {"type": "finish", "reason": "stop", "usage": {}}


async def _read(open_stream, policy=NO_WAIT):
    async with aclosing(stream_with_policy(open_stream, policy=policy)) as stream:
        return [event async for event in stream]


async def test_interrupted_reply_is_replayed_and_the_withdrawn_part_never_reaches_the_caller():
    open_stream, opened = _attempts(
        [_text("half an ans"), _failed(RuntimeError(TRANSPORT_INTERRUPTED))],
        [_text("the whole answer"), FINISH],
    )
    assert await _read(open_stream) == [_text("the whole answer"), FINISH]
    assert len(opened) == 2


async def test_failure_before_output_is_retried_within_the_attempt_budget():
    unavailable = RuntimeError("503 Service Unavailable")
    open_stream, opened = _attempts([_failed(unavailable)])
    events = await _read(open_stream, RetryPolicy(attempts=2, initial_delay=0))
    assert events == [_failed(unavailable)]
    assert len(opened) == 3


async def test_replays_after_output_stop_at_the_replay_limit():
    cut = [_text("half"), _failed(RuntimeError(TRANSPORT_INTERRUPTED))]
    open_stream, opened = _attempts(cut)
    assert await _read(open_stream) == cut
    assert len(opened) == NO_WAIT.stream_replays + 1


@pytest.mark.parametrize("failure", [
    [_failed(RuntimeError("模型回复未完整结束（content_filter）。请重试"))],
    [_failed(ModelResponseDeadline("first_progress"))],
    [_failed(Exception("invalid api key"))],
    [{"type": "native_search_started"}, _failed(RuntimeError(TRANSPORT_INTERRUPTED))],
])
async def test_failures_the_policy_does_not_retry_reach_the_caller_once(failure):
    open_stream, opened = _attempts(failure)
    assert await _read(open_stream) == failure
    assert len(opened) == 1


async def test_retries_stop_when_the_window_is_spent():
    open_stream, opened = _attempts([_failed(RuntimeError("503 Service Unavailable"))])
    await _read(open_stream, RetryPolicy(initial_delay=5, jitter=0, window_seconds=4))
    assert len(opened) == 1


async def test_the_cron_summary_survives_a_stream_cut_short(monkeypatch):
    from cron import executor
    from tests.unit.test_durable_questions import state  # noqa: F401

    open_stream, opened = _attempts(
        [_text("Half a sum"), _failed(RuntimeError(TRANSPORT_INTERRUPTED))],
        [_text("Summary."), FINISH],
    )

    async def get_session(*_args, **_kwargs):
        return None

    monkeypatch.setattr("agent.model.llm.stream_llm", lambda **_kwargs: open_stream())
    monkeypatch.setattr("session.session.get_session", get_session)
    monkeypatch.setitem(stream_with_policy.__kwdefaults__, "policy", NO_WAIT)
    summary = await executor._generate_summary([], {"session_id": "s1", "user_id": "u1"})
    assert summary == "Summary."
    assert len(opened) == 2
