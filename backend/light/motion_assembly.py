"""Join completed motion takes locally and publish one immutable final asset."""
import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory

from sqlalchemy import or_, select

from assets import watermark
from core.config import get_config
from core.oss import OssError, OssNotConfigured, get_oss
from db.base import get_db_session
from db.models.file_asset import MOTION_CLIP_ID_PREFIX, FileAsset, public_motion_asset_filter
from light.media_motion_spec import MAX_SEGMENTS, MOTION_OSS_PREFIX, valid_segment_durations
from light.mode import LightError
from light.motion_soundtrack import RETRY_MESSAGE, Soundtrack, SoundtrackError, UnavailableSoundtrack, apply_file
from session.agent_event_log import prepare_agent_event_write
from tool.tool import ToolContext
from tool.video_jusuanhub import RATIOS

_SECONDS = 15
# H3 may return slightly less than the requested whole seconds.
_SHORTFALL = 1
_FPS = 30
_SAMPLE_RATE = 48_000
_MAX_PROCESSING_SEC = 300
_ENCODERS = asyncio.Semaphore(2)
# H3 outputs MP4. Restrict the demuxer so a forged input cannot open a playlist.
_LOCAL_VIDEO = ("-protocol_whitelist", "file", "-format_whitelist", "mov")
_INVALID_DATA = -1094995529  # libavutil AVERROR_INVALIDDATA
_IO_ERRORS = (b"input/output error", b"i/o error", b"no space left", b"permission denied",
              b"resource temporarily unavailable", b"cannot allocate memory", b"out of memory",
              b"no such file", b"operation timed out", b"partial file", b"short read", b"killed")


class BadSegment(LightError):
    def __init__(self, number: int):
        super().__init__("MOTION_ASSEMBLY_BAD_SEGMENT", f"第 {number} 段视频不完整，请重新生成这一段。", 422)
        self.number = number


def _decimal(value) -> Decimal | None:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


class _ProcessingUnavailable(LightError):
    public_message = True


class _InvalidVideo(_ProcessingUnavailable):
    """Positive evidence about media bytes, not a failure of the inspection itself."""


def _media_unavailable(error_type=_ProcessingUnavailable) -> LightError:
    return error_type("MOTION_ASSEMBLY_MEDIA", "暂时无法检查或拼接视频，可以使用原片段重试。", 503)


def _storage_unavailable() -> LightError:
    return _ProcessingUnavailable("MOTION_ASSEMBLY_STORAGE", "未能读取分段或保存成片，可以重试。", 503)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _confirmed_invalid(data: bytes, stderr: bytes, returncode: int, check: str) -> bool:
    if check == "probe" and returncode == 1:
        try:
            return json.loads(data)["error"]["code"] == _INVALID_DATA
        except (KeyError, TypeError, ValueError):
            return False
    if check != "decode" or returncode != (_INVALID_DATA & 0xff):
        return False
    # The demuxer reports this for a packet cut off inside a fully read MP4.
    corrupt_packet = (b"corrupt input packet in stream " in stderr
                      and b"invalid data found when processing input" in stderr)
    return corrupt_packet or _invalid_nal(stderr)


def _invalid_nal(stderr: bytes) -> bool:
    # These H.264 diagnostics together identify an impossible length in a packet.
    return b"invalid nal unit size (" in stderr and b"error splitting the input into nal units" in stderr


async def _exec(*argv: str, check: str = "") -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE if check else asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise _ProcessingUnavailable("MOTION_ASSEMBLY_UNAVAILABLE", "暂时无法启动视频检查或拼接程序。", 503) from exc
    try:
        data, stderr = await process.communicate()
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    stderr = (stderr or b"").lower()
    if any(error in stderr for error in _IO_ERRORS):
        raise _media_unavailable()
    if process.returncode:
        raise _media_unavailable(_InvalidVideo if _confirmed_invalid(data, stderr, process.returncode, check)
                                 else _ProcessingUnavailable)
    # Stream info can still be complete after a probe sees a bad H.264 packet.
    # Continue to the standalone decode for proof before classifying that take.
    if check == "probe" and stderr and not _invalid_nal(stderr):
        raise _media_unavailable()
    return data


def _probe_rows(data: bytes, field: str) -> list[dict]:
    try:
        rows = json.loads(data)[field]
    except (KeyError, TypeError, ValueError) as exc:
        raise _media_unavailable() from exc
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise _media_unavailable()
    return rows


async def _streams(path: Path) -> tuple[dict, bool]:
    data = await _exec(
        "ffprobe", "-v", "error", *_LOCAL_VIDEO, "-show_error", "-show_entries",
        "stream=codec_type,width,height,start_time,duration,nb_frames:stream_side_data=rotation:error=code",
        "-of", "json", str(path), check="probe",
    )
    tracks = _probe_rows(data, "streams")
    if any(not isinstance(stream.get("codec_type"), str) for stream in tracks):
        raise _media_unavailable()
    video = next((stream for stream in tracks if stream.get("codec_type") == "video"), None)
    if video is None:
        raise _media_unavailable(_InvalidVideo)
    if any(type(video.get(field)) is not int or video[field] <= 0 for field in ("width", "height")):
        raise _media_unavailable()
    side_data = video.get("side_data_list", [])
    if (not isinstance(side_data, list) or any(
            not isinstance(item, dict) or type(item.get("rotation", 0)) is not int for item in side_data
    )):
        raise _media_unavailable()
    return video, any(stream.get("codec_type") == "audio" for stream in tracks)


async def _download(oss, key: str, target: Path, max_bytes: int, *, expected_size: int | None = None) -> None:
    if expected_size is None:
        expected_size = ((await oss.head(key)) or {}).get("size")
    if type(expected_size) is not int or not 0 < expected_size <= max_bytes:
        raise _storage_unavailable()
    size = 0
    with target.open("wb") as file:
        async for chunk in oss.get_object_chunks(key, internal=True):
            size += len(chunk)
            if size > expected_size:
                raise _storage_unavailable()
            file.write(chunk)
    if size != expected_size:
        raise _storage_unavailable()


async def _segment_streams(path: Path, number: int, *, seconds: int = _SECONDS) -> tuple[dict, bool]:
    try:
        video, has_audio = await _streams(path)
        duration = _decimal(video.get("duration"))
        if duration is None or duration == 0:
            # The container may omit a per-stream duration. Derive it from
            # video packet timestamps so a longer audio stream cannot hide a short picture.
            data = await _exec(
                "ffprobe", "-v", "error", *_LOCAL_VIDEO, "-select_streams", "v:0", "-show_error",
                "-show_entries", "packet=pts_time,duration_time:error=code", "-of", "json", str(path), check="probe",
            )
            starts, ends = [], []
            for packet in _probe_rows(data, "packets"):
                start = _decimal(packet.get("pts_time"))
                length = _decimal(packet.get("duration_time"))
                if start is None or length is None or length <= 0:
                    raise _media_unavailable()
                starts.append(start)
                ends.append(start + length)
            if not starts:
                raise BadSegment(number)
            duration = max(ends) - min(starts)
        if duration < 0:
            raise _media_unavailable()
        if duration < seconds - _SHORTFALL:
            raise BadSegment(number)
        return video, has_audio
    except _InvalidVideo as exc:
        raise BadSegment(number) from exc


async def _decode_clip(path: Path, number: int, *, seconds: int = _SECONDS) -> None:
    try:
        await _exec(
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", *_LOCAL_VIDEO,
            "-threads", "2", "-i", str(path), "-map", "0:v:0", "-t", str(seconds), "-f", "null", "-", check="decode",
        )
    except _InvalidVideo as exc:
        raise BadSegment(number) from exc


async def _check_segment(path: Path, number: int, *, decode: bool = False,
                         seconds: int = _SECONDS) -> tuple[dict, bool]:
    # Recheck the same local bytes before any media verdict can change billing.
    for attempt in range(2):
        try:
            tracks = await _segment_streams(path, number, seconds=seconds)
            if decode:
                await _decode_clip(path, number, seconds=seconds)
            return tracks
        except BadSegment:
            if attempt == 1:
                raise


async def probe_clip(oss, key: str, max_bytes: int, *, number: int, expected_size: int | None = None,
                     seconds: int = _SECONDS) -> None:
    """Reject unusably short or corrupt merchant clips before customer settlement."""
    try:
        async with _ENCODERS, asyncio.timeout(_MAX_PROCESSING_SEC):
            with TemporaryDirectory(prefix="motion-segment-") as directory:
                path = Path(directory) / "segment.mp4"
                await _download(oss, key, path, max_bytes, expected_size=expected_size)
                await _check_segment(path, number, decode=True, seconds=seconds)
    except TimeoutError as exc:
        raise _ProcessingUnavailable("MOTION_ASSEMBLY_TIMEOUT", "检查视频超时，可以重试。", 504) from exc
    except (OSError, OssError, OssNotConfigured) as exc:
        raise _storage_unavailable() from exc


async def _join(sources: list[Path], output: Path, ratio: str, durations: list[int] | None = None) -> dict:
    """Encode continuous frame/sample clocks. Each take owns exactly its whole seconds of frames."""
    durations = durations or [_SECONDS] * len(sources)
    tracks = [await _check_segment(source, number, seconds=seconds)
              for number, (source, seconds) in enumerate(zip(sources, durations, strict=True), 1)]
    first = tracks[0][0]
    width, height = first["width"], first["height"]
    if any(abs(item.get("rotation", 0)) % 180 == 90 for item in first.get("side_data_list", [])):
        width, height = height, width
    x, y = map(int, ratio.split(":"))
    # Square pixels, an exact display ratio, and dimensions compatible with yuv420p.
    scale = int(min(width / x, height / y) // 2) * 2
    if not scale:
        raise _media_unavailable()
    width, height = x * scale, y * scale
    filters, video_labels, audio_labels, inputs = [], [], [], []
    for index, (source, (video, has_audio), seconds) in enumerate(zip(sources, tracks, durations, strict=True)):
        frames, samples = seconds * _FPS, seconds * _SAMPLE_RATE
        inputs.extend((*_LOCAL_VIDEO, "-threads", "2", "-i", str(source)))
        video_labels.append(f"[v{index}]")
        audio_labels.append(f"[a{index}]")
        filters.append(
            f"[{index}:v:0]setpts=PTS-STARTPTS,fps={_FPS},"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1,"
            f"tpad=stop={frames}:stop_mode=clone,trim=end_frame={frames},setpts=N/({_FPS}*TB)[v{index}]"
        )
        start = _decimal(video.get("start_time")) or Decimal(0)
        # Preserve offset against the first displayed video frame, including a delayed audio track.
        audio = f"[{index}:a:0]asetpts=PTS-({start:f})/TB" if has_audio else "anullsrc=r=48000:cl=stereo"
        filters.append(
            f"{audio},aresample={_SAMPLE_RATE}:async=1:first_pts=0,aformat=channel_layouts=stereo,"
            f"apad=whole_len={samples},atrim=end_sample={samples},asetpts=N/SR/TB[a{index}]"
        )
    count = len(sources)
    filters += [
        f"{''.join(video_labels)}concat=n={count}:v=1:a=0,setpts=N/({_FPS}*TB)[video]",
        f"{''.join(audio_labels)}concat=n={count}:v=0:a=1,asetpts=N/SR/TB[audio]",
    ]
    try:
        await _exec(
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-copyts", *inputs, "-filter_complex_threads", "1",
            "-filter_complex", ";".join(filters), "-map", "[video]", "-map", "[audio]", "-c:v", "libx264",
            "-threads", "2", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
            "-fps_mode", "cfr", "-r", str(_FPS),
            "-c:a", "aac", "-ar", str(_SAMPLE_RATE), "-map_metadata", "-1", "-movflags", "+faststart", str(output),
            check="decode",
        )
    except _InvalidVideo as exc:
        # Only a standalone decode can positively identify which take is bad.
        for number, (source, seconds) in enumerate(zip(sources, durations, strict=True), 1):
            await _check_segment(source, number, decode=True, seconds=seconds)
        raise _media_unavailable() from exc
    video, has_audio = await _streams(output)
    total = sum(durations)
    if (not has_audio or _decimal(video.get("nb_frames")) != total * _FPS
            or _decimal(video.get("duration")) != total):
        raise _media_unavailable()
    return {"width": width, "height": height, "duration_sec": total, "has_audio": True}


async def _session(db, ctx: ToolContext):
    row = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id, run_fence=ctx.run_fence)
    if row.workspace_id != ctx.workspace_id:
        raise LightError("MOTION_ASSEMBLY_SCOPE", "当前会话不属于这个工作区。", 403)
    return row


async def _inputs(db, ctx: ToolContext, asset_ids: list[str]) -> list[tuple[str, int | None]]:
    rows = await db.scalars(select(FileAsset).where(
        FileAsset.id.in_(asset_ids), FileAsset.user_id == ctx.user_id, FileAsset.workspace_id == ctx.workspace_id,
        FileAsset.session_id == ctx.session_id, FileAsset.status == "ready", FileAsset.is_deleted.is_(False),
        FileAsset.mime.startswith("video/"),
        or_(public_motion_asset_filter(FileAsset.id), FileAsset.id.startswith(MOTION_CLIP_ID_PREFIX, autoescape=True)),
    ))
    by_id = {row.id: row for row in rows}
    if len(by_id) != len(asset_ids):
        raise LightError("MOTION_ASSEMBLY_ASSET", "找不到当前会话的完整分段视频。", 404)
    return [
        (asset.watermark["original_key"], None) if watermark.is_watermarked(asset) else (asset.oss_key, asset.size)
        for asset in (by_id[asset_id] for asset_id in asset_ids)
    ]


async def _published(db, ctx: ToolContext, asset_id: str, manifest: str, private: bool) -> FileAsset | None:
    row = await db.get(FileAsset, asset_id)
    if row is not None and (row.user_id != ctx.user_id or row.workspace_id != ctx.workspace_id
                            or row.session_id != ctx.session_id or row.is_deleted or row.status != "ready"
                            or row.transient != private or (row.meta or {}).get("motion_assembly") != manifest):
        raise LightError("MOTION_ASSEMBLY_CONFLICT", "拼接内容已变化，请重新发起成片。", 409)
    return row


async def _publish(oss, key: str, path: Path, max_bytes: int) -> int:
    if not 0 < path.stat().st_size <= max_bytes:
        raise _media_unavailable()
    existing = await oss.head(key)
    if existing is None:
        await oss.put_object_file(key, path, content_type="video/mp4", forbid_overwrite=True, internal=True)
        existing = await oss.head(key)
    size = existing.get("size", 0) if existing else 0
    if not 0 < size <= max_bytes:
        raise LightError("MOTION_ASSEMBLY_STORAGE", "未能保存拼接成片，可以重试。", 503)
    return size


async def assemble(ctx: ToolContext, asset_ids: list[str], *, identity: str, duration: int, ratio: str,
                   private: bool, durations: list[int] | None = None, soundtrack: Soundtrack | None = None, soundtrack_fallback: bool = False,
                   on_soundtrack_failure: Callable[[SoundtrackError], Awaitable[bool]] | None = None,
                   assert_current: Callable[[], Awaitable[None]] | None = None) -> FileAsset:
    """Return the same final asset after retries. This function never attaches it to chat."""
    asset_ids = list(asset_ids)
    durations = list(durations) if durations else [_SECONDS] * len(asset_ids)
    if (not identity or not 2 <= len(asset_ids) <= MAX_SEGMENTS or len(set(asset_ids)) != len(asset_ids)
            or len(durations) != len(asset_ids) or not valid_segment_durations(durations, duration) or ratio not in RATIOS):
        raise LightError("MOTION_ASSEMBLY_PLAN", "拼接需要两至五段视频，每段 4 至 15 秒，加起来等于总时长，画幅须一致。", 422)
    asset_id = "asset_final_motion_" + _digest((ctx.user_id, ctx.workspace_id, ctx.session_id, identity))[:40]
    inputs_manifest = (asset_ids, duration, ratio, private)
    manifest = _digest((*inputs_manifest, soundtrack or "soundtrack_unavailable")
                       if soundtrack or soundtrack_fallback else inputs_manifest)
    await ctx.assert_run_current()
    async with get_db_session() as db:
        await _session(db, ctx)
        ready = await _published(db, ctx, asset_id, manifest, private)
        if ready:
            return ready
        source_keys = await _inputs(db, ctx, asset_ids)
        needs_mark = not private and await watermark.requires_delivery_watermark(db, ctx.workspace_id, ctx.session_id)

    max_bytes = get_config().video_generation.max_provider_output_bytes
    # Dedicated private objects, with no chat or FileAsset row, can be reused
    # across hosts only for the same ordered clip sources and sealed request.
    base_key = (f"{MOTION_OSS_PREFIX}assembly-cache/{asset_id}/{_digest((manifest, source_keys))}.mp4"
                if soundtrack and on_soundtrack_failure else None)
    try:
        oss = get_oss()
        async with _ENCODERS:
            if assert_current:
                await assert_current()
            with TemporaryDirectory(prefix="motion-assembly-") as directory:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _MAX_PROCESSING_SEC
                folder = Path(directory)
                inputs = [folder / f"segment-{i}.mp4" for i in range(len(asset_ids))]
                final, preview = folder / "motion.mp4", folder / "preview.mp4"
                async with asyncio.timeout_at(deadline):
                    cached = await oss.head(base_key) if base_key else None
                    if cached:
                        await _download(oss, base_key, final, max_bytes, expected_size=cached["size"])
                        picture, has_audio = await _streams(final)
                        if not has_audio or _decimal(picture.get("duration")) != duration:
                            raise _storage_unavailable()
                        facts = {"width": picture["width"], "height": picture["height"],
                                 "duration_sec": duration, "has_audio": True}
                    else:
                        for (source, size), path in zip(source_keys, inputs, strict=True):
                            await _download(oss, source, path, max_bytes, expected_size=size)
                        facts = await _join(inputs, final, ratio, durations)
                if soundtrack and not soundtrack_fallback:
                    started = loop.time()
                    mixed = folder / "mixed.mp4"
                    try:
                        await apply_file(oss, final, soundtrack, mixed, window_seconds=duration)
                        if not 0 < mixed.stat().st_size <= max_bytes:
                            raise SoundtrackError("替换声音后的成片大小超出限制。")
                        mixed.replace(final)
                    except (SoundtrackError, OSError) as exc:
                        error = exc if isinstance(exc, SoundtrackError) else SoundtrackError(RETRY_MESSAGE)
                        soundtrack_fallback = (await on_soundtrack_failure(error) if on_soundtrack_failure
                                               else isinstance(error, UnavailableSoundtrack))
                        if not soundtrack_fallback:
                            if base_key and not cached:
                                if assert_current:
                                    await assert_current()
                                # The same OSS outage may prevent preserving the base.
                                # Keep the durable mix retry even if that happens.
                                with suppress(TimeoutError, LightError, OSError, OssError, OssNotConfigured):
                                    async with asyncio.timeout(_MAX_PROCESSING_SEC):
                                        await _publish(oss, base_key, final, max_bytes)
                            raise LightError("MOTION_ASSEMBLY_SOUNDTRACK", str(error), 503) from exc
                    deadline += loop.time() - started
                async with asyncio.timeout_at(deadline):
                    if needs_mark:
                        try:
                            await watermark._encode_video(final, preview)
                        except RuntimeError as exc:
                            raise LightError("MOTION_ASSEMBLY_WATERMARK", "无法添加成片水印，可以重试。", 503) from exc
                    await ctx.assert_run_current()
                    if assert_current:
                        await assert_current()
                    # An interrupted mixed delivery and a native fallback use
                    # separate immutable keys under the same request manifest.
                    variant = manifest[:16] + ("-native" if soundtrack_fallback else "")
                    prefix = f"assets/{ctx.user_id}/{asset_id}/{variant}"
                    key = f"{prefix}/motion.mp4"
                    link = watermark.delivery_link(ctx.workspace_id, f"{asset_id}-{variant}",
                                                   f"{prefix}/preview/motion.mp4")
                    if needs_mark:
                        await _publish(oss, link["original_key"], final, max_bytes)
                        key = link["preview_key"]
                    size = await _publish(oss, key, preview if needs_mark else final, max_bytes)
                # Recheck ownership before publishing the DB row.
                async with get_db_session() as db:
                    session = await _session(db, ctx)
                    ready = await _published(db, ctx, asset_id, manifest, private)
                    if ready:
                        return ready
                    if source_keys != await _inputs(db, ctx, asset_ids):
                        raise LightError("MOTION_ASSEMBLY_CONFLICT", "拼接素材已变化，请重新发起成片。", 409)
                    ready = FileAsset(
                        id=asset_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id, session_id=ctx.session_id,
                        project_id=session.project_id, name=final.name, mime="video/mp4", size=size, oss_key=key,
                        status="ready", source="agent", transient=private, watermark=link if needs_mark else None,
                        meta={**facts, "motion_assembly": manifest,
                              **({"soundtrack_fallback": True} if soundtrack_fallback else {})},
                        created_at=datetime.now(timezone.utc),
                    )
                    db.add(ready)
                if cached:
                    with suppress(OssError, OssNotConfigured, OSError):
                        await oss.delete_object_key(base_key, internal=True)
                return ready
    except TimeoutError as exc:
        raise LightError("MOTION_ASSEMBLY_TIMEOUT", "拼接视频超时，可以重试。", 504) from exc
    except (OSError, OssError, OssNotConfigured) as exc:
        raise _storage_unavailable() from exc
