"""Video generation and speech-to-text: the platform video primitives.

Each works on its own — a prompt and an idempotency key is the whole contract
for a video, an owned audio asset is the whole contract for a transcript.
What stays on the backend is what only the backend can hold: provider
credentials, ownership, per-request capability limits, and the guards that
keep one paid generation from being paid for twice. Everything about *making
a good video* — how to write the lines, how to keep a presenter consistent,
how to cut and caption the result — is skill knowledge, and editing is the
agent running ffmpeg in the sandbox. Skills describe workflow; they never
change which tools exist.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import select, update

from agent.run_fence import LeaseLostError
from assets.exposure import transient_output
from question.question import QuestionSuspended
from agent.run_fence import RunRevoked
from core.log import create_logger
from tool.framework.tool import ToolContext, ToolResult, define_tool
from video import jobs as video_jobs, ready as video_ready, transcription, transfer
from video.catalog import product_presets, quality_models
from video.providers import ark, generation
from video.tools.receipts import (
    job_lines as _job_lines, reuse_origin_lines as _reuse_origin_lines, tool_job_lines as _tool_job_lines,
)

# Older hosts import these operation helpers from the tool module.
from video.jobs import (
    daily_submit_count as _daily_submit_count,
    remaining_daily_submits,
    attach_completed as _attach_completed,
    close_refused_submit as _close_refused_submit,
    copy_provider_video_to_oss as _copy_provider_video_to_oss,
    create_pending_job as _create_pending_job,
    existing_job_for_key as _existing_job_for_key,
    finalize_segment as _finalize_segment,
    find_owned_asset as _find_owned_asset,
    job_asset as _job_asset,
    job_snapshot_version as _job_snapshot_version,
    mark_asset as _mark_asset,
    materialize_asset as _materialize_asset,
    owned_job as _owned_job,
    owned_job_any_kind as _owned_job_any_kind,
    _safe_audio_filename,
    _safe_filename,
    stop_exhausted_transfer as _stop_exhausted_transfer,
    try_materialize as _try_materialize,
    update_job as _update_job,
    content_hash,
    idempotency_conflict_error,
)
from video.providers.ark import auth_header as _auth_header, bossip_video_payload as _bossip_video_payload
from video.providers.generation import (
    configured_target as _configured_target,
    is_transport_failure as _is_transport_failure,
    job_provider_status as _job_provider_status,
    provider_cancel as _provider_cancel,
    provider_failure as _provider_failure,
    provider_state as _provider_state,
    provider_status as _provider_status,
    provider_video_url as _provider_video_url,
    public_error as _public_error,
)
from video.transcription import (
    normalize_spoken_text,
    VideoTranscriptionTarget,
    configured_transcription_target as _configured_transcription_target,
    provider_transcribe as _provider_transcribe,
)

log = create_logger("tool.video_production")

_SEGMENT_TERMINAL = {"completed", "failed", "cancelled"}
#: Everything that is not terminal for a paid generation. A duplicate submit
#: must be refused across this whole window, the OSS transfer included.
_IN_FLIGHT_STATUSES = {
    "submitting",
    "queued",
    "in_progress",
    "generating",
    "finalizing",
    "transfer_failed",
}
_VIDEO_MIMES = {"video/mp4", "video/quicktime", "video/webm", "video/x-m4v"}
_IMAGE_PREFIX = "image/"
_RATIOS = {"16:9", "9:16", "3:4", "1:1", "4:3", "21:9", "adaptive"}
_RESOLUTIONS = {"480p", "720p", "1080p"}
_SEGMENT_FINALIZATION_TASKS: dict[str, asyncio.Task[Any]] = {}
_SEGMENT_FINALIZATION_STALE_SECONDS = 300
#: Roles the backend can infer from a mime type. Anything else must be said
#: explicitly, because guessing "this image is the last frame" would silently
#: change what the caller paid for.
_DEFAULT_ROLE_BY_KIND = {"image": "reference_image", "video": "reference_video"}


async def _provider_submit(target, payload):
    """Compatibility entry point for the legacy Ark submit operation."""
    return await ark.submit(target, ark.submit_path(target), payload)


def _asset_kind(mime: str) -> str:
    if mime.startswith(_IMAGE_PREFIX):
        return "image"
    if mime in _VIDEO_MIMES:
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    return "other"

#: How many bounded waits one run may spend on a single generation before it
#: hands the job to the next turn. Each wait is capped at 25s, so this is the
#: in-turn budget in 25-second units.
#:
#: Measured over 39 paid generations on 2026-09-01: median 197s, p90 301s. At
#: 8 (200s) the budget landed exactly on the median — 46% of jobs paused and
#: needed the person to say "continue", for work that was already nearly done.
#: 13 covers p90, so the common case finishes inside the turn and the pause
#: goes back to meaning what it should: this one is genuinely slow.
_MAX_INLINE_GENERATION_WAITS = 13
_LIST_LIMIT, _LIST_PROMPT_CHARS = 24, 280
_DEFERRED_PROVIDER_RECHECK_SECONDS = 60


#: Reference roles a generation request can carry. ``first_frame`` /
#: ``last_frame`` pin the ends of a shot (the honest way to keep one look
#: across separately generated clips); ``reference_audio`` drives the
#: performance from a track. Availability is per model — see action="models".
VideoRefRole = Literal[
    "reference_image",
    "reference_video",
    "reference_audio",
    "first_frame",
    "last_frame",
]


class VideoInputRef(BaseModel):
    # One input asset, optionally with the role it plays in the shot. A comment,
    # not a docstring: the schema would repeat input_assets' description.

    asset_id: str = Field(max_length=512, description="Exact owned ID or unique conversation filename; verify suggested matches.")
    role: VideoRefRole | None = Field(default=None, description=(
        "Follow intent: first/last frames pin endpoints; references supply subject or style. "
        "Always specify frame roles for RunningHub Turbo."
    ))


class VideoGenerateArgs(BaseModel):
    action: Literal["models", "prepare_template", "validate", "submit", "retry_rejected", "status", "await_ready", "wait", "cancel", "fetch", "attach"]
    template_id: str | None = Field(default=None, min_length=1, max_length=64)
    job_id: str | None = Field(default=None, max_length=96)
    job_ids: list[Annotated[str, StringConstraints(min_length=1, max_length=96)]] = Field(
        default_factory=list, max_length=200, description=(
            "await_ready: omit to wait for this run’s entire batch."))
    # Fixed-template slots: the fixed-template-video skill states when to use
    # these, so the always-sent schema carries no description for them.
    template_slot: str | None = Field(default=None, max_length=16)
    template_retry: bool | None = None
    idempotency_key: str | None = Field(default=None, min_length=3, max_length=180, description=(
        "Reuse on retry; change only for a requested fresh take."
    ))
    model_scope: Literal["selected", "available"] = Field(default="available", description="models only: selected narrows to this conversation.")
    # ── describe the shot directly ──
    #: Describe the shot. Supplying it means an open generation.
    prompt: str | None = Field(default=None, min_length=1, max_length=32_000)
    #: An id from action="models". Omitted uses the person's chosen model.
    model: str | None = Field(
        default=None,
        max_length=160,
        description=(
            "Defaults to the selected model. Request a switch only at the user’s direction."
        ),
    )
    resolution: Literal["480p", "512p", "544p", "720p", "768p", "1080p", "2k"] | None = Field(
        default=None,
        description=(
            "Use the selected resolution supported by models."
        ),
    )
    ratio: str | None = Field(default=None, max_length=16, description=(
        "RunningHub Turbo: adaptive with images, explicit ratio otherwise."
    ))
    #: Seconds, or -1 to let the model choose.
    duration: int | None = Field(default=None, ge=-1, le=300)
    generate_audio: bool | None = None
    h3_profile: Literal["standard", "poster"] | None = Field(default=None, description=(
        "Direct H3: poster animates approved lettering artwork; omit for ordinary shots."
    ))
    poster_motion_region: list[float] | None = Field(default=None, min_length=4, max_length=4, description=(
        "Direct H3 poster, identical endpoints: normalized [left, top, width, height] to animate; keep text outside."
    ))
    #: The words heard in this shot. Without them a model that generates audio
    #: improvises: wrong words, a closed mouth, lips no dub can match.
    spoken_line: str | None = Field(default=None, max_length=600, description=(
        "Verbatim dialogue for a speaking shot. On MiniMax H3 use native <d> tags in prompt; keep directions outside. Avoid @."
    ))
    no_speech: bool = Field(default=False, description=(
        "True for a silent or ambience-only shot."
    ))
    watermark: bool | None = None
    #: Reuse one seed to hold a look steady across separate shots. 0 means
    #: "none": models that fill every schema field send 0 for an untouched
    #: optional int, and refusing that would make every seedless model
    #: unusable from those callers.
    seed: int | None = Field(default=None, ge=0, le=2**31 - 1)
    #: Which shot this is, 1-based. Concurrent shots finish out of order, so
    #: attach order is completion order; without this the chat labels whichever
    #: finished second "第 2 段" no matter which shot it actually is.
    shot: int | None = Field(default=None, ge=1, le=200)
    final_clip: bool = Field(default=False, description="Submit: true for a finished single clip. Omit for editing, overlay or assembly.")
    input_assets: list[VideoInputRef] = Field(default_factory=list, max_length=8, description=(
        "Owned references and frames; models lists supported combinations."
    ))
    allow_duplicate: bool = Field(default=False, description=(
        "Allow a requested new take before identical work finishes. Requires a new key."
    ))
    #: For action="fetch": the owned asset to deliver to the workspace.
    #: For action="attach": the owned asset to show again on this reply.
    asset_id: str | None = Field(default=None, max_length=512)
    wait_seconds: video_ready.WaitLimit = None
    after_version: int = Field(default=0, ge=0)
    #: Increment on every wait call, so repeated bounded waits are explicit
    #: rather than an accidental loop. On polling_paused=true, end the run and
    #: resume this job_id in a later turn; never resubmit it.
    wait_iteration: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _required_by_action(self):
        if self.action in {"models", "await_ready"}:
            return self
        if self.action == "prepare_template":
            if not self.template_id:
                raise ValueError("prepare_template requires template_id")
            return self
        if self.action in ("fetch", "attach"):
            if not (self.asset_id or self.job_id):
                raise ValueError(f"{self.action} requires asset_id or job_id")
            return self
        if self.action == "validate":
            if not self.prompt:
                raise ValueError("validate requires prompt")
            return self
        if self.action == "submit":
            if not (self.idempotency_key or self.template_slot):
                raise ValueError("submit requires idempotency_key to prevent duplicate billing")
            if not self.prompt:
                raise ValueError("submit requires prompt")
            return self
        if self.action == "status" and not self.job_id:
            return self  # lists this conversation's jobs (recovery after an interrupted turn)
        if not self.job_id:
            raise ValueError(f"{self.action} requires job_id")
        return self


class VideoTranscribeArgs(BaseModel):
    action: Literal["submit", "status", "wait", "cancel", "retry"]
    job_id: str | None = Field(default=None, max_length=96)
    #: An owned, ready audio asset or video with an audio track.
    asset_id: str | None = Field(default=None, max_length=512)
    #: The spoken language. Use auto for an original recording whose language is unknown.
    language: Literal["zh", "en", "vi", "auto"] | None = None
    idempotency_key: str | None = Field(default=None, min_length=3, max_length=180)
    wait_seconds: float = Field(default=25.0, ge=0.0, le=25.0)
    after_version: int = Field(default=0, ge=0)
    wait_iteration: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _required_by_action(self):
        if self.action == "submit":
            if not self.idempotency_key:
                raise ValueError("submit requires idempotency_key")
            if not self.asset_id:
                raise ValueError("submit requires asset_id (an owned audio asset)")
        elif not self.job_id:
            raise ValueError(f"{self.action} requires job_id")
        return self


# The provider target is now the multi-channel route object; the old name is
# kept for the existing call sites and tests. The ark channel additionally
# carries a wire_format (TokenSpace contents vs the BossIP public relay).
from video.providers.router import VideoRoute as VideoProviderTarget  # noqa: E402


async def _resolve_inputs(refs: list[str], ctx: ToolContext) -> list[Any]:
    rows = []
    for ref in refs:
        row = await video_jobs.find_owned_asset(ref, ctx)
        if not row:
            raise RuntimeError(f"asset '{ref}' is not a ready OSS resource owned by this user")
        if not (row.mime.startswith(_IMAGE_PREFIX) or row.mime in _VIDEO_MIMES):
            raise RuntimeError(f"asset '{ref}' is {row.mime}; video generation inputs must be image or video")
        rows.append(row)
    return rows


async def _resolve_generation_inputs(
    character_reference: str | None,
    refs: list[str],
    ctx: ToolContext,
) -> tuple[list[Any], Any | None]:
    """Resolve provider inputs with one explicit, auditable character image first."""
    rows = await _resolve_inputs(refs, ctx)
    if not character_reference:
        return rows, None

    character = await video_jobs.find_owned_asset(character_reference, ctx)
    if not character:
        raise RuntimeError(
            f"character reference '{character_reference}' is not a ready OSS resource owned by this user"
        )
    if not character.mime.startswith(_IMAGE_PREFIX):
        raise RuntimeError(
            f"character reference '{character_reference}' is {character.mime}; "
            "character_reference_asset must be an image"
        )

    # The explicit reference is always first in the provider content and is
    # recorded separately in request_data. Deduplicate it if an agent also put
    # the same asset in the generic list, so provider input limits stay stable.
    ordered = [character, *(row for row in rows if row.id != character.id)]
    if len(ordered) > 8:
        raise RuntimeError("video generation accepts at most 8 distinct input assets")
    return ordered, character


def _presigned_provider_refs(
    rows: list[Any], *, input_url_ttl_seconds: int, roles: list[str] | None = None,
    provider_image_keys: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    """Turn owned image/video/audio rows into provider reference inputs.

    This matches BossIP's normal image-to-video path: OpenBox sends scoped OSS
    URLs, and the configured gateway handles any provider-specific preparation.
    ``roles`` overrides the mime-derived default positionally, carrying
    first_frame / last_frame / reference_audio through to channels that can
    express them.
    """
    if not rows:
        return []

    from core.oss import get_oss

    oss = get_oss()
    refs: list[dict[str, str]] = []
    for index, row in enumerate(rows):
        key = (provider_image_keys or {}).get(row.id, row.oss_key)
        url = oss.presign_get(key, expires_sec=input_url_ttl_seconds)
        kind = _asset_kind(row.mime)
        default_role = _DEFAULT_ROLE_BY_KIND.get(kind, "reference_image")
        refs.append(
            {
                "kind": kind,
                "url": url,
                "role": (roles[index] if roles and index < len(roles) else default_role),
            }
        )
    return refs


def _validate_generation(
    model: str, resolution: str, duration: int, generate_audio: bool,
    *, declared: Any | None = None,
) -> None:
    if resolution not in _RESOLUTIONS:
        raise RuntimeError(f"unsupported resolution: {resolution}")
    lowered = model.lower()
    # See video_providers.validate_request: a declared model carries its own
    # resolution list, so this legacy single-model rule only guards models the
    # registry does not describe.
    if declared is None and resolution == "1080p" and model != "doubao-seedance-2-0-260128":
        raise RuntimeError("1080p is supported only by doubao-seedance-2-0-260128")
    if "2-5" in lowered:
        if duration != -1 and not 4 <= duration <= 30:
            raise RuntimeError("Seedance 2.5 duration must be -1 or 4-30 seconds")
    elif duration != -1 and not 4 <= duration <= 15:
        raise RuntimeError("Seedance 2.0 duration must be -1 or 4-15 seconds")
    if "fast" in lowered and generate_audio:
        raise RuntimeError("Seedance Fast does not support generated audio; use the standard model for spoken video")




#: Refusals this backend decides for itself. Their text names only the
#: caller's own request, so it is safe to show and useless to withhold.
from video.providers.router import VideoRequestError as _RequestError
from video.tools import VIDEO_RESULT_METADATA, guided_video_render, production_output_language


def _stale_finalization_needs_provider(job) -> bool:
    """Whether local OSS recovery has to fall back to another provider probe."""
    if job.status != "finalizing" or _SEGMENT_FINALIZATION_TASKS.get(job.id) is not None:
        return False
    updated_at = getattr(job, "updated_at", None)
    if not updated_at:
        return False
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return (
        datetime.now(timezone.utc) - updated_at
    ).total_seconds() > _SEGMENT_FINALIZATION_STALE_SECONDS


async def _provider_route_blocked_result(
    job,
    *,
    reason: str = "provider_route_changed_since_submission",
) -> ToolResult:
    """Return a non-pollable snapshot when a task's owning route is unavailable."""
    asset = await video_jobs.job_asset(job)
    version = video_jobs.job_snapshot_version(job)
    lines = _job_lines(job, asset, retry_after=None)
    lines.extend(
        [
            f"version={version}",
            "recovery_blocked=true",
            "provider_state_unknown=true",
            "still_running=false",
            f"recovery_reason={reason}",
            (
                "instruction=do_not_resubmit; do not repeat status, wait, or cancel; "
                "restore the original provider route or obtain operator review"
            ),
        ]
    )
    return ToolResult(
        title="Video generation recovery blocked",
        output="\n".join(lines),
        metadata={
            "job_id": job.id,
            "status": job.status,
            "asset_id": asset.id if asset and asset.status == "ready" else None,
            "attached": False,
            "ambiguous_submit": False,
            "recovery_blocked": True,
            "provider_state_unknown": True,
            "do_not_resubmit": True,
            "recovery_reason": reason,
            # This is a control-plane instruction, not a claim that the
            # provider task reached a terminal state.
            "still_running": False,
            "timed_out": False,
            "version": version,
        },
    )


def _is_timeout_error(exc: Exception) -> bool:
    """Whether a provider probe exhausted time rather than failed semantically."""
    if isinstance(exc, TimeoutError):
        return True
    try:
        import httpx

        return isinstance(exc, httpx.TimeoutException)
    except ImportError:  # pragma: no cover - httpx is a runtime dependency
        return False


def _forget_segment_finalization(job_id: str, task: asyncio.Task[Any]) -> None:
    if _SEGMENT_FINALIZATION_TASKS.get(job_id) is task:
        _SEGMENT_FINALIZATION_TASKS.pop(job_id, None)
    if task.cancelled():
        log.warning("video finalization task was cancelled for %s", job_id)
        return
    exc = task.exception()
    if exc is not None:
        log.warning(
            "video finalization task failed for %s: %s",
            job_id,
            type(exc).__name__,
        )


def _start_segment_finalization(job, data, ctx, settings, target) -> asyncio.Task[Any]:
    """Keep OSS finalization alive when a bounded wait or client is cancelled."""
    existing = _SEGMENT_FINALIZATION_TASKS.get(job.id)
    if existing is not None and not existing.done():
        return existing
    task = asyncio.create_task(
        video_jobs.finalize_segment(job, data, ctx, settings, target),
        name=f"video-finalize:{job.id}",
    )
    _SEGMENT_FINALIZATION_TASKS[job.id] = task
    task.add_done_callback(
        lambda done, job_id=job.id: _forget_segment_finalization(job_id, done)
    )
    return task


async def _input_content_digests(inputs: list[Any], oss) -> list[dict[str, Any]] | None:
    """Content identity ("etag:size") per input, or None to skip dedupe.

    Any input without an ETag disables dedupe for the whole request: a miss
    only costs a paid call we would have made anyway, a false hit ships the
    wrong video.
    """
    digests: list[dict[str, Any]] = []
    for row in inputs:
        try:
            head = await oss.head(row.oss_key)
        except Exception:
            return None
        etag = (head or {}).get("etag") or ""
        if not etag:
            return None
        digests.append(
            {
                "digest": f"{etag}:{(head or {}).get('size') or 0}",
                "kind": "image" if row.mime.startswith(_IMAGE_PREFIX) else "video",
            }
        )
    return digests


# ── open generation: resolving a request that carries its own content ───────

async def _missing_frame_hint(asset_id: str, ctx: ToolContext) -> str:
    if not asset_id.startswith("asset_img_") or not ctx.session_id:
        return ""
    from difflib import get_close_matches
    from assets.service import owned_ready_query
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    query = (owned_ready_query(ctx.user_id, ctx.workspace_id)
             .with_only_columns(FileAsset.id, FileAsset.name)
             .where(FileAsset.session_id == ctx.session_id, FileAsset.mime.like("image/%"))
             .order_by(FileAsset.created_at.desc()).limit(64))
    async with get_db_session() as db:
        names = dict((await db.execute(query)).all())
    matches = get_close_matches(asset_id, names, n=3, cutoff=0.8)
    if not matches:
        return ". Copy the exact asset ID or its filename from this conversation's image_gen result."
    candidates = [{"filename": names[key], "asset_id": key} for key in matches]
    return ". Verify the intended frame by name and use its exact filename or ID: " + json.dumps(candidates, ensure_ascii=False)


async def _resolve_open_inputs(
    refs: list[Any], ctx: ToolContext
) -> tuple[list[Any], list[str]]:
    """Resolve open-mode inputs, returning (asset rows, per-row role)."""
    rows: list[Any] = []
    roles: list[str] = []
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        row = await video_jobs.find_owned_asset(ref.asset_id, ctx)
        if not row:
            raise _RequestError(
                f"asset '{ref.asset_id}' is not a ready OSS resource owned by this user"
                + await _missing_frame_hint(ref.asset_id, ctx)
            )
        kind = _asset_kind(row.mime)
        if kind == "other":
            raise _RequestError(
                f"asset '{ref.asset_id}' is {row.mime}; inputs must be image, video or audio"
            )
        role = ref.role or _DEFAULT_ROLE_BY_KIND.get(kind)
        if role is None:
            raise _RequestError(
                f"asset '{ref.asset_id}' is {row.mime}; say which role it plays "
                "(reference_audio) — the backend does not guess for audio"
            )
        if role == "reference_audio" and kind != "audio":
            raise _RequestError(f"role reference_audio needs an audio asset, not {row.mime}")
        if role in {"first_frame", "last_frame", "reference_image"} and kind != "image":
            raise _RequestError(f"role {role} needs an image asset, not {row.mime}")
        if role == "reference_video" and kind != "video":
            raise _RequestError(f"role reference_video needs a video asset, not {row.mime}")
        binding = (row.id, role)
        if binding in seen:
            continue
        # One asset can deliberately provide both endpoints of a loop. Dedup
        # exact bindings only; dropping its second role changes the request.
        seen.add(binding)
        rows.append(row)
        roles.append(role)
    return rows, roles


# ── Spoken-line gate ────────────────────────────────────────────────────────
# Measured on gw2, 2026-10-10..11-09: every shot submitted under the
# video-production skill carried 口播台词： (116/116), while 532 of the 1210
# shots of the period were generated with audio on and no line at all, from
# ordinary chats that described someone talking ("she speaks in clear
# Mandarin"). The model then invents the words, keeps the mouth shut, or does
# something unrelated, and a dub laid over it can never match. Skills advise;
# this is the one rule the tool refuses to leave to them.

#: The line follows this label and ends its line (same regex as the skill's lint_prompt.py).
_SPOKEN_LABEL = re.compile(r"(?:口播台词|spoken line)\s*[:：][ \t]*(?P<line>[^\n]*)", re.IGNORECASE)

#: Something in the prompt says a person speaks, narrates or sings.
_SPEECH_CUES = re.compile(
    r"说话|开口|讲话|讲解|讲述|解说|口播|播报|播音|主持|口型|台词|对白|对话|旁白|念白|念出|念稿|朗读|说道|说[:：]"
    r"|喊道|发言|演讲|采访|访谈|唱歌|歌唱|唱着|配音"
    r"|\bspeak(?:s|ing)?\b|\bsays?\b|\bsaying\b|\btalk(?:s|ing)?\b|\bdialogue\b|\bdialog\b"
    r"|\bnarrat(?:es|ion|ing|or)\b|\bvoice-?over\b|\blip-?sync|\bsing(?:s|ing)?\b|\bmonologue\b",
    re.IGNORECASE,
)

#: …or explicitly says nobody does. A negation anywhere wins: the author has
#: thought about speech and decided against it, which is all the gate asks.
_SILENT_CUES = re.compile(
    r"不(?:要|用|会|能|让)?(?:人物|模型|人)?(?:说话|开口|讲话|出声|配音)|无(?:人物|人)?(?:说话|开口|对白|台词|旁白|解说|人声|配音)"
    r"|没有(?:台词|对白|说话|旁白|人声|配音)|不出现(?:台词|对白|人声)|静音|无声"
    r"|\bno (?:dialogue|dialog|speech|talking|narration|voice-?over|spoken (?:words|lines)|lines)\b"
    r"|\bsilent\b|\bwithout (?:dialogue|speech|narration|talking)\b|\bnobody speaks\b"
    r"|\bdoes(?:n't| not) speak\b|\bmute(?:d)?\b",
    re.IGNORECASE,
)

def resolve_spoken_line(
    prompt: str, *, spoken_line: str | None, no_speech: bool, generate_audio: bool,
    native_dialogue: bool = False, legacy_cloud: bool = False, output_language: str = "",
) -> tuple[str, str | None]:
    """The prompt the model will see and the line it must say, or a refusal.

    A ``spoken_line`` is appended as ``口播台词：…`` unless the prompt already
    carries the same line; a prompt that carries one on its own is accepted as
    is. A prompt that mentions speech, with audio on and neither a line nor a
    silence declaration, is refused before any money moves.
    """
    line = (spoken_line or "").strip()
    if native_dialogue:
        from video.minimax_h3 import prepare_dialogue

        if legacy_cloud and not line and not _SPOKEN_LABEL.search(prompt) and "<d>" not in prompt:
            # Pre-H3 cloud callers also allowed ambient shots without a speech field.
            no_speech = no_speech or not _SPEECH_CUES.search(prompt) or bool(_SILENT_CUES.search(prompt))
        return prepare_dialogue(prompt, line, no_speech=no_speech, generate_audio=generate_audio,
                                language=output_language, legacy_cloud=legacy_cloud)
    labelled = _SPOKEN_LABEL.search(prompt)
    labelled_line = labelled.group("line").strip() if labelled else ""
    if line and no_speech:
        raise _RequestError("spoken_line and no_speech=true contradict each other; send one of them")
    if labelled and not labelled_line:
        raise _RequestError("口播台词： is followed by nothing; put the exact words after it, or pass spoken_line")
    if labelled_line and no_speech:
        raise _RequestError("the prompt carries 口播台词： yet no_speech=true; remove one of them")
    if line and labelled_line and normalize_spoken_text(line) != normalize_spoken_text(labelled_line):
        raise _RequestError(
            "spoken_line differs from the 口播台词： line already in the prompt; make them identical "
            "or drop the one in the prompt so the server appends spoken_line"
        )
    resolved = labelled_line or line or None
    if resolved:
        if "@" in prompt or "@" in resolved:
            raise _RequestError(
                "a spoken shot must not contain @: the model reads it aloud (production STT heard 艾特 "
                "before the line). Remove every @ and resubmit"
            )
        if not generate_audio:
            raise _RequestError(
                "this shot has spoken words but generate_audio=false; the presenter's voice is generated "
                "with the picture, so leave generate_audio on (or drop the line for a silent shot)"
            )
        if not labelled_line:
            prompt = prompt.rstrip() + "\n口播台词：" + line
        return prompt, resolved
    if no_speech or not generate_audio:
        return prompt, None
    if _SPEECH_CUES.search(prompt) and not _SILENT_CUES.search(prompt):
        raise _RequestError(
            "this shot describes someone speaking or narrating but gives no words, and audio is on, "
            "so the model would improvise what is said (wrong words, a closed mouth, lips no dub can match). "
            "Pass spoken_line=\"<exactly what is said in this shot>\" — the server appends it as 口播台词：… — "
            "or set no_speech=true when nobody speaks and the sound is ambience or music only. "
            "Nothing was submitted"
        )
    return prompt, None


async def _resolve_open_submission(
    args: VideoGenerateArgs, ctx: ToolContext, *, may_ask: bool = True,
) -> dict[str, Any]:
    """Normalize an open request into the same shape an approved segment has.

    The conversation owns the video model and resolution (video.tools.model_card):
    the person's composer pick, else the default tier, which the first submit
    locks onto the conversation. A request for anything else files a switch
    card instead of running (``may_ask``), or is refused when no card can be
    shown. Other defaults come from the model's own declaration, never from a
    hard-coded house style: a caller who says 16:9 gets 16:9.
    """
    from core.config import get_config
    from video.providers import router as video_providers
    from video.tools import model_card as video_model_card

    config = get_config()
    settings = config.video_generation
    requested_model = (args.model or "").strip()
    requested_resolution = (args.resolution or "").strip()
    session_row, selected_model, selected_resolution = await video_model_card.session_state(ctx)
    from agent.extensions import plugin_state
    guided_choice = plugin_state(ctx, "video.guided_cloud_route")
    if guided_choice:
        model, resolution = guided_choice
        if ((requested_model and requested_model != model)
                or (requested_resolution and requested_resolution != resolution)):
            raise _RequestError("This render uses the model and resolution confirmed in the App. Omit both.")
    elif video_model_card.unattended(session_row, getattr(ctx, "session_id", "")):
        # Nobody can answer a card: the session's pick if any, else the caller's.
        if selected_model and requested_model and requested_model != selected_model:
            raise _RequestError(
                f"model '{requested_model}' does not match the person's authoritative "
                f"composer selection '{selected_model}'. Use '{selected_model}' or omit "
                "model; never substitute one silently."
            )
        if selected_resolution and requested_resolution and requested_resolution != selected_resolution:
            raise _RequestError(
                f"resolution '{requested_resolution}' does not match the person's "
                f"authoritative composer selection '{selected_resolution}'. Use "
                f"'{selected_resolution}' or omit resolution."
            )
        model = selected_model or requested_model
        resolution = selected_resolution or requested_resolution
    else:
        locked = video_model_card.session_choice(config, selected_model, selected_resolution)
        wanted_model = requested_model or locked.model
        wanted = video_model_card.VideoChoice(
            wanted_model,
            requested_resolution or (locked.resolution if wanted_model == locked.model
                                     else video_model_card.default_resolution(config, wanted_model)))
        presets = product_presets(config)
        if presets is not None and not any(
            row.offers(wanted.model, wanted.resolution) for row in presets
        ):
            raise _RequestError("请在输入框选择当前可用的视频档位和画质，再继续生成。")
        if wanted != locked:
            if may_ask and not getattr(session_row, "parent_id", None):
                # Suspends this call until the person answers; returns only when
                # no card can be shown here (nested call, no persisted part).
                await video_model_card.ask_switch(ctx, config, locked, wanted, picked=bool(selected_model))
            if presets is not None:
                raise _RequestError("请在输入框切换视频档位和画质，或省略模型和画质参数以使用当前选择。")
            raise _RequestError(
                f"This conversation generates with model '{locked.model}' at '{locked.resolution}'. "
                f"'{wanted.model}' at '{wanted.resolution}' was not used. Omit model and resolution to use "
                "the conversation's choice. Only the person changes it: call video_generate submit directly "
                "(not inside batch) with the model they asked for to show them a switch card, or ask them to "
                "pick the video tier in the composer."
            )
        if not selected_model and may_ask:
            await video_model_card.lock_default(ctx, locked)
        model, resolution = locked.model, locked.resolution
    declared = video_providers.declared_model(model or settings.model, config)
    if args.h3_profile and getattr(declared, "channel", "") != "comfyui":
        raise _RequestError("h3_profile is available only for ComfyUI H3.")
    if args.poster_motion_region is not None and args.h3_profile != "poster":
        raise _RequestError("poster_motion_region requires h3_profile=poster.")

    # A caller that populates every schema field sends the zero value for an
    # optional int it never meant to set. Reading that as a real request makes
    # the parameter refuse work nobody asked for, so treat it as absent — a
    # deliberate seed is reused precisely because it is a specific number.
    seed = args.seed or None
    duration_arg = args.duration or None

    allowed = list(getattr(declared, "resolutions", None) or [])
    if resolution and allowed and resolution not in allowed:
        raise _RequestError(
            f"model '{model or settings.model}' does not support resolution "
            f"'{resolution}'. Supported resolutions: {', '.join(allowed)}. Change "
            "the model or resolution in the composer; no substitute was selected."
        )
    if not resolution:
        resolution = allowed[0] if len(allowed) == 1 else settings.default_resolution
        if allowed and resolution not in allowed:
            resolution = allowed[0]
    ratio = (args.ratio or settings.default_ratio or "9:16").strip()
    if getattr(declared, "channel", "") == "runninghub" and args.input_assets and not args.ratio:
        ratio = "adaptive"
    duration = settings.default_duration if duration_arg is None else duration_arg
    audio_default = True if guided_choice else settings.default_generate_audio
    watermark_default = False if guided_choice else settings.default_watermark
    generate_audio = audio_default if args.generate_audio is None else args.generate_audio
    watermark = watermark_default if args.watermark is None else args.watermark
    if watermark and ctx.workspace_id:
        from assets.watermark import requires_delivery_watermark
        from db.base import get_db_session

        async with get_db_session() as db:
            watermark = not await requires_delivery_watermark(db, ctx.workspace_id, ctx.session_id)
    channel = getattr(declared, "channel", "")
    native_h3 = channel in {"comfyui", "jusuanhub"}
    form = (getattr(session_row, "light_production", None) or {}) if guided_video_render(ctx) else {}
    run = form.get("run") or {}
    if template := plugin_state(ctx, "video.fixed_template"):
        if run.get("job_prefix") != template.prefix:
            raise _RequestError("The confirmed template run changed. Resume the current run in the App.")
        if args.shot is not None:
            duration = max(duration, template.minimum_take_duration(args.shot))
    output_language = production_output_language(ctx) or run.get("output_language")
    prompt, spoken_line = resolve_spoken_line(
        args.prompt or "", spoken_line=args.spoken_line, no_speech=args.no_speech,
        generate_audio=bool(generate_audio), native_dialogue=native_h3,
        legacy_cloud=channel == "jusuanhub", output_language=output_language or "",
    )
    if output_language and not native_h3:
        language_value = json.dumps(output_language, ensure_ascii=False)
        if run and not any(form.get(k) for k in ("template", "template_ref", "builtin_h3", "agent_recipe")):
            # Editorial captions belong to the IMS timeline. A language name in a
            # silent reference shot can itself be rendered as lettering by H3.
            direction = "Preserve lettering in the reference artwork. Do not add subtitles, titles or other lettering. "
            if spoken_line:
                direction += f"Spoken dialogue language: {language_value}. "
        else:
            direction = f"Language of all visible copy and any spoken lines: {language_value}. "
        marker = next((field for field in ("integrated_multimodal_description:", "detailed_description:")
                       if field in prompt), None)
        if marker:
            prompt = prompt.replace(marker, marker + " " + direction, 1)
        else:
            prompt = direction + prompt
    if args.final_clip and (args.shot is not None or guided_video_render(ctx)):
        raise _RequestError("A production shot is source material. Omit final_clip and continue with the approved edit.")
    active_run = (getattr(session_row, "light_production", None) or {}).get("run") or {}
    if (not run and active_run.get("job_prefix")
            and (args.idempotency_key or "").startswith(active_run["job_prefix"] + ":shot")):
        run = active_run
    if run.get("perfect_film") is False and args.action == "submit" and run.get("job_prefix"):
        # One stable slot per shot makes concurrent/resumed direct submissions idempotent.
        suffix = (args.idempotency_key or "").removeprefix(run["job_prefix"] + ":")
        match = re.fullmatch(r"shot([1-9]\d*)(?::retry:([1-9]\d*))?", suffix)
        if (not (args.idempotency_key or "").startswith(run["job_prefix"] + ":") or not match
                or (args.shot and args.shot != int(match[1]))):
            raise _RequestError(f"Direct assembly uses {run['job_prefix']}:shotN (N is the shot number). Reuse its existing job.")
        base = f"{run['job_prefix']}:shot{match[1]}"
        if match[2]:
            from db.base import get_db_session
            from db.models.video_job import VideoJob
            from sqlalchemy import or_

            attempt = int(match[2])
            previous = base if attempt == 1 else f"{base}:retry:{attempt-1}"
            async with get_db_session() as db:
                attempts = (await db.scalars(select(VideoJob).where(
                    VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id, VideoJob.kind == "segment",
                    or_(VideoJob.idempotency_key == base, VideoJob.idempotency_key.startswith(base + ":retry:", autoescape=True)),
                ))).all()
            for job in attempts:
                if video_jobs.submission_unknown(job):
                    raise _UncertainShot(job)
            if not any(job.idempotency_key == previous and job.status in {"failed", "cancelled"} for job in attempts):
                raise _RequestError("A technical retry requires the preceding shot attempt to have failed. Reuse the existing shot.")
    h3_profile = None
    if getattr(declared, "channel", "") == "comfyui":
        from video.storyboard_template import effective_h3_profile, verify_third_wish_line

        form = getattr(session_row, "light_production", None)
        verify_third_wish_line(form, args.shot, prompt)
        h3_profile = effective_h3_profile(form, args.h3_profile)
    dropped: list[str] = []
    if seed is not None and not getattr(declared, "supports_seed", False):
        # See validate_request: reproducibility is worth less than the shot.
        seed = None
        dropped.append(f"seed (model {model or settings.model} has none)")
    return {
        "production_id": None,
        "segment_id": None,
        "prompt": prompt,
        "spoken_line": spoken_line,
        "model": model or None,
        "character_reference_asset": None,
        "input_assets": list(args.input_assets),
        "resolution": resolution,
        "ratio": ratio,
        "duration": duration,
        "generate_audio": generate_audio,
        "watermark": watermark,
        "seed": seed,
        "content_hash": "",
        "plan_hash": "",
        "reconciling_existing": False,
        "dropped": dropped,
        "shot": args.shot,
        **({"output_language": output_language} if output_language else {}),
        **({"h3_profile": h3_profile} if h3_profile else {}),
        **({"poster_motion_region": args.poster_motion_region} if args.poster_motion_region is not None else {}),
    }


async def _session_video_resolution(ctx: ToolContext) -> str:
    """The resolution tier picked in the composer, if any.

    When present this is authoritative for the request. A storage read failure
    still falls through to the model's own default so an infrastructure issue
    does not make all video generation unavailable.
    """
    try:
        from db.base import get_db_session
        from db.models.session import Session as SessionORM

        if not ctx.session_id:
            return ""
        async with get_db_session() as db:
            session = await db.get(SessionORM, ctx.session_id)
        if session and session.user_id == ctx.user_id and session.video_resolution:
            return session.video_resolution
        return ""
    except Exception:
        return ""


async def _session_video_model_id(ctx: ToolContext) -> str:
    """The video model the person picked in the composer, if any.

    When present this is authoritative for the request. A storage read failure
    still falls through to the configured default so an infrastructure issue
    does not make all video generation unavailable.
    """
    try:
        from db.base import get_db_session
        from db.models.session import Session as SessionORM

        if not ctx.session_id:
            return ""
        async with get_db_session() as db:
            session = await db.get(SessionORM, ctx.session_id)
        if session and session.user_id == ctx.user_id and session.video_model:
            return session.video_model
        return ""
    except Exception:
        return ""


async def _in_flight_duplicate(prompt_hash: str, ctx: ToolContext, *, exclude_key: str):
    """An identical request this user already has running, if any.

    Idempotency keys stop a *retry* from paying twice; they cannot stop a fresh
    key carrying the same content. This does, because the content key is
    derived from the request rather than supplied by the caller.
    """
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return (
            await db.execute(
                select(VideoJob)
                .where(
                    VideoJob.user_id == ctx.user_id,
                    VideoJob.kind == "segment",
                    VideoJob.prompt_hash == prompt_hash,
                    VideoJob.idempotency_key != exclude_key,
                    VideoJob.status.in_(tuple(_IN_FLIGHT_STATUSES)),
                )
                .order_by(VideoJob.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def _check_submit_budget(ctx: ToolContext) -> None:
    """Refuse a paid submit past the daily ceiling.

    Back-pressure, not an approval: nobody is asked to confirm a charge. The
    agent is told the ceiling was reached so it can relay that to the person,
    which is what the credits ledger will do properly once it exists.
    """
    from core.config import get_config

    limit = int(getattr(get_config().video_generation, "daily_job_limit", 0) or 0)
    if limit <= 0:
        return
    used = await _daily_submit_count(ctx)
    if used >= limit:
        raise _RequestError(
            f"daily video generation limit reached ({used}/{limit} in the last 24h); "
            "tell the user rather than retrying"
        )


#: How long a definite permission/balance refusal marks a model 暂不可用.
_UNAVAILABLE_WINDOW = timedelta(minutes=30)
_UNAVAILABLE_REASONS = {"permission": "权限/账户受限", "balance": "余额不足"}


async def _recently_unavailable_models(config) -> dict[str, dict[str, Any]]:
    """Declared models whose current route definitely refused a submit lately.

    Permission and balance refusals belong to the provider account, not to one
    request, so a refusal on the same route marks the model for every caller.
    Advisory only: a lookup failure marks nothing, and a changed route (say, a
    replaced credential) clears the mark at once.
    """
    from sqlalchemy import JSON, type_coerce

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video.providers import router as video_providers

    ids = [entry.id for entry in getattr(config.video_generation, "models", None) or []]
    if not ids:
        return {}
    submit_error = type_coerce(VideoJob.result_data, JSON)["submit_error"]
    try:
        async with get_db_session() as db:
            rows = (await db.execute(
                select(VideoJob.model, VideoJob.request_data, VideoJob.result_data, VideoJob.updated_at)
                .where(
                    VideoJob.status == "failed",
                    VideoJob.updated_at >= datetime.now(timezone.utc) - _UNAVAILABLE_WINDOW,
                    VideoJob.kind == "segment",
                    VideoJob.provider_task_id.is_(None),
                    VideoJob.model.in_(ids),
                    submit_error["unavailable"].as_string().in_(list(_UNAVAILABLE_REASONS)),
                )
                .order_by(VideoJob.updated_at.desc())
                .limit(200)
            )).all()
    except Exception:
        log.warning("video model availability lookup failed", exc_info=True)
        return {}
    marks: dict[str, dict[str, Any]] = {}
    routes: dict[str, str | None] = {}
    for model, request_data, result_data, updated_at in rows:
        if model in marks:
            continue
        if model not in routes:
            try:
                routes[model] = video_providers.provider_route_fingerprint(
                    video_providers.resolve_route(model, config))
            except Exception:
                routes[model] = None
        if routes[model] is None or (request_data or {}).get("provider_route_fingerprint") != routes[model]:
            continue
        error = (result_data or {}).get("submit_error") or {}
        marks[model] = {"reason": error.get("unavailable"), "code": error.get("code"), "at": updated_at}
    return marks


def _availability_text(mark: dict[str, Any]) -> str:
    at = mark.get("at")
    if isinstance(at, datetime):
        at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        minutes = max(1, int((datetime.now(timezone.utc) - at).total_seconds() // 60))
        when = f"{minutes} 分钟前"
    else:
        when = "最近"
    reason = _UNAVAILABLE_REASONS.get(mark.get("reason") or "", "服务商拒绝")
    return f"暂不可用（{when}服务商未受理：{reason}）; do not pick it without asking the person"


def _model_capability_lines(config, unavailable: dict[str, dict[str, Any]] | None = None, *, only_model: str | None = None) -> list[str]:
    """The declared registry, rendered for the agent.

    The relay publishes no model or pricing endpoint, so this registry is the
    only description of what each model accepts. Reading it here beats copying
    it into a skill document that then drifts.
    """
    settings = config.video_generation
    lines = [f"default_model={settings.model}", ""]
    from core.model_tiers import VIDEO_QUALITY_LABELS, video_quality
    from video.catalog import model_specs
    from video.providers.router import effective_reference_support, selectable_video_models

    product_pairs = quality_models(config)
    if product_pairs:
        lines.append("Use the tier and quality labels in user-facing text. IDs and resolution values are tool inputs.")
    for entry in selectable_video_models(settings):
        if only_model is not None and entry.id != only_model:
            continue
        preset = (product_pairs or {}).get(entry.id)
        if product_pairs is not None and preset is None:
            continue
        reference_support = effective_reference_support(entry)
        parts = [f"id={entry.id}"]
        if preset:
            parts.append("tier=" + "/".join(dict.fromkeys(preset.values())))
        elif entry.name:
            parts.append(f"name={entry.name}")
        if entry.tier and not preset:
            parts.append(f"tier={entry.tier}")
        specs = model_specs(entry, config, preset)
        if not specs["available"]:
            continue
        resolutions = specs["resolutions"]
        if resolutions:
            parts.append(f"resolutions={'/'.join(resolutions)}")
        if preset:
            parts.append("qualities=" + "/".join(f"{preset[res]}·{VIDEO_QUALITY_LABELS[video_quality(res)]}" for res in resolutions))
        if specs["ratios"]:
            parts.append("ratios=" + "/".join(specs["ratios"]))
        if specs["duration"]:
            low, high = specs["duration"]
            parts.append(f"duration={low}-{high}s")
        elif specs["max_duration"]:
            parts.append(f"max_duration={specs['max_duration']}s")
        if specs["smart_duration"]:
            parts.append("duration=-1 ok")
        capabilities = [
            name
            for name, on in (
                ("seed", entry.supports_seed),
                ("first/last frame", reference_support["frames"]),
                ("reference audio", reference_support["audio"]),
                ("frame image" if entry.channel == "runninghub" else "reference image", reference_support["image"]),
                ("reference video", reference_support["video"]),
            )
            if on
        ]
        if capabilities:
            parts.append(f"supports={', '.join(capabilities)}")
        guidance = specs["guidance"]
        if guidance:
            parts.append("routing=" + guidance)
        if unavailable and entry.id in unavailable:
            parts.append(f"availability={_availability_text(unavailable[entry.id])}")
        lines.append("  " + "  ".join(parts))
    if not settings.models:
        lines.append("  (no models declared; the configured default is used for every request)")
    return lines


async def _execute_models(ctx: ToolContext, scope: str) -> ToolResult:
    from core.config import get_config

    config = get_config()
    unavailable = await _recently_unavailable_models(config)
    from video.tools.model_card import default_choice
    from agent.extensions import plugin_state
    guided_choice = plugin_state(ctx, "video.guided_cloud_route")
    chosen = guided_choice[0] if guided_choice else await _session_video_model_id(ctx)
    default = None if chosen else default_choice(config)
    only_model = (chosen or default.model) if guided_choice or scope == "selected" else None
    lines = _model_capability_lines(config, unavailable, only_model=only_model)
    if guided_choice:
        lines = [line for line in lines if not line.startswith("default_model=")]
        lines.insert(0, f"person_selected_model={chosen} resolution={guided_choice[1] or 'provider default'}")
    elif chosen:
        lines.insert(1, f"person_selected_model={chosen}")
    else:
        lines.insert(1, f"conversation_video_model={default.model} {default.resolution} (default; the first "
                        "submit keeps it for this conversation. Omit model and resolution to use it.)")
    from video.catalog import business_video_tiers, model_options
    models = model_options(config)
    if only_model is not None:
        models = [row for row in models if row["id"] == only_model]
        if not models:
            lines.append("Selected model is unavailable for new requests.")
        unavailable = {k: v for k, v in unavailable.items() if k == only_model}
    from video.providers.router import resolve_route
    unconfigured = []
    for model in models:
        try:
            route = resolve_route(model["id"], config)
            if route.allow_submit:
                continue
        except (ValueError, RuntimeError, OSError):
            pass
        unconfigured.append(model["id"])
    if unconfigured:
        lines.append("Routes unavailable for new submissions in this deployment: " + ", ".join(unconfigured))
    conversation_model = chosen or default.model
    if len(unconfigured) == len(models):
        lines.append("No route in this result can generate the requested video. For generation, tell the user "
                     "the route is unavailable. Do not substitute local rendering or web assets.")
    elif conversation_model not in {model["id"] for model in models} or conversation_model in unconfigured:
        lines.append("The conversation's route cannot submit. For generation, tell the user and ask before "
                     "switching to an available tier. Do not substitute local rendering or web assets.")
    tiers = business_video_tiers(config, models)
    lines.append("business_video_tiers=" + json.dumps(tiers, ensure_ascii=False))
    lines.append("Use business tier names in conversation; preserve exact models internally. Compare supported specifications and materials only; do not quote credits or add a pricing confirmation.")
    return ToolResult(
        title="Video models",
        output="\n".join(lines),
        metadata={"models": [entry["id"] for entry in models],
                  "unavailable_models": sorted(unavailable), "unconfigured_models": unconfigured},
    )


async def _prepare_provider_inputs(target, approved, inputs, roles, ctx, *, save_copies=False) -> dict[str, str]:
    from core.config import get_config
    from video.providers import router as video_providers

    from agent.extensions import plugin_state
    workflow = plugin_state(ctx, "video.template_workflow")
    if workflow and (plugin_state(ctx, "video.template_spec") or {}).get("mode") != "replace":
        from light.media_workflow import inputs_for_shot
        try:
            bindings = inputs_for_shot(workflow, approved.get("shot"))
        except ValueError as exc:
            raise _RequestError(str(exc)) from exc
        if bindings is not None:
            expected = [binding["role"] for binding in bindings]
            if list(roles) != expected:
                raise _RequestError(f"Shot {approved.get('shot')} requires the saved template roles {expected}, in order.")
            replacements = {}
            for binding, asset in zip(bindings, inputs):
                step = workflow["steps"].get(binding["step"], {})
                source = binding["step"]
                if source is not None and replacements.setdefault(source, asset.id) != asset.id:
                    raise _RequestError(f"Reuse the same replacement asset for template step {source} in this shot.")
                if step.get("op") == "image_generate" and getattr(asset, "source", None) != "agent":
                    raise _RequestError(f"Generate the template's {binding['role']} image from the current materials first.")
    video_providers.validate_request(
        target,
        resolution=approved["resolution"],
        ratio=approved["ratio"],
        duration=approved["duration"],
        generate_audio=approved["generate_audio"],
        input_mimes=[row.mime for row in inputs],
        declared=video_providers.declared_model(target.model, get_config()),
        roles=tuple(roles),
        prompt=approved["prompt"],
        watermark=approved["watermark"],
    )
    if getattr(target, "channel", "ark") == "runninghub" and inputs:
        from video.providers.runninghub import prepare_frame_assets

        return await prepare_frame_assets(inputs, roles, user_id=ctx.user_id, save_copies=save_copies)
    if getattr(target, "channel", "ark") == "jusuanhub":
        from video.providers.jusuanhub import validate_sizes

        validate_sizes(inputs, roles)
    if getattr(target, "channel", "ark") == "comfyui":
        from video.providers.comfyui import (
            REFERENCE_SIZE_ERROR, extended_inputs, reference_size_limit, validate_poster_motion_region,
        )

        if any(not 0 < row.size <= reference_size_limit(role) for row, role in zip(inputs, roles, strict=True)):
            raise _RequestError(REFERENCE_SIZE_ERROR)
        if approved.get("poster_motion_region") is not None:
            validate_poster_motion_region(approved["poster_motion_region"], approved.get("h3_profile"),
                                         extended_inputs(target),
                                         {role: row.oss_key for role, row in zip(roles, inputs, strict=True)})
    return {}


async def _execute_validate(args: VideoGenerateArgs, ctx: ToolContext) -> ToolResult:
    """Validate capabilities and owned inputs without quoting or submitting."""
    from core.config import get_config
    from video.providers.runninghub import FrameValidationError

    try:
        approved = await _resolve_open_submission(args, ctx, may_ask=False)
        target, _settings = generation.configured_target(approved["model"])
        inputs, roles = await _resolve_open_inputs(approved["input_assets"], ctx)
        await _prepare_provider_inputs(target, approved, inputs, roles, ctx)
    except Exception as exc:
        return ToolResult.failure(
            "This request would be rejected", generation.public_error(exc), "video_validation_failed",
            valid=False, validation_failed=True, **({"frame_validation": True} if isinstance(exc, FrameValidationError) else {}),
        )

    duration = approved["duration"]
    billed = "model-chosen length" if duration == -1 else f"{duration}s"
    used = await _daily_submit_count(ctx)
    limit = int(getattr(get_config().video_generation, "daily_job_limit", 0) or 0)
    unavailable = (await _recently_unavailable_models(get_config())).get(target.model)
    lines = [
        "valid=true",
        f"model={target.model}",
        *([f"availability={_availability_text(unavailable)}"] if unavailable else []),
        f"resolution={approved['resolution']}  ratio={approved['ratio']}  duration={billed}",
        f"generate_audio={approved['generate_audio']}  watermark={approved['watermark']}",
        *([f"h3_profile={approved['h3_profile']}"] if approved.get("h3_profile") else []),
        *([f"poster_motion_region={approved['poster_motion_region']}"] if approved.get("poster_motion_region") else []),
        f"inputs={len(inputs)}" + (f" roles={'/'.join(roles)}" if roles else ""),
        f"seed={approved['seed']}" if approved["seed"] is not None else "seed=unset",
        *(
            [f"dropped={'; '.join(approved['dropped'])}"]
            if approved.get("dropped")
            else []
        ),
        # "used=50/50" was read as "50 remaining" by a caller reporting it to
        # the person. Say what is left, and only mention the ceiling beside it.
        (
            f"daily_submits_remaining={max(0, limit - used)} (of {limit}; {used} used)"
            if limit
            else f"daily_submits_used={used} (no limit configured)"
        ),
        *(
            # QWH/e 2026-11-03: with the product's own photo as first frame, a
            # prompt that named it ("纯白色罗技 GPW 二代无线鼠标") made the
            # model draw a different mouse from the words; "参考图中的鼠标"
            # kept the one in the picture.
            ["subject_note=The pictures decide what the subject looks like. In the prompt refer to it only by "
             "reference (参考图片1的鼠标 / the mouse in the first frame) and write the motion, camera, light and "
             "setting; a brand, model name, colour or material in the words can make the model replace the "
             "subject in the picture with one drawn from the words."]
            if any(role in {"first_frame", "last_frame", "reference_image"} for role in roles)
            else []
        ),
        "",
        "Nothing was submitted. Submit with a stable idempotency_key only within the user-approved production scope.",
    ]
    input_bindings = [
        {"asset_id": row.id, "role": role} for row, role in zip(inputs, roles)
    ]
    if getattr(target, "channel", "ark") == "runninghub":
        operation = "image-to-video" if inputs else "text-to-video"
        lines.insert(2, f"operation={operation}")
        lines.insert(3, "input_bindings=" + json.dumps(input_bindings, ensure_ascii=False))
    return ToolResult(
        title="Video request looks valid",
        output="\n".join(lines),
        metadata={"valid": True, "model": target.model,
                  "input_bindings": input_bindings,
                  "model_unavailable": bool(unavailable)},
    )


async def _execute_fetch(args: VideoGenerateArgs, ctx: ToolContext) -> ToolResult:
    """Put an owned video asset into the workspace so bash tools can edit it."""
    if not ctx.sandbox:
        return ToolResult(
            title="No sandbox",
            output="Materializing an asset into the workspace needs the user's cloud desktop.",
        )
    asset = None
    if args.asset_id:
        asset = await video_jobs.find_owned_asset(args.asset_id, ctx)
    elif args.job_id:
        job = await video_jobs.owned_job(args.job_id, ctx, "segment")
        asset = await video_jobs.job_asset(job) if job else None
    if not asset or asset.status != "ready":
        return ToolResult(
            title="Asset not available",
            output="No ready asset owned by this user matches that id.",
        )
    try:
        path = await video_jobs.materialize_asset(asset, ctx)
    except Exception as exc:
        return ToolResult(title="Could not deliver the asset", output=generation.public_error(exc))
    return ToolResult(
        title=asset.name,
        output=f"workspace_path={path}\nasset_id={asset.id}\nmime={asset.mime}\nsize={asset.size}",
        metadata={"asset_id": asset.id, "path": path, "mime": asset.mime},
    )


async def _execute_attach(args: VideoGenerateArgs, ctx: ToolContext) -> ToolResult:
    """Show an owned, finished video to the user again as a card on this reply.

    No sandbox, no download token: the card carries the asset id and the
    client fetches a fresh signed URL when the user presses download.
    """
    from assets.agent_tools.delivery import attach_owned_asset, find_owned_ready_asset

    asset = None
    job = None
    if args.asset_id:
        asset = await find_owned_ready_asset(args.asset_id, ctx)
    if asset is None and args.job_id:
        job = await video_jobs.owned_job_any_kind(args.job_id, ctx)
        asset = await video_jobs.job_asset(job) if job else None
    if not asset or asset.status != "ready":
        return ToolResult(
            title="Asset not available",
            output="No ready asset owned by this user matches that id.",
            metadata={"error": True},
        )
    # A model can retry attachment on the next step even after await_ready
    # already delivered this clip. Reuse the job's atomic per-turn delivery.
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    if job is None and getattr(asset, "session_id", None) == ctx.session_id:
        from sqlalchemy import JSON, type_coerce
        async with get_db_session() as db:
            job = await db.scalar(select(VideoJob).where(
                VideoJob.output_asset_id == asset.id, VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id,
                VideoJob.kind == "segment", type_coerce(VideoJob.request_data, JSON)["final_clip"].as_boolean().is_(True)))
    if job and (job.request_data or {}).get("final_clip") and job.session_id == ctx.session_id:
        shown = job.status == "completed" and await video_jobs.attach_completed(job, ctx, redeliver=True)
        receipt = "final_card_shown" if shown else "final_card_pending"
        return ToolResult(title=asset.name, output=f"delivery={receipt}\nasset_id={asset.id}\nnew_generation=false",
                          metadata={"asset_id": asset.id, "attached": shown, "delivery": receipt, "error": not shown})
    result = await attach_owned_asset(
        asset,
        ctx,
        kind="video_final" if (asset.mime or "").startswith("video/") else "shared_file",
        role="final" if (asset.mime or "").startswith("video/") else "result",
        metadata={"job_id": job.id if job else None},
    )
    if not (result.metadata or {}).get("error"):
        result.output += "\nnew_generation=false\ninstruction=This action attached an existing asset; it did not generate a new video."
    if not (result.metadata or {}).get("error") and ctx.message_id:
        # The job's output is now shown: the conversation listing says so and
        # the completion sweep stops offering it (recovery attached the same
        # three clips once per wake before, 2026-10-26).
        async with get_db_session() as db:
            await db.execute(update(VideoJob).where(
                VideoJob.output_asset_id == asset.id, VideoJob.user_id == ctx.user_id,
                VideoJob.attached_message_id.is_(None),
            ).values(attached_message_id=ctx.message_id, updated_at=datetime.now(timezone.utc)))
    return result


class _UncertainShot(Exception):
    def __init__(self, job):
        self.job = job


def _direct_shot_key(key, session_id):
    match = re.fullmatch(r"(light:.+:shot[1-9]\d*)(?::retry:[1-9]\d*)?", key or "")
    if match and match[1].startswith(f"light:{session_id}:"):
        return match[1]
    return None


async def _run_rejected_submission(ctx: ToolContext, target: Any, key: str = ""):
    """Stop key/parameter retries after rejection or an uncertain RunningHub POST.

    This is scoped to the server-owned run, user, session, model and route.
    A later user turn can try again after configuration has been repaired;
    historical failures do not permanently lock a conversation.
    """
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video.providers.router import provider_route_fingerprint
    from sqlalchemy import JSON, and_, or_, type_coerce

    run_id = getattr(ctx, "run_id", "")
    if not run_id or not ctx.session_id:
        return None
    outcome = type_coerce(VideoJob.result_data, JSON)["submit_error"]["submission_outcome"].as_string()
    blocks = outcome.in_(["rejected", "ambiguous"])
    # Direct assembly assigns a separate paid operation to every storyboard slot.
    shot_key = _direct_shot_key(key, ctx.session_id)
    if shot_key:
        same_shot = or_(VideoJob.idempotency_key == shot_key,
                        VideoJob.idempotency_key.startswith(shot_key + ":retry:", autoescape=True))
        unavailable = type_coerce(VideoJob.result_data, JSON)["submit_error"]["unavailable"].as_string()
        blocks = or_(and_(outcome == "rejected", unavailable.is_not(None)),
                     and_(outcome.in_(["rejected", "ambiguous"]), same_shot))
    async with get_db_session() as db:
        return (await db.execute(select(VideoJob).where(
            VideoJob.user_id == ctx.user_id,
            VideoJob.session_id == ctx.session_id,
            VideoJob.kind == "segment",
            VideoJob.model == target.model,
            VideoJob.status == "failed",
            VideoJob.provider_task_id.is_(None),
            type_coerce(VideoJob.request_data, JSON)["submit_run_id"].as_string() == run_id,
            type_coerce(VideoJob.request_data, JSON)["provider_route_fingerprint"].as_string() == provider_route_fingerprint(target),
            blocks,
        ).order_by(VideoJob.created_at.desc()).limit(1))).scalar_one_or_none()


_RESOLUTION_ORDER = ("480p", "512p", "544p", "720p", "768p", "1080p", "2k")


def _closest_resolution(wanted: str, allowed: list[str]) -> str:
    if not allowed or wanted in allowed:
        return wanted
    rank = {name: index for index, name in enumerate(_RESOLUTION_ORDER)}
    target = rank.get(wanted, len(_RESOLUTION_ORDER))
    return min(allowed, key=lambda name: (abs(rank.get(name, 99) - target), -rank.get(name, 99)))


async def _alternative_models(failed: Any, request: dict[str, Any], input_mimes: list[str],
                              roles: tuple[str, ...], *, kind: str) -> list[dict[str, Any]]:
    """Up to two declared models that would accept this request.

    Ranked by: same resolution, a different provider route (an account or
    balance refusal usually covers its whole route, so a balance refusal skips
    that route entirely), nearest price, then registry order. Models marked
    unavailable are never offered.
    """
    from decimal import Decimal

    from billing.media import quote_generation
    from core.config import get_config
    from video.providers import router as video_providers

    config = get_config()
    failed_route = video_providers.provider_route_fingerprint(failed)
    unavailable = await _recently_unavailable_models(config)
    duration = request["duration"]
    seconds = None if duration == -1 else duration
    reference = quote_generation(failed.model, request["resolution"], seconds).credits
    ranked = []
    for index, entry in enumerate(getattr(config.video_generation, "models", None) or []):
        if entry.id == failed.model or entry.id in unavailable:
            continue
        try:
            route = video_providers.resolve_route(entry.id, config)
            same_route = video_providers.provider_route_fingerprint(route) == failed_route
            resolution = _closest_resolution(request["resolution"], list(entry.resolutions or []))
            video_providers.validate_request(
                route, resolution=resolution, ratio=request["ratio"], duration=duration,
                generate_audio=request["generate_audio"], input_mimes=input_mimes, declared=entry,
                roles=roles, prompt=request["prompt"], watermark=request["watermark"],
            )
            credits = quote_generation(entry.id, resolution, seconds).credits
        except Exception:
            continue
        if (same_route and kind == "balance") or (credits is None and route.channel == "runninghub"):
            continue
        gap = abs(credits - reference) if credits is not None and reference is not None else Decimal("Infinity")
        ranked.append(((resolution != request["resolution"], same_route, gap, index), {
            "model": entry.id, "name": entry.name or entry.id, "resolution": resolution,
            "duration": duration,
        }))
    return [item for _rank, item in sorted(ranked, key=lambda pair: pair[0])[:2]]


async def _with_unavailable_guidance(detail: dict, target: Any, request: dict[str, Any], inputs: list[Any],
                                     roles: list[str], ctx: ToolContext, *, rate_limit_retried: bool) -> dict:
    """Add what the person needs to choose: compatible alternatives and retry state."""
    detail = {**detail, "model": target.model}
    if detail.get("unavailable") == "rate_limit":
        detail["auto_retried"] = rate_limit_retried
    try:
        detail["composer_selected"] = bool(await _session_video_model_id(ctx))
        detail["alternatives"] = await _alternative_models(
            target, request, [row.mime for row in inputs], tuple(roles), kind=detail["unavailable"],
        )
    except Exception:
        log.warning("could not rank alternative video models", exc_info=True)
        detail.setdefault("alternatives", [])
    return detail


def _unavailable_lines(detail: dict) -> list[str]:
    """Ask-the-person guidance after a refusal that made the model unavailable."""
    def offer(item: dict) -> str:
        seconds = "model-chosen length" if item.get("duration") == -1 else f"{item.get('duration')}s"
        return f"{item['model']} ({item.get('name')}) {item.get('resolution')} {seconds}"

    alternatives = detail.get("alternatives") or []
    lines = ["not_charged=true (未受理，不扣费)",
             f"model_status={detail.get('model') or 'this model'} 暂不可用"]
    if detail.get("unavailable") == "rate_limit":
        lines.append("auto_retry=" + ("retried once after a short wait; still rate limited"
                                      if detail.get("auto_retried") else "not attempted"))
    lines.append("alternatives=" + ("; ".join(offer(item) for item in alternatives)
                                    if alternatives else "none of the declared models accepts this exact request"))
    choice = "switch to one of the alternatives above" if alternatives else "change the request"
    lines.append(
        "instruction=Do not retry this model in this run and never switch models silently. Ask the "
        f"person one short question: {choice}, or wait and try later. Submit nothing until they answer."
        + (" This is their composer selection, so switching means they change it in the composer."
           if detail.get("composer_selected") else "")
    )
    return lines


def _rejected_submission_result(job, detail: dict, *, blocked: bool = False) -> ToolResult:
    job_id = job.id
    ambiguous = detail.get("submission_outcome") == "ambiguous"
    unavailable = bool(detail.get("unavailable")) and not ambiguous
    lines = [f"job_id={job_id}", "status=failed",
             f"submission_outcome={detail.get('submission_outcome', 'rejected')}", detail["message"]]
    if unavailable:
        lines += _unavailable_lines(detail)
    else:
        lines.append(
            ("do_not_resubmit=true; stop this shot and report the error. Other approved shots may continue. "
             if _direct_shot_key(job.idempotency_key, job.session_id) else
             "do_not_resubmit=true; stop this assistant run and report the error. ")
            + "Do not change the prompt, model or idempotency key to retry. "
            + ("An operator must check the provider task history before a new paid attempt."
               if ambiguous else "A new user turn may retry after the configuration or request is corrected.")
        )
    return ToolResult(
        title=("Video submission needs operator review" if ambiguous else
               "Video submission blocked after rejection" if blocked else
               "Video model unavailable" if unavailable else "Video generation request rejected"),
        output="\n".join(lines),
        metadata={**detail, **_submission_flags("failed", ambiguous=ambiguous), "job_id": job_id, "status": "failed",
                  "do_not_resubmit": True, "submission_blocked": blocked},
    )


async def _execute_list(ctx: ToolContext) -> ToolResult:
    """Every generation of this conversation, oldest first, for recovery.

    A completion wake names one job. After an interrupted or failed turn the
    others were invisible: a continuation fetched one finished shot, asked
    for the storyboard again and could have paid to regenerate the rest
    (measured 2026-10-26: five shots completed upstream, one retrieved).
    """
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    if not ctx.session_id:
        return ToolResult(title="No conversation", output="jobs=0\nThis call needs a conversation.")
    async with get_db_session() as db:
        jobs = list((await db.execute(select(VideoJob).where(
            VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id,
            VideoJob.kind.in_(("segment", "render")),
        ).order_by(VideoJob.created_at.desc()).limit(_LIST_LIMIT))).scalars())
    jobs.reverse()
    if not jobs:
        return ToolResult(title="No video jobs in this conversation",
                          output="jobs=0\nNothing was generated in this conversation yet.",
                          metadata={"jobs": []})
    lines, rows = [f"jobs={len(jobs)}"], []
    for job in jobs:
        request = job.request_data if isinstance(job.request_data, dict) else {}
        asset = await video_jobs.job_asset(job) if job.status == "completed" else None
        ready = bool(asset and asset.status == "ready")
        fields = [f"job_id={job.id}", f"kind={job.kind}", f"status={job.status}"]
        fields += [f"{key}={request[key]}" for key in ("shot", "duration", "resolution", "ratio")
                   if request.get(key) not in (None, "")]
        if ready:
            fields.append(f"asset_id={asset.id}")
        shown = bool(job.attached_message_id and job.attached_message_id != video_jobs.DIRECT_CLAIM)
        fields.append(f"shown_in_chat={'true' if shown else 'false'}")
        if ready and request.get("final_clip"):
            fields.append("delivery=final_card_shown" if shown else "delivery=final_card_pending")
        if video_jobs.submission_unknown(job):
            fields.extend(["submission_outcome=ambiguous", "do_not_resubmit=true"])
        lines.append(" ".join(fields))
        lines.extend(_reuse_origin_lines(job))
        prompt = " ".join(str(job.prompt or "").split())
        if prompt:
            lines.append("  prompt=" + (prompt if len(prompt) <= _LIST_PROMPT_CHARS
                                       else prompt[:_LIST_PROMPT_CHARS - 1] + "…"))
        if job.status == "failed" and job.error:
            lines.append("  error=" + str(job.error)[:200])
        rows.append({"job_id": job.id, "status": job.status, "shot": request.get("shot"),
                     "asset_id": asset.id if ready else None, **_job_flags(job)})
    lines.append(
        "instruction=These are the real jobs of this conversation. During recovery, a completed job holds its "
        "output: show it with action=attach (asset_id) unless shown_in_chat=true (already shown; do not attach it "
        "again unless the person asks), or fetch it into the workspace with action=fetch; never resubmit a "
        "completed or still-running job. An explicit request for a fresh take is different: submit with a "
        "new idempotency_key even if the prompt/model are unchanged; if the old take is still running, "
        "also set allow_duplicate=true. Never invent a fresh-take request to recover an uncertain submission. "
        "The prompts and shot numbers are the confirmed storyboard; do not ask the person for it again.")
    return ToolResult(title=f"{len(jobs)} video job(s) in this conversation", output="\n".join(lines),
                      metadata={"jobs": rows})


def _submission_flags(status: str, *, ambiguous: bool) -> dict:
    if ambiguous:
        return {"outcome_unknown": True, "error": True, "do_not_retry": True}
    if status in _IN_FLIGHT_STATUSES:
        return {"pending": True, "do_not_retry": True}
    if status in {"failed", "cancelled"}:
        return {"error": True}
    return {}


def _job_flags(job):
    return _submission_flags(job.status, ambiguous=video_jobs.submission_unknown(job))


async def _fixed_shot_request(args: VideoGenerateArgs, ctx: ToolContext) -> VideoGenerateArgs | ToolResult:
    from agent.extensions import plugin_state
    from light.fixed_template import shot_jobs

    template = plugin_state(ctx, "video.fixed_template")
    number = template.slot_number(args.template_slot, args.shot)
    attempt = 0
    existing = (await shot_jobs(ctx, template)).get(number) if args.action == "submit" else None
    if existing:
        attempt, job = existing
        can_retry = job.status in {"failed", "cancelled"}
        if args.template_retry and template.perfect_film and job.status == "completed":
            from video import shot_review

            can_retry = (await shot_review.states(ctx, [job.id])).get(job.id) == "ready"
        if not args.template_retry or not can_retry:
            asset = await video_jobs.job_asset(job)
            attached = await video_jobs.attach_completed(job, ctx) if job.status == "completed" else False
            details = {"job_id": job.id, "shot": number, "status": job.status, "reused": True, **_job_flags(job)}
            output = "\n".join(await _tool_job_lines(job, ctx, asset, attached=attached))
            if job.status in {"failed", "cancelled"}:
                return ToolResult.failure("Existing template shot did not complete", output, "video_shot_failed", **details)
            return ToolResult(title="Using existing template shot", output=output, metadata=details)
        if video_jobs.submission_unknown(job):
            raise ValueError("The provider may have accepted this paid task. Reconcile its existing job before retrying.")
        attempt += 1
    elif args.template_retry:
        raise ValueError("This template slot has no completed review or failed attempt to retry.")

    assets = args.input_assets
    roles = template.input_roles(number)
    if roles is not None:
        if len(assets) != len(roles):
            raise ValueError(f"Template slot cut-{number} needs {len(roles)} assets in this order: {roles}.")
        assets = [asset.model_copy(update={"role": role}) for asset, role in zip(assets, roles, strict=True)]
    return args.model_copy(update={
        "shot": number, "idempotency_key": template.shot_key(number, attempt), "input_assets": assets,
    })


async def _guided_retry_source(job_id: str, ctx: ToolContext):
    """The refused shot the App's Retry authorized for this run, or None."""
    from db.base import get_db_session
    from db.models.session import Session
    from video.providers.router import retryable_safety_refusal

    if not guided_video_render(ctx):
        return None
    job = await video_jobs.owned_job(job_id, ctx, "segment")
    if not job or job.session_id != ctx.session_id or not retryable_safety_refusal(job):
        return None
    async with get_db_session() as db:
        session = await db.get(Session, ctx.session_id)
    run = ((session.light_production or {}).get("run") or {}) if session and session.user_id == ctx.user_id else {}
    return job if job.id in (run.get("retry_rejected_jobs") or ()) else None


async def _claim_guided_retry(job, ctx: ToolContext, request_data: dict) -> bool:
    """Reopen the refused job under its own key; False when another call already did."""
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from trajectory.jobs import record_job_in_tx

    async with get_db_session() as db:
        result = await db.execute(update(VideoJob).where(
            VideoJob.id == job.id, VideoJob.user_id == ctx.user_id,
            VideoJob.session_id == ctx.session_id, VideoJob.status == "failed",
            VideoJob.provider_task_id.is_(None), VideoJob.updated_at == job.updated_at,
        ).values(status="submitting", completed_at=None, error=None, result_data={},
                 request_data={**job.request_data, **request_data}, updated_at=datetime.now(timezone.utc)))
        if not result.rowcount:
            return False
        if job.output_asset_id:
            await db.execute(update(FileAsset).where(FileAsset.id == job.output_asset_id,
                FileAsset.user_id == ctx.user_id, FileAsset.status == "failed").values(status="pending"))
        await record_job_in_tx(db, await db.get(VideoJob, job.id))
        return True


async def execute_generate(args: VideoGenerateArgs, ctx: ToolContext) -> ToolResult:
    from agent.extensions import plugin_state

    template = plugin_state(ctx, "video.fixed_template")
    if (args.template_slot or args.template_retry) and (not template or args.action not in {"submit", "validate"}):
        return ToolResult.failure("Template slot unavailable", "Open the current fixed-template render.", "invalid_template_slot")
    if template and args.action in {"submit", "validate"}:
        try:
            bound = await _fixed_shot_request(args, ctx)
        except ValueError as exc:
            return ToolResult.failure("Template shot refused", str(exc), "invalid_template_shot", validation_failed=True)
        if isinstance(bound, ToolResult):
            return bound
        args = bound
    # After the slot binding: a replay keeps the refused shot's own key.
    retry_source = saved = None
    corrected_retry = False
    if args.action == "retry_rejected":
        retry_source = await _guided_retry_source(args.job_id or "", ctx)
        if retry_source is None:
            return ToolResult.failure("Video retry unavailable",
                                      "Only an explicitly retried production can resume a confirmed unaccepted shot.",
                                      "video_retry_unavailable")
        saved = retry_source.request_data or {}
        try:
            args = VideoGenerateArgs(
                action="submit", idempotency_key=retry_source.idempotency_key, model=retry_source.model,
                prompt=retry_source.prompt, duration=saved["duration"], ratio=saved["ratio"],
                resolution=saved["resolution"], generate_audio=saved["generate_audio"],
                spoken_line=saved.get("spoken_line"),
                no_speech=not saved.get("spoken_line") and "<d>" not in retry_source.prompt,
                watermark=saved["watermark"], seed=saved.get("seed"), shot=saved.get("shot"),
                input_assets=[VideoInputRef(asset_id=asset, role=role)
                              for asset, role in zip(saved["input_asset_ids"], saved["roles"], strict=True)],
            )
        except (ValueError, TypeError, KeyError):
            return ToolResult.failure("Video retry unavailable", "The stored shot request is incomplete.",
                                      "video_retry_unavailable")
    if args.action == "models":
        result = await _execute_models(ctx, args.model_scope)
        if template:
            result.output += "\nConfirmed template slots: " + json.dumps(template.slots(), ensure_ascii=False)
            result.metadata["template_slots"] = template.slots()
        return result
    if args.action == "prepare_template":
        from video.storyboard_template import prepare

        try:
            from light import video_templates
            if args.template_id.startswith(video_templates.PREFIX):
                plan = await video_templates.references(args.template_id, ctx)
                return ToolResult(title="模板参考素材", output=json.dumps(plan, ensure_ascii=False),
                                  metadata={"template_id": args.template_id})
            plan = await prepare(args.template_id, ctx)
        except Exception as exc:
            return ToolResult(title="广告模板暂不可用", output=generation.public_error(exc))
        return ToolResult(title=plan["name"], output=json.dumps(plan, ensure_ascii=False),
                          metadata={"template_id": args.template_id, "shots": len(plan["shots"])})
    if args.action == "status" and not args.job_id:
        return await _execute_list(ctx)
    if args.action == "await_ready":
        previous = []
        confirmed_slots = {}
        wait_options = {}
        if template:
            from light.fixed_template import shot_jobs

            slots = await shot_jobs(ctx, template)
            all_jobs = [job for _, job in slots.values()]
            confirmed_slots = {job.id: slot for slot, (_, job) in slots.items()}
            previous = [job for job in all_jobs if job.status in _SEGMENT_TERMINAL
                        and not (job.request_data or {}).get("background_review")]
            ids = [job.id for job in all_jobs if job not in previous]
            if not ids and not previous:
                return ToolResult.failure("No video jobs to wait for", "Submit a shot before waiting for its result.",
                                          "missing_video_jobs")
        else:
            ids = list(dict.fromkeys(args.job_ids + ([args.job_id] if args.job_id else [])))
            if not ids:
                ids = await video_ready.current_batch("segment", ctx)
                if isinstance(ids, ToolResult):
                    return ids
                wait_options["wait_all"] = True
        jobs = (await video_ready.wait_for_ready("segment", ids, ctx, wait_seconds=args.wait_seconds, **wait_options)
                if ids else [])
        if isinstance(jobs, ToolResult):
            return jobs
        jobs = previous + jobs
        from video import shot_review
        reviewed_ids = [job.id for job in jobs if (job.request_data or {}).get("background_review") and job.status == "completed"]
        reviews = await shot_review.owned(ctx, jobs=reviewed_ids) if reviewed_ids else {}
        receipts = []
        for job in jobs:
            number = confirmed_slots.get(job.id, (job.request_data or {}).get("shot"))
            receipt = {"job_id": job.id, "shot": number, "status": job.status}
            if job.status == "completed":
                shown = await video_jobs.attach_completed(job, ctx)
                receipt["shown_in_chat"] = shown
                if (job.request_data or {}).get("final_clip"):
                    receipt["delivery"] = "final_card_shown" if shown else "final_card_pending"
                receipt["asset_id"] = job.output_asset_id
                if job.id in reviews:
                    review = reviews[job.id]
                    if review.state == "ready":
                        receipt["review"] = {k: v for k, v in review.report.items() if k != "clip"}
                    else:
                        receipt["review_error"] = (review.report or {}).get("error", "Review unavailable")
            elif job.status == "submitting":
                receipt["error"] = "Submission outcome unknown; reconcile this job before any fresh take."
            else:
                receipt["error"] = job.error or job.status
                await video_ready.acknowledge_failure(job)
            if video_jobs.submission_unknown(job):
                receipt.update(submission_outcome="ambiguous", do_not_resubmit=True, outcome_unknown=True)
            receipts.append(receipt)
        received = {job.id for job in jobs}
        batch = {"jobs": receipts, "pending_job_ids": [key for key in ids if key not in received]}
        if any("error" in receipt for receipt in receipts):
            return ToolResult.failure("A shot did not complete", json.dumps(batch, ensure_ascii=False),
                                      "video_shot_failed", preserve_output=True, **batch)
        if any("review_error" in receipt for receipt in receipts):
            return ToolResult.failure("A shot review did not complete", json.dumps(batch, ensure_ascii=False),
                                      "video_shot_review_failed", preserve_output=True, **batch)
        return ToolResult(title="Shot results ready for review", output=json.dumps(batch, ensure_ascii=False, separators=(",", ":")),
                          metadata={**batch, "error": any("error" in receipt for receipt in receipts)})
    if args.action == "validate":
        return await _execute_validate(args, ctx)
    if args.action == "fetch":
        return await _execute_fetch(args, ctx)
    if args.action == "attach":
        return await _execute_attach(args, ctx)
    if args.action == "submit":
        from billing.media import InsufficientMediaCredits, hold_for_submit

        accepted_task_id = ""
        dispatched = False
        rate_limit_retried = False
        try:
            target, settings = generation.configured_target(None)
        except Exception as exc:
            return ToolResult.failure("Video generation is not configured", generation.public_error(exc),
                                      "video_not_configured")

        async def failed_submission(exc):
            log.warning("video submit/reconcile failed job_id=%s model=%s error_type=%s accepted=%s",
                        job.id, target.model, type(exc).__name__, bool(accepted_task_id))
            if isinstance(exc, video_jobs.ProviderTaskConflict):
                from video import compose_receipts
                from db.models.video_job import VideoJob
                detail = {"http_status": None, "code": "unverified_video_receipt",
                          "submission_outcome": "ambiguous", "retryable": False, "message": str(exc)}
                await compose_receipts.transition(job, conditions=(VideoJob.provider_task_id.is_(None),),
                    status="failed", completed_at=datetime.now(timezone.utc), asset_status="pending",
                    error=str(exc), result_data={"submit_error": detail, "candidate_task_id": exc.task_id})
                return _rejected_submission_result(job, detail)
            provider_task_id = accepted_task_id
            if provider_task_id:
                # The POST definitely returned a provider identity.  Keep
                # the paid task reconcilable instead of converting a local
                # persistence/transfer failure into an unrecoverable bill.
                current = await video_jobs.owned_job(job.id, ctx, "segment")
                if current and current.status != "completed":
                    await video_jobs.update_job(
                        job.id,
                        provider_task_id=provider_task_id,
                        status="in_progress",
                        attempt=max(1, current.attempt or 0),
                        error=("Provider task accepted; local reconciliation pending. " + generation.public_error(exc)),
                    )
                    current = await video_jobs.owned_job(job.id, ctx, "segment")
                if current:
                    current_asset = await video_jobs.job_asset(current)
                    return ToolResult(
                        title=(
                            "Video segment ready"
                            if current.status == "completed"
                            else "Video generation accepted; reconciliation pending"
                        ),
                        output="\n".join(await _tool_job_lines(current, ctx, current_asset)),
                        metadata={
                            "job_id": current.id,
                            "status": current.status, **_job_flags(current),
                            "retry_after_seconds": 5,
                        },
                    )
            rejection = video_providers.submission_rejection(exc, channel=getattr(target, "channel", None))
            candidate = video_providers.rate_limit_task_id(exc, channel=getattr(target, "channel", "ark"))
            if candidate and dispatched:
                # The provider named a task but never proved it belongs to this POST.
                # Only operator reconciliation can promote the hint to an owned identity.
                rejection = {"http_status": 429, "code": "unverified_video_receipt",
                             "submission_outcome": "ambiguous", "retryable": False,
                             "message": "Provider receipt requires verification before this task can be delivered."}
            if rejection is None and getattr(target, "channel", "ark") == "runninghub" and dispatched:
                rejection = {
                    "http_status": None, "code": "runninghub_ambiguous_submit",
                    "submission_outcome": "ambiguous", "retryable": False,
                    "message": "RunningHub 提交结果未确认，可能已创建付费任务；请核对渠道任务记录，勿自动重复提交。",
                }
            if rejection is not None and dispatched:
                if rejection.get("unavailable") and rejection.get("submission_outcome") == "rejected":
                    rejection = await _with_unavailable_guidance(
                        rejection, target, approved, inputs, roles, ctx,
                        rate_limit_retried=rate_limit_retried,
                    )
                log.warning(
                    "video submit rejected job_id=%s model=%s status=%s code=%s provider_request_id=%s",
                    job.id, target.model, rejection["http_status"], rejection["code"],
                    rejection.get("provider_request_id", "unavailable"),
                )
                # The stored submit_error is what blocks a same-model retry
                # in this run and marks the model in action="models".
                await video_jobs.update_job(
                    job.id, status="failed", error=rejection["message"],
                    result_data={"submit_error": rejection, **({"candidate_task_id": candidate} if candidate else {})},
                    completed_at=datetime.now(timezone.utc),
                )
                await video_jobs.mark_asset(job.output_asset_id, status="failed")
                return _rejected_submission_result(job, rejection)
            await video_jobs.update_job(
                job.id,
                status="failed",
                error=(("Submission outcome may be ambiguous; do not automatically submit a second paid task. "
                        if dispatched else "") + generation.public_error(exc)),
                result_data={"submit_error": {"submission_outcome": "ambiguous" if dispatched
                                               else "not_sent", "message": generation.public_error(exc)}},
                completed_at=datetime.now(timezone.utc),
            )
            await video_jobs.mark_asset(job.output_asset_id, status="failed")
            if dispatched:
                return ToolResult(
                    title="Video generation submit failed",
                    output=(
                        f"job_id={job.id}\nstatus=failed\nsubmission_outcome=ambiguous\n"
                        f"{generation.public_error(exc)}\n"
                        "instruction=The provider may have accepted this paid task. Do not "
                        "resubmit or switch to another model without asking the person."
                    ),
                    metadata={"job_id": job.id, "status": "failed", "error": True,
                              "failure_code": "video_submit_outcome_unknown", "outcome_unknown": True, "do_not_retry": True,
                              "submission_outcome": "ambiguous", "do_not_resubmit": True},
                )
            code = "video_submission_refused" if isinstance(exc, _RequestError) else "video_submission_failed"
            return ToolResult.failure("Video generation submit failed", generation.public_error(exc), code,
                                      validation_failed=isinstance(exc, _RequestError))

        try:
            approved = await _resolve_open_submission(args, ctx)
            if retry_source:
                if approved["prompt"] != retry_source.prompt:
                    # The old request was definitively rejected. A corrected native prompt
                    # is a different payload and must never reuse its provider key.
                    key = retry_source.idempotency_key
                    base, _, number = key.rpartition(":retry:")
                    next_key = f"{base}:retry:{int(number) + 1}" if base and number.isdigit() else key + ":retry:1"
                    args = args.model_copy(update={"idempotency_key": next_key})
                    approved = await _resolve_open_submission(args, ctx)
                    corrected_retry = True
                else:
                    approved.update(spoken_line=saved.get("spoken_line"),
                                    output_language=saved.get("output_language"), model=retry_source.model)
            admitted = await video_jobs.existing_job_for_key(ctx, "segment", args.idempotency_key or "")
            if admitted is None or (retry_source and not corrected_retry):
                # A replayed refusal is a new paid submission under its old key.
                await _check_submit_budget(ctx)
            elif admitted.session_id == (ctx.session_id or None) and video_jobs.submission_unknown(admitted):
                raise _UncertainShot(admitted)
            prompt = approved["prompt"]
            resolution = approved["resolution"]
            ratio = approved["ratio"]
            duration = approved["duration"]
            generate_audio = approved["generate_audio"]
            watermark = approved["watermark"]
            if approved.get("model"):
                # Per-segment model override routes to its own channel.
                target, settings = generation.configured_target(approved["model"])
            # A marketing-autopilot run fixes model/resolution and owns the budget:
            # enforce both here so a paid submit can never drift from the template.
            from autopilot import ledger as _autopilot
            from billing.partner import quote_generation_for_session as _quote_generation

            _autopilot.check_lock(ctx.session_id, model_id=target.model, resolution=resolution)
            _quote = await _quote_generation(ctx.session_id, target.model, resolution, None if duration == -1 else duration)
            if _quote.snapshot.get("partner") and _quote.credits is None:
                raise _RequestError(f"This resolution is not offered by your tariff tier: {_quote.snapshot.get('reason')}")
            if getattr(target, "channel", "ark") == "runninghub" and _quote.credits is None:
                raise _RequestError("RunningHub video has no verified price for these parameters; no paid request was submitted")
            if getattr(target, "channel", "ark") == "jusuanhub" and _quote.credits is None:
                raise _RequestError("星海云 H3 尚未配置此规格的积分价格，当前请求未提交。")
            rejected = await _run_rejected_submission(ctx, target, args.idempotency_key or "")
            if rejected is not None:
                return _rejected_submission_result(
                    rejected, rejected.result_data["submit_error"], blocked=True
                )
            seed = approved.get("seed")
            if ratio not in _RATIOS:
                raise RuntimeError(f"unsupported ratio: {ratio}")
            inputs, roles = await _resolve_open_inputs(approved["input_assets"], ctx)
            from core.oss import get_oss
            from video.providers import router as video_providers


            provider_image_keys = await _prepare_provider_inputs(
                target, approved, inputs, roles, ctx, save_copies=True,
            )
            _autopilot.guard_paid_step(ctx.session_id, kind="generation", credits=_quote.credits if _quote.credits is not None else 0,
                                       note=f"{target.model} {resolution} {duration}s")
            channel = getattr(target, "channel", "ark")
            refs = _presigned_provider_refs(
                inputs,
                input_url_ttl_seconds=settings.provider_input_url_ttl_seconds,
                roles=roles,
                **({"provider_image_keys": provider_image_keys} if provider_image_keys else {}),
            )
            if channel == "comfyui":
                for ref, row in zip(refs, inputs, strict=True):
                    ref.update(object_key=row.oss_key, mime=row.mime)
            h3_options = {key: approved[key] for key in ("h3_profile", "poster_motion_region")
                          if approved.get(key) is not None}
            request_data = {
                "submit_run_id": getattr(ctx, "run_id", ""),
                "roles": list(roles),
                # Which shot this is, so the chat can order concurrent results
                # by script position rather than by whichever finished first.
                "shot": approved.get("shot"),
                **({"output_language": approved["output_language"]} if approved.get("output_language") else {}),
                "seed": seed,
                "input_asset_ids": [row.id for row in inputs],
                "provider_wire_format": target.wire_format,
                "provider_route_fingerprint": (
                    video_providers.provider_route_fingerprint(target)
                ),
                "resolution": resolution,
                "ratio": ratio,
                "duration": duration,
                "generate_audio": generate_audio,
                "watermark": watermark,
                **h3_options,
            }
            if approved.get("spoken_line"):
                # What the take must say, for the transcript comparison later.
                request_data["spoken_line"] = approved["spoken_line"]
            if _quote.credits is not None:
                # What this job holds against the workspace balance until it
                # settles (billing.media.hold_for_submit). Not the charge itself.
                request_data["balance_hold"] = str(_quote.credits)
                # The actual job owns this quote, so a rates (or tariff) update
                # during a long-running generation cannot change its charge.
                request_data["billing_quote"] = {
                    "model_id": _quote.model_id, "tier": _quote.tier,
                    "quantity": _quote.minutes_billed, "credits": str(_quote.credits),
                    "snapshot": _quote.snapshot,
                }
            # The route fingerprint is recovery metadata, not a logical input.
            # Excluding it preserves the pre-fingerprint idempotency hash during
            # rolling upgrades and credential rotation; an existing job is
            # reused, then its status/cancel path applies the route guard.
            logical_request_data = {
                key: value
                for key, value in request_data.items()
                if key not in {"provider_route_fingerprint", "submit_run_id", "billing_quote", "balance_hold"}
            }
            request_hash = video_jobs.content_hash(
                {
                    "kind": "segment",
                    "model": target.model,
                    "prompt": prompt,
                    "request_data": logical_request_data,
                }
            )
            # Delivery intent is local job metadata. Retrying a paid request reuses
            # its original receipt, including its originally agreed presentation.
            if args.final_clip:
                request_data["final_clip"] = True
            if args.no_speech:
                # Editorial intent belongs to the reserved take, not the provider payload or its hash.
                request_data["no_speech"] = True
            prompt_hash = None
            if getattr(settings, "dedupe", False):
                input_digests = await _input_content_digests(inputs, get_oss())
                if input_digests is not None:
                    prompt_hash = video_providers.compute_prompt_hash(
                        prompt=prompt,
                        model_type=getattr(target, "model_type", "seedance"),
                        model_name=target.model,
                        duration=duration,
                        ratio=ratio,
                        resolution=resolution,
                        inputs=input_digests,
                        extra_params={
                            "generate_audio": generate_audio,
                            "watermark": watermark,
                            # A different seed or a reference used as a last
                            # frame instead of a plain reference produces a
                            # different video; neither may collide in reuse.
                            "seed": seed,
                            "roles": list(roles),
                            **h3_options,
                        },
                    )
            if retry_source:
                if (getattr(target, "channel", None) != "jusuanhub"
                        or saved.get("provider_route_fingerprint") != request_data["provider_route_fingerprint"]
                        or (not corrected_retry and (admitted is None or admitted.id != retry_source.id
                                                     or retry_source.request_hash != request_hash))):
                    raise _RequestError("This shot's original request or provider route no longer matches. No video was submitted.")
                if corrected_retry:
                    retry_source = None  # normal idempotent admission under the corrected key
            # Same-key reconciliation takes precedence over a different take
            # still running with identical content (possibly in another chat).
            if template and admitted and admitted.session_id != (ctx.session_id or None):
                raise _RequestError("This template slot belongs to a different conversation.")
            if admitted is None and ctx.run_id:
                earlier = await video_jobs.interrupted_batch_generations(ctx, request_hash)
                if earlier:
                    return _existing_video_receipt(earlier)
            if (
                prompt_hash
                and admitted is None
                and not args.allow_duplicate
                and getattr(settings, "refuse_duplicate_in_flight", True)
            ):
                running = await _in_flight_duplicate(
                    prompt_hash, ctx, exclude_key=args.idempotency_key or ""
                )
                if running is not None:
                    return ToolResult(
                        title="An identical generation is already running",
                        output=(
                            f"job_id={running.id}\nstatus={running.status}\n"
                            "This exact request (same prompt, model, parameters and inputs) "
                            "is already in flight, so submitting again would pay twice. "
                            "Wait on that job_id, or pass allow_duplicate=true if a second "
                            "take is genuinely wanted."
                        ),
                        metadata={
                            "job_id": running.id,
                            "status": running.status, **_job_flags(running),
                            "duplicate_in_flight": True,
                        },
                    )
            # The /v1 credit cap counts this job in flight from its row, so the
            # check and the row write happen under one per-session lock: the
            # other shots of this round, submitted concurrently, wait here and
            # then see this one's quote. An idempotent re-submit was admitted
            # when its row was created and is not charged against the cap again.
            from billing import credit_cap as _credit_cap

            # Same for the workspace balance: generation is charged when the
            # job finishes, so concurrent shots are admitted one at a time
            # against balance minus what is already in flight.
            # A replayed refusal held nothing when it failed, so it is admitted afresh.
            reused = admitted is not None and retry_source is None
            async with hold_for_submit(ctx.session_id, credits=_quote.credits, step="视频生成",
                                       already_admitted=reused), \
                    _credit_cap.reserve(ctx.session_id, step="generation", credits=_quote.credits,
                                        note=f"{target.model} {resolution} {duration}s",
                                        already_admitted=reused):
                job, asset, created = await video_jobs.create_pending_job(
                    ctx=ctx,
                    kind="segment",
                    idempotency_key=args.idempotency_key or "",
                    model=target.model,
                    prompt=prompt,
                    request_data=request_data,
                    filename=None,
                    request_hash=request_hash,
                    prompt_hash=prompt_hash,
                    transient=transient_output(ctx),
                )
                if retry_source and not created:
                    created = await _claim_guided_retry(retry_source, ctx, request_data)
                    job = await video_jobs.owned_job(job.id, ctx, "segment")
                    asset = await video_jobs.job_asset(job)
            if not created:
                attached = await video_jobs.attach_completed(job, ctx) if job.status == "completed" else False
                lines = await _tool_job_lines(job, ctx, asset, attached=attached)
                ambiguous_submit = video_jobs.submission_unknown(job)
                if ambiguous_submit:
                    lines.extend(
                        [
                            "recovery=ambiguous_submit_without_provider_task_id",
                            "instruction=do_not_resubmit; reconcile this job with the provider before creating a revision",
                        ]
                    )
                return ToolResult(
                    title=(
                        "Existing video submission needs operator review"
                        if ambiguous_submit
                        else "Existing video generation job"
                    ),
                    output="\n".join(lines),
                    metadata={
                        "job_id": job.id,
                        "status": job.status,
                        "idempotent_reuse": True, **_job_flags(job),
                        "ambiguous_submit": ambiguous_submit,
                    },
                )

            # A new key denotes a new take, including identical prompts. Only
            # same-key retries return existing work above. Content similarity
            # must never silently replace a paid generation with an old clip.


            pool_prompt = None
            if getattr(target, "comfy_workers", ()):
                from video.providers.comfy_pool import NoAvailableWorker, reserve
                try:
                    target, pool_prompt = await reserve(target, job.id)
                except NoAvailableWorker as exc:
                    await video_jobs.update_job(job.id, status="failed", error=str(exc), completed_at=datetime.now(timezone.utc))
                    await video_jobs.mark_asset(job.output_asset_id, status="failed")
                    return ToolResult(title="视频执行机暂不可用", output=str(exc),
                                      metadata={"job_id": job.id, "status": "failed", "submission_outcome": "not_sent", "error": True})

            submit_path, payload = generation.build_request(
                target, prompt=prompt, refs=refs, resolution=resolution, ratio=ratio, duration=duration,
                generate_audio=generate_audio, watermark=watermark, seed=seed, **h3_options,
            )

            if pool_prompt:
                payload["comfy_prompt_id"] = pool_prompt

            async def record_pool_dispatch(task_id):
                persisted = await video_jobs.update_job(job.id, expected_statuses={"submitting", "queued"},
                                              provider_task_id=task_id, status="queued", attempt=1,
                                              started_at=datetime.now(timezone.utc))
                if not persisted:
                    raise RuntimeError("ComfyUI 作业已变更，停止本次提交。")

            async def send_once():
                nonlocal dispatched
                dispatched = True
                return await generation.dispatch(target, submit_path, payload, job_id=job.id,
                                                 before_post=record_pool_dispatch if pool_prompt else None)

            async def submit_and_persist_provider_identity():
                nonlocal accepted_task_id, rate_limit_retried
                from trajectory.capture import retain_derived_media_inputs, service_scope
                retained_media = {}
                asset_urls = {}
                for ref, row in zip(refs, inputs):
                    url = ref["url"]
                    if row.id in provider_image_keys:
                        retained_media.update(await retain_derived_media_inputs(ctx, [url], row.id))
                    if url not in retained_media:
                        asset_urls[url] = row.id
                async with service_scope(ctx, job=job,
                        asset_urls=asset_urls, **({"retained_media": retained_media} if retained_media else {})):
                    for attempt in range(2):
                        try:
                            submitted = await send_once()
                            break
                        except Exception as exc:
                            delay = video_providers.submission_retry_delay(exc, channel=channel)
                            if attempt or delay is None:
                                raise
                            rate_limit_retried = exc.response.status_code == 429
                            log.info("video submission refused job_id=%s model=%s status=%s; one retry in %.1fs",
                                     job.id, target.model, exc.response.status_code, delay)
                            await asyncio.sleep(delay)
                # Retain the accepted identity even if its first DB write fails.
                accepted_task_id = generation.adapter_for(target).extract_task_id(target, submitted)
                submitted_state = generation.provider_state(submitted, target)
                # A provider may return a terminal state from the initial POST. In
                # our state machine, "completed" means the output is already safe
                # in OSS, so retain an in-progress state until finalization wins
                # the database claim and completes that transfer.
                stored_state = "in_progress" if submitted_state == "completed" else submitted_state
                terminal = (generation.provider_failure(target, submitted, stored_state, getattr(job, "result_data", None))
                            if stored_state in {"failed", "cancelled"} else {"error": None})
                await video_jobs.update_job(
                    job.id,
                    provider_task_id=accepted_task_id,
                    status=stored_state,
                    attempt=1,
                    started_at=datetime.now(timezone.utc),
                    **terminal,
                )
                return submitted, submitted_state

            async def dispatch_and_record():
                try:
                    return await submit_and_persist_provider_identity()
                except (RunRevoked, QuestionSuspended):
                    raise
                except Exception as exc:
                    return await failed_submission(exc)

            try:
                await ctx.update_output(f"Submitting the asynchronous {target.model} video task…")
            except asyncio.CancelledError:
                # The paid request has not started. Release its reservation without dispatch.
                from video.compose_receipts import transition
                await video_jobs.finish_paid_submission(transition(job, status="cancelled", asset_status="failed",
                    error="not submitted: turn interrupted", completed_at=datetime.now(timezone.utc),
                    result_data={"submit_error": {"submission_outcome": "not_sent"}}))
                raise
            receipt = await video_jobs.finish_paid_submission(dispatch_and_record())
            if isinstance(receipt, ToolResult):
                return receipt
            response, state = receipt
            job = await video_jobs.owned_job(job.id, ctx, "segment")
            attached = False
            if state == "completed":
                await ctx.update_output("Provider completed; copying the video to OSS…")
                job = await video_jobs.finalize_segment(job, response, ctx, settings, target)
                asset = await video_jobs.job_asset(job)
                attached = await video_jobs.attach_completed(job, ctx)
            elif state in {"failed", "cancelled"}:
                await video_jobs.mark_asset(job.output_asset_id, status="failed")
                job = await video_jobs.owned_job(job.id, ctx, "segment")
            lines = await _tool_job_lines(job, ctx, asset, attached=attached)
            if video_ready.managed(job) and job.status not in _SEGMENT_TERMINAL:
                video_ready.watch(job)
                if not (job.request_data or {}).get("background_review"):
                    if (job.request_data or {}).get("final_clip"):
                        lines.append("background=true; await_ready(job_id) delivers the final playable card.")
                    else:
                        lines.append("background=true; submit other ready shots and check completed assets. When blocked use await_ready() once for the current batch.")
            if approved.get("dropped"):
                # Degrading must stay visible: a caller who asked for a seed
                # deserves to know it was not honoured, even though the shot
                # itself is exactly what they asked for.
                lines.append(f"dropped={'; '.join(approved['dropped'])}")
            workspace_path = await video_jobs.try_materialize(job, ctx)
            if workspace_path:
                lines.append(f"workspace_path={workspace_path}")
            metadata = {
                "job_id": job.id, "status": job.status,
                "asset_id": asset.id if asset and asset.status == "ready" else None,
                **_job_flags(job), "workspace_path": workspace_path, "retry_after_seconds": 5,
            }
            if job.status in {"failed", "cancelled"}:
                code = (job.result_data or {}).get("failure_code") or "video_shot_failed"
                return ToolResult.failure("Video generation did not complete", "\n".join(lines), code, **metadata)
            return ToolResult(title="Video ready" if job.status == "completed" else "Video generation submitted",
                              output="\n".join(lines), metadata=metadata)
        except InsufficientMediaCredits as exc:
            return ToolResult(
                title="积分不足，视频未提交",
                output=(
                    f"{exc.code}: {exc}\n"
                    "保留已完成的片段和已提交的任务。停止原样重试，只和用户确认剩余片段如何继续，"
                    "例如补足积分、缩短时长或选择用户同意且余额可覆盖的档位。"
                ),
                metadata={
                    "error": True,
                    "failure_code": exc.code,
                    "submission_outcome": "not_sent",
                    "do_not_resubmit": True,
                    "shot": approved.get("shot"),
                    "required_credits": str(exc.required) if exc.required is not None else None,
                    "available_credits": str(exc.available),
                    "shortfall_credits": str(exc.shortfall) if exc.shortfall is not None else None,
                },
            )
        except _UncertainShot as exc:
            prior = exc.job
            message = prior.error or "Provider acceptance has not been confirmed."
            return ToolResult(title="Existing shot needs reconciliation",
                              output=f"job_id={prior.id}\nsubmission_outcome=ambiguous\n{message}\n"
                                     "Do not submit another take. Verify the provider receipt or reuse an approved asset.",
                              metadata={"job_id": prior.id, "status": prior.status, "submission_outcome": "ambiguous",
                                        "do_not_resubmit": True, "idempotent_reuse": True, **_job_flags(prior)})
        except QuestionSuspended:
            # The switch card was filed before any job existed; the call waits for it.
            raise
        except RunRevoked as exc:
            if "job" in locals() and created:
                # A refused dispatch never reached the provider: close the job.
                await video_jobs.close_refused_submit(job.id, exc)
            raise
        except Exception as exc:
            if "job" in locals() and created:
                return await failed_submission(exc)
            code = "video_submission_refused" if isinstance(exc, _RequestError) else "video_submission_failed"
            return ToolResult.failure("Video generation submit failed", generation.public_error(exc), code,
                                      validation_failed=isinstance(exc, _RequestError))

    job = await video_jobs.owned_job(args.job_id or "", ctx, "segment")
    if not job:
        return ToolResult.failure("Video job not found", "No owned segment job has that job_id.", "video_job_not_found")
    if args.action == "cancel" and video_jobs.submission_unknown(job):
        return ToolResult(title="Video submission needs reconciliation",
                          output=f"job_id={job.id}\nThe provider has not confirmed acceptance or cancellation.",
                          metadata={"job_id": job.id, "status": job.status, "submission_outcome": "ambiguous",
                                    "do_not_resubmit": True, **_job_flags(job)})
    if args.action == "cancel" and job.status in _SEGMENT_TERMINAL:
        asset = await video_jobs.job_asset(job)
        return ToolResult(
            title="Video generation already finished",
            output="\n".join(await _tool_job_lines(job, ctx, asset)),
            metadata={"job_id": job.id, "status": job.status},
        )
    if args.action == "cancel" and job.status == "finalizing":
        return ToolResult(
            title="Video finalization in progress",
            output="The provider task has completed and its output is being secured in OSS; it can no longer be cancelled.",
            metadata={"job_id": job.id, "status": job.status},
        )

    provider_route_required = job.status not in _SEGMENT_TERMINAL | {"finalizing"}
    recover_stale_finalization = (
        args.action != "cancel" and _stale_finalization_needs_provider(job)
    )
    if recover_stale_finalization:
        provider_route_required = True
    target = None
    settings = None
    route_block_reason = None
    try:
        # Controls always resolve from the persisted model. The deployment's
        # current default is not evidence of the route that owns this task.
        target, settings, route_block_reason = generation.route_for_job(job)
    except Exception:
        route_block_reason = "provider_route_unavailable"
    if job.provider_task_id and provider_route_required and route_block_reason:
        # The current endpoint/account has no authority to answer for this paid
        # task. Leave the durable job untouched for its original route.
        return await _provider_route_blocked_result(job, reason=route_block_reason)
    poll_interval_seconds = float(getattr(settings, "poll_interval_seconds", 5))
    if args.action == "cancel":
        if job.provider_task_id and job.status != "transfer_failed":
            try:
                from trajectory.capture import service_scope
                async with service_scope(ctx, job=job):
                    await generation.provider_cancel(target, job.provider_task_id)
            except Exception as exc:
                return ToolResult(title="Video cancellation failed", output=generation.public_error(exc), metadata={"error": True})
        cancel_note = (
            "cancelled locally; the gateway channel has no upstream cancel and the provider task may still complete"
            if getattr(target, "channel", "ark") != "ark"
            else "cancelled"
        )
        await video_jobs.update_job(
            job.id, status="cancelled", completed_at=datetime.now(timezone.utc), error=cancel_note
        )
        await video_jobs.mark_asset(job.output_asset_id, status="failed")
        job = await video_jobs.owned_job(job.id, ctx, "segment")
        return ToolResult(title="Video generation cancelled", output="\n".join(await _tool_job_lines(job, ctx)))

    is_wait = args.action == "wait"
    wait_seconds = video_ready.SHORT_WAIT_SECONDS if args.wait_seconds is None else args.wait_seconds
    deadline = asyncio.get_running_loop().time() + (wait_seconds if is_wait else 0)
    version = video_jobs.job_snapshot_version(job)
    timed_out = False
    while job.status not in _SEGMENT_TERMINAL:
        if job.status == "transfer_failed" and transfer.exhausted(getattr(job, "result_data", None)):
            job = await video_jobs.stop_exhausted_transfer(job)
            if job.status in _SEGMENT_TERMINAL:
                break
        if is_wait and args.after_version and version > args.after_version:
            break
        if job.status == "finalizing":
            finalization = _SEGMENT_FINALIZATION_TASKS.get(job.id)
            # This decision is frozen before the route guard. Do not promote a
            # previously young/tracked finalization to provider recovery later
            # in the same call: the clock may cross the threshold, or a task's
            # done callback may remove it, after the guard has already passed.
            if recover_stale_finalization:
                await video_jobs.update_job(
                    job.id,
                    status="transfer_failed",
                    error="recovering a stale OSS finalization",
                )
                job = await video_jobs.owned_job(job.id, ctx, "segment")
                version = video_jobs.job_snapshot_version(job)
                continue
            if not is_wait:
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                timed_out = True
                break
            await ctx.update_output("Provider completed; securing the video in OSS…")
            try:
                if finalization is not None:
                    job = await asyncio.wait_for(
                        asyncio.shield(finalization), timeout=remaining
                    )
                else:
                    await asyncio.sleep(min(poll_interval_seconds, remaining))
                    job = await video_jobs.owned_job(job.id, ctx, "segment")
            except Exception as exc:
                if _is_timeout_error(exc):
                    timed_out = True
                    job = await video_jobs.owned_job(job.id, ctx, "segment")
                    break
                return ToolResult(
                    title="Video status check failed", output=generation.public_error(exc)
                )
            version = video_jobs.job_snapshot_version(job)
            continue
        if not job.provider_task_id:
            break
        if transfer.retry_after(job):
            break
        if route_block_reason:
            # A locally tracked finalization may legitimately be allowed to run
            # despite a route mismatch, then return transfer_failed. Re-check
            # the frozen route verdict immediately next to the provider probe
            # so that state transition cannot bypass the initial guard.
            return await _provider_route_blocked_result(
                job,
                reason=route_block_reason,
            )
        try:
            from trajectory.capture import service_scope
            async with service_scope(ctx, job=job):
                if is_wait:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        timed_out = True
                        break
                    data = await asyncio.wait_for(generation.job_provider_status(target, job), timeout=remaining)
                else:
                    data = await generation.job_provider_status(target, job)
            state = generation.provider_state(data, target)
            if state == "completed":
                await ctx.update_output("Provider completed; copying the video to OSS…")
                finalization = _start_segment_finalization(
                    job, data, ctx, settings, target
                )
                if is_wait:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        timed_out = True
                        job = await video_jobs.owned_job(job.id, ctx, "segment")
                        break
                    job = await asyncio.wait_for(
                        asyncio.shield(finalization), timeout=remaining
                    )
                else:
                    job = await asyncio.shield(finalization)
            elif state in {"failed", "cancelled"}:
                await video_jobs.update_job(
                    job.id,
                    status=state,
                    **generation.provider_failure(target, data, state, getattr(job, "result_data", None)),
                )
                await video_jobs.mark_asset(job.output_asset_id, status="failed")
                job = await video_jobs.owned_job(job.id, ctx, "segment")
            else:
                if state != job.status or getattr(job, "error", None):
                    await video_jobs.update_job(job.id, status=state, error=None)
                    job = await video_jobs.owned_job(job.id, ctx, "segment")
            version = video_jobs.job_snapshot_version(job)
        except Exception as exc:
            if is_wait and _is_timeout_error(exc):
                timed_out = True
                job = await video_jobs.owned_job(job.id, ctx, "segment")
                break
            return ToolResult.failure("Video status check failed", generation.public_error(exc), "video_status_failed")
        if not is_wait or job.status in _SEGMENT_TERMINAL:
            break
        if args.after_version and version > args.after_version:
            break
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            timed_out = True
            break
        await ctx.update_output(f"Video is {job.status}; waiting for the provider…")
        await asyncio.sleep(min(poll_interval_seconds, remaining))

    asset = await video_jobs.job_asset(job)
    workspace_path = None
    if job.status == "failed":
        await video_ready.acknowledge_failure(job)
    if job.status == "completed":
        attached = await video_jobs.attach_completed(job, ctx)
        job = await video_jobs.owned_job(job.id, ctx, "segment")
        workspace_path = await video_jobs.try_materialize(job, ctx)
        title = "Video ready"
    else:
        attached = False
        title = (
            "Video submission needs operator review"
            if job.status == "submitting" and not job.provider_task_id
            else "Video generation status"
        )
    transfer_delay = transfer.retry_after(job)
    retry_delay = transfer_delay or round(poll_interval_seconds)
    lines = await _tool_job_lines(job, ctx, asset, retry_after=retry_delay, attached=attached)
    if workspace_path:
        lines.append(f"workspace_path={workspace_path}")
    version = video_jobs.job_snapshot_version(job)
    still_running = job.status not in _SEGMENT_TERMINAL
    lines.append(f"version={version}")
    polling_paused = bool(
        is_wait
        and still_running
        and args.wait_iteration >= _MAX_INLINE_GENERATION_WAITS
    )
    if transfer_delay:
        polling_paused = True
        title = "Video transfer waiting to retry"
        lines.extend([
            "still_running=true", "polling_paused=true",
            f"next_check_after_seconds={transfer_delay}",
            "instruction=the video is generated; storage transfer will retry automatically. "
            "Report the transfer delay and stop polling in this run. Do not resubmit the paid generation.",
        ])
    elif polling_paused:
        title = "Video still processing"
        lines.extend(
            [
                "still_running=true",
                "polling_paused=true",
                f"next_check_after_seconds={_DEFERRED_PROVIDER_RECHECK_SECONDS}",
                (
                    "instruction=stop this assistant run now and report that the durable "
                    "provider task is still processing; do not call video_generate again "
                    "in this run, do not cancel, and do not resubmit; resume this exact "
                    "job_id in a later turn"
                ),
            ]
        )
    elif still_running:
        lines.extend(
            [
                "still_running=true",
                (
                    f"next_wait_after_version={version} "
                    f"next_wait_iteration={args.wait_iteration + 1}"
                ),
            ]
        )
    ambiguous_submit = video_jobs.submission_unknown(job)
    if ambiguous_submit:
        lines.extend(
            [
                "recovery=ambiguous_submit_without_provider_task_id",
                "instruction=do_not_resubmit; reconcile this job with the provider before creating a revision",
            ]
        )
    metadata = {
        "job_id": job.id,
        "status": job.status,
        "asset_id": asset.id if asset and asset.status == "ready" else None,
        "attached": attached,
        "ambiguous_submit": ambiguous_submit,
        **({"submission_outcome": "ambiguous", "do_not_resubmit": True, **_job_flags(job)} if ambiguous_submit else {}),
        "still_running": still_running,
        "timed_out": timed_out,
        "version": version,
        "retry_after_seconds": retry_delay,
    }
    if workspace_path:
        metadata["workspace_path"] = workspace_path
    if polling_paused:
        metadata.update(
            {
                "polling_paused": True,
                "next_check_after_seconds": transfer_delay or _DEFERRED_PROVIDER_RECHECK_SECONDS,
                "do_not_resubmit": True,
            }
        )
    if job.status in {"failed", "cancelled"}:
        code = (getattr(job, "result_data", None) or {}).get("failure_code") or "video_shot_failed"
        return ToolResult.failure(title, "\n".join(lines), code, **metadata)
    return ToolResult(
        title=title,
        output="\n".join(lines),
        metadata=metadata,
    )


def _transcription_lines(job, *, credits: str | None = None) -> list[str]:
    lines = [f"job_id={job.id}", f"status={job.status}"]
    result = job.result_data or {}
    transcript = result.get("transcript") if isinstance(result.get("transcript"), dict) else {}
    if transcript:
        lines.append(f"transcript={transcript.get('text') or ''}")
        if transcript.get("duration_ms"):
            lines.append(f"duration_ms={transcript['duration_ms']}")
        for field in ("sentences", "words"):
            if transcript.get(field):
                lines.append(field + "=" + json.dumps(transcript[field], ensure_ascii=False))
    if credits is not None:
        from billing.media import billing_status_lines

        lines.append(f"credits={credits}")
        lines += billing_status_lines()
    source = (job.request_data or {}).get("source_asset_id")
    if source:
        lines.append(f"source_asset_id={source}")
    if job.error:
        lines.append(f"error={job.error}")
    return lines


async def _tool_transcription_lines(job, ctx: ToolContext) -> list[str]:
    from billing.denomination import ONE, present_tool_credits

    credits = await present_tool_credits((job.result_data or {}).get("credits"), ctx.session_id,
                                        usage_key=f"transcribe:{job.id}", recorded_ratio=ONE)
    return _transcription_lines(job, credits=credits)


async def _speech_language(explicit: str | None, user_id: str | None) -> str:
    """The language the recogniser is told to expect: the caller's, else the user's interface language."""
    if explicit:
        return explicit
    from core.ui_language import speech_language, stored_ui_language
    return speech_language(await stored_ui_language(user_id))


async def _reserve_automatic_transcription(ctx: ToolContext, source, model: str, *, facts: dict | None = None) -> None:
    from autopilot import ledger
    from billing.media import quote_transcription

    if ledger.get(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id) is None:
        return
    ledger.require_running(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id)
    if facts is None:
        facts = getattr(source, "meta", None) or {}
        if not facts.get("duration_sec") and source.mime.startswith("video/"):
            from video.media_probe import ensure_meta
            facts = await ensure_meta(source.id, user_id=ctx.user_id) or {}
    try:
        duration = float(facts.get("duration_sec") or 0)
    except (TypeError, ValueError):
        duration = 0
    if duration <= 0 or not math.isfinite(duration):
        raise _RequestError("自动运营无法预留转写预算：未能确定素材时长。")
    price = quote_transcription(model, duration)
    if price.credits is None:
        raise _RequestError("自动运营无法预留转写预算：转写模型缺少可用报价。")
    ledger.guard_paid_step(ctx.session_id, kind="transcription", credits=price.credits)


async def execute_transcribe(args: VideoTranscribeArgs, ctx: ToolContext) -> ToolResult:
    """Transcribe an owned audio/video asset directly, without sandbox extraction."""
    from autopilot import ledger

    if args.action in {"submit", "retry"}:
        try:
            ledger.require_running(ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id)
        except ledger.BudgetStop as exc:
            return ToolResult(title="Transcription refused", output=str(exc), metadata={"budget_stop": True})

    try:
        target = transcription.configured_transcription_target()
        from core.config import get_config
        from core.oss import get_oss

        video_settings = get_config().video_generation
        oss = get_oss()
    except Exception as exc:
        return ToolResult(title="Transcription is not configured", output=generation.public_error(exc))

    if args.action == "submit":
        created = False
        try:
            source = await video_jobs.find_owned_asset(args.asset_id or "", ctx)
            if not source:
                raise _RequestError(
                    f"asset '{args.asset_id}' is not a ready OSS resource owned by this user"
                )
            if not source.mime.startswith(("audio/", "video/")):
                raise _RequestError(
                    f"asset '{args.asset_id}' is {source.mime}; transcription needs audio or a video with sound."
                )
            facts = getattr(source, "meta", None) or {}
            if source.mime.startswith("video/"):
                # The ASR engine reads the video's sound track directly from
                # the signed URL (measured 2026-11-02); no ffmpeg step.
                from video.media_probe import ensure_meta
                facts = await ensure_meta(source.id, user_id=ctx.user_id)
                if facts is not None and not facts.get("has_audio"):
                    raise _RequestError(f"video '{args.asset_id}' has no sound track to transcribe.")
            if (language_name := production_output_language(ctx)) and not args.language:
                from light.video_language import recognition_hint
                language = recognition_hint(language_name)
            else:
                language = await _speech_language(args.language, ctx.user_id)
            request_data = {
                "source_asset_id": source.id,
                "source_bytes": source.size,
                "model": target.model,
                # Chinese stays unrecorded so a replayed key from before this field still matches.
                **({"language": language} if language != "zh" else {}),
            }
            job, _unused, created = await video_jobs.create_pending_job(
                ctx=ctx,
                kind="stt",
                idempotency_key=args.idempotency_key or "",
                model=target.model,
                prompt=None,
                request_data=request_data,
                filename=None,
                request_hash=video_jobs.content_hash({"kind": "stt", "request_data": request_data}),
                reserve_output=False,
            )
            if not created:
                return ToolResult(
                    title="Existing transcription job",
                    output="\n".join(await _tool_transcription_lines(job, ctx)),
                    metadata={"job_id": job.id, "status": job.status, "idempotent_reuse": True},
                )
            await _reserve_automatic_transcription(ctx, source, target.model, facts=facts or {})
            await ctx.update_output("Transcribing the audio…")
            await video_jobs.update_job(job.id, status="transcribing", started_at=datetime.now(timezone.utc))
            audio_url = oss.presign_get(
                source.oss_key, expires_sec=video_settings.provider_input_url_ttl_seconds
            )
            from trajectory.capture import service_scope
            async with service_scope(ctx, job=job, asset_urls={audio_url: source.id}):
                transcript = await transcription.provider_transcribe(target, audio_url, language)
            credits = None
            try:
                from billing.media import settle_transcription

                duration_ms = transcript.get("duration_ms") if isinstance(transcript, dict) else None
                credits = await settle_transcription(
                    job, workspace_id=getattr(source, "workspace_id", None) or ctx.workspace_id,
                    model_id=target.model,
                    duration_sec=(float(duration_ms) / 1000.0) if isinstance(duration_ms, (int, float)) and duration_ms > 0 else None,
                )
            except Exception as exc:  # billing must never lose a finished transcript
                log.warning(f"transcription {job.id}: settlement failed: {type(exc).__name__}: {exc}")
            await video_jobs.update_job(
                job.id,
                status="completed",
                result_data={"transcript": transcript,
                             "credits": format(credits.normalize(), "f") if credits is not None else None},
                error=None,
                completed_at=datetime.now(timezone.utc),
            )
            job = await video_jobs.owned_job(job.id, ctx, "stt")
            return ToolResult(
                title="Transcription ready",
                output="\n".join(await _tool_transcription_lines(job, ctx)),
                metadata={
                    "job_id": job.id,
                    "status": job.status,
                    "text": transcript.get("text", ""),
                },
            )
        except RunRevoked as exc:
            if created:
                await video_jobs.close_refused_submit(job.id, exc)
            raise
        except Exception as exc:
            if created:
                await video_jobs.update_job(
                    job.id,
                    status="failed",
                    error=generation.public_error(exc),
                    completed_at=datetime.now(timezone.utc),
                )
            return ToolResult(title="Transcription failed", output=generation.public_error(exc),
                              metadata={"budget_stop": True} if isinstance(exc, ledger.BudgetStop) else {})

    job = await video_jobs.owned_job(args.job_id or "", ctx, "stt")
    if not job:
        return ToolResult(
            title="Transcription job not found", output="No owned STT job has that job_id."
        )

    if args.action == "cancel":
        if job.status in {"completed", "failed", "cancelled"}:
            return ToolResult(
                title="Nothing to cancel", output="\n".join(await _tool_transcription_lines(job, ctx))
            )
        await video_jobs.update_job(
            job.id,
            status="cancelled",
            error="cancelled",
            completed_at=datetime.now(timezone.utc),
        )
        job = await video_jobs.owned_job(job.id, ctx, "stt")
        return ToolResult(title="Transcription cancelled", output="\n".join(await _tool_transcription_lines(job, ctx)))

    if args.action == "retry":
        if job.status != "failed":
            return ToolResult(
                title="Retry not available", output="Only a failed transcription can be retried."
            )
        try:
            source = await video_jobs.find_owned_asset(
                (job.request_data or {}).get("source_asset_id") or "", ctx
            )
            if not source:
                raise RuntimeError("the source audio asset is no longer available")
            await _reserve_automatic_transcription(ctx, source, target.model)
            await video_jobs.update_job(job.id, status="transcribing", error=None, completed_at=None)
            audio_url = oss.presign_get(
                source.oss_key, expires_sec=video_settings.provider_input_url_ttl_seconds
            )
            from trajectory.capture import service_scope
            async with service_scope(ctx, job=job, asset_urls={audio_url: source.id}):
                transcript = await transcription.provider_transcribe(
                    target, audio_url, (job.request_data or {}).get("language") or "zh")
            await video_jobs.update_job(
                job.id,
                status="completed",
                result_data={"transcript": transcript},
                error=None,
                completed_at=datetime.now(timezone.utc),
            )
        except RunRevoked as exc:
            # The retry never reached the provider: the job stays failed.
            await video_jobs.close_refused_submit(job.id, exc, status="failed")
            raise
        except Exception as exc:
            await video_jobs.update_job(
                job.id,
                status="failed",
                error=generation.public_error(exc),
                completed_at=datetime.now(timezone.utc),
            )
            return ToolResult(title="Transcription retry failed", output=generation.public_error(exc),
                              metadata={"budget_stop": True} if isinstance(exc, ledger.BudgetStop) else {})
        job = await video_jobs.owned_job(job.id, ctx, "stt")

    # status / wait: the call itself is synchronous, so there is nothing to
    # poll — an in-flight row means another turn is mid-call.
    return ToolResult(
        title=("Transcription ready" if job.status == "completed" else "Transcription status"),
        output="\n".join(await _tool_transcription_lines(job, ctx)),
        metadata={"job_id": job.id, "status": job.status},
    )


# Keep shared rules here and parameter-specific rules on their fields: both
# are sent on every request, so repeating the workflow inflates the schema.
VIDEO_GENERATE_DESCRIPTION = """\
models lists capabilities; validate checks a shot without rendering. prepare_template loads a storyboard and frames. \
Submit each confirmed shot once with an idempotency_key. Clarify ambiguous asset roles. \
Use spoken_line or native H3 <d>[Chinese] …</d> for dialogue. \
status without job_id lists chat jobs; await_ready returns receipts, including requested reviews. \
retry_rejected(job_id) resends a refused shot the App lists. \
fetch materializes an owned video; attach delivers its playable card."""

VIDEO_TRANSCRIBE_DESCRIPTION = """\
Transcribe owned audio/video directly using asset_id and idempotency_key. \
Returns speech and measured sentence/word times (seconds) for cuts and captions. \
The recogniser expects the user's interface language; pass language (zh, en, vi) when the recording is in another."""


def _existing_video_receipt(jobs):
    flags = [_job_flags(job) for job in jobs]
    job = jobs[0]
    return ToolResult(title="Existing video submission", output="\n".join([
        *(line for row in jobs for line in _job_lines(row)), "Do not resubmit; use the existing job IDs to check the outcome."]),
        metadata={"job_id": job.id, "status": job.status, "do_not_retry": True,
                  **{key: True for key in ("pending", "outcome_unknown", "error") if any(f.get(key) for f in flags)},
                  **({"provider_task_id": job.provider_task_id} if job.provider_task_id else {})})


async def _interrupted_generation_receipt(args, ctx, _part_id):
    key = args.get("idempotency_key")
    if args.get("action") != "submit" or not isinstance(key, str):
        return None
    job = await video_jobs.existing_job_for_key(ctx, "segment", key)
    if job is None or job.session_id != ctx.session_id or job.project_id != (ctx.project_id or None):
        return None
    return _existing_video_receipt([job])


video_generate_tool = define_tool(
    "video_generate", build_only=True,
    description=VIDEO_GENERATE_DESCRIPTION,
    parameters=VideoGenerateArgs,
    execute=execute_generate,
    sandbox_required=False,
    parallel_safe=True,
    body_timeout=video_ready.body_timeout,
    interrupted_receipt=_interrupted_generation_receipt,
    persisted_metadata=VIDEO_RESULT_METADATA,
)


video_transcribe_tool = define_tool(
    "video_transcribe", build_only=True,
    description=VIDEO_TRANSCRIBE_DESCRIPTION,
    parameters=VideoTranscribeArgs,
    execute=execute_transcribe,
    # Transcribing an owned audio asset is backend-only; only the legacy
    # project path needs the desktop, and it checks for itself.
    sandbox_required=False,
    parallel_safe=True,
    persisted_metadata=VIDEO_RESULT_METADATA,
)
