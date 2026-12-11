"""Browser upload links: the key they write, how many may be open, and the daily sweep.

``POST /api/assets`` (api/assets.py) records a ``pending`` asset and signs a
PUT to its upload key, valid for ``UPLOAD_URL_TTL_SECONDS``. ``/complete``
copies the upload to the asset's own key and deletes it. An upload nobody
confirms counts toward no quota, and a link can write its upload key again
after ``/complete`` or a deletion. So one person holds at most
``OPEN_UPLOAD_CAP`` links open in a workspace, and the daily internal task
``asset_upload_sweep`` gives up uploads still pending after their link
expired and deletes the upload keys expired links left behind.
"""
import hashlib
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select, text

from core.identifier import ascending_floor
from core.log import create_logger
from db.base import get_db_session
from db.models.file_asset import FileAsset

log = create_logger("assets.uploads")

#: A 1 GB upload can exceed a 30-minute link on a slow connection.
UPLOAD_URL_TTL_SECONDS = 6 * 60 * 60
#: Upload links one person may hold open in a workspace. Web opens at most
#: four at once per tab (``PARALLEL_UPLOADS`` in frontend-v2
#: shared/api/assets.ts) and the app one at a time; both delete a link whose
#: upload failed, so fifty leaves room for several tabs and devices. A link
#: can store up to 5 GB (one OSS PUT) outside the quota until the sweep, so
#: the cap bounds that too.
OPEN_UPLOAD_CAP = 50
#: How long after its link expired an upload is left alone: a PUT started
#: just before the expiry gets this long to finish and be confirmed.
_GRACE = timedelta(hours=6)
#: Links a sweep looks at expired between ``_GRACE`` and ``_GRACE + _WINDOW``
#: ago. Daily runs overlap by a day, so one missed run leaves nothing behind
#: and a PUT that finished after one run is caught by the next.
_WINDOW = timedelta(days=2)
_BATCH = 500


def upload_key(oss_key: str) -> str:
    """Where the presigned PUT lands; /complete copies it to ``oss_key``.

    The PUT link stays valid for hours after /complete. Signing it for a key
    that no reader uses keeps a confirmed asset's bytes and size fixed.
    """
    folder, _, name = oss_key.rpartition("/")
    return f"{folder}/upload/{name}"


async def lock_open_uploads(db, user_id: str, workspace_id: str) -> int:
    """The upload links this person holds open in the workspace.

    Until ``db`` commits, their other attempts to open one wait here, so a
    burst cannot pass the cap together.
    """
    if db.bind.dialect.name == "postgresql":
        digest = hashlib.sha256(f"asset-uploads:{user_id}:{workspace_id}".encode()).digest()
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"),
                         {"key": int.from_bytes(digest[:8], "big", signed=True)})
    else:
        await db.execute(text("BEGIN IMMEDIATE"))
    issued_after = datetime.now(timezone.utc) - timedelta(seconds=UPLOAD_URL_TTL_SECONDS)
    return await db.scalar(select(func.count()).select_from(FileAsset).where(
        FileAsset.user_id == user_id, FileAsset.created_at > issued_after,
        FileAsset.workspace_id == workspace_id, FileAsset.source == "user",
        FileAsset.status == "pending", FileAsset.is_deleted.is_(False)))


async def sweep_expired_uploads(oss, *, now: datetime) -> tuple[int, int]:
    """(uploads given up, keys sent for deletion) for the links that expired in the sweep's window.

    A person's upload still pending is marked deleted and both its keys go;
    any other upload loses its upload key. Each batch commits before the
    bucket is touched.
    """
    from trajectory.artifacts import revoke_asset_in_tx

    until = now - timedelta(seconds=UPLOAD_URL_TTL_SECONDS) - _GRACE
    since = until - _WINDOW
    # Asset ids are minted in time order, so the primary key bounds the scan.
    cursor, ceiling = ascending_floor("asset", since), ascending_floor("asset", until)
    abandoned = deleted = 0
    while True:
        async with get_db_session() as db:
            rows = (await db.execute(select(FileAsset.id, FileAsset.oss_key, FileAsset.status).where(
                FileAsset.id > cursor, FileAsset.id < ceiling, FileAsset.source == "user",
                FileAsset.created_at >= since, FileAsset.created_at < until,
            ).order_by(FileAsset.id).limit(_BATCH))).all()
            keys = [upload_key(row.oss_key) for row in rows]
            pending = [row.id for row in rows if row.status == "pending"]
            # Recheck under the row lock: /complete may have confirmed one since.
            locked = (await db.scalars(select(FileAsset).where(
                FileAsset.id.in_(pending), FileAsset.status == "pending").with_for_update())).all() if pending else []
            for row in locked:
                keys.append(row.oss_key)
                if not row.is_deleted:
                    row.is_deleted, row.deleted_at = True, datetime.now(timezone.utc)
                    revoke_asset_in_tx(db, row.id, user_id=row.user_id, deleted_at=row.deleted_at)
                    abandoned += 1
        if keys:
            deleted += await oss.delete_objects(keys)
        if len(rows) < _BATCH:
            return abandoned, deleted
        cursor = rows[-1].id


async def run_sweep_task() -> None:
    """The daily internal maintenance task ``asset_upload_sweep`` (cron/internal_tasks.py)."""
    from core.oss import OssNotConfigured, get_oss

    try:
        oss = get_oss()
    except OssNotConfigured:
        return
    abandoned, deleted = await sweep_expired_uploads(oss, now=datetime.now(timezone.utc))
    if abandoned or deleted:
        log.info("Upload sweep gave up %d pending uploads and deleted up to %d keys", abandoned, deleted)
