"""Apply a private source's soundtrack to a completed motion video."""
from __future__ import annotations

import asyncio
import json
import math
import subprocess
import sys
from array import array
from collections.abc import AsyncIterable, Awaitable, Callable
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import NamedTuple

import aiofiles

from core.oss import OssError, OssNotConfigured
from light.media_motion_spec import MOTION_OSS_PREFIX, SEGMENT_SECONDS
from light.mode import LightError
from tool.video_providers import VideoRequestError

DIALOGUE_ERROR = "成片使用原片声音时，模板和所有样片必须声明无对白。"
VOICE_ERROR = "成片使用原片声音与主角音色参考只能选一项。"
SOURCE_ERROR = "请先选用在所选区间内带声音的原片。"
CUTS_ERROR = "使用原片声音时，各片段必须每隔 15 秒连续取样。"
WINDOW_ERROR = "所选连续区间不能超出原片画面时长。"
SILENT_PERFORMANCE = "Keep all characters from speaking or moving their lips as if speaking."
PROCESSING_SECONDS = 240
_LOCAL_INPUT = ("-protocol_whitelist", "file", "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mpegts,avi")
_MAX_SOURCE_BYTES = 1024 ** 3
_SAMPLE_RATE = 8_000
# Below roughly -60 dBFS is silence for the purpose of checking a source window.
_MIN_PEAK = 32

_FALLBACK_NOTICES = {
    "zh-CN": "声音替换未完成，已交付保留生成声音的成片。",
    "en-US": "Sound replacement was unavailable. This video retains the generated sound.",
    "vi-VN": "Không thể thay âm thanh. Video này giữ âm thanh được tạo.",
}


class Soundtrack(NamedTuple):
    original_key: str
    start_sec: float


class SoundtrackError(VideoRequestError):
    """A temporary failure when replacing sound."""


class UnavailableSoundtrack(SoundtrackError):
    """The sealed source or selected window cannot provide a usable soundtrack."""


def fallback_notice(locale: str | None = None) -> str:
    return _FALLBACK_NOTICES.get(locale, _FALLBACK_NOTICES["zh-CN"])


def check_contiguous(starts: list[float]) -> None:
    if starts and any(not math.isclose(start, starts[0] + offset * SEGMENT_SECONDS, rel_tol=0, abs_tol=1e-6)
                      for offset, start in enumerate(starts)):
        raise ValueError(CUTS_ERROR)


def sealed_source(spec: dict) -> Soundtrack:
    """Resolve the soundtrack from a stored edition, never the public pin."""
    source = spec.get("source") or {}
    key = source.get("original_key") or ""
    start = source.get("soundtrack_start_sec")
    if (
        not spec.get("use_original_soundtrack") or not key.startswith(MOTION_OSS_PREFIX)
        or ".." in PurePosixPath(key).parts or not isinstance(start, (int, float)) or not 0 <= start <= 3600
    ):
        raise UnavailableSoundtrack(SOURCE_ERROR)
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
    try:
        asset = await _asset(ctx, data["asset_id"], "video")
    except LightError as exc:
        if exc.status != 404:
            raise
        raise UnavailableSoundtrack(SOURCE_ERROR) from None
    return Soundtrack(asset.oss_key, data["start_sec"])


def _track_probe(path: Path) -> tuple[str, ...]:
    return ("ffprobe", "-v", "error", *_LOCAL_INPUT, "-show_entries",
            "stream=codec_type,duration", "-of", "json", str(path))


def _picture_packet_probe(path: Path) -> tuple[str, ...]:
    return ("ffprobe", "-v", "error", *_LOCAL_INPUT, "-select_streams", "v:0",
            "-show_entries", "packet=pts_time,duration_time", "-of", "json", str(path))


def _audio_probe(path: Path, start: float, seconds: float) -> tuple[str, ...]:
    return ("ffmpeg", "-nostdin", "-v", "error", *_LOCAL_INPUT, "-ss", str(start), "-i", str(path),
            "-map", "0:a:0", "-t", f"{seconds:.6f}", "-ar", str(_SAMPLE_RATE), "-ac", "2",
            "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1")


def _tracks(data: bytes) -> list[dict]:
    return json.loads(data).get("streams") or []


def _duration(track: dict) -> float | None:
    try:
        value = float(track.get("duration"))
    except (ValueError, TypeError):
        return None
    return value if math.isfinite(value) and value > 0 else None


def _packet_duration(data: bytes) -> float:
    # A fragmented MP4 may have no stream duration. Measure the first and
    # last displayed video packet instead of using a longer audio/container duration.
    packets = []
    for row in json.loads(data).get("packets", []):
        try:
            pts, duration = float(row["pts_time"]), float(row["duration_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(pts) and math.isfinite(duration) and duration > 0:
            packets.append((pts, pts + duration))
    if not packets:
        raise UnavailableSoundtrack(SOURCE_ERROR)
    return max(end for _, end in packets) - min(start for start, _ in packets)


def _window_ok(duration: float, start: float, seconds: float) -> None:
    if start < 0 or not 0 < seconds <= 61 or start + seconds > duration + 1e-6:
        raise UnavailableSoundtrack(WINDOW_ERROR)


def _require_audible(pcm: bytes) -> None:
    samples = array("h", pcm)
    if sys.byteorder == "big":
        samples.byteswap()
    if not any(abs(sample) > _MIN_PEAK for sample in samples):
        raise UnavailableSoundtrack(SOURCE_ERROR)


def _source_video(tracks: list[dict]) -> dict:
    video = next((track for track in tracks if track.get("codec_type") == "video"), None)
    if video is None or not any(track.get("codec_type") == "audio" for track in tracks):
        raise UnavailableSoundtrack(SOURCE_ERROR)
    return video


def validate_local_source(path: Path, start: float, seconds: float) -> None:
    """Check the same source window in the synchronous seed validation command."""
    def read(args, timeout):
        try:
            return subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  timeout=timeout).stdout
        except subprocess.CalledProcessError:
            raise UnavailableSoundtrack(SOURCE_ERROR) from None
        except (OSError, subprocess.TimeoutExpired):
            raise SoundtrackError("无法完成原片音轨检查，请重试。") from None

    video = _source_video(_tracks(read(_track_probe(path), 25)))
    duration = _duration(video) or _packet_duration(read(_picture_packet_probe(path), 25))
    _window_ok(duration, start, seconds)
    _require_audible(read(_audio_probe(path, start, seconds), 40))


async def _run(*args: str, timeout: float) -> bytes:
    from light.motion_workshop_media import _run as run

    try:
        return await run(*args, timeout=timeout)
    except LightError as exc:
        if exc.status == 422:
            raise UnavailableSoundtrack(SOURCE_ERROR) from None
        raise SoundtrackError("声音处理暂未完成，可以重试。") from None


async def _picture_duration(path: Path, tracks: list[dict]) -> float:
    video = next((track for track in tracks if track.get("codec_type") == "video"), None)
    if video is None:
        raise UnavailableSoundtrack(SOURCE_ERROR)
    return _duration(video) or _packet_duration(await _run(*_picture_packet_probe(path), timeout=25))


async def _validate_source(path: Path, start: float, seconds: float, *, require_full_picture: bool) -> None:
    tracks = _tracks(await _run(*_track_probe(path), timeout=25))
    _source_video(tracks)
    if require_full_picture:
        _window_ok(await _picture_duration(path, tracks), start, seconds)
    _require_audible(await _run(*_audio_probe(path, start, seconds), timeout=40))


async def _write_chunks(path: Path, chunks: AsyncIterable[bytes], limit: int, error: SoundtrackError) -> None:
    size = 0
    async with aiofiles.open(path, "wb") as file:
        async for chunk in chunks:
            size += len(chunk)
            if size > limit:
                raise error
            await file.write(chunk)
    if not size:
        raise error


async def _read_source(oss, key: str, destination: Path) -> None:
    # Private reads use the OSS client, so FFmpeg sees local filenames only.
    try:
        await _write_chunks(destination, oss.get_object_chunks(key, internal=True), _MAX_SOURCE_BYTES,
                            UnavailableSoundtrack(SOURCE_ERROR))
    except FileNotFoundError:
        raise UnavailableSoundtrack(SOURCE_ERROR) from None
    except (OssError, OssNotConfigured):
        raise SoundtrackError("声音处理暂未完成，可以重试。") from None


async def validate_source(oss, soundtrack: Soundtrack, seconds: float) -> None:
    async with asyncio.timeout(PROCESSING_SECONDS):
        with TemporaryDirectory(prefix="motion-source-audio-") as directory:
            source = Path(directory) / "source.media"
            await _read_source(oss, soundtrack.original_key, source)
            await _validate_source(source, soundtrack.start_sec, seconds, require_full_picture=True)


async def _encode(video: Path, source: Path, start: float, output: Path) -> None:
    try:
        seconds = await _picture_duration(video, _tracks(await _run(*_track_probe(video), timeout=25)))
    except UnavailableSoundtrack:
        raise SoundtrackError("生成画面暂时无法读取，可以重试。") from None
    if not math.isfinite(seconds) or not 0 < seconds <= 61:
        raise SoundtrackError("生成画面时长异常，可以重试。")
    # The approved source window is checked against the requested length at
    # authoring time. Provider pictures may be a few frames longer, so pad that tail.
    await _validate_source(source, start, seconds, require_full_picture=False)
    audio_filter = (
        f"aresample=48000:async=1:first_pts=0,aformat=channel_layouts=stereo,atrim=end={seconds:.6f},"
        f"areverse,afade=t=in:d={min(0.2, seconds):.6f},areverse,asetpts=N/SR/TB,"
        f"apad=whole_dur={seconds:.6f},atrim=end={seconds:.6f}"
    )
    await _run(
        "ffmpeg", "-nostdin", "-v", "error", *_LOCAL_INPUT, "-i", str(video),
        *_LOCAL_INPUT, "-ss", str(start), "-t", f"{seconds:.6f}", "-i", str(source),
        "-map", "0:v:0", "-map", "1:a:0", "-map_metadata", "-1", "-map_chapters", "-1",
        "-c:v", "copy", "-c:a", "aac", "-ar", "48000", "-af", audio_filter, "-movflags", "+faststart",
        str(output), timeout=120,
    )
    tracks = _tracks(await _run(*_track_probe(output), timeout=25))
    audio = [track for track in tracks if track.get("codec_type") == "audio"]
    picture_seconds = await _picture_duration(output, tracks)
    if (len(audio) != 1 or abs((_duration(audio[0]) or 0) - seconds) > 0.05
            or abs(picture_seconds - seconds) > 0.05):
        raise UnavailableSoundtrack(SOURCE_ERROR)


async def apply_file(oss, video: Path, soundtrack: Soundtrack, output: Path) -> None:
    """Mix once after picture assembly, before the output is published."""
    async with asyncio.timeout(PROCESSING_SECONDS):
        with TemporaryDirectory(prefix="motion-source-audio-") as directory:
            source = Path(directory) / "source.media"
            await _read_source(oss, soundtrack.original_key, source)
            await _encode(video, source, soundtrack.start_sec, output)


async def apply_stream(
    oss, chunks: AsyncIterable[bytes], *, original_key: str, start_sec: float, output_key: str, max_bytes: int,
    on_fallback: Callable[[], Awaitable[None]] | None = None,
) -> int:
    """Publish the mixed MP4 or the original generated picture with a durable notice."""
    with TemporaryDirectory(prefix="motion-soundtrack-") as directory:
        video, output = Path(directory) / "video.mp4", Path(directory) / "mixed.mp4"
        await _write_chunks(video, chunks, max_bytes, SoundtrackError("生成视频大小异常，可以重试。"))
        try:
            await apply_file(oss, video, Soundtrack(original_key, start_sec), output)
            size = output.stat().st_size
            if not 0 < size <= max_bytes:
                raise UnavailableSoundtrack(SOURCE_ERROR)
        except UnavailableSoundtrack:
            if on_fallback is None:
                raise
            await on_fallback()
            output, size = video, video.stat().st_size
        await oss.put_object_file(output_key, output, content_type="video/mp4")
        return size
