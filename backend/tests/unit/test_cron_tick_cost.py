"""What a scheduler tick costs when nothing is due, and when the shared caps refuse due work."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from core.config import get_config
from cron import internal_tasks, timer
from cron.types import DUE_RETRY_MS, MIN_REFIRE_GAP_MS
from db.base import get_engine
from tests.unit.test_assistant_foundation import assistant_database  # noqa: F401  (a fresh database per test)
from tests.unit.test_cron_timer import _insert_job, _noop

NOW = lambda: datetime.now(timezone.utc)  # noqa: E731


@contextmanager
def recorded():
    statements, commits = [], []
    engine = get_engine().sync_engine

    def on_statement(_c, _cur, statement, _p, _ctx, _m):
        statements.append(" ".join(statement.split()))

    def on_commit(_c):
        commits.append(1)

    event.listen(engine, "before_cursor_execute", on_statement)
    event.listen(engine, "commit", on_commit)
    try:
        yield statements, commits
    finally:
        event.remove(engine, "before_cursor_execute", on_statement)
        event.remove(engine, "commit", on_commit)


@pytest.fixture
def inert_arming(monkeypatch):
    armed = []
    monkeypatch.setattr(timer, "arm_timer", lambda state: armed.append("read"))
    monkeypatch.setattr(timer, "_schedule_tick", lambda state, wake: armed.append(wake))
    monkeypatch.setattr(timer, "_arm_watchdog", lambda state: None)
    return armed


def _cron_statements(statements):
    # Daily briefings (assistant.briefing) keep their own read on every tick.
    return [s for s in statements if "assistant_briefings" not in s]


async def test_an_idle_tick_is_one_read(inert_arming, monkeypatch):
    monkeypatch.setattr(internal_tasks, "_tasks", {})
    monkeypatch.setattr(internal_tasks, "_not_before", {})
    internal_tasks.register_builtin_tasks()
    for name, task in list(internal_tasks._tasks.items()):  # the task bodies are not under test
        internal_tasks._tasks[name] = internal_tasks.RegisteredTask(task.name, task.interval_sec, _noop)
    await _insert_job(next_run_at=NOW() + timedelta(hours=1))  # scheduled, not near
    state = timer.TimerState()
    await timer.on_timer(state)  # boot: rate-limited sweeps and every internal task run once

    with recorded() as (statements, commits):
        await timer.on_timer(state)

    assert len(_cron_statements(statements)) == 1, statements
    assert _cron_statements(statements)[0].startswith("SELECT cron_jobs.next_run_at")
    assert len(commits) <= len(statements)
    # The tick re-arms from the value it read: the job an hour away.
    assert inert_arming[-1] != "read" and inert_arming[-1] > timer._now_ms() + 50 * 60_000


async def test_due_work_the_caps_refuse_costs_the_same_however_much_there_is(inert_arming, monkeypatch):
    for name in ("video.job_recovery.sweep_if_due", "cron.reaper.sweep_if_due", "cron.warmup.check_warmup",
                 "cron.internal_tasks.tick"):
        monkeypatch.setattr(name, _noop)
    monkeypatch.setattr(get_config(), "cron_max_concurrent_jobs", 1)
    await _insert_job(running_at=NOW())  # holds the only shared slot
    state = timer.TimerState()

    costs = []
    for added in (1, 3):
        for _ in range(added):
            await _insert_job()
        with recorded() as (statements, _):
            await timer.on_timer(state)
        costs.append(len(statements))

    assert costs[0] == costs[1] and not state.jobs


def test_work_a_tick_left_due_waits_instead_of_refiring_every_two_seconds(monkeypatch):
    delays = []

    class Loop:
        def is_closed(self):
            return False

        def call_later(self, delay, _callback):
            delays.append(delay)

    state = timer.TimerState()
    state.last_tick_at_ms = timer._now_ms() - 5_000
    with monkeypatch.context() as patched:
        patched.setattr(timer.asyncio, "get_event_loop", lambda: Loop())
        timer._schedule_tick(state, state.last_tick_at_ms - 1_000)  # due before the tick, still due after it
        timer._schedule_tick(state, state.last_tick_at_ms + 1_000)  # came due while the tick ran
    assert delays == [DUE_RETRY_MS / 1000, MIN_REFIRE_GAP_MS / 1000]
