"""What the kernel does with each assistant exception, call site by call site.

The kernel catches the assistant's exceptions in about twenty places and does
something different with each kind at each place: stop the run (a Task hold),
close the step as failed (a refusal), settle the turn (an exhausted budget),
or close the turn (a changed plan review). These tests pin every one of those
mappings on the code as it is, so that routing the sites through a registered
outcome classifier (docs/kernel-refactor/plugin-interfaces.md) changes none.

Five kinds are raised at every site: ``hold`` (TaskSchedulingHeld), ``budget``
(AssistantBudgetExceeded), ``plan`` (PlanReviewChanged), ``refusal`` (any other
AssistantError) and ``other`` (an exception no plugin claims).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent import loop
from agent import processor as processor_mod
from agent.hooks import ToolHooks
from agent.step_result import StepOutcome, StepResult
from assistant.budget import AssistantBudgetExceeded
from assistant.plans import PlanReviewChanged
from assistant.policy import AssistantError
from assistant.scheduling import TaskHold, TaskSchedulingHeld
from tests.unit.test_processor_tool_concurrency import (  # noqa: F401 - processor_spy is a fixture
    processor_spy,
    run_step,
    stream_of,
    tool_events,
    tool_info,
)
from tool.tool import ToolContext

BUDGET_MESSAGE = "个人助理本轮达到工具调用次数上限，已停止。"
KINDS = ("hold", "budget", "plan", "refusal", "other")


def raised(kind: str) -> BaseException:
    return {
        "hold": lambda: TaskSchedulingHeld(TaskHold("task", "paused", 2)),
        "budget": lambda: AssistantBudgetExceeded(BUDGET_MESSAGE),
        "plan": PlanReviewChanged,
        "refusal": lambda: AssistantError(409, "ASSISTANT_TEST_REFUSED", "Refused for the test"),
        "other": lambda: RuntimeError("Not a plugin refusal"),
    }[kind]()


def code_of(error: BaseException) -> str | None:
    return getattr(error, "code", None)


# ---------------------------------------------------------------------------
# 1. The provider attempts of one step (agent.loop._run_provider_attempts)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["before_attempt", "attempt"])
@pytest.mark.parametrize("kind", KINDS)
async def test_provider_attempts_abort_on_a_hold_fail_on_a_spent_budget_and_raise_the_rest(kind, where):
    error = raised(kind)
    abort = asyncio.Event()

    async def raising():
        raise error

    async def answered():
        return StepResult(outcome=StepOutcome.CONTINUE, finish_reason="stop")

    async def checkpoint(*_args):
        pytest.fail("nothing is retried")

    arguments = dict(max_retries=3, abort=abort, delay_for=lambda *_: 0,
                     before_attempt=raising if where == "before_attempt" else None)
    attempt = raising if where == "attempt" else answered
    if kind in {"plan", "refusal", "other"}:
        with pytest.raises(type(error)) as caught:
            await loop._run_provider_attempts(attempt, checkpoint, **arguments)
        assert caught.value is error
        assert not abort.is_set()
        return
    result, retries = await loop._run_provider_attempts(attempt, checkpoint, **arguments)
    assert retries == 0
    if kind == "hold":
        assert (result.outcome, result.finish_reason, result.error) == (StepOutcome.CONTINUE, "aborted", None)
        assert abort.is_set()
    else:
        assert (result.outcome, result.finish_reason, result.error) == (StepOutcome.ERROR, "unknown", BUDGET_MESSAGE)
        assert not abort.is_set()


# ---------------------------------------------------------------------------
# 2. One step (agent.processor.process_step): the model stream fails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
async def test_a_step_closes_as_aborted_on_a_hold_and_reports_every_other_failure(kind, monkeypatch, processor_spy):
    error = raised(kind)
    abort = asyncio.Event()

    async def stream(**_kwargs):
        raise error
        yield  # pragma: no cover - an async generator

    info = SimpleNamespace(id="assistant", error=None)
    monkeypatch.setattr(processor_mod, "stream_llm", stream)
    result = await processor_mod.process_step(
        session_id="session", user_id="user", session=SimpleNamespace(),
        agent_def=SimpleNamespace(name="build"), system=[], llm_messages=[], tools={},
        model_id="test/model", ctx=ToolContext(abort=abort), hooks=ToolHooks("session", "user"),
        assistant_info=info, sandbox=None, abort=abort, doom_loop_history=[])
    if kind == "hold":
        assert (result.outcome, result.finish_reason) == (StepOutcome.CONTINUE, "aborted")
        assert abort.is_set() and info.error is None
        return
    assert (result.outcome, result.error, result.error_code) == (StepOutcome.ERROR, str(error), code_of(error))
    assert info.error == {"message": str(error), **({"code": code_of(error)} if code_of(error) else {})}
    assert not abort.is_set()


# ---------------------------------------------------------------------------
# 3. One tool call: its preparation, its dispatch and its body
# ---------------------------------------------------------------------------

HELD_CARD = {"title": "Task scheduling held", "failure_code": "ASSISTANT_TASK_HELD"}
SPENT_CARD = {"title": "Assistant budget exhausted", "failure_code": "ASSISTANT_TURN_BUDGET"}


async def _run_tool_stage(monkeypatch, *, stage: str, error: BaseException):
    abort = asyncio.Event()
    ctx = ToolContext(abort=abort)
    checks, bodies = [], []

    async def allowed():
        checks.append(True)
        if (stage == "prepare" and len(checks) == 1) or (stage == "dispatch" and len(checks) == 2):
            raise error

    async def body(args, _ctx):
        bodies.append(args)
        raise error

    async def authorize(*_args):
        return None

    hooks = ToolHooks("session", "user")
    monkeypatch.setattr(ctx, "assert_dispatch_allowed", allowed)
    monkeypatch.setattr(hooks, "authorize_tool", authorize)
    result = await run_step(monkeypatch, tools={"controlled": tool_info("controlled", body, parallel_safe=False)},
                            hooks=hooks, ctx=ctx, abort=abort, stream=stream_of(tool_events([("c1", "controlled")])))
    return result, abort, bodies


@pytest.mark.parametrize("stage", ["prepare", "dispatch", "body"])
@pytest.mark.parametrize("kind", ["hold", "budget"])
async def test_a_held_or_spent_tool_call_closes_its_card_and_aborts_the_step(kind, stage, monkeypatch, processor_spy):
    saves, _ = processor_spy
    error = raised(kind)
    result, abort, bodies = await _run_tool_stage(monkeypatch, stage=stage, error=error)
    [card] = [save for save in saves if save["status"] == "error"]
    started = stage == "body"
    expected = HELD_CARD if kind == "hold" else SPENT_CARD
    assert card["metadata"]["failure_code"] == expected["failure_code"]
    assert card["metadata"]["execution_outcome"] == ("unknown" if started else "not_started")
    if kind == "hold":
        assert card["error"] == ("Task paused during this tool; verify its outcome." if started
                                 else "Task paused before dispatch.")
    else:
        assert card["error"] == BUDGET_MESSAGE
    assert len(bodies) == (1 if started else 0)
    assert abort.is_set()
    assert (result.outcome, result.finish_reason) == (StepOutcome.CONTINUE, "tool_calls")


@pytest.mark.parametrize("stage", ["prepare", "dispatch"])
@pytest.mark.parametrize("kind", ["plan", "refusal", "other"])
async def test_any_other_failure_before_a_tool_body_fails_the_step(kind, stage, monkeypatch, processor_spy):
    saves, _ = processor_spy
    error = raised(kind)
    result, abort, bodies = await _run_tool_stage(monkeypatch, stage=stage, error=error)
    assert (result.outcome, result.error, result.error_code) == (StepOutcome.ERROR, str(error), code_of(error))
    assert not bodies and not abort.is_set()
    assert not [save for save in saves if save["metadata"].get("failure_code") in {"ASSISTANT_TASK_HELD",
                                                                                     "ASSISTANT_TURN_BUDGET"}]


@pytest.mark.parametrize("kind", ["plan", "refusal", "other"])
async def test_any_other_failure_inside_a_tool_body_is_that_tool_s_error(kind, monkeypatch, processor_spy):
    saves, _ = processor_spy
    error = raised(kind)
    result, abort, bodies = await _run_tool_stage(monkeypatch, stage="body", error=error)
    [card] = [save for save in saves if save["status"] == "error"]
    assert str(error) in (card["output"] or card["error"] or "")
    assert "failure_code" not in card["metadata"] or card["metadata"]["failure_code"] not in {
        "ASSISTANT_TASK_HELD", "ASSISTANT_TURN_BUDGET"}
    assert len(bodies) == 1 and not abort.is_set()
    assert (result.outcome, result.finish_reason) == (StepOutcome.CONTINUE, "tool_calls")


# ---------------------------------------------------------------------------
# 4. The run (agent.loop.run_loop): what escapes the steps
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
async def test_a_changed_plan_closes_the_turn_and_everything_else_is_preserved_for_recovery(kind, monkeypatch):
    error = raised(kind)
    handled = []

    async def opened(_r):
        return True

    async def steps(_r):
        raise error

    async def closed(_r):
        handled.append("closed")

    async def turn_failed(_r, *details):
        handled.append(("turn_failed", details))
        return "closed turn"

    async def run_error(_r, caught):
        handled.append(("run_error", caught))
        return None

    for name, value in (("_open_run", opened), ("_start_run", opened), ("_run_steps", steps), ("_close_run", closed),
                        ("_on_run_error", run_error)):
        monkeypatch.setattr(loop, name, value)
    handler = next(name for name in ("_on_plan_review_changed", "_on_turn_failed") if hasattr(loop, name))
    monkeypatch.setattr(loop, handler, turn_failed)
    returned = await loop.run_loop("session", "user", lease=SimpleNamespace())
    if kind == "plan":
        assert returned == "closed turn"
        assert handled[0][0] == "turn_failed" and handled[1] == "closed"
        details = handled[0][1][0]
        assert (getattr(details, "code", None), str(getattr(details, "message", details))) == (error.code, str(error))
    else:
        assert returned is None
        assert handled == [("run_error", error), "closed"]


# ---------------------------------------------------------------------------
# 5. Admitting and building the step's request (agent.loop, single candidate)
# ---------------------------------------------------------------------------

CANDIDATE_CAUGHT = {"hold", "plan", "refusal"}


def _candidate_run(*, single: bool):
    r = loop._Run("session", "user", SimpleNamespace(), None)
    r.assistant_view = {"mode": "ordinary"}
    r.step_request.single_candidate = single
    r.provider_step.budget_attempts = 1
    r.step_reads = None
    return r


@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_refused_admission_closes_a_single_candidate_step(kind, single, monkeypatch):
    error = raised(kind)
    prepared = []

    async def admit(_r):
        raise error

    async def prepare(_r, **_kwargs):
        prepared.append(True)

    monkeypatch.setattr(loop, "_admit_assistant_request", admit)
    monkeypatch.setattr(loop, "_prepare_provider_attempt", prepare)
    r = _candidate_run(single=single)
    if single and kind in CANDIDATE_CAUGHT:
        await loop._before_provider_attempt(r)
        assert r.provider_step.error == {"code": error.code, "message": str(error)}
        assert not prepared
        return
    with pytest.raises(type(error)) as caught:
        await loop._before_provider_attempt(r)
    assert caught.value is error and not prepared


class _Lease:
    async def assert_current(self):
        return None


def _prepared_run(*, single: bool):
    r = loop._Run("session", "user", _Lease(), None)
    r.main_budget = None
    r.step_request.contributions = ()
    r.step_request.system = []
    r.provider_step.attempts = 0
    r.assistant_info = SimpleNamespace(id="assistant")
    r.step_request.single_candidate = single
    r.assistant_view = None
    r.step_request.todo_notice_snapshot = None
    r.provider_step.tools = {}
    r.model_id = "test/model"
    r.provider_step.binding = loop.StepToolBinding({}, frozenset(), {}, "0" * 64, "litellm")
    r.provider_step.tool_choice = None
    r.step_request.user_variant = None
    r.prompt_cache_key = ""
    r.provider_step.native_plan = None
    r.ctx = SimpleNamespace(_native_portable_tools=None, _native_portable_system=None)
    return r


async def _not_revoked(*_args, **_kwargs):
    return None


@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize("kind", KINDS)
async def test_a_refused_request_build_closes_a_single_candidate_step(kind, single, monkeypatch):
    error = raised(kind)

    async def checkpointed(**_kwargs):
        raise error

    monkeypatch.setattr("question.runtime.assert_current", _not_revoked)
    monkeypatch.setattr(loop, "_prepare_checkpointed_provider_attempt", checkpointed)
    r = _prepared_run(single=single)
    if single and kind in CANDIDATE_CAUGHT:
        await loop._prepare_provider_attempt(r)
        assert r.provider_step.error == {"code": error.code, "message": str(error)}
        assert (r.provider_step.frozen, r.provider_step.compact) == (None, False)
        return
    with pytest.raises(type(error)) as caught:
        await loop._prepare_provider_attempt(r)
    assert caught.value is error


async def test_a_request_still_too_large_after_compaction_closes_the_step(monkeypatch):
    from agent.context_pressure import CANDIDATE_EXHAUSTED

    async def checkpointed(*, build_messages, **_kwargs):
        await build_messages(SimpleNamespace(messages=[]))

    async def projected(*_args, **_kwargs):
        return []

    async def exhausted(**_kwargs):
        return CANDIDATE_EXHAUSTED

    monkeypatch.setattr("question.runtime.assert_current", _not_revoked)
    monkeypatch.setattr(loop, "_prepare_checkpointed_provider_attempt", checkpointed)
    monkeypatch.setattr(loop, "_build_projected_llm_messages", projected)
    r = _prepared_run(single=True)
    r.pressure = SimpleNamespace(size_candidate=exhausted)
    r.request_prefix = None
    await loop._prepare_provider_attempt(r)
    assert r.provider_step.error == {"code": "COMPACTION_FAILED",
                                 "message": "Context remains above the configured budget after compaction."}


@pytest.mark.parametrize("kind", KINDS)
async def test_a_refused_report_binding_reuses_no_request_bytes(kind, monkeypatch):
    from assistant.budget import _report_candidate_identity

    error = raised(kind)

    async def bound(*_args, **_kwargs):
        raise error

    class _Db:
        async def scalar(self, _statement):
            return SimpleNamespace(id="session", user_id="user", workspace_id="workspace")

    monkeypatch.setattr("assistant.reporting.bound_report_locked", bound)
    budget = SimpleNamespace(lease=SimpleNamespace(session_id="session", user_id="user", run_id="run", generation=1),
                             mode="report_only")
    view = {"mode": "report_only"}
    if kind in CANDIDATE_CAUGHT:
        assert await _report_candidate_identity(_Db(), budget, view) is None
        return
    with pytest.raises(type(error)) as caught:
        await _report_candidate_identity(_Db(), budget, view)
    assert caught.value is error


# ---------------------------------------------------------------------------
# 6. The reply's final budget check (agent.loop._record_step_reply)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
async def test_a_budget_spent_while_the_reply_is_recorded_does_not_raise(kind, monkeypatch):
    from agent.context_stall import ContextStallDetector
    error = raised(kind)
    saved = []

    class _Budget:
        error = None

        def check(self):
            raise error

        async def close(self):
            return None

    async def update(info, **_kwargs):
        saved.append(info.finish)

    monkeypatch.setattr(loop, "update_message_info", update)
    r = loop._Run("session", "user", SimpleNamespace(), None)
    r.run_fence = None
    r.step_reply.finish_reason = "stop"
    r.step_reply.structured_complete = r.step_reply.guided_complete = False
    r.follow_through_nudge = (0, "already nudged")
    r.step_reply.collected_text = "done"
    r.abort = asyncio.Event()
    r.main_budget = _Budget()
    r.assistant_info = SimpleNamespace(finish=None, tokens=None, error=None)
    r.step_reply.total_usage = {"input": 1, "output": 1, "total": 2}
    r.context_stall = ContextStallDetector()
    if kind == "budget":
        assert await loop._record_step_reply(r) is None
        assert saved == ["stop"]
        return
    with pytest.raises(type(error)) as caught:
        await loop._record_step_reply(r)
    assert caught.value is error and not saved


# ---------------------------------------------------------------------------
# 7. A summary request charged to the turn budget (agent.compaction)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
async def test_a_spent_budget_interrupts_a_summary_request(kind, monkeypatch):
    from agent.compaction import CompactionInterrupted, _summary_stream
    from agent.extensions import current_turn_budget
    error = raised(kind)

    class _Budget:
        session_id = "session"

        async def admit(self, *_args):
            raise error

    async def stream(**_kwargs):
        pytest.fail("a refused summary sends nothing")
        yield  # pragma: no cover

    monkeypatch.setattr("agent.llm.stream_llm", stream)
    token = current_turn_budget.set(_Budget())
    try:
        events = _summary_stream(ctx=SimpleNamespace(session_id="session"), messages=[], model_id="test/model",
                                 billing_kind="compaction")
        if kind == "budget":
            with pytest.raises(CompactionInterrupted) as caught:
                [event async for event in events]
            assert caught.value.__cause__ is error
            return
        with pytest.raises(type(error)) as caught:
            [event async for event in events]
        assert caught.value is error
    finally:
        current_turn_budget.reset(token)


# ---------------------------------------------------------------------------
# 8. Recovery reserving held work (agent.recovery)
# ---------------------------------------------------------------------------


def _refusing(error):
    async def reserve(*_args, **_kwargs):
        raise error
    return reserve


@pytest.mark.parametrize("kind", KINDS)
async def test_recovery_leaves_a_held_reserved_prompt_for_tail_repair(kind, monkeypatch):
    from agent import recovery
    from agent.driver import RecoveredDriver
    error = raised(kind)

    async def no(*_args, **_kwargs):
        return False

    async def valid(_record):
        return True, None, []

    monkeypatch.setattr("agent.subagent_runtime.activation_blocks_reserved_replay", no)
    monkeypatch.setattr("agent.subagent_runtime.activation_interrupt_pending", no)
    monkeypatch.setattr(recovery, "_trigger_state", valid)
    monkeypatch.setattr(recovery, "reserve_recovered_run", _refusing(error))
    record = RecoveredDriver(session_id="session", user_id="user", run_id="run", generation=1,
                             phase="reserved", trigger_message_id="message")
    if kind == "hold":
        assert await recovery.resume_reserved_prompts([record]) == ([], [record])
        return
    with pytest.raises(type(error)) as caught:
        await recovery.resume_reserved_prompts([record])
    assert caught.value is error


@pytest.mark.parametrize("kind", KINDS)
async def test_recovery_yields_a_held_subagent_activation(kind, monkeypatch):
    from agent import recovery
    error = raised(kind)
    abandoned = []
    claim = SimpleNamespace(child_session_id="child", user_id="user", child_trigger_message_id="message")

    async def ids():
        return ["activation"]

    async def claimed(_activation_id):
        return claim

    async def dispatchable(_claim):
        return True

    async def abandon(value):
        abandoned.append(value)

    for name, value in (("claimable_activation_ids", ids), ("claim_activation", claimed),
                        ("claim_is_dispatchable", dispatchable), ("abandon_claim", abandon)):
        monkeypatch.setattr(f"agent.subagent_runtime.{name}", value)
    monkeypatch.setattr(recovery, "reserve_run", _refusing(error))
    if kind == "hold":
        assert await recovery.resume_claimable_subagent_activations() == []
        assert abandoned == [claim]
        return
    with pytest.raises(type(error)) as caught:
        await recovery.resume_claimable_subagent_activations()
    assert caught.value is error and not abandoned


@pytest.mark.parametrize("kind", KINDS)
async def test_recovery_skips_a_held_unbound_task_child(kind, monkeypatch):
    from agent import recovery
    error = raised(kind)

    async def handoffs():
        return [SimpleNamespace(id="handoff", child_session_id="child", user_id="user",
                                child_trigger_message_id="message")]

    async def bind(*_args, **_kwargs):
        pytest.fail("a held child is not bound")

    monkeypatch.setattr("agent.task_handoff.unbound_task_handoffs", handoffs)
    monkeypatch.setattr("agent.task_handoff.bind_task_handoff_child", bind)
    monkeypatch.setattr(recovery, "reserve_run", _refusing(error))
    if kind == "hold":
        assert await recovery.resume_unbound_task_children() == []
        return
    with pytest.raises(type(error)) as caught:
        await recovery.resume_unbound_task_children()
    assert caught.value is error


# ---------------------------------------------------------------------------
# 9. Preparing the run's sandbox (agent.loop._start_run)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
async def test_a_refused_sandbox_preparation_continues_without_a_sandbox(kind, monkeypatch, ensure_test_db):
    from tests.unit.test_agent_loop_terminal_steps import _loop_config, _seed_session
    error = raised(kind)
    config = _loop_config()

    async def refused(*_args, **_kwargs):
        raise error

    async def not_held(*_args, **_kwargs):
        return None

    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr("sandbox.sandbox_manager.get_client", refused)
    monkeypatch.setattr("sandbox.entitlement.subscription_sandbox_enabled", lambda: False)
    monkeypatch.setattr("assistant.scheduling.task_hold", not_held)
    user_id, _, session_id, _, lease = await _seed_session(model=config.model, output_format=None)
    r = loop._Run(session_id, user_id, lease, None)
    r.abort = lease.abort
    try:
        if kind in CANDIDATE_CAUGHT:
            assert await loop._start_run(r) is True
            assert r.sandbox is None
            assert r.sandbox_error == {"code": "RESOURCE_PREPARATION_UNAVAILABLE", "detail": (
                "桌面控制权已变化，或准备操作结果尚未确认。请检查当前桌面状态后再发起新的执行。")}
            return
        with pytest.raises(type(error)) as caught:
            await loop._start_run(r)
        assert caught.value is error
    finally:
        from agent.driver import reset_current_lease
        if getattr(r, "lease_context", None) is not None:
            reset_current_lease(r.lease_context)
        await lease.release(session_status="idle")


# ---------------------------------------------------------------------------
# 10. Before a tool body (agent.hooks): a refusal goes back to the model as the tool's result
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", KINDS)
async def test_a_refused_assistant_action_is_given_back_to_the_model(kind, monkeypatch):
    error = raised(kind)

    async def authorize(_ctx, _tool_id, _args):
        raise error

    monkeypatch.setattr("assistant.runtime.authorize_assistant_tool", authorize)
    hooks = ToolHooks("session", "user")
    ctx = ToolContext(session_id="session", user_id="user")
    if kind in CANDIDATE_CAUGHT:
        result = await hooks._admit_call("tool", {}, ctx)
        assert (result.title, result.output, result.metadata) == (
            "Assistant action unavailable", str(error), {"blocked": True, "error_code": error.code})
        return
    with pytest.raises(type(error)) as caught:
        await hooks._admit_call("tool", {}, ctx)
    assert caught.value is error


@pytest.mark.parametrize("kind", [*KINDS, "ledger", "observation"])
async def test_a_refused_desktop_preparation_is_given_back_to_the_model(kind, monkeypatch):
    from agent.effect_ledger import EffectLedgerError
    if kind == "ledger":
        error = EffectLedgerError("The preparation outcome is unknown")
    elif kind == "observation":
        error = AssistantError(409, "RESOURCE_OBSERVATION_REQUIRED", "Read the screen first",
                               details=None)
        error.detail = {"reason": "stale", "observed_at": "now"}
    else:
        error = raised(kind)

    async def prepare(_ctx, _args, *, part_id):
        raise error

    async def passes(*_args, **_kwargs):
        return None

    monkeypatch.setattr("sandbox.resource_operation.prepare_desktop_tool", prepare)
    hooks = ToolHooks("session", "user")
    from sandbox.client import SandboxClient
    ctx = ToolContext(session_id="session", user_id="user", sandbox=SandboxClient("sandbox.invalid", 80, "test"))
    monkeypatch.setattr(ctx, "assert_dispatch_allowed", passes)
    monkeypatch.setattr(ctx, "assert_run_current", passes)

    async def body(_args, _ctx):
        pytest.fail("a refused desktop call never runs")

    if kind in {"budget", "other"}:
        with pytest.raises(type(error)) as caught:
            await hooks._prepare_execute_impl("computer", body, {}, ctx, part_id="part-1")
        assert caught.value is error
        return
    prepared = await hooks._prepare_execute_impl("computer", body, {}, ctx, part_id="part-1")
    result = prepared.blocked_result
    assert result.title == "Desktop operation unavailable"
    if kind == "observation":
        assert result.output == "Read the screen first"
        assert result.metadata == {"blocked": True, "error_code": "RESOURCE_OBSERVATION_REQUIRED",
                                   "observation_reason": "stale",
                                   "observation_detail": {"reason": "stale", "observed_at": "now"}}
    else:
        assert result.output == ("This call cannot use its original resource control. "
                                 "Read the current state before requesting a new operation.")
        assert result.metadata == {"blocked": True, "error_code": "RESOURCE_CONTROL_HELD"}
