"""Container warmup scheduler — pre-warm containers before cron job execution.

Strategy:
  - Scan enabled jobs firing within WARMUP_LEAD_TIME, group by the desktop
    their run uses: the job's workspace, as the executor resolves it
  - Ensure that desktop exists
  - Runs piggy-backed on a timer tick that has a job within WARMUP_LEAD_TIME
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta

from core.log import create_logger
from models.container import ContainerStatus

log = create_logger("cron.warmup")

WARMUP_LEAD_TIME_MS = 5 * 60 * 1000  # 5 minutes
WARMUP_COOLDOWN_MS = 60 * 1000       # Don't re-warm within 60s

# Per-desktop warmup state
_warmup_state: dict[str, dict] = {}  # owner (workspace id) -> {"requested_at": ms, "ready": bool}


async def check_warmup() -> None:
    """Check if any containers need pre-warming. Called from timer tick."""
    from db.base import get_db_session
    from db.models.cron import CronJob
    from sqlalchemy import select
    from cron.reads import legacy_warmup_scope

    now = datetime.now(timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    warmup_horizon = now + timedelta(milliseconds=WARMUP_LEAD_TIME_MS)

    # Find jobs that will fire within the warmup horizon
    async with get_db_session() as db:
        result = await db.execute(
            select(CronJob.user_id, CronJob.workspace_id, CronJob.project_id)
            .where(
                CronJob.enabled == True,
                *legacy_warmup_scope(),
                CronJob.is_deleted == False,
                CronJob.next_run_at.isnot(None),
                CronJob.next_run_at <= warmup_horizon,
            )
            .distinct()
        )
        upcoming = result.all()

    if not upcoming:
        return

    from sandbox import provider
    from sandbox.ownership import owner_for

    # The run uses the job's workspace desktop (cron.executor); only a job
    # saved without a workspace falls back to the owner's default one.
    # Jobs are project-scoped, so warm the project's box.
    to_warm: dict[str, str] = {}  # owner -> project_id
    for user_id, workspace_id, project_id in upcoming:
        try:
            owner = workspace_id or await owner_for(user_id)
        except Exception as e:
            log.info(f"Cron warmup skipped for user {user_id}: {e}")
            continue
        to_warm.setdefault(owner, project_id or "default")

    for owner, project_id in to_warm.items():
        state = _warmup_state.get(owner, {})

        # Cooldown check
        last_req = state.get("requested_at", 0)
        if now_ms - last_req < WARMUP_COOLDOWN_MS:
            continue

        # Check if container is already running
        try:
            existing = await provider.resolve_user_container(owner)
        except Exception as e:
            log.info(f"Cron warmup skipped for workspace {owner}: {e}")
            continue
        if existing and existing.status == ContainerStatus.RUNNING:
            _warmup_state[owner] = {"requested_at": now_ms, "ready": True}
            continue

        # Trigger container creation
        log.info(f"Pre-warming container for workspace {owner} (upcoming cron job)")
        _warmup_state[owner] = {"requested_at": now_ms, "ready": False}

        try:
            await provider.ensure_user_container(owner, project_id)
            _warmup_state[owner]["ready"] = True
            log.info(f"Container pre-warmed for workspace {owner}")
        except Exception as e:
            log.warning(f"Warmup failed for workspace {owner}: {e}")


def is_keepalive_user(user_id: str) -> bool:
    """Always False: no schedule may fire more often than the warmup lead.

    Validation keeps recurring jobs at least cron_min_interval_seconds (5
    minutes, mirrored by the clients) apart, which is WARMUP_LEAD_TIME_MS,
    so the keepalive set this used to read was always empty. Delete with its
    last caller, the container cleanup in api/ws.py.
    """
    return False
