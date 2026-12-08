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
            waiting = asyncio.create_task(ToolHooks(
                session_id="s1", user_id="u1", config_rules=[Rule(permission="bash", pattern="*", action="ask")],
            ).authorize_tool("bash", {"command": "deploy --dry-run"}, ctx=context("c1")))
    finally:
        runtime.current_run.reset(token)
    return waiting, await card(waiting)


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
    assert await apply_answers("s1", "u1") is not None
    events = [item for item in recording_spool.events() if item["type"].startswith("permission.")]
    assert [item["type"] for item in events] == ["permission.requested", "permission.resolved"]
    assert _under_the_call(events) and events[1]["data"]["decision"] == "once"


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
