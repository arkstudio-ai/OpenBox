"""Permission facts on the spool: policy decisions, and approval cards under the call that asked."""
import asyncio

import pytest

from agent.hooks import ToolHooks
from permission import permission as permissions
from permission.permission import Rule
from question import approvals, runtime
from question.continuation import apply_answers
from tests.unit.test_durable_approvals import _seed_owner, answer, call, card, context
from tests.unit.test_permission_monotonic import permission_database  # noqa: F401
from tests.unit.trajectory_producer_support import business_statements, recording_spool  # noqa: F401
from tests.support import runs
from trajectory import TraceContext, bind

ASKED = TraceContext("u1", "s1", turn_id="approval_turn", run_id="approval_run", call_id="approval_call")


@pytest.fixture(autouse=True)
def _fresh_grants(monkeypatch):
    monkeypatch.setattr(permissions, "_approved", {})
    monkeypatch.setattr(permissions, "_loaded_users", set())
    monkeypatch.setattr(approvals, "POLL_SECONDS", 0.02)


async def _asking():
    """A run's bash call under ``ASKED`` waiting on its approval card."""
    await _seed_owner()
    ticket = await runs.start_run("s1", "u1")
    await call("c1")
    token = runtime.current_run.set(ticket)
    try:
        with bind(ASKED):
            waiting = asyncio.create_task(_hooks().authorize_tool("bash", {"command": "deploy --dry-run"},
                                                                  ctx=context("c1")))
    finally:
        runtime.current_run.reset(token)
    return waiting, await card(waiting)


AGAIN = TraceContext("u1", "s1", turn_id="again_turn", run_id="again_run", call_id="again_call")


def _hooks():
    return ToolHooks(session_id="s1", user_id="u1", config_rules=[Rule(permission="bash", pattern="*", action="ask")])


def _permission_events(spool):
    return [item for item in spool.events() if item["type"].startswith("permission.")]


def _under_the_call(events):
    return all((item["session_id"], item["call_id"], item["run_id"]) == ("s1", "approval_call", "approval_run")
               for item in events)


async def test_a_live_answer_is_recorded_under_the_call_that_asked(recording_spool, permission_database):
    waiting, row = await _asking()
    await answer(row, approvals.REJECT)
    assert (await waiting).title == "Permission rejected"
    events = [item for item in recording_spool.events() if item["type"].startswith("permission.")]
    assert [item["type"] for item in events] == ["permission.requested", "permission.resolved"]
    assert _under_the_call(events)
    assert events[1]["data"]["decision"] == "reject" and events[1]["event_id"] == f"permission.resolved:{row.id}"


async def test_an_answer_applied_after_the_run_died_is_recorded_under_the_same_call(recording_spool,
                                                                                    permission_database):
    waiting, row = await _asking()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await runs.expire_lease()
    await runs.recover_expired()
    await answer(row, approvals.ONCE)
    generation = await apply_answers("s1", "u1")
    assert generation is not None
    events = _permission_events(recording_spool)
    # The lost waiter's request expired with it; the answer applied later resolves it (the last fact wins).
    assert [item["type"] for item in events] == ["permission.requested", "permission.expired", "permission.resolved"]
    assert events[1]["data"]["reason"] == "wait_cancelled"
    assert _under_the_call(events) and events[2]["data"]["decision"] == "once"
    # The resumed turn's same call runs on the card's grant: its own request, resolved by the grant.
    ticket = await runs.start_run("s1", "u1", expected_generation=generation)
    await call("c2")
    token = runtime.current_run.set(ticket)
    try:
        with bind(AGAIN):
            assert await _hooks().authorize_tool("bash", {"command": "deploy --dry-run"}, ctx=context("c2")) is None
    finally:
        runtime.current_run.reset(token)
    granted = _permission_events(recording_spool)[3:]
    assert [(item["type"], item["data"]["source_kind"]) for item in granted] == [
        ("permission.requested", "grant"), ("permission.resolved", "grant")]
    assert {item["data"]["granted_by"] for item in granted} == {row.id}
    assert {item["call_id"] for item in granted} == {"again_call"}
    assert granted[1]["data"]["decision"] == "once" and granted[1]["data"]["status"] == "completed"


async def test_a_card_a_new_message_supersedes_after_its_run_died_expires(recording_spool, permission_database):
    from session.session import create_user_message
    waiting, row = await _asking()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    await runs.expire_lease()
    await runs.recover_expired()
    await create_user_message("s1", "Never mind", user_id="u1")
    events = _permission_events(recording_spool)
    assert [(item["type"], item["data"].get("reason")) for item in events] == [
        ("permission.requested", None), ("permission.expired", "wait_cancelled"),
        ("permission.expired", "superseded")]
    assert _under_the_call(events)
    # The trace store keeps the first fact per id: the card's end must not collide with its wait's.
    assert [item["event_id"] for item in events[1:]] == [
        f"permission.expired:{row.id}:wait_cancelled", f"permission.expired:{row.id}"]


async def test_a_stop_expires_the_waiting_request(recording_spool, permission_database):
    waiting, row = await _asking()
    await runtime.cancel_session("s1", "u1")
    assert (await waiting).title == "Permission unavailable"
    events = _permission_events(recording_spool)
    assert [item["type"] for item in events] == ["permission.requested", "permission.expired"]
    assert events[1]["data"]["reason"] == "cancelled" and _under_the_call(events)


async def test_a_waiter_that_lost_its_lease_expires_its_request(recording_spool, permission_database, monkeypatch):
    monkeypatch.setattr(approvals, "POLL_SECONDS", 5)
    waiting, row = await _asking()
    await runs.expire_lease()
    await runs.recover_expired()
    await answer(row, approvals.ONCE)
    if row.id in approvals._wakers:
        # Without the bus's reply the waiter would sleep its whole poll.
        approvals._wakers[row.id].set()
    with pytest.raises(runtime.RunRevoked):
        await waiting
    events = _permission_events(recording_spool)
    assert [(item["type"], item["data"].get("reason")) for item in events] == [
        ("permission.requested", None), ("permission.expired", "run_revoked")]


async def test_a_decision_a_product_no_longer_verifies_expires_its_request(recording_spool, permission_database,
                                                                           monkeypatch):
    from question.question import QuestionGone

    async def unverified(*_args):
        # An assistant Task's binding changed under the answer (AssistantQuestions.verify_locked).
        raise QuestionGone("unverified")

    monkeypatch.setattr(approvals.ext, "verify_decisions_locked", unverified)
    waiting, row = await _asking()
    await answer(row, approvals.ONCE)
    assert (await waiting).title == "Permission unavailable"
    events = _permission_events(recording_spool)
    assert [(item["type"], item["data"].get("reason")) for item in events] == [
        ("permission.requested", None), ("permission.expired", "question_gone")]
    assert _under_the_call(events)


async def test_policy_decisions_are_recorded_without_any_database_transaction(recording_spool,
                                                                             business_statements):
    asked = TraceContext("u1", "s1", turn_id="turn", run_id="run", call_id="call-1")
    with bind(asked):
        await permissions.check("s1", "bash", ["ls"], input_data={"command": "ls"},
                                config_rules=[Rule(permission="bash", pattern="*", action="allow")], user_id="u1")
        with pytest.raises(permissions.PermissionDeniedError):
            await permissions.check("s1", "bash", ["rm -rf /"],
                                    config_rules=[Rule(permission="bash", pattern="*", action="deny")], user_id="u1")
    assert business_statements == []
    events = recording_spool.events()
    assert [(item["type"], item["data"]["source_kind"]) for item in events] == [
        ("permission.requested", "policy"), ("permission.resolved", "policy")] * 2
    assert [item["data"]["status"] for item in events if item["type"] == "permission.resolved"] == [
        "completed", "denied"]
    assert {item["call_id"] for item in events} == {"call-1"}
