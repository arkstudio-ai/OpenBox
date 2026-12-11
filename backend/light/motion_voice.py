"""Private voice reference media for motion templates and approved takes."""
from __future__ import annotations

import hashlib
import json
import math
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from assets.service import owned_ready_query
from core.oss import get_oss
from db.base import get_db_session
from db.models.file_asset import FileAsset, MOTION_VOICE_REFERENCE_ID_PREFIX
from db.models.media_template import MediaTemplateEdition
from db.models.session import Session
from light.mode import LightError
from tool.video_providers import VideoRequestError

MAX_BYTES = 15 * 1024**2
MIN_SECONDS = 2
MAX_SECONDS = 15
FORMATS = {
    "audio/wav": "wav", "audio/x-wav": "wav", "audio/wave": "wav",
    "audio/mpeg": "mp3", "audio/mp3": "mp3",
    "audio/mp4": "mov", "audio/x-m4a": "mov", "audio/m4a": "mov",
}
EXTENSIONS = {"wav": "wav", "mp3": "mp3", "mov": "m4a"}
MIME = {"wav": "audio/wav", "mp3": "audio/mpeg", "mov": "audio/mp4"}
VOICE_PROMPT = (
    "<Audio 1> is a reference for the main character's vocal timbre only. "
    "Do not repeat any words heard in it."
)
FORMAT_ERROR = "请选择 WAV、MP3 或 M4A 音频，大小不超过 15 MiB。"
DURATION_ERROR = "音色参考的时长必须为 2 到 15 秒。"


def with_voice_prompt(prompt: str, *, no_speech: bool = False) -> str:
    instruction = "Keep this video free of dialogue." if no_speech else "Speak only the supplied dialogue."
    return f"{VOICE_PROMPT} {instruction}\n{prompt}"


def asset_format(asset: FileAsset) -> str:
    kind = FORMATS.get(asset.mime)
    if kind is None or not 0 < asset.size <= MAX_BYTES:
        raise LightError("MOTION_WORKSHOP_VOICE_FORMAT", FORMAT_ERROR, 422)
    return kind


async def _audio_facts(source: str, kind: str) -> dict:
    from light.motion_workshop_media import _run

    try:
        output = await _run("ffprobe", "-v", "error", "-rw_timeout", "12000000", "-format_whitelist",
                            "wav,mp3,mov", "-show_entries", "format=format_name,duration:stream=codec_type,duration",
                            "-of", "json", source, timeout=25)
        info = json.loads(output)
        streams = info["streams"]
        if kind not in info["format"]["format_name"].split(",") or len(streams) != 1 or streams[0]["codec_type"] != "audio":
            raise ValueError
        duration = float(streams[0].get("duration") or info["format"]["duration"])
    except LightError as exc:
        if exc.status != 422:
            raise
        raise LightError("MOTION_WORKSHOP_VOICE_FORMAT", FORMAT_ERROR, 422) from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise LightError("MOTION_WORKSHOP_VOICE_FORMAT", FORMAT_ERROR, 422) from exc
    if not math.isfinite(duration) or not MIN_SECONDS <= duration <= MAX_SECONDS:
        raise LightError("MOTION_WORKSHOP_VOICE_DURATION", DURATION_ERROR, 422)
    return {"duration_sec": duration, "mime": MIME[kind], "extension": EXTENSIONS[kind]}


async def describe(asset: FileAsset) -> dict:
    kind = asset_format(asset)
    return await _audio_facts(get_oss().presign_get(asset.oss_key, expires_sec=300, internal=True), kind)


async def extract(ctx, source_id: str, start: float, duration: float) -> tuple[str, dict]:
    from light.motion_workshop_media import _asset, _probe, _run, _url, _VIDEO_CONTAINERS, require_scope

    asset = await _asset(ctx, source_id, "video")
    source = _url(asset)
    facts = await _probe(source)
    if not facts["has_audio"] or start + duration > facts["duration_sec"]:
        raise LightError("MOTION_WORKSHOP_VOICE_WINDOW", "请选择原片音轨内的有效区间。", 422)
    identity = f"{ctx.session_id}:{asset.id}:{asset.oss_key}:{start:.6f}:{duration:.6f}"
    asset_id = "asset_workshop_voice_" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    name = "workshop-voice.wav"
    key = f"assets/{ctx.user_id}/{asset_id}/{name}"
    async with get_db_session() as db:
        prior = await db.get(FileAsset, asset_id)
        if prior and _matches(ctx, prior, key) and prior.meta and prior.meta.get("motion_voice"):
            return prior.id, prior.meta["motion_voice"]
    with tempfile.TemporaryDirectory(prefix="motion-voice-") as folder:
        output = Path(folder) / name
        await _run("ffmpeg", "-nostdin", "-v", "error", "-rw_timeout", "12000000", "-format_whitelist",
                   _VIDEO_CONTAINERS, "-ss", str(start), "-i", source, "-t", str(duration), "-map", "0:a:0",
                   "-vn", "-sn", "-dn", "-map_metadata", "-1", "-ac", "1", "-ar", "24000", "-c:a",
                   "pcm_s16le", str(output), timeout=40)
        info = await _audio_facts(str(output), "wav")
        size = output.stat().st_size
        async with get_db_session() as db:
            session = await db.get(Session, ctx.session_id, with_for_update=True)
            await require_scope(db, ctx, session)
            row = await db.get(FileAsset, asset_id)
            if row and not _matches(ctx, row, key):
                raise LightError("MOTION_WORKSHOP_ASSET", "这个素材标识已由其他素材使用。", 409)
            if row is None:
                oss = get_oss()
                if not await oss.head_object_info(key):
                    await oss.put_object_file(key, output, content_type="audio/wav", forbid_overwrite=True)
                row = FileAsset(id=asset_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                                session_id=ctx.session_id, project_id=ctx.project_id or None, name=name,
                                mime="audio/wav", size=size, oss_key=key, source="agent", status="ready",
                                transient=True, meta={"motion_voice": info}, created_at=datetime.now(timezone.utc))
                db.add(row)
    return asset_id, info


def bound_id(ctx, edition_id: str, key: str) -> str:
    identity = f"{ctx.workspace_id}:{ctx.user_id}:{ctx.session_id}:{edition_id}:{key}"
    return MOTION_VOICE_REFERENCE_ID_PREFIX + hashlib.sha256(identity.encode()).hexdigest()[:40]


def _matches(ctx, asset: FileAsset, key: str) -> bool:
    return (asset.session_id == ctx.session_id and asset.user_id == ctx.user_id
            and asset.workspace_id == ctx.workspace_id and asset.oss_key == key and asset.transient
            and asset.status == "ready" and not asset.is_deleted)


def _destination(ctx, asset_id: str, voice) -> str:
    return f"assets/{ctx.user_id}/{asset_id}/motion-voice.{voice.extension}"


async def ensure(ctx, pinned: dict, override_id: str | None = None) -> str | None:
    from light.media_motion_spec import MotionSpec
    from light.motion_adaptation import pinned as current_pin
    from session.agent_event_log import prepare_agent_event_write

    await ctx.assert_run_current()
    async with get_db_session() as db:
        if override_id:
            row = await db.scalar(owned_ready_query(ctx.user_id, ctx.workspace_id).where(
                FileAsset.id == override_id, FileAsset.source == "user",
                ~FileAsset.id.startswith(MOTION_VOICE_REFERENCE_ID_PREFIX, autoescape=True)))
            if not row:
                raise VideoRequestError("请使用当前商家工作区中自己上传的音色参考。")
            await describe(row)
            return row.id
        edition = await db.get(MediaTemplateEdition, pinned["id"])
        if not (edition and (edition.motion_spec or {}).get("voice_reference")):
            return None
        voice = MotionSpec.model_validate(edition.motion_spec).voice_reference
        session = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id,
                                                  run_fence=ctx.run_fence)
        current = current_pin(session.light_production)
        if session.workspace_id != ctx.workspace_id or not current or current["id"] != pinned["id"]:
            raise VideoRequestError("会话选用的动作模板已变更，请重新准备改编。")
        asset_id = bound_id(ctx, edition.id, voice.key)
        destination = _destination(ctx, asset_id, voice)
        row = await db.get(FileAsset, asset_id)
        if row is not None:
            if _matches(ctx, row, destination) and row.mime == voice.mime and 0 < row.size <= MAX_BYTES:
                return asset_id
            raise VideoRequestError("本会话的音色参考素材记录异常，请联系支持人员。")
        oss = get_oss()
        copied = await oss.head_object_info(destination) or await oss.copy(voice.key, destination)
        if not copied or not 0 < copied["size"] <= MAX_BYTES:
            raise VideoRequestError("模板的音色参考暂不可用。")
        db.add(FileAsset(id=asset_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                         session_id=ctx.session_id, project_id=ctx.project_id or None,
                         name=f"motion-voice.{voice.extension}", mime=voice.mime, oss_key=destination,
                         size=copied["size"], source="agent", transient=True, status="ready",
                         meta={"duration_sec": voice.duration_sec}, created_at=datetime.now(timezone.utc)))
        return asset_id


async def validate_input(ctx, spec: dict, edition_id: str, asset: FileAsset | None) -> None:
    from light.media_motion_spec import VoiceReference

    voice = VoiceReference.model_validate(raw) if (raw := spec.get("voice_reference")) else None
    if not asset:
        if voice:
            raise VideoRequestError("这条动作模板需要本次确认的音色参考。")
        return
    if asset.user_id != ctx.user_id or asset.workspace_id != ctx.workspace_id:
        raise VideoRequestError("音色参考必须属于当前商家的工作区。")
    if asset.id.startswith(MOTION_VOICE_REFERENCE_ID_PREFIX):
        if (not voice or asset.id != bound_id(ctx, edition_id, voice.key)
                or not _matches(ctx, asset, _destination(ctx, asset.id, voice)) or asset.mime != voice.mime):
            raise VideoRequestError("请使用当前模板下发的音色参考，或选择自己上传的音频。")
        if not 0 < asset.size <= MAX_BYTES:
            raise VideoRequestError(FORMAT_ERROR)
        return
    if asset.source != "user":
        raise VideoRequestError("请选择自己上传的音色参考。")
    try:
        await describe(asset)
    except LightError as exc:
        raise VideoRequestError(str(exc)) from exc
