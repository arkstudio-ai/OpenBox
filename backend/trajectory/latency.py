"""Wall-clock run timing, excluding observed model/provider transport waits.

Only provider awaits belong in ``provider_wait``. ``application_ms`` retains
the historical total-minus-provider meaning. ``internal_ms`` also excludes
observed runtime HTTP IO and time suspended for background jobs; authorization, parsing, SQL and retry backoff remain
internal. Overlapping external waits count once. Other tool/service IO is not
instrumented here; these are wall-clock measurements, not CPU time. Queue time
before run_loop and browser/playback latency are outside this measurement.

``RunTiming`` is the timer behind the kernel's timing interface
(``agent.timing``); ``TrajectoryTiming`` is the port the trajectory plugin
registers. The free functions are the kernel's, re-exported for callers of the
former ``agent.latency``.
"""
import time
import json
from contextlib import contextmanager
from dataclasses import dataclass

from core.log import create_logger
from core.timing import attach_sql_timing, current, network_wait, provider_wait, span  # noqa: F401
from agent.timing import (  # noqa: F401
    ProviderStream, _dependencies, await_dependency, bind_run, create_dependency_task, measured_run,
    measured_span, phase, provider_chunks,
)

# The historical logger name: operators grep for "agent latency" lines under it.
log = create_logger("agent.latency")


@dataclass
class _WaitClock:
    """Wall-clock union of all active scopes belonging to one kind of wait."""
    active: int = 0
    started: float = 0.0
    seconds: float = 0.0

    def elapsed(self, now):
        return self.seconds + (now - self.started if self.active else 0.0)

    @contextmanager
    def measure(self, clock):
        if not self.active:
            self.started = clock()
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1
            if not self.active:
                self.seconds += clock() - self.started


class RunTiming:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started = clock()
        self.waits = {kind: _WaitClock() for kind in ("provider", "network", "background_job")}
        self.external = _WaitClock()
        self.run_id = None
        self.phase = "setup"
        self.phase_start = (0.0,) * 5
        self.phases = {}
        self.spans = {}
        self.wait_observers = []
        self.sql = {}

    def _notify_wait(self, kind, active):
        for observer in tuple(self.wait_observers):
            observer(kind, active)

    @contextmanager
    def forward_waits_to(self, parent):
        """Attribute only external IO overlapping the caller's dependency wait.

        Prefetch can start before a run or while the run does other work. Its
        earlier IO must not be subtracted from the run's internal work. Relay
        active and subsequent transport waits only while the run awaits it.
        """
        active = {}

        def changed(kind, waiting):
            if waiting and kind not in active:
                scope = getattr(parent, f"{kind}_wait")()
                active[kind] = scope
                scope.__enter__()
            elif not waiting and kind in active:
                active.pop(kind).__exit__(None, None, None)

        self.wait_observers.append(changed)
        try:
            for kind, timer in self.waits.items():
                changed(kind, bool(timer.active))
            yield
        finally:
            self.wait_observers.remove(changed)
            for kind in tuple(active):
                changed(kind, False)

    def _elapsed(self, now=None):
        now = self.clock() if now is None else now
        values = self.snapshot(now)
        network = self.network_snapshot(now)
        return (values["total_ms"], values["provider_wait_ms"],
                network["runtime_network_wait_ms"], network["background_job_wait_ms"], network["external_wait_ms"])

    @staticmethod
    def _add(target, name, start, end):
        values = target.setdefault(name, {key: 0.0 for key in (
            "total_ms", "provider_wait_ms", "application_ms", "runtime_network_wait_ms", "background_job_wait_ms", "internal_ms")})
        total, provider, network, background, external = (b - a for a, b in zip(start, end, strict=True))
        values["count"] = values.get("count", 0) + 1
        values["max_ms"] = max(values.get("max_ms", 0.0), total)
        values["total_ms"] += total
        values["provider_wait_ms"] += provider
        values["application_ms"] += max(total - provider, 0.0)
        values["runtime_network_wait_ms"] += network
        values["background_job_wait_ms"] += background
        values["internal_ms"] += max(total - external, 0.0)

    def switch_phase(self, name):
        now = self._elapsed()
        self._add(self.phases, self.phase, self.phase_start, now)
        self.phase, self.phase_start = name, now

    def record_sql(self, phase, started):
        # Aggregate timings only: never log SQL text, parameters or credentials.
        elapsed = max(0, (self.clock() - started) * 1000)
        bucket = self.sql.setdefault(phase, {"count": 0, "total_ms": 0.0, "max_ms": 0.0})
        bucket["count"] += 1
        bucket["total_ms"] += elapsed
        bucket["max_ms"] = max(bucket["max_ms"], elapsed)

    def breakdown(self, now=None):
        # Snapshot without closing the phase, so diagnostics never change timing.
        phases = {name: dict(values) for name, values in self.phases.items()}
        self._add(phases, self.phase, self.phase_start, self._elapsed(now))
        return {name: {key: round(value, 1) for key, value in values.items()}
                for name, values in phases.items()}

    def provider_wait(self):
        return self._wait("provider")

    def network_wait(self):
        return self._wait("network")

    def background_job_wait(self):
        return self._wait("background_job")

    @contextmanager
    def _wait(self, kind):
        timer = self.waits[kind]
        with self.external.measure(self.clock), timer.measure(self.clock):
            if timer.active == 1:
                self._notify_wait(kind, True)
            try:
                yield
            finally:
                if timer.active == 1:
                    self._notify_wait(kind, False)

    def network_snapshot(self, now=None):
        now = self.clock() if now is None else now
        total = max(now - self.started, 0.0)
        external = self.external.elapsed(now)
        return {"runtime_network_wait_ms": self.waits["network"].elapsed(now) * 1000,
                "background_job_wait_ms": self.waits["background_job"].elapsed(now) * 1000,
                "external_wait_ms": external * 1000, "internal_ms": max(total - external, 0) * 1000}

    def snapshot(self, now=None):
        now = self.clock() if now is None else now
        total = max(now - self.started, 0.0)
        provider = self.waits["provider"].elapsed(now)
        provider = min(max(provider, 0.0), total)
        return {"total_ms": total * 1000, "provider_wait_ms": provider * 1000,
                "application_ms": (total - provider) * 1000}

    @contextmanager
    def span(self, name):
        """Measure a bounded block using the same union-of-waits clock as decorators."""
        start = self._elapsed()
        try:
            yield
        finally:
            self._add(self.spans, name, start, self._elapsed())


class TrajectoryTiming:
    """The timing port: one RunTiming per run and per speculative dependency, logged when the run ends."""

    def start_run(self):
        return RunTiming()

    def start_dependency(self, parent):
        return RunTiming(parent.clock if parent else time.monotonic)

    def finish_run(self, timing, *, session_id, run_id, ended):
        values = timing.snapshot(ended)
        breakdown = timing.breakdown(ended)
        network = timing.network_snapshot(ended)
        log.info("agent latency session=%s run=%s total_ms=%.1f provider_wait_ms=%.1f application_ms=%.1f",
                 session_id, run_id, values["total_ms"],
                 values["provider_wait_ms"], values["application_ms"])
        log.info("agent latency breakdown session=%s run=%s phases=%s spans=%s",
                 session_id, run_id,
                 json.dumps(breakdown), json.dumps(timing.spans))
        log.info("agent internal latency session=%s run=%s measurements=%s",
                 session_id, run_id,
                 json.dumps({key: round(value, 1) for key, value in network.items()}))
        log.info("agent sql latency session=%s run=%s phases=%s",
                 session_id, run_id,
                 json.dumps({phase: {key: round(value, 1) for key, value in stats.items()}
                             for phase, stats in timing.sql.items()}))
