"""Image bytes, deterministic reservations and the owned FileAsset projection."""
from __future__ import annotations

import re
from typing import Any

from core.log import create_logger
from tool.framework.tool import ToolContext

log = create_logger("image.assets")
MAX_OUTPUT_BYTES = 50 * 1024 * 1024


async def download_generated_url(url: str) -> bytes:
    import httpx

    data = bytearray()
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise RuntimeError(f"generated image URL returned HTTP {response.status_code}")
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_OUTPUT_BYTES:
                    raise RuntimeError("generated image exceeds the 50 MB output limit")
    return bytes(data)


def detect_output(data: bytes, fallback_format: str) -> tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    fallback = "jpg" if fallback_format == "jpeg" else fallback_format
    return f"image/{'jpeg' if fallback == 'jpg' else fallback}", fallback


async def upload_bytes(oss, key: str, mime: str, data: bytes) -> int:
    import hashlib
    import httpx

    url = oss.presign_put(key, mime, expires_sec=600)
    upload_error: Exception | None = None
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            response = await client.put(url, content=data, headers={"Content-Type": mime})
        if response.status_code not in (200, 201, 204):
            upload_error = RuntimeError(
                f"OSS upload failed (HTTP {response.status_code})"
            )
    except Exception as exc:
        upload_error = exc
    head = await oss.head(key)
    if not head or int(head.get("size") or 0) != len(data):
        if upload_error is not None:
            raise upload_error
        raise RuntimeError("generated image is missing from OSS after upload")
    etag = str(head.get("etag") or "").strip('"').casefold()
    if re.fullmatch(r"[0-9a-f]{32}", etag):
        digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
        if etag != digest:
            raise RuntimeError("generated image OSS digest does not match the provider output")
    elif upload_error is not None:
        # After a lost/failed PUT response, matching length alone cannot prove
        # that this deterministic key contains these paid provider bytes.
        raise upload_error
    return head["size"] or len(data)


async def upload_delivery(oss, key: str, mime: str, data: bytes, watermark: dict | None) -> int:
    if watermark:
        import asyncio

        from assets.watermark import mark_image

        preview = await asyncio.to_thread(mark_image, data, mime)
        await upload_bytes(oss, watermark["original_key"], mime, data)
        data = preview
    return await upload_bytes(oss, key, mime, data)


def reserved_image_id(operation_key: str, index: int) -> str:
    import hashlib

    digest = hashlib.sha256(f"{operation_key}:{index}".encode("utf-8")).hexdigest()[:32]
    return f"asset_img_{digest}"


async def fence_image_write(db, ctx: ToolContext | None) -> None:
    run_fence = getattr(ctx, "run_fence", None) if ctx is not None else None
    if run_fence is None:
        return
    from agent.driver import assert_run_fence_locked

    session_id, run_id, generation = run_fence
    await assert_run_fence_locked(
        db,
        session_id=session_id,
        user_id=ctx.user_id,
        run_id=run_id,
        generation=generation,
    )


async def set_reserved_image_status(
    rows: list[Any],
    status: str,
    *,
    ctx: ToolContext | None,
    expected: set[str] | None = None,
) -> bool:
    from sqlalchemy import update

    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    ids = [row.id for row in rows]
    async with get_db_session() as db:
        await fence_image_write(db, ctx)
        conditions = [FileAsset.id.in_(ids)]
        if ctx is not None and ctx.user_id:
            conditions.append(FileAsset.user_id == ctx.user_id)
        else:
            owners = {str(getattr(row, "user_id", "") or "") for row in rows}
            if len(owners) != 1 or not next(iter(owners)):
                raise RuntimeError("image reservations do not have one durable owner")
            conditions.append(FileAsset.user_id == next(iter(owners)))
        if expected:
            conditions.append(FileAsset.status.in_(tuple(expected)))
        result = await db.execute(
            update(FileAsset)
            .where(*conditions)
            .values(status=status)
            .execution_options(synchronize_session=False)
        )
        if status == "rejected" and result.rowcount == len(ids):
            from sqlalchemy import select
            from db.models.billing import ImageChargeReservation

            holds = await db.scalars(select(ImageChargeReservation).where(
                ImageChargeReservation.first_asset_id.in_(ids)).with_for_update())
            for hold in holds:
                # A rejected first output does not release the other paid outputs.
                if set(hold.asset_ids).issubset(ids):
                    await db.delete(hold)
        return result.rowcount == len(ids)


async def notify_image_failure(ctx: ToolContext) -> None:
    """Durable feedback independent of a later model response, deduped per call."""
    if not ctx.user_id or not ctx.session_id or not ctx.part_id:
        return
    try:
        from db.base import get_db_session
        from db.models.session import Session
        from notifications.events import emit
        async with get_db_session() as db:
            session = await db.get(Session, ctx.session_id)
            if session is None or session.user_id != ctx.user_id or session.is_deleted:
                return
            await emit(db, user_id=ctx.user_id, workspace_id=session.workspace_id,
                       session_id=ctx.session_id, kind="task_failed",
                       event_key=f"image:{getattr(ctx, '_image_notification_key', None) or ctx.part_id}:failed",
                       name="图片处理")
    except Exception:
        log.warning("image failure notification could not be persisted", exc_info=True)
