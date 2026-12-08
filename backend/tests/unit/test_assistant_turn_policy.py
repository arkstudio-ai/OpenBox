"""The two places where the assistant decides for the loop: which agent a turn runs, one more step.

``assistant.plans.agent_for_turn`` replaces the agent a turn's user message
names (an applied plan decision switches mode without a new human turn);
``assistant.follow_through`` gives a reply that promised later work one
corrective step. These tests pin how the loop consults them, so that making
them registered policies (docs/kernel-refactor/plugin-interfaces.md) keeps
the same calls, in the same order, with the same effect.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent import loop
from assistant import follow_through


def _agent_run(*, kind="normal", agent="build"):
    from tests.unit.test_agent_loop_terminal_steps import _loop_config
    r = loop._Run("session", "user", SimpleNamespace(run_id="run", generation=1), None)
    r.session = SimpleNamespace(id="session", kind=kind, agent=agent, parent_id=None, title="Named",
                                memory_policy=None)
    # Set in _start_run (session kind merge): what the session's kind decides.
    from agent.extensions import session_kind
    r.kind_policy = session_kind(r.session)
    r.main_budget = None
    r.last_user = SimpleNamespace(id="message-1", agent=agent, model=None)
    r.config = _loop_config()
    # Set in _start_run: no chat router keeps the conversation on the product route.
    r.chat_route = None
    r.context_runs = ()
    r.model_id = r.config.model
    r.step = 0
    r.step_trace_scope = None
    r.run_trace = None
    r.run_fence = ("session", "run", 1)
    return r, loop._StepRequest(loop._StepInputs(None, []))


@pytest.mark.parametrize("chosen", [None, "plan"])
async def test_the_turn_s_agent_is_the_one_the_assistant_chose(chosen, monkeypatch):
    asked, updated = [], []

    async def agent_for_turn(session, user_message_id):
        asked.append((session.id, user_message_id))
        return chosen

    async def update_session(session_id, **fields):
        updated.append((session_id, fields))

    async def reloaded(session_id, **_kwargs):
        return SimpleNamespace(id=session_id, kind="normal", agent=chosen, parent_id=None, title="Named",
                               memory_policy=None)

    monkeypatch.setattr("assistant.plans.agent_for_turn", agent_for_turn)
    monkeypatch.setattr(loop, "update_session", update_session)
    monkeypatch.setattr(loop, "get_session", reloaded)
    monkeypatch.setattr(loop.bus, "publish", lambda *_args, **_kwargs: None)
    r, request = _agent_run()
    assert await loop._resolve_step_agent(r, request) is None
    assert asked == [("session", "message-1")]
    if chosen is None:
        assert request.agent.name == "build" and updated == []
    else:
        assert request.agent.name == "plan" and request.agent.definition.name == "plan"
        assert updated == [("session", {"user_id": "user", "agent": "plan", "run_fence": ("session", "run", 1)})]


CHECKS = ("unfinished_revision", "unfinished_batch", "unverified_publication", "handover_failed",
          "needs_another_step")


def _reply_run(*, mode):
    r = loop._Run("session", "user", SimpleNamespace(), None)
    reply = loop._StepReply("stop")
    r.follow_through_nudge = None
    provider_step = loop._ProviderStep(result=loop.StepResult(loop.StepOutcome.CONTINUE, text="I will retry it later."))
    r.step = 1
    r.main_budget = None
    r.abort = SimpleNamespace(is_set=lambda: False)
    r.ctx = SimpleNamespace(session_id="session")
    r.run_message_ids = {"assistant-1"}
    r.session = SimpleNamespace(kind="assistant" if mode else "normal")
    r.session_id, r.user_id = "session", "user"
    provider_step.assistant_info = SimpleNamespace(finish=None, tokens=None)
    provider_step.result.usage = {"input": 1, "output": 1, "total": 2}
    r.run_fence = None
    from agent.context.stall import ContextStallDetector
    r.context_stall = ContextStallDetector()
    request = loop._StepRequest()
    request.agent.definition = SimpleNamespace(max_steps=10)
    request.tools.assistant_view = None if mode is None else {"mode": mode}
    return r, request, provider_step, reply


@pytest.mark.parametrize("mode", [None, "ordinary", "report_only"])
@pytest.mark.parametrize("answer", [None, *CHECKS])
async def test_a_reply_gets_one_corrective_step_from_the_first_check_that_asks_for_it(mode, answer, monkeypatch):
    asked = []

    def check(name):
        async def run(*args, **kwargs):
            asked.append((name, args, kwargs))
            if name != answer:
                return None if name not in {"handover_failed", "needs_another_step"} else False
            return True if name in {"handover_failed", "needs_another_step"} else f"reminder from {name}"
        return run

    async def saved(*_args, **_kwargs):
        return None

    for name in CHECKS:
        monkeypatch.setattr(follow_through, name, check(name))
    monkeypatch.setattr(loop, "update_message_info", saved)
    r, request, provider_step, reply = _reply_run(mode=mode)
    await loop._record_step_reply(r, request, provider_step, reply)
    order = [name for name in CHECKS if mode == "ordinary" or name not in {"unfinished_revision", "unfinished_batch"}]
    stop = order.index(answer) + 1 if answer in order else len(order)
    assert [name for name, _, _ in asked] == order[:stop]
    for name, args, kwargs in asked:
        if name in {"handover_failed", "needs_another_step"}:
            assert args == () and kwargs == {"session_kind": r.session.kind, "text": provider_step.result.text,
                                             "session_id": "session", "user_id": "user",
                                             "message_ids": {"assistant-1"}}
        else:
            assert args == (r.ctx, {"assistant-1"}) and kwargs == {}
    if answer not in order:
        assert r.follow_through_nudge is None and reply.continue_reply is False
        return
    reminder = {"handover_failed": follow_through.HANDOVER_REMINDER,
                "needs_another_step": follow_through.REMINDER}.get(answer, f"reminder from {answer}")
    assert r.follow_through_nudge == (1, reminder) and reply.continue_reply is True


@pytest.mark.parametrize("blocked", ["nudged", "aborted", "no_text", "last_step", "request_limit", "not_stop"])
async def test_no_corrective_step_is_considered_when_the_loop_would_not_take_one(blocked, monkeypatch):
    asked = []

    async def check(*args, **kwargs):
        asked.append(True)
        return "reminder"

    async def saved(*_args, **_kwargs):
        return None

    for name in CHECKS:
        monkeypatch.setattr(follow_through, name, check)
    monkeypatch.setattr(loop, "update_message_info", saved)
    r, request, provider_step, reply = _reply_run(mode="ordinary")
    if blocked == "nudged":
        r.follow_through_nudge = (0, "earlier")
    elif blocked == "aborted":
        r.abort = SimpleNamespace(is_set=lambda: True)
    elif blocked == "no_text":
        provider_step.result.text = "  "
    elif blocked == "last_step":
        r.step = 10
    elif blocked == "request_limit":
        class _Budget:
            limits = {"model_requests": 2}
            error = None

            def check(self):
                return None

            async def close(self):
                return None
        r.main_budget = _Budget()
    else:
        reply.finish_reason = "tool_calls"
    await loop._record_step_reply(r, request, provider_step, reply)
    assert asked == [] and reply.continue_reply is False
