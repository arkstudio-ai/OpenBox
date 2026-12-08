"""Real-loop regressions for terminal Assistant/Step boundaries."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import select

from agent import context_pressure, loop
from agent.driver import reserve_run
from agent.inbox import accept_inbox_item
from agent.model.retry import RetryPolicy
from agent.processor import StepOutcome, StepResult
from agent.structured_output import TOOL_NAME as STRUCTURED_OUTPUT_TOOL
from agent.tool_exposure import ExposureSignals
from core.config import ProviderConfig, get_config
from db.base import get_db_session
from db.models.message import Message
from db.models.part import Part
from db.models.project import Project
from db.models.session import Session
from db.models.user import User
from session.agent_event_log import verify_agent_event_parity
from session.event_range import freeze_fork_event_range
from session.fork import fork_session
from session.session import create_user_message, get_messages


SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}


def _loop_config():
    config = get_config().model_copy(deep=True)
    config.provider["openai"] = ProviderConfig(
        api_key="terminal-step-test-key",
        base_url="https://terminal-step.invalid/v1",
    )
    config.model = "openai/terminal-step-test"
    config.models = []
    config.tool_exposure.mode = "legacy_eager"
    return config


@pytest.mark.parametrize("uses_tools", [False, True])
async def test_runtime_and_snapshots_are_lazy_and_step_start_is_durable(
    ensure_test_db, monkeypatch, uses_tools,
):
    from unittest.mock import AsyncMock
    config = _loop_config()
    user_id, _, session_id, _, lease = await _seed_session(model=config.model, output_format=None)
    async def reply(**kwargs):
        if uses_tools:
            await kwargs["before_tools"]()
            await kwargs["before_tools"]()  # re-entry cannot duplicate the preparation
        from models.message import TextPart
        await loop.save_part(TextPart(text="done", session_id=session_id,
            message_id=kwargs["assistant_info"].id), is_new=True, user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation))
        return StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop", text="done", duration=0.1)
    _patch_real_loop_runtime(monkeypatch, config=config, process_step=reply)
    prepare = AsyncMock()
    track = AsyncMock(return_value="snapshot-terminal")
    monkeypatch.setattr("sandbox.sandbox_manager._ensure_session_dir", prepare)
    monkeypatch.setattr(loop.snapshot, "track", track)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock())
    result = await loop.run_loop(session_id, user_id=user_id, lease=lease)
    assert result is not None
    assert prepare.await_count == int(uses_tools)
    assert track.await_count == 2 * int(uses_tools)
    messages = await get_messages(session_id, user_id=user_id)
    assert messages[-1].finish == "stop"
    starts = [part for msg in messages for part in msg.parts if part.type == "step-start"]
    assert len(starts) == 1
    assert starts[0].snapshot == ("snapshot-terminal" if uses_tools else None)


async def _seed_session(*, model: str, output_format: dict | None, entry=None, form=None, action=None):
    suffix = uuid.uuid4().hex[:12]
    user_id = f"terminal-user-{suffix}"
    project_id = f"terminal-project-{suffix}"
    session_id = f"terminal-session-{suffix}"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(User(
            id=user_id,
            username=user_id,
            created_at=now,
            updated_at=now,
        ))
        db.add(Project(
            id=project_id,
            user_id=user_id,
            name="Terminal step integration",
            slug=project_id,
            created_at=now,
            updated_at=now,
        ))
        db.add(Session(
            id=session_id,
            user_id=user_id,
            project_id=project_id,
            title="Terminal step integration",
            agent="build",
            model=model,
            status="idle",
            token_usage={},
            tool_exposure_state={},
            light_entry=entry,
            light_production=form,
            created_at=now,
            updated_at=now,
        ))
    lease = await reserve_run(session_id, user_id)
    user = await create_user_message(
        session_id,
        "Return the requested shape.",
        model=model,
        output_format=output_format,
        user_id=user_id,
        run_fence=(session_id, lease.run_id, lease.generation),
        bind_trigger=True,
        origin="human" if action else "unknown",
        origin_ref={"actor_user_id": user_id, "entrypoint": "light_production", "action": action} if action else None,
    )
    return user_id, project_id, session_id, user, lease


def _patch_real_loop_runtime(monkeypatch, *, config, process_step) -> None:
    """Leave Session/Event/Driver writes real while replacing external I/O."""

    async def _none(*_args, **_kwargs):
        return None

    async def _sandbox(*_args, **_kwargs):
        return SimpleNamespace()

    async def _slug(*_args, **_kwargs):
        return "terminal-project"

    async def _workdir(*_args, **_kwargs):
        return "/workspace/terminal-project"

    async def _tools(*_args, **_kwargs):
        from agent.tool_resolution import ResolvedStepTools
        return ResolvedStepTools({}, "available")

    async def _signals(*_args, **_kwargs):
        return ExposureSignals()

    async def _system(*_args, **_kwargs):
        return ["deterministic test system"]

    async def _history_names(*_args, **_kwargs):
        return {}

    async def _messages(messages, *_args, **_kwargs):
        return messages

    async def _snapshot(*_args, **_kwargs):
        return "snapshot-terminal"

    async def _not_overflow(*_args, **_kwargs):
        return False

    async def _no_notices(*_args, **_kwargs):
        return []

    async def _ack_notices(*_args, **_kwargs):
        return True

    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr("sandbox.sandbox_manager.get_client", _sandbox)
    monkeypatch.setattr(loop, "workdir_for_session", _workdir)
    monkeypatch.setattr(loop, "resolve_step_tools", _tools)
    monkeypatch.setattr(loop, "collect_exposure_signals", _signals)
    monkeypatch.setattr(loop, "_build_system_prompt", _system)
    monkeypatch.setattr(loop, "_resolve_history_tool_names", _history_names)
    monkeypatch.setattr(loop, "_insert_todo_pacing", _messages)
    monkeypatch.setattr(loop, "resolve_images", _messages)
    monkeypatch.setattr(loop.snapshot, "track", _snapshot)
    monkeypatch.setattr(loop, "is_overflow", _not_overflow)
    monkeypatch.setattr(context_pressure, "prune_tool_outputs", _none)
    monkeypatch.setattr(loop, "get_model_context_limit", lambda *_args: 128_000)
    monkeypatch.setattr(loop, "process_step", process_step)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", _none)
    monkeypatch.setattr(loop.bus, "publish", lambda *_args, **_kwargs: None)
    monkeypatch.setattr("cron.injector.flush_pending_cron_results", _none)
    monkeypatch.setattr("session.abort.settle_running_todos", _none)
    monkeypatch.setattr("session.todo.pending_notices", _no_notices)
    monkeypatch.setattr("session.todo.acknowledge_notices", _ack_notices)
    monkeypatch.setattr("agent.inbox.schedule_inbox_wake", lambda *_args: None)


async def _assert_balanced_steps(session_id: str, user_id: str, count: int):
    async with get_db_session() as db:
        assistants = list((await db.execute(
            select(Message)
            .where(
                Message.session_id == session_id,
                Message.user_id == user_id,
                Message.role == "assistant",
            )
            .order_by(Message.created_at, Message.id)
        )).scalars().all())
        parts = list((await db.execute(
            select(Part)
            .where(
                Part.session_id == session_id,
                Part.user_id == user_id,
                Part.type.in_(("step-start", "step-finish")),
            )
            .order_by(Part.created_at, Part.id)
        )).scalars().all())
    assert len(assistants) == count
    assert [part.type for part in parts].count("step-start") == count
    assert [part.type for part in parts].count("step-finish") == count
    for assistant in assistants:
        owned = [part.type for part in parts if part.message_id == assistant.id]
        assert owned.count("step-start") == 1
        assert owned.count("step-finish") == 1
    return assistants


@pytest.mark.asyncio
async def test_structured_terminal_with_pending_next_step_closes_and_forks(
    ensure_test_db,
    monkeypatch,
):
    config = _loop_config()
    user_id, _project_id, session_id, _user, lease = await _seed_session(
        model=config.model,
        output_format=SCHEMA,
    )
    provider_calls = 0

    async def _structured_step(**kwargs):
        nonlocal provider_calls
        provider_calls += 1
        tool = kwargs["tools"][STRUCTURED_OUTPUT_TOOL]
        result = await tool.execute(
            {"answer": f"answer-{provider_calls}"},
            kwargs["ctx"],
        )
        assert result.metadata["structured"] is True
        if provider_calls == 1:
            await accept_inbox_item(
                session_id=session_id,
                user_id=user_id,
                delivery="steer",
                prompt="Recheck and return the same schema.",
                output_format=SCHEMA,
                model=config.model,
                client_id=f"terminal-steer-{uuid.uuid4().hex[:8]}",
            )
        return StepResult(
            outcome=StepOutcome.CONTINUE,
            finish_reason="tool_calls",
            usage={
                "input": 11 * provider_calls,
                "output": 3 * provider_calls,
                "total": 14 * provider_calls,
                "cost": 0.01 * provider_calls,
            },
            duration=0.25 * provider_calls,
        )

    _patch_real_loop_runtime(
        monkeypatch,
        config=config,
        process_step=_structured_step,
    )
    result = await loop.run_loop(session_id, user_id=user_id, lease=lease)

    assert provider_calls == 2
    assert result is not None
    assert result.structured == {"answer": "answer-2"}
    messages = await get_messages(session_id, user_id=user_id)
    assert [message.role.value for message in messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assistants = await _assert_balanced_steps(session_id, user_id, 2)
    assert [assistant.finish for assistant in assistants] == ["stop", "stop"]
    parity = await verify_agent_event_parity(
        session_id,
        user_id=user_id,
        require_closed=True,
    )
    assert parity.ok is True, parity.model_dump()

    frozen = await freeze_fork_event_range(
        session_id,
        user_id=user_id,
        up_to_message_id=assistants[-1].id,
    )
    assert tuple(message.id for message in messages) == frozen.covered_message_ids
    child = await fork_session(
        session_id,
        up_to_message_id=assistants[-1].id,
        user_id=user_id,
    )
    child_parity = await verify_agent_event_parity(
        child.id,
        user_id=user_id,
        require_closed=True,
    )
    assert child_parity.ok is True, child_parity.model_dump()


@pytest.mark.asyncio
async def test_third_compaction_failure_closes_exact_real_step(
    ensure_test_db,
    monkeypatch,
):
    config = _loop_config()
    user_id, _project_id, session_id, _user, lease = await _seed_session(
        model=config.model,
        output_format=None,
    )
    provider_calls = 0

    async def _compact_step(**kwargs):
        nonlocal provider_calls
        provider_calls += 1
        # A real overflow queues a compaction continuation before returning
        # ``compact``. Keep the first two attempts runnable; the third is the
        # exact response the loop converts into its terminal orchestration
        # error, so it must not manufacture another dangling User boundary.
        if provider_calls < 3:
            await create_user_message(
                session_id,
                "Continue after failed compaction.",
                agent="build",
                model=config.model,
                synthetic=True,
                user_id=user_id,
                run_fence=kwargs["ctx"].run_fence,
            )
        return StepResult(
            outcome=StepOutcome.CONTINUE,
            finish_reason="compact",
            usage={"input": 5, "output": 1, "total": 6, "cost": 0.0},
            duration=0.1,
        )

    _patch_real_loop_runtime(
        monkeypatch,
        config=config,
        process_step=_compact_step,
    )
    assert await loop.run_loop(session_id, user_id=user_id, lease=lease) is None

    assert provider_calls == 3
    assistants = await _assert_balanced_steps(session_id, user_id, 3)
    assert [assistant.finish for assistant in assistants] == [
        "compact",
        "compact",
        "error",
    ]
    assert assistants[-1].error == {
        "code": "COMPACTION_FAILED",
        "message": (
            "Context too large and compaction failed. "
            "Please start a new session."
        ),
    }
    parity = await verify_agent_event_parity(
        session_id,
        user_id=user_id,
        require_closed=True,
    )
    assert parity.ok is True, parity.model_dump()
    frozen = await freeze_fork_event_range(
        session_id,
        user_id=user_id,
        up_to_message_id=assistants[-1].id,
    )
    assert frozen.covered_message_ids[-1] == assistants[-1].id


@pytest.mark.asyncio
async def test_tool_definition_budget_refusal_closes_one_visible_error_step(
    ensure_test_db,
    monkeypatch,
):
    from db.models.agent_driver import AgentDriverState

    config = _loop_config()
    user_id, _project_id, session_id, _user, lease = await _seed_session(
        model=config.model,
        output_format=None,
    )
    provider_calls = 0

    async def _provider_step(**_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        return StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop", duration=0.1)

    real_gate = loop.enforce_serialized_payload_limits

    def _oversized_gate(**kwargs):
        # The reported state: pinned packs pushed the first request past the
        # portable hard budget, so the real gate refuses before any request.
        real_gate(**{**kwargs, "exposure_mode": "portable",
                     "initial_visible_chars": 39_569, "active_hard_chars": 32_000})

    _patch_real_loop_runtime(monkeypatch, config=config, process_step=_provider_step)
    monkeypatch.setattr(loop, "enforce_serialized_payload_limits", _oversized_gate)
    result = await loop.run_loop(session_id, user_id=user_id, lease=lease)

    assert provider_calls == 0
    assert result is not None and result.error["code"] == "TOOL_DEFINITION_BUDGET"
    assistants = await _assert_balanced_steps(session_id, user_id, 1)
    assert assistants[0].finish == "error"
    assert assistants[0].error["code"] == "TOOL_DEFINITION_BUDGET"
    assert assistants[0].error["message"]
    parity = await verify_agent_event_parity(session_id, user_id=user_id, require_closed=True)
    assert parity.ok is True, parity.model_dump()
    async with get_db_session() as db:
        driver = await db.get(AgentDriverState, session_id)
    # Released, not preserved: recovery must not replay the same refusal.
    assert driver.phase == "idle" and driver.run_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("truncated", [False, True])
async def test_a_reply_cut_at_the_output_limit_is_not_a_completed_turn(ensure_test_db, monkeypatch, truncated):
    """Memory extraction reads completed turns only (``turn_completed`` of the Inbox settlement).

    A reply the provider stopped at the output limit is kept as the chat's
    answer (finish ``stop``, no error), but it is not a completed turn: before
    the cut reply was kept, its ``length`` finish failed the turn, so nothing
    was extracted from it.
    """
    from unittest.mock import AsyncMock

    import agent.inbox as inbox
    from agent.model_adapter import TRUNCATED_REPLY_NOTE
    from models.message import TextPart

    config = _loop_config()
    user_id, _project_id, session_id, _user, lease = await _seed_session(model=config.model, output_format=None)
    text = "The first half of the answer" + TRUNCATED_REPLY_NOTE

    async def reply(**kwargs):
        await loop.save_part(TextPart(text=text, channel="final", truncated=truncated, session_id=session_id,
            message_id=kwargs["assistant_info"].id), is_new=True, user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation))
        result = StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop", text=text, duration=0.1)
        result.truncated = truncated
        return result

    settled = []
    settle = inbox.settle_claimed_inbox_items

    async def recording_settle(*args, **kwargs):
        settled.append(kwargs.get("turn_completed"))
        return await settle(*args, **kwargs)

    _patch_real_loop_runtime(monkeypatch, config=config, process_step=reply)
    monkeypatch.setattr(inbox, "settle_claimed_inbox_items", recording_settle)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock())
    assert await loop.run_loop(session_id, user_id=user_id, lease=lease) is not None
    [assistant] = await _assert_balanced_steps(session_id, user_id, 1)
    assert assistant.finish == "stop" and assistant.error is None
    assert settled == [not truncated]


async def _empty_then(answer_after, monkeypatch):
    """A real run whose provider returns empty responses before ``answer_after`` (None: never answers)."""
    config = _loop_config()
    user_id, _project_id, session_id, _user, lease = await _seed_session(model=config.model, output_format=None)
    calls = 0

    async def step(**kwargs):
        nonlocal calls
        calls += 1
        if answer_after is None or calls < answer_after:
            # What the processor now returns for a bare stop with nothing in it.
            return StepResult(outcome=StepOutcome.RETRY, retry_reason="Empty model response",
                              error="The model returned an empty response", duration=0.1)
        from models.message import TextPart
        await loop.save_part(TextPart(text="The final video is ready.", session_id=session_id,
            message_id=kwargs["assistant_info"].id), is_new=True, user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation))
        return StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop",
                          text="The final video is ready.", duration=0.1)

    from unittest.mock import AsyncMock
    _patch_real_loop_runtime(monkeypatch, config=config, process_step=step)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock())  # no background work left behind
    monkeypatch.setitem(loop._run_provider_attempts.__kwdefaults__, "policy", RetryPolicy(initial_delay=0))
    result = await loop.run_loop(session_id, user_id=user_id, lease=lease)
    return result, calls, await _assert_balanced_steps(session_id, user_id, 1)


@pytest.mark.asyncio
async def test_an_empty_model_response_is_retried_and_the_run_still_answers(ensure_test_db, monkeypatch):
    result, calls, [assistant] = await _empty_then(2, monkeypatch)
    assert calls == 2 and result is not None
    assert assistant.finish == "stop" and assistant.error is None


@pytest.mark.asyncio
async def test_persistently_empty_responses_end_the_run_as_an_error_not_a_success(ensure_test_db, monkeypatch):
    result, calls, [assistant] = await _empty_then(None, monkeypatch)
    assert calls == 6  # the first attempt and the loop's five retries
    assert assistant.finish == "error"
    assert assistant.error == {"code": "LLM_UNAVAILABLE", "message": "The model returned an empty response"}



@pytest.mark.parametrize("entry,action,tool_id,metadata,expected_steps,finish", [
    ("poster", "prepare", "light_production_form", {"action": "update", "revision": 2}, 1, "stop"),
    ("poster", "prepare", "light_production_form", {"action": "update", "blocked": True,
                                                 "guided_action_finished": "prepare"}, 2, "stop"),
    ("poster", "render", "image_gen", {"asset_id": "ready"}, 2, "stop"),
    ("poster", "render", "image_gen", {"error": True, "outcome_unknown": True}, 1, "error"),
    ("video", "render", "light_gallery", {"guided_action_finished": "render"}, 1, "stop"),
    ("video", "render", "light_gallery", {"guided_action_finished": "prepare"}, 2, "stop"),
    ("video", "render", "light_gallery", {"guided_action_finished": "render", "error": True}, 1, "error"),
])
async def test_guided_action_settles_once_and_keeps_the_persisted_reason(
    ensure_test_db, monkeypatch, entry, action, tool_id, metadata, expected_steps, finish,
):
    from unittest.mock import AsyncMock
    from pydantic import BaseModel

    from agent.tool_resolution import ResolvedStepTools
    from light.production_form import initial_form
    from models.message import TextPart, ToolPartData
    from tool.tool import ToolInfo, ToolResult
    from tool.video_template import GALLERY_WISHES

    config = _loop_config()
    form = initial_form(entry, "Test shop", "Poster copy")
    if entry == "video":
        form["template"] = GALLERY_WISHES
    user_id, _, session_id, _, lease = await _seed_session(
        model=config.model, output_format=None, entry=entry, form=form, action=action,
    )

    async def execute(_args, _ctx):
        return ToolResult(output="Awaiting manual review" if metadata.get("error") else "Processed",
                          metadata=dict(metadata))

    class TestArgs(BaseModel):
        changes: dict | None = None

    native = ToolInfo(id=tool_id, description="production tool", parameters=TestArgs,
                      execute=execute, sandbox_required=False)
    calls = 0

    async def step(*, tools, ctx, assistant_info, binding, **_):
        nonlocal calls
        calls += 1
        if calls == 1:
            receipt = await tools[tool_id].execute({"changes": {"script": "Poster copy"}}, ctx)
            error = receipt.output if receipt.metadata.get("error") else None
            part = ToolPartData(tool=tool_id, canonical_tool_id=tool_id, call_id="call1",
                                provider_binding_digest=binding.provider_digest, provider_dialect=binding.dialect,
                                wire_tool_name=tool_id, stream_seq=0,
                                output=receipt.output, metadata=receipt.metadata, error=error,
                                status="error" if error else "completed")
        else:
            assert calls == 2
            part = TextPart(text="Reviewed")
        part.session_id, part.message_id = session_id, assistant_info.id
        await loop.save_part(part, is_new=True, user_id=user_id,
                             run_fence=(session_id, lease.run_id, lease.generation))
        if isinstance(part, ToolPartData):
            return StepResult(outcome=StepOutcome.CONTINUE, finish_reason="tool_calls",
                              completed_tool_parts=[part])
        return StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop", text=part.text)

    _patch_real_loop_runtime(monkeypatch, config=config, process_step=step)
    monkeypatch.setattr(loop, "resolve_step_tools", AsyncMock(return_value=ResolvedStepTools({tool_id: native}, "available")))
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock())
    await loop.run_loop(session_id, user_id=user_id, lease=lease)
    assert calls == expected_steps
    assistants = await _assert_balanced_steps(session_id, user_id, expected_steps)
    assert assistants[-1].finish == finish
    if finish == "error":
        assert assistants[-1].error == {"code": "GUIDED_PRODUCTION_PAUSED", "message": "Awaiting manual review"}


@pytest.mark.parametrize("last_fails", [False, True])
async def test_retry_and_terminal_receipts_match_run_outcome(ensure_test_db, monkeypatch, last_fails):
    from unittest.mock import AsyncMock
    from question import runtime
    from session.session import get_session

    config = _loop_config()
    uid, _, sid, _, lease = await _seed_session(model=config.model, output_format=None)
    first = {"input": 100, "output": 9, "total": 109, "cache_read": 80, "cost": 0.5, "credits": "0.50"}
    last = {"input": 120, "output": 6, "total": 126, "cache_read": 0, "cost": 0.25, "credits": "0.25"}
    steps = iter([
        StepResult(outcome=StepOutcome.RETRY, retry_reason="upstream disconnected", usage=first),
        StepResult(outcome=StepOutcome.ERROR, error="no usable response", usage=last) if last_fails else
        StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop", text="done", usage=last),
    ])
    contexts = []

    async def step(**_kwargs):
        contexts.append((await get_session(sid, user_id=uid)).token_usage.context)
        return next(steps)

    _patch_real_loop_runtime(monkeypatch, config=config, process_step=step)
    terminal = AsyncMock(wraps=runtime._record_run_terminal)
    monkeypatch.setattr(runtime, "_record_run_terminal", terminal)
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock())
    monkeypatch.setitem(loop._run_provider_attempts.__kwdefaults__, "policy", RetryPolicy(initial_delay=0))
    await loop.run_loop(sid, user_id=uid, lease=lease)

    [message] = await _assert_balanced_steps(sid, uid, 1)
    assert message.finish == ("error" if last_fails else "stop")
    assert terminal.await_args.kwargs["status"] == ("failed" if last_fails else "completed")
    assert message.tokens["input"] == 120 and message.tokens["cache_read"] == 0
    assert ("input_anchor" in message.tokens) is (not last_fails)
    async with get_db_session() as db:
        parts = (await db.scalars(select(Part).where(Part.message_id == message.id))).all()
    [retry] = [row.data for row in parts if row.type == "retry"]
    [finish] = [row.data for row in parts if row.type == "step-finish"]
    assert (retry["usage"]["total"], retry["usage"]["cache_read"]) == (109, 80)
    assert (finish["input_tokens"], finish["output_tokens"], finish["credits"]) == (120, 6, "0.25")
    totals = (await get_session(sid, user_id=uid)).token_usage
    assert (totals.total, totals.cache_read, totals.credits) == (235, 80, "0.75")
    assert totals.context == (contexts[-1] if last_fails else 126)
