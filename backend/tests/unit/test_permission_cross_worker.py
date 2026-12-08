"""An "always" approval stored by one worker answers in every worker (``permission.granted``).

The answer itself crosses workers as a question card row (test_durable_approvals.py,
``test_an_answer_saved_by_another_worker_is_applied_by_the_waiter_only``); only the
grant cache travels on the bus.
"""
import pytest

import permission.permission as permission_mod
from bus.events import PERMISSION_GRANTED
from permission.permission import Rule

GRANT = Rule(permission="bash", pattern="*", action="allow")


@pytest.fixture(autouse=True)
def _fresh_caches():
    permission_mod._approved.clear()
    permission_mod._loaded_users.clear()
    yield
    permission_mod._approved.clear()
    permission_mod._loaded_users.clear()


def test_the_granting_worker_caches_its_grant_and_tells_the_others(monkeypatch):
    published = []
    monkeypatch.setattr(permission_mod.bus, "publish", lambda kind, data: published.append((kind, data)))

    permission_mod.remember_grant("user-a", [GRANT], "project-a", "sandbox")

    assert permission_mod._approved == {("user-a", "project-a", "sandbox"): [GRANT]}
    [(kind, data)] = published
    assert kind == PERMISSION_GRANTED and data["userId"] == "user-a"

    # Another worker, warm or not, merges the same grant in the same scope, once.
    permission_mod._approved.clear()
    for _ in range(2):
        permission_mod._sync_grants_from_bus({"type": kind, "data": data})
    assert permission_mod._approved == {("user-a", "project-a", "sandbox"): [GRANT]}


def test_a_grant_without_a_scope_answers_everywhere_as_before():
    permission_mod._sync_grants_from_bus({"data": {
        "userId": "user-a", "granted_rules": [{"permission": "read", "pattern": "*", "action": "allow"}]}})
    assert permission_mod._approved[("user-a", None, None)] == [
        Rule(permission="read", pattern="*", action="allow")]


@pytest.mark.parametrize("data", [
    {"granted_rules": [{"permission": "bash", "pattern": "*", "action": "allow"}]},
    {"userId": "user-a", "granted_rules": [{"permission": "bash", "pattern": "*", "action": "deny"}]},
    {"userId": "user-a", "granted_rules": [{"permission": "bash"}]},
    {"userId": "user-a", "granted_rules": "bash"},
])
def test_an_event_grants_only_well_formed_allow_rules_of_a_named_user(data):
    permission_mod._sync_grants_from_bus({"data": data})
    assert not any(permission_mod._approved.values())
