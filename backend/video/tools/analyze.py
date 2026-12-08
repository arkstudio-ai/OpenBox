"""Turn a video into a structured analysis: sampled frames + transcript → JSON.

What only the backend can do lives here: prove the source is the caller's,
stage frames in the account's OSS bucket, call the vision model and the ASR
provider with the platform's credentials, meter both, and keep a durable,
idempotent record so the same video is never analysed (and billed) twice for
one person. The sampling itself runs in the person's sandbox with ffmpeg —
the bytes never pass through the backend.

Hard rule (measured 2026-09-09, 4bb0d546:docs/spikes/M0_AUTOPILOT_SPIKES_20260909.md §B):
with no frames the model invents the picture in confident detail. Fewer than
``video_analysis.min_frames`` uploaded frames is a failure, never a text-only
fallback.
"""
from __future__ import annotations

from video.providers import generation
from video import jobs as video_jobs

import asyncio
import hashlib
import json
import math
import re
import shlex
from datetime import datetime, timezone
from decimal import Decimal

from billing.denomination import video_ratio
from decimal import Decimal
from typing import Any, Callable, Literal
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator

from autopilot import ledger as autopilot_ledger
from billing.gpt_quota import admit_gpt_operation, admitted_scope
from core.log import create_logger
from tool.framework.tool import ToolContext, ToolResult, define_tool
from video.analysis import (
    PROMPT,
    SCREEN_TEXT_PROMPT,
    AnalysisParseError,
    ScreenTextReport,
    VideoAnalysis,
    parse_analysis,
    parse_screen_text,
)
from video.vision_contract import selected_model

log = create_logger("tool.video_analyze")

KIND = "analyze"
#: `action="screen_text"`: frames only, one question — is there text in the picture?
SCREEN_TEXT_KIND = "screen_text"
#: Text-check sampling: about one frame per second, never fewer than this many
#: frames per clip, never more than the vision call comfortably takes.
SCREEN_TEXT_MIN_FRAMES = 6
SCREEN_TEXT_MAX_FRAMES = 16
_MD5 = re.compile(r"^[0-9a-f]{32}$")
_MEDIA_HOSTS = ("douyinvod.com", "aliyuncs.com", "bytecdn.cn", "byteimg.com")
_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0 Safari/537.36"


class VideoAnalyzeArgs(BaseModel):
    #: `analyze` — the full structured breakdown (frames + transcript).
    #: `screen_text` — only "is there any text in the picture?", sampled at
    #: about 1 fps, for checking a generated take before accepting it.
    action: Literal["analyze", "status", "screen_text", "retry"] = "analyze"
    #: An owned asset_id (or asset name), a workspace path, or an https media
    #: URL (direct mp4/m3u8 — not a web page).
    source: str | None = Field(default=None, min_length=1, max_length=2048)
    #: Number of frames to sample; default from config (analyze) or about one
    #: per second of video (screen_text).
    frames: int | None = Field(default=None, ge=4, le=16)
    #: Set false to skip speech-to-text (e.g. music-only clips).
    transcribe: bool | None = None
    #: Re-run even if this source was analysed before.
    force: bool = False
    job_id: str | None = Field(default=None, max_length=96)

    @model_validator(mode="after")
    def _by_action(self) -> "VideoAnalyzeArgs":
        if self.action in ("analyze", "screen_text") and not self.source:
            raise ValueError(f"{self.action} requires source")
        if self.action in ("status", "retry") and not self.job_id:
            raise ValueError(f"{self.action} requires job_id")
        return self


class AnalyzeRefusal(Exception):
    public_message = True


# ── source resolution ────────────────────────────────────────────────────────

def _needs_sandbox(args: dict) -> bool:
    if args.get("action") in {"status", "retry"}:
        return False
    source = args.get("source")
    owned_asset = isinstance(source, str) and bool(source.strip()) and not source.startswith(("/", "https://", "http://", "oss://"))
    visual_only = args.get("action") == "screen_text" or args.get("transcribe") is False
    return not (visual_only and owned_asset)


async def _resolve_source(source: str, ctx: ToolContext, *, cloud_asset=False) -> tuple[str, str, str]:
    """Return (kind, ffmpeg_input, digest_seed). kind: url | asset | path."""

    if source.startswith("oss://") or source.startswith("https://") or source.startswith("http://"):
        parts = urlsplit(source)
        host = (parts.hostname or "").lower().rstrip(".")
        if parts.username is not None or parts.password is not None:
            raise AnalyzeRefusal("Use a media URL without embedded credentials.")
        owned = _owned_bucket_key(source, ctx)
        if owned is not None:
            # The asset bucket is private: ffmpeg on the desktop needs a signed
            # URL, and the cache key must stay the stable unsigned object.
            from core.oss import get_oss
            from sandbox.assets import _use_internal_oss

            oss = get_oss()
            signed = oss.presign_get(owned, expires_sec=3600, internal=_use_internal_oss(oss))
            return "url", signed, f"https://{oss.host}/{owned}"
        if parts.scheme not in {"https", "http"} or not any(host == h or host.endswith("." + h) for h in _MEDIA_HOSTS):
            raise AnalyzeRefusal(
                f"{host!r} is not a known media host; pass an owned asset_id, a workspace path, "
                "or a direct media URL (web pages must be resolved by the browser first)"
            )
        seed = parts._replace(query="", fragment="").geturl()
        if parts.query:
            seed += ":query:" + hashlib.sha256(parts.query.encode()).hexdigest()
        return "url", source, seed
    if source.startswith("/"):
        digest = await _content_digest(ctx, source)
        version = f"md5:{digest}" if digest else f"part:{ctx.part_id or uuid4().hex}"
        return "path", source, f"path:{ctx.user_id}:{source}:{version}"
    row = await video_jobs.find_owned_asset(source, ctx)
    if not row:
        raise AnalyzeRefusal(f"{source!r} is not a ready asset owned by you, a workspace path, or a media URL")
    if not row.mime.startswith("video/"):
        raise AnalyzeRefusal(f"asset {source!r} is {row.mime}; only videos can be analysed")
    if cloud_asset:
        if ctx.workspace_id and row.workspace_id != ctx.workspace_id:
            raise AnalyzeRefusal("Choose a ready video in this workspace.")
        return "asset", row.oss_key, f"asset:{row.id}"
    path = await video_jobs.materialize_asset(row, ctx)
    return "asset", path, f"asset:{row.id}"


def _owned_bucket_key(ref: str, ctx: ToolContext) -> str | None:
    """Object key when `ref` points into the configured asset bucket.

    Returns None for any other URL (public CDN, another bucket, OSS not
    configured). Refuses an object in our bucket that belongs to someone else:
    a signed URL would otherwise let one person read another's private video.
    """
    from core.oss import OssNotConfigured, get_oss

    try:
        oss = get_oss()
    except OssNotConfigured:
        return None
    if ref.startswith("oss://"):
        bucket, _, key = ref[6:].partition("/")
        if bucket != oss.bucket:
            return None
    else:
        parts = urlsplit(ref)
        if (parts.hostname or "").lower().rstrip(".") not in (oss.host.lower(), oss.internal_host.lower()):
            return None
        if parts.port not in (None, 443 if parts.scheme == "https" else 80):
            raise AnalyzeRefusal("Use the configured asset bucket endpoint.")
        key = parts.path.lstrip("/")
    key = unquote(key)
    if not key.startswith(f"assets/{ctx.user_id}/"):
        raise AnalyzeRefusal("The object in the asset bucket is not your asset.")
    return key


def _digest(seed: str, frames: int, transcribe: bool, model: str) -> str:
    return hashlib.sha256(f"{seed}|{frames}|{int(transcribe)}|{model}".encode()).hexdigest()[:32]


# ── sandbox sampling ─────────────────────────────────────────────────────────

def _headers_for(kind: str, ffmpeg_input: str) -> str:
    if kind != "url":
        return ""
    host = (urlsplit(ffmpeg_input).hostname or "").lower().rstrip(".")
    referer = "https://www.douyin.com/" if host == "douyinvod.com" or host.endswith(".douyinvod.com") else ""
    hdr = f"User-Agent: {_UA}\\r\\n" + (f"Referer: {referer}\\r\\n" if referer else "")
    return f"-headers {shlex.quote(hdr)} "


async def _sample(ctx: ToolContext, *, kind: str, ffmpeg_input: str, workdir: str, frames: int,
                  width: int, max_seconds: int, want_audio: bool,
                  frames_from_duration: Callable[[float], int] | None = None) -> dict[str, Any]:
    """ffprobe + ffmpeg in the sandbox. Returns duration and the produced file names.

    `frames_from_duration` lets a caller pick the frame count once the clip's
    length is known (the text check wants about one frame per second).
    """
    hdr = _headers_for(kind, ffmpeg_input)
    src = shlex.quote(ffmpeg_input)
    probe = await ctx.sandbox.execute(
        f"command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null || {{ echo NO_FFMPEG; exit 9; }}; "
        f"ffprobe -v error {hdr}-show_entries format=duration -of csv=p=0 {src}", timeout=60)
    if probe.exit_code == 9 or "NO_FFMPEG" in (probe.stdout or ""):
        raise AnalyzeRefusal("the sandbox has no ffmpeg/ffprobe; this desktop image cannot sample video")
    try:
        duration = float((probe.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise AnalyzeRefusal("could not read the video's duration: " + (probe.stderr or "").strip()[-200:])
    if duration <= 0:
        raise AnalyzeRefusal("the video reports zero duration")
    if duration > max_seconds:
        raise AnalyzeRefusal(f"video is {duration:.0f}s; the analysis limit is {max_seconds}s")
    if frames_from_duration is not None:
        frames = frames_from_duration(duration)
    fps = frames / max(duration, 1.0)
    cmd = (
        f"mkdir -p {shlex.quote(workdir)} && cd {shlex.quote(workdir)} && rm -f frame_*.jpg audio.mp3 && "
        f"ffmpeg -y -v error {hdr}-i {src} -vf fps={fps:.6f},scale={width}:-2 -frames:v {frames} -q:v 4 frame_%02d.jpg"
    )
    if want_audio:
        cmd += f" ; ffmpeg -y -v error {hdr}-i {src} -vn -ac 1 -ar 16000 -b:a 48k audio.mp3 || true"
    cmd += " ; ls -1"
    res = await ctx.sandbox.execute(cmd, timeout=300)
    names = [n.strip() for n in (res.stdout or "").splitlines() if n.strip()]
    produced = sorted(n for n in names if n.startswith("frame_") and n.endswith(".jpg"))
    return {"duration": duration, "frames": produced, "audio": "audio.mp3" in names,
            "fps": fps, "stderr": (res.stderr or "").strip()[-300:]}


def _screen_text_frames(duration: float) -> int:
    """About one frame per second, clamped: a 15 s Seedance shot gives 15 frames,
    a 30 s Wan shot the 16-frame ceiling (one every ~2 s; a burnt caption stays
    up longer than that), a 4 s shot still gets 6 frames."""
    return max(SCREEN_TEXT_MIN_FRAMES, min(SCREEN_TEXT_MAX_FRAMES, math.ceil(duration)))


async def _owned_frames(oss, key: str, seed: str, ctx, cfg, count: int | None):
    from video.tools.footage_analyze import snapshot_url
    from video.media_probe import ensure_meta

    meta = await ensure_meta(seed.removeprefix("asset:"), user_id=ctx.user_id)
    duration = (meta or {}).get("duration_sec")
    if not duration or duration > cfg.max_video_seconds:
        raise AnalyzeRefusal("Video duration is unavailable or exceeds the configured analysis limit.")
    count = count or _screen_text_frames(duration)
    interval = (duration - min(0.05, duration / 2)) / (count - 1)
    frames = [snapshot_url(oss, key, i * interval, width=cfg.frame_width, exact=True) for i in range(count)]
    return frames, duration, interval, bool(meta.get("has_audio"))


async def _content_digest(ctx: ToolContext, path: str) -> str | None:
    """md5 of a workspace file, so a retake written to the same path is never
    answered from the previous take's cached report."""
    import httpx

    try:
        res = await ctx.sandbox.execute(f"md5sum {shlex.quote(path)} | cut -d' ' -f1", timeout=120)
    except (TimeoutError, httpx.TransportError):
        return None
    value = (res.stdout or "").strip().splitlines()[-1:] or [""]
    return value[0] if _MD5.match(value[0]) else None


async def _stage(ctx: ToolContext, oss, *, workdir: str, job_id: str, frame_files: list[str], audio: bool) -> dict[str, Any]:
    """Push frames/audio to OSS under a per-job prefix; return presigned GET URLs."""
    from sandbox.assets import _use_internal_oss, ensure_cli

    await ensure_cli(ctx.sandbox, getattr(ctx.sandbox, "base_url", "") or ctx.session_id)
    internal = _use_internal_oss(oss)
    prefix = f"analysis/{ctx.user_id}/{job_id}"
    items = [(f, "image/jpeg") for f in frame_files] + ([("audio.mp3", "audio/mpeg")] if audio else [])
    script = []
    for name, mime in items:
        put = oss.presign_put(f"{prefix}/{name}", mime, expires_sec=900, internal=internal)
        script.append(
            f'PATH="$HOME/.local/bin:$PATH" obx-file put {shlex.quote(workdir + "/" + name)} {shlex.quote(put)} {mime} '
            f'>/dev/null 2>&1 && echo OK:{name} || echo FAIL:{name}'
        )
    res = await ctx.sandbox.execute(" ; ".join(script), timeout=240)
    ok = {line[3:] for line in (res.stdout or "").splitlines() if line.startswith("OK:")}
    frames = [oss.presign_get(f"{prefix}/{f}", expires_sec=3600) for f in frame_files if f in ok]
    audio_url = oss.presign_get(f"{prefix}/audio.mp3", expires_sec=3600) if audio and "audio.mp3" in ok else None
    return {"frames": frames, "audio_url": audio_url, "prefix": prefix, "uploaded": len(ok)}


# ── model + ASR ──────────────────────────────────────────────────────────────

def _vision_contract(purpose: str) -> dict[str, Any]:
    screen_text = purpose == "video_screen_text"
    return {
        "name": "report_screen_text" if screen_text else "report_video_analysis",
        "description": "Report only findings supported by the supplied video frames and transcript.",
        "parameters": (ScreenTextReport if screen_text else VideoAnalysis).model_json_schema(),
    }


def _vision_output(response: Any, name: str) -> str:
    from video.vision_contract import output
    try:
        return output(response, name)
    except ValueError as exc:
        raise AnalysisParseError(str(exc)) from exc

async def _transcribe(audio_url: str) -> dict[str, Any]:
    from video import transcription

    return await transcription.provider_transcribe(transcription.configured_transcription_target(), audio_url)


async def _complete(ctx: ToolContext, *, model: str, frames: list[str], duration: float, transcript: str,
                    timeout: int, prompt_text: str | None = None,
                    purpose: str = "video_analyze") -> tuple[str, dict[str, Any], Any]:
    """One vision call, metered like any other LLM call (kind video_analyze)."""
    import litellm

    from agent.model.llm import provider_kwargs
    from billing.meter import GPT
    from billing.pricing import normalize_usage
    from billing.service import UsageMeter

    text_part = prompt_text or PROMPT.format(n=len(frames), duration=round(duration, 1), transcript=transcript or "（无）")
    content: list[dict[str, Any]] = [{"type": "text", "text": text_part}]
    content += [{"type": "image_url", "image_url": {"url": u}} for u in frames]
    from question.runtime import assert_current
    # A revoked run starts no vision request and opens no billing meter.
    await assert_current("request")
    meter = await UsageMeter.start(model_id=model, session_id=ctx.session_id, user_id=ctx.user_id,
                                   message_id=ctx.message_id, kind="video_analyze")
    from trajectory.capture import set_call_state
    set_call_state(ctx, "billing_event_id", getattr(meter, "event_id", None))
    usage = None
    credits = None
    capture = None
    try:
        from trajectory.capture import RequestCapture, litellm_chunk_blocks
        from agent.timing import provider_wait
        from video.vision_contract import request_options
        contract = _vision_contract(purpose)
        content[0]["text"] += f"\n调用 {contract['name']} 提交结果；如果不能调用函数，只返回同一结构的 JSON。"
        payload = dict(model=model, messages=[{"role": "user", "content": content}],
                       temperature=0.2, max_tokens=6200, timeout=timeout,
                       tools=[{"type": "function", "function": contract}],
                       **request_options(model, contract["name"], provider_kwargs(model)))
        capture = await RequestCapture.start(ctx, purpose=purpose, model_id=model,
                                             payload=payload, capture_level="adapter_input")
        with provider_wait():
            async with asyncio.timeout(timeout):
                response = await litellm.acompletion(**payload)
        await capture.chunk(response, blocks=litellm_chunk_blocks(response))
        if getattr(response, "usage", None):
            usage = normalize_usage(response.usage)
            await capture.capture_usage(usage)
        text = _vision_output(response, contract["name"])
        await capture.finish("completed", reason="stop")
    except BaseException as exc:
        if capture is not None:
            await capture.finish("cancelled" if isinstance(exc, asyncio.CancelledError) else "failed", error=exc)
        raise
    finally:
        if meter:
            from trajectory.capture import capture_billing
            async def settle():
                charged = await meter.finish(usage)
                await capture_billing(capture.context if capture is not None else None,
                                      meter, usage, charged, purpose)
                return charged
            settlement = asyncio.create_task(settle())
            try:
                credits = await asyncio.shield(settlement)
            except asyncio.CancelledError:
                await settlement
                raise
    return text, usage or {}, None if getattr(meter, "meter", None) == GPT else credits if getattr(meter, "expose_credits", True) else None


# ── job plumbing ─────────────────────────────────────────────────────────────

async def _find_cached(ctx: ToolContext, key: str, kind: str = KIND):
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return (await db.execute(select(VideoJob).where(
            VideoJob.user_id == ctx.user_id, VideoJob.kind == kind, VideoJob.idempotency_key == key,
            VideoJob.status == "completed"))).scalar_one_or_none()


async def _retain_media(ctx: ToolContext, *, kind: str, seed: str, job, media_urls: list[str]):
    """Bind the staged frames/audio to the trajectory as derived inputs.

    Returns (media_ctx, asset_urls, retained_media): the context the vision
    call runs under, plus the two maps a later service_scope needs.
    """
    import copy

    from trajectory.capture import register_owned_media_inputs, retain_derived_media_inputs, service_scope
    from trajectory import enabled

    media_ctx = copy.copy(ctx)
    retained_media, asset_urls = {}, {}
    if not enabled(ctx.user_id):
        return media_ctx, asset_urls, retained_media
    source_id = seed.removeprefix("asset:") if kind == "asset" else None
    if source_id is None and _owned_bucket_key(seed, ctx) is not None:
        source_id = (await register_owned_media_inputs(ctx, [seed])).get(seed)
    if source_id:
        retained_media = await retain_derived_media_inputs(ctx, media_urls, source_id)
        from trajectory.capture import set_call_state
        set_call_state(media_ctx, "media_urls", retained_media)
    else:
        asset_urls = await register_owned_media_inputs(ctx, media_urls)
        # Reuse the same retained map for the subsequent vision input.
        async with service_scope(ctx, job=job, asset_urls=asset_urls) as retained_ctx:
            from trajectory.capture import call_state, set_call_state
            set_call_state(media_ctx, "media_urls", dict(call_state(retained_ctx, "media_urls")))
    return media_ctx, asset_urls, retained_media


async def _analysis_credits(job, ctx: ToolContext) -> str | None:
    from billing.denomination import ONE, read_ratio, tool_credit_ratio
    from billing.partner import context_for_session

    result = job.result_data or {}
    credits = result.get("credits")
    if credits is None or await tool_credit_ratio(ctx.session_id) == ONE:
        return credits
    basis = result.get("credits_per_cny")
    if basis is None and not await context_for_session(job.session_id):
        # Older descendant results without a denomination can only recover
        # the separately identified transcription charge.
        from sqlalchemy import select

        from db.base import get_db_session
        from db.models.billing import UsageEvent

        async with get_db_session() as db:
            row = (await db.execute(select(UsageEvent.credits, UsageEvent.credits_per_cny).where(
                UsageEvent.idempotency_key == f"transcribe:{job.id}",
            ))).one_or_none()
        return _fmt(row.credits / row.credits_per_cny) if row and row.credits is not None else None
    if basis is None:
        # Before the result carried a denomination, the underlying usage rows
        # were the only place that distinguished 1:1 from 300:1.
        from sqlalchemy import or_, select

        from db.base import get_db_session
        from db.models.billing import UsageEvent

        if not job.completed_at:
            return None
        kind = "video_screen_text" if job.kind == SCREEN_TEXT_KIND else "video_analyze"
        async with get_db_session() as db:
            ratios = (await db.scalars(select(UsageEvent.credits_per_cny).where(
                UsageEvent.session_id == job.session_id, UsageEvent.credits.is_not(None),
                or_(UsageEvent.idempotency_key == f"transcribe:{job.id}",
                    (UsageEvent.kind == kind) & (UsageEvent.created_at >= job.created_at.replace(tzinfo=None))
                    & (UsageEvent.created_at <= job.completed_at.replace(tzinfo=None))),
            ).distinct())).all()
        if len(ratios) != 1:
            return None
        basis = ratios[0]
    return _fmt(Decimal(credits) / read_ratio(basis))


def _lines(job, analysis: dict[str, Any] | None, *, cached: bool, credits: str | None) -> list[str]:
    lines = [f"job_id={job.id}", f"status={job.status}"]
    result = job.result_data or {}
    if cached:
        lines.append("cached=true")
    for k in ("frames_used", "duration_sec", "transcript_chars"):
        if result.get(k) is not None:
            lines.append(f"{k}={result[k]}")
    if credits is not None:
        lines.append(f"credits={credits}")
    if job.error:
        lines.append(f"error={job.error}")
    if analysis:
        lines.append("analysis=" + json.dumps(analysis, ensure_ascii=False))
    return lines


def _fmt(value) -> str | None:
    if value is None:
        return None

    return format(Decimal(value).normalize(), "f")


# ── execute ──────────────────────────────────────────────────────────────────

async def _admit_analysis(ctx: ToolContext):
    if autopilot_ledger.get(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id):
        from billing.partner import spends_partner_credits
        from db.base import get_db_session
        from db.models.session import Session

        async with get_db_session() as db:
            session = await db.get(Session, ctx.session_id)
            partner = await spends_partner_credits(db, session)
        autopilot_ledger.require_running(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id)
        if partner:
            # Retain the partner vision estimate independently of transcription.
            autopilot_ledger.guard_paid_step(ctx.session_id, kind="analysis", credits=Decimal("0.10") * video_ratio())
    return await admit_gpt_operation(ctx.session_id, ctx.user_id)


def vision_unavailable(model: str):
    """The result a tool that reads pictures returns when ``model`` takes no image input, else None."""
    from agent.vision import supports_vision

    if supports_vision(model):
        return None
    return ToolResult(title="Vision unavailable",
                      output="当前聊天模型不支持读图，请切换支持图片输入的聊天模型后再试。",
                      metadata={"status": "failed", "error": "CHAT_MODEL_VISION_REQUIRED"})


async def execute(args: VideoAnalyzeArgs, ctx: ToolContext) -> ToolResult:
    from core.config import get_config
    from question.runtime import RunRevoked

    if args.action != "status":
        try:
            autopilot_ledger.require_running(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id)
        except autopilot_ledger.BudgetStop as exc:
            return ToolResult(title="Analysis refused", output=str(exc),
                              metadata={"status": "failed", "budget_stop": True})
    cfg = get_config().video_analysis
    retry_job = None
    model = None
    if args.action in {"status", "retry"}:
        job = await video_jobs.owned_job(args.job_id or "", ctx, KIND) or await video_jobs.owned_job(args.job_id or "", ctx, SCREEN_TEXT_KIND)
        if not job:
            return ToolResult(title="Analysis job not found", output="No owned analysis job has that job_id.")
        if args.action == "retry" and job.session_id != ctx.session_id:
            return ToolResult(title="Analysis retry unavailable", output="This analysis belongs to another conversation.")
        if args.action == "retry" and job.status == "dispatching":
            return ToolResult(title="Analysis pending", output="The original analysis is in progress.",
                              metadata={"job_id": job.id, "status": "in_progress", "model": job.model})
        if args.action == "retry" and job.status == "failed":
            saved = job.request_data or {}
            if (saved.get("source_kind") != "asset"
                    or not job.model or not (saved.get("source") or "").startswith("asset:")):
                return ToolResult(title="Analysis retry unavailable", output="Only a failed analysis of an owned video in this conversation can be retried.")
            if (job.result_data or {}).get("analysis_retryable") is not True:
                return ToolResult(title="Analysis retry unavailable", output="This failure is not retryable.")
            retry_job = job
            count = saved.get("frames")
            args = VideoAnalyzeArgs(action="screen_text" if job.kind == SCREEN_TEXT_KIND else "analyze",
                                   source=saved["source"], frames=count if isinstance(count, int) else None,
                                   transcribe=saved.get("transcribe"))
            model = job.model
        else:
            report = job.result_data or {}
            metadata = {"job_id": job.id, "status": job.status, "model": job.model}
            if job.status == "failed" and job.session_id == ctx.session_id and report.get("analysis_retryable") is True:
                metadata["retryable"] = True
            credits = await _analysis_credits(job, ctx)
            if job.kind == SCREEN_TEXT_KIND:
                return ToolResult(title="Screen text check",
                                  output="\n".join(_screen_text_lines(job, cached=False, credits=credits)),
                                  metadata={**metadata, "screen_text": report.get("screen_text")})
            analysis = report.get("analysis")
            return ToolResult(title="Video analysis", output="\n".join(_lines(job, analysis, cached=False, credits=credits)),
                              metadata={**metadata, "analysis": analysis})

    model = model or selected_model(ctx.model_id)
    if (refusal := vision_unavailable(model)) is not None:
        return refusal
    if args.action == "screen_text":
        return await _execute_screen_text(args, ctx, cfg, model=model, retry_job=retry_job)
    cloud_asset = retry_job is not None or not _needs_sandbox(args.model_dump())
    if not cloud_asset and not ctx.sandbox:
        return ToolResult(title="No sandbox", output="Sampling frames needs the person's cloud desktop (ffmpeg runs there).")
    frames_n = args.frames or cfg.frames
    want_audio = cfg.transcribe if args.transcribe is None else args.transcribe
    try:
        from core.oss import OssNotConfigured, get_oss

        try:
            oss = get_oss()
        except OssNotConfigured as exc:
            raise AnalyzeRefusal(f"video_analyze needs the OSS asset bucket: {exc}") from exc
        kind, ffmpeg_input, seed = await _resolve_source(args.source or "", ctx, cloud_asset=cloud_asset)
    except RunRevoked:
        raise
    except Exception as exc:
        return ToolResult(title="Analysis refused", output=_public(exc))

    key = f"analyze:{_digest(seed, frames_n, want_audio, model)}"
    if retry_job is not None:
        key = retry_job.idempotency_key
    elif not args.force:
        cached = await _find_cached(ctx, key)
        if cached:
            credits = await _analysis_credits(cached, ctx)
            return ToolResult(title="Video analysis (cached)",
                              output="\n".join(_lines(cached, (cached.result_data or {}).get("analysis"), cached=True, credits=credits)),
                              metadata={"job_id": cached.id, "status": "completed", "cached": True,
                                        "analysis": (cached.result_data or {}).get("analysis")})
    else:
        key = f"{key}:part:{ctx.part_id or uuid4().hex}"

    job, _asset, created = await video_jobs.create_pending_job(
        ctx=ctx, kind=KIND, idempotency_key=key, model=model, prompt=None,
        request_data={"source_kind": kind, "source": seed, "frames": frames_n, "transcribe": want_audio},
        filename=None, request_hash=video_jobs.content_hash({"seed": seed, "frames": frames_n, "t": want_audio, "m": model}),
        reserve_output=False,
    )
    if not created and job.status == "completed":
        credits = await _analysis_credits(job, ctx)
        return ToolResult(title="Video analysis (cached)",
                          output="\n".join(_lines(job, (job.result_data or {}).get("analysis"), cached=True, credits=credits)),
                          metadata={"job_id": job.id, "status": "completed", "cached": True,
                                    "analysis": (job.result_data or {}).get("analysis")})
    if not created and not await video_jobs.claim_failed_analysis(retry_job or job):
        return ToolResult(title="Video analysis pending", output="An analysis of this video is already in progress.",
                          metadata={"job_id": job.id, "status": "in_progress", "model": model})

    saved_speech = (job.result_data or {}).get("transcription")
    workdir = None
    quota_token = None
    transcript = {"text": saved_speech["text"]} if saved_speech else {}
    stt_credits = Decimal(saved_speech["credits"]) if saved_speech and saved_speech.get("credits") else None
    try:
        quota_token = await _admit_analysis(ctx)
        if cloud_asset:
            frames, duration, _, has_audio = await _owned_frames(oss, ffmpeg_input, seed, ctx, cfg, frames_n)
            audio_url = (oss.presign_get(ffmpeg_input, expires_sec=get_config().video_generation.provider_input_url_ttl_seconds)
                         if want_audio and has_audio else None)
            staged = {"frames": frames, "audio_url": audio_url, "prefix": None}
        else:
            from sandbox.managed_cache import task_directory
            workdir = await task_directory(ctx, "analyze", job.id, legacy=f"/tmp/obx-analyze/{job.id}")
            await ctx.update_output("Sampling frames in the sandbox…")
            sampled = await _sample(ctx, kind=kind, ffmpeg_input=ffmpeg_input, workdir=workdir, frames=frames_n,
                                    width=cfg.frame_width, max_seconds=cfg.max_video_seconds, want_audio=want_audio)
            if len(sampled["frames"]) < cfg.min_frames:
                raise AnalyzeRefusal(
                    f"only {len(sampled['frames'])} frame(s) could be sampled (need ≥{cfg.min_frames}); "
                    f"the analysis was NOT run without pictures. ffmpeg: {sampled['stderr'] or 'no detail'}"
                )
            duration = sampled["duration"]
            await ctx.update_output("Staging frames for the model…")
            staged = await _stage(ctx, oss, workdir=workdir, job_id=job.id, frame_files=sampled["frames"], audio=sampled["audio"])
        if len(staged["frames"]) < cfg.min_frames:
            raise AnalyzeRefusal(f"only {len(staged['frames'])} frame(s) reached OSS (need ≥{cfg.min_frames}); analysis not run")

        from trajectory.capture import service_scope
        media_urls = list(staged["frames"]) + ([staged["audio_url"]] if staged["audio_url"] else [])
        media_ctx, asset_urls, retained_media = await _retain_media(ctx, kind=kind, seed=seed, job=job, media_urls=media_urls)

        if staged["audio_url"] and not saved_speech:
            if autopilot_ledger.get(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id):
                from billing.media import quote_transcription

                price = quote_transcription(get_config().video_transcription.model, duration)
                autopilot_ledger.guard_paid_step(ctx.session_id, kind="transcription", credits=price.credits or 0)
            await ctx.update_output("Transcribing…")
            try:
                async with service_scope(media_ctx, job=job, asset_urls=asset_urls, retained_media=retained_media):
                    transcript = await _transcribe(staged["audio_url"])
            except RunRevoked:
                raise
            except Exception as exc:  # a failed transcript is reported, not fatal: the frames still tell the story
                log.info(f"analysis {job.id}: transcription failed: {type(exc).__name__}")
                transcript = {"error": generation.public_error(exc)}
            else:
                saved_speech = {"text": transcript.get("text") or "", "model": transcript.get("model") or "fun-asr",
                                "duration_sec": (float(transcript["duration_ms"]) / 1000 if transcript.get("duration_ms") else duration)}
                await video_jobs.update_job(job.id, expected_statuses={"dispatching"},
                                            result_data={"transcription": saved_speech})
        if saved_speech and "credits" not in saved_speech:
            # Settlement deduplicates on job ID. If interrupted here, the
            # saved provider response is sufficient to finish without new ASR.
            from billing.media import settle_transcription
            stt_credits = await settle_transcription(job, workspace_id=ctx.workspace_id,
                model_id=saved_speech["model"], duration_sec=saved_speech["duration_sec"])
            saved_speech = {**saved_speech, "credits": _fmt(stt_credits)}

        autopilot_ledger.require_running(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id)
        await ctx.update_output("Reading the frames…")
        text, usage, llm_credits = await _complete(media_ctx, model=model, frames=staged["frames"], duration=duration,
                                                   transcript=str(transcript.get("text") or ""), timeout=cfg.timeout_seconds)
        analysis = parse_analysis(text).model_dump()
        total = (stt_credits or 0) + (llm_credits or 0)
        result = {
            "analysis": analysis, "frames_used": len(staged["frames"]), "duration_sec": round(duration, 2),
            "transcript_chars": len(str(transcript.get("text") or "")), "transcript": transcript.get("text"),
            "transcript_error": transcript.get("error"), "usage": usage, "credits": _fmt(total) if total else None,
            "credits_per_cny": str(video_ratio()),
            "oss_prefix": staged["prefix"],
        }
        # A retried key reuses the failed row: clear its old error so the
        # completed output never carries a stale "error=" line.
        await video_jobs.update_job(job.id, status="completed", error=None, result_data=result,
                             completed_at=datetime.now(timezone.utc), attempt=1)
    except (RunRevoked, asyncio.CancelledError):
        await _interrupt_analysis(job, saved_speech)
        raise
    except AnalysisParseError as exc:
        await video_jobs.update_job(job.id, status="failed", error=f"analysis unparseable: {exc}",
                                    result_data={"transcription": saved_speech} if saved_speech else {},
                                    completed_at=datetime.now(timezone.utc))
        return ToolResult(title="Analysis failed", output=str(exc), metadata={"job_id": job.id, "status": "failed"})
    except Exception as exc:
        return await _analysis_failure(job, exc, "Analysis failed", saved_speech=saved_speech)
    finally:
        if quota_token is not None:
            admitted_scope.reset(quota_token)
        if workdir:
            try:
                await ctx.sandbox.execute(f"rm -rf {shlex.quote(workdir)}", timeout=30)
            except Exception:
                pass

    job = await video_jobs.owned_job(job.id, ctx, KIND)
    credits = await _analysis_credits(job, ctx)
    return ToolResult(title=f"Video analysis · {analysis.get('form') or '—'}",
                      output="\n".join(_lines(job, analysis, cached=False, credits=credits)),
                      metadata={"job_id": job.id, "status": job.status, "model": model, "analysis": analysis, "credits": credits})


# ── screen_text ──────────────────────────────────────────────────────────────

def _screen_text_lines(job, *, cached: bool, credits: str | None) -> list[str]:
    lines = [f"job_id={job.id}", f"status={job.status}"]
    result = job.result_data or {}
    if cached:
        lines.append("cached=true")
    for k in ("frames_used", "duration_sec", "interval_sec"):
        if result.get(k) is not None:
            lines.append(f"{k}={result[k]}")
    if credits is not None:
        lines.append(f"credits={credits}")
    if job.error:
        lines.append(f"error={job.error}")
    report = result.get("screen_text")
    if report is not None:
        lines.append(f"has_text={'true' if report.get('has_text') else 'false'}")
        lines.append("screen_text=" + json.dumps(report, ensure_ascii=False))
    return lines


async def _screen_text_result(job, ctx: ToolContext, *, cached: bool) -> ToolResult:
    report = (job.result_data or {}).get("screen_text") or {}
    verdict = "有文字" if report.get("has_text") else "无文字"
    credits = await _analysis_credits(job, ctx)
    return ToolResult(title=f"Screen text check · {verdict}" + (" (cached)" if cached else ""),
                      output="\n".join(_screen_text_lines(job, cached=cached, credits=credits)),
                      metadata={"job_id": job.id, "status": job.status, "model": job.model, "cached": cached or None,
                                "screen_text": report or None, "credits": credits})


async def _execute_screen_text(args: VideoAnalyzeArgs, ctx: ToolContext, cfg, *, model: str, retry_job=None) -> ToolResult:
    """Frames only, one question: does any text appear in the picture?

    Same sampling/staging/metering as `analyze`, but no transcript, about one
    frame per second, a prompt that asks for nothing except text, and a cache
    key that includes the file's md5 — the skill writes retakes to the same
    path, and a cached verdict for the previous take would be exactly the kind
    of unobserved pass this action exists to prevent.
    """

    from question.runtime import RunRevoked

    try:
        from core.oss import OssNotConfigured, get_oss

        try:
            oss = get_oss()
        except OssNotConfigured as exc:
            raise AnalyzeRefusal(f"video_analyze needs the OSS asset bucket: {exc}") from exc
        cloud_asset = not _needs_sandbox({"action": args.action, "source": args.source})
        if not cloud_asset and not ctx.sandbox:
            raise AnalyzeRefusal("A workspace path or external media URL needs the cloud desktop; an owned video asset can be sampled directly.")
        kind, ffmpeg_input, seed = await _resolve_source(args.source or "", ctx, cloud_asset=cloud_asset)
    except RunRevoked:
        raise
    except Exception as exc:
        return ToolResult(title="Screen text check refused", output=_public(exc))

    frames_hint = args.frames or 0
    key = f"screen_text:{_digest(seed, frames_hint, False, model)}"
    if retry_job is not None:
        key = retry_job.idempotency_key
    elif not args.force:
        cached = await _find_cached(ctx, key, SCREEN_TEXT_KIND)
        if cached:
            return await _screen_text_result(cached, ctx, cached=True)
    else:
        key = f"{key}:part:{ctx.part_id or uuid4().hex}"

    job, _asset, created = await video_jobs.create_pending_job(
        ctx=ctx, kind=SCREEN_TEXT_KIND, idempotency_key=key, model=model, prompt=None,
        request_data={"source_kind": kind, "source": seed, "frames": frames_hint or "~1fps", "transcribe": False},
        filename=None, request_hash=video_jobs.content_hash({"seed": seed, "frames": frames_hint, "m": model, "mode": "screen_text"}),
        reserve_output=False,
    )
    if not created and job.status == "completed":
        return await _screen_text_result(job, ctx, cached=True)
    if not created and not await video_jobs.claim_failed_analysis(retry_job or job):
        return ToolResult(title="Screen text check pending", output="A check of this video is already in progress.",
                          metadata={"job_id": job.id, "status": "in_progress", "model": model})

    workdir = None
    quota_token = None
    try:
        quota_token = await _admit_analysis(ctx)
        floor = min(cfg.min_frames, SCREEN_TEXT_MIN_FRAMES)
        prefix = None
        if cloud_asset:
            frames, duration, interval, _ = await _owned_frames(oss, ffmpeg_input, seed, ctx, cfg, args.frames)
        else:
            from sandbox.managed_cache import task_directory
            workdir = await task_directory(ctx, "analyze", job.id, legacy=f"/tmp/obx-analyze/{job.id}")
            await ctx.update_output("Sampling frames in the sandbox…")
            sampled = await _sample(
                ctx, kind=kind, ffmpeg_input=ffmpeg_input, workdir=workdir, frames=frames_hint or SCREEN_TEXT_MIN_FRAMES,
                width=cfg.frame_width, max_seconds=cfg.max_video_seconds, want_audio=False,
                frames_from_duration=None if frames_hint else _screen_text_frames,
            )
            if len(sampled["frames"]) < floor:
                raise AnalyzeRefusal(f"only {len(sampled['frames'])} frame(s) could be sampled (need ≥{floor}); the picture was NOT checked")
            await ctx.update_output("Staging frames for the model…")
            staged = await _stage(ctx, oss, workdir=workdir, job_id=job.id, frame_files=sampled["frames"], audio=False)
            frames, prefix = staged["frames"], staged["prefix"]
            duration = sampled["duration"]
            interval = 1.0 / sampled["fps"] if sampled["fps"] else 0.0
        if len(frames) < floor:
            raise AnalyzeRefusal(f"only {len(frames)} frame(s) reached OSS (need ≥{floor}); the picture was NOT checked")
        interval = round(interval, 2)
        media_ctx, _asset_urls, _retained = await _retain_media(ctx, kind=kind, seed=seed, job=job, media_urls=frames)
        prompt_text = SCREEN_TEXT_PROMPT.format(n=len(frames), interval=interval, duration=round(duration, 1))
        autopilot_ledger.require_running(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id)
        await ctx.update_output("Reading the frames for text…")
        text, usage, credits = await _complete(media_ctx, model=model, frames=frames, duration=duration,
                                               transcript="", timeout=cfg.timeout_seconds, prompt_text=prompt_text,
                                               purpose="video_screen_text")
        report = parse_screen_text(text, frame_count=len(frames), interval_sec=interval).model_dump()
        result = {
            "screen_text": report, "frames_used": len(frames), "duration_sec": round(duration, 2),
            "interval_sec": interval, "usage": usage, "credits": _fmt(credits) if credits else None,
            "credits_per_cny": str(video_ratio()),
            "oss_prefix": prefix,
        }
        await video_jobs.update_job(job.id, status="completed", error=None, result_data=result,
                             completed_at=datetime.now(timezone.utc), attempt=1)
    except (RunRevoked, asyncio.CancelledError):
        await _interrupt_analysis(job)
        raise
    except AnalysisParseError as exc:
        await video_jobs.update_job(job.id, status="failed", error=f"screen text unparseable: {exc}", result_data={}, completed_at=datetime.now(timezone.utc))
        return ToolResult(title="Screen text check failed", output=str(exc), metadata={"job_id": job.id, "status": "failed"})
    except Exception as exc:
        return await _analysis_failure(job, exc, "Screen text check failed")
    finally:
        if quota_token is not None:
            admitted_scope.reset(quota_token)
        try:
            if workdir:
                await ctx.sandbox.execute(f"rm -rf {shlex.quote(workdir)}", timeout=30)
        except Exception:
            pass

    job = await video_jobs.owned_job(job.id, ctx, SCREEN_TEXT_KIND)
    return await _screen_text_result(job, ctx, cached=False)


async def _interrupt_analysis(job, saved_speech=None):
    result = {"analysis_retryable": (job.request_data or {}).get("source_kind") == "asset"}
    if saved_speech:
        result["transcription"] = saved_speech
    await video_jobs.update_job(job.id, expected_statuses={"dispatching"}, status="failed",
                                error="Analysis interrupted.", result_data=result, completed_at=datetime.now(timezone.utc))


async def _analysis_failure(job, exc, title, *, saved_speech=None) -> ToolResult:
    import httpx
    from openai import APIConnectionError

    detail = _public(exc)
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
    transient = isinstance(exc, (TimeoutError, APIConnectionError, httpx.TimeoutException, httpx.NetworkError,
                                 httpx.RemoteProtocolError)) or status in {408, 429, 500, 502, 503, 504, 524, 529}
    can_retry = transient and (job.request_data or {}).get("source_kind") == "asset"
    result_data = {"analysis_retryable": can_retry}
    if saved_speech:
        result_data["transcription"] = saved_speech
    await video_jobs.update_job(job.id, status="failed", error=detail, result_data=result_data,
                                completed_at=datetime.now(timezone.utc))
    if transient:
        detail = "画面分析服务暂未返回结果，已完成的视频素材会保留。"
    if can_retry:
        detail += f' 用户确认重试后，只调用 video_analyze(action="retry", job_id="{job.id}")，沿用原分析模型。'
    from billing.gpt_quota import GPTQuotaExceeded
    quota = {"code": exc.code, "reset_at": exc.reset_at} if isinstance(exc, GPTQuotaExceeded) else {}
    if isinstance(exc, autopilot_ledger.BudgetStop):
        quota["budget_stop"] = True
    return ToolResult(title=title, output=detail,
                      metadata={"job_id": job.id, "status": "failed", "model": job.model, "retryable": can_retry, **quota})


def _public(exc: Exception) -> str:
    from billing.service import BillingError
    from video.providers.generation import public_error as _public_error

    if isinstance(exc, BillingError):
        return f"{exc.code}: {exc}"
    return _public_error(exc)


VIDEO_ANALYZE_DESCRIPTION = """\
Break a video down into a structured analysis you can create from: form \
(口播 / 画面+旁白 / 展示 / 剧情 / 混剪 / 字幕型), topic, audience, hook, timed \
structure, visual style, full script (from speech + on-screen text), topics, \
and concrete recreate_elements (presenter, scene, pace, caption style, music). \
Pass `source` as an owned asset_id, a workspace path, or a direct media URL. \
Frames are sampled with ffmpeg in the sandbox and shown to a vision model \
together with the transcript; the result is cached per source. Fewer than the \
configured minimum of frames is an error — the tool never analyses from text \
alone. Transcription uses video credits. Vision uses GPT quota for consumers \
and video credits for /v1 scheduled or active marketing-autopilot runs. The \
autopilot reserves these video charges and refuses new analysis once stopped.

`action="screen_text"` answers one question about a clip: does any text \
appear in the picture (captions, titles, watermarks, logos, text on objects)? \
It samples about one frame per second (6–16 frames), skips transcription, and \
returns has_text= plus every text seen with the seconds it appears at, \
copied verbatim including misspellings. Owned workspace assets are sampled \
directly from storage. Use it to resolve uncertain picture text, including accidental \
subtitles, when the existing visual review is insufficient. A \
retake written to the same workspace path is checked afresh (cache key \
includes the file's md5). Cost: one vision call. \
Use retry(job_id) after the user retries a failed analysis of an owned asset. \
It reuses the saved chat model and never submits video generation."""

video_analyze_tool = define_tool(
    "video_analyze",
    description=VIDEO_ANALYZE_DESCRIPTION,
    parameters=VideoAnalyzeArgs,
    execute=execute,
    sandbox_required=_needs_sandbox,
    parallel_safe=True,
)
