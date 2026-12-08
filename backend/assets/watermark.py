"""Prepare public deliverables while retaining their server-only originals."""
import asyncio
from collections.abc import Awaitable, Callable
import io
import re
from pathlib import Path, PurePosixPath
from secrets import token_hex
from tempfile import TemporaryDirectory

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.partner import is_partner_session
from db.models.billing import PaymentOrder
from db.models.session import Session

_video_encoders = asyncio.Semaphore(2)
_WATERMARK_FONT = Path(__file__).with_name("fonts") / "BossipDeliverySans-Medium.ttf"
_WATERMARK_LABEL = "bossip-AI创作"


class InvalidWatermarkMedia(RuntimeError):
    """The original cannot produce a valid watermarked deliverable."""


class WatermarkFontUnavailable(RuntimeError):
    """The bundled watermark font could not be loaded."""


class WatermarkOriginalUnavailable(RuntimeError):
    """The private original could not be copied for paid delivery."""


async def has_paid(db: AsyncSession, workspace_id: str) -> bool:
    from billing.creative_team import is_creative_team

    if await is_creative_team(db, workspace_id):
        return True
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
    # Public asset IDs and preview paths do not reveal the original's path.
    return {"original_key": f"delivery-originals/{workspace_id}/{asset_id}/{token_hex(16)}{suffix}",
            "preview_key": preview_key}


def is_watermarked(asset) -> bool:
    return bool(asset.watermark and asset.oss_key == asset.watermark["preview_key"])


def clean_delivery_key(asset) -> str:
    marked = PurePosixPath(asset.watermark["preview_key"])
    return str(marked.parent / "unwatermarked" / marked.name)


async def copy_original_for_removal(oss, asset) -> tuple[str, int]:
    """Copy an already authorized asset's private original to its clean destination."""
    key = clean_delivery_key(asset)
    original = asset.watermark["original_key"]
    try:
        async with asyncio.timeout(15):
            copied = await oss.copy(original, key)
    except Exception:
        copied = None
    if not copied:
        # A copy that finished after its request failed is accepted only if
        # it matches the original byte for byte (same size and ETag).
        try:
            async with asyncio.timeout(15):
                candidate = await oss.head(key)
                source = await oss.head(original) if candidate else None
        except Exception as error:
            raise WatermarkOriginalUnavailable from error
        if source and source.get("etag") and all(candidate.get(field) == source.get(field)
                                                 for field in ("size", "etag")):
            copied = candidate
    if not copied or not copied.get("size"):
        raise WatermarkOriginalUnavailable
    return key, copied["size"]


def check_watermark_font() -> None:
    """Raise unless the bundled font loads; called at startup, before any delivery needs it."""
    _watermark_badge(64, 64)


def _watermark_badge(width: int, height: int):
    """Render the common RGBA badge and locate its bottom-right anchor."""
    from PIL import Image, ImageDraw, ImageFont

    short_side = min(width, height)
    font_size = max(8, short_side // 32)
    try:
        # Opening the bundled file prevents Pillow from searching system fonts.
        with _WATERMARK_FONT.open("rb") as file:
            font = ImageFont.truetype(file, size=font_size)
    except OSError as error:
        raise WatermarkFontUnavailable(f"Cannot load delivery watermark font: {_WATERMARK_FONT.name}") from error
    stroke = font_size // 24
    left, top, right, bottom = font.getbbox(_WATERMARK_LABEL, stroke_width=stroke)
    pad_x, pad_y = max(3, font_size // 4), max(2, font_size // 8)
    badge = Image.new("RGBA", (right - left + 2 * pad_x, bottom - top + 2 * pad_y))
    draw = ImageDraw.Draw(badge)
    draw.rounded_rectangle((0, 0, badge.width - 1, badge.height - 1),
                           radius=max(2, font_size // 6), fill=(27, 32, 39, 108))
    draw.text((pad_x - left, pad_y - top), _WATERMARK_LABEL, font=font, fill=(248, 250, 252, 255),
              stroke_width=stroke, stroke_fill=(18, 23, 28, 170))
    margin = max(2, short_side // 32)
    return badge, (max(0, width - badge.width - margin), max(0, height - badge.height - margin))


def mark_image(data: bytes, mime: str) -> bytes:
    from PIL import Image, ImageOps

    output_format = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}[mime]
    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGBA")
    badge, origin = _watermark_badge(*image.size)
    image.alpha_composite(badge, origin)
    if output_format == "JPEG":
        image = image.convert("RGB")
    output = io.BytesIO()
    image.save(output, format=output_format, **{"JPEG": {"quality": 95}, "WEBP": {"lossless": True}}.get(output_format, {}))
    return output.getvalue()


async def _ffmpeg(*args: str, capture_stderr: bool = False) -> bytes:
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-hide_banner", *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE if capture_stderr else asyncio.subprocess.DEVNULL,
    )
    try:
        _, stderr = await process.communicate()
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
    if process.returncode:
        raise RuntimeError("Delivery video watermark encoding failed")
    return stderr or b""


async def _encode_video(source: Path, destination: Path) -> None:
    if not _WATERMARK_FONT.is_file():
        raise WatermarkFontUnavailable(f"Cannot load delivery watermark font: {_WATERMARK_FONT.name}")
    # Read the first displayed frame so rotated sources use the intended axes.
    probe = await _ffmpeg("-v", "info", "-i", str(source), "-map", "0:v:0", "-vf", "showinfo",
                          "-frames:v", "1", "-f", "null", "-", capture_stderr=True)
    size = re.search(rb"\bs:(\d+)x(\d+)\b", probe)
    if size is None:
        raise InvalidWatermarkMedia("Delivery video has no displayable frame")
    width, height = map(int, size.groups())
    badge, (x, y) = _watermark_badge(width, height)
    with TemporaryDirectory(prefix="bossip-badge-") as directory:
        badge_path = Path(directory) / "badge.png"
        badge.save(badge_path)
        await _ffmpeg(
            "-v", "error", "-y", "-i", str(source), "-i", str(badge_path),
            "-filter_complex_threads", "1", "-filter_complex",
            f"[0:v:0]pad=ceil(iw/2)*2:ceil(ih/2)*2[base];[base][1:v]overlay={x}:{y}:format=yuv444[marked]",
            "-map", "[marked]", "-map", "0:a?",
            "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-map_metadata", "-1", "-movflags", "+faststart", str(destination),
        )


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
                            raise InvalidWatermarkMedia("Delivery video exceeds the output size limit")
                        file.write(chunk)
                if total <= 0:
                    raise InvalidWatermarkMedia("Delivery video is empty")
                await _encode_video(source, output)
                size = output.stat().st_size
                if not 0 < size <= max_bytes:
                    raise InvalidWatermarkMedia("Watermarked delivery video is empty or exceeds the output size limit")
                await oss.put_object_file(link["preview_key"], output, content_type="video/mp4")
                return size
