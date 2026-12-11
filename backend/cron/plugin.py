"""Scheduled tasks' kernel registrations and lifecycle (docs/kernel-refactor/plugin-interfaces.md).

The chat-created schedule's confirmation card (cron/confirmation.py), the
results queued while a turn was open in their Session (appended when the run
that closes it stops, ``turn.stopping``, once that run's release committed,
``observe`` of ``RunFinished``, or once a turn no run holds closes, ``observe``
of ``TurnClosed``), and the scheduler. The scheduler starts in
``startup``: its first pass replays jobs a stopped process missed, so it
starts after the deployment checks and the sandbox reconcile (plugins
registered before this one in backend/kernel_plugins.py) and before the
kernel's run recovery.

Everything is resolved when called, so a test that patches the scheduler
reaches it.
"""
from __future__ import annotations

from core.log import create_logger

log = create_logger("cron.plugin")


class PendingResults:
    """Scheduled results that finished while a turn was open in their Session.

    ``try_inject_result`` leaves them queued in ``cron_runs``; whatever closes
    the turn appends them, in queue order. The run that closes it appends
    them before the Session goes idle (``turn.stopping``), and what finished
    after that, while the run was finalizing, once its release committed
    (``observe`` of ``RunFinished``, told also for a run the person stopped).
    When no run holds the Session, the cancel, expiry, failed answer or
    recovery that closed the turn appends them once that committed
    (``observe`` of ``TurnClosed``). A run that ends waiting for an answer
    leaves them queued, and so does its ``RunFinished``, which is not told
    for it (cron/injector.py).

    Recovery tells ``RunFinished`` and then ``TurnClosed``, and a flush can
    race the executor's own ``try_inject_result``; none appends a result twice.
    Each append marks its run injected in the transaction that appends it,
    under the Session lock, and skips a run already marked
    (cron/injector.py ``_commit_injection``).
    """

    name = "cron.pending_results"

    async def stopping(self, session_id: str, user_id: str) -> None:
        await self._flush(session_id, user_id)

    async def observe(self, fact) -> None:
        from agent.extensions import RunFinished, TurnClosed
        if isinstance(fact, RunFinished):
            await self._flush(fact.ticket.session_id, fact.ticket.user_id)
        elif isinstance(fact, TurnClosed):
            await self._flush(fact.session_id, fact.user_id)

    @staticmethod
    async def _flush(session_id: str, user_id: str) -> None:
        from cron.injector import flush_pending_cron_results
        flushed = await flush_pending_cron_results(session_id, user_id)
        if flushed:
            log.info(f"Flushed {flushed} pending cron result(s) for session {session_id}")


class CronPlugin:
    name = "cron"
    background_services = frozenset({"cron"})

    def register(self, registry) -> None:
        from cron.confirmation import ScheduleCreation
        registry.add_question_continuation(ScheduleCreation())
        registry.add_turn_hook(PendingResults())

    async def startup(self, app) -> None:
        # A scheduler that cannot start leaves the rest of the product serving.
        try:
            from cron.executor import execute_cron_job
            from cron.internal_tasks import register_builtin_tasks
            from cron.service import cron_service
            register_builtin_tasks()
            cron_service.set_executor(execute_cron_job)
            await cron_service.start()
            log.info("Cron scheduler initialized")
        except Exception as e:
            log.warning(f"Failed to start cron scheduler: {e}")

    def stop_background(self, app) -> dict:
        from cron.service import cron_service
        return {"cron": cron_service.stop()}
