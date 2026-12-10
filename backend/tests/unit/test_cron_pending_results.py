"""Scheduled results queued while their Session was busy reach it when the run that held it stops.

The loop used to call cron.injector itself in ``_finalize_run``; the cron plugin's turn
hook (cron/plugin.py ``PendingResults.stopping``, ``turn.stopping``) does it now, at the
same point: after the run's last step, before the Session goes idle. The same hook
flushes again once the run's release committed (``RunFinished``), for a result that
finished while the run was finalizing.
"""
from uuid import uuid4

import pytest

from agent import extensions as ext
from db.models.cron import CronRun
from question import runtime
from tests.replay import harness
from tests.unit.test_durable_questions import read, state  # noqa: F401  (migration-backed database)
from tests.unit.test_run_fencing_delegation import _injected_rows


@pytest.fixture(autouse=True)
def sqlite_only(monkeypatch):
    monkeypatch.delenv("OBX_QUESTION_TEST_DATABASE_URL", raising=False)
    # Not a recording: the appended result carries the time it ran.
    monkeypatch.setattr(harness, "_guard_wall_clock", lambda _observed: None)


async def _queued_result(summary: str) -> str:
    """What ``try_inject_result`` leaves when the Session is busy."""
    import db.base as database
    run_id = uuid4().hex
    async with database.get_db_session() as db:
        db.add(CronRun(id=run_id, job_id=uuid4().hex, user_id=harness.USER, session_id=harness.SESSION,
                       status="ok", task_prompt="Check the dashboard", summary_text=summary, injected=False,
                       started_at=runtime.now()))
    return run_id


async def test_a_result_queued_during_a_run_is_appended_before_the_session_goes_idle(state, monkeypatch, tmp_path):
    from cron import injector
    from session.session import get_session

    run_id = await _queued_result("The dashboard is green")
    statuses = []
    flush = injector.flush_pending_cron_results

    async def observed(session_id, user_id):
        session = await get_session(session_id, user_id=user_id)
        status = session.status if isinstance(session.status, str) else session.status.value
        flushed = await flush(session_id, user_id)
        statuses.append((status, flushed))
        return flushed

    monkeypatch.setattr(injector, "flush_pending_cron_results", observed)
    await harness.run_case(harness.load_case("text_only"), monkeypatch, tmp_path / "workdir")

    # Appended at turn.stopping; the release's RunFinished finds nothing left.
    assert statuses == [("busy", 1), ("idle", 0)]
    assert (await read(CronRun, run_id)).injected
    assert await _injected_rows(run_id)


async def test_without_the_cron_hook_the_loop_appends_nothing(state, monkeypatch, tmp_path):
    registry = ext.extensions()
    monkeypatch.setattr(registry, "turn_hooks", tuple(
        hook for hook in registry.turn_hooks if hook.name != "cron.pending_results"))
    run_id = await _queued_result("The dashboard is green")

    await harness.run_case(harness.load_case("text_only"), monkeypatch, tmp_path / "workdir")

    assert not (await read(CronRun, run_id)).injected
    assert await _injected_rows(run_id) == []
