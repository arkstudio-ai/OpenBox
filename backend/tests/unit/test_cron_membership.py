"""A schedule runs only for an active member of its workspace."""
import uuid

from starlette.requests import Request

from core.config import get_config
from cron.records import MEMBERSHIP_ENDED
from cron.timer import TimerState
from tests.unit.test_cron_timer import _fetch, _insert_job, _member, quiet_tick  # noqa: F401


async def test_a_removed_members_job_is_disabled_at_fire_time_not_run(quiet_tick, monkeypatch):
    user, workspace = "u_" + uuid.uuid4().hex[:8], "ws_" + uuid.uuid4().hex[:8]
    job_id = await _insert_job(user_id=user, workspace_id=workspace,
                               delivery={"mode": "webhook", "webhook_url": "https://example.org/hook"})
    other_workspace_job = await _insert_job(user_id=user)
    # Removed by a write this scheduler did not see (another replica, an older removal path).
    await _member(user, workspace, status="removed")
    monkeypatch.setattr(get_config(), "cron_max_concurrent_jobs", 100)
    ran = []

    async def execute(job):
        ran.append(job["id"])
        return {"status": "ok"}

    state = TimerState()
    state.execute_job = execute
    await quiet_tick.on_timer(state)

    assert job_id not in ran
    row = await _fetch(job_id)
    assert (row.enabled, row.next_run_at, row.running_at, row.total_runs) == (False, None, None, 0)
    assert row.last_error == MEMBERSHIP_ENDED
    # Their schedule in a workspace they still belong to is untouched.
    assert other_workspace_job in ran


async def test_removing_a_member_disables_their_jobs_in_that_workspace(monkeypatch):
    from api import workspaces as workspace_api
    from db.base import get_db_session
    from db.models.workspace import WorkspaceMember
    from db.repository.user_repo import PgUserRepo
    from datetime import datetime, timezone

    suffix = uuid.uuid4().hex[:10]
    owner = await PgUserRepo().create(id=f"cron_owner_{suffix}", username=f"cron-owner-{suffix}",
                                      password_hash="unused")
    member = await PgUserRepo().create(id=f"cron_member_{suffix}", username=f"cron-member-{suffix}",
                                       password_hash="unused")
    workspace = owner["default_workspace_id"]
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(WorkspaceMember(workspace_id=workspace, user_id=member["id"], role="member", status="active",
                               created_at=now, updated_at=now))
    removed = await _insert_job(user_id=member["id"], workspace_id=workspace)
    own_workspace = await _insert_job(user_id=member["id"], workspace_id=member["default_workspace_id"])
    owners = await _insert_job(user_id=owner["id"], workspace_id=workspace)

    async def no_audit(*_args, **_kwargs):
        return None

    monkeypatch.setattr(workspace_api, "record", no_audit)
    request = Request({"type": "http", "method": "DELETE", "path": "/", "headers": [], "client": ("127.0.0.1", 1)})
    assert await workspace_api.remove_member(workspace, member["id"], request, {"user_id": owner["id"]},
                                             {"id": workspace, "role": "owner"}) == {"ok": True}

    row = await _fetch(removed)
    assert (row.enabled, row.next_run_at, row.last_error, row.revision) == (False, None, MEMBERSHIP_ENDED, 2)
    assert (await _fetch(own_workspace)).enabled is True
    assert (await _fetch(owners)).enabled is True
