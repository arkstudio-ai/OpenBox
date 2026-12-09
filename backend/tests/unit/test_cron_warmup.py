"""Warmup starts the desktop the scheduled run will use."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from cron import warmup
from tests.unit.test_assistant_foundation import assistant_database  # noqa: F401  (a fresh database per test)
from tests.unit.test_cron_timer import _insert_job


async def test_warmup_starts_the_desktop_of_the_jobs_workspace_not_the_default_one(monkeypatch):
    async def default_workspace(_user_id):
        return "ws_default"

    resolved, ensured = [], []

    async def resolve(owner):
        resolved.append(owner)
        return None

    async def ensure(owner, project_id):
        ensured.append((owner, project_id))

    monkeypatch.setattr(warmup, "_warmup_state", {})
    monkeypatch.setattr("sandbox.ownership.owner_for", default_workspace)
    # Replace the provider itself: its lazy proxy would build the configured one.
    monkeypatch.setattr("sandbox.provider", SimpleNamespace(resolve_user_container=resolve,
                                                            ensure_user_container=ensure))
    soon = datetime.now(timezone.utc) + timedelta(minutes=2)
    await _insert_job(workspace_id="ws_team", next_run_at=soon)
    await _insert_job(workspace_id=None, next_run_at=soon)  # saved before jobs carried a workspace

    await warmup.check_warmup()

    assert sorted(resolved) == ["ws_default", "ws_team"]
    assert sorted(ensured) == [("ws_default", "default"), ("ws_team", "default")]
