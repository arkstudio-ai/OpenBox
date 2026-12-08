"""Scheduled tasks' kernel registrations and lifecycle (docs/kernel-refactor/plugin-interfaces.md).

The chat-created schedule's confirmation card (cron/confirmation.py) and the
scheduler. The scheduler starts in ``startup``: its first pass replays jobs a
stopped process missed, so it starts after the deployment checks and the
sandbox reconcile (plugins registered before this one in
backend/kernel_plugins.py) and before the kernel's run recovery.

Everything is resolved when called, so a test that patches the scheduler
reaches it.
"""
from __future__ import annotations

from core.log import create_logger

log = create_logger("cron.plugin")


class CronPlugin:
    name = "cron"
    background_services = frozenset({"cron"})

    def register(self, registry) -> None:
        from cron.confirmation import ScheduleCreation
        registry.add_question_continuation(ScheduleCreation())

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
