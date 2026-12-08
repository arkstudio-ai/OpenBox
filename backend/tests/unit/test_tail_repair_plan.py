"""plan_tail_repair: which open turns tail repair closes, decided from a fold alone.

Events are built by hand; no database is involved. The writes that carry a
plan out are covered by the recovery and canonical-surface tests.
"""
import hashlib

import pytest

from session.event_fold import EVENT_SCHEMA_VERSION, AgentEventProjectionError, EventFold
from session.tail_repair import TailRepairPlan, plan_tail_repair


class Log:
    """An in-memory Session event log with the stored event shape."""

    def __init__(self, session_id="s1"):
        self.session_id = session_id
        self.events = []
        self.clock = 0

    def add(self, kind, payload, *, run=None, turn_id=None, message_id=None, part_id=None):
        sequence = len(self.events) + 1
        self.events.append({
            "id": f"e{sequence}",
            "session_id": self.session_id,
            "sequence": sequence,
            "event_key": f"k{sequence}",
            "kind": kind,
            "run_id": run[0] if run else None,
            "generation": run[1] if run else None,
            "turn_id": turn_id,
            "step_id": None,
            "message_id": message_id,
            "part_id": part_id,
            "tool_call_id": None,
            "payload": {"version": EVENT_SCHEMA_VERSION, **payload},
        })

    def stamp(self):
        self.clock += 1
        return f"2026-01-01T00:00:{self.clock:02d}+00:00"

    def message(self, message_id, role, *, kind="message.created", run=None, turn_id=None, **fields):
        state = {"id": message_id, "session_id": self.session_id, "role": role,
                 "created_at": fields.pop("created_at", None) or self.stamp(), **fields}
        self.add(kind, {"message": state}, run=run, turn_id=turn_id, message_id=message_id)
        return state

    def part(self, message_id, part_id, data, *, run=None, turn_id=None):
        state = {"id": part_id, "message_id": message_id, "session_id": self.session_id,
                 "type": data["type"], "data": data, "created_at": self.stamp()}
        self.add("part.created", {"part": state}, run=run, turn_id=turn_id,
                 message_id=message_id, part_id=part_id)

    def turn(self, run, turn_id, message_id):
        self.add("turn.started", {"message_id": message_id}, run=run, turn_id=turn_id, message_id=message_id)

    def fold(self):
        return EventFold.replay(self.events)


R1 = ("r1", 1)


def interrupted_turn(log, *, user="u1", run=R1):
    """A User whose run stopped mid-step: a running tool and no step-finish."""
    log.message(user, "user", agent="main", model="m")
    log.turn(run, user, user)
    log.message("a1", "assistant", run=run, turn_id=user, parent_id=user, agent="main")
    log.part("a1", "p1", {"type": "step-start", "step": 1}, run=run, turn_id=user)
    log.part("a1", "p2", {"type": "tool", "status": "running", "tool": "bash"}, run=run, turn_id=user)


def test_a_closed_turn_needs_no_repair():
    log = Log()
    log.message("u1", "user")
    log.turn(R1, "u1", "u1")
    log.message("a1", "assistant", run=R1, turn_id="u1", parent_id="u1", finish="stop")
    assert plan_tail_repair(log.fold()) == TailRepairPlan()


def test_an_interrupted_turn_is_closed_under_its_own_run():
    log = Log()
    interrupted_turn(log)
    plan = plan_tail_repair(log.fold(), current_run=("r2", 1))
    assert plan.anchor is None
    [turn] = plan.turns
    assert turn.last_user["id"] == "u1"
    assert turn.assistant_ids == ("a1",)
    assert turn.unfinished == frozenset({"a1"})
    assert (turn.run, turn.turn_id, turn.legacy) == (R1, "u1", False)
    assert (turn.reply, turn.reply_excluded) == (False, False)


def test_the_current_run_never_repairs_its_own_turn():
    log = Log()
    interrupted_turn(log)
    assert plan_tail_repair(log.fold(), current_run=R1).turns == ()


def test_target_user_limits_repair_to_that_turn():
    log = Log()
    interrupted_turn(log, user="u1")
    log.message("u2", "user")
    plan = plan_tail_repair(log.fold(), target_user_message_id="u2")
    assert [turn.last_user["id"] for turn in plan.turns] == ["u2"]


def test_a_user_without_any_run_gets_a_derived_legacy_run_and_a_reply():
    log = Log()
    log.message("u1", "user", agent="main", model="m")
    [turn] = plan_tail_repair(log.fold()).turns
    derived = "legacy-tail-" + hashlib.sha256(b"s1:u1").hexdigest()[:40]
    assert (turn.run, turn.turn_id, turn.legacy) == ((derived, 1), "u1", True)
    assert turn.assistant_ids == ()
    assert turn.reply is True


def test_a_reply_to_an_input_hidden_from_the_model_is_hidden_too():
    log = Log()
    log.message("u1", "user")
    log.turn(R1, "u1", "u1")
    log.add("surface.model_exclusion", {"message_ids": ["u1"], "reason": "attachment_failed"})
    [turn] = plan_tail_repair(log.fold()).turns
    assert (turn.reply, turn.reply_excluded) == (True, True)


def test_a_standalone_interruption_note_is_left_alone():
    log = Log()
    log.message("u1", "user", client_message_id="tabort:x")
    assert plan_tail_repair(log.fold()).turns == ()


def test_a_running_driver_anchors_its_unstarted_trigger():
    log = Log()
    log.message("u1", "user")
    plan = plan_tail_repair(log.fold(), current_run=("r2", 1), current_trigger_message_id="u1")
    assert plan == TailRepairPlan(anchor=("u1", "u1"))


def test_a_driver_trigger_must_be_a_user():
    log = Log()
    log.message("u1", "user")
    log.message("a1", "assistant", parent_id="u1", finish="stop")
    with pytest.raises(AgentEventProjectionError, match="Driver trigger has no User Message"):
        plan_tail_repair(log.fold(), current_run=("r2", 1), current_trigger_message_id="a1")


def test_an_assistant_tail_without_a_user_fails_closed_unless_recovering():
    log = Log()
    log.message("a1", "assistant", agent="main", model="m")
    log.part("a1", "p1", {"type": "tool", "status": "pending", "tool": "bash"})
    with pytest.raises(AgentEventProjectionError, match="no User turn anchor"):
        plan_tail_repair(log.fold())
    [turn] = plan_tail_repair(log.fold(), allow_unanchored_assistant=True).turns
    assert (turn.run, turn.legacy, turn.reply) == (None, False, False)
    assert turn.assistant_ids == ("a1",)


def test_a_question_resume_keeps_one_logical_turn_across_runs():
    log = Log()
    interrupted_turn(log, run=R1)
    r2 = ("r2", 1)
    log.turn(r2, "u1", "u1")
    log.message("a2", "assistant", run=r2, turn_id="u1", parent_id="u1")
    [turn] = plan_tail_repair(log.fold(), current_run=("r3", 1)).turns
    assert turn.assistant_ids == ("a1", "a2")
    assert (turn.run, turn.turn_id) == (r2, "u1")
    assert turn.unfinished == frozenset({"a1", "a2"})


def test_planning_leaves_the_fold_unchanged():
    log = Log()
    interrupted_turn(log)
    fold = log.fold()
    before = (fold.public_surface(), fold.turn_index())
    plan_tail_repair(fold, current_run=("r2", 1), current_trigger_message_id="u1")
    assert (fold.public_surface(), fold.turn_index()) == before
