"""Provider retries stay inside one durable Assistant step."""

import asyncio
from types import SimpleNamespace

import pytest

from agent import run_boundaries
from agent.model import provider_retry
from agent.loop import (
    _acknowledge_dispatched_todo_notices,
    _close_failed_provider_step,
    _insert_todo_notice_snapshot,
    _prepare_checkpointed_provider_attempt,
    _run_provider_attempts,
)
from agent.model.retry import RetryPolicy
from agent.processor import StepOutcome, StepResult
from models.message import StepFinishPart
from session.event_fold import AgentEventPrefixDriftError
from session.request_checkpoint import (
    model_prompt_shape_digest,
    model_tool_definition_digest,
)
from tests.unit.test_durable_questions import state  # noqa: F401


def _policy(attempts=5, delay=0.0, **fields):
    """A policy that waits a constant ``delay`` before every retry."""
    return RetryPolicy(attempts=attempts, initial_delay=delay, backoff_factor=1.0, jitter=0.0, **fields)


@pytest.mark.parametrize("cancellable", [False, True])
async def test_retry_wait_is_visible_without_hiding_it_as_network_time(cancellable):
    from trajectory import latency
    now = [0.0]
    timing = latency.RunTiming(lambda: now[0])
    token = latency.current.set(timing)
    calls = 0

    async def attempt():
        nonlocal calls
        calls += 1
        with latency.provider_wait():
            now[0] += 3
        return StepResult(outcome=StepOutcome.RETRY if calls == 1 else StepOutcome.CONTINUE,
                          finish_reason=None if calls == 1 else "stop")

    async def checkpoint(*args):
        now[0] += .2

    async def sleep(delay):
        now[0] += delay

    try:
        result, retries = await _run_provider_attempts(attempt, checkpoint, policy=_policy(1, 2),
            sleep=sleep, abort=asyncio.Event() if cancellable else None)
        assert result.finish_reason == "stop" and retries == 1
        assert timing.spans["provider.retry_backoff"]["internal_ms"] == pytest.approx(2000)
        assert timing.spans["provider.retry_backoff"]["provider_wait_ms"] == 0
        assert timing.network_snapshot()["internal_ms"] == pytest.approx(2200)
    finally:
        latency.current.reset(token)


@pytest.mark.asyncio
async def test_pre_stream_retries_reuse_one_logical_step_until_success():
    outcomes = [
        StepResult(outcome=StepOutcome.RETRY, retry_reason="busy", error="first"),
        StepResult(outcome=StepOutcome.RETRY, retry_reason="busy", error="second"),
        StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop", text="ok"),
    ]
    calls = 0
    checkpoints = []
    sleeps = []

    async def attempt():
        nonlocal calls
        calls += 1
        return outcomes.pop(0)

    async def checkpoint(number, maximum, delay, result):
        checkpoints.append((number, maximum, delay, result.error))

    async def sleep(delay):
        sleeps.append(delay)

    result, retries = await _run_provider_attempts(
        attempt,
        checkpoint,
        policy=RetryPolicy(attempts=5, initial_delay=0.1, backoff_factor=2.0, jitter=0.0),
        sleep=sleep,
    )

    assert result.outcome is StepOutcome.CONTINUE
    assert result.text == "ok"
    assert retries == 2
    assert calls == 3
    assert checkpoints == [
        (1, 5, 0.1, "first"),
        (2, 5, 0.2, "second"),
    ]
    assert sleeps == [0.1, 0.2]


@pytest.mark.asyncio
async def test_productive_long_streams_keep_bounded_replays(monkeypatch):
    from agent.model import provider_retry
    from types import SimpleNamespace

    elapsed = [0]
    monkeypatch.setattr(provider_retry, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    async def attempt():
        elapsed[0] += 200
        return StepResult(outcome=StepOutcome.RETRY, interrupted=True)
    async def checkpoint(*args):
        pass
    async def sleep(delay):
        elapsed[0] += delay
    result, retries = await _run_provider_attempts(attempt, checkpoint, policy=_policy(5, 2), sleep=sleep)
    assert retries == 2 and result.outcome is StepOutcome.ERROR


@pytest.mark.asyncio
async def test_exhaustion_returns_the_final_failure_for_terminal_closure():
    calls = 0
    checkpoints = []

    async def attempt():
        nonlocal calls
        calls += 1
        return StepResult(
            outcome=StepOutcome.RETRY,
            retry_reason="unavailable",
            error=f"failure-{calls}",
        )

    async def checkpoint(number, maximum, _delay, _result):
        checkpoints.append((number, maximum))

    async def no_sleep(_delay):
        return None

    result, retries = await _run_provider_attempts(
        attempt,
        checkpoint,
        policy=_policy(2),
        sleep=no_sleep,
    )

    # Initial request + exactly two retries. The caller receives the final
    # failure and can close the already-created Assistant Message once.
    assert calls == 3
    assert retries == 2
    assert checkpoints == [(1, 2), (2, 2)]
    assert result.outcome is StepOutcome.RETRY
    assert result.error == "failure-3"


async def test_stalled_gateway_stops_retrying_when_elapsed_budget_is_spent(monkeypatch):
    elapsed = [0.0]
    monkeypatch.setattr(provider_retry, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    calls, checkpoints = [], []
    async def attempt():
        calls.append(1)
        elapsed[0] += 60
        return StepResult(outcome=StepOutcome.RETRY, retry_reason="Timeout", error="gateway stalled")
    async def checkpoint(*args):
        checkpoints.append(args)
    async def sleep(delay):
        elapsed[0] += delay
    result, retries = await _run_provider_attempts(attempt, checkpoint, policy=_policy(5, 2, window_seconds=120),
        sleep=sleep)
    assert len(calls) == 2 and retries == 1 and len(checkpoints) == 1
    assert result.error == "gateway stalled"


@pytest.mark.asyncio
async def test_retry_delay_receives_the_original_provider_exception():
    provider_error = RuntimeError("provider busy")
    outcomes = [
        StepResult(
            outcome=StepOutcome.RETRY,
            retry_reason="busy",
            retry_error=provider_error,
            error="provider busy",
        ),
        StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop"),
    ]
    received = []

    async def attempt():
        return outcomes.pop(0)

    async def checkpoint(*_args):
        return None

    async def no_sleep(_delay):
        return None

    class Recording(RetryPolicy):
        def delay(self, attempt, error=None, rand=None):
            received.append(error)
            return 0

    result, retries = await _run_provider_attempts(
        attempt,
        checkpoint,
        policy=Recording(attempts=1),
        sleep=no_sleep,
    )

    assert result.outcome is StepOutcome.CONTINUE
    assert retries == 1
    assert received == [provider_error]


@pytest.mark.asyncio
async def test_retry_backoff_is_interrupted_by_abort():
    abort = asyncio.Event()
    calls = 0

    async def attempt():
        nonlocal calls
        calls += 1
        return StepResult(
            outcome=StepOutcome.RETRY,
            retry_reason="busy",
            error="busy",
        )

    async def checkpoint(*_args):
        abort.set()

    result, retries = await asyncio.wait_for(
        _run_provider_attempts(
            attempt,
            checkpoint,
            policy=_policy(5, 30),
            abort=abort,
        ),
        timeout=0.5,
    )

    assert calls == 1
    assert retries == 1
    assert result.outcome is StepOutcome.CONTINUE
    assert result.finish_reason == "aborted"


@pytest.mark.asyncio
async def test_every_provider_attempt_rechecks_generation_fence():
    outcomes = [
        StepResult(outcome=StepOutcome.RETRY, retry_reason="busy"),
        StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop"),
    ]
    fences = 0

    async def before_attempt():
        nonlocal fences
        fences += 1

    async def no_sleep(_delay):
        return None

    result, retries = await _run_provider_attempts(
        lambda: _pop(outcomes),
        lambda *_args: _noop(),
        policy=_policy(2),
        sleep=no_sleep,
        before_attempt=before_attempt,
    )

    assert result.outcome is StepOutcome.CONTINUE
    assert retries == 1
    assert fences == 2


@pytest.mark.asyncio
async def test_event_and_image_drift_rebuilds_before_one_provider_dispatch():
    surfaces = [
        SimpleNamespace(event_sequence=3, event_digest="1" * 64),
        SimpleNamespace(event_sequence=4, event_digest="2" * 64),
    ]
    built_sequences = []
    checkpoints = []
    provider_calls = []

    async def load_surface():
        return surfaces.pop(0)

    async def build_messages(surface):
        built_sequences.append(surface.event_sequence)
        return [{
            "role": "user",
            "content": "look",
            # Simulates resolve_images observing a new asset after an Event
            # arrived while the first candidate was being built.
            "_images": [f"data:image/png;base64,image-{surface.event_sequence}"],
        }]

    async def checkpoint(surface, prepared):
        checkpoints.append((surface.event_sequence, prepared.tool_schema_digest, prepared.prompt_shape_digest))
        if surface.event_sequence == 3:
            raise AgentEventPrefixDriftError("test drift")

    prepared = await _prepare_checkpointed_provider_attempt(
        load_surface=load_surface,
        build_messages=build_messages,
        checkpoint=checkpoint,
        system=["system"],
        tools={},
        model_id="openai/test",
        provider_binding_digest="a" * 64,
        payload_dialect="litellm",
        tool_choice=None,
        user_variant=None,
    )

    # A stale candidate is never observable by the provider. The only object
    # dispatched is the rebuilt image-bearing payload proven by the second CAS.
    assert provider_calls == []
    provider_calls.append(prepared.llm_messages)
    assert built_sequences == [3, 4]
    assert [item[0] for item in checkpoints] == [3, 4]
    assert len(provider_calls) == 1
    assert provider_calls[0][0]["_images"] == [
        "data:image/png;base64,image-4"
    ]
    expected_tool_digest = model_tool_definition_digest([])
    assert prepared.tool_schema_digest == expected_tool_digest
    assert prepared.prompt_shape_digest == model_prompt_shape_digest(
        system=prepared.system,
        messages=prepared.llm_messages,
        model_id=prepared.model_id,
        provider_binding_digest="a" * 64,
        tool_schema_digest=expected_tool_digest,
        tool_choice=prepared.tool_choice,
        variant=prepared.user_variant,
    )
    assert checkpoints[-1][1:] == (
        prepared.tool_schema_digest,
        prepared.prompt_shape_digest,
    )


@pytest.mark.asyncio
async def test_todo_notice_is_preserved_for_retry_and_acknowledged_once():
    notices = ("- added: 修复重试 🚀",)
    outcomes = [
        StepResult(outcome=StepOutcome.RETRY, retry_reason="pre-stream"),
        StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop"),
    ]
    payloads = []
    acknowledged = []
    abort = asyncio.Event()

    async def acknowledge(session_id, snapshot):
        acknowledged.append((session_id, snapshot))
        return True

    async def attempt():
        payload = _insert_todo_notice_snapshot(
            [{"role": "user", "content": "continue"}],
            notices,
        )
        payloads.append(payload)
        result = outcomes.pop(0)
        await _acknowledge_dispatched_todo_notices(
            session_id="session-1",
            notices=notices,
            result=result,
            abort=abort,
            acknowledge=acknowledge,
        )
        return result

    result, retries = await _run_provider_attempts(
        attempt,
        lambda *_args: _noop(),
        policy=_policy(1),
        sleep=lambda _delay: _noop(),
        abort=abort,
    )

    assert result.outcome is StepOutcome.CONTINUE
    assert retries == 1
    assert len(payloads) == 2
    assert all(item[0]["content"] == "continue" and "修复重试" in item[-1]["content"] for item in payloads)
    assert acknowledged == [("session-1", list(notices))]


async def _pop(items):
    return items.pop(0)


async def _noop():
    return None


@pytest.mark.asyncio
async def test_fatal_provider_step_gets_error_finish_and_step_finish(monkeypatch):
    info = SimpleNamespace(id="assistant-1", error=None, finish=None)
    updated = []
    saved = []

    async def update(message, **kwargs):
        updated.append((message, kwargs))

    async def save(part, **kwargs):
        saved.append((part, kwargs))

    monkeypatch.setattr(run_boundaries, "update_message_info", update)
    monkeypatch.setattr(run_boundaries, "save_part", save)

    error = await _close_failed_provider_step(
        info,
        session_id="session-1",
        user_id="user-1",
        run_fence=("session-1", "run-1", 3),
        step=2,
        start_snapshot="snapshot-1",
        duration=1.25,
        code="LLM_ERROR",
        message="stream failed",
    )

    assert error == {"code": "LLM_ERROR", "message": "stream failed"}
    assert info.error == error
    assert info.finish == "error"
    assert updated[0][1]["run_fence"] == ("session-1", "run-1", 3)
    assert isinstance(saved[0][0], StepFinishPart)
    assert saved[0][0].message_id == "assistant-1"
    assert saved[0][1]["run_fence"] == ("session-1", "run-1", 3)


async def test_dispatch_matches_its_durable_checkpoint_after_prefix_drift_and_transport_retry(
    ensure_test_db, monkeypatch,
):
    from sqlalchemy import select

    from agent import loop
    from agent.model.tool_payload import build_tool_definitions
    from agent.tools.resolution import ResolvedStepTools
    from db.base import get_db_session
    from db.models.agent_event import AgentEvent
    from models.message import TextPart
    from session import request_checkpoint as events
    from session.session import save_part
    from tests.unit.test_agent_loop_terminal_steps import _loop_config, _patch_real_loop_runtime, _seed_session
    from tool.builtin.read import read_tool

    config = _loop_config()
    config.permission = {"*": "allow"}
    user_id, _, session_id, user, lease = await _seed_session(model=config.model, output_format=None)
    fence = (session_id, lease.run_id, lease.generation)
    dispatched_digests = []
    sent = []
    stale_sequence = None
    before_cas = "committed while freezing the candidate"
    before_retry = "committed after the transport failure"

    async def append_to_trigger(text):
        await save_part(TextPart(text=text, session_id=session_id, message_id=user.id),
                        is_new=True, user_id=user_id, run_fence=fence)

    checkpoint = events.checkpoint_model_request

    async def race(*args, **kwargs):
        nonlocal stale_sequence
        if stale_sequence is None:
            stale_sequence = kwargs["expected_event_sequence"]
            await append_to_trigger(before_cas)
        return await checkpoint(*args, **kwargs)

    async def send(**kwargs):
        binding = kwargs["binding"]
        definitions = build_tool_definitions(kwargs["tools"], binding.dialect)
        tool_digest = model_tool_definition_digest(definitions)
        assert set(kwargs["tools"]) == {"read"}
        assert set(binding.executable_ids) == {"read"}
        dispatched_digests.append((tool_digest, model_prompt_shape_digest(
            system=kwargs["system"], messages=kwargs["llm_messages"], model_id=kwargs["model_id"],
            provider_binding_digest=binding.provider_digest, tool_schema_digest=tool_digest,
            tool_choice=kwargs["tool_choice"], variant=kwargs["user_variant"], prompt_cache_key=kwargs["prompt_cache_key"],
        )))
        sent.append(str(kwargs["llm_messages"]))
        if len(sent) == 1:
            await append_to_trigger(before_retry)
            return StepResult(outcome=StepOutcome.RETRY, retry_reason="gateway busy", error="gateway busy")
        await save_part(TextPart(text="done", session_id=session_id, message_id=kwargs["assistant_info"].id),
                        is_new=True, user_id=user_id, run_fence=fence)
        return StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop", text="done")

    async def tools(*args, **kwargs):
        return ResolvedStepTools({"read": read_tool}, "available")

    _patch_real_loop_runtime(monkeypatch, config=config, process_step=send)
    monkeypatch.setattr(events, "checkpoint_model_request", race)
    monkeypatch.setattr(loop, "resolve_step_tools", tools)
    await loop.run_loop(session_id, user_id=user_id, lease=lease)

    first, retried = sent
    assert before_cas in first and before_retry not in first
    assert before_cas in retried and before_retry in retried
    async with get_db_session() as db:
        rows = list(await db.scalars(select(AgentEvent).where(
            AgentEvent.session_id == session_id, AgentEvent.kind == "model.requested",
        ).order_by(AgentEvent.sequence)))
    first_record, retried_record = rows
    assert first_record.step_id == retried_record.step_id
    assert first_record.message_id == retried_record.message_id
    assert stale_sequence < first_record.payload["event_sequence"] < retried_record.payload["event_sequence"]
    assert [(r.payload["tool_schema_digest"], r.payload["prompt_shape_digest"]) for r in rows] == dispatched_digests


async def test_interrupted_stream_retry_reuses_the_recorded_selection(state, monkeypatch, tmp_path):
    from agent import loop
    from agent.processor import input_call_id
    from models.message import TextPart, ToolPartData
    from session.request_checkpoint import load_canonical_model_surface
    from tests.replay import harness

    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    monkeypatch.setitem(loop._run_provider_attempts.__kwdefaults__, "policy", _policy())
    workdir = tmp_path / "workdir"
    content = "---\nname: guide\ndescription: Demo guide\n---\nOLD_SELECTED_BODY"
    model = harness.ScriptedModel.__call__

    async def send(self, **request):
        stream = await model(self, **request)
        if len(self.requests) != 1:
            return stream

        async def interrupted():
            yield await anext(stream)
            # The Skill changes while the stream is cut: the retry must not load it again.
            (workdir / ".openbox/skills/guide/SKILL.md").write_text(content.replace(
                "OLD_SELECTED_BODY", "CHANGED_SELECTED_BODY"), encoding="utf-8")
            raise RuntimeError("Internal server error")

        return interrupted()

    monkeypatch.setattr(harness.ScriptedModel, "__call__", send)
    observed = await harness.run_case({
        "skills": {"guide": content},
        "turns": [{"user": "Use the guide", "selected_skills": ["guide"],
                   "replies": [{"text": "unfinished draft"}, {"text": "Done."}]},
                  {"user": "Use the updated guide", "selected_skills": ["guide"], "replies": [{"text": "OK."}]}],
    }, monkeypatch, workdir)
    first, retry, next_turn = [str(req["body"]["messages"]) for req in observed["requests"]]

    surface = await load_canonical_model_surface(harness.SESSION, user_id=harness.USER)
    inputs = [part for message in surface.messages if message.role == "user"
              for part in message.parts if isinstance(part, TextPart) and part.origin == "human"]
    calls = [(message.id, part) for message in surface.messages if message.role == "assistant"
             for part in message.parts if isinstance(part, ToolPartData) and part.tool == "skill"]
    # One recorded call per selecting input, each in its own message, under the input's call id.
    assert [part.call_id for _, part in calls] == [
        input_call_id(harness.SESSION, inputs[0].id, "skill", 0),
        input_call_id(harness.SESSION, inputs[1].id, "skill", 0),
    ]
    assert len({message_id for message_id, _ in calls}) == 2
    recorded, reselected = (part for _, part in calls)
    # The retry after the interrupted stream sends the same recorded call and body.
    assert first.count(recorded.call_id) == retry.count(recorded.call_id) == 2
    assert first.count("OLD_SELECTED_BODY") == retry.count("OLD_SELECTED_BODY") == 1
    assert "CHANGED_SELECTED_BODY" not in retry and "unfinished draft" not in retry
    # A fresh selection in a later turn records the changed body.
    assert "OLD_SELECTED_BODY" in recorded.output and "CHANGED_SELECTED_BODY" in reselected.output
    assert recorded.metadata["skill_sha256"] != reselected.metadata["skill_sha256"]
    assert next_turn.count("CHANGED_SELECTED_BODY") == 1
