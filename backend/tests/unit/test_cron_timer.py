"""Timer semantics: backoff, atomic claim, stuck reclaim, auto-disable, result state machine."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from core.config import get_config
from cron.timer import TimerState, _apply_job_result, _claim_job, _collect_runnable_jobs, _is_transient_error, error_backoff_ms

NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


@pytest.fixture(autouse=True)
def shared_cap(monkeypatch):
    """Jobs other tests leave running in this database must not take the global cap."""
    monkeypatch.setattr(get_config(), "cron_max_concurrent_jobs", 100)


def aware(dt):
    """sqlite hands back naive datetimes; production writes are all UTC."""
    return dt.replace(tzinfo=timezone.utc) if dt is not None and dt.tzinfo is None else dt


def test_backoff_sequence_matches_openclaw():
    assert [error_backoff_ms(n) for n in (1, 2, 3, 4, 5, 6, 99)] == [
        30_000, 60_000, 300_000, 900_000, 3_600_000, 3_600_000, 3_600_000
    ]


def test_transient_error_classification():
    assert _is_transient_error("429 Too Many Requests")
    assert _is_transient_error("fetch failed: ECONNRESET")
    assert _is_transient_error("upstream returned 503")
    assert _is_transient_error("request timeout")
    assert not _is_transient_error("SyntaxError: invalid prompt")
    assert not _is_transient_error(None)


async def _member(user_id: str, workspace_id: str, status: str = "active") -> None:
    """A job fires only for an active member of its workspace."""
    from db.base import get_db_session
    from db.models.workspace import Workspace, WorkspaceMember

    now = NOW()
    async with get_db_session() as db:
        if await db.get(Workspace, workspace_id) is None:
            db.add(Workspace(id=workspace_id, name="cron tests", owner_user_id=user_id,
                             created_at=now, updated_at=now))
        member = await db.get(WorkspaceMember, (workspace_id, user_id))
        if member is None:
            db.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role="member", status=status,
                                   created_at=now, updated_at=now))
        else:
            member.status = status


async def _insert_job(**overrides) -> str:
    from db.base import get_db_session
    from db.models.cron import CronJob

    job_id = "cron_" + uuid.uuid4().hex[:12]
    now = NOW()
    fields = dict(
        id=job_id,
        user_id="u_" + uuid.uuid4().hex[:8],
        workspace_id="ws_cron_tests",
        session_id="sess_" + uuid.uuid4().hex[:8],
        name="job",
        enabled=True,
        schedule={"kind": "every", "every_ms": 600_000, "anchor_ms": int(now.timestamp() * 1000)},
        task_prompt="t",
        consecutive_errors=0,
        total_runs=0,
        total_successes=0,
        total_failures=0,
        delete_after_run=False,
        max_retries=3,
        next_run_at=now - timedelta(minutes=1),
        created_at=now,
        updated_at=now,
    )
    fields.update(overrides)
    if fields["workspace_id"] is not None:
        await _member(fields["user_id"], fields["workspace_id"])
    async with get_db_session() as db:
        db.add(CronJob(**fields))
    return job_id


async def _fetch(job_id: str):
    from db.base import get_db_session
    from db.models.cron import CronJob
    from sqlalchemy import select

    async with get_db_session() as db:
        return (await db.execute(select(CronJob).where(CronJob.id == job_id))).scalar_one()


async def test_claim_is_atomic_and_single_winner():
    job_id = await _insert_job()
    assert await _claim_job(job_id) is not None
    # Second claim loses: the marker is fresh
    assert await _claim_job(job_id) is None


async def test_claim_reclaims_stuck_markers():
    from cron.types import STUCK_RUN_MS

    stale = NOW() - timedelta(milliseconds=STUCK_RUN_MS * 2)
    job_id = await _insert_job(running_at=stale)
    assert await _claim_job(job_id) is not None


async def test_claim_refuses_disabled_and_deleted():
    assert await _claim_job(await _insert_job(enabled=False)) is None
    assert await _claim_job(await _insert_job(is_deleted=True)) is None


async def test_claim_respects_per_user_concurrency(monkeypatch):
    user = "u_" + uuid.uuid4().hex[:8]
    cap = get_config().cron_max_concurrent_per_user
    for _ in range(cap):
        await _insert_job(user_id=user, running_at=NOW())
    due_id = await _insert_job(user_id=user)
    other = await _insert_job()

    collected = [j["id"] for j in await _collect_runnable_jobs(TimerState())]
    assert due_id not in collected and other in collected  # the snapshot skips a user at the cap
    assert await _claim_job(due_id) is None  # and the locked claim refuses it
    assert await _claim_job(other) is not None  # another user's job still runs


async def test_apply_ok_resets_errors_and_advances_schedule():
    job_id = await _insert_job(consecutive_errors=4)
    await _apply_job_result(TimerState(), await _claim_job(job_id), {"status": "ok", "duration_ms": 5})
    row = await _fetch(job_id)
    assert row.consecutive_errors == 0
    assert row.last_status == "ok"
    assert row.running_at is None
    assert row.total_successes == 1
    assert row.next_run_at is not None and aware(row.next_run_at) > NOW() - timedelta(seconds=1)


async def test_apply_error_backs_off():
    job_id = await _insert_job()
    await _apply_job_result(TimerState(), await _claim_job(job_id), {"status": "error", "error": "boom", "duration_ms": 5})
    row = await _fetch(job_id)
    assert row.consecutive_errors == 1
    assert row.last_error == "boom"
    assert row.enabled is True
    # next run is no earlier than the 30s first-error backoff
    assert aware(row.next_run_at) >= NOW() + timedelta(seconds=25)


async def test_auto_disable_after_threshold():
    config = get_config()
    original = config.cron_auto_disable_after
    config.cron_auto_disable_after = 3
    try:
        job_id = await _insert_job(consecutive_errors=2)
        await _apply_job_result(TimerState(), await _claim_job(job_id), {"status": "error", "error": "still broken", "duration_ms": 5})
        row = await _fetch(job_id)
        assert row.enabled is False
        assert row.next_run_at is None
        assert row.consecutive_errors == 3
        assert "auto-disabled after 3" in (row.last_error or "")
    finally:
        config.cron_auto_disable_after = original


async def test_one_shot_success_disables_and_deletes_when_asked():
    at = (NOW() - timedelta(minutes=1)).isoformat()
    job_id = await _insert_job(schedule={"kind": "at", "at": at}, delete_after_run=True)
    await _apply_job_result(TimerState(), await _claim_job(job_id), {"status": "ok", "duration_ms": 5})
    row = await _fetch(job_id)
    assert row.enabled is False
    assert row.next_run_at is None
    assert row.is_deleted is True


async def test_one_shot_transient_error_retries_then_permanent_disables():
    at = (NOW() - timedelta(minutes=1)).isoformat()
    job_id = await _insert_job(schedule={"kind": "at", "at": at})
    await _apply_job_result(TimerState(), await _claim_job(job_id), {"status": "error", "error": "429 rate limit", "duration_ms": 5})
    row = await _fetch(job_id)
    assert row.enabled is True          # transient: retry scheduled
    assert row.next_run_at is not None

    job_id2 = await _insert_job(schedule={"kind": "at", "at": at})
    await _apply_job_result(TimerState(), await _claim_job(job_id2), {"status": "error", "error": "prompt invalid", "duration_ms": 5})
    row2 = await _fetch(job_id2)
    assert row2.enabled is False        # permanent: disabled for inspection
    assert row2.next_run_at is None


async def _noop(*_a, **_k):
    return None


@pytest.fixture
async def quiet_tick(monkeypatch):
    """Only the legacy job path of a tick runs; maintenance and re-arming are inert.

    Jobs other tests left enabled are parked: a tick would run them next to
    the one under test, and on this database's one shared connection their
    transactions interleave with its claim.
    """
    from sqlalchemy import update
    from cron import timer
    from db.base import get_db_session
    from db.models.cron import CronJob

    for name in ("video.job_recovery.sweep_if_due", "cron.reaper.sweep_if_due", "cron.warmup.check_warmup",
                 "assistant.schedule_runs.dispatch_due_schedules", "assistant.briefing.dispatch_due_briefings",
                 "cron.internal_tasks.tick"):
        monkeypatch.setattr(name, _noop)
    monkeypatch.setattr(timer, "arm_timer", lambda _: None)
    monkeypatch.setattr(timer, "_schedule_tick", lambda *_: None)
    monkeypatch.setattr(timer, "_arm_watchdog", lambda _: None)
    async with get_db_session() as db:
        await db.execute(update(CronJob).where(CronJob.enabled.is_(True)).values(enabled=False))
    return timer


async def run_tick(state):
    """One tick and the jobs it started, to their applied results."""
    import asyncio
    from cron import timer

    await timer.on_timer(state)
    await asyncio.gather(*state.jobs.values())


async def test_timer_hands_the_executor_the_same_job_as_a_manual_run(quiet_tick, monkeypatch):
    """A scheduled make-only Light autopilot takes its fixed pipeline in the job's own project."""
    from cron.executor import execute_cron_job
    from light import autopilot

    template = {"kind": autopilot.TEMPLATE_KIND, "version": 1, "task": "video", "credits_cap_per_run": "10",
                "session_id": "light_s", "recipe": {"prompt": "red-braised pork close-up"}}
    job_id = await _insert_job(workspace_id="ws_" + uuid.uuid4().hex[:6], project_id="proj_" + uuid.uuid4().hex[:6],
                               session_id=None, template=template)
    seen = []

    async def pipeline(job):
        seen.append(job)
        return {"status": "ok"}

    monkeypatch.setattr(autopilot, "run", pipeline)

    async def execute(job):  # jobs left due by other tests in this database are not under test
        return await execute_cron_job(job) if job["id"] == job_id else {"status": "skipped"}

    state = TimerState()
    state.execute_job = execute
    await run_tick(state)

    row = await _fetch(job_id)
    assert len(seen) == 1
    assert seen[0] == quiet_tick.job_payload(row)
    assert seen[0]["template"] == template
    assert (seen[0]["project_id"], seen[0]["workspace_id"]) == (row.project_id, row.workspace_id)
    assert row.last_status == "ok"


async def test_a_running_job_does_not_hold_the_next_tick(quiet_tick, monkeypatch):
    import asyncio

    maintenance = []

    async def maintained():
        maintenance.append(1)

    monkeypatch.setattr("cron.internal_tasks.tick", maintained)
    long_id = await _insert_job()
    release, started = asyncio.Event(), []

    async def execute(job):
        started.append(job["id"])
        if job["id"] == long_id:
            await release.wait()
        return {"status": "ok"}

    state = TimerState()
    state.execute_job = execute
    await asyncio.wait_for(quiet_tick.on_timer(state), 5)
    await asyncio.sleep(0)
    assert long_id in started and long_id in state.jobs and not state.running
    later_id = await _insert_job()
    await asyncio.wait_for(quiet_tick.on_timer(state), 5)  # the next tick, while the long job runs
    # This database shares one connection: let the other runs apply their results before reading.
    await asyncio.gather(*(task for job_id, task in list(state.jobs.items()) if job_id != long_id))
    assert later_id in started and len(maintenance) == 2
    assert (await _fetch(long_id)).running_at is not None

    release.set()
    await asyncio.gather(*state.jobs.values())
    long_row = await _fetch(long_id)
    assert long_row.running_at is None and long_row.last_status == "ok" and not state.jobs


async def test_a_restart_during_a_run_retries_the_slot_instead_of_failing(quiet_tick):
    at = (NOW() - timedelta(minutes=1)).isoformat()
    job_id = await _insert_job(schedule={"kind": "at", "at": at}, delete_after_run=True)
    due = (await _fetch(job_id)).next_run_at
    state = TimerState()

    async def execute(job):
        if job["id"] != job_id:
            return {"status": "skipped"}
        quiet_tick.stop_timer(state)  # the deploy stops the scheduler, then aborts agent loops
        return {"status": "error", "error": "Agent stopped without a completed result"}

    state.execute_job = execute
    await run_tick(state)

    row = await _fetch(job_id)
    assert (row.enabled, row.is_deleted, row.running_at) == (True, False, None)
    assert (row.consecutive_errors, row.total_failures, row.total_runs) == (0, 0, 0)
    assert row.next_run_at == due  # the same slot runs again after the restart


async def test_a_running_job_renews_its_claim(quiet_tick, monkeypatch):
    import asyncio

    monkeypatch.setattr(quiet_tick, "RUNNING_RENEW_MS", 20)
    job_id = await _insert_job()
    seen = []

    async def execute(job):
        if job["id"] == job_id:
            seen.append((await _fetch(job_id)).running_at)
            await asyncio.sleep(0.2)
            seen.append((await _fetch(job_id)).running_at)
        return {"status": "ok"}

    state = TimerState()
    state.execute_job = execute
    await run_tick(state)
    claimed, renewed = seen
    assert renewed > claimed and (await _fetch(job_id)).running_at is None


async def test_a_failing_notification_does_not_undo_the_run_result(quiet_tick, monkeypatch):
    job_id = await _insert_job()

    async def failing_notification(*_a, **_k):
        raise RuntimeError("push store unavailable")

    monkeypatch.setattr("notifications.events.cron_result", failing_notification)

    async def execute(job):
        return {"status": "ok", "summary_text": "report ready"}

    state = TimerState()
    state.execute_job = execute
    await run_tick(state)

    row = await _fetch(job_id)
    assert (row.running_at, row.last_status, row.total_runs, row.total_successes) == (None, "ok", 1, 1)


@pytest.mark.parametrize("ending", ["result", "shutdown"])
async def test_a_process_whose_lease_lapsed_leaves_the_new_holders_claim_alone(quiet_tick, monkeypatch, ending):
    """Process A stalls past its lease and process B's tick claims the job: A's renewals and
    its write-back (a result, or the release of a shutdown) must leave B's claim alone."""
    import asyncio
    from cron import types

    monkeypatch.setattr(quiet_tick, "RUNNING_RENEW_MS", 20)
    job_id = await _insert_job()
    started, release = asyncio.Event(), asyncio.Event()

    async def execute(job):  # process A's run
        if job["id"] != job_id:  # jobs other tests left due
            return {"status": "skipped"}
        started.set()
        await release.wait()
        return {"status": "interrupted" if ending == "shutdown" else "ok"}

    a = TimerState()
    a.execute_job = execute
    await quiet_tick.on_timer(a)
    await asyncio.wait_for(started.wait(), 5)
    lease = types.RUNNING_LEASE_MS
    for module in (quiet_tick, types):  # A's lease has lapsed when B's tick claims the job
        monkeypatch.setattr(module, "RUNNING_LEASE_MS", 0)
    claim = await _claim_job(job_id)
    for module in (quiet_tick, types):
        monkeypatch.setattr(module, "RUNNING_LEASE_MS", lease)
    try:
        assert claim
        held = (await _fetch(job_id)).running_at
        await asyncio.sleep(0.1)  # A's renewals come due
        assert (await _fetch(job_id)).running_at == held
    finally:
        release.set()
        await asyncio.gather(*a.jobs.values())  # A's run ends and reports
    row = await _fetch(job_id)
    assert (row.running_at, row.total_runs, row.last_status) == (held, 0, None)

    await _apply_job_result(TimerState(), claim, {"status": "ok", "duration_ms": 5})  # B's run reports
    row = await _fetch(job_id)
    assert (row.running_at, row.total_runs, row.last_status) == (None, 1, "ok")
