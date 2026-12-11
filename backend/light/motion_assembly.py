"""Join completed motion takes locally and publish one immutable final asset."""
import asyncio
import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from assets import watermark
from assets.service import owned_ready_query
from core.config import get_config
from core.oss import OssError, OssNotConfigured, get_oss
from db.base import get_db_session
from db.models.file_asset import FileAsset
from light.mode import LightError
from light.motion_soundtrack import PROCESSING_SECONDS, Soundtrack, SoundtrackError, UnavailableSoundtrack, apply_file
from session.agent_event_log import prepare_agent_event_write
from tool.tool import ToolContext
from tool.video_jusuanhub import RATIOS

_SECONDS = 15
_FPS = 30
_SAMPLE_RATE = 48_000
_MAX_PROCESSING_SEC = 300
_ENCODERS = asyncio.Semaphore(2)
# H3 outputs MP4. Restrict the demuxer so a forged input cannot open a playlist.
_LOCAL_VIDEO = ("-protocol_whitelist", "file", "-format_whitelist", "mov")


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
    tracks = json.loads(data).get("streams", [])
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


async def _join(sources: list[Path], output: Path, ratio: str) -> dict:
    """Encode continuous frame/sample clocks. Each take owns exactly 450 frames."""
    tracks = [await _streams(source) for source in sources]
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
            f"tpad=stop=1:stop_mode=clone,trim=end_frame={frames},setpts=N/({_FPS}*TB)[v{index}]"
        )
        start = Decimal(video.get("start_time", "0"))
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
    if (not has_audio or int(video.get("nb_frames", 0)) != frames * count
            or Decimal(video.get("duration", "0")) != _SECONDS * count):
        raise _bad_media()
    return {"width": width, "height": height, "duration_sec": _SECONDS * count, "has_audio": True}


async def _session(db, ctx: ToolContext):
    row = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id, run_fence=ctx.run_fence)
    if row.workspace_id != ctx.workspace_id:
        raise LightError("MOTION_ASSEMBLY_SCOPE", "当前会话不属于这个工作区。", 403)
    return row


async def _inputs(db, ctx: ToolContext, asset_ids: list[str]) -> list[str]:
    rows = await db.scalars(owned_ready_query(ctx.user_id, ctx.workspace_id).where(
        FileAsset.id.in_(asset_ids), FileAsset.session_id == ctx.session_id, FileAsset.mime.startswith("video/"),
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
                   private: bool, soundtrack: Soundtrack | None = None, soundtrack_fallback: bool = False) -> FileAsset:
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
    prefix = f"assets/{ctx.user_id}/{asset_id}/{manifest[:16]}"
    key = f"{prefix}/motion.mp4"
    link = watermark.delivery_link(ctx.workspace_id, f"{asset_id}-{manifest[:16]}",
                                   f"{prefix}/preview/motion.mp4")
    try:
        oss = get_oss()
        budget = _MAX_PROCESSING_SEC + (PROCESSING_SECONDS if soundtrack else 0)
        async with _ENCODERS, asyncio.timeout(budget):
            with TemporaryDirectory(prefix="motion-assembly-") as directory:
                folder = Path(directory)
                inputs = [folder / f"segment-{i}.mp4" for i in range(len(asset_ids))]
                for source, path in zip(source_keys, inputs, strict=True):
                    await _download(oss, source, path, max_bytes)
                final, preview = folder / "motion.mp4", folder / "preview.mp4"
                facts = await _join(inputs, final, ratio)
                if soundtrack:
                    mixed = folder / "mixed.mp4"
                    try:
                        await apply_file(oss, final, soundtrack, mixed)
                        if not 0 < mixed.stat().st_size <= max_bytes:
                            raise UnavailableSoundtrack("替换声音后的成片大小超出限制。")
                    except UnavailableSoundtrack:
                        soundtrack_fallback = True
                    except SoundtrackError as exc:
                        raise LightError("MOTION_ASSEMBLY_SOUNDTRACK", str(exc), 503) from exc
                    else:
                        mixed.replace(final)
                if needs_mark:
                    try:
                        await watermark._encode_video(final, preview)
                    except RuntimeError as exc:
                        raise LightError("MOTION_ASSEMBLY_WATERMARK", "无法添加成片水印，可以重试。", 503) from exc
                await ctx.assert_run_current()
                async with get_db_session() as db:
                    session = await _session(db, ctx)
                    ready = await _published(db, ctx, asset_id, manifest, private)
                    if ready:
                        return ready
                    if source_keys != await _inputs(db, ctx, asset_ids):
                        raise LightError("MOTION_ASSEMBLY_CONFLICT", "拼接素材已变化，请重新发起成片。", 409)
                    if needs_mark:
                        await _publish(oss, link["original_key"], final, max_bytes)
                        key = link["preview_key"]
                    size = await _publish(oss, key, preview if needs_mark else final, max_bytes)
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
