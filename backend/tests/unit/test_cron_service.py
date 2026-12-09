"""CronService facade: validated writes, stagger on creation, status liveness."""
import uuid

import pytest

import cron.service as service_mod
from cron.service import CronService
from cron.types import CronJobCreate, CronScheduleCron, CronScheduleEvery


class FakeSession:
    def __init__(self, sid):
        self.id = sid
        self.model = "m"


@pytest.fixture
def owned_session(monkeypatch):
    import session.session as sess
    import project.workspace as ws

    async def fake_get_session(sid, user_id=None, **kw):
        return FakeSession(sid)

    async def fake_get_project(pid, user_id):
        return object()

    monkeypatch.setattr(sess, "get_session", fake_get_session)
    monkeypatch.setattr(ws, "get_project", fake_get_project)


@pytest.fixture
def svc(monkeypatch):
    s = CronService()
    # arm_timer touches the event loop scheduling machinery; keep it inert here
    monkeypatch.setattr(service_mod, "arm_timer", lambda state: None)
    return s


def _create(**overrides) -> CronJobCreate:
    base = dict(
        project_id="proj_" + uuid.uuid4().hex[:8],
        session_id="sess_" + uuid.uuid4().hex[:8],
        name="daily",
        schedule=CronScheduleCron(expr="0 9 * * *", tz="UTC"),
        task_prompt="report",
    )
    base.update(overrides)
    return CronJobCreate(**base)


async def test_add_applies_validation(svc, owned_session):
    with pytest.raises(ValueError, match="more often"):
        await svc.add("u_" + uuid.uuid4().hex[:6], _create(schedule=CronScheduleEvery(every_ms=1000)))


async def test_add_staggers_top_of_hour_jobs(svc, owned_session):
    from cron.schedule import stagger_ms_for

    result = await svc.add("u_" + uuid.uuid4().hex[:6], _create())
    assert result["next_run_at"] is not None
    from datetime import datetime

    next_run = datetime.fromisoformat(result["next_run_at"])
    offset_s = (stagger_ms_for(result["id"]) // 1000)
    # Fires at 09:00 UTC plus the deterministic per-job offset (< 5 min)
    assert next_run.hour == 9
    assert next_run.minute == offset_s // 60
    assert 0 <= next_run.minute < 5


async def test_pause_and_resume_roundtrip(svc, owned_session):
    user_id = "u_" + uuid.uuid4().hex[:6]
    created = await svc.add(user_id, _create(schedule=CronScheduleEvery(every_ms=600_000)))

    assert await svc.pause_all(user_id) == 1
    job = await svc.get_job(created["id"], user_id)
    assert job["enabled"] is False and job["next_run_at"] is None

    assert await svc.resume_all(user_id) == 1
    job = await svc.get_job(created["id"], user_id)
    assert job["enabled"] is True and job["next_run_at"] is not None


async def test_a_failed_start_is_not_reported_as_running_and_can_be_retried(svc, monkeypatch):
    import cron.recovery as recovery

    calls = []

    async def failing_recovery():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("database not ready")

    monkeypatch.setattr(recovery, "recover_on_startup", failing_recovery)
    monkeypatch.setattr(svc, "_schedule_unscheduled", lambda: _done())
    with pytest.raises(RuntimeError):
        await svc.start()
    assert (await svc.status())["running"] is False

    await svc.start()
    assert len(calls) == 2 and (await svc.status())["running"] is True
    await svc.stop()


async def _done():
    return None


async def test_status_reports_liveness(svc):
    status = await svc.status()
    assert status["running"] is False
    assert status["healthy"] is False
    assert "last_tick_at" in status and "next_run_at" in status

    svc._started = True
    svc._state.last_tick_at_ms = __import__("time").time() * 1000
    status = await svc.status()
    assert status["healthy"] is True


async def test_runs_include_temp_session_link(svc, owned_session):
    from datetime import datetime, timezone
    from db.base import get_db_session
    from db.models.cron import CronRun

    user_id = "u_" + uuid.uuid4().hex[:6]
    created = await svc.add(user_id, _create(schedule=CronScheduleEvery(every_ms=600_000)))
    async with get_db_session() as db:
        db.add(CronRun(
            id="cron_run_" + uuid.uuid4().hex[:8],
            job_id=created["id"],
            user_id=user_id,
            session_id="s",
            temp_session_id="sess_temp_42",
            status="ok",
            started_at=datetime.now(timezone.utc),
        ))

    runs = await svc.list_runs(created["id"], user_id)
    assert runs and runs[0]["temp_session_id"] == "sess_temp_42"


async def test_run_now_on_a_future_one_shot_keeps_the_scheduled_run(svc, owned_session, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    from core.config import get_config
    from cron.types import CronScheduleAt
    from tests.unit.test_cron_timer import _fetch, _member

    monkeypatch.setattr(get_config(), "cron_max_concurrent_jobs", 100)
    user_id = "u_" + uuid.uuid4().hex[:6]
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    created = await svc.add(user_id, _create(session_id=None, schedule=CronScheduleAt(at=tomorrow.isoformat())),
                            workspace_id="ws_cron_tests")
    await _member(user_id, "ws_cron_tests")

    async def execute(job):
        return {"status": "ok", "summary_text": "done"}

    svc.set_executor(execute)
    assert await svc.run(created["id"], user_id) == {"ok": True, "status": "triggered"}
    for _ in range(100):
        await asyncio.sleep(0.01)
        if (await _fetch(created["id"])).total_runs:
            break
    await asyncio.gather(*svc._state.jobs.values())

    job = await _fetch(created["id"])
    assert (job.total_runs, job.last_status, job.running_at) == (1, "ok", None)
    assert job.enabled is True and job.is_deleted is False and job.delete_after_run is True
    assert job.next_run_at.replace(tzinfo=timezone.utc) == datetime.fromisoformat(created["next_run_at"])


async def test_a_restart_keeps_a_staggered_slot_still_ahead_in_this_hour(svc, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from cron.schedule import stagger_ms_for
    from tests.unit.test_cron_timer import _fetch, _insert_job

    restart = datetime(2026, 12, 9, 10, 1, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return restart if tz else restart.replace(tzinfo=None)

    monkeypatch.setattr(service_mod, "datetime", Clock)
    job_id = next(candidate for candidate in ("cron_" + uuid.uuid4().hex[:12] for _ in range(1000))
                  if stagger_ms_for(candidate) > 3 * 60 * 1000)
    slot = datetime(2026, 12, 9, 10, tzinfo=timezone.utc) + timedelta(milliseconds=stagger_ms_for(job_id))
    await _insert_job(id=job_id, schedule={"kind": "cron", "expr": "0 * * * *", "tz": "UTC"}, next_run_at=slot)
    retry = await _insert_job(schedule={"kind": "at", "at": (restart - timedelta(minutes=2)).isoformat()},
                              next_run_at=restart + timedelta(minutes=5), consecutive_errors=1)

    await svc._schedule_unscheduled()

    assert (await _fetch(job_id)).next_run_at.replace(tzinfo=timezone.utc) == slot
    one_shot = await _fetch(retry)  # a one-shot's retry is not a zombie after the restart
    assert one_shot.enabled and one_shot.next_run_at.replace(tzinfo=timezone.utc) == restart + timedelta(minutes=5)


async def test_a_restart_writes_only_jobs_without_a_next_run(svc):
    from datetime import datetime, timezone
    from sqlalchemy import event
    from cron.schedule import compute_next_run_at, schedule_from_dict
    from db.base import get_engine
    from tests.unit.test_cron_timer import _fetch, _insert_job

    await svc._schedule_unscheduled()  # what other tests left unscheduled in this database
    now = datetime.now(timezone.utc)
    schedule = {"kind": "every", "every_ms": 3_600_000, "anchor_ms": int(now.timestamp() * 1000) - 60_000}
    for _ in range(5):
        await _insert_job(schedule=schedule, next_run_at=compute_next_run_at(schedule_from_dict(schedule), now))
    unscheduled = await _insert_job(schedule=schedule, next_run_at=None)
    writes = []

    def count(_c, _cur, statement, _p, _ctx, _m):
        if statement.lstrip().upper().startswith("UPDATE CRON_JOBS"):
            writes.append(statement)

    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        await svc._schedule_unscheduled()
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(writes) == 1
    assert (await _fetch(unscheduled)).next_run_at is not None
