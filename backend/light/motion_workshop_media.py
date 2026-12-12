"""Prepare, generate and inspect media in a private creative-team workshop."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import JSON, and_, or_, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from assets.service import owned_ready_query
from billing.creative_team import is_creative_team
from core.oss import get_oss
from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.session import Session
from db.models.video_job import VideoJob
from light.media_motion_spec import MAX_REFERENCE_IMAGES, MotionSpec, whitebox_prompt_with_rhythm
from light.mode import LightError
from light.motion_render import FAILURE_MESSAGES, MotionSpokenLine, validate_parameters
from tool.tool import ToolContext, ToolResult
from tool.video_jusuanhub import LIMITS, METASO_MODEL, RATIOS
from tool.video_providers import VideoRequestError

SESSION_ENTRY = "motion_workshop"
KEY_PREFIX = "motion-workshop:"
WAN_MODEL = "wan3.0-video"
#: Models a draft may use to turn its source into a whitebox. Both take at most
#: 15 seconds of reference video, so neither changes how a template is segmented.
WHITEBOX_MODELS = (WAN_MODEL, METASO_MODEL)
WHITEBOX_CHANNELS = {WAN_MODEL: "dashscope", METASO_MODEL: "jusuanhub"}
_DURATION_TOLERANCE = 0.15
_ASPECT_TOLERANCE = 0.02
_VIDEO_CONTAINERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,mpegts,avi"
# H3 reads English direction and names its reference <Video 1>. It always voices its output.
_H3_WHITEBOX_PROMPT = (
    "Convert <Video 1> into a grey-model previs. Replace every person with a faceless plain white mannequin. "
    "Keep the camera, cuts, action timing, camera moves, framing, prop outlines and spatial layout exactly as in "
    "<Video 1>. Remove all subtitles, watermarks, logos and on-screen text. Untextured matte grey-white 3D render, "
    "no colour, no speech."
)
_WAN_PROMPT = (
    "将参考视频转换成灰模预演。所有人物换成无脸纯白人偶。保持镜头、切镜、动作时间、运镜、构图、"
    "道具轮廓与空间结构完全一致。去掉原片字幕、水印、标志及画面中的文字"
)


@dataclass(frozen=True)
class SampleImageRole:
    field: str
    generation_prompt: str
    video_description: str


SAMPLE_IMAGE_ROLES = {
    "hero_image": SampleImageRole(
        "hero_image_id",
        "为下方虚构短片设计一张主角参考照。只画一个虚构主角，清楚显示正脸和服装，全身，自然光，没有文字。",
        "是主角的形象参考，只取人物身份、面部和服装；动作、站位和构图以参考视频为准。",
    ),
    "product_image": SampleImageRole(
        "product_image_id",
        "根据下方虚构短片设计一个虚构商品或主要手持道具的参考图。只展示这个物件，背景干净，无文字或品牌标志。",
        "是商品或主要道具的参考，只取该物件的外形；它出现的位置和时机以参考视频为准。",
    ),
}


def image_role(key: str, name: str | None = None) -> SampleImageRole:
    """The wording for one of a template's picture slots; the author's own slots go by their name."""
    if key in SAMPLE_IMAGE_ROLES and not name:
        return SAMPLE_IMAGE_ROLES[key]
    name = name or key
    return SampleImageRole(
        f"{key}_id",
        f"为下方虚构短片设计一张「{name}」的参考图。只画这一个对象，清楚完整，背景干净，没有文字。",
        f"是「{name}」的参考，只取其外形；出现的位置、动作和构图以参考视频为准。",
    )


def owns_key(session_id: str | None, key: str | None) -> bool:
    return bool(session_id and key and key.startswith(f"{KEY_PREFIX}{session_id}:"))


def _key(ctx: ToolContext, stage: str, request_key: str) -> str:
    if not request_key or not request_key.strip():
        raise LightError("MOTION_WORKSHOP_REQUEST", "请为工坊操作提供稳定的请求标识。")
    key = hashlib.sha256(request_key.encode()).hexdigest()[:32]
    return f"{KEY_PREFIX}{ctx.session_id}:{stage}:{key}"


async def require_scope(db: AsyncSession, ctx: ToolContext, session: Session | None) -> None:
    if (not session or session.id != ctx.session_id or session.user_id != ctx.user_id
            or session.workspace_id != ctx.workspace_id or session.is_deleted
            or session.light_entry != SESSION_ENTRY or session.visibility != "private"
            or not await is_creative_team(db, ctx.workspace_id)):
        raise LightError("MOTION_WORKSHOP_ACCESS", "只有本草稿所属创意团队可以处理工坊素材。", 403)


def _require_route(model: str, channel: str, config) -> None:
    from tool.video_providers import resolve_route

    try:
        route = resolve_route(model, config)
    except RuntimeError as exc:
        raise VideoRequestError("工坊指定的视频模型未配置。") from exc
    if route.channel != channel or not route.allow_submit:
        raise VideoRequestError("工坊指定的视频模型未使用所需直连接口。")


def check_submission(ctx: ToolContext, args, config) -> tuple[str, str]:
    """Keep the private path independent of a merchant's composer selection."""
    prefix = f"{KEY_PREFIX}{ctx.session_id}:"
    key = args.idempotency_key or ""
    roles = [ref.role for ref in args.input_assets]
    if key.startswith(prefix + "whitebox:"):
        model = args.model if args.model in WHITEBOX_MODELS else WAN_MODEL
        channel = WHITEBOX_CHANNELS[model]
        valid = (args.resolution == "480p" and roles == ["reference_video"]
                 and (args.generate_audio is True if model == METASO_MODEL else args.generate_audio is not None))
    else:
        model, channel = METASO_MODEL, "jusuanhub"
        picture_roles = roles[1:-1] if roles and roles[-1] == "reference_audio" else roles[1:]
        valid = (key.startswith(prefix + "sample:") and args.generate_audio is True
                 and args.resolution in LIMITS[METASO_MODEL] and roles[:1] == ["reference_video"]
                 and len(picture_roles) <= MAX_REFERENCE_IMAGES and all(role == "reference_image" for role in picture_roles))
    if args.soundtrack and (model != METASO_MODEL or not args.no_speech or "reference_audio" in roles):
        raise VideoRequestError("成片使用原片声音仅适用于无对白、无音色参考的工坊样片。")
    if (not valid or args.model != model or args.watermark is not False
            or not 4 <= (args.duration or 0) <= 15 or args.ratio not in RATIOS):
        raise VideoRequestError("请从工坊按已配置的单段规格提交生成。")
    _require_route(model, channel, config)
    return model, args.resolution


async def _scope(ctx: ToolContext) -> None:
    await ctx.assert_run_current()
    async with get_db_session() as db:
        await require_scope(db, ctx, await db.get(Session, ctx.session_id))


async def _asset(ctx: ToolContext, asset_id: str, kind: str) -> FileAsset:
    async with get_db_session() as db:
        row = await db.scalar(owned_ready_query(ctx.user_id, ctx.workspace_id).where(
            FileAsset.id == asset_id, FileAsset.mime.startswith(kind + "/"),
        ))
    if not row:
        raise LightError("MOTION_WORKSHOP_ASSET", "素材不存在，或不属于当前创意团队和操作者。", 404)
    return row


async def _job(ctx: ToolContext, job_id: str, *, kind: str = "segment") -> VideoJob:
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
    if (not job or job.kind != kind or job.user_id != ctx.user_id
            or job.session_id != ctx.session_id or not owns_key(ctx.session_id, job.idempotency_key)):
        raise LightError("MOTION_WORKSHOP_JOB", "工坊中没有这个作业。", 404)
    return job


async def _require_no_unresolved_take(ctx: ToolContext, request_key: str, peers=()) -> None:
    async with get_db_session() as db:
        unresolved = await db.scalar(select(VideoJob.id).where(
            VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id, VideoJob.kind == "segment",
            VideoJob.idempotency_key.startswith(f"{KEY_PREFIX}{ctx.session_id}:", autoescape=True),
            ~VideoJob.idempotency_key.in_([request_key, *peers]),
            or_(and_(VideoJob.status == "submitting", VideoJob.provider_task_id.is_(None)),
                type_coerce(VideoJob.result_data, JSON)["submit_error"]["submission_outcome"].as_string() == "ambiguous"),
        ).limit(1))
    if unresolved:
        raise LightError("MOTION_WORKSHOP_UNKNOWN_OUTCOME", "原任务是否受理仍未确认，请先核对原任务。", 409)


async def _generated_whitebox(ctx: ToolContext, asset_id: str) -> FileAsset:
    async with get_db_session() as db:
        job = await db.scalar(select(VideoJob).where(
            VideoJob.kind == "segment", VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id,
            VideoJob.output_asset_id == asset_id, VideoJob.model.in_(WHITEBOX_MODELS), VideoJob.status == "completed",
            VideoJob.idempotency_key.startswith(f"{KEY_PREFIX}{ctx.session_id}:whitebox:", autoescape=True),
        ).limit(1))
    if not job:
        raise LightError("MOTION_WORKSHOP_WHITEBOX", "请选择本草稿已经完成的白模。", 409)
    return await _asset(ctx, asset_id, "video")


async def _run(*argv: str, timeout: float, report_failure: bool = False) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError as exc:
        raise LightError("MOTION_WORKSHOP_MEDIA_UNAVAILABLE", "工坊服务缺少视频处理程序。", 503) from exc
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            process.kill()
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise LightError("MOTION_WORKSHOP_MEDIA_TIMEOUT", "处理视频超时，请核对原片后重试。", 504) from None
    if process.returncode and not (report_failure and process.returncode > 0 and b'"error"' in stdout):
        raise LightError("MOTION_WORKSHOP_UNREADABLE_MEDIA", "无法读取或裁剪视频，请检查原片文件。", 422)
    return stdout


def _aspect_ratio(width: int, height: int) -> str | None:
    for ratio in sorted(RATIOS):
        left, right = (int(x) for x in ratio.split(":"))
        if abs((width / height) / (left / right) - 1) <= _ASPECT_TOLERANCE:
            return ratio
    return None


async def _probe(source: str) -> dict:
    output = await _run("ffprobe", "-v", "error", "-rw_timeout", "12000000", "-format_whitelist", _VIDEO_CONTAINERS, "-show_entries",
                        "format=duration:stream=codec_type,width,height,sample_aspect_ratio:stream_side_data=rotation", "-of", "json",
                        source, timeout=30)
    try:
        info = json.loads(output)
        streams = info["streams"]
        video = next(item for item in streams if item["codec_type"] == "video")
        width, height = int(video["width"]), int(video["height"])
        sar = (video.get("sample_aspect_ratio") or "").split(":")
        if len(sar) == 2 and all(value.isdigit() and int(value) > 0 for value in sar):
            width = round(width * int(sar[0]) / int(sar[1]))
        if any(abs(item.get("rotation", 0)) % 180 == 90 for item in video.get("side_data_list", [])):
            width, height = height, width
        seconds = float(info["format"]["duration"])
        if min(width, height) <= 0 or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError
    except (KeyError, TypeError, ValueError, StopIteration) as exc:
        raise LightError("MOTION_WORKSHOP_UNREADABLE_MEDIA", "视频没有可用的画面、时长或分辨率。", 422) from exc
    return {"duration_sec": seconds, "width": width, "height": height, "aspect_ratio": _aspect_ratio(width, height),
            "has_audio": any(item["codec_type"] == "audio" for item in streams),
            "has_subtitles": any(item["codec_type"] == "subtitle" for item in streams)}


async def cuts(ctx: ToolContext, asset_id: str) -> list[float]:
    """Seconds at which the picture changes abruptly: the clip's hard cuts, found from every frame."""
    asset = await _asset(ctx, asset_id, "video")
    output = await _run("ffmpeg", "-nostdin", "-v", "error", "-rw_timeout", "12000000", "-format_whitelist",
                        _VIDEO_CONTAINERS, "-i", _url(asset), "-an", "-vf",
                        "scale=320:-2,select='gt(scene,0.15)',metadata=print:file=-", "-f", "null", "-", timeout=90)
    found: list[float] = []
    for value in re.findall(r"pts_time:([0-9.]+)", output.decode(errors="replace")):
        second = round(float(value), 1)
        # A cut often scores on two neighbouring frames; the very first frame is not a cut.
        if second >= 0.3 and (not found or second - found[-1] >= 0.3):
            found.append(second)
    return found[:60]


def _url(asset: FileAsset) -> str:
    return get_oss().presign_get(asset.oss_key, expires_sec=300, internal=True)


async def _record_probe(ctx: ToolContext, asset: FileAsset, facts: dict) -> None:
    async with get_db_session() as db:
        row = await db.scalar(owned_ready_query(ctx.user_id, ctx.workspace_id).where(FileAsset.id == asset.id))
        if not row or row.oss_key != asset.oss_key:
            raise LightError("MOTION_WORKSHOP_ASSET", "素材已变更，请重新选择。", 409)
        row.meta = {**(row.meta or {}), **facts}


async def source_info(ctx: ToolContext, source_asset_id: str) -> dict:
    await _scope(ctx)
    return await _probe(_url(await _asset(ctx, source_asset_id, "video")))


def _check_cut(facts: dict, duration_sec: int, ratio: str, start_sec: float) -> None:
    if type(duration_sec) is not int or not 4 <= duration_sec <= 15:
        raise LightError("MOTION_WORKSHOP_DURATION", "单段动作模板请选择 4 至 15 秒。", 422)
    if not math.isfinite(start_sec) or start_sec < 0 or start_sec + duration_sec > facts["duration_sec"] + _DURATION_TOLERANCE:
        raise LightError("MOTION_WORKSHOP_TRIM", "请把裁剪区间放在原片时长内。", 422)
    if ratio not in RATIOS or facts["aspect_ratio"] != ratio:
        raise LightError("MOTION_WORKSHOP_ASPECT", "请选择与原片一致且模型支持的画幅。", 422)


async def validate_source_segments(ctx: ToolContext, asset_id: str, starts: list[float], seconds: list[int],
                                   ratio: str) -> None:
    facts = await source_info(ctx, asset_id)
    for start, duration in zip(starts, seconds, strict=True):
        _check_cut(facts, duration, ratio, start)


async def _prepare(ctx: ToolContext, source: FileAsset, duration_sec: int, ratio: str, start_sec: float,
                   *, retain_source_audio: bool = False) -> str:
    """Create a stable source clip without modifying the uploaded original."""
    identity = f"{ctx.session_id}:{source.id}:{source.oss_key}:{start_sec:.6f}:{duration_sec}:{ratio}"
    if retain_source_audio:
        identity += ":with-source-audio"
    digest = hashlib.sha256(identity.encode()).hexdigest()
    asset_id = "asset_workshop_" + digest[:36]
    filename = "source-with-audio.mp4" if retain_source_audio else "silent-source.mp4"
    key = f"assets/{ctx.user_id}/{asset_id}/{filename}"
    async with get_db_session() as db:
        row = await db.get(FileAsset, asset_id)
        if row and not row.is_deleted and row.status == "ready" and row.oss_key == key:
            return row.id

    source_url = _url(source)
    facts = await _probe(source_url)
    _check_cut(facts, duration_sec, ratio, start_sec)
    if retain_source_audio and not facts["has_audio"]:
        raise LightError("MOTION_WORKSHOP_SOURCE_AUDIO_REQUIRED", "原片没有音轨，请关闭保留原片声音或上传有声原片。", 422)
    left, right = (int(x) for x in ratio.split(":"))
    scale = max(1, min(1280, max(facts["width"], facts["height"])) // (2 * max(left, right)))
    resize = f"scale={2 * scale * left}:{2 * scale * right},setsar=1"
    audio_args = ("-map", "0:a:0", "-c:a", "aac") if retain_source_audio else ("-an",)
    with tempfile.TemporaryDirectory(prefix="motion-workshop-") as folder:
        output = Path(folder) / filename
        await _run("ffmpeg", "-nostdin", "-v", "error", "-rw_timeout", "12000000", "-format_whitelist", _VIDEO_CONTAINERS,
                   "-ss", str(start_sec),
                   "-i", source_url, "-t", str(duration_sec), "-map", "0:v:0", *audio_args, "-sn", "-dn",
                   "-map_metadata", "-1", "-vf", resize,
                   "-c:v", "libx264", "-preset", "fast", "-crf", "24", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                   str(output), timeout=120)
        facts = await _probe(str(output))
        if (facts["has_audio"] is not retain_source_audio or facts["has_subtitles"] or facts["aspect_ratio"] != ratio
                or abs(facts["duration_sec"] - duration_sec) > _DURATION_TOLERANCE):
            raise LightError("MOTION_WORKSHOP_TRIM", "裁剪结果的时长、画幅或音轨不符合设置，请检查原片。", 422)
        size = output.stat().st_size
        async with get_db_session() as db:
            session = await db.get(Session, ctx.session_id, with_for_update=True)
            await require_scope(db, ctx, session)
            row = await db.get(FileAsset, asset_id)
            if row and not row.is_deleted and row.status == "ready" and row.oss_key == key:
                return row.id
            if row and (row.user_id != ctx.user_id or row.workspace_id != ctx.workspace_id
                        or row.session_id != ctx.session_id or row.oss_key != key):
                raise LightError("MOTION_WORKSHOP_ASSET", "这个素材标识已由其他素材使用。", 409)
            await get_oss().put_object_file(key, output, content_type="video/mp4", forbid_overwrite=True)
            if row is None:
                row = FileAsset(id=asset_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                                session_id=ctx.session_id, project_id=ctx.project_id or None, name=output.name,
                                mime="video/mp4", oss_key=key, source="agent", transient=True,
                                created_at=datetime.now(timezone.utc))
                db.add(row)
            row.size, row.meta, row.status = size, facts, "ready"
            row.is_deleted, row.deleted_at = False, None
    return asset_id


def _private_context(ctx: ToolContext, *, part_id: str = "") -> ToolContext:
    return replace(ctx, message_id="", part_id=part_id, run_id="", run_generation=0, transient_output=True)


def job_state(job: VideoJob) -> str:
    outcome = (job.result_data or {}).get("submit_error") or {}
    if outcome.get("submission_outcome") == "ambiguous" or job.status == "submitting" and not job.provider_task_id:
        return "outcome_unknown"
    return job.status


async def _job_view(ctx: ToolContext, job: VideoJob) -> dict:
    status = job_state(job)
    views = {"job_id": job.id, "status": status, "asset_id": None, "error": None, "failure_code": None}
    if job.idempotency_key.startswith(f"{KEY_PREFIX}{ctx.session_id}:sample:"):
        inputs = (job.request_data or {}).get("input_asset_ids") or []
        views.update({role.field: inputs[index] if index < len(inputs) else None
                      for index, role in enumerate(SAMPLE_IMAGE_ROLES.values(), start=1)}, prompt=job.prompt)
    if job.status == "completed" and job.output_asset_id:
        asset = await _asset(ctx, job.output_asset_id, "video")
        if asset.session_id != ctx.session_id:
            raise LightError("MOTION_WORKSHOP_JOB", "作业结果不属于当前草稿。", 409)
        views["asset_id"] = asset.id
        if (job.result_data or {}).get("soundtrack_fallback"):
            views["soundtrack_fallback"] = True
    if status == "outcome_unknown":
        views.update(error="暂未确认服务商是否受理，请先检查原作业。", failure_code="MOTION_WORKSHOP_UNKNOWN_OUTCOME")
    elif job.status in {"failed", "cancelled"}:
        reason = (job.result_data or {}).get("motion_failure")
        if job.status == "cancelled" and (job.error or "").startswith("cancelled locally;"):
            message = "工坊已取消跟踪，视频服务仍可能完成原任务。"
        else:
            message = FAILURE_MESSAGES.get(reason) or ("本次生成未完成。" if job.status == "failed" else "本次生成已取消。")
        views.update(error=message,
                     failure_code=(job.result_data or {}).get("failure_code") or "MOTION_WORKSHOP_VIDEO_FAILED")
    return views


async def _submit(ctx: ToolContext, args) -> dict:
    from light import motion_admissions
    from tool.video_production import execute_generate

    motion_admissions.require_open()
    result = await execute_generate(args, _private_context(ctx))
    if job_id := result.metadata.get("job_id"):
        return await _job_view(ctx, await _job(ctx, job_id))
    raise LightError("MOTION_WORKSHOP_VIDEO_REFUSED", "视频服务暂不能接受这次工坊生成。请检查模型配置或素材。", 409)


def whitebox_has_audio(model: str | None, retain_source_audio: bool) -> bool:
    """H3 cannot render a silent clip, so its whitebox always carries a track."""
    return retain_source_audio or model == METASO_MODEL


async def start_whitebox(ctx: ToolContext, source_asset_id: str, prompt: str, duration_sec: int,
                         ratio: str, request_key: str, *, start_sec: float = 0, retain_source_audio: bool = False,
                         model: str = WAN_MODEL) -> dict:
    from core.config import get_config
    from tool.video_production import VideoInputRef, WorkshopTake

    await _scope(ctx)
    prompt = prompt.strip()
    if model not in WHITEBOX_MODELS:
        raise LightError("MOTION_WORKSHOP_WHITEBOX_MODEL", "请选择可用的转白模模型。", 422)
    if model == METASO_MODEL:
        wan_prompt, limit = f"{_H3_WHITEBOX_PROMPT}\n{prompt}", 7000
    else:
        audio_instruction = "。保留参考视频的声音和节奏。" if retain_source_audio else "，保持全程无声。"
        wan_prompt, limit = f"{_WAN_PROMPT}{audio_instruction}\n{prompt}", 20_000
    if not prompt or len(wan_prompt) > limit:
        raise LightError("MOTION_WORKSHOP_PROMPT", "请填写具体的动作转换提示词，长度不要超过所选模型的上限。", 422)
    key = _key(ctx, "whitebox", request_key)
    await _require_no_unresolved_take(ctx, key)
    source = await _asset(ctx, source_asset_id, "video")
    try:
        _require_route(model, WHITEBOX_CHANNELS[model], get_config())
    except VideoRequestError as exc:
        raise LightError("MOTION_WORKSHOP_VIDEO_REFUSED", str(exc), 409) from exc
    prepared = await _prepare(ctx, source, duration_sec, ratio, start_sec, retain_source_audio=retain_source_audio)
    return await _submit(ctx, WorkshopTake(action="submit", idempotency_key=key, prompt=wan_prompt,
        model=model, resolution="480p", ratio=ratio, duration=duration_sec,
        generate_audio=whitebox_has_audio(model, retain_source_audio),
        no_speech=True, watermark=False, input_assets=[VideoInputRef(asset_id=prepared, role="reference_video")]))


async def validate_sample(ctx: ToolContext, whitebox_asset_id: str, spec: MotionSpec, prompt: str,
                          mapping: dict[str, str], spoken_lines: list[MotionSpokenLine], image_inputs: dict,
                          request_key: str, *, no_speech: bool, resolution: str, segment: int = 1, peers=(),
                          voice_asset_id: str | None = None) -> str:
    from core.config import get_config
    from light.motion_workshop import sample_dialogue_prompt
    from tool.video_production import MotionTake

    await _scope(ctx)
    await _generated_whitebox(ctx, whitebox_asset_id)
    await _require_no_unresolved_take(ctx, _key(ctx, "sample", request_key), [_key(ctx, "sample", key) for key in peers])
    take = spec.segments[segment - 1]
    if len(image_inputs) > MAX_REFERENCE_IMAGES:
        raise LightError("MOTION_WORKSHOP_ASSET", f"一条样片最多带 {MAX_REFERENCE_IMAGES} 张参考图。", 422)
    image_ids = [image["asset_id"] for image in image_inputs.values() if image.get("asset_id")]
    if len(image_ids) != len(set(image_ids)):
        raise LightError("MOTION_WORKSHOP_ASSET", "每个参考图位请用不同的图片。", 422)
    for image in image_ids:
        await _asset(ctx, image, "image")
    # A role left to the video model sends no picture, so later pictures move up.
    sent = [key for key, image in image_inputs.items() if image["source"] != "none"]
    # An uploaded hero or product picture is introduced by the author's own prompt, as before.
    # A slot the author named is always introduced, or the model cannot tell the pictures apart.
    descriptions = [f"<Picture {index}> {image_role(key, image_inputs[key].get('name')).video_description}"
                    for index, key in enumerate(sent, start=1)
                    if image_inputs[key]["source"] == "generated" or key not in SAMPLE_IMAGE_ROLES]
    prompt = "\n".join([*descriptions, prompt])
    prompt = sample_dialogue_prompt(prompt, [line.text for line in spoken_lines])
    prompt = whitebox_prompt_with_rhythm(prompt, has_audio=take.has_audio)
    if voice_asset_id:
        from light import motion_voice

        await motion_voice.workshop_voice_facts(await _asset(ctx, voice_asset_id, "audio"))
        prompt = motion_voice.with_voice_prompt(prompt, no_speech=no_speech)
    if spec.use_original_soundtrack and len(spec.segments) > 1:
        from light.motion_soundtrack import SILENT_PERFORMANCE

        prompt = f"{prompt}\n{SILENT_PERFORMANCE}"
    if len(prompt) > 7000:
        raise LightError("MOTION_WORKSHOP_SAMPLE_SPEC", "秘塔 H3 提示词不得超过 7000 字。", 422)
    try:
        low, high = LIMITS[METASO_MODEL].get(resolution, (0, 0))
        if not low <= take.duration_sec <= high:
            raise VideoRequestError("请选择秘塔 H3 支持的样片清晰度。")
        validated = MotionTake(model=METASO_MODEL, duration=take.duration_sec, ratio=take.aspect_ratio,
                               resolution=resolution, prompt=prompt, shot=segment, spoken_lines=spoken_lines,
                               motion_mapping=mapping, no_speech=no_speech, generate_audio=True)
        validate_parameters(validated, {"motion_spec": spec.public_spec()}, ignore_dialogue_case=True)
    except ValueError as exc:
        raise LightError("MOTION_WORKSHOP_SAMPLE_SPEC", "样片提示词、台词或改编对应表无效。", 422) from exc
    except VideoRequestError as exc:
        raise LightError("MOTION_WORKSHOP_SAMPLE_SPEC", str(exc), 422) from exc
    try:
        _require_route(METASO_MODEL, "jusuanhub", get_config())
    except VideoRequestError as exc:
        raise LightError("MOTION_WORKSHOP_VIDEO_REFUSED", str(exc), 409) from exc
    return prompt


async def start_sample(ctx: ToolContext, whitebox_asset_id: str, spec: MotionSpec, prompt: str,
                       mapping: dict[str, str], spoken_lines: list[MotionSpokenLine], image_inputs: dict,
                       request_key: str, *, no_speech: bool = False, resolution: str = "768p",
                       segment: int = 1, peers=(), voice_asset_id: str | None = None,
                       soundtrack: dict | None = None) -> dict:
    from tool.video_production import VideoInputRef, WorkshopTake

    options = {"segment": segment, "peers": peers} if len(spec.segments) > 1 else {}
    if voice_asset_id:
        options["voice_asset_id"] = voice_asset_id
    prompt = await validate_sample(ctx, whitebox_asset_id, spec, prompt, mapping, spoken_lines, image_inputs,
                                   request_key, no_speech=no_speech, resolution=resolution, **options)
    if not all(image.get("asset_id") for image in image_inputs.values() if image["source"] != "none"):
        raise LightError("MOTION_WORKSHOP_ASSET", "请等待样片参考图全部就绪。", 409)
    take = spec.segments[segment - 1]
    refs = [VideoInputRef(asset_id=whitebox_asset_id, role="reference_video")]
    refs.extend(VideoInputRef(asset_id=image["asset_id"], role="reference_image")
                for image in image_inputs.values() if image.get("asset_id"))
    if voice_asset_id:
        refs.append(VideoInputRef(asset_id=voice_asset_id, role="reference_audio"))
    result = await _submit(ctx, WorkshopTake(action="submit", idempotency_key=_key(ctx, "sample", request_key), prompt=prompt,
        model=METASO_MODEL, resolution=resolution, ratio=take.aspect_ratio, duration=take.duration_sec,
        generate_audio=True, no_speech=no_speech, watermark=False, input_assets=refs, soundtrack=soundtrack))
    return {**result, **{role.field: image_inputs.get(key, {}).get("asset_id") for key, role in SAMPLE_IMAGE_ROLES.items()},
            "image_sources": {key: source["source"] for key, source in image_inputs.items() if source.get("asset_id")},
            "prompt": prompt}


async def status(ctx: ToolContext, job_id: str) -> dict:
    from tool.video_production import VideoGenerateArgs, execute_generate

    await _scope(ctx)
    job = await _job(ctx, job_id)
    if job.provider_task_id and job.status == "failed" and job_state(job) == "outcome_unknown":
        async with get_db_session() as db:
            current = await db.get(VideoJob, job.id, with_for_update=True)
            if (current and current.provider_task_id == job.provider_task_id and current.status == "failed"
                    and job_state(current) == "outcome_unknown"):
                # An accepted task can temporarily return UNKNOWN. Restore the
                # existing receipt to polling without dispatching another job.
                current.status, current.error, current.completed_at = "in_progress", None, None
                current.result_data = {key: value for key, value in current.result_data.items()
                                       if key not in {"submit_error", "failure_code", "motion_failure"}}
        job = await _job(ctx, job_id)
    if job.status not in {"failed", "cancelled", "completed"}:
        await execute_generate(VideoGenerateArgs(action="status", job_id=job.id), _private_context(ctx))
        job = await _job(ctx, job_id)
    return await _job_view(ctx, job)


def _original_jobs(ctx: ToolContext, request_key: str):
    return select(VideoJob).where(
        VideoJob.kind == "segment", VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id,
        VideoJob.idempotency_key.in_([_key(ctx, stage, request_key) for stage in ("whitebox", "sample")]),
    )


async def existing(ctx: ToolContext, request_key: str) -> dict | None:
    """Recover the provider job committed just before the draft recorded its ID."""
    await _scope(ctx)
    async with get_db_session() as db:
        jobs = (await db.scalars(_original_jobs(ctx, request_key))).all()
    if len(jobs) > 1:
        raise LightError("MOTION_WORKSHOP_REQUEST", "请求标识对应了多个工坊作业。", 409)
    return await _job_view(ctx, jobs[0]) if jobs else None


async def abandon_unknown(db, ctx: ToolContext, operation: dict, resolution: dict) -> None:
    """Retire the original attempt after the owner verifies non-acceptance.

    The caller holds the draft lock that also protects dispatch. Lock the
    stored job to ensure an accepted receipt cannot be ignored when unlocking.
    """
    jobs = (await db.scalars(_original_jobs(ctx, operation["key"]).with_for_update())).all()
    expected = operation.get("job_id")
    if len(jobs) > 1 or (expected and (not jobs or jobs[0].id != expected)):
        raise LightError("MOTION_WORKSHOP_RESOLUTION_UNAVAILABLE", "原任务记录已变化，请先检查进度。", 409)
    if not jobs:
        return
    job = jobs[0]
    if job.provider_task_id or job_state(job) != "outcome_unknown":
        raise LightError("MOTION_WORKSHOP_RESOLUTION_UNAVAILABLE", "已找到原任务记录，请继续检查进度。", 409)
    now = datetime.now(timezone.utc)
    result = job.result_data or {}
    job.status, job.updated_at, job.completed_at = "cancelled", now, now
    job.error = "已确认服务商未受理，工坊已放弃本次。"
    job.result_data = {
        **result, "outcome_resolution": resolution,
        "submit_error": {**(result.get("submit_error") or {}), "submission_outcome": "not_accepted"},
    }
    from trajectory.jobs import record_job_in_tx

    await record_job_in_tx(db, job)


async def cancel(ctx: ToolContext, job_id: str) -> dict:
    from tool.video_production import VideoGenerateArgs, execute_generate

    await _scope(ctx)
    view = await _job_view(ctx, await _job(ctx, job_id))
    if view["status"] == "outcome_unknown":
        return view
    await execute_generate(VideoGenerateArgs(action="cancel", job_id=job_id), _private_context(ctx))
    return await _job_view(ctx, await _job(ctx, job_id))


async def _analyze(ctx: ToolContext, asset_id: str, *, text_only: bool) -> ToolResult:
    from tool.video_analyze import VideoAnalyzeArgs, execute

    return await execute(VideoAnalyzeArgs(action="screen_text" if text_only else "analyze",
                                          source=asset_id, transcribe=False), _private_context(ctx))


async def inspect_whitebox(ctx: ToolContext, asset_id: str, duration_sec: int, ratio: str,
                           *, retain_source_audio: bool = False) -> dict:
    await _scope(ctx)
    asset = await _generated_whitebox(ctx, asset_id)
    facts = await _probe(_url(asset))
    await _record_probe(ctx, asset, facts)
    duration_matches = abs(facts["duration_sec"] - duration_sec) <= _DURATION_TOLERANCE
    ratio_matches = facts["aspect_ratio"] == ratio
    findings = [label for matches, label in (
        (duration_matches, "时长与所选原片片段不一致"), (ratio_matches, "画幅不一致"),
        (facts["has_audio"] is retain_source_audio, "白模缺少音轨" if retain_source_audio else "白模含音轨"),
        (not facts["has_subtitles"], "白模含字幕轨"),
    ) if not matches]
    has_text, vision_job_id, text_items = None, None, []
    if not findings:
        result = await _analyze(ctx, asset.id, text_only=True)
        vision_job_id = result.metadata.get("job_id")
        report = result.metadata.get("screen_text") or {}
        if result.metadata.get("status") == "completed" and isinstance(report.get("has_text"), bool):
            has_text = report["has_text"] or bool(report.get("items"))
            text_items = [{"text": str(item.get("text") or "")[:80], "seconds": (item.get("seconds") or [None])[0]}
                          for item in (report.get("items") or [])[:8] if isinstance(item, dict)]
        if has_text is not False:
            findings.append("抽帧发现文字" if has_text else "抽帧文字检查未完成")
    return {**facts, "passed": not findings and has_text is False, "duration_matches": duration_matches,
            "ratio_matches": ratio_matches, "has_text": has_text, "vision_job_id": vision_job_id, "findings": findings,
            "text_items": text_items}


async def transcribe(ctx: ToolContext, asset_id: str) -> dict:
    from tool.video_production import VideoTranscribeArgs, execute_transcribe

    await _scope(ctx)
    asset = await _asset(ctx, asset_id, "video")
    facts = await _probe(_url(asset))
    if not facts["has_audio"]:
        return {"job_id": None, "status": "completed", "text": "", "sentences": []}
    # The existing transcription service uses these media facts for admission
    # and settlement. Record the local probe so it needs no second IMS probe.
    await _record_probe(ctx, asset, facts)
    result = await execute_transcribe(VideoTranscribeArgs(action="submit", asset_id=asset_id, language="auto",
                                                           idempotency_key=_key(ctx, "stt", asset_id)), _private_context(ctx))
    if not (job_id := result.metadata.get("job_id")):
        raise LightError("MOTION_WORKSHOP_TRANSCRIPTION", "转写服务未完成，请检查原作业。", 409)
    job = await _job(ctx, job_id, kind="stt")
    transcript = (job.result_data or {}).get("transcript") or {}
    return {"job_id": job.id, "status": job.status, "text": transcript.get("text", ""),
            "sentences": transcript.get("sentences") or []}


async def draft_rules(ctx: ToolContext, source_asset_id: str, whitebox_asset_id: str, *,
                      duration_sec: int, source_start_sec: float = 0) -> dict:
    await _scope(ctx)
    source = await _asset(ctx, source_asset_id, "video")
    facts = await _probe(_url(source))
    _check_cut(facts, duration_sec, facts["aspect_ratio"], source_start_sec)
    whitebox = await _generated_whitebox(ctx, whitebox_asset_id)
    result = await _analyze(ctx, whitebox.id, text_only=False)
    if result.metadata.get("status") != "completed" or not (analysis := result.metadata.get("analysis")):
        raise LightError("MOTION_WORKSHOP_RULE_DRAFT", "白模画面分析尚未完成，请稍后重试。", 409)
    transcript = await transcribe(ctx, source.id)
    if transcript["status"] != "completed":
        raise LightError("MOTION_WORKSHOP_TRANSCRIPTION", "原片转写尚未完成，请检查原作业。", 409)
    structure = [beat for beat in analysis.get("structure", []) if beat.get("what") and beat["from_sec"] < duration_sec]
    summary = (analysis.get("visual_style") or "").strip()
    action = "\n".join([summary, *(f"{beat['from_sec']:g}–{min(beat['to_sec'], duration_sec):g} 秒 {beat['what']}"
                                   for beat in structure)]).strip()
    core = (analysis.get("hook") or analysis.get("topic") or "").strip()
    if not action or not core:
        raise LightError("MOTION_WORKSHOP_RULE_DRAFT", "画面分析没有返回可供核对的要点和戏核。", 409)
    skeleton = [{"key": f"action_{i}", "fact": beat["what"]} for i, beat in enumerate(structure, start=1)][:62]
    if summary:
        skeleton.insert(0, {"key": "camera", "fact": summary})
    speech = []
    for sentence in transcript["sentences"]:
        start, end = max(0, sentence["from_sec"] - source_start_sec), min(duration_sec, sentence["to_sec"] - source_start_sec)
        if start < end:
            speech.append({"from_sec": start, "to_sec": end, "speaker": "待校对说话人"})
    return {"action": action[:7000], "speech": speech[:32], "skeleton": skeleton, "core": core[:7000],
            "directions": [], "scope": "general", "industry_hints": {},
            "needs": {"hero_image": "optional", "product_image": "optional"}}
