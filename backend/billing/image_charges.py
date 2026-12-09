"""Reserve quoted image costs before the first POST and recover delivered charges by asset identity."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select, update

from billing import credit_cap, media
from billing.denomination import ONE, snapshot_ratio, video_ratio
from billing.service import BillingError, billing_mode, lock_balance
from core.log import create_logger
from db.base import get_db_session
from db.models.billing import ImageChargeReservation as Reservation
from db.models.file_asset import FileAsset
from db.models.session import Session

log = create_logger("billing.image_charges")
RETRY_INTERVAL = timedelta(minutes=1)
#: Output states no later step changes: delivered, refused, or left to an operator.
FINAL_OUTPUTS = ("ready", "rejected", "manual_review")


async def in_flight(db, *, since=None, workspace_id=None, session_id=None, exclude_key=None):
    """Credits held for unsettled image calls since ``since``: the workspace's room, or one session's cap.

    Like an unsettled video job, a hold stops counting after ``HOLD_WINDOW``
    in every budget; ``ImageChargeRecovery`` then settles it from what was delivered.
    The workspace also holds its held provider calls (``media.hold_call``). A
    session's cap does not: they settle as kinds the cap never counts
    (``credit_cap.MEDIA_KINDS``), so held they are not in flight for it either.
    """
    recent = datetime.now(timezone.utc) - media.HOLD_WINDOW
    since = recent if since is None else max(since, recent)
    scope = (Reservation.workspace_id == workspace_id if workspace_id is not None else
             (Reservation.session_id == session_id) & Reservation.key.not_like(f"{media.HELD_PREFIX}%"))
    if exclude_key is not None:
        scope &= Reservation.key != exclude_key
    query = select(Reservation.credits_per_cny, func.sum(Reservation.credits)).where(
        scope, Reservation.credits.is_not(None), Reservation.created_at >= since).group_by(Reservation.credits_per_cny)
    rows = await db.execute(query)
    total_cny = sum((amount / ratio for ratio, amount in rows), Decimal(0))
    return total_cny * (video_ratio() if workspace_id is not None else ONE)


async def reserve(ctx, key, asset_ids, model, tier, *, mark_submitting=None):
    """Commit account and session admission with the hold; never hold a DB lock across provider I/O."""
    mode = billing_mode()
    if mode == "enforce" and not ctx.workspace_id:
        raise BillingError("BILLING_SESSION_REQUIRED", "A billable workspace is required")
    price = media.quote_image(model, len(asset_ids), tier=tier)
    async with media._workspace_lock(ctx.workspace_id), credit_cap._session_lock(ctx.session_id), get_db_session() as db:
        account = await lock_balance(db, ctx.workspace_id) if mode == "enforce" else None
        await credit_cap.lock_reservation(db, ctx.session_id)
        session = await db.scalar(select(Session).where(Session.id == ctx.session_id).with_for_update())
        # Legacy/local callers may have no billable workspace in shadow mode.
        unmetered = mode == "off" or (not ctx.workspace_id and mode != "enforce")
        if session is None or (unmetered and not session.credit_cap):
            if session is None and mode == "enforce":
                raise BillingError("BILLING_SESSION_REQUIRED", "A billable session is required")
            if mark_submitting:
                await mark_submitting(db)
            return
        if session.workspace_id != ctx.workspace_id or session.user_id != ctx.user_id:
            raise BillingError("BILLING_SESSION_REQUIRED", "Image billing scope does not match the session")
        existing = await db.get(Reservation, key)
        if existing:
            if (existing.workspace_id, existing.user_id, existing.session_id, existing.asset_ids,
                existing.model, existing.tier) != (ctx.workspace_id, ctx.user_id, ctx.session_id, asset_ids, model, tier):
                raise BillingError("IMAGE_RESERVATION_CONFLICT", "Image reservation identity changed")
            if mark_submitting:
                await mark_submitting(db)
            return
        if price.credits is None and (mode == "enforce" or session.credit_cap):
            raise BillingError("IMAGE_PRICE_UNAVAILABLE", "The requested image generation has no confirmed price")
        if account is not None:
            await media.check_room_locked(db, account, "图片生成", price.credits,
                                          legacy_partner_weekly=bool(session.api_key_id), session_id=ctx.session_id)
        refusal = await credit_cap.check_locked(db, session, "image_gen", price.credits)
        if not refusal:
            if mark_submitting:
                await mark_submitting(db)
            now = datetime.now(timezone.utc)
            db.add(Reservation(key=key, workspace_id=ctx.workspace_id, user_id=ctx.user_id, session_id=ctx.session_id,
                               first_asset_id=asset_ids[0], asset_ids=asset_ids, model=model, tier=tier,
                               credits=price.credits, credits_per_cny=snapshot_ratio(price.snapshot), price={"model_id": price.model_id, "tier": price.tier,
                               "snapshot": price.snapshot, "cost": str(price.cost) if price.cost is not None else None},
                               created_at=now, check_after=now + RETRY_INTERVAL))
    if refusal:
        raise refusal


def delivered_quote(hold, count):
    requested = len(hold.asset_ids)
    if not 0 < count <= requested:
        raise ValueError("Image settlement quantity exceeds reservation")
    def portion(amount):
        return None if amount is None else (Decimal(amount) * count / requested).quantize(media.PRECISION)
    saved = hold.price
    cost = portion(saved.get("cost"))
    snapshot = {**saved["snapshot"], "images": count}
    if cost is not None:
        snapshot["cost_credits"] = str(cost)
    return media.MediaQuote(saved["model_id"], saved["tier"], count, portion(hold.credits), snapshot, cost)


class ImageChargeRecovery:
    """Charge the delivered outputs of a reservation once the others are final, and release the hold.

    An output left ``transfer_failed`` or ``outcome_unknown`` waits for the
    image effect reconcile, which recovers it or hands it to manual review.
    A hold older than ``HOLD_WINDOW`` no longer waits: what was delivered by
    then is charged and the rest released. A ``media.hold_call`` row has no
    outputs, so it is only deleted here, after its worker died mid-call.
    """
    name = "billing.image_settlements"

    async def recover(self):
        now = datetime.now(timezone.utc)
        expired = now - media.HOLD_WINDOW
        async with get_db_session() as db:
            candidates = (await db.execute(select(Reservation.key, Reservation.created_at < expired)
                .outerjoin(FileAsset, FileAsset.id == Reservation.first_asset_id)
                .where(Reservation.check_after <= now,
                       or_(FileAsset.status.in_(FINAL_OUTPUTS), Reservation.created_at < expired))
                .order_by(Reservation.check_after, Reservation.key).limit(50))).all()
        advanced = 0
        for key, stale in candidates:
            try:
                async with get_db_session() as db:
                    hold = await db.scalar(update(Reservation).where(Reservation.key == key, Reservation.check_after <= now)
                        .values(check_after=now + RETRY_INTERVAL).returning(Reservation))
                    if hold is None:
                        continue
                    rows = (await db.execute(select(FileAsset.status, FileAsset.size).where(
                        FileAsset.id.in_(hold.asset_ids), FileAsset.user_id == hold.user_id,
                        FileAsset.workspace_id == hold.workspace_id))).all()
                    final = len(rows) == len(hold.asset_ids) and all(
                        status in FINAL_OUTPUTS and (status != "ready" or size) for status, size in rows)
                    if not (final or stale):
                        continue
                    count = sum(status == "ready" and bool(size) for status, size in rows)
                    if count == 0:
                        await db.delete(hold)
                if count:
                    await media.settle_image(key=key, workspace_id=hold.workspace_id, user_id=hold.user_id,
                                             session_id=hold.session_id, model_id=hold.model, count=count, tier=hold.tier)
                advanced += 1
            except Exception:
                log.exception("Image charge settlement deferred key=%s", key)
        return advanced
