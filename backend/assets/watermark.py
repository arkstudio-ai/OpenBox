"""Prepare public deliverables while retaining their server-only originals."""
import asyncio
from collections.abc import Awaitable, Callable
import io
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.partner import is_partner_session
from db.models.billing import PaymentOrder
from db.models.session import Session

_video_encoders = asyncio.Semaphore(2)


async def has_paid(db: AsyncSession, workspace_id: str) -> bool:
    return bool(await db.scalar(select(PaymentOrder.id).where(
        PaymentOrder.workspace_id == workspace_id,
        or_(PaymentOrder.status == "paid", PaymentOrder.paid_at.is_not(None)),
    ).limit(1)))


async def requires_delivery_watermark(db: AsyncSession, workspace_id: str, session_id: str | None) -> bool:
    if not workspace_id or await is_partner_session(db, session_id, workspace_id=workspace_id):
        return False
    return not await has_paid(db, workspace_id)


async def protects_image_delivery(workspace_id: str, session_id: str, *, entries: tuple[str, ...]) -> bool:
    from db.base import get_db_session

    if not workspace_id or not session_id:
        return False
    async with get_db_session() as db:
        entry = await db.scalar(select(Session.light_entry).where(
            Session.id == session_id, Session.workspace_id == workspace_id,
        ))
        return entry in entries and await requires_delivery_watermark(db, workspace_id, session_id)


def delivery_link(workspace_id: str, asset_id: str, preview_key: str) -> dict:
    suffix = PurePosixPath(preview_key).suffix
    return {"original_key": f"delivery-originals/{workspace_id}/{asset_id}{suffix}", "preview_key": preview_key}


def is_watermarked(asset) -> bool:
    return bool(asset.watermark and asset.oss_key == asset.watermark["preview_key"])


def clean_delivery_key(asset) -> str:
    marked = PurePosixPath(asset.watermark["preview_key"])
    return str(marked.parent / "unwatermarked" / marked.name)


def mark_image(data: bytes, mime: str) -> bytes:
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    output_format = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}[mime]
    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGBA")
    layer = Image.new("RGBA", image.size)
    canvas = ImageDraw.Draw(layer)
    font = ImageFont.load_default(size=max(8, min(image.width, image.height) // 16))
    _, _, text_width, text_height = canvas.textbbox((0, 0), "bossip", font=font, anchor="lt")
    padding = max(2, text_height // 4)
    margin = max(2, min(image.width, image.height) // 32)
    x = max(0, image.width - text_width - 2 * padding - margin)
    y = max(0, image.height - text_height - 2 * padding - margin)
    canvas.rounded_rectangle((x, y, x + text_width + 2 * padding, y + text_height + 2 * padding),
                             radius=padding, fill=(0, 0, 0, 174))
    canvas.text((x + padding, y + padding), "bossip", font=font, anchor="lt", fill=(255, 255, 255, 255))
    marked = Image.alpha_composite(image, layer)
    if output_format == "JPEG":
        marked = marked.convert("RGB")
    output = io.BytesIO()
    marked.save(output, format=output_format, **{"JPEG": {"quality": 95}, "WEBP": {"lossless": True}}.get(output_format, {}))
    return output.getvalue()


async def _encode_video(source: Path, destination: Path) -> None:
    mark = (
        "drawtext=font=DejaVu Sans:text=bossip:fontsize=h/24:fontcolor=white:"
        "box=1:boxcolor=black@0.68:boxborderw=6:x=w-tw-w/32:y=h-th-h/32"
    )
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-i", str(source),
        "-map", "0:v:0", "-map", "0:a?", "-filter_threads", "1",
        "-vf", f"pad=ceil(iw/2)*2:ceil(ih/2)*2,{mark}",
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-map_metadata", "-1", "-movflags", "+faststart", str(destination),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await process.wait()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError("Delivery video watermark encoding failed")


async def publish_video(oss, link: dict, max_bytes: int, *, processing_seconds: float = 360,
                        begin: Callable[[], Awaitable[bool]] | None = None) -> int | None:
    async with _video_encoders:
        if begin is not None and not await begin():
            return None
        async with asyncio.timeout(processing_seconds):
            with TemporaryDirectory(prefix="bossip-delivery-") as directory:
                source = Path(directory) / "original.mp4"
                output = Path(directory) / "marked.mp4"
                total = 0
                with source.open("wb") as file:
                    async for chunk in oss.get_object_chunks(link["original_key"]):
                        total += len(chunk)
                        if total > max_bytes:
                            raise RuntimeError("Delivery video exceeds the output size limit")
                        file.write(chunk)
                if total <= 0:
                    raise RuntimeError("Delivery video is empty")
                await _encode_video(source, output)
                size = output.stat().st_size
                if not 0 < size <= max_bytes:
                    raise RuntimeError("Watermarked delivery video exceeds the output size limit")
                await oss.put_object_file(link["preview_key"], output, content_type="video/mp4")
                return size
