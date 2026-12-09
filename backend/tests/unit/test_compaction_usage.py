"""Every summary call a compaction makes is recorded, a cut one included.

A summary cut at its output limit is asked for once more (test_compaction_output_limit).
Both calls are metered and charged, so both belong in the summary message's
tokens, the Session totals and a cron run's totals, and so does every chunk of
a chunked summary.
"""
from decimal import Decimal

import pytest

from agent.context import compaction
from agent.model.llm import OutputLimitReached
from session.session import get_messages, get_session
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_full_history import _seed

CUT = {"input": 9000, "output": 2048, "total": 11048, "cache": 80, "cache_read": 80, "cache_write": 0}
RETRY = {"input": 9100, "output": 300, "total": 9400, "cache": 0, "cache_read": 0, "cache_write": 0}


def _meter(prices: list[str], charged: list):
    class Meter:
        finished = False

        async def finish(self, usage):
            self.finished = True
            charged.append(usage)
            return Decimal(prices[len(charged) - 1])

    async def start(**kwargs):
        return Meter()
    return start


async def test_the_cut_attempt_and_the_retry_are_both_recorded(state, monkeypatch):
    """Through the real stream_llm: the cut arrives as an error event after its usage."""
    from agent.model import llm
    from cron.executor import _collect_token_usage

    await _seed("s1", "u1", turns=5)
    await compaction.create_compaction("s1", auto=False, user_id="u1")
    before = (await get_session("s1", user_id="u1")).token_usage
    before = (before.input, before.output, before.total) if before else (0, 0, 0)
    charged = []
    monkeypatch.setattr(llm, "start_model_meter", _meter(["1.50", "0.25"], charged))
    requests = []

    async def provider(model_id, system, messages, tools, **kwargs):
        requests.append(messages)
        if len(requests) == 1:
            yield {"type": "text_delta", "text": "## Goal\nA very long summary that never"}
            yield {"type": "usage", "usage": CUT}
            yield {"type": "error", "error": OutputLimitReached("Compaction response did not finish normally: length")}
        else:
            yield {"type": "text_delta", "text": "## Goal\nShort summary."}
            yield {"type": "usage", "usage": RETRY}
            yield {"type": "finish", "reason": "stop", "usage": RETRY}

    monkeypatch.setattr(llm, "_stream_litellm_direct", provider)
    assert await compaction.process_compaction(
        "s1", await get_messages("s1", user_id="u1"), "openai/gpt-4o", auto=False, user_id="u1",
    ) == "stop"

    assert charged == [CUT, RETRY]
    summary = next(m for m in reversed(await get_messages("s1", user_id="u1")) if m.summary and m.finish)
    assert (summary.tokens.input, summary.tokens.output, summary.tokens.total) == (18100, 2348, 20448)
    assert (summary.tokens.cache, summary.tokens.cache_read, summary.tokens.cache_write) == (80, 80, 0)
    assert summary.tokens.cost == 1.75 and summary.tokens.credits == "1.75"
    usage = (await get_session("s1", user_id="u1")).token_usage
    assert (usage.input - before[0], usage.output - before[1], usage.total - before[2]) == (18100, 2348, 20448)
    totals = await _collect_token_usage("s1", "u1")
    assert (totals["input_tokens"] - before[0], totals["output_tokens"] - before[1]) == (18100, 2348)


async def test_an_error_event_carries_the_usage_it_was_charged_for(monkeypatch):
    from agent.model import llm
    from tool.framework.tool import ToolContext

    async def admitted(ctx):
        return None

    async def provider(*args, **kwargs):
        yield {"type": "usage", "usage": CUT}
        yield {"type": "error", "error": OutputLimitReached("cut")}

    monkeypatch.setattr(llm, "_admit", admitted)
    monkeypatch.setattr(llm, "_stream_litellm_direct", provider)

    async def stream():
        return [event async for event in llm.stream_llm(
            None, [], [{"role": "user", "content": "summarize"}], {}, "openai/gpt-4o",
            ToolContext(session_id="s", user_id="u"), billing_kind="compaction")]

    charged = []
    monkeypatch.setattr(llm, "start_model_meter", _meter(["1.50"], charged))
    metered = await stream()
    assert charged == [CUT]
    assert metered[-1]["type"] == "error" and metered[-1]["usage"] == {**CUT, "cost": 1.5, "credits": "1.50"}

    async def unmetered(**kwargs):
        return None
    monkeypatch.setattr(llm, "start_model_meter", unmetered)
    assert (await stream())[-1]["usage"] == CUT


@pytest.mark.parametrize("kind", ["finish", "error"])
async def test_a_cut_chunk_and_its_retry_are_both_reported(monkeypatch, kind):
    calls = []

    async def provider(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            yield {"type": "text_delta", "text": "partial"}
            if kind == "finish":
                yield {"type": "finish", "reason": "length", "usage": CUT}
            else:
                yield {"type": "error", "error": OutputLimitReached("cut"), "usage": CUT}
        else:
            yield {"type": "text_delta", "text": "A brief chunk summary."}
            yield {"type": "finish", "reason": "stop", "usage": RETRY}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    monkeypatch.setattr(compaction, "get_model_context_limit", lambda _model: 1_000_000)
    spent = []
    summaries = await compaction._chunked_summarize(
        [{"role": "user", "content": "short history"}], "test/main", 900_000, "s", "u", usage=spent,
    )
    assert summaries == ["## Part 1/1\nA brief chunk summary."]
    assert spent == [CUT, RETRY]


@pytest.mark.parametrize("budget_session", ["s1", "another-session"])
async def test_a_chunked_summary_records_every_chunk_call(state, monkeypatch, budget_session):
    from agent.extensions import current_turn_budget

    admissions = []

    class SummaryBudget:
        session_id = budget_session

        async def admit(self, kind, identity):
            assert kind == "request" and identity not in admissions
            admissions.append(identity)

    await _seed("s1", "u1", turns=10, tool_output="Important source data " * 400)
    await compaction.create_compaction("s1", auto=False, user_id="u1", model_id="test/main")
    monkeypatch.setattr(compaction, "get_model_context_limit", lambda _model: 6000)
    calls = []

    async def provider(**kwargs):
        calls.append(kwargs["billing_kind"])
        assert len(admissions) == (len(calls) if budget_session == "s1" else 0)
        yield {"type": "text_delta", "text": "Earlier work summarized."}
        yield {"type": "finish", "reason": "stop",
               "usage": {"input": 500, "output": 10, "total": 510, "cost": 0.5, "credits": "0.50"}}

    monkeypatch.setattr("agent.model.llm.stream_llm", provider)
    token = current_turn_budget.set(SummaryBudget())
    try:
        await compaction.process_compaction(
            "s1", await get_messages("s1", user_id="u1"), "test/main", auto=False, user_id="u1",
        )
    finally:
        current_turn_budget.reset(token)
    assert len(calls) > 2 and calls[-1] == "compaction"
    summary = next(m for m in reversed(await get_messages("s1", user_id="u1")) if m.summary and m.finish)
    n = len(calls)
    assert (summary.tokens.input, summary.tokens.output, summary.tokens.total) == (500 * n, 10 * n, 510 * n)
    assert summary.tokens.credits == str(Decimal("0.50") * n)


def test_usage_of_several_calls_adds_counts_cost_and_exact_credits():
    first = {"input": 10, "output": 2, "total": 12, "cache": 4, "cache_read": 4, "cost": 0.1, "credits": "0.10"}
    second = {"input": 5, "output": 1, "total": 6, "cache": 0, "cache_read": 0, "cost": 0.2, "credits": "0.20"}
    combined = compaction._combined_usage(first, {}, second)
    assert combined == {"input": 15, "output": 3, "total": 18, "cache": 4, "cache_read": 4,
                        "cost": pytest.approx(0.3), "credits": "0.30"}
    assert compaction._combined_usage({}, second) == second
    partial = compaction._combined_usage({**first, "cache_read_explicit": 3},
        {"input": 5, "cache_write": 2, "cache_write_1h": 2, "cache": 2})
    assert partial["cache"] == 6 and "cache_read" not in partial and "cache_write" not in partial
    assert "cache_read_explicit" not in partial and "cache_write_1h" not in partial
    assert compaction._combined_usage({"input": 1, "credits": None}, {"input": 2})["credits"] is None
    assert compaction._combined_usage({"input": 1, "credits": "0.5"}, {"input": 2, "credits": None})["credits"] == "0.5"


@pytest.mark.parametrize("end", ["deadline", "stop", "lease-lost", "deadline-receipt"])
async def test_interrupted_summary_records_one_receipt_while_owned(state, monkeypatch, end):
    import asyncio
    from agent.model import llm
    from agent.run_fence import LeaseLostError
    from agent.model.stream_deadline import ModelResponseDeadline

    await _seed("s1", "u1", turns=5)
    await compaction.create_compaction("s1", auto=False, user_id="u1")
    abort = asyncio.Event()
    charged = []
    monkeypatch.setattr(llm, "start_model_meter", _meter(["0.50"], charged))

    async def provider(*args, **kwargs):
        yield {"type": "text_delta", "text": "Partial summary"}
        yield {"type": "usage", "usage": RETRY}
        if end == "stop":
            abort.set()
            await asyncio.Event().wait()
        if end == "lease-lost":
            raise LeaseLostError("another worker owns the run")
        raise ModelResponseDeadline("idle")

    monkeypatch.setattr(llm, "_stream_litellm_direct", provider)
    if end == "deadline-receipt":
        async def deadline_with_receipt(**kwargs):
            yield {"type": "text_delta", "text": "Partial summary"}
            deadline = ModelResponseDeadline("idle")
            deadline.usage = {**RETRY, "cost": 0.5, "credits": "0.50"}
            raise deadline
        monkeypatch.setattr(llm, "stream_llm", deadline_with_receipt)

    request = compaction.process_compaction("s1", await get_messages("s1", user_id="u1"), "openai/gpt-4o",
                                            auto=False, user_id="u1", abort=abort)
    if end == "lease-lost":
        with pytest.raises(LeaseLostError):
            await request
    else:
        await asyncio.wait_for(request, timeout=5)
    assert charged == ([] if end == "deadline-receipt" else [RETRY])
    attempt = next(m for m in await get_messages("s1", user_id="u1") if m.agent == "compaction" and m.role == "assistant")
    if end == "lease-lost":
        # Settlement can finish but the previous owner cannot update the summary.
        assert not attempt.finish and not attempt.error and not (attempt.tokens and attempt.tokens.total)
    else:
        assert (attempt.tokens.input, attempt.tokens.output, attempt.tokens.total) == (9100, 300, 9400)
        assert attempt.tokens.credits == "0.50"
        assert attempt.finish == ("aborted" if end == "stop" else None)
