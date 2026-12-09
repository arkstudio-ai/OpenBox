"""Container warmup scheduler — pre-warm containers before cron job execution.

Strategy:
  - Scan all enabled jobs, group by user_id
  - If any job's next_run_at is within WARMUP_LEAD_TIME, ensure container exists
  - Runs piggy-backed on a timer tick that has a job within WARMUP_LEAD_TIME
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta

from core.log import create_logger
from models.container import ContainerStatus

log = create_logger("cron.warmup")

WARMUP_LEAD_TIME_MS = 5 * 60 * 1000  # 5 minutes
WARMUP_COOLDOWN_MS = 60 * 1000       # Don't re-warm within 60s

# Per-user warmup state
_warmup_state: dict[str, dict] = {}  # user_id -> {"requested_at": ms, "ready": bool}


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
            select(CronJob.user_id, CronJob.project_id, CronJob.schedule)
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

    # Group by user_id; jobs are project-scoped, so warm the project's box.
    users_to_warm: dict[str, str] = {}  # user_id -> project_id
    for row in upcoming:
        user_id, project_id = row[0], row[1]
        if user_id not in users_to_warm:
            users_to_warm[user_id] = project_id or "default"

    # Warm up each user's container
    for user_id, project_id in users_to_warm.items():
        state = _warmup_state.get(user_id, {})

        # Cooldown check
        last_req = state.get("requested_at", 0)
        if now_ms - last_req < WARMUP_COOLDOWN_MS:
            continue

        # Check if container is already running
        from sandbox import provider
        from sandbox.ownership import owner_for

        owner = await owner_for(user_id)
        try:
            existing = await provider.resolve_user_container(owner)
        except Exception as e:
            log.info(f"Cron warmup skipped for user {user_id}: {e}")
            continue
        if existing and existing.status == ContainerStatus.RUNNING:
            _warmup_state[user_id] = {"requested_at": now_ms, "ready": True}
            continue

        # Trigger container creation
        log.info(f"Pre-warming container for user {user_id} (upcoming cron job)")
        _warmup_state[user_id] = {"requested_at": now_ms, "ready": False}

        try:
            await provider.ensure_user_container(owner, project_id)
            _warmup_state[user_id]["ready"] = True
            log.info(f"Container pre-warmed for user {user_id}")
        except Exception as e:
            log.warning(f"Warmup failed for user {user_id}: {e}")


def is_keepalive_user(user_id: str) -> bool:
    """Always False: no schedule may fire more often than the warmup lead.

    Validation keeps recurring jobs at least cron_min_interval_seconds (5
    minutes, mirrored by the clients) apart, which is WARMUP_LEAD_TIME_MS,
    so the keepalive set this used to read was always empty. Delete with its
    last caller, the container cleanup in api/ws.py.
    """
    return False
