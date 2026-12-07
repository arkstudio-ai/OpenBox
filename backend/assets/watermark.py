"""Prepare public deliverables while retaining their server-only originals."""
import asyncio
import io
from pathlib import Path, PurePosixPath
from secrets import token_hex
from tempfile import TemporaryDirectory

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.models.billing import PaymentOrder
from db.models.session import Session

_video_encoders = asyncio.Semaphore(2)


async def has_paid(db: AsyncSession, workspace_id: str) -> bool:
    return bool(await db.scalar(select(PaymentOrder.id).where(
        PaymentOrder.workspace_id == workspace_id,
        or_(PaymentOrder.status == "paid", PaymentOrder.paid_at.is_not(None)),
    ).limit(1)))


async def protects_image_delivery(workspace_id: str, session_id: str, *, entries: tuple[str, ...]) -> bool:
    from db.base import get_db_session

    if not workspace_id or not session_id:
        return False
    async with get_db_session() as db:
        entry = await db.scalar(select(Session.light_entry).where(
            Session.id == session_id, Session.workspace_id == workspace_id,
        ))
        return entry in entries and not await has_paid(db, workspace_id)


def delivery_link(workspace_id: str, asset_id: str, preview_key: str) -> dict:
    suffix = PurePosixPath(preview_key).suffix
    # Public asset IDs and preview paths do not reveal the original's path.
    return {"original_key": f"delivery-originals/{workspace_id}/{asset_id}/{token_hex(16)}{suffix}",
            "preview_key": preview_key}


def is_watermarked(asset) -> bool:
    return bool(asset.watermark and asset.oss_key == asset.watermark["preview_key"])


def clean_delivery_key(asset) -> str:
    marked = PurePosixPath(asset.watermark["preview_key"])
    return str(marked.parent / "unwatermarked" / marked.name)


def _badge(font_size: int):
    from PIL import Image, ImageDraw, ImageFont

    font = ImageFont.load_default(size=font_size)
    _, _, width, height = font.getbbox("bossip", anchor="lt")
    padding = max(2, height // 4)
    dimensions = width + 2 * padding, height + 2 * padding
    badge = Image.new("RGBA", dimensions)
    canvas = ImageDraw.Draw(badge)
    canvas.rounded_rectangle((0, 0, dimensions[0] - 1, dimensions[1] - 1),
                             radius=padding, fill=(0, 0, 0, 174))
    canvas.text((padding, padding), "bossip", font=font, anchor="lt", fill=(255, 255, 255, 255))
    return badge


def mark_image(data: bytes, mime: str) -> bytes:
    from PIL import Image, ImageOps

    output_format = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}[mime]
    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGBA")
    badge = _badge(max(8, min(image.width, image.height) // 16))
    margin = max(2, min(image.width, image.height) // 32)
    image.alpha_composite(badge, (max(0, image.width - badge.width - margin),
                                  max(0, image.height - badge.height - margin)))
    if output_format == "JPEG":
        image = image.convert("RGB")
    output = io.BytesIO()
    image.save(output, format=output_format, **{"JPEG": {"quality": 95}, "WEBP": {"lossless": True}}.get(output_format, {}))
    return output.getvalue()


async def _encode_video(source: Path, destination: Path) -> None:
    badge = destination.with_suffix(".png")
    await asyncio.to_thread(_badge(72).save, badge)
    # FFmpeg builds may omit drawtext. Scale the same PNG badge used for images.
    filters = (
        "[0:v]pad=ceil(iw/2)*2:ceil(ih/2)*2[base];"
        "[1:v][base]scale2ref=w=oh*mdar:h=ih/12[badge][video];"
        "[video][badge]overlay=x=W-w-W/32:y=H-h-H/32[out]"
    )
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", "-i", str(source), "-i", str(badge),
        "-filter_complex_threads", "1", "-filter_complex", filters, "-map", "[out]", "-map", "0:a?",
        "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-map_metadata", "-1", "-movflags", "+faststart", str(destination),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        await asyncio.wait_for(process.wait(), timeout=300)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError("Delivery video watermark encoding failed")


async def publish_video(oss, link: dict, max_bytes: int) -> int:
    async with _video_encoders:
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
