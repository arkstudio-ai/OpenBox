"""Private voice reference media for motion templates and approved takes."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from core.oss import OssError, OssNotConfigured, get_oss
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
UNAVAILABLE_ERROR = "暂时无法读取音色参考，请稍后重试。"
MERCHANT_UNAVAILABLE_ERROR = "暂时无法读取你上传的录音，请稍后重试。"
MERCHANT_CHANGED_ERROR = "你上传的录音内容已变化，请重新上传后确认。"
TEMPLATE_VOICE = "template_voice"
MERCHANT_FACTS = "motion_merchant_recording"
MERCHANT_RECORDING_PREFIX = "motion-recordings/"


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
        output = await _run("ffprobe", "-v", "error", "-show_error", "-protocol_whitelist", "file",
                            "-format_whitelist",
                            "wav,mp3,mov", "-show_entries",
                            "error:format=format_name,duration:stream=codec_type,duration:stream_disposition=attached_pic",
                            "-of", "json", source, timeout=25, report_failure=True)
        info = json.loads(output)
    except (LightError, OSError, ValueError) as exc:
        raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503) from exc
    if failure := info.get("error"):
        # A closed local input rules out network errors. Other probe failures
        # (I/O, unavailable runtime or killed process) are safe to retry.
        if failure.get("code") in {-1094995529, -22}:
            raise LightError("MOTION_WORKSHOP_VOICE_FORMAT", FORMAT_ERROR, 422)
        raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503)
    try:
        streams = info["streams"]
        audio = [stream for stream in streams if stream["codec_type"] == "audio"]
        other = [stream for stream in streams if stream["codec_type"] != "audio"]
        if (kind not in info["format"]["format_name"].split(",") or len(audio) != 1
                or any(stream["codec_type"] != "video" or stream.get("disposition", {}).get("attached_pic") != 1
                       for stream in other)):
            raise ValueError
        stream_duration = audio[0].get("duration")
        duration = float(info["format"]["duration"] if stream_duration in (None, "", "N/A") else stream_duration)
    except (KeyError, TypeError, ValueError) as exc:
        raise LightError("MOTION_WORKSHOP_VOICE_FORMAT", FORMAT_ERROR, 422) from exc
    if not math.isfinite(duration) or not MIN_SECONDS <= duration <= MAX_SECONDS:
        raise LightError("MOTION_WORKSHOP_VOICE_DURATION", DURATION_ERROR, 422)
    return {"duration_sec": duration, "mime": MIME[kind], "extension": EXTENSIONS[kind]}


async def read_voice_bytes(oss, key: str, size: int, *, etag: str | None = None) -> bytes:
    data = bytearray()
    try:
        async with asyncio.timeout(20):
            condition = {"if_match": etag} if etag else {}
            async for chunk in oss.get_object_chunks(key, internal=True, timeout=12, **condition):
                data.extend(chunk)
                if len(data) > size:
                    raise LightError("MOTION_WORKSHOP_VOICE_CHANGED", "音色参考文件已变更，请重新选择并检查样片。", 409)
    except (FileNotFoundError, OssError, OssNotConfigured, TimeoutError) as exc:
        if isinstance(exc, OssError) and exc.status == 412:
            raise LightError("MOTION_WORKSHOP_VOICE_CHANGED", "音色参考文件已变更，请重新选择并检查样片。", 409) from exc
        raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503) from exc
    if len(data) != size:
        raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503)
    return bytes(data)


async def _probe_bytes(data: bytes, kind: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="motion-voice-") as folder:
        input_file = Path(folder) / f"reference.{EXTENSIONS[kind]}"
        try:
            await asyncio.to_thread(input_file.write_bytes, data)
        except OSError as exc:
            raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503) from exc
        return await _audio_facts(str(input_file), kind)


def asset_signature(asset: FileAsset) -> dict:
    return {"id": asset.id, "oss_key": asset.oss_key, "size": asset.size, "mime": asset.mime}


def merchant_signature(asset: FileAsset) -> dict:
    return {**asset_signature(asset), "user_id": asset.user_id, "workspace_id": asset.workspace_id}


def merchant_facts(asset: FileAsset) -> dict | None:
    record = (asset.meta or {}).get(MERCHANT_FACTS) or {}
    if not record.get("etag") or not record.get("sha256"):
        return None  # Metadata written before content binding was introduced.
    if record.get("asset") != merchant_signature(asset):
        raise LightError("LIGHT_PRODUCTION_VOICE_CHANGED", MERCHANT_CHANGED_ERROR, 409)
    return record


def _recording_key(asset: FileAsset, checked: dict) -> str:
    scope = f"{asset.workspace_id}/{asset.user_id}/{asset.id}"
    return f"{MERCHANT_RECORDING_PREFIX}{scope}/{checked['sha256']}.{checked['facts']['extension']}"


def merchant_recording_key_for_delete(asset: FileAsset) -> str | None:
    cached = (asset.meta or {}).get(MERCHANT_FACTS) or {}
    scope = cached.get("asset") or {}
    if (cached.get("sha256") and
            (scope.get("id"), scope.get("user_id"), scope.get("workspace_id"))
            == (asset.id, asset.user_id, asset.workspace_id)):
        return _recording_key(asset, cached)
    return None


async def require_merchant_source(asset: FileAsset, checked: dict) -> None:
    try:
        info = await get_oss().head_object_info(asset.oss_key, internal=True)
    except (OssError, OssNotConfigured) as exc:
        raise LightError("LIGHT_PRODUCTION_VOICE_UNAVAILABLE", MERCHANT_UNAVAILABLE_ERROR, 503) from exc
    if info is not None and not info.get("etag"):
        raise LightError("LIGHT_PRODUCTION_VOICE_UNAVAILABLE", MERCHANT_UNAVAILABLE_ERROR, 503)
    if not info or info["etag"] != checked["etag"] or info["size"] != asset.size:
        raise LightError("LIGHT_PRODUCTION_VOICE_CHANGED", MERCHANT_CHANGED_ERROR, 409)


def save_merchant_facts(asset: FileAsset, checked: dict) -> None:
    if merchant_signature(asset) != checked["asset"]:
        raise LightError("LIGHT_PRODUCTION_VOICE_CHANGED", MERCHANT_CHANGED_ERROR, 409)
    existing = merchant_facts(asset)
    if existing is not None and existing != checked:
        raise LightError("LIGHT_PRODUCTION_VOICE_CHANGED", MERCHANT_CHANGED_ERROR, 409)
    if existing is None:
        asset.meta = {**(asset.meta or {}), MERCHANT_FACTS: checked}


async def check_merchant_upload(asset: FileAsset) -> dict:
    try:
        facts, audio = await check_workshop_voice(asset)
        etag, digest = facts.pop("etag"), facts.pop("sha256")
        checked = {"asset": merchant_signature(asset), "facts": facts, "etag": etag, "sha256": digest}
        oss = get_oss()
        key = _recording_key(asset, checked)
        # Browser uploads retain an overwriteable PUT grant. Only the copy
        # whose bytes were checked is ever signed for the video provider.
        stored = await oss.put_object(key, audio, content_type=facts["mime"], forbid_overwrite=True, internal=True)
        if not stored and await read_voice_bytes(oss, key, asset.size) != audio:
            raise LightError("LIGHT_PRODUCTION_VOICE_UNAVAILABLE", MERCHANT_UNAVAILABLE_ERROR, 503)
        return checked
    except (OssError, OssNotConfigured) as exc:
        raise LightError("LIGHT_PRODUCTION_VOICE_UNAVAILABLE", MERCHANT_UNAVAILABLE_ERROR, 503) from exc
    except LightError as exc:
        errors = {
            "MOTION_WORKSHOP_VOICE_DURATION": (
                "LIGHT_PRODUCTION_VOICE_DURATION", "你上传的录音必须为 2 到 15 秒。",
            ),
            "MOTION_WORKSHOP_VOICE_FORMAT": (
                "LIGHT_PRODUCTION_VOICE_FORMAT", "你上传的录音必须为 WAV、MP3 或 M4A，且不超过 15 MiB。",
            ),
            "MOTION_WORKSHOP_VOICE_CHANGED": ("LIGHT_PRODUCTION_VOICE_CHANGED", MERCHANT_CHANGED_ERROR),
        }
        if mapped := errors.get(exc.code):
            raise LightError(*mapped, exc.status) from exc
        raise LightError("LIGHT_PRODUCTION_VOICE_UNAVAILABLE", MERCHANT_UNAVAILABLE_ERROR, 503) from exc


async def check_workshop_voice(asset: FileAsset) -> tuple[dict, bytes]:
    """Bind the probe to the exact bytes that the author checked."""
    try:
        oss = get_oss()
        kind = asset_format(asset)
        before = await oss.head_object_info(asset.oss_key)
        if before is not None and not before.get("etag"):
            raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503)
        if not before or before["size"] != asset.size:
            raise LightError("MOTION_WORKSHOP_VOICE_CHANGED", "音色参考文件已变更，请重新选择并检查样片。", 409)
        data = await read_voice_bytes(oss, asset.oss_key, asset.size, etag=before["etag"])
        facts = await _probe_bytes(data, kind)
        after = await oss.head_object_info(asset.oss_key)
        if after is not None and not after.get("etag"):
            raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503)
        if not after or after["etag"] != before["etag"] or after["size"] != before["size"]:
            raise LightError("MOTION_WORKSHOP_VOICE_CHANGED", "音色参考文件已变更，请重新选择并检查样片。", 409)
        return {**facts, "etag": before["etag"], "sha256": hashlib.sha256(data).hexdigest()}, data
    except (OssError, OssNotConfigured) as exc:
        raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503) from exc


async def workshop_voice_facts(asset: FileAsset) -> dict:
    facts, _ = await check_workshop_voice(asset)
    return facts


async def extract(ctx, source_id: str, start: float, duration: float) -> tuple[str, dict]:
    from light.motion_workshop_media import _asset, _probe, _run, _url, _VIDEO_CONTAINERS, require_scope

    asset = await _asset(ctx, source_id, "video")
    identity = f"{ctx.session_id}:{asset.id}:{asset.oss_key}:{start:.6f}:{duration:.6f}"
    asset_id = "asset_workshop_voice_" + hashlib.sha256(identity.encode()).hexdigest()[:32]
    name = "workshop-voice.wav"
    key = f"assets/{ctx.user_id}/{asset_id}/{name}"
    async with get_db_session() as db:
        await require_scope(db, ctx, await db.get(Session, ctx.session_id))
        prior = await db.get(FileAsset, asset_id)
        if prior and _matches(ctx, prior, key) and prior.meta and prior.meta.get("motion_voice"):
            return prior.id, prior.meta["motion_voice"]
    source = _url(asset)
    facts = await _probe(source)
    if not facts["has_audio"] or start + duration > facts["duration_sec"]:
        raise LightError("MOTION_WORKSHOP_VOICE_WINDOW", "请选择原片音轨内的有效区间。", 422)
    with tempfile.TemporaryDirectory(prefix="motion-voice-") as folder:
        output = Path(folder) / name
        await _run("ffmpeg", "-nostdin", "-v", "error", "-rw_timeout", "12000000", "-format_whitelist",
                   _VIDEO_CONTAINERS, "-ss", str(start), "-i", source, "-t", str(duration), "-map", "0:a:0",
                   "-vn", "-sn", "-dn", "-map_metadata", "-1", "-ac", "1", "-ar", "24000", "-c:a",
                   "pcm_s16le", str(output), timeout=40)
        info = await _audio_facts(str(output), "wav")
        audio = await asyncio.to_thread(output.read_bytes)
        size = len(audio)
        info["sha256"] = hashlib.sha256(audio).hexdigest()
        try:
            oss = get_oss()
            existing = await oss.head_object_info(key)
            if existing is None:
                try:
                    await oss.put_object_file(key, output, content_type="audio/wav", forbid_overwrite=True)
                except OssError as exc:
                    if exc.status != 409:
                        raise
                    existing = await oss.head_object_info(key)
                    if not existing:
                        raise
            if existing and (existing["size"] != size or await read_voice_bytes(oss, key, size) != audio):
                raise LightError("MOTION_WORKSHOP_VOICE_CHANGED", "截取的音色参考已变化，请重新选择原片。", 409)
        except (OssError, OssNotConfigured) as exc:
            raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503) from exc
        async with get_db_session() as db:
            session = await db.get(Session, ctx.session_id, with_for_update=True)
            await require_scope(db, ctx, session)
            row = await db.get(FileAsset, asset_id)
            if row and not _matches(ctx, row, key):
                raise LightError("MOTION_WORKSHOP_ASSET", "这个素材标识已由其他素材使用。", 409)
            if row is None:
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
    return f"assets/{ctx.user_id}/{asset_id}/{asset_id.removeprefix(MOTION_VOICE_REFERENCE_ID_PREFIX)}.{voice.extension}"


def _matches_bound_voice(ctx, asset: FileAsset, voice) -> bool:
    legacy = f"assets/{ctx.user_id}/{asset.id}/motion-voice.{voice.extension}"
    return asset.mime == voice.mime and (
        _matches(ctx, asset, _destination(ctx, asset.id, voice)) or _matches(ctx, asset, legacy)
    )


async def selected_upload(db, *, user_id: str, workspace_id: str, form: dict) -> FileAsset | None:
    asset_ids = form.get("asset_ids", [])
    if not asset_ids:
        return None
    from sqlalchemy import select

    rows = (await db.scalars(select(FileAsset).where(
        FileAsset.user_id == user_id, FileAsset.workspace_id == workspace_id,
        FileAsset.id.in_(asset_ids), FileAsset.mime.startswith("audio/"),
    ))).all()
    if len(rows) > 1 or any(row.source != "user" or row.is_deleted or row.status != "ready" for row in rows):
        raise LightError("LIGHT_PRODUCTION_VOICE_OWNER", "请在本次制作里选择一份自己上传的录音。", 422)
    return rows[0] if rows else None


async def ensure(ctx, pinned: dict, *, no_speech: bool = False) -> str | None:
    from light.media_motion_spec import MotionSpec
    from light.motion_adaptation import pinned as current_pin
    from session.agent_event_log import prepare_agent_event_write

    if no_speech:
        return None
    await ctx.assert_run_current()
    async with get_db_session() as db:
        session = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id,
                                                  run_fence=ctx.run_fence)
        current = current_pin(session.light_production)
        if session.workspace_id != ctx.workspace_id or not current or current["id"] != pinned["id"]:
            raise VideoRequestError("会话选用的动作模板已变更，请重新准备改编。")
        uploaded = await selected_upload(db, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                                         form=session.light_production)
        if uploaded:
            return uploaded.id
        edition = await db.get(MediaTemplateEdition, pinned["id"])
        if not (edition and (edition.motion_spec or {}).get("voice_reference")):
            return None
        voice = MotionSpec.model_validate(edition.motion_spec).voice_reference
        asset_id = bound_id(ctx, edition.id, voice.key)
        destination = _destination(ctx, asset_id, voice)
        row = await db.get(FileAsset, asset_id)
        if row is not None:
            if _matches_bound_voice(ctx, row, voice) and 0 < row.size <= MAX_BYTES:
                return asset_id
            raise VideoRequestError("本会话的音色参考素材记录异常，请联系支持人员。")
        try:
            oss = get_oss()
            copied = await oss.head_object_info(destination) or await oss.copy(voice.key, destination)
        except (OssError, OssNotConfigured) as exc:
            raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503) from exc
        if not copied or not 0 < copied["size"] <= MAX_BYTES:
            raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", UNAVAILABLE_ERROR, 503)
        db.add(FileAsset(id=asset_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                         session_id=ctx.session_id, project_id=ctx.project_id or None,
                         name=destination.rsplit("/", 1)[-1], mime=voice.mime, oss_key=destination,
                         size=copied["size"], source="agent", transient=True, status="ready",
                         meta={"duration_sec": voice.duration_sec}, created_at=datetime.now(timezone.utc)))
        return asset_id


def card_request(request: dict) -> dict:
    """Private platform asset IDs are reconstructed at approval, never attached to cards."""
    if "takes" in request:
        return {**request, "takes": [{**take, "request": card_request(take["request"])}
                                     for take in request["takes"]]}
    inputs = request.get("input_assets", [])
    if not any(asset["asset_id"].startswith(MOTION_VOICE_REFERENCE_ID_PREFIX) for asset in inputs):
        return request
    return {**request, "input_assets": [
        {**asset, "asset_id": TEMPLATE_VOICE}
        if asset["asset_id"].startswith(MOTION_VOICE_REFERENCE_ID_PREFIX) else asset for asset in inputs
    ]}


async def restore_card_request(db, session: Session, edition_id: str, request: dict) -> dict:
    if "takes" in request:
        takes = []
        for take in request["takes"]:
            take_request = await restore_card_request(db, session, edition_id, take["request"])
            takes.append({**take, "request": take_request})
        return {**request, "takes": takes}
    inputs = request.get("input_assets", [])
    if not any(asset["asset_id"] == TEMPLATE_VOICE for asset in inputs):
        return request
    edition = await db.get(MediaTemplateEdition, edition_id)
    voice = (edition.motion_spec or {}).get("voice_reference") if edition else None
    if not voice:
        raise VideoRequestError("模板音色参考已变更，请重新确认改编。")
    ctx = SimpleNamespace(session_id=session.id, user_id=session.user_id, workspace_id=session.workspace_id)
    asset_id = bound_id(ctx, edition_id, voice["key"])
    return {**request, "input_assets": [
        {**asset, "asset_id": asset_id} if asset["asset_id"] == TEMPLATE_VOICE else asset for asset in inputs
    ]}


async def validate_input(ctx, spec: dict, edition_id: str, asset: FileAsset | None) -> str | None:
    from light.media_motion_spec import VoiceReference

    voice = VoiceReference.model_validate(raw) if (raw := spec.get("voice_reference")) else None
    if not asset:
        if voice:
            raise VideoRequestError("这条动作模板需要本次确认的音色参考。")
        return
    if asset.user_id != ctx.user_id or asset.workspace_id != ctx.workspace_id:
        raise VideoRequestError("音色参考必须属于当前商家的工作区。")
    if asset.id.startswith(MOTION_VOICE_REFERENCE_ID_PREFIX):
        if not voice or asset.id != bound_id(ctx, edition_id, voice.key) or not _matches_bound_voice(ctx, asset, voice):
            raise VideoRequestError("请使用当前模板下发的音色参考，或选择自己上传的音频。")
        if not 0 < asset.size <= MAX_BYTES:
            raise VideoRequestError(FORMAT_ERROR)
        return
    if asset.source != "user":
        raise VideoRequestError("请选择自己上传的音色参考。")
    try:
        checked = merchant_facts(asset)
        if checked:
            await require_merchant_source(asset, checked)
        else:
            # A production saved before content binding can seal its source
            # on first use. It must never replace a different sealed receipt.
            checked = await check_merchant_upload(asset)
            async with get_db_session() as db:
                current = await db.get(FileAsset, asset.id, with_for_update=True)
                if (not current or current.user_id != ctx.user_id or current.workspace_id != ctx.workspace_id
                        or current.is_deleted or current.status != "ready" or current.source != "user"):
                    raise LightError("LIGHT_PRODUCTION_VOICE_CHANGED", MERCHANT_CHANGED_ERROR, 409)
                save_merchant_facts(current, checked)
    except LightError as exc:
        if exc.status >= 500:
            raise UnavailableRecording(MERCHANT_UNAVAILABLE_ERROR) from exc
        if exc.code == "LIGHT_PRODUCTION_VOICE_CHANGED":
            raise ChangedRecording(MERCHANT_CHANGED_ERROR) from exc
        raise VideoRequestError(str(exc)) from exc
    return _recording_key(asset, checked)


class UnavailableRecording(VideoRequestError):
    """A recording could not be read before the provider received a request."""


class ChangedRecording(VideoRequestError):
    """The upload no longer matches the verified audio."""
