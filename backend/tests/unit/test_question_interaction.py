"""The interaction interfaces: who registers what, where the kernel calls each hook, and the kernel alone."""
import pytest

import main
from agent import extensions as ext
from db.models.part import Part
from db.models.question import QuestionCheckpoint, SessionExecution
from question import question as q, runtime
from question.continuation import apply_answers, resume_main_through_inbox
from tests.unit.test_durable_questions import checkpoint, read, state  # noqa: F401


def _shape(registry):
    return ([item.name for item in registry.question_interactions], [item.name for item in registry.answer_extras],
            [item.name for item in registry.run_participants],
            [item.name for item in registry.approval_interactions])


def test_the_entry_point_the_tests_and_the_eval_register_the_same_interactions(kernel_extensions):
    from tests.manual.agent_behavior_eval import eval_extensions
    expected = (["assistant.requests", "video.review_quote", "notifications.questions"], ["placement_project_name"],
                # One RunParticipant interface: the driver's reservation hooks (outcomes) come first.
                # The run and approval notices observe (TurnHook.observe).
                ["assistant.control", "assistant.report_stop"],
                ["assistant.permission_requests"])
    assert _shape(main._build_kernel_extensions(None)) == expected
    assert _shape(kernel_extensions) == expected
    assert _shape(eval_extensions()) == expected


def test_names_are_unique_and_the_registry_seals():
    registry = ext.KernelExtensions()
    registry.add_question_interaction(type("A", (), {"name": "a"})())
    with pytest.raises(ValueError, match="already registered"):
        registry.add_question_interaction(type("A", (), {"name": "a"})())
    registry.seal()
    with pytest.raises(RuntimeError):
        registry.add_answer_extra(type("E", (), {"name": "e"})())


async def test_a_protocol_stub_is_not_an_implementation():
    class OnlyVisible(ext.QuestionInteraction):
        name = "only.visible"

        async def visible(self, db, row):
            return True

    registry = ext.KernelExtensions()
    registry.add_question_interaction(OnlyVisible())
    with ext.use(registry):
        assert await ext.question_visible(None, None) is True
        assert ext.detached_keeper(None, None) is None           # the stub would have said None too
        assert await ext.question_reply_owned_locked(None, None) is False
        assert await ext.verify_decisions_locked(None, None, None, None) == ()


class Recorder:
    """Every hook the kernel calls on a plain question, in order."""

    name = "recorder"

    def __init__(self):
        self.calls = []

    async def bind_locked(self, db, session, execution, row):
        self.calls.append(("bind", row.status))
        return {"recorder": {"bound": True}}

    async def waiting_locked(self, db, session, row):
        self.calls.append(("waiting", session.status))

    async def changed_locked(self, db, row, event):
        self.calls.append(("changed", event))

    async def check_read(self, db, row):
        self.calls.append(("check_read",))

    async def visible(self, db, row):
        self.calls.append(("visible",))
        return True

    async def take_reply(self, row, *, answers, attachments, **binding):
        self.calls.append(("take_reply", answers, binding))
        return None

    async def owns_reply_locked(self, db, row):
        self.calls.append(("owns_reply",))
        return False

    async def resolved_locked(self, db, row):
        self.calls.append(("resolved", row.status))

    async def invalidated_locked(self, db, row):
        self.calls.append(("invalidated", row.status))

    async def superseded_locked(self, db, session, execution, row):
        self.calls.append(("superseded",))
        return False

    async def verify_locked(self, db, session, execution, row):
        self.calls.append(("verify", row.status))
        return ext.RecordedDecision(command_id="c1", reply_id="r1", origin="human_card", record="record")

    async def applied_locked(self, db, row, decision):
        self.calls.append(("applied", row.applied, decision.record))

    async def apply_failed_locked(self, db, row, error_code):
        self.calls.append(("apply_failed", error_code))
        return False

    def resumes_through_inbox(self, session):
        self.calls.append(("resumes",))
        return False

    async def queue_resume_locked(self, db, session, execution, generation):
        self.calls.append(("queue_resume", generation))


class HoldRecorder:
    """The answer-time hold check (HoldPoint.ANSWER_APPLY), recorded into the same call list."""

    name = "hold.recorder"

    def __init__(self, calls, hold=None):
        self.calls, self.hold = calls, hold

    async def held_locked(self, db, session, point, *, lock=False, claims=()):
        self.calls.append(("hold", point, lock, db.in_transaction()))
        return self.hold

    async def require_locked(self, db, session, point, *, lock=False, claims=()):
        return None

    async def held(self, session_id, user_id, point):
        return None

    async def require(self, session_id, user_id, point, *, abort=None):
        return None


async def test_each_hook_runs_at_its_point_of_a_plain_question(state):
    recorder = Recorder()
    registry = ext.KernelExtensions()
    registry.add_question_interaction(recorder)
    registry.add_hold_check(HoldRecorder(recorder.calls))
    with ext.use(registry):
        request_id = await checkpoint()
        row = await read(QuestionCheckpoint, request_id)
        assert row.continuation["recorder"] == {"bound": True}
        assert recorder.calls == [("bind", "pending"), ("changed", "question.asked"), ("waiting", "waiting_input")]
        recorder.calls.clear()
        assert [r.id for r in await q.list_pending("u1")] == [request_id]
        await q.get_request(request_id, "u1")
        assert recorder.calls == [("visible",), ("check_read",)]
        recorder.calls.clear()
        await q.reply(request_id, [["Yes"]], "u1", reply_id="opaque")
        assert recorder.calls == [("check_read",), ("take_reply", [["Yes"]], {"reply_id": "opaque"}),
                                  ("owns_reply",), ("changed", "question.resolved"), ("resolved", "answered")]
        recorder.calls.clear()
        assert await apply_answers("s1", "u1") == 0
        # The answer-time hold is a hold check at ANSWER_APPLY, in the apply transaction, before any row.
        assert recorder.calls == [("hold", ext.HoldPoint.ANSWER_APPLY, True, True), ("verify", "answered"),
                                  ("applied", True, "record")]
        part = await read(Part, "p1")
        assert part.data["metadata"]["reply_ref"] == {"command_id": "c1", "reply_id": "r1",
                                                      "request_id": request_id, "origin": "human_card"}
        recorder.calls.clear()
        assert await resume_main_through_inbox("s1", "u1", 0) is False
        assert recorder.calls == [("resumes",)]


async def test_a_new_turn_asks_before_it_supersedes_and_a_cancel_does_not(state):
    recorder = Recorder()
    registry = ext.KernelExtensions()
    registry.add_question_interaction(recorder)
    with ext.use(registry):
        first = await checkpoint()
        recorder.calls.clear()
        async with runtime.transaction("s1", "u1", fence=False) as (db, _session, execution):
            await runtime.invalidate_locked(db, execution)
        assert recorder.calls == [("superseded",), ("invalidated", "pending"), ("changed", "question.cancelled")]
        assert (await read(QuestionCheckpoint, first)).status == "superseded"
        await checkpoint(part_id="p2")
        recorder.calls.clear()
        await runtime.cancel_session("s1", "u1")
        assert recorder.calls == [("invalidated", "pending"), ("changed", "question.cancelled")]


async def test_a_held_answer_stays_saved_and_pending(state):
    calls = []
    registry = ext.KernelExtensions()
    registry.add_hold_check(HoldRecorder(calls, hold="paused"))
    with ext.use(registry):
        request_id = await checkpoint()
        await q.reply(request_id, [["Yes"]], "u1")
        assert await apply_answers("s1", "u1") is None
    assert calls == [("hold", ext.HoldPoint.ANSWER_APPLY, True, True)]
    assert not (await read(QuestionCheckpoint, request_id)).applied
    assert (await read(SessionExecution, "s1")).resume_pending


async def test_the_kernel_alone_asks_answers_and_applies(state):
    with ext.use(ext.KernelExtensions()):
        request_id = await checkpoint()
        assert [r.id for r in await q.list_pending("u1")] == [request_id]
        # A reply keyword no product registered is left to the takeover hooks; none is registered.
        await q.reply(request_id, [["Yes"]], "u1", placement_project_name="ignored")
        assert await apply_answers("s1", "u1") == 0
        assert await resume_main_through_inbox("s1", "u1", 0) is False
    row = await read(QuestionCheckpoint, request_id)
    assert row.applied and "assistant_request" not in row.continuation


@pytest.mark.parametrize("state, deferred", [
    ("paused", True), ("resuming", True), ("canceled", False), ("unavailable", False), ("continuation_expired", False),
])
async def test_the_assistant_holds_saved_answers_only_while_its_task_is_paused(state, deferred, monkeypatch):
    """TaskHoldCheck at ANSWER_APPLY: the same lookup the answer-time hold made (lock=True, no exemption)."""
    from assistant.plugin import TaskHoldCheck
    from assistant.scheduling import TaskHold
    asked = []
    hold = TaskHold("task-1", state, 3)

    async def held_task_locked(db, session, *, lock=False, resume_command_id=None, replacing_continuation=False):
        asked.append((db, session, lock, resume_command_id))
        return hold

    monkeypatch.setattr("assistant.scheduling.held_task_locked", held_task_locked)
    check = TaskHoldCheck()
    found = await check.held_locked("db", "session", ext.HoldPoint.ANSWER_APPLY, lock=True)
    assert found is (hold if deferred else None)
    # Every other point still sees the hold whatever its state.
    assert await check.held_locked("db", "session", ext.HoldPoint.INPUT_CLAIM, lock=True) is hold
    assert asked == [("db", "session", True, None)] * 2


@pytest.mark.parametrize("closes", [False, True])
async def test_an_interactive_stop_asks_the_run_participants_after_its_abort_request(state, closes, monkeypatch):
    """``driver.request_abort(reason="user_stop")``: the cancel hook runs in the stop's transaction.

    It runs after the abort request was written, with no run named (the
    Session's current run). A participant that closed the run returns its id,
    and the driver then cancels the run's questions, revokes it and sets the
    Session idle in that transaction; otherwise the driver only records the stop.
    """
    from sqlalchemy import select
    from agent import driver
    from db.models.agent_driver import AgentDriverState
    from db.models.session import Session
    calls, revoked = [], []

    class Stop:
        name = "stop"

        async def cancel_requested_locked(self, db, session, *, expected_run_id):
            row = await db.scalar(select(AgentDriverState).where(AgentDriverState.session_id == session.id))
            calls.append((db.in_transaction(), session.id, expected_run_id, row.abort_requested_at is not None))
            return row.run_id if closes else None

    monkeypatch.setattr(runtime, "revoke", lambda run_id, status: revoked.append((run_id, status)))
    registry = ext.KernelExtensions()
    registry.add_run_participant(Stop())
    with ext.use(registry):
        lease = await driver.reserve_run("s1", "u1")
        try:
            async with runtime.transaction("s1", "u1", fence=False) as (_db, session, _execution):
                session.status = "busy"
            assert await driver.request_abort("s1", "u1", reason="user_stop")
            status = (await read(Session, "s1")).status
        finally:
            await lease.release()
    assert calls == [(True, "s1", None, True)]
    assert revoked == ([(lease.run_id, "cancelled")] if closes else [])
    assert status == ("idle" if closes else "busy")


@pytest.mark.parametrize("kind, expected_run_id, stopped, result, reads", [
    ("normal", None, True, None, 0),           # not the assistant: no statement at all
    ("assistant", None, True, "current", 1),   # the driver's interactive stop: the current run, read once
    ("assistant", None, False, None, 1),
    ("assistant", "run-1", True, "run-1", 0),  # an exact stop (cancel_session or a fenced abort)
])
async def test_the_assistant_closes_only_its_own_report_run(kind, expected_run_id, stopped, result, reads,
                                                           monkeypatch):
    from types import SimpleNamespace
    from assistant.interaction import AssistantRuns
    stops = []

    class Db:
        scalars = 0

        async def scalar(self, _statement):
            Db.scalars += 1
            return "current"

    async def stop_report_locked(db, main, *, expected_run_id):
        stops.append(expected_run_id)
        return stopped

    monkeypatch.setattr("assistant.report_stop.stop_report_locked", stop_report_locked)
    session = SimpleNamespace(id="s1", kind=kind)
    assert await AssistantRuns().cancel_requested_locked(Db(), session, expected_run_id=expected_run_id) == result
    assert Db.scalars == reads
    assert stops == ([] if kind != "assistant" else [expected_run_id or "current"])
