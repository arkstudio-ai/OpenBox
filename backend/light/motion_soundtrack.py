"""Apply a private source's soundtrack to a completed motion video."""
from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterable
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import NamedTuple

from light.media_motion_spec import MOTION_OSS_PREFIX
from light.mode import LightError
from tool.video_providers import VideoRequestError

DIALOGUE_ERROR = "成片使用原片声音时，模板和所有样片必须声明无对白。"
VOICE_ERROR = "成片使用原片声音与主角音色参考只能选一项。"
SOURCE_ERROR = "请先选用在所选区间内带声音的原片。"
SILENT_PERFORMANCE = "Keep all characters from speaking or moving their lips as if speaking."


class Soundtrack(NamedTuple):
    original_key: str
    start_sec: float


class SoundtrackError(VideoRequestError):
    """Safe diagnostic for failure to replace the audio in a finished take."""


def sealed_source(spec: dict) -> Soundtrack:
    """Resolve the soundtrack from a stored edition, never the public pin."""
    source = spec.get("source") or {}
    key = source.get("original_key") or ""
    start = source.get("soundtrack_start_sec")
    if (
        not spec.get("use_original_soundtrack") or not key.startswith(MOTION_OSS_PREFIX)
        or ".." in PurePosixPath(key).parts or not isinstance(start, (int, float)) or not 0 <= start <= 3600
    ):
        raise SoundtrackError("找不到已审核模板的原片音轨。")
    return Soundtrack(key, start)


async def edition_source(db, edition_id: str) -> Soundtrack:
    from db.models.media_template import MediaTemplateEdition

    row = await db.get(MediaTemplateEdition, edition_id)
    return sealed_source((row.motion_spec or {}) if row else {})


async def for_job(job, ctx) -> Soundtrack | None:
    """Recover source identity from the admitted request on every finalization attempt."""
    data = (job.request_data or {}).get("motion_soundtrack")
    if not data:
        return None
    if edition := data.get("edition_id"):
        from db.base import get_db_session

        async with get_db_session() as db:
            return await edition_source(db, edition)
    from light.motion_workshop_media import _asset, _scope

    await _scope(ctx)
    asset = await _asset(ctx, data["asset_id"], "video")
    return Soundtrack(asset.oss_key, data["start_sec"])


async def _encode(video: Path, source: str, start: float, output: Path) -> None:
    from light.motion_workshop_media import _run, _VIDEO_CONTAINERS

    local_video = ("-protocol_whitelist", "file", "-format_whitelist", "mov")
    source_protocols = "http,https,tcp,tls" if source.startswith(("http://", "https://")) else "file"
    try:
        result = await _run(
            "ffprobe", "-v", "error", *local_video, "-select_streams", "v:0",
            "-show_entries", "stream=duration", "-of", "json", str(video), timeout=25,
        )
        seconds = float(json.loads(result)["streams"][0]["duration"])
        if not math.isfinite(seconds) or not 0 < seconds <= 61:
            raise ValueError("invalid video duration")
        # Limit the decoded audio before reversing it to fade its actual tail.
        # Padding then carries the track through the last frame of short sources.
        audio_filter = (
            f"aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,atrim=end={seconds:.6f},"
            f"areverse,afade=t=in:d={min(0.2, seconds):.6f},areverse,asetpts=N/SR/TB,"
            f"apad=whole_dur={seconds:.6f},atrim=end={seconds:.6f}"
        )
        await _run(
            "ffmpeg", "-nostdin", "-v", "error", *local_video, "-i", str(video),
            "-rw_timeout", "12000000", "-format_whitelist", _VIDEO_CONTAINERS, "-protocol_whitelist", source_protocols,
            "-ss", str(start), "-t", f"{seconds:.6f}", "-i", source,
            "-map", "0:v:0", "-map", "1:a:0", "-map_metadata", "-1", "-map_chapters", "-1",
            "-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-af", audio_filter, "-movflags", "+faststart",
            str(output), timeout=120,
        )
    except (LightError, KeyError, ValueError, IndexError, TypeError) as exc:
        raise SoundtrackError("成片声音处理失败，请检查原片音轨后重试。") from exc


async def apply_file(oss, video: Path, soundtrack: Soundtrack, output: Path) -> None:
    """Mix once after picture assembly, before the output is published."""
    source = oss.presign_get(soundtrack.original_key, expires_sec=300, internal=True)
    await _encode(video, source, soundtrack.start_sec, output)


async def apply_stream(
    oss, chunks: AsyncIterable[bytes], *, original_key: str, start_sec: float, output_key: str, max_bytes: int,
) -> int:
    """Stream the finished picture to disk and publish only the mixed MP4."""
    async with asyncio.timeout(240):
        with TemporaryDirectory(prefix="motion-soundtrack-") as directory:
            video, output = Path(directory) / "video.mp4", Path(directory) / "mixed.mp4"
            size = 0
            with video.open("wb") as file:
                async for chunk in chunks:
                    size += len(chunk)
                    if size > max_bytes:
                        raise SoundtrackError("成片文件超过允许大小。")
                    file.write(chunk)
            if not size:
                raise SoundtrackError("未收到可处理的成片。")
            await apply_file(oss, video, Soundtrack(original_key, start_sec), output)
            size = output.stat().st_size
            if not 0 < size <= max_bytes:
                raise SoundtrackError("成片文件为空或超过允许大小。")
            await oss.put_object_file(output_key, output, content_type="video/mp4")
            return size
