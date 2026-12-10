"""Lease-based push worker. Provider acceptance is not proof of device arrival."""
import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, delete, or_, select

from auth.mobile import cancel_deliveries, mobile_transaction, now, utc
from core.log import create_logger
from db.base import get_db_session
from db.models.push import PushDelivery, PushMessage
from notifications.providers import SendResult
from notifications.store import can_receive, valid_binding
from notifications import presence
from notifications.events import guard_valid

log = create_logger("push")
#: Outbox rows stay this long after their message expired, like expired inbox
#: rows (inbox.EXPIRED_RETENTION), for delivery diagnostics.
RETENTION = timedelta(days=30)
#: Messages one page of the prune walk reads, in primary-key order.
PRUNE_BATCH = 1000
#: How long one run of ``push_prune`` walks: the cron tick waits for it.
PRUNE_BUDGET = timedelta(seconds=3)
#: How often ``push_prune`` runs (cron/internal_tasks.py): soon enough to finish a long walk.
PRUNE_INTERVAL = timedelta(minutes=10)
#: A finished walk starts again this much later.
PRUNE_EVERY = timedelta(days=1)

# This process's walk: the key its next run continues after (None once the
# walk read the last page), and when a finished walk starts again.
_walk_after: str | None = None
_next_walk_at: datetime | None = None


@dataclass(frozen=True)
class ClaimedDelivery:
    id: str
    lease_id: str
    provider: str
    token: str
    environment: str
    payload: dict
    ttl: int


async def claim_delivery(enabled):
    async with mobile_transaction() as db:
        rows = list((await db.scalars(select(PushDelivery).where(or_(
            and_(PushDelivery.status == "pending", PushDelivery.available_at <= now()),
            and_(PushDelivery.status == "sending", PushDelivery.lease_until <= now()),
        )).order_by(PushDelivery.available_at).limit(50).with_for_update(skip_locked=True))).all())
        for row in rows:
            message = await db.get(PushMessage, row.message_id)
            device = await valid_binding(db, row)
            if (not device or not message or utc(message.expires_at) <= now()
                    or not await can_receive(db, row.user_id, message.workspace_id, message.payload.get("sessionId"))
                    or not await guard_valid(db, message)):
                row.status, row.error = "cancelled", "expired_or_revoked"
                row.lease_id, row.lease_until = None, None
                continue
            decision = await presence.for_delivery(db, row)
            if decision.action != "allow":
                row.lease_id, row.lease_until = None, None
                if decision.action == "suppress":
                    row.status, row.error = "cancelled", "app_foreground"
                else:
                    row.status, row.available_at, row.error = "pending", decision.until, "presence_" + decision.state
                continue
            if row.attempts >= 8:
                row.status, row.error = "failed", "retry_exhausted"
                continue
            if device.provider not in enabled:
                # Don't block ready providers behind an unconfigured channel.
                row.status, row.available_at = "pending", now() + timedelta(seconds=60)
                continue
            row.status, row.lease_id, row.error = "sending", uuid4().hex, None
            row.lease_until = now() + timedelta(seconds=60)
            row.attempts += 1
            return ClaimedDelivery(row.id, row.lease_id, device.provider, device.token,
                                   device.apns_environment, {k: v for k, v in message.payload.items() if k != "guard"},
                                   max(1, int((utc(message.expires_at) - now()).total_seconds())))
    return None


async def still_sendable(claim):
    """Recheck after claim, immediately before provider I/O. Native foreground
    suppression covers the unavoidable race once the provider accepts a push.
    """
    async with mobile_transaction() as db:
        row = await db.get(PushDelivery, claim.id)
        if not row or row.status != "sending" or row.lease_id != claim.lease_id:
            return False
        message = await db.get(PushMessage, row.message_id)
        decision = await presence.for_delivery(db, row)
        if (not await valid_binding(db, row) or not message or utc(message.expires_at) <= now()
                or not await can_receive(db, row.user_id, message.workspace_id, message.payload.get("sessionId"))
                or not await guard_valid(db, message) or decision.action == "suppress"):
            row.status, row.error = "cancelled", "state_changed_before_send"
            row.lease_id, row.lease_until = None, None
            return False
        if decision.action == "defer":
            # A late background report can renew the settle window after the
            # claim. Keep the notification queued; no provider I/O took place.
            row.status, row.available_at, row.error = "pending", decision.until, "presence_" + decision.state
            row.attempts = max(0, row.attempts - 1)
            row.lease_id, row.lease_until = None, None
            return False
        return True


async def settle_delivery(claim: ClaimedDelivery, result: SendResult):
    async with mobile_transaction() as db:
        row = await db.get(PushDelivery, claim.id)
        if not row or row.status != "sending" or row.lease_id != claim.lease_id:
            return
        device = await valid_binding(db, row)
        if not device:
            row.status, row.error = "cancelled", "binding_revoked"
        elif result.ok:
            row.status, row.provider_message_id, row.error = "accepted", result.message_id, None
        elif result.invalid_device:
            device.enabled = False
            await cancel_deliveries(db, row.user_id, binding_id=row.binding_id)
            row.status, row.error = "failed", result.error
        elif result.retry and row.attempts < 8:
            row.status, row.error = "pending", result.error
            row.available_at = now() + timedelta(seconds=min(300, 2 ** row.attempts))
        else:
            row.status, row.error = "failed", result.error
        row.lease_id, row.lease_until = None, None


class PushWorker:
    def __init__(self, providers):
        self.providers = providers
        self.task = None

    def start(self):
        if self.providers.enabled and self.task is None:
            self.task = asyncio.create_task(self._run())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        await self.providers.close()

    async def tick(self):
        for _ in range(20):
            claim = await claim_delivery(self.providers.enabled)
            if not claim:
                break
            if not await still_sendable(claim):
                continue
            result = await self.providers.send(claim.provider, claim.token, claim.environment, claim.payload, ttl=claim.ttl)
            await settle_delivery(claim, result)

    async def _run(self):
        while True:
            try:
                await self.tick()
            except Exception as error:
                log.warning("Push worker deferred: %s", type(error).__name__)
            await asyncio.sleep(1)


async def prune_expired(*, retention: timedelta = RETENTION, batch: int = PRUNE_BATCH,
                        budget: timedelta | None = None, after: str | None = None) -> tuple[int, str | None]:
    """Walk the outbox by primary key after ``after``, deleting messages that expired ``retention`` ago.

    Returns how many messages it deleted, with their deliveries, and the last
    key it read once ``budget`` ran out (None: it read the last page, or no
    budget was given). ``expires_at`` has no index: a page is the next
    ``batch`` keys, so no read scans the table, and the expired ones among
    them are deleted. No claim sends an expired message, and no producer
    repeats an event key that late, so dropping its ``(user_id, event_key)``
    dedupe is safe. Only the deletes take the binding guard, each page's in
    a transaction of its own, like a claim, so a backlog never holds the
    guard long or races a claim's row locks.
    """
    cutoff = now() - retention
    deadline = None if budget is None else time.monotonic() + budget.total_seconds()
    removed = 0
    while True:
        async with get_db_session(read_only=True) as db:
            page = (await db.execute(select(PushMessage.id, PushMessage.expires_at)
                                     .where(*([PushMessage.id > after] if after is not None else []))
                                     .order_by(PushMessage.id).limit(batch))).all()
        expired = [message_id for message_id, expires_at in page if utc(expires_at) < cutoff]
        if expired:
            async with mobile_transaction() as db:
                await db.execute(delete(PushDelivery).where(PushDelivery.message_id.in_(expired)))
                removed += (await db.execute(delete(PushMessage).where(PushMessage.id.in_(expired)))).rowcount
        if len(page) < batch:
            return removed, None
        after = page[-1].id
        if deadline is not None and time.monotonic() >= deadline:
            return removed, after


async def run_prune_task() -> None:
    """The internal maintenance task ``push_prune`` (cron/internal_tasks.py, every ``PRUNE_INTERVAL``).

    A walk over the whole outbox starts once a day (``PRUNE_EVERY``). Message
    ids are random (uuid4), so expired messages lie anywhere in key order and
    only a whole walk finds them all. The cron tick runs the task inline, so
    a run stops once it walked for ``PRUNE_BUDGET`` and the next run continues
    the walk where it stopped, until it is done. The walk is this process's: a
    restart, or another replica that claims a run, walks on its own. A walk
    deletes only what has expired, so walking twice costs reads, never rows.
    """
    global _walk_after, _next_walk_at
    if _walk_after is None and _next_walk_at is not None and now() < _next_walk_at:
        return
    removed, _walk_after = await prune_expired(batch=PRUNE_BATCH, budget=PRUNE_BUDGET, after=_walk_after)
    if _walk_after is None:
        _next_walk_at = now() + PRUNE_EVERY
    if removed:
        log.info("Pruned %d expired push messages", removed)
