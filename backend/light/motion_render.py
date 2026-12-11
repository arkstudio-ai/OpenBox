"""Session material and render rules for a pinned motion template."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints

from billing.media import MediaQuote, with_input_fees
from core.oss import get_oss
from db.base import get_db_session
from db.models.file_asset import FileAsset, MOTION_REFERENCE_ID_PREFIX
from db.models.media_template import MediaTemplateEdition
from light.media_motion_spec import MOTION_OSS_PREFIX
from light.motion_adaptation import SUFFIX, pinned as pin, state
from tool.video_providers import VideoRequestError
from video.minimax_h3 import _words, dialogue


class MotionSpokenLine(BaseModel):
    speaker: Literal["hero"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600)]


class ApprovalRequired(VideoRequestError):
    """The current guided turn has no matching motion take approval."""


class QuoteChanged(VideoRequestError):
    """An unsubmitted take's accepted price differs from the current quote."""


FAILURE_MESSAGES = {
    "moderation": "视频服务未通过内容检查。请换一个立意后重新确认改编。",
    "parameters": "视频服务拒绝了本次素材或生成参数。请调整改编后重新确认。",
    "rate_limit": "视频服务当前请求过多，本次没有生成视频。",
    "workspace": "视频服务的账户权限、额度或余额暂时无法支持这次生成。",
    "safety_service": "视频服务的内容检查暂时不可用，本次没有生成视频。",
    "provider": "视频服务报告本次生成失败，未给出可显示的具体原因。",
    "not_sent": "本次生成请求没有发送，请检查素材后重新确认。",
    "bad_segment": "这段视频不完整。请确认后只重做这一段。",
    "clip_check_unavailable": "这一段暂时无法核验，已转后台人工处理。无需重新提交这一段。",
    "recording_unavailable": "暂时无法读取你上传的录音，本次生成请求没有发送。请稍后重新确认。",
    "recording_changed": "你上传的录音内容已变化，本次生成请求没有发送。请重新上传后确认。",
    "cancelled": "本次动作模板生成已取消。",
    "submission_unknown": "暂未确认视频服务是否已受理本次生成。请先核对旧任务，避免重复提交。",
}
_PROVIDER_REASON = {
    "2013": "parameters",
    "1026": "moderation",
    "content_safety_blocked": "moderation",
    "content_safety_rejected": "moderation",
    "content_policy_violation": "moderation",
    "moderation_blocked": "moderation",
    "moderation_failed": "moderation",
    "invalid_parameter": "parameters",
    "invalid_parameters": "parameters",
    "invalid_request": "parameters",
    "invalid_input": "parameters",
    "video_provider_request_rejected": "parameters",
    "video_provider_invalid_ratio": "parameters",
    "rate_limit_exceeded": "rate_limit",
    "video_provider_rate_limited": "rate_limit",
    "permission_denied": "workspace",
    "insufficient_balance": "workspace",
    "insufficient_quota": "workspace",
    "video_provider_permission_denied": "workspace",
    "video_provider_auth_rejected": "workspace",
    "video_provider_insufficient_balance": "workspace",
    "content_safety_unavailable": "safety_service",
    "jusuanhub_content_safety_unavailable": "safety_service",
}


def provider_failure_reason(data: dict | None = None, *, rejection: dict | None = None) -> str:
    """Classify structured codes without exposing anything the provider supplied."""
    rejection = rejection or {}
    if rejection.get("submission_outcome") == "ambiguous":
        return "submission_unknown"
    if rejection.get("submission_outcome") == "not_sent":
        return {"motion_recording_unavailable": "recording_unavailable",
                "motion_recording_changed": "recording_changed"}.get(rejection.get("code"), "not_sent")
    data = data if isinstance(data, dict) else {}
    error = data.get("error")
    code = error.get("code") if isinstance(error, dict) else data.get("error_code")
    if isinstance(code, (str, int)) and (reason := _PROVIDER_REASON.get(str(code).casefold())):
        return reason
    # H3 V2 also returns its numeric code as a suffix of error.message.
    message = error.get("message") if isinstance(error, dict) else None
    if isinstance(message, str) and (number := re.search(r"\((2013|1026)\)\s*$", message[-32:])):
        return _PROVIDER_REASON[number[1]]
    return _PROVIDER_REASON.get(rejection.get("code"), "provider")


def failure_reason(job) -> str | None:
    if (not (getattr(job, "request_data", None) or {}).get("motion_approval_hash")
            or job.status not in {"failed", "cancelled"}):
        return None
    if job.status == "cancelled":
        return "cancelled"
    data = getattr(job, "result_data", None) or {}
    if reason := data.get("motion_failure"):
        return reason if isinstance(reason, str) and reason in FAILURE_MESSAGES else "provider"
    if rejection := data.get("submit_error"):
        if rejection.get("submission_outcome") == "not_sent":
            return "not_sent"
        return provider_failure_reason(rejection=rejection)
    if (not job.provider_task_id and (job.request_data or {}).get("motion_dispatch_fence") is True
            and not data.get("provider_send_started")):
        return "not_sent"
    return "provider" if job.provider_task_id else "submission_unknown"


def failure_feedback(job) -> str | None:
    return FAILURE_MESSAGES.get(failure_reason(job))


def current_pin(form: dict) -> dict | None:
    run = form.get("run") or {}
    if run.get("action") == "render" and run.get("job_prefix") and run.get("revision") == form.get("revision"):
        return pin(form)
    return None


def guided_motion(ctx, form: dict) -> bool:
    return bool(getattr(ctx, "guided_video_render", False) and (
        pin(form) or (getattr(ctx, "production_video_spec", None) or {}).get("mode") == "motion"
    ))


def reserved_key(form: dict, key: str | None) -> bool:
    prefix = (form.get("run") or {}).get("job_prefix")
    return bool(pin(form) and prefix and key and (key == prefix + SUFFIX or key.startswith(prefix + ":motion:")))


def model(pinned: dict) -> str:
    return pinned["motion_spec"]["samples"][0]["model"]


def segment(pinned: dict, number: int = 1) -> dict:
    segments = pinned["motion_spec"]["segments"]
    if not 1 <= number <= len(segments):
        if len(segments) == 1:
            raise VideoRequestError("该动作模板只有一镜，请使用 shot=1。")
        raise VideoRequestError(f"请选择动作模板的第 1–{len(segments)} 段。")
    return segments[number - 1]


def resolution(pinned: dict, requested: str | None = None, selected: str | None = None) -> str:
    from core.config import get_config
    from light.mode import LightError
    from light.motion_adaptation import settings

    config = get_config()
    try:
        _, default, allowed = settings(config, pinned, requested)
    except LightError as exc:
        raise VideoRequestError(str(exc)) from exc
    return requested or (selected if selected in allowed else default)


async def quote(session_id: str, pinned: dict, resolution: str, image_count: int, number: int = 1) -> MediaQuote:
    from billing.partner import quote_generation_for_session

    seconds = segment(pinned, number)["duration_sec"]
    price = await quote_generation_for_session(session_id, model(pinned), resolution, seconds)
    return with_input_fees(price, images=image_count, video_seconds=seconds)


def prices_equal(left: Decimal | str | None, right: Decimal | str | None) -> bool:
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except InvalidOperation:
        return False


def whitebox_id(ctx, edition_id: str, key: str) -> str:
    identity = f"{ctx.workspace_id}:{ctx.user_id}:{ctx.session_id}:{edition_id}:{key}"
    return MOTION_REFERENCE_ID_PREFIX + hashlib.sha256(identity.encode()).hexdigest()[:40]


def _copy_key(ctx, asset_id: str) -> str:
    return f"assets/{ctx.user_id}/{asset_id}/motion-reference.mp4"


async def _sealed_spec(db, pinned: dict, number: int = 1) -> tuple[dict, str]:
    row = await db.get(MediaTemplateEdition, pinned["id"])
    spec = row.motion_spec if row else None
    segments = (spec or {}).get("segments") or []
    key = segments[number - 1].get("whitebox_key", "") if 1 <= number <= len(segments) else ""
    if not key.startswith(MOTION_OSS_PREFIX) or ".." in PurePosixPath(key).parts:
        raise VideoRequestError("找不到当前动作模板的白模，请重新选用模板。")
    return spec, key


def _matches_whitebox(ctx, row, expected_id: str) -> bool:
    return (row.id == expected_id and row.session_id == ctx.session_id and row.user_id == ctx.user_id
            and row.workspace_id == ctx.workspace_id and row.oss_key == _copy_key(ctx, expected_id)
            and row.mime == "video/mp4" and row.transient and row.status == "ready" and not row.is_deleted)


async def ensure_whitebox(ctx, pinned: dict, number: int = 1) -> str:
    """Copy once under the session fence, without granting access to the source key."""
    from session.agent_event_log import prepare_agent_event_write

    await ctx.assert_run_current()
    async with get_db_session() as db:
        session = await prepare_agent_event_write(db, session_id=ctx.session_id, user_id=ctx.user_id,
                                                  run_fence=ctx.run_fence)
        current = pin(session.light_production)
        if session.workspace_id != ctx.workspace_id or not current or current["id"] != pinned["id"]:
            raise VideoRequestError("会话选用的动作模板已变更，请重新准备改编。")
        spec, key = await _sealed_spec(db, current, number)
        asset_id = whitebox_id(ctx, current["id"], key)
        row = await db.get(FileAsset, asset_id)
        if row and _matches_whitebox(ctx, row, asset_id):
            return asset_id
        if row and (row.session_id != ctx.session_id or row.user_id != ctx.user_id
                    or row.workspace_id != ctx.workspace_id or row.oss_key != _copy_key(ctx, asset_id)):
            raise VideoRequestError("本会话的白模素材记录异常，请联系支持人员。")

        oss = get_oss()
        destination = _copy_key(ctx, asset_id)
        # A terminated transaction may have left the immutable copy in OSS.
        copied = (await oss.head(destination) if row is None else None) or await oss.copy(key, destination)
        if not copied or not 0 < copied["size"] <= 50 * 1024**2:
            raise VideoRequestError("动作模板白模暂不可用，请检查平台素材后重试。")
        if row is None:
            row = FileAsset(id=asset_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                            session_id=ctx.session_id, project_id=ctx.project_id or None,
                            name="motion-reference.mp4", mime="video/mp4", oss_key=destination,
                            source="agent", transient=True, created_at=datetime.now(timezone.utc))
            db.add(row)
        row.status = "ready"
        row.size = copied["size"]
        row.is_deleted = False
        row.deleted_at = None
        row.meta = {"duration_sec": segment(current, number)["duration_sec"],
                    "has_audio": spec["segments"][number - 1].get("has_audio", False)}
        return asset_id


_APPROVAL_FIELDS = {
    "prompt", "model", "resolution", "ratio", "duration", "generate_audio", "watermark", "seed", "shot",
    "input_assets", "motion_mapping", "motion_image_roles", "spoken_lines", "no_speech",
}


def request_payload(args) -> dict:
    """Serialize exactly the fields carried by a confirmed motion take."""
    return args.model_dump(mode="json", include=_APPROVAL_FIELDS, exclude_none=True)


def validate_parameters(args, pinned: dict, *, ignore_dialogue_case: bool = False) -> None:
    number = args.shot or 0
    take = segment(pinned, number)
    if args.model != model(pinned):
        raise VideoRequestError(f"该动作模板固定使用 {model(pinned)}，请使用模板模型。")
    if args.duration != take["duration_sec"] or args.ratio != take["aspect_ratio"]:
        raise VideoRequestError(f"该动作模板固定 {take['duration_sec']} 秒、{take['aspect_ratio']}，请使用模板规格。")
    skeleton = [item for item in pinned["motion_spec"]["skeleton"] if item.get("segment") in (None, number)]
    expected = {item["key"] for item in skeleton}
    if args.motion_mapping.keys() != expected or any(not value.strip() for value in args.motion_mapping.values()):
        raise VideoRequestError(f"对应表必须为每个骨架项填写非空内容，且只能包含这些键：{', '.join(sorted(expected))}。")
    if args.spoken_line or bool(args.spoken_lines) == args.no_speech:
        raise VideoRequestError("请填写主角的逐句 spoken_lines，或设置 no_speech=true，两者只能选一个。")
    if pinned["motion_spec"].get("use_original_soundtrack"):
        from light.motion_soundtrack import DIALOGUE_ERROR, VOICE_ERROR

        if not args.no_speech:
            raise VideoRequestError(DIALOGUE_ERROR)
        if any(ref.role == "reference_audio" for ref in args.input_assets):
            raise VideoRequestError(VOICE_ERROR)
    text = [line.text for line in args.spoken_lines]
    tagged = dialogue(args.prompt or "")
    if ([_words(line, ignore_case=ignore_dialogue_case) for line in tagged]
            != [_words(line, ignore_case=ignore_dialogue_case) for line in text]):
        raise VideoRequestError("提示词中的 H3 <d>[Language] 台词</d> 须与逐句 spoken_lines 内容和顺序一致（忽略标点和空格）。")
    speech = [line.get("chars") for line in take.get("speech", [])]
    limit = next((item["max_chars"] for item in skeleton
                  if item["key"] == "speech" and item.get("max_chars") is not None), None)
    if limit is None and speech and all(value is not None for value in speech):
        limit = sum(speech)
    chars = sum(not c.isspace() and not unicodedata.category(c).startswith("P") for line in text for c in line)
    if limit is not None and chars > limit:
        raise VideoRequestError(f"该动作模板的主角台词最多 {limit} 字，当前 {chars} 字，请缩短。")


def approval(form: dict, args) -> dict:
    run = form.get("run") or {}
    approved = state(form)
    prefix = run.get("job_prefix")
    if not current_pin(form) or args.allow_duplicate or not approved.get("approved_credits"):
        raise ApprovalRequired("请使用已确认的动作模板镜头和本次制作的提交键。")
    if (saved := approved.get("approved_request") or {}).get("takes"):
        from light import motion_batch

        take = motion_batch.approved_take(form, args.idempotency_key)
        if take and take["request"] == request_payload(args):
            return {"approved_credits": take["credits"]}
    elif args.idempotency_key == prefix + SUFFIX and saved == request_payload(args):
        return approved
    raise ApprovalRequired("本次请求和已确认的动作改编不一致，请重新展示确认卡。")


def approval_matches(form: dict, key: str, fingerprint: str, credits: str | None) -> bool:
    """Check the exact saved request and price again under the session lock."""
    from tool.video_production import content_hash

    approved = state(form)
    request = approved.get("approved_request")
    if not current_pin(form) or not request:
        return False
    if request.get("takes"):
        from light import motion_batch

        take = motion_batch.approved_take(form, key)
        return bool(take and content_hash(take["request"]) == fingerprint and prices_equal(take["credits"], credits))
    return (key == form["run"]["job_prefix"] + SUFFIX and content_hash(request) == fingerprint
            and prices_equal(approved.get("approved_credits"), credits))


_PRIVATE_FIELDS = re.compile(r"\b(?:original_key|whitebox_key|whitebox_prompt|whitebox_model)\b|转白模提示词|原片位置", re.I)


def _validate_private_data(args, spec: dict, key: str) -> None:
    payload = "\n".join([args.prompt or "", *args.motion_mapping.values(), *(line.text for line in args.spoken_lines)])
    folded = " ".join(unicodedata.normalize("NFKC", payload).casefold().split())
    source = spec.get("source") or {}
    secrets = [key, *(segment.get("whitebox_key") for segment in spec["segments"]),
               source.get("original_key"), source.get("whitebox_prompt"), source.get("whitebox_model")]
    if _PRIVATE_FIELDS.search(payload) or any(
        " ".join(unicodedata.normalize("NFKC", value).casefold().split()) in folded for value in secrets if value
    ):
        raise VideoRequestError("成片提示词、对应表和台词只能使用当前改编内容，请移除模板制作资料。")


async def validate_inputs(ctx, args, pinned: dict, inputs, roles) -> dict[str, str]:
    requested_roles = [ref.role for ref in args.input_assets]
    if any(role in {"first_frame", "last_frame"} for role in requested_roles):
        raise VideoRequestError("动作模板使用全能参考，不支持首帧或尾帧。")
    if requested_roles.count("reference_video") != 1 or roles.count("reference_video") != 1:
        raise VideoRequestError("请使用恰好一个 reference_video，并填写本会话下发的白模 ID。")
    if set(requested_roles) - {"reference_video", "reference_image", "reference_audio"}:
        raise VideoRequestError("请显式指定动作模板的白模、参考图片和音色参考角色。")
    audio_count = requested_roles.count("reference_audio")
    if audio_count > 1 or audio_count != roles.count("reference_audio"):
        raise VideoRequestError("每条动作模板镜头最多使用一段音色参考。")
    if args.no_speech and audio_count:
        raise VideoRequestError("无对白的镜头无需音色参考。")
    async with get_db_session() as db:
        spec, key = await _sealed_spec(db, pinned, args.shot or 1)
    if pinned["motion_spec"].get("use_original_soundtrack"):
        from light.motion_soundtrack import UnavailableSoundtrack, sealed_source

        try:
            sealed_source(spec)
        except UnavailableSoundtrack as exc:
            raise VideoRequestError("此模板的原声已不可用，请联系模板作者。") from exc
    whitebox = inputs[roles.index("reference_video")]
    if not _matches_whitebox(ctx, whitebox, whitebox_id(ctx, pinned["id"], key)):
        raise VideoRequestError("请使用当前会话由所选动作模板下发的白模，不能换成其他参考视频。")

    images = [row for row, role in zip(inputs, roles, strict=True) if role == "reference_image"]
    if any(row.user_id != ctx.user_id or row.workspace_id != ctx.workspace_id for row in images):
        raise VideoRequestError("主角图和商品图必须属于当前商家的工作区。")
    image_roles = args.motion_image_roles
    needs = pinned["motion_spec"]["needs"]
    if unknown := set(image_roles) - set(needs):
        raise VideoRequestError(f"该动作模板没有这些参考图位：{', '.join(sorted(unknown))}。")
    names = pinned["motion_spec"].get("need_names") or {}
    for name, need in needs.items():
        if need == "required" and name not in image_roles:
            raise VideoRequestError(f"该动作模板需要 {names.get(name, name)}，请添加当前商家的对应图片。")
    if (len(images) != len(image_roles) or requested_roles.count("reference_image") != len(images)
            or {row.id for row in images} != set(image_roles.values())):
        raise VideoRequestError("motion_image_roles 必须用模板的参考图位标记各自的参考图片 ID，且每个图位单独一张。")
    _validate_private_data(args, spec, key)
    if not args.no_speech and (audio_count or spec.get("voice_reference")):
        from light import motion_voice

        audio = inputs[roles.index("reference_audio")] if audio_count else None
        if recording_key := await motion_voice.validate_input(ctx, spec, pinned["id"], audio):
            return {audio.id: recording_key}
    return {}
