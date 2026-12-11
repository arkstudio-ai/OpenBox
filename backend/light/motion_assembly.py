"""Join completed motion takes locally and publish one immutable final asset."""
import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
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
from light.mode import LightError
from light.motion_soundtrack import RETRY_MESSAGE, Soundtrack, SoundtrackError, UnavailableSoundtrack, apply_file
from session.agent_event_log import prepare_agent_event_write
from tool.tool import ToolContext
from tool.video_jusuanhub import RATIOS

_SECONDS = 15
_MIN_SECONDS = 14
_FPS = 30
_SAMPLE_RATE = 48_000
_MAX_PROCESSING_SEC = 300
_ENCODERS = asyncio.Semaphore(2)
# H3 outputs MP4. Restrict the demuxer so a forged input cannot open a playlist.
_LOCAL_VIDEO = ("-protocol_whitelist", "file", "-format_whitelist", "mov")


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


def _bad_media() -> LightError:
    return LightError("MOTION_ASSEMBLY_MEDIA", "无法拼接分段视频。请检查每段视频是否完整。", 422)


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


async def _exec(*argv: str) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise LightError("MOTION_ASSEMBLY_UNAVAILABLE", "视频拼接服务缺少视频处理程序。", 503) from exc
    try:
        data, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise _bad_media()
    return data


async def _streams(path: Path) -> tuple[dict, bool]:
    data = await _exec(
        "ffprobe", "-v", "error", *_LOCAL_VIDEO, "-show_entries",
        "stream=codec_type,width,height,start_time,duration,nb_frames:stream_side_data=rotation", "-of", "json", str(path),
    )
    try:
        tracks = json.loads(data).get("streams", [])
    except (AttributeError, ValueError) as exc:
        raise _bad_media() from exc
    video = next((stream for stream in tracks if stream.get("codec_type") == "video"), None)
    if not video or not video.get("width") or not video.get("height"):
        raise _bad_media()
    return video, any(stream.get("codec_type") == "audio" for stream in tracks)


async def _download(oss, key: str, target: Path, max_bytes: int) -> None:
    size = 0
    with target.open("wb") as file:
        async for chunk in oss.get_object_chunks(key, internal=True):
            size += len(chunk)
            if size > max_bytes:
                raise _bad_media()
            file.write(chunk)
    if not size:
        raise _bad_media()


async def _segment_streams(path: Path, number: int) -> tuple[dict, bool]:
    try:
        video, has_audio = await _streams(path)
        duration = _decimal(video.get("duration"))
        if duration is None:
            # The container may omit a per-stream duration. Derive it from
            # video packet timestamps so a longer audio stream cannot hide a short picture.
            data = await _exec(
                "ffprobe", "-v", "error", *_LOCAL_VIDEO, "-select_streams", "v:0",
                "-show_entries", "packet=pts_time,duration_time", "-of", "json", str(path),
            )
            starts, ends = [], []
            for packet in json.loads(data).get("packets", []):
                start = _decimal(packet.get("pts_time"))
                if start is not None:
                    starts.append(start)
                    ends.append(start + (_decimal(packet.get("duration_time")) or Decimal(0)))
            duration = max(ends) - min(starts) if starts else None
        if duration is None or duration < _MIN_SECONDS:
            raise BadSegment(number)
        return video, has_audio
    except LightError as exc:
        if exc.code == "MOTION_ASSEMBLY_MEDIA":
            raise BadSegment(number) from exc
        raise
    except (AttributeError, TypeError, ValueError) as exc:
        raise BadSegment(number) from exc


async def probe_clip(oss, key: str, max_bytes: int, *, number: int) -> None:
    """Reject unusably short or corrupt merchant clips before customer settlement."""
    async with _ENCODERS, asyncio.timeout(_MAX_PROCESSING_SEC):
        with TemporaryDirectory(prefix="motion-segment-") as directory:
            path = Path(directory) / "segment.mp4"
            try:
                await _download(oss, key, path, max_bytes)
                await _segment_streams(path, number)
                await _exec(
                    "ffmpeg", "-nostdin", "-v", "error", "-xerror", *_LOCAL_VIDEO,
                    "-threads", "2", "-i", str(path), "-map", "0:v:0", "-t", str(_SECONDS), "-f", "null", "-",
                )
            except LightError as exc:
                if exc.code == "MOTION_ASSEMBLY_MEDIA":
                    raise BadSegment(number) from exc
                raise


async def _join(sources: list[Path], output: Path, ratio: str) -> dict:
    """Encode continuous frame/sample clocks. Each take owns exactly 450 frames."""
    tracks = [await _segment_streams(source, number) for number, source in enumerate(sources, 1)]
    first = tracks[0][0]
    width, height = first["width"], first["height"]
    if any(abs(item.get("rotation", 0)) % 180 == 90 for item in first.get("side_data_list", [])):
        width, height = height, width
    x, y = map(int, ratio.split(":"))
    # Square pixels, an exact display ratio, and dimensions compatible with yuv420p.
    scale = int(min(width / x, height / y) // 2) * 2
    if not scale:
        raise _bad_media()
    width, height = x * scale, y * scale
    frames, samples = _SECONDS * _FPS, _SECONDS * _SAMPLE_RATE
    filters, video_labels, audio_labels, inputs = [], [], [], []
    for index, (source, (video, has_audio)) in enumerate(zip(sources, tracks, strict=True)):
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
    await _exec(
        "ffmpeg", "-nostdin", "-v", "error", "-copyts", *inputs, "-filter_complex_threads", "1",
        "-filter_complex", ";".join(filters), "-map", "[video]", "-map", "[audio]", "-c:v", "libx264",
        "-threads", "2", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
        "-fps_mode", "cfr", "-r", str(_FPS),
        "-c:a", "aac", "-ar", str(_SAMPLE_RATE), "-map_metadata", "-1", "-movflags", "+faststart", str(output),
    )
    video, has_audio = await _streams(output)
    if (not has_audio or _decimal(video.get("nb_frames")) != frames * count
            or _decimal(video.get("duration")) != _SECONDS * count):
        raise _bad_media()
    return {"width": width, "height": height, "duration_sec": _SECONDS * count, "has_audio": True}


async def _session(db, ctx: ToolContext):
    row = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id, run_fence=ctx.run_fence)
    if row.workspace_id != ctx.workspace_id:
        raise LightError("MOTION_ASSEMBLY_SCOPE", "当前会话不属于这个工作区。", 403)
    return row


async def _inputs(db, ctx: ToolContext, asset_ids: list[str]) -> list[str]:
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
        asset.watermark["original_key"] if watermark.is_watermarked(asset) else asset.oss_key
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
        raise _bad_media()
    existing = await oss.head(key)
    if existing is None:
        await oss.put_object_file(key, path, content_type="video/mp4", forbid_overwrite=True, internal=True)
        existing = await oss.head(key)
    size = existing.get("size", 0) if existing else 0
    if not 0 < size <= max_bytes:
        raise LightError("MOTION_ASSEMBLY_STORAGE", "未能保存拼接成片，可以重试。", 503)
    return size


async def assemble(ctx: ToolContext, asset_ids: list[str], *, identity: str, duration: int, ratio: str,
                   private: bool, soundtrack: Soundtrack | None = None, soundtrack_fallback: bool = False,
                   on_soundtrack_failure: Callable[[SoundtrackError], Awaitable[bool]] | None = None) -> FileAsset:
    """Return the same final asset after retries. This function never attaches it to chat."""
    asset_ids = list(asset_ids)
    if (not identity or len(asset_ids) not in (2, 3, 4) or len(set(asset_ids)) != len(asset_ids)
            or duration != _SECONDS * len(asset_ids) or ratio not in RATIOS):
        raise LightError("MOTION_ASSEMBLY_PLAN", "拼接需要两至四段 15 秒视频，画幅和总时长须一致。", 422)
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
    try:
        oss = get_oss()
        async with _ENCODERS:
            with TemporaryDirectory(prefix="motion-assembly-") as directory:
                loop = asyncio.get_running_loop()
                deadline = loop.time() + _MAX_PROCESSING_SEC
                folder = Path(directory)
                inputs = [folder / f"segment-{i}.mp4" for i in range(len(asset_ids))]
                final, preview = folder / "motion.mp4", folder / "preview.mp4"
                async with asyncio.timeout_at(deadline):
                    for source, path in zip(source_keys, inputs, strict=True):
                        await _download(oss, source, path, max_bytes)
                    facts = await _join(inputs, final, ratio)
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
                            raise LightError("MOTION_ASSEMBLY_SOUNDTRACK", str(error), 503) from exc
                    deadline += loop.time() - started
                async with asyncio.timeout_at(deadline):
                    if needs_mark:
                        try:
                            await watermark._encode_video(final, preview)
                        except RuntimeError as exc:
                            raise LightError("MOTION_ASSEMBLY_WATERMARK", "无法添加成片水印，可以重试。", 503) from exc
                    await ctx.assert_run_current()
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
                return ready
    except TimeoutError as exc:
        raise LightError("MOTION_ASSEMBLY_TIMEOUT", "拼接视频超时，可以重试。", 504) from exc
    except (FileNotFoundError, OssError, OssNotConfigured) as exc:
        raise LightError("MOTION_ASSEMBLY_STORAGE", "未能读取分段或保存成片，可以重试。", 503) from exc
