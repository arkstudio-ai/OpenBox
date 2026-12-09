"""The kernel side of typed outcomes, hold checks, run participants and turn hooks.

Contracts in docs/kernel-refactor/plugin-interfaces.md: registration order,
first answer wins where an answer is asked for, every participant runs where
work is done, nothing happens without a registration, names are unique.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent import extensions as ext
from agent.extensions import Claim, HoldPoint, Outcome, Refusal, StepRefused


class _Classifier:
    def __init__(self, name, answers):
        self.name, self.answers = name, answers

    def classify(self, error):
        return self.answers.get(type(error))


class _Spent(Exception):
    pass


def test_the_first_classifier_that_knows_an_exception_names_its_outcome():
    registry = ext.KernelExtensions()
    first = Refusal(Outcome.END_TURN, "SPENT", "spent", plugin="first")
    registry.add_turn_hook(_Classifier("first", {_Spent: first}))
    registry.add_turn_hook(_Classifier("second", {_Spent: Refusal(Outcome.ABORT, "X", "x"),
                                                           KeyError: Refusal(Outcome.FAIL_STEP, "K", "k")}))
    with ext.use(registry):
        assert ext.refusal_of(_Spent()) is first
        assert ext.outcome_of(KeyError()) is Outcome.FAIL_STEP
        assert ext.outcome_of(ValueError()) is None
        # END_TURN always reaches the loop: a site closing its own work never absorbs it.
        assert ext.refused(_Spent()) is None
        assert ext.refused(KeyError()).code == "K"


def test_the_kernel_reads_its_own_step_refusal_without_any_plugin():
    with ext.use(ext.KernelExtensions()):
        refusal = ext.refusal_of(StepRefused("COMPACTION_FAILED", "Too large"))
        assert (refusal.outcome, refusal.code, refusal.message, refusal.plugin) == (
            Outcome.FAIL_STEP, "COMPACTION_FAILED", "Too large", "kernel")
        assert ext.refused(StepRefused("C", "m")) is not None


def test_without_a_plugin_no_exception_has_an_outcome_and_nothing_is_held():
    from assistant.scheduling import TaskHold, TaskSchedulingHeld
    with ext.use(ext.KernelExtensions()):
        assert ext.refusal_of(TaskSchedulingHeld(TaskHold("task", "paused", 1))) is None


def test_a_tool_card_error_defaults_to_the_message():
    refusal = Refusal(Outcome.ABORT, "HELD", "Held", not_started="Before")
    assert (refusal.tool_error(False), refusal.tool_error(True)) == ("Before", "Held")
    assert Outcome.ABORT in ext.REFUSALS and Outcome.END_TURN not in ext.REFUSALS


class _Hold:
    def __init__(self, name, log, hold=None):
        self.name, self.log, self.hold = name, log, hold

    async def held_locked(self, db, session, point, *, lock=False, claims=()):
        self.log.append((self.name, "held_locked", db, session, point, lock, claims))
        return self.hold

    async def require_locked(self, db, session, point, *, lock=False, claims=()):
        self.log.append((self.name, "require_locked", db, session, point, lock, claims))
        if self.hold is not None:
            raise RuntimeError(f"{self.name} holds")

    async def held(self, session_id, user_id, point):
        self.log.append((self.name, "held", session_id, user_id, point))
        return self.hold

    async def require(self, session_id, user_id, point, *, abort=None):
        self.log.append((self.name, "require", session_id, user_id, point))
        if self.hold is not None:
            abort.set()
            raise RuntimeError(f"{self.name} holds")


async def test_hold_checks_run_in_order_and_the_first_hold_stops_the_rest():
    import asyncio
    log = []
    registry = ext.KernelExtensions()
    registry.add_hold_check(_Hold("free", log))
    registry.add_hold_check(_Hold("held", log, hold="paused"))
    registry.add_hold_check(_Hold("never", log, hold="later"))
    claims = [Claim("plugin", "resume", "c1")]
    abort = asyncio.Event()
    with ext.use(registry):
        assert await ext.hold_locked("db", "session", HoldPoint.INPUT_CLAIM, lock=True, claims=claims) == "paused"
        with pytest.raises(RuntimeError, match="held holds"):
            await ext.require_unheld_locked("db", "session", HoldPoint.RUN_RESERVE, lock=True, claims=claims)
        assert await ext.hold_of("s", "u", HoldPoint.STEP) == "paused"
        with pytest.raises(RuntimeError, match="held holds"):
            await ext.require_unheld("s", "u", HoldPoint.MODEL_REQUEST, abort=abort)
    assert abort.is_set()
    names = [(entry[0], entry[1]) for entry in log]
    assert names == [(name, call) for call in ("held_locked", "require_locked", "held", "require")
                     for name in ("free", "held")]
    # The claims arrive as a tuple, the lock flag and the db unchanged.
    assert log[0][2:] == ("db", "session", HoldPoint.INPUT_CLAIM, True, (Claim("plugin", "resume", "c1"),))


async def test_nothing_is_held_without_a_hold_check():
    with ext.use(ext.KernelExtensions()):
        assert await ext.hold_locked("db", "session", HoldPoint.RUN_RESERVE) is None
        assert await ext.hold_of("s", "u", HoldPoint.HEARTBEAT) is None
        await ext.require_unheld_locked("db", "session", HoldPoint.CHECKPOINT)
        await ext.require_unheld("s", "u", HoldPoint.MODEL_REQUEST)


async def test_every_run_participant_runs_in_registration_order():
    log = []

    class _Participant:
        def __init__(self, name):
            self.name = name

        async def reserved_locked(self, db, session, state, claims):
            log.append((self.name, "reserved", db, claims))

        async def recovered_locked(self, db, session, state, record):
            log.append((self.name, "recovered", db, record))

        async def released_locked(self, db, session, ending_run):
            log.append((self.name, "released", db, dict(ending_run)))

    registry = ext.KernelExtensions()
    registry.add_run_participant(_Participant("a"))
    registry.add_run_participant(_Participant("b"))
    with ext.use(registry):
        await ext.run_reserved_locked("db", "session", "state", [Claim("p", "k")])
        await ext.run_recovered_locked("db", "session", "state", "record")
        await ext.run_released_locked("db", "session", {"run_id": "r", "generation": 2})
    assert [entry[:2] for entry in log] == [("a", "reserved"), ("b", "reserved"), ("a", "recovered"),
                                           ("b", "recovered"), ("a", "released"), ("b", "released")]
    assert log[0][3] == (Claim("p", "k"),)


async def test_a_run_participant_defines_only_the_methods_it_needs():
    """One interface for the driver's reservation hooks, the run read and the stop of a run."""
    log = []

    class _Stub(ext.RunParticipant):
        name = "stub"

        async def released_locked(self, db, session, ending_run):
            log.append(("released", dict(ending_run)))

    registry = ext.KernelExtensions()
    registry.add_run_participant(SimpleNamespace(name="none"))
    registry.add_run_participant(_Stub())
    with ext.use(registry):
        await ext.run_reserved_locked("db", "session", "state", ())
        await ext.run_recovered_locked("db", "session", "state", "record")
        await ext.run_released_locked("db", "session", {"run_id": "r"})
        await ext.run_cancel_requested_locked("db", "session", expected_run_id="r")
        assert await ext.read_run_continuation("db", "s", "r", 1) is None
    assert log == [("released", {"run_id": "r"})]


async def test_every_observer_is_told_a_fact_and_a_failing_one_never_stops_the_rest():
    """observe: a run's end and an approval's wait are told after they are durable; a notice never fails them."""
    log = []

    class _Fails:
        name = "fails"

        async def observe(self, fact):
            log.append(("fails", type(fact).__name__))
            raise RuntimeError("push unavailable")

    class _Notices:
        name = "notices"

        async def observe(self, fact):
            log.append(("notices", fact))

    registry = ext.KernelExtensions()
    registry.add_turn_hook(SimpleNamespace(name="chooses", agent_for_turn=_no_agent))
    registry.add_turn_hook(_Fails())
    registry.add_turn_hook(_Notices())
    ticket = SimpleNamespace(session_id="s")
    with ext.use(registry):
        await ext.observe(ext.RunFinished(ticket, failed=True))
        await ext.observe(ext.RunFinished(ticket, failed=False))
    assert log == [("fails", "RunFinished"), ("notices", ext.RunFinished(ticket, failed=True)),
                   ("fails", "RunFinished"), ("notices", ext.RunFinished(ticket, failed=False))]
    with ext.use(ext.KernelExtensions()):
        await ext.observe(ext.RunFinished(ticket, failed=False))


async def test_run_continuation_requires_one_unambiguous_lookup(monkeypatch):
    registry = ext.KernelExtensions()
    binding = ext.RunContinuation("original-command", "original-input", "continue")

    class Reader:
        def __init__(self, name, result):
            self.name = name
            self.result = result

        async def read_continuation(self, db, session_id, run_id, generation):
            assert (db, session_id, run_id, generation) == ("caller-db", "session", "run", 2)
            return self.result

    first = Reader("first", binding)
    second = Reader("second", None)
    registry.add_run_participant(first)
    registry.add_run_participant(second)
    with ext.use(registry):
        assert await ext.read_run_continuation("caller-db", "session", "run", 2) == binding
        second.result = binding
        with pytest.raises(RuntimeError, match="Multiple run participants"):
            await ext.read_run_continuation("caller-db", "session", "run", 2)

        async def unavailable(*args):
            raise OSError("lookup failed")

        monkeypatch.setattr(second, "read_continuation", unavailable)
        with pytest.raises(OSError, match="lookup failed"):
            await ext.read_run_continuation("caller-db", "session", "run", 2)


async def test_the_first_agent_choice_and_the_first_reminder_win():
    class _Choice:
        def __init__(self, name, agent):
            self.name, self.agent = name, agent

        async def agent_for_turn(self, session, user_message_id):
            return self.agent

    class _Reminder:
        def __init__(self, name, text):
            self.name, self.text = name, text

        async def reminder(self, reply):
            return self.text

    registry = ext.KernelExtensions()
    registry.add_turn_hook(_Choice("none", None))
    registry.add_turn_hook(_Choice("plan", "plan"))
    registry.add_turn_hook(_Choice("build", "build"))
    registry.add_turn_hook(_Reminder("no_reminder", None))
    registry.add_turn_hook(_Reminder("first", "Do it now"))
    reply = ext.StoppedReply(ctx=None, session_kind="normal", session_id="s", user_id="u", text="later",
                             message_ids=set())
    with ext.use(registry):
        assert await ext.choose_agent(SimpleNamespace(), "m") == "plan"
        assert await ext.follow_through_reminder(reply) == "Do it now"
    with ext.use(ext.KernelExtensions()):
        assert await ext.choose_agent(SimpleNamespace(), "m") is None
        assert await ext.follow_through_reminder(reply) is None


async def _no_agent(session, user_message_id):
    return None


async def _no_reminder(reply):
    return None


@pytest.mark.parametrize("method, item", [
    ("add_turn_hook", _Classifier("same", {})),
    ("add_hold_check", _Hold("same", [])),
    ("add_run_participant", SimpleNamespace(name="same")),
    ("add_turn_hook", SimpleNamespace(name="same", agent_for_turn=_no_agent, reminder=_no_reminder)),
])
def test_names_are_unique_and_the_registry_seals(method, item):
    registry = ext.KernelExtensions()
    getattr(registry, method)(item)
    with pytest.raises(ValueError):
        getattr(registry, method)(item)
    registry.seal()
    with pytest.raises(RuntimeError):
        getattr(registry, method)(SimpleNamespace(name="other"))


def test_the_assistant_registers_one_of_each_in_the_production_registry(kernel_extensions):
    registry = kernel_extensions
    assert [item.name for item in registry.hold_checks] == ["assistant.scheduling"]
    # One RunParticipant interface: the interaction's report stop follows it.
    assert [item.name for item in registry.run_participants] == ["assistant.control", "assistant.report_stop"]
    # One TurnHook interface, in registration order; only observe has two implementers
    # (scheduled results appended once a turn no run holds closed, and the run-end notices).
    from agent.extensions.registry import _entry
    assert [(item.name, _entry("turn_hooks", item.name, item)[2]) for item in registry.turn_hooks] == [
        ("cron.pending_results", ("stopping", "observe")),
        ("assistant", ("classify",)), ("assistant.plans", ("agent_for_turn",)),
        ("assistant.follow_through", ("reminder",)), ("notifications.turns", ("observe",))]
