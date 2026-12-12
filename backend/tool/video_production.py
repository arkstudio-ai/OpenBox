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
import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Annotated, Any, Literal
from urllib.parse import quote, urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError

from agent.driver import LeaseLostError
from question.question import QuestionSuspended
from question.runtime import RunRevoked
from core.log import create_logger
from light import motion_render
from tool.tool import ToolContext, ToolResult, define_tool
from video import ready as video_ready, transfer

log = create_logger("tool.video_production")

_SEGMENT_TERMINAL = {"completed", "failed", "cancelled"}
#: Everything that is not terminal for a paid generation. A duplicate submit
#: must be refused across this whole window, the OSS transfer included.
_IN_FLIGHT_STATUSES = {
    "waiting_dispatch",
    "submitting",
    "queued",
    "in_progress",
    "generating",
    "finalizing",
    "transfer_failed",
}
_RENDER_TERMINAL = {"completed", "failed", "cancelled"}
_VIDEO_MIMES = {"video/mp4", "video/quicktime", "video/webm", "video/x-m4v"}
_IMAGE_PREFIX = "image/"
_RATIOS = {"16:9", "9:16", "3:4", "1:1", "4:3", "21:9", "adaptive"}
_RESOLUTIONS = {"480p", "720p", "1080p"}
_BOSSIP_RELAY_HOST = "openapi.bossipai.com.cn"
_BOSSIP_RELAY_MODELS = {
    "480p": "seedance-2.0-480-fastⅠ",
    "720p": "video-sd-720p-proⅠ",
    "1080p": "video-sd-1080p-pro",
}
_SEGMENT_FINALIZATION_TASKS: dict[str, asyncio.Task[Any]] = {}
_SEGMENT_FINALIZATION_STALE_SECONDS = 300
#: Roles the backend can infer from a mime type. Anything else must be said
#: explicitly, because guessing "this image is the last frame" would silently
#: change what the caller paid for.
_DEFAULT_ROLE_BY_KIND = {"image": "reference_image", "video": "reference_video"}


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
    """One input asset, optionally with the role it plays in the shot."""

    asset_id: str = Field(max_length=512, description=(
        "Copy the exact asset ID from the tool result, or use its exact filename when "
        "unique in this conversation. If validation suggests matches, verify the frame by name."
    ))
    #: Omitted: inferred from the mime type. Audio must say its role.
    role: VideoRefRole | None = Field(default=None, description=(
        "Use the person's intent, never upload count/order: first_frame animates the starting "
        "image; last_frame pins the ending; reference_image supplies subject/style, not an endpoint. "
        "RunningHub Turbo requires explicit frame roles, even for one image."
    ))


class VideoGenerateArgs(BaseModel):
    action: Literal["models", "prepare_template", "validate", "submit", "submit_motion", "retry_rejected",
                    "retry_assembly", "status", "await_ready", "wait", "cancel", "fetch", "attach"]
    template_id: str | None = Field(default=None, min_length=1, max_length=64)
    job_id: str | None = Field(default=None, max_length=96)
    job_ids: list[Annotated[str, StringConstraints(min_length=1, max_length=96)]] = Field(
        default_factory=list, max_length=200, description="Outstanding jobs for await_ready.")
    template_slot: str | None = Field(default=None, max_length=16, description="Approved template cut slot.")
    template_retry: bool = Field(default=False, description="Retry this template cut.")
    idempotency_key: str | None = Field(default=None, min_length=3, max_length=180, description=(
        "Stable per take: reuse on retry; change only for a requested fresh take."
    ))
    # ── describe the shot directly ──
    #: Describe the shot. Supplying it means an open generation.
    prompt: str | None = Field(default=None, min_length=1, max_length=32_000)
    #: An id from action="models". Omitted uses the person's chosen model.
    model: str | None = Field(
        default=None,
        max_length=160,
        description=(
            "The conversation's video model decides by default. Never pick a different model yourself. "
            "If the user requests a change, submit their selection to show the switch card."
        ),
    )
    resolution: Literal["480p", "512p", "544p", "720p", "768p", "1080p", "2k"] | None = Field(
        default=None,
        description=(
            "Use the composer selection and a resolution supported by models."
        ),
    )
    ratio: str | None = Field(default=None, max_length=16, description=(
        "Output aspect ratio. RunningHub Turbo uses adaptive with images and explicit ratio without images."
    ))
    #: Seconds, or -1 to let the model choose.
    duration: int | None = Field(default=None, ge=-1, le=300)
    generate_audio: bool | None = None
    h3_profile: Literal["standard", "poster"] | None = Field(default=None, description=(
        "ComfyUI H3 per shot. Use poster for an animated promotional image with approved lettering. "
        "Omit for standard action or dialogue."
    ))
    poster_motion_region: list[float] | None = Field(default=None, min_length=4, max_length=4, description=(
        "Direct H3 poster only, with identical first and last artwork. Normalized [left, top, width, height] "
        "selects the part to animate. Keep approved text outside this rectangle. Omit for full-frame movement."
    ))
    #: The words heard in this shot. Without them a model that generates audio
    #: improvises: wrong words, a closed mouth, lips no dub can match.
    spoken_line: str | None = Field(default=None, max_length=600, description=(
        "Verbatim dialogue for a speaking shot. On MiniMax H3 use native <d> tags in prompt; keep directions outside. Avoid @."
    ))
    no_speech: bool = Field(default=False, description=(
        "The shot has no spoken words."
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
    input_assets: list[VideoInputRef] = Field(default_factory=list, max_length=8, description=(
        "Owned asset IDs with explicit roles. Check models for supported combinations of frames and references."
    ))
    allow_duplicate: bool = Field(default=False, description=(
        "Allow a requested new take before identical work finishes. Requires a new key."
    ))
    #: For action="fetch": the owned asset to deliver to the workspace.
    #: For action="attach": the owned asset to show again on this reply.
    asset_id: str | None = Field(default=None, max_length=512)
    wait_seconds: float = Field(default=25.0, ge=0.0, le=25.0)
    after_version: int = Field(default=0, ge=0)
    #: Increment on every wait call, so repeated bounded waits are explicit
    #: rather than an accidental loop. On polling_paused=true, end the run and
    #: resume this job_id in a later turn; never resubmit it.
    wait_iteration: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _required_by_action(self):
        if self.action in {"models", "submit_motion"}:
            return self
        if self.action == "await_ready":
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


class MotionTake(VideoGenerateArgs):
    """Internal adaptation receipt shared by preflight and approved dispatch."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["validate", "submit"] = "validate"
    spoken_lines: list[motion_render.MotionSpokenLine] = Field(default_factory=list, max_length=32)
    motion_mapping: dict[str, Annotated[str, StringConstraints(max_length=1200)]] = Field(default_factory=dict, max_length=64)
    motion_image_roles: dict[str, str] = Field(default_factory=dict, max_length=8)


class WorkshopSoundtrack(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    asset_id: str = Field(min_length=1, max_length=64)
    start_sec: float = Field(ge=0, le=3600)


class WorkshopTake(VideoGenerateArgs):
    """Server-created take for a private creative-team workshop."""

    model_config = ConfigDict(extra="forbid")
    action: Literal["submit"] = "submit"
    soundtrack: WorkshopSoundtrack | None = None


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
from tool.video_providers import VideoRoute as VideoProviderTarget  # noqa: E402


@dataclass(frozen=True)
class VideoTranscriptionTarget:
    engine: str
    model: str
    api_key: str
    base_url: str
    timeout_seconds: int
    poll_interval_seconds: float
    similarity_threshold: float


def _configured_target(model_override: str | None = None) -> tuple[VideoProviderTarget, object]:
    """Resolve the submission route (channel + credentials) for a model.

    Routing lives in tool/video_providers.py; the ark relay
    configuration resolves exactly as before.
    """
    from core.config import get_config
    from tool.video_providers import resolve_route

    config = get_config()
    return resolve_route(model_override, config), config.video_generation


def _configured_transcription_target() -> VideoTranscriptionTarget:
    from core.config import get_config

    settings = get_config().video_transcription
    engine = settings.engine.strip().lower()
    if engine not in {"dashscope", "openai_url"}:
        raise RuntimeError("video_transcription.engine must be dashscope or openai_url")
    base_url = settings.base_url.rstrip("/")
    if not base_url.startswith("http://") and not base_url.startswith("https://"):
        raise RuntimeError("video_transcription.base_url is not configured")
    if not settings.api_key:
        raise RuntimeError("video_transcription.api_key is not configured")
    if not settings.model:
        raise RuntimeError("video_transcription.model is not configured")
    return VideoTranscriptionTarget(
        engine=engine,
        model=settings.model,
        api_key=settings.api_key,
        base_url=base_url,
        timeout_seconds=settings.timeout_seconds,
        poll_interval_seconds=settings.poll_interval_seconds,
        similarity_threshold=settings.similarity_threshold,
    )


def _auth_header(key: str) -> str:
    return key if key.lower().startswith("bearer ") else f"Bearer {key}"


def _content_url(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(value.get("url") or "").strip()
    return ""


def _relay_metadata_payload(
    target: VideoProviderTarget, payload: dict[str, Any]
) -> dict[str, Any]:
    """The metadata-carried shape, built from a TokenSpace contents payload.

    The gateway's task adaptors read resolution, ratio, duration, seed,
    generate_audio and content[] out of `metadata` and nowhere else. Images
    additionally ride top-level as `images`, which the adaptor appends to
    content[] before merging metadata — the one field that works flat.
    """
    content = list(payload.get("content") or [])
    prompt = " ".join(
        str(item.get("text") or "") for item in content if item.get("type") == "text"
    ).strip()
    if not prompt:
        raise RuntimeError("relay video request requires a prompt")

    media = [item for item in content if item.get("type") != "text"]
    metadata: dict[str, Any] = {"resolution": str(payload.get("resolution") or "").lower()}
    ratio = str(payload.get("ratio") or "").strip()
    if ratio and ratio != "adaptive":
        metadata["ratio"] = ratio
    duration = payload.get("duration")
    if isinstance(duration, int) and duration != -1:
        metadata["duration"] = duration
    for option in ("generate_audio", "watermark", "seed"):
        if option in payload:
            metadata[option] = payload[option]
    if media:
        metadata["content"] = media

    body: dict[str, Any] = {
        "model": target.model.strip(),
        "prompt": prompt,
        "metadata": metadata,
    }
    images = [
        _content_url(item.get("image_url"))
        for item in media
        if item.get("type") == "image_url"
    ]
    images = [url for url in images if url]
    if images:
        body["images"] = images
    return body


def _bossip_video_payload(target: VideoProviderTarget, payload: dict[str, Any]) -> dict[str, Any]:
    """Translate TokenSpace contents format to BossIP's public `/v1/videos` shape.

    The relay deliberately owns material-library upload under its own upstream
    account. OpenBox therefore gives it short-lived OSS URLs instead of
    account-scoped TokenSpace ``asset://`` identifiers.
    """
    resolution = str(payload.get("resolution") or "").lower()

    # A model the relay routes under its own id keeps that id and takes the
    # metadata shape, which is what its channel adaptor actually reads.
    # Rewriting it to one of the three name-encoded sd2 tiers below was a
    # workaround from before those models were declared, and it cost the
    # caller its resolution: measured 2026-09-01, 480p/9:16 flattened to the
    # top level came back 1280x720, while the same values under `metadata`
    # came back 496x864.
    from core.config import get_config as _cfg
    from tool import video_providers as _vp

    declared = _vp.declared_model(target.model, _cfg())
    if declared is not None and getattr(declared, "wire_shape", "flat") == "metadata":
        return _relay_metadata_payload(target, payload)

    if resolution not in _BOSSIP_RELAY_MODELS:
        raise RuntimeError(f"BossIP relay does not support resolution: {resolution}")

    configured_model = target.model.strip()
    model = (
        configured_model
        if configured_model in _BOSSIP_RELAY_MODELS.values()
        else _BOSSIP_RELAY_MODELS[resolution]
    )
    native_resolution = next(
        key for key, candidate in _BOSSIP_RELAY_MODELS.items() if candidate == model
    )
    if native_resolution != resolution:
        raise RuntimeError(
            f"BossIP relay model {model} requires {native_resolution}, not {resolution}"
        )
    if resolution == "480p" and payload.get("generate_audio") is True:
        raise RuntimeError(
            "BossIP relay 480p compatibility model does not support generated audio; use 720p or 1080p"
        )

    prompt = ""
    images: list[str] = []
    videos: list[str] = []
    for item in payload.get("content") or []:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("type") or "")
        if kind == "text" and not prompt:
            prompt = str(item.get("text") or "").strip()
        elif kind == "image_url":
            url = _content_url(item.get("image_url"))
            if url:
                images.append(url)
        elif kind == "video_url":
            url = _content_url(item.get("video_url"))
            if url:
                videos.append(url)
    if not prompt:
        raise RuntimeError("BossIP relay video request requires a prompt")

    body: dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "resolution": resolution,
    }
    duration = payload.get("duration")
    if isinstance(duration, int) and 4 <= duration <= 15:
        body["duration"] = duration
    ratio = str(payload.get("ratio") or "").strip()
    if ratio and ratio != "adaptive":
        body["ratio"] = ratio
    for option in ("generate_audio", "watermark", "return_last_frame", "seed"):
        if option in payload:
            body[option] = payload[option]
    if images:
        body["image_url"] = images[0]
        if len(images) > 1:
            body["extra_images"] = images[1:]
    if videos:
        body["extra_videos"] = videos
    return body


def _safe_filename(requested: str | None, job_id: str, *, rendered: bool = False) -> str:
    fallback = f"{'final' if rendered else 'segment'}-{job_id}.mp4"
    raw = PurePosixPath(requested or fallback).name
    stem = re.sub(r"\.(mp4|mov|webm|m4v)$", "", raw, flags=re.IGNORECASE)
    stem = re.sub(r"[^\w.\-\u4e00-\u9fff]", "_", stem).strip("._") or fallback[:-4]
    return f"{stem[:180]}.mp4"


def _safe_audio_filename(requested: str | None, job_id: str) -> str:
    raw = PurePosixPath(requested or f"speech-{job_id}.mp3").name
    stem = re.sub(r"\.(mp3|wav|m4a|aac|ogg)$", "", raw, flags=re.IGNORECASE)
    stem = re.sub(r"[^\w.\-\u4e00-\u9fff]", "_", stem).strip("._") or f"speech-{job_id}"
    return f"{stem[:180]}.mp3"


async def _find_owned_asset(ref: str, ctx: ToolContext, *, ready: bool = True, private_voice: bool = False):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset, MOTION_CLIP_ID_PREFIX, MOTION_REFERENCE_ID_PREFIX, MOTION_VOICE_REFERENCE_ID_PREFIX

    value = ref.strip()
    if value.startswith("asset:"):
        value = value[6:]
    conditions = [FileAsset.user_id == ctx.user_id, FileAsset.is_deleted.is_(False),
                  ~FileAsset.id.startswith(MOTION_CLIP_ID_PREFIX, autoescape=True),
                  or_(FileAsset.session_id == ctx.session_id,
                      ~FileAsset.id.startswith(MOTION_REFERENCE_ID_PREFIX, autoescape=True))]
    if not private_voice:
        conditions.append(~FileAsset.id.startswith(MOTION_VOICE_REFERENCE_ID_PREFIX, autoescape=True))
    if ready:
        conditions.append(FileAsset.status == "ready")
    async with get_db_session() as db:
        row = (
            await db.execute(select(FileAsset).where(FileAsset.id == value, *conditions))
        ).scalar_one_or_none()
        if row:
            return row
        name = PurePosixPath(value).name
        if not name:
            return None
        if ctx.session_id:
            row = (
                await db.execute(
                    select(FileAsset)
                    .where(FileAsset.name == name, FileAsset.session_id == ctx.session_id, *conditions)
                    .order_by(FileAsset.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row:
                return row
        return (
            await db.execute(
                select(FileAsset)
                .where(FileAsset.name == name, *conditions)
                .order_by(FileAsset.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def _resolve_inputs(refs: list[str], ctx: ToolContext) -> list[Any]:
    rows = []
    for ref in refs:
        row = await _find_owned_asset(ref, ctx)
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

    character = await _find_owned_asset(character_reference, ctx)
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


def _ark_reference_content(refs: list[dict[str, str]]) -> list[dict[str, Any]]:
    return [
        {
            "type": f"{ref['kind']}_url",
            f"{ref['kind']}_url": {"url": ref["url"]},
            "role": ref["role"],
        }
        for ref in refs
    ]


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


async def _create_pending_job(
    *,
    ctx: ToolContext,
    kind: str,
    idempotency_key: str,
    model: str | None,
    prompt: str | None,
    request_data: dict[str, Any],
    filename: str | None,
    request_hash: str,
    production_id: str | None = None,
    segment_id: str | None = None,
    output_mime: str = "video/mp4",
    transient: bool = False,
    prompt_hash: str | None = None,
    reserve_output: bool = True,
    queue_h3: bool = False,
    queue_hyperframes: bool = False,
) -> tuple[Any, Any, bool]:
    """Reserve job+asset before a paid/remote call; return existing on a race."""
    from assets.watermark import delivery_link, requires_delivery_watermark
    from core.identifier import ascending
    from db.base import get_db_session
    from db.models.file_asset import FileAsset, MOTION_CLIP_ID_PREFIX
    from db.models.video_job import VideoJob
    from sandbox.assets import _session_project

    async with get_db_session() as db:
        existing = (
            await db.execute(
                select(VideoJob).where(
                    VideoJob.user_id == ctx.user_id,
                    VideoJob.kind == kind,
                    VideoJob.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()
        if existing:
            if existing.request_hash and existing.request_hash != request_hash:
                raise idempotency_conflict_error(idempotency_key, existing)
            asset = await db.get(FileAsset, existing.output_asset_id) if existing.output_asset_id else None
            return existing, asset, False

    job_id = ascending("video")
    if not reserve_output:
        # Nothing is produced: transcription of an existing audio asset writes
        # its result into the job row, and reserving an empty asset would leave
        # a permanently pending file in the resource centre.
        now = datetime.now(timezone.utc)
        async with get_db_session() as db:
            project_id = ctx.project_id or await _session_project(db, ctx.session_id, ctx.user_id)
            job = VideoJob(
                id=job_id,
                user_id=ctx.user_id,
                session_id=ctx.session_id or None,
                project_id=project_id or None,
                kind=kind,
                production_id=production_id,
                segment_id=segment_id,
                idempotency_key=idempotency_key,
                request_hash=request_hash,
                prompt_hash=prompt_hash,
                status="dispatching",
                model=model,
                prompt=prompt,
                request_data=request_data,
                result_data={},
                output_asset_id=None,
                attempt=0,
                created_at=now,
                updated_at=now,
            )
            db.add(job)
            try:
                from trajectory.jobs import record_job_in_tx
                await record_job_in_tx(db, job, submitted=True)
                await db.commit()
                return job, None, True
            except IntegrityError:
                await db.rollback()
        async with get_db_session() as db:
            existing = (
                await db.execute(
                    select(VideoJob).where(
                        VideoJob.user_id == ctx.user_id,
                        VideoJob.kind == kind,
                        VideoJob.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one()
            return existing, None, False

    asset_id = ascending(MOTION_CLIP_ID_PREFIX.rstrip("_") if request_data.get("motion_batch") else "asset")
    name = (
        _safe_audio_filename(filename, job_id)
        if output_mime == "audio/mpeg"
        else _safe_filename(filename, job_id, rendered=kind == "render")
    )
    key = f"assets/{ctx.user_id}/{asset_id}/{name}"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        if kind == "segment" and ctx.session_id:
            from db.models.session import Session
            from light.motion_workshop_media import KEY_PREFIX, SESSION_ENTRY, owns_key, require_scope

            motion_hash = request_data.get("motion_approval_hash")
            workshop = request_data.get("motion_workshop") is True
            session = await db.get(Session, ctx.session_id, with_for_update=bool(motion_hash or workshop))
            if workshop or idempotency_key.startswith(KEY_PREFIX) or getattr(session, "light_entry", None) == SESSION_ENTRY:
                if not workshop or not owns_key(ctx.session_id, idempotency_key):
                    raise _RequestError("工坊生成必须由草稿操作提交。")
                await require_scope(db, ctx, session)
            form = getattr(session, "light_production", None) or {}
            scoped_motion = motion_render.guided_motion(ctx, form) or motion_render.reserved_key(form, idempotency_key)
            if motion_hash or scoped_motion:
                if batch_prefix := request_data.get("motion_batch"):
                    from light import motion_batch

                    parent = await motion_batch.parent_for(db, ctx.session_id, ctx.user_id, batch_prefix, lock=True)
                    credits = (request_data.get("billing_quote") or {}).get("credits")
                    if (parent is None or parent.status != "in_progress" or not (parent.result_data or {}).get("dispatching")
                            or not motion_batch.take_reserved_hold(parent, idempotency_key, credits)):
                        raise _RequestError("本次分段制作未获准提交。")
                    await _check_submit_budget(ctx)
                credits = (request_data.get("billing_quote") or {}).get("credits")
                if (not motion_hash or session is None or session.is_deleted or session.user_id != ctx.user_id
                        or session.workspace_id != ctx.workspace_id or session.light_entry != "video"
                        or not motion_render.approval_matches(form, idempotency_key, motion_hash, credits)):
                    raise _RequestError("动作模板或确认内容已更改，请在当前会话确认后再提交。")
        project_id = ctx.project_id or await _session_project(db, ctx.session_id, ctx.user_id)
        watermark = None
        if (output_mime == "video/mp4" and not transient
                and await requires_delivery_watermark(db, ctx.workspace_id, ctx.session_id)):
            watermark = delivery_link(ctx.workspace_id, asset_id, key)
        if kind == "segment" and not request_data.get("motion_approval_hash"):
            from video import shot_review
            review = await shot_review.policy(db, ctx, idempotency_key)
            if review:
                request_data = {**request_data, "background_review": review}
        asset = FileAsset(
            id=asset_id,
            user_id=ctx.user_id,
            workspace_id=ctx.workspace_id,
            session_id=ctx.session_id,
            project_id=project_id or None,
            name=name,
            oss_key=key,
            mime=output_mime,
            size=0,
            status="pending",
            source="agent",
            transient=transient,
            watermark=watermark,
            created_at=now,
        )
        job = VideoJob(
            id=job_id,
            user_id=ctx.user_id,
            session_id=ctx.session_id or None,
            project_id=project_id or None,
            kind=kind,
            production_id=production_id,
            segment_id=segment_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            prompt_hash=prompt_hash,
            status="submitting" if kind == "segment" else "dispatching",
            model=model,
            prompt=prompt,
            request_data=request_data,
            result_data={},
            output_asset_id=asset_id,
            attempt=0,
            created_at=now,
            updated_at=now,
        )
        db.add(asset)
        db.add(job)
        try:
            if queue_h3:
                from video.h3_queue import enqueue

                await enqueue(db, job, ctx)
            elif queue_hyperframes:
                from video.hyperframes_tasks import enqueue

                await enqueue(db, job, ctx.workspace_id)
            from trajectory.jobs import record_job_in_tx
            await record_job_in_tx(db, job, submitted=True)
            await db.commit()
            return job, asset, True
        except IntegrityError:
            await db.rollback()

    async with get_db_session() as db:
        existing = (
            await db.execute(
                select(VideoJob).where(
                    VideoJob.user_id == ctx.user_id,
                    VideoJob.kind == kind,
                    VideoJob.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one()
        if existing.request_hash and existing.request_hash != request_hash:
            raise idempotency_conflict_error(idempotency_key, existing)
        asset = await db.get(FileAsset, existing.output_asset_id) if existing.output_asset_id else None
        return existing, asset, False


def idempotency_conflict_error(idempotency_key: str, existing: Any) -> Exception:
    """The caller reused a key that already names a *different* request.

    Keys are scoped per user and kind, not per conversation, so a key pattern
    like ``light_video:<session>:1`` collides with the same person's clip from
    an earlier day. Scrubbing this to "operation failed" (2026-11-09 light-test)
    left the model retrying the same key five times; the message names only the
    caller's own key and the stored job's age, so it is safe to surface.
    """
    from tool.video_providers import VideoRequestError

    created = getattr(existing, "created_at", None)
    when = created.strftime("%Y-%m-%d %H:%M UTC") if created is not None else "earlier"
    return VideoRequestError(
        f"idempotency key conflict: '{idempotency_key}' already belongs to a different request submitted "
        f"{when} (job {getattr(existing, 'id', '?')}). A key only retries the identical request; "
        "this is a new take, so submit again with a new key that is unique to this conversation "
        "(for example this session id plus the shot number and the current time). "
        "Do not resubmit the same key."
    )


async def _existing_job_for_key(ctx: ToolContext, kind: str, idempotency_key: str):
    """The caller's job already reserved under this idempotency key, if any."""
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return (
            await db.execute(
                select(VideoJob).where(
                    VideoJob.user_id == ctx.user_id,
                    VideoJob.kind == kind,
                    VideoJob.idempotency_key == idempotency_key,
                )
            )
        ).scalar_one_or_none()


async def _owned_job(job_id: str, ctx: ToolContext, kind: str):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return (
            await db.execute(
                select(VideoJob).where(
                    VideoJob.id == job_id,
                    VideoJob.user_id == ctx.user_id,
                    VideoJob.kind == kind,
                )
            )
        ).scalar_one_or_none()


async def _guided_retry_source(job_id: str, ctx: ToolContext):
    from db.base import get_db_session
    from db.models.session import Session
    from tool.video_providers import retryable_safety_refusal

    if not ctx.guided_video_render:
        return None
    job = await _owned_job(job_id, ctx, "segment")
    if (not job or job.session_id != ctx.session_id or (job.request_data or {}).get("motion_approval_hash")
            or not retryable_safety_refusal(job)):
        return None
    async with get_db_session() as db:
        session = await db.get(Session, ctx.session_id)
    run = ((session.light_production or {}).get("run") or {}) if session and session.user_id == ctx.user_id else {}
    return job if job.id in (run.get("retry_rejected_jobs") or ()) else None


async def _claim_guided_retry(job, ctx: ToolContext, *, queue_h3: bool = False) -> bool:
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from sqlalchemy import update

    async with get_db_session() as db:
        result = await db.execute(update(VideoJob).where(
            VideoJob.id == job.id, VideoJob.user_id == ctx.user_id,
            VideoJob.session_id == ctx.session_id, VideoJob.status == "failed",
            VideoJob.provider_task_id.is_(None), VideoJob.updated_at == job.updated_at,
        ).values(status="submitting", completed_at=None, error=None, result_data={},
                 request_data={**job.request_data, "submit_run_id": ctx.run_id}, updated_at=datetime.now(timezone.utc)))
        if not result.rowcount:
            return False
        if job.output_asset_id:
            await db.execute(update(FileAsset).where(FileAsset.id == job.output_asset_id,
                FileAsset.user_id == ctx.user_id, FileAsset.status == "failed").values(status="pending"))
        claimed = await db.get(VideoJob, job.id)
        if queue_h3:
            from video.h3_queue import enqueue

            await enqueue(db, claimed, ctx, retry_key=job.updated_at.isoformat())
        from trajectory.jobs import record_job_in_tx
        await record_job_in_tx(db, claimed)
        return True


async def _update_job(job_id: str, *, expected_statuses=None, **values) -> bool:
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    values["updated_at"] = datetime.now(timezone.utc)
    async with get_db_session() as db:
        job = await db.scalar(select(VideoJob).where(VideoJob.id == job_id).with_for_update())
        if job is None or (expected_statuses is not None and job.status not in expected_statuses):
            return False
        from trajectory.jobs import CONTEXT_KEY, record_job_in_tx
        if "request_data" in values and (job.request_data or {}).get(CONTEXT_KEY):
            values["request_data"] = {**values["request_data"],
                                      CONTEXT_KEY: job.request_data[CONTEXT_KEY]}
        review = (job.request_data or {}).get("background_review") if (
            job.kind == "segment" and job.status != "completed" and values.get("status") == "completed") else None
        for key, value in values.items():
            setattr(job, key, value)
        if review:
            from video import shot_review
            shot_review.enqueue(db, job, review)
        await record_job_in_tx(db, job)
    if review:
        shot_review.notify()
    return True


def _provider_failure(target, data: dict, state: str, job) -> dict:
    from tool.video_providers import failure_detail
    from tool.video_runninghub import INPUT_DOWNLOAD_FAILED, terminal_input_download_failure

    result_data = getattr(job, "result_data", None) or {}
    request = getattr(job, "request_data", None) or {}
    workshop = request.get("motion_workshop") is True
    channel = getattr(target, "channel", "ark")
    if workshop and channel == "dashscope" and (data.get("output") or {}).get("task_status") == "UNKNOWN":
        message = motion_render.FAILURE_MESSAGES["submission_unknown"]
        return {"error": message, "completed_at": datetime.now(timezone.utc), "result_data": {
            **result_data, "motion_failure": "submission_unknown",
            "failure_code": "MOTION_WORKSHOP_UNKNOWN_OUTCOME",
            "submit_error": {"submission_outcome": "ambiguous", "retryable": False, "message": message},
        }}
    if request.get("motion_approval_hash") or (workshop and channel == "jusuanhub"):
        reason = "cancelled" if state == "cancelled" else motion_render.provider_failure_reason(data)
        return {"error": motion_render.FAILURE_MESSAGES[reason], "completed_at": datetime.now(timezone.utc),
                "result_data": {**result_data, "motion_failure": reason, "failure_code": "motion_generation_failed"}}
    detail = data.get("error")
    message = failure_detail(target, data) or str(detail or state)
    values = {"error": message[:1000], "completed_at": datetime.now(timezone.utc)}
    if (getattr(target, "channel", "ark") == "runninghub" and state == "failed"
            and terminal_input_download_failure(data)):
        values["result_data"] = {**result_data, "failure_code": INPUT_DOWNLOAD_FAILED}
    return values


#: Job states reserved for a paid call that has not reached the provider yet.
_PRE_SUBMIT_STATUSES = {"submitting", "dispatching", "transcribing"}


async def _close_refused_submit(job_id: str, exc: BaseException, *, status: str = "cancelled") -> None:
    """Close a job whose paid call the run fence refused before any provider I/O.

    capture_service_dispatch refuses a revoked run ahead of the request, so no
    task exists: a pre-submit row left behind would read as an ambiguous paid
    submit (or an in-flight duplicate) forever.
    """
    if not isinstance(exc, RunRevoked) or exc.boundary != "service":
        return
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    try:
        async with get_db_session() as db:
            job = await db.get(VideoJob, job_id)
        if job is None or job.provider_task_id or job.status not in _PRE_SUBMIT_STATUSES:
            return
        await _update_job(
            job_id,
            status=status,
            error="not submitted: the run was stopped or replaced before the provider was called",
            completed_at=datetime.now(timezone.utc),
        )
        await _mark_asset(job.output_asset_id, status="failed")
    except Exception:
        log.warning("could not close the refused submit of %s", job_id, exc_info=True)


async def _mark_asset(asset_id: str | None, *, status: str, size: int | None = None,
                      expected_key: str | None = None, clear_watermark: bool = False) -> bool:
    if not asset_id:
        return False
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    values: dict[str, Any] = {"status": status}
    if size is not None:
        values["size"] = size
    if clear_watermark:
        values["watermark"] = None
    scope = [FileAsset.id == asset_id]
    if expected_key is not None:
        scope.extend((FileAsset.oss_key == expected_key, FileAsset.is_deleted.is_(False)))
    from trajectory import enabled
    if status != "ready" or not enabled():
        async with get_db_session() as db:
            result = await db.execute(update(FileAsset).where(*scope).values(**values))
        return result.rowcount == 1
    from trajectory.artifacts import capture_asset_in_tx
    async with get_db_session() as db:
        asset = await db.scalar(select(FileAsset).where(*scope).with_for_update())
        if asset is None or asset.is_deleted:
            return False
        for key, value in values.items():
            setattr(asset, key, value)
        # The immutable job->output_asset relation supplies the original
        # callback identity; never attach a completion to the newest chat.
        from db.models.video_job import VideoJob
        from trajectory.jobs import record_job_in_tx
        job = await db.scalar(select(VideoJob).where(VideoJob.output_asset_id == asset_id))
        if job is not None:
            trace = await record_job_in_tx(db, job)
            await capture_asset_in_tx(db, trace, asset)
    return True


async def _attach_completed(job, ctx: ToolContext, *, claimed_as: str | None = None) -> bool:
    """``claimed_as``: the placeholder a direct delivery put in ``attached_message_id`` before it wrote its
    messages (video/job_recovery.py), so two sweeps never post the same video twice."""
    from light import motion_batch, remake_case, wan_story
    if job.kind == "segment" and (motion_batch.is_child(job) or remake_case.owns_job(job)):
        return False
    if remake_case.owns_job(job) and any(f":{version}:" in job.idempotency_key for version in wan_story.VERSIONS) and ctx.message_id:
        from db.base import get_db_session
        from db.models.session import Session
        async with get_db_session() as db:
            session = await db.get(Session, job.session_id)
            run = ((session.light_production or {}).get("run") or {}) if session else {}
        if not wan_story.is_complete_cut(run, job):
            return False
    if (not job.output_asset_id or not ctx.message_id
            or (job.attached_message_id and job.attached_message_id != claimed_as)):
        return bool(job.attached_message_id)
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_production import VideoProduction, VideoSegment
    from db.models.video_job import VideoJob
    from models.message import FilePart, FileRelation
    from session.session import save_part

    claimed = False
    async with get_db_session() as db:
        result = await db.execute(
            update(VideoJob)
            .where(VideoJob.id == job.id, VideoJob.attached_message_id.is_(None) if claimed_as is None
                   else VideoJob.attached_message_id == claimed_as)
            .values(attached_message_id=ctx.message_id, updated_at=datetime.now(timezone.utc))
        )
        claimed = result.rowcount == 1
        asset = await db.get(FileAsset, job.output_asset_id)
        production = (
            await db.get(VideoProduction, job.production_id)
            if job.production_id
            else None
        )
        segment = (
            await db.get(VideoSegment, job.segment_id)
            if job.segment_id
            else None
        )
    if not claimed:
        return True
    if not asset:
        await _update_job(job.id, attached_message_id=None)
        return False
    intermediate = job.kind == "segment" and not (job.request_data or {}).get("motion_approval_hash")
    caption = segment.script_text if segment else ((production.brief or production.title) if production else None)
    try:
        if (getattr(job, "result_data", None) or {}).get("soundtrack_fallback"):
            from core.ui_language import ui_language_for
            from light.motion_soundtrack import fallback_notice

            notice = fallback_notice(await ui_language_for(job.user_id))
            caption = f"{caption}\n{notice}" if caption else notice
        await save_part(
            FilePart(
                path=f"/workspace/generated_videos/{asset.name}",
                mime_type=asset.mime,
                asset_id=asset.id,
                oss_key=asset.oss_key,
                size=asset.size,
                transient=False,
                relation=FileRelation(
                    source_part_id=ctx.part_id or None,
                    group_id=(
                        f"video:{job.production_id}:segment:{job.segment_id}"
                        if intermediate and job.segment_id
                        else f"video:{job.production_id or job.id}:final"
                    ),
                    role="intermediate" if intermediate else "final",
                    kind="video_segment" if intermediate else "video_final",
                    label=(production.title if production else asset.name),
                    caption=caption,
                    ordinal=(
                        segment.ordinal
                        if segment
                        else (job.request_data or {}).get("shot")
                    ),
                    revision=segment.revision if segment else None,
                    metadata={
                        "production_id": job.production_id,
                        "segment_id": job.segment_id,
                        "job_id": job.id,
                        "transcript": segment.transcript_text if segment else None,
                        "stt_verdict": segment.stt_verdict if segment else None,
                        "stt_similarity": segment.stt_similarity if segment else None,
                        "subtitles": (
                            bool((job.request_data or {}).get("subtitles"))
                            if job.kind == "render"
                            else None
                        ),
                        "render_engine": (
                            (job.request_data or {}).get("render_engine")
                            if job.kind == "render"
                            else None
                        ),
                    },
                ),
                session_id=ctx.session_id,
                message_id=ctx.message_id,
            ),
            is_new=True,
            user_id=ctx.user_id,
            run_fence=ctx.run_fence,
        )
        return True
    except (RunRevoked, LeaseLostError):
        # No part was saved. Release the claim so the run that owns the
        # conversation can still attach this finished video to its reply.
        try:
            await _update_job(job.id, attached_message_id=None)
        except Exception:
            log.warning("could not release the chat attachment claim of %s", job.id, exc_info=True)
        raise
    except Exception:
        await _update_job(job.id, attached_message_id=None)
        log.warning("video asset saved but chat attachment failed", exc_info=True)
        return False


#: Refusals this backend decides for itself. Their text names only the
#: caller's own request, so it is safe to show and useless to withhold.
from tool.video_providers import VideoRequestError as _RequestError


def content_hash(value: Any) -> str:
    """Stable hash of a request, for idempotency-key conflict detection."""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _is_transport_failure(exc: Exception) -> bool:
    """True when the request never got a reply — DNS, connect, or timeout.

    These carry the host we dialled at most, which is our own configuration,
    so their text is safe to show. Anything that did get a response is not
    one of these and stays scrubbed.
    """
    import httpx

    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout,
                            httpx.ReadTimeout, httpx.WriteTimeout,
                            httpx.PoolTimeout, httpx.NetworkError))


def _public_error(exc: Exception) -> str:
    """Return a stable user-visible diagnostic without provider bodies/URLs.

    HTTP response bodies can echo prompts, signed object URLs or credentials;
    request exception strings commonly include the full URL. Detailed failures
    stay in provider-side correlation logs, while persisted job state carries
    only the class/status needed for recovery and support.
    """
    if getattr(exc, "public_message", False):
        return str(exc)[:500]
    response = getattr(exc, "response", None)
    if response is not None:
        reason = str(getattr(response, "reason_phrase", "") or "request failed")
        return f"HTTP {response.status_code}: {reason}"[:200]
    if _is_transport_failure(exc):
        # This helper is shared by submit and poll. A lost submit response does
        # not establish a remote task identity or promise automatic recovery.
        return (
            "could not reach the video provider (network or proxy). Check the "
            "recorded submission outcome and provider task identity; do not resubmit "
            "while the outcome is unknown."
        )
    return f"{exc.__class__.__name__}: operation failed"


async def _provider_submit(target: VideoProviderTarget, payload: dict[str, Any]) -> dict[str, Any]:
    import httpx
    from agent.trajectory import capture_service_dispatch, capture_http_response

    relay = target.wire_format == "bossip_videos"
    path = "/v1/videos" if relay else "/api/v3/contents/generations/tasks"
    request_payload = _bossip_video_payload(target, payload) if relay else payload
    async with capture_service_dispatch(purpose="video_generation", provider=target.provider,
            model=str(request_payload.get("model") or target.model), operation="POST " + path,
            body=request_payload, profile="video_generation") as capture:
        async with httpx.AsyncClient(timeout=target.submit_timeout_seconds, follow_redirects=True) as client:
            response = await client.post(
                f"{target.base_url}{path}",
                headers={"Authorization": _auth_header(target.api_key), "Content-Type": "application/json"},
                json=request_payload,
            )
        try:
            data = await capture_http_response(capture, response)
        except ValueError:
            # A refusal page (HTML, plain text) still classifies by its status.
            if response.status_code not in (200, 201, 202):
                response.raise_for_status()
            raise
        if response.status_code not in (200, 201, 202):
            response.raise_for_status()
        if not data.get("id"):
            raise RuntimeError("video provider response did not include a task id")
        return data


async def _job_provider_status(target, job):
    data = await _provider_status(target, job.provider_task_id)
    if data.get("comfy_unseen"):
        at = job.started_at or job.created_at
        if at and (datetime.now(timezone.utc) - at.replace(tzinfo=at.tzinfo or timezone.utc)).total_seconds() > 120:
            return {**data, "status": "failed", "error": "执行机队列及历史均没有此编号。请核对服务器记录后决定是否重新提交。"}
    return data


async def _provider_status(target: VideoProviderTarget, task_id: str) -> dict[str, Any]:
    import httpx

    if getattr(target, "channel", "ark") != "ark":
        from tool import video_providers

        return await video_providers.status(target, task_id)
    encoded_task_id = quote(task_id, safe="")
    path = (
        f"/v1/videos/{encoded_task_id}"
        if target.wire_format == "bossip_videos"
        else f"/api/v3/contents/generations/tasks/{encoded_task_id}"
    )
    async with httpx.AsyncClient(timeout=target.status_timeout_seconds, follow_redirects=True) as client:
        response = await client.get(
            f"{target.base_url}{path}",
            headers={"Authorization": _auth_header(target.api_key)},
        )
    response.raise_for_status()
    data = response.json()
    from agent.trajectory import observe_service_response
    await observe_service_response(data, operation="video_status")
    return data


async def _provider_cancel(target: VideoProviderTarget, task_id: str) -> None:
    import httpx

    if getattr(target, "channel", "ark") != "ark":
        # The gateway channels expose no upstream cancel API; the caller marks
        # the local job cancelled and the provider task may still complete.
        return
    if target.wire_format == "bossip_videos":
        raise RuntimeError(
            "BossIP public relay does not expose remote task cancellation; the provider task may continue"
        )
    async with httpx.AsyncClient(timeout=target.status_timeout_seconds) as client:
        response = await client.delete(
            f"{target.base_url}/api/v3/contents/generations/tasks/{task_id}",
            headers={"Authorization": _auth_header(target.api_key)},
        )
    from agent.trajectory import observe_service_response
    await observe_service_response({"http_status": response.status_code, "provider_task_id": task_id},
                                   operation="video_cancel")
    if response.status_code not in (200, 204, 404):
        response.raise_for_status()


async def _dashscope_transcribe(
    target: VideoTranscriptionTarget, audio_url: str, language: str = "zh"
) -> dict[str, Any]:
    import httpx
    from agent.trajectory import capture_service_dispatch, capture_http_response, observe_service_response

    async with httpx.AsyncClient(timeout=target.timeout_seconds, follow_redirects=True) as client:
        payload = {"model": target.model, "input": {"file_urls": [audio_url]},
                   "parameters": {"channel_id": [0],
                                  **({"language_hints": [language]} if language != "auto" else {})}}
        async with capture_service_dispatch(purpose="audio_transcription", provider="dashscope",
                model=target.model, operation="POST /api/v1/services/audio/asr/transcription",
                body=payload, profile="audio_transcription") as capture:
            submitted = await client.post(
                f"{target.base_url}/api/v1/services/audio/asr/transcription",
                headers={"Authorization": _auth_header(target.api_key), "Content-Type": "application/json",
                         "X-DashScope-Async": "enable"}, json=payload)
            submitted_data = await capture_http_response(capture, submitted)
            submitted.raise_for_status()
            task_id = str((submitted_data.get("output") or {}).get("task_id") or "")
            if not task_id:
                raise RuntimeError("DashScope transcription response did not include a task_id")

        deadline = asyncio.get_running_loop().time() + target.timeout_seconds
        finished: dict[str, Any] | None = None
        while asyncio.get_running_loop().time() < deadline:
            response = await client.get(
                f"{target.base_url}/api/v1/tasks/{task_id}",
                headers={"Authorization": _auth_header(target.api_key)},
            )
            response.raise_for_status()
            data = response.json()
            await observe_service_response(data, operation="transcription_status")
            state = str((data.get("output") or {}).get("task_status") or "").upper()
            if state in {"SUCCEEDED", "FAILED", "CANCELED", "UNKNOWN"}:
                finished = data
                break
            await asyncio.sleep(target.poll_interval_seconds)
        if finished is None:
            raise RuntimeError("DashScope transcription timed out")

        output = finished.get("output") or {}
        results = output.get("results") or []
        result = results[0] if results and isinstance(results[0], dict) else {}
        state = str(output.get("task_status") or "").upper()
        subtask_state = str(result.get("subtask_status") or "").upper()
        code = str(result.get("code") or output.get("code") or "")
        if state != "SUCCEEDED" or subtask_state not in {"", "SUCCEEDED"}:
            if "HAVE_NO_WORDS" in code.upper():
                return {
                    "text": "",
                    "duration_ms": None,
                    "model": target.model,
                    "provider": "dashscope",
                }
            detail = str(result.get("message") or output.get("message") or code or state)
            raise RuntimeError(f"DashScope transcription failed: {detail[:300]}")
        result_url = str(result.get("transcription_url") or "")
        if not result_url.startswith("https://"):
            raise RuntimeError("DashScope transcription completed without a result URL")
        downloaded = await client.get(result_url)
        downloaded.raise_for_status()
        transcript_data = downloaded.json()
        await observe_service_response(transcript_data, operation="transcription_result")

    transcripts = transcript_data.get("transcripts") or []
    text = "\n".join(
        str(item.get("text") or "").strip()
        for item in transcripts
        if isinstance(item, dict) and str(item.get("text") or "").strip()
    ).strip()
    duration_ms = (transcript_data.get("properties") or {}).get(
        "original_duration_in_milliseconds"
    )
    sentences = [
        {"from_sec": round(float(item.get("begin_time") or 0) / 1000, 2),
         "to_sec": round(float(item.get("end_time") or 0) / 1000, 2),
         "text": str(item.get("text") or "").strip()}
        for transcript in transcripts if isinstance(transcript, dict)
        for item in (transcript.get("sentences") or []) if isinstance(item, dict) and item.get("text")
    ]
    result = {
        "text": text,
        "duration_ms": duration_ms,
        "model": target.model,
        "provider": "dashscope",
    }
    words = [{"text": str(w["text"]), "from_sec": w["begin_time"] / 1000, "to_sec": w["end_time"] / 1000}
             for t in transcripts if isinstance(t, dict) for sentence in (t.get("sentences") or [])
             if isinstance(sentence, dict) for w in (sentence.get("words") or []) if isinstance(w, dict)
             and w.get("text") and isinstance(w.get("begin_time"), (int, float))
             and isinstance(w.get("end_time"), (int, float)) and w["end_time"] > w["begin_time"] >= 0]
    if words:
        result["words"] = words
    if sentences:
        # Sentence timings (footage_analyze cuts on them); absent when the
        # engine reports none, so the plain result keeps its shape.
        result["sentences"] = sentences
    return result


async def _provider_transcribe(target: VideoTranscriptionTarget, audio_url: str,
                              language: str = "zh") -> dict[str, Any]:
    if target.engine == "dashscope":
        return await _dashscope_transcribe(target, audio_url, language)

    import httpx
    from agent.trajectory import capture_service_dispatch, capture_http_response

    payload = {"model": target.model, "audio_url": audio_url, "response_format": "json"}
    async with capture_service_dispatch(purpose="audio_transcription", provider="openai_url",
            model=target.model, operation="POST /v1/audio/transcriptions", body=payload,
            profile="audio_transcription", accepted=False) as capture:
        async with httpx.AsyncClient(timeout=target.timeout_seconds, follow_redirects=True) as client:
            response = await client.post(f"{target.base_url}/v1/audio/transcriptions",
                headers={"Authorization": _auth_header(target.api_key), "Content-Type": "application/json"},
                json=payload)
        data = await capture_http_response(capture, response)
        response.raise_for_status()
        text = str(data.get("text") or "").strip()
        if not text:
            raise RuntimeError("transcription returned no spoken text")
        return {"text": text, "duration_ms": data.get("duration_ms") or data.get("durationMs"),
                "model": target.model, "provider": "openai_url"}


def _provider_state(data: dict[str, Any], route: Any = None) -> str:
    if route is not None and getattr(route, "channel", "ark") != "ark":
        from tool import video_providers

        return video_providers.normalize_state(route, data)
    value = str(data.get("status") or "").lower()
    return {
        "queued": "queued",
        "pending": "queued",
        "running": "in_progress",
        "processing": "in_progress",
        "in_progress": "in_progress",
        "succeeded": "completed",
        "success": "completed",
        "completed": "completed",
        "failed": "failed",
        "failure": "failed",
        "error": "failed",
        "cancelled": "cancelled",
        "canceled": "cancelled",
    }.get(value, "in_progress")


def _provider_video_url(data: dict[str, Any], route: Any = None) -> str:
    if route is not None and getattr(route, "channel", "ark") != "ark":
        from tool import video_providers

        return video_providers.result_video_url(route, data)
    containers = [data]
    # `metadata`: observed 2026-09-11 on the self-hosted new-api gateway when a
    # declared ark model (Seedance 2.0 on the metadata wire shape) is served by
    # the direct volcengine channel — a completed `GET /v1/videos/{id}` carries
    # the TOS link only under `metadata.url`. The sd2 parser learned the same
    # lesson on 2026-08-29; without it the paid task finalizes to "completed
    # without a video URL" and the job sticks in in_progress forever.
    for key in ("result", "data", "content", "metadata"):
        value = data.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in ("video_url", "url", "download_url", "result_url"):
            value = str(container.get(key) or "").strip()
            if value:
                return value
    return ""


async def _copy_provider_video_to_oss(url: str, oss, key: str, max_bytes: int, *, route=None, verify_size: bool = False,
                                      soundtrack=None, soundtrack_window=None, on_soundtrack_failure=None) -> int:
    import httpx

    put_url = None if soundtrack else oss.presign_put(key, "video/mp4", expires_sec=3600)
    if soundtrack:
        existing = await oss.head_object_info(key, internal=True)
        if existing and 0 < existing["size"] <= max_bytes:
            return existing["size"]
    total = 0
    timeout = httpx.Timeout(120.0, read=1800.0)
    if route is not None:
        from tool.video_comfyui import client

        source_client = client(route, timeout)
    else:
        source_client = httpx.AsyncClient(timeout=timeout, follow_redirects=True)
    async with source_client as source:
        async with source.stream("GET", url) as response:
            if response.is_error:
                raise transfer.TransferError("download", response.status_code,
                    expired=response.status_code in {401, 403} and transfer.signed_url_expired(str(response.url)))
            response.raise_for_status()
            declared = int(response.headers.get("content-length") or 0)
            if declared > max_bytes:
                raise RuntimeError("provider video exceeds configured output size limit")

            async def chunks():
                nonlocal total
                async for chunk in response.aiter_bytes(1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("provider video exceeds configured output size limit")
                    yield chunk

            if soundtrack:
                from light.motion_soundtrack import apply_stream

                return await apply_stream(oss, chunks(), original_key=soundtrack.original_key,
                                          start_sec=soundtrack.start_sec, output_key=key, max_bytes=max_bytes,
                                          window_seconds=soundtrack_window, on_failure=on_soundtrack_failure)

            headers = {"Content-Type": "video/mp4"}
            if declared:
                headers["Content-Length"] = str(declared)
            async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, write=1800.0)) as sink:
                uploaded = await sink.put(put_url, content=chunks(), headers=headers)
            if uploaded.status_code not in (200, 201, 204):
                raise transfer.TransferError("upload", uploaded.status_code)
    if total <= 0:
        raise RuntimeError("provider returned an empty video")
    head = await oss.head(key)
    if not head:
        raise RuntimeError("video is missing from OSS after upload")
    if verify_size and (head["size"] != total or (declared and declared != total)):
        raise RuntimeError("provider download and saved video sizes do not match")
    return head["size"] or total


async def _stop_transfer_in_tx(db, job, now: datetime, *, reason: str = "retry_limit") -> None:
    """End an exhausted transfer while its job row is locked."""
    from db.models.file_asset import FileAsset
    from trajectory.jobs import record_job_in_tx

    result_data = dict(job.result_data or {})
    job.status, job.error, job.completed_at, job.updated_at = "failed", transfer.LIMIT_MESSAGE, now, now
    if (job.request_data or {}).get("motion_batch"):
        from light.motion_clip_review import pending_result

        result_data = pending_result(result_data, now, reason=reason)
        job.error = motion_render.FAILURE_MESSAGES["clip_check_unavailable"]
    job.result_data = {**result_data, "transfer": {
        **transfer.state(result_data), "stopped": True, "reason": reason, "next_retry_at": None}}
    if video_ready.managed(job):
        job.result_data = {**job.result_data, "completion_delivery_pending": True}
    asset = await db.get(FileAsset, job.output_asset_id) if job.output_asset_id else None
    if asset:
        asset.status = "failed"
    await record_job_in_tx(db, job)


async def _stop_exhausted_transfer(job, *, review_error: str | None = None):
    """The budget also ends recovery when provider status lookup is unavailable."""
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        stored = await db.scalar(select(VideoJob).where(
            VideoJob.id == job.id, VideoJob.user_id == job.user_id,
        ).with_for_update())
        now = datetime.now(timezone.utc)
        if stored and stored.status == "transfer_failed":
            if review_error is not None:
                from light.motion_clip_review import KEY, retry_requested

                if (retry_requested(stored) and (stored.result_data or {}).get(KEY) == (job.result_data or {}).get(KEY)):
                    await _stop_transfer_in_tx(db, stored, now, reason=review_error)
            elif transfer.exhausted(stored.result_data, now):
                await _stop_transfer_in_tx(db, stored, now)
        return stored


async def _finalize_segment(
    job,
    data: dict[str, Any],
    ctx: ToolContext,
    settings,
    # Positional: the routing callers pass `target` as the 5th argument.
    route: Any = None,
    *,
    persist_guard=None,
) -> Any:
    source_url = _provider_video_url(data, route)
    private_comfyui = getattr(route, "channel", "") == "comfyui"
    if private_comfyui:
        from tool.video_comfyui import owns_output_url

        if not owns_output_url(route, source_url):
            raise RuntimeError("ComfyUI returned an invalid private output URL")
    elif not source_url.startswith("https://"):
        raise RuntimeError("provider marked the task completed without a video URL")
    from assets.watermark import publish_video, requires_delivery_watermark
    from core.oss import get_oss
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from light import motion_assembly

    if persist_guard is not None:
        await persist_guard()
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        stored = await db.scalar(select(VideoJob).where(
            VideoJob.id == job.id, VideoJob.user_id == job.user_id,
        ).with_for_update())
        if stored is None or stored.status not in {"queued", "in_progress", "transfer_failed"}:
            return stored
        asset = await db.get(FileAsset, stored.output_asset_id)
        result_data = dict(stored.result_data or {})
        if transfer.exhausted(result_data, now):
            await _stop_transfer_in_tx(db, stored, now)
            return stored
        if transfer.retry_after(stored, now):
            return stored
        if asset and asset.watermark and not await requires_delivery_watermark(db, asset.workspace_id, stored.session_id):
            # The delivery exemption can change before a pending segment is recovered.
            asset.watermark = None
        attempt = transfer.begin(result_data, now)
        result_data = {**result_data, "provider_status": data.get("status"), "transfer": attempt}
        motion_clip = bool((stored.request_data or {}).get("motion_batch"))
        if motion_clip:
            result_data["motion_failure"] = "clip_check_unavailable"
        stored.status, stored.result_data, stored.updated_at = "finalizing", result_data, now
        # The claim and attempt counter commit before any network I/O. A restart
        # cannot reset the budget, and a concurrent poll cannot bypass backoff.
    try:
        if not asset:
            raise RuntimeError("reserved output asset is missing")
        oss = get_oss()
        watermark = asset.watermark
        output_key = watermark["original_key"] if watermark else asset.oss_key
        postprocess = {}
        if (stored.request_data or {}).get("motion_soundtrack") and not result_data.get("soundtrack_fallback"):
            from light.motion_soundtrack import UnavailableSoundtrack, for_job, record_mix_failure

            async def record_soundtrack_failure(error):
                last_attempt = transfer.exhausted({"transfer": attempt})
                if not record_mix_failure(result_data, error, last_attempt=last_attempt):
                    return False
                if persist_guard is not None:
                    await persist_guard()
                result_data["soundtrack_fallback"] = True
                await _update_job(job.id, expected_statuses={"finalizing"}, result_data=result_data)
                return True

            try:
                postprocess["soundtrack"] = await for_job(stored, ctx)
            except UnavailableSoundtrack as exc:
                await record_soundtrack_failure(exc)
            else:
                postprocess["soundtrack_window"] = stored.request_data.get("duration")
                postprocess["on_soundtrack_failure"] = record_soundtrack_failure
        size = await _copy_provider_video_to_oss(
            source_url, oss, output_key, settings.max_provider_output_bytes,
            **({"route": route} if private_comfyui else {}),
            **({"verify_size": True} if motion_clip else {}),
            **postprocess,
        )
        if motion_clip:
            await motion_assembly.probe_clip(oss, output_key, settings.max_provider_output_bytes,
                                             number=stored.request_data["shot"], expected_size=size,
                                             seconds=int(stored.request_data.get("duration") or 15))
        if watermark:
            size = await publish_video(oss, watermark, settings.max_provider_output_bytes)
    except motion_assembly.BadSegment as exc:
        from light import motion_batch

        if persist_guard is not None:
            await persist_guard()
        return await motion_batch.reject_bad_clip(stored, asset, reason=str(exc), code=exc.code, result=result_data)
    except Exception as exc:
        if persist_guard is not None:
            await persist_guard()
        failed_at = datetime.now(timezone.utc)
        recovery = transfer.failed(attempt, exc, failed_at)
        stopped = recovery["stopped"]
        error = transfer.LIMIT_MESSAGE if recovery["reason"] == "retry_limit" else _public_error(exc)
        if motion_clip and stopped:
            from light.motion_clip_review import pending_result

            result_data = pending_result(result_data, failed_at, reason=recovery["reason"])
            error = motion_render.FAILURE_MESSAGES["clip_check_unavailable"]
        await _update_job(
            job.id,
            status="failed" if stopped else "transfer_failed",
            error=error,
            result_data={**result_data, "transfer": recovery,
                         **({"completion_delivery_pending": True} if stopped and video_ready.managed(job) else {})},
            completed_at=failed_at if stopped else None,
        )
        await _mark_asset(job.output_asset_id, status="failed" if stopped else "pending")
        return await _owned_job(job.id, ctx, "segment")
    if motion_clip:
        result_data.pop("motion_failure", None)
    if persist_guard is not None:
        await persist_guard()
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    await _mark_asset(job.output_asset_id, status="ready", size=size,
                      **({"expected_key": asset.oss_key} if watermark else {}))
    credits = None
    try:
        from billing.media import settle_generation

        request = job.request_data if isinstance(job.request_data, dict) else {}
        requested = request.get("duration")
        credits = await settle_generation(
            job, asset, model_id=job.model or "", resolution=request.get("resolution"),
            duration_sec=float(requested) if isinstance(requested, (int, float)) and requested > 0 else None,
        )
    except Exception as exc:  # billing must never strand a finished, paid video
        log.warning(f"video job {job.id}: settlement failed: {type(exc).__name__}: {exc}")
    from light.remake_case import owns_job as is_grouped_remake
    from light.shot_editor import KEY_PREFIX as SHOT_EDIT_PREFIX
    await _update_job(
        job.id,
        status="completed",
        result_data={**result_data, "transfer": {**attempt, "stopped": False, "next_retry_at": None},
                     "completion_delivery_pending": not (is_grouped_remake(job) or
                                                          job.idempotency_key.startswith(SHOT_EDIT_PREFIX)),
                     "usage": usage, "provider_status": data.get("status"), "bytes": size,
                     "credits": format(credits.normalize(), "f") if credits is not None else None},
        error=None,
        completed_at=datetime.now(timezone.utc),
    )
    return await _owned_job(job.id, ctx, "segment")


def _reuse_origin_lines(job) -> list[str]:
    """Keep legacy content-cache receipts honest without exposing their source owner."""
    result = getattr(job, "result_data", None)
    if not isinstance(result, dict) or result.get("reuse") is not True:
        return []
    return [
        "generation_origin=reused_existing",
        "new_generation=false",
        "generation_instruction=This job copied an existing video; no new provider generation "
        "was performed. Do not describe it as regenerated. A requested fresh take needs a new submit key.",
    ]


def _job_lines(
    job,
    asset=None,
    *,
    queue_position: int | None = None,
    retry_after: int | None = 5,
    credits: str | None = None,
) -> list[str]:
    lines = [f"job_id={job.id}", f"status={job.status}", *_reuse_origin_lines(job)]
    roles = (getattr(job, "request_data", None) or {}).get("roles")
    if getattr(job, "kind", None) == "segment" and isinstance(roles, list):
        roles = [role for role in roles if isinstance(role, str)]
        lines.append(f"reference_roles={','.join(roles) if roles else 'none'}")
    if (getattr(job, "request_data", None) or {}).get("background_review"):
        lines.append("background_review=true; await_ready returns the picture, speech and timings.")
    production_id = getattr(job, "production_id", None)
    segment_id = getattr(job, "segment_id", None)
    if production_id:
        lines.append(f"production_id={production_id}")
    if segment_id:
        lines.append(f"segment_id={segment_id}")
    character_reference = (job.request_data or {}).get("character_reference_asset_id")
    if character_reference:
        lines.append(f"character_reference_asset_id={character_reference}")
    if (job.request_data or {}).get("comfy_worker"):
        lines.append(f"comfy_worker={job.request_data['comfy_worker']}")
    if job.provider_task_id:
        lines.append(f"provider_task_id={job.provider_task_id}")
    if job.sandbox_job_id:
        lines.append(f"sandbox_job_id={job.sandbox_job_id}")
    if queue_position is not None:
        lines.append(f"queue_position={queue_position}")
    if retry_after is not None and job.status not in _SEGMENT_TERMINAL | _RENDER_TERMINAL:
        lines.append(f"retry_after_seconds={retry_after}")
    if asset and asset.status == "ready":
        lines.extend(
            [
                f"asset_id={asset.id}",
                f"name={asset.name}",
                f"bytes={asset.size}",
                (
                    "delivery_instruction=this video is attached to the reply as a playable "
                    "card with its own download button; to hand it to the user again in a "
                    "later reply call video_generate action=attach with this asset_id. "
                    "Never write a markdown link or URL for it: asset links are not "
                    "clickable in the app and expire."
                ),
                (
                    "workspace_instruction=for bash/share_file use only workspace_path; "
                    "if absent, call video_generate action=fetch with this asset_id "
                    "to obtain the actual workspace path"
                ),
            ]
        )
        if getattr(job, "kind", None) == "render":
            lines.append(
                "handoff_instruction=use the attached final-video card or "
                "action=attach; never construct a markdown URL from path or asset_id"
            )
    if credits is not None and job.status == "completed":
        from billing.media import billing_status_lines

        lines.append(f"credits={credits}")
        lines += billing_status_lines()
    if (getattr(job, "result_data", None) or {}).get("soundtrack_fallback"):
        from light.motion_soundtrack import fallback_notice

        lines.append(f"delivery_notice={fallback_notice()}")
    if message := motion_render.failure_feedback(job) or job.error:
        lines.append(f"error={message}")
    if getattr(job, "kind", None) == "segment" and job.status == "completed" and production_id and segment_id:
        lines.extend(
            [
                f"transcription_idempotency_key={production_id}:{segment_id}:stt",
                "next_action=video_transcribe.submit",
                (
                    "instruction=generation is terminal; do not call video_generate again; "
                    "submit video_transcribe for this segment, then wait on the returned "
                    "transcription job_id"
                ),
            ]
        )
    return lines


async def _tool_job_lines(job, ctx: ToolContext, asset=None, *, retry_after: int | None = 5) -> list[str]:
    from billing.denomination import ONE, present_tool_credits, snapshot_ratio

    result = getattr(job, "result_data", None) or {}
    if job.status != "completed" or result.get("credits") is None:
        return _job_lines(job, asset, retry_after=retry_after)
    prefix = "compose" if getattr(job, "kind", None) == "compose" else "generate"
    quote = (job.request_data or {}).get("billing_quote") or {}
    credits = await present_tool_credits(
        result["credits"], ctx.session_id, usage_key=f"{prefix}:{job.id}",
        recorded_ratio=snapshot_ratio(quote.get("snapshot")) if quote else ONE,
    )
    return _job_lines(job, asset, retry_after=retry_after, credits=credits)


def _job_snapshot_version(job) -> int:
    """Return an opaque monotonic-enough version for a persisted job snapshot."""
    updated_at = getattr(job, "updated_at", None)
    if not updated_at:
        return 0
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return max(0, int(updated_at.timestamp() * 1_000_000))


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
    asset = await _job_asset(job)
    version = _job_snapshot_version(job)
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
        _finalize_segment(job, data, ctx, settings, target),
        name=f"video-finalize:{job.id}",
    )
    _SEGMENT_FINALIZATION_TASKS[job.id] = task
    task.add_done_callback(
        lambda done, job_id=job.id: _forget_segment_finalization(job_id, done)
    )
    return task


async def _job_asset(job):
    if not job or not job.output_asset_id:
        return None
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    async with get_db_session() as db:
        return (
            await db.execute(
                select(FileAsset).where(
                    FileAsset.id == job.output_asset_id,
                    FileAsset.user_id == job.user_id,
                )
            )
        ).scalar_one_or_none()


async def _input_content_digests(inputs: list[Any], oss, *, provider_keys=None) -> list[dict[str, Any]] | None:
    """Content identity ("etag:size") per input, or None to skip dedupe.

    Any input without an ETag disables dedupe for the whole request: a miss
    only costs a paid call we would have made anyway, a false hit ships the
    wrong video.
    """
    digests: list[dict[str, Any]] = []
    for row in inputs:
        try:
            head = await oss.head((provider_keys or {}).get(row.id, row.oss_key))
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
    refs: list[Any], ctx: ToolContext, *, private_voice: bool = False,
) -> tuple[list[Any], list[str]]:
    """Resolve open-mode inputs, returning (asset rows, per-row role)."""
    from db.models.file_asset import MOTION_VOICE_REFERENCE_ID_PREFIX
    rows: list[Any] = []
    roles: list[str] = []
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        protected_voice = ref.asset_id.startswith(MOTION_VOICE_REFERENCE_ID_PREFIX)
        options = {"private_voice": True} if private_voice and ref.role == "reference_audio" and protected_voice else {}
        row = await _find_owned_asset(ref.asset_id, ctx, **options)
        if protected_voice and (not row or _asset_kind(row.mime) != "audio"):
            raise _RequestError("模板音色参考暂不可用，请重新确认改编。")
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

_SPOKEN_PUNCT = re.compile(r"[\s。！？；：，、,.!?;:…·~—\-\"\'“”‘’（）()《》<>【】\[\]]+")
_SPOKEN_FILLERS = "嗯呃唔诶哦噢喔呀啊吧呢啦嘛"


def normalize_spoken_text(value: str) -> str:
    """What is audible: punctuation, fillers, letter case and Unicode form do not count (mirrors lint_prompt.py)."""
    import unicodedata
    compact = _SPOKEN_PUNCT.sub("", unicodedata.normalize("NFC", value or "")).casefold()
    return compact.translate({ord(char): None for char in _SPOKEN_FILLERS})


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

    The conversation owns the video model and resolution (tool.video_model_card):
    the person's composer pick, else the default tier, which the first submit
    locks onto the conversation. A request for anything else files a switch
    card instead of running (``may_ask``), or is refused when no card can be
    shown. Other defaults come from the model's own declaration, never from a
    hard-coded house style: a caller who says 16:9 gets 16:9.
    """
    from core.config import get_config
    from light.motion_workshop_media import KEY_PREFIX, SESSION_ENTRY, check_submission, require_scope
    from tool import video_providers
    from tool import video_model_card

    config = get_config()
    settings = config.video_generation
    requested_model = (args.model or "").strip()
    requested_resolution = (args.resolution or "").strip()
    session_row, selected_model, selected_resolution = await video_model_card.session_state(ctx)
    form = getattr(session_row, "light_production", None) or {}
    pinned_motion = motion_render.current_pin(form) if isinstance(args, MotionTake) else None
    motion_approval = None
    if isinstance(args, WorkshopTake):
        from db.base import get_db_session

        async with get_db_session() as db:
            await require_scope(db, ctx, session_row)
        model, resolution = check_submission(ctx, args, config)
    elif (args.idempotency_key or "").startswith(KEY_PREFIX) or getattr(session_row, "light_entry", None) == SESSION_ENTRY:
        raise _RequestError("工坊生成必须由草稿操作提交。")
    elif isinstance(args, MotionTake):
        if (not pinned_motion or session_row.workspace_id != ctx.workspace_id or session_row.is_deleted
                or session_row.light_entry != "video"):
            raise motion_render.ApprovalRequired("请从当前动作模板制作流程确认并提交改编。")
        motion_render.validate_parameters(args, pinned_motion)
        if args.action == "submit":
            motion_approval = motion_render.approval(form, args)
        model = motion_render.model(pinned_motion)
        resolution = motion_render.resolution(pinned_motion, requested_resolution, selected_resolution)
    elif motion_render.guided_motion(ctx, form) or motion_render.reserved_key(form, args.idempotency_key):
        raise motion_render.ApprovalRequired("动作模板制作请先确认改编，再单独调用 video_generate(action=submit_motion)。")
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
        locked = (video_model_card.VideoChoice(
                      selected_model, selected_resolution or video_model_card.default_resolution(config, selected_model))
                  if selected_model else video_model_card.default_choice(config))
        wanted_model = requested_model or locked.model
        wanted = video_model_card.VideoChoice(
            wanted_model,
            requested_resolution or (locked.resolution if wanted_model == locked.model
                                     else video_model_card.default_resolution(config, wanted_model)))
        if config.model_tiers.product_video and not any(
            row.offers(wanted.model, wanted.resolution) for row in config.model_tiers.video
        ):
            raise _RequestError("请在输入框选择当前可用的视频档位和画质，再继续生成。")
        if wanted != locked:
            if may_ask and not getattr(session_row, "parent_id", None):
                # Suspends this call until the person answers; returns only when
                # no card can be shown here (nested call, no persisted part).
                await video_model_card.ask_switch(ctx, config, locked, wanted, picked=bool(selected_model))
            if config.model_tiers.product_video:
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
    generate_audio = (
        (True if pinned_motion else settings.default_generate_audio) if args.generate_audio is None else args.generate_audio
    )
    watermark = settings.default_watermark if args.watermark is None else args.watermark
    if watermark and ctx.workspace_id:
        from assets.watermark import requires_delivery_watermark
        from db.base import get_db_session

        async with get_db_session() as db:
            watermark = not await requires_delivery_watermark(db, ctx.workspace_id, ctx.session_id)
    run = ((getattr(session_row, "light_production", None) or {}).get("run") or {}) if getattr(ctx, "guided_video_render", False) else {}
    if template := getattr(ctx, "fixed_video_template", None):
        if run.get("job_prefix") != template.prefix:
            raise _RequestError("The confirmed template run changed. Resume the current run in the App.")
        if args.shot is not None:
            duration = max(duration, template.minimum_take_duration(args.shot))
    output_language = getattr(ctx, "production_output_language", "") or run.get("output_language")
    channel = getattr(declared, "channel", "")
    native_h3 = channel in {"comfyui", "jusuanhub"}
    prompt, spoken_line = resolve_spoken_line(
        args.prompt or "", spoken_line=args.spoken_line, no_speech=args.no_speech,
        generate_audio=bool(generate_audio), native_dialogue=native_h3,
        legacy_cloud=channel == "jusuanhub", output_language=output_language or "",
    )
    if ((pinned_motion and pinned_motion["motion_spec"].get("use_original_soundtrack"))
            or (isinstance(args, WorkshopTake) and args.soundtrack)):
        from light.motion_soundtrack import SILENT_PERFORMANCE

        prompt = f"{prompt}\n{SILENT_PERFORMANCE}"
        if len(prompt) > 7000:
            raise _RequestError("含无对白要求在内，秘塔 H3 提示词不得超过 7000 字。")
    if output_language and not native_h3:
        language_value = json.dumps(output_language, ensure_ascii=False)
        direction = f"Language of all visible copy and any spoken lines: {language_value}. "
        marker = "integrated_multimodal_description:"
        if marker in prompt:
            prompt = prompt.replace(marker, marker + " " + direction, 1)
        else:
            prompt = direction + prompt
    if not pinned_motion and run.get("perfect_film") is False and args.action == "submit" and run.get("job_prefix"):
        # One stable slot per shot makes concurrent/resumed direct submissions idempotent.
        suffix = (args.idempotency_key or "").removeprefix(run["job_prefix"] + ":")
        match = re.fullmatch(r"shot([1-9]\d*)(?::retry:([1-9]\d*))?", suffix)
        if (not (args.idempotency_key or "").startswith(run["job_prefix"] + ":") or not match
                or (args.shot and args.shot != int(match[1]))):
            raise _RequestError(f"Direct assembly uses {run['job_prefix']}:shotN (N is the shot number). Reuse its existing job.")
        if match[2]:
            attempt = int(match[2])
            previous = run["job_prefix"] + ":shot" + match[1] + (f":retry:{attempt-1}" if attempt > 1 else "")
            prior = await _existing_job_for_key(ctx, "segment", previous)
            if not prior or prior.status not in {"failed", "cancelled"}:
                raise _RequestError("A technical retry requires the preceding shot attempt to have failed. Reuse the existing shot.")
    h3_profile = None
    if getattr(declared, "channel", "") == "comfyui":
        from tool.video_template import effective_h3_profile, verify_third_wish_line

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
        **({"motion_pin": pinned_motion, "motion_args": args, "motion_approval": motion_approval} if pinned_motion else {}),
        **({"motion_workshop": True} if isinstance(args, WorkshopTake) else {}),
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


async def remaining_daily_submits(ctx: ToolContext) -> int | None:
    from core.config import get_config

    limit = get_config().video_generation.daily_job_limit
    return max(0, limit - await _daily_submit_count(ctx)) if limit > 0 else None


async def _daily_submit_count(ctx: ToolContext) -> int:
    from sqlalchemy import func

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from light.motion_workshop_media import KEY_PREFIX

    since = datetime.now(timezone.utc) - timedelta(days=1)
    async with get_db_session() as db:
        return int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(VideoJob)
                    .where(
                        VideoJob.user_id == ctx.user_id,
                        VideoJob.kind == "segment",
                        VideoJob.created_at >= since,
                        ~VideoJob.idempotency_key.startswith(KEY_PREFIX, autoescape=True),
                    )
                )
            ).scalar_one()
            or 0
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
    from tool import video_providers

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


def _model_capability_lines(config, unavailable: dict[str, dict[str, Any]] | None = None) -> list[str]:
    """The declared registry, rendered for the agent.

    The relay publishes no model or pricing endpoint, so this registry is the
    only description of what each model accepts. Reading it here beats copying
    it into a skill document that then drifts.
    """
    settings = config.video_generation
    lines = [f"default_model={settings.model}", ""]
    from core.model_tiers import VIDEO_QUALITY_LABELS, video_quality
    from tool.video_providers import effective_reference_support, selectable_video_models

    product_pairs = {}
    if config.model_tiers.product_video:
        for row in config.model_tiers.video:
            for resolution in row.resolutions:
                product_pairs.setdefault(row.model_for(resolution), {})[resolution] = row.label
    if product_pairs:
        lines.append("Use the tier and quality labels in user-facing text. IDs and resolution values are tool inputs.")
    for entry in selectable_video_models(settings):
        preset = product_pairs.get(entry.id)
        if config.model_tiers.product_video and preset is None:
            continue
        reference_support = effective_reference_support(entry)
        parts = [f"id={entry.id}"]
        if preset:
            parts.append("tier=" + "/".join(dict.fromkeys(preset.values())))
        elif entry.name:
            parts.append(f"name={entry.name}")
        if entry.tier and not preset:
            parts.append(f"tier={entry.tier}")
        resolutions = list(preset) if preset else entry.resolutions
        if resolutions:
            parts.append(f"resolutions={'/'.join(resolutions)}")
        if preset:
            parts.append("qualities=" + "/".join(
                f"{label}·{VIDEO_QUALITY_LABELS[video_quality(res)]}" for res, label in preset.items()
            ))
        if entry.ratios:
            parts.append(f"ratios={'/'.join(entry.ratios)}")
        if entry.duration_range:
            low, high = entry.duration_range
            parts.append(f"duration={low}-{high}s")
        if entry.supports_smart_duration:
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
        if entry.channel == "runninghub":
            parts.append(
                "routing=resolve conversation intent first; no assets: text-to-video; explicit first_frame plus optional "
                "last_frame: image-to-video; generic/multi-image references unsupported; never infer frame roles from "
                "count/order; frames inherit their picture ratio, and the backend pads or compresses a provider-only "
                "copy when needed; prompt<=2048 characters"
            )
        if entry.channel == "comfyui":
            from tool.video_comfyui import direct_endpoint

            provider = config.provider.get(entry.provider or (settings.channel_providers or {}).get("comfyui", ""))
            if provider and provider.options.get("workers"):
                parts.append("routing=Short Drama Workbench Hybrid, 10 steps or poster 12; supports first/last frames, visual/audio references and poster_motion_region")
            elif provider and direct_endpoint(provider.base_url):
                parts.append("routing=Turbo FL2VA 8 steps for text or optional first_frame/last_frame; "
                             "Ref2VA 4 steps for reference_image/video/audio, optionally combined with first_frame "
                             "and last_frame in the same shot; anchors do not consume R2V Picture slots. "
                             "Gallery templates use Hybrid B25-49 throughout: 10 steps for action, 12 for poster. "
                             "For identical poster endpoints, poster_motion_region selects the rectangle to animate.")
            else:
                parts.append("routing=workbench 10 steps; first_frame plus optional last_frame OR "
                             "R2V reference_image/video/audio")
            parts.append("audio needs a visual input, max 3 audio clips; h3_profile=poster for locked artwork "
                         "(12 steps); use minimax-h3 for prompt format")
        if entry.channel == "dashscope":
            parts.append("routing=first_frame plus optional last_frame OR reference_image/video/audio; never mix frame roles with reference roles; last_frame requires first_frame; image<=10, video<=5, audio<=5; total reference video/audio duration each<=15s; input+output video duration<=30s; prompt<=20000 characters; output=30fps")
        if entry.channel == "jusuanhub":
            parts.append("routing=first_frame plus optional last_frame OR visual/audio references; no mixing; "
                         "image<=9 (8 with video), video<=1, audio<=3, total<=12; "
                         "audio requires a visual reference; prompt<=7000; native audio and no watermark; use minimax-h3 for prompt format")
        if entry.channel == "sd2" and not reference_support["video"] and entry.supports_reference_video:
            parts.append("routing=this configured adapter cannot carry video references; do not infer native vendor capabilities or silently extract/rebuild frames")
        if unavailable and entry.id in unavailable:
            parts.append(f"availability={_availability_text(unavailable[entry.id])}")
        lines.append("  " + "  ".join(parts))
    if not settings.models:
        lines.append("  (no models declared; the configured default is used for every request)")
    return lines


async def _execute_models(ctx: ToolContext) -> ToolResult:
    from core.config import get_config

    config = get_config()
    unavailable = await _recently_unavailable_models(config)
    lines = _model_capability_lines(config, unavailable)
    chosen = await _session_video_model_id(ctx)
    if chosen:
        lines.insert(1, f"person_selected_model={chosen}")
    else:
        from tool.video_model_card import default_choice
        default = default_choice(config)
        lines.insert(1, f"conversation_video_model={default.model} {default.resolution} (default; the first "
                        "submit keeps it for this conversation. Omit model and resolution to use it.)")
    from assistant.model_choices import business_video_tiers
    from api.metadata import _video_models
    models = _video_models(config)
    tiers = business_video_tiers(config, models)
    lines.append("business_video_tiers=" + json.dumps(tiers, ensure_ascii=False))
    lines.append("Use business tier names in conversation; preserve exact models internally. Compare supported specifications and materials only; do not quote credits or add a pricing confirmation.")
    return ToolResult(
        title="Video models",
        output="\n".join(lines),
        metadata={"models": [entry["id"] for entry in models],
                  "unavailable_models": sorted(unavailable)},
    )


async def _prepare_provider_inputs(target, approved, inputs, roles, ctx, *, save_copies=False) -> dict[str, str]:
    from core.config import get_config
    from db.models.file_asset import MOTION_REFERENCE_ID_PREFIX
    from tool import video_providers

    provider_keys = {}
    if pinned_motion := approved.get("motion_pin"):
        provider_keys = await motion_render.validate_inputs(ctx, approved["motion_args"], pinned_motion, inputs, roles)
    elif any(row.id.startswith(MOTION_REFERENCE_ID_PREFIX) for row in inputs):
        raise motion_render.ApprovalRequired("动作模板白模只能用于其已确认的模板镜头。")
    workflow = None if pinned_motion else getattr(ctx, "production_template_workflow", None)
    if workflow and (getattr(ctx, "production_video_spec", None) or {}).get("mode") != "replace":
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
    declared = video_providers.declared_model(target.model, get_config())
    if (declared and "reference_audio" in roles and (pinned_motion or approved.get("motion_workshop"))
            and "supports_reference_audio" not in declared.model_fields_set):
        from tool.video_jusuanhub import METASO_MODEL

        # Older template route declarations predate the native audio capability.
        # Leave explicitly configured capability switches and ordinary generation alone.
        if target.model == METASO_MODEL and target.channel == "jusuanhub":
            declared = declared.model_copy(update={"supports_reference_audio": True})
    video_providers.validate_request(
        target,
        resolution=approved["resolution"],
        ratio=approved["ratio"],
        duration=approved["duration"],
        generate_audio=approved["generate_audio"],
        input_mimes=[row.mime for row in inputs],
        declared=declared,
        roles=tuple(roles),
        prompt=approved["prompt"],
        watermark=approved["watermark"],
    )
    if getattr(target, "channel", "ark") == "runninghub" and inputs:
        from tool.video_runninghub import prepare_frame_assets

        frames = await prepare_frame_assets(inputs, roles, user_id=ctx.user_id, save_copies=save_copies)
        return {**frames, **provider_keys}
    if getattr(target, "channel", "ark") == "jusuanhub":
        from tool.video_jusuanhub import validate_sizes

        validate_sizes(inputs, roles)
    if getattr(target, "channel", "ark") == "comfyui":
        from tool.video_comfyui import (
            REFERENCE_SIZE_ERROR, extended_inputs, reference_size_limit, validate_poster_motion_region,
        )

        if any(not 0 < row.size <= reference_size_limit(role) for row, role in zip(inputs, roles, strict=True)):
            raise _RequestError(REFERENCE_SIZE_ERROR)
        if approved.get("poster_motion_region") is not None:
            validate_poster_motion_region(approved["poster_motion_region"], approved.get("h3_profile"),
                                         extended_inputs(target),
                                         {role: row.oss_key for role, row in zip(roles, inputs, strict=True)})
    return provider_keys


async def _execute_validate(args: VideoGenerateArgs, ctx: ToolContext) -> ToolResult:
    """Validate capabilities and owned inputs, including the motion confirmation quote."""
    from core.config import get_config
    from tool.video_runninghub import FrameValidationError

    try:
        approved = await _resolve_open_submission(args, ctx, may_ask=False)
        target, _settings = _configured_target(approved["model"])
        private_voice = {"private_voice": True} if approved.get("motion_pin") else {}
        inputs, roles = await _resolve_open_inputs(approved["input_assets"], ctx, **private_voice)
        await _prepare_provider_inputs(target, approved, inputs, roles, ctx)
        quote = None
        if pinned_motion := approved.get("motion_pin"):
            price = await _quote_motion(approved, roles, ctx)
            duration = motion_render.segment(pinned_motion, approved["shot"])["duration_sec"]
            quote = {"credits": str(price.credits), "model_id": price.model_id, "tier": price.tier,
                     "reference_seconds": duration, "output_seconds": duration}
    except Exception as exc:
        return ToolResult.failure(
            "This request would be rejected", _public_error(exc), "video_validation_failed",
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
        *([f"estimated_credits={quote['credits']}"] if quote else []),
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
        if not (pinned_motion and role == "reference_audio")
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
                  "model_unavailable": bool(unavailable), **({"quote": quote} if quote else {})},
    )


async def _quote_motion(approved, roles, ctx):
    options = {"number": approved["shot"]} if (approved.get("shot") or 1) > 1 else {}
    price = await motion_render.quote(ctx.session_id, approved["motion_pin"], approved["resolution"],
                                     roles.count("reference_image"), **options)
    if price.credits is None:
        raise _RequestError("此动作模板的所选清晰度暂无积分报价，请换一个清晰度后重试。")
    if approval := approved.get("motion_approval"):
        if not motion_render.prices_equal(price.credits, approval["approved_credits"]):
            raise motion_render.QuoteChanged("这次生成的积分报价已变更，请重新展示确认卡后再提交。")
    return price


async def validate_motion(take: MotionTake, ctx: ToolContext) -> ToolResult:
    """Run the same guard and live quote used at submit, without dispatching."""
    return await _execute_validate(take.model_copy(update={"action": "validate"}), ctx)


async def _load_motion_take(ctx: ToolContext) -> MotionTake | ToolResult:
    from light import motion_batch
    from tool.video_model_card import session_state, unattended

    await ctx.assert_run_current()
    session, _, _ = await session_state(ctx)
    form = getattr(session, "light_production", None) or {}
    state = motion_render.state(form)
    run = form.get("run") or {}
    if (session is None or session.is_deleted or session.workspace_id != ctx.workspace_id
            or session.light_entry != "video" or session.parent_id or unattended(session, ctx.session_id)
            or not motion_render.current_pin(form) or not state.get("approved_request")):
        raise motion_render.ApprovalRequired("请先确认当前动作模板的改编，再提交视频生成。")
    if motion_batch.is_batch(motion_render.current_pin(form)):
        return await motion_batch.submit(ctx, form)
    try:
        return MotionTake.model_validate({**state["approved_request"], "action": "submit",
                                          "idempotency_key": run["job_prefix"] + motion_render.SUFFIX})
    except (TypeError, ValidationError) as exc:
        raise motion_render.ApprovalRequired("已确认的改编需要刷新，请重新展示确认卡。") from exc


async def _execute_fetch(args: VideoGenerateArgs, ctx: ToolContext) -> ToolResult:
    """Put an owned video asset into the workspace so bash tools can edit it."""
    from light import motion_batch

    if not ctx.sandbox:
        return ToolResult(
            title="No sandbox",
            output="Materializing an asset into the workspace needs the user's cloud desktop.",
        )
    asset = None
    if args.asset_id:
        asset = await _find_owned_asset(args.asset_id, ctx)
    elif args.job_id:
        job = await _owned_job(args.job_id, ctx, "segment")
        asset = await _job_asset(job) if job and not motion_batch.is_child(job) else None
    if not asset or asset.status != "ready":
        return ToolResult(
            title="Asset not available",
            output="No ready asset owned by this user matches that id.",
        )
    try:
        path = await _materialize_asset(asset, ctx)
    except Exception as exc:
        return ToolResult(title="Could not deliver the asset", output=_public_error(exc))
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
    from light import motion_batch
    from tool.asset_delivery import attach_owned_asset, find_owned_ready_asset

    asset = None
    job = None
    if args.asset_id:
        asset = await find_owned_ready_asset(args.asset_id, ctx)
    if asset is None and args.job_id:
        job = await _owned_job_any_kind(args.job_id, ctx)
        asset = await _job_asset(job) if job and not motion_batch.is_child(job) else None
    if not asset or asset.status != "ready":
        return ToolResult(
            title="Asset not available",
            output="No ready asset owned by this user matches that id.",
            metadata={"error": True},
        )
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
        from db.base import get_db_session
        from db.models.video_job import VideoJob
        async with get_db_session() as db:
            await db.execute(update(VideoJob).where(
                VideoJob.output_asset_id == asset.id, VideoJob.user_id == ctx.user_id,
                VideoJob.attached_message_id.is_(None),
            ).values(attached_message_id=ctx.message_id, updated_at=datetime.now(timezone.utc)))
    return result


async def _owned_job_any_kind(job_id: str, ctx: ToolContext):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return (
            await db.execute(
                select(VideoJob).where(VideoJob.id == job_id, VideoJob.user_id == ctx.user_id)
            )
        ).scalar_one_or_none()


async def _try_materialize(job, ctx: ToolContext) -> str | None:
    """Best-effort delivery of a finished video into the workspace.

    Editing happens in the sandbox with ffmpeg, so a finished take is only
    useful once it has landed there. This must never fail the call that
    produced it: with no sandbox, or a flaky pull, the download URL still
    stands and action="fetch" can retry later.
    """
    if job.status != "completed" or not getattr(ctx, "sandbox", None):
        return None
    try:
        asset = await _job_asset(job)
        if not asset or asset.status != "ready":
            return None
        return await _materialize_asset(asset, ctx)
    except Exception as exc:
        log.info(f"workspace delivery skipped for {job.id}: {type(exc).__name__}: {exc}")
        return None


async def _materialize_asset(asset, ctx: ToolContext) -> str:
    """Copy one OSS asset into the sandbox workspace, returning its path."""
    from core.oss import get_oss
    from sandbox.assets import deliver

    paths = await deliver(
        ctx.sandbox,
        getattr(ctx.sandbox, "base_url", "") or ctx.session_id,
        get_oss(),
        [asset],
        user_id=ctx.user_id,
        workspace_id=getattr(ctx, "workspace_id", None),
    )
    if not paths:
        raise RuntimeError("the sandbox reported no delivered path")
    return paths[0]


async def _run_rejected_submission(ctx: ToolContext, target: Any):
    """Stop key/parameter retries after rejection or an uncertain RunningHub POST.

    This is scoped to the server-owned run, user, session, model and route.
    A later user turn can try again after configuration has been repaired;
    historical failures do not permanently lock a conversation.
    """
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from tool.video_providers import provider_route_fingerprint
    from sqlalchemy import JSON, type_coerce

    run_id = getattr(ctx, "run_id", "")
    if not run_id or not ctx.session_id:
        return None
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
            type_coerce(VideoJob.result_data, JSON)["submit_error"]["submission_outcome"].as_string().in_(["rejected", "ambiguous"]),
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
    from tool import video_providers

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


def _rejected_submission_result(job_id: str, detail: dict, *, blocked: bool = False) -> ToolResult:
    ambiguous = detail.get("submission_outcome") == "ambiguous"
    unavailable = bool(detail.get("unavailable")) and not ambiguous
    lines = [f"job_id={job_id}", "status=failed",
             f"submission_outcome={detail.get('submission_outcome', 'rejected')}", detail["message"]]
    if unavailable:
        lines += _unavailable_lines(detail)
    else:
        lines.append(
            "do_not_resubmit=true; stop this assistant run and report the error. "
            "Do not change the prompt, model or idempotency key to retry. "
            + ("An operator must check the RunningHub task history before a new paid attempt."
               if ambiguous else "A new user turn may retry after the configuration or request is corrected.")
        )
    return ToolResult(
        title=("Video submission needs operator review" if ambiguous else
               "Video submission blocked after rejection" if blocked else
               "Video model unavailable" if unavailable else "Video generation request rejected"),
        output="\n".join(lines),
        metadata={**detail, "job_id": job_id, "status": "failed", "error": True,
                  "do_not_resubmit": True, "submission_blocked": blocked},
    )


async def _execute_list(ctx: ToolContext) -> ToolResult:
    """Every generation of this conversation, oldest first, for recovery.

    A completion wake names one job. After an interrupted or failed turn the
    others were invisible: a continuation fetched one finished shot, asked
    for the storyboard again and could have paid to regenerate the rest
    (measured 2026-10-26: five shots completed upstream, one retrieved).
    """
    from sqlalchemy import JSON, type_coerce

    from db.base import get_db_session
    from db.models.video_job import VideoJob

    if not ctx.session_id:
        return ToolResult(title="No conversation", output="jobs=0\nThis call needs a conversation.")
    async with get_db_session() as db:
        jobs = list((await db.execute(select(VideoJob).where(
            VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id,
            VideoJob.kind.in_(("segment", "render")),
            or_(VideoJob.kind == "render", type_coerce(VideoJob.request_data, JSON)["motion_batch"].as_string().is_(None)),
        ).order_by(VideoJob.created_at.desc()).limit(_LIST_LIMIT))).scalars())
    jobs.reverse()
    if not jobs:
        return ToolResult(title="No video jobs in this conversation",
                          output="jobs=0\nNothing was generated in this conversation yet.",
                          metadata={"jobs": []})
    lines, rows = [f"jobs={len(jobs)}"], []
    for job in jobs:
        request = job.request_data if isinstance(job.request_data, dict) else {}
        asset = await _job_asset(job) if job.status == "completed" else None
        ready = bool(asset and asset.status == "ready")
        fields = [f"job_id={job.id}", f"kind={job.kind}", f"status={job.status}"]
        fields += [f"{key}={request[key]}" for key in ("shot", "duration", "resolution", "ratio")
                   if request.get(key) not in (None, "")]
        if ready:
            fields.append(f"asset_id={asset.id}")
        fields.append(f"shown_in_chat={'true' if job.attached_message_id else 'false'}")
        lines.append(" ".join(fields))
        lines.extend(_reuse_origin_lines(job))
        prompt = " ".join(str(job.prompt or "").split())
        if prompt:
            lines.append("  prompt=" + (prompt if len(prompt) <= _LIST_PROMPT_CHARS
                                       else prompt[:_LIST_PROMPT_CHARS - 1] + "…"))
        if job.status == "failed" and (message := motion_render.failure_feedback(job) or job.error):
            lines.append("  error=" + str(message)[:200])
        rows.append({"job_id": job.id, "status": job.status, "shot": request.get("shot"),
                     "asset_id": asset.id if ready else None})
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


async def _fixed_shot_request(args: VideoGenerateArgs, ctx: ToolContext) -> VideoGenerateArgs | ToolResult:
    from light.fixed_template import shot_jobs

    template = ctx.fixed_video_template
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
            asset = await _job_asset(job)
            if job.status == "completed":
                await _attach_completed(job, ctx)
            details = {"job_id": job.id, "shot": number, "status": job.status, "reused": True}
            output = "\n".join(await _tool_job_lines(job, ctx, asset))
            if job.status in {"failed", "cancelled"}:
                return ToolResult.failure("Existing template shot did not complete", output, "video_shot_failed", **details)
            return ToolResult(title="Using existing template shot", output=output, metadata=details)
        failure = (job.result_data or {}).get("submit_error") or {}
        if failure.get("submission_outcome") == "ambiguous" or (
            not job.provider_task_id and "outcome may be ambiguous" in (job.error or "")
        ):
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


async def _existing_submission_result(job, asset, ctx) -> ToolResult:
    if job.status == "completed":
        await _attach_completed(job, ctx)
    lines = await _tool_job_lines(job, ctx, asset)
    ambiguous = job.status == "submitting" and not job.provider_task_id
    if ambiguous:
        lines.extend([
            "recovery=ambiguous_submit_without_provider_task_id",
            "instruction=do_not_resubmit; cancel or obtain operator review before creating a revision",
        ])
    if reason := motion_render.failure_reason(job):
        return ToolResult.failure("动作模板生成未完成", "\n".join(lines), "motion_generation_failed",
                                  job_id=job.id, status=job.status, idempotent_reuse=True,
                                  motion_failure=reason, do_not_resubmit=True)
    return ToolResult(
        title="Existing video submission needs operator review" if ambiguous else "Existing video generation job",
        output="\n".join(lines),
        metadata={"job_id": job.id, "status": job.status, "idempotent_reuse": True, "ambiguous_submit": ambiguous},
    )


async def _execute_retry_assembly(args: VideoGenerateArgs, ctx: ToolContext) -> ToolResult:
    from db.base import get_db_session
    from light import motion_batch, production
    from light.mode import LightError

    if args.model_dump(exclude={"action", "job_id"}, exclude_defaults=True):
        return ToolResult.failure("无法重新拼接", "重新拼接只需要当前成片任务编号。", "motion_batch_retry_inputs")
    await ctx.assert_run_current()
    try:
        async with get_db_session() as db:
            session = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
            parent = await production._current_motion_parent(db, session, session.light_production)
            if not parent or parent.id != args.job_id:
                raise LightError("MOTION_BATCH_RETRY_UNAVAILABLE", "请使用当前动作模板制作的成片任务编号。", 409)
            reset = await motion_batch.reset_delivery_retry(db, session, parent, now=datetime.now(timezone.utc))
    except LightError as exc:
        return ToolResult.failure("无法重新拼接", str(exc), exc.code)
    receipt = motion_batch._receipt(parent)
    if parent.status != "completed":
        receipt.title = "已安排重新拼接" if reset else "重新拼接已在处理"
        receipt.output += "\n这次拼接沿用已生成的片段。"
    receipt.metadata["assembly_retry_scheduled"] = reset
    return receipt


async def execute_generate(args: VideoGenerateArgs, ctx: ToolContext, *, batch_cancel: bool = False) -> ToolResult:
    if args.action == "retry_assembly":
        return await _execute_retry_assembly(args, ctx)
    if args.action == "submit_motion":
        if args.model_dump(exclude={"action"}, exclude_defaults=True):
            return ToolResult.failure("无法提交动作模板", "只需调用 video_generate(action=submit_motion)。",
                                      "motion_use_approved_request", validation_failed=True)
        try:
            args = await _load_motion_take(ctx)
        except motion_render.QuoteChanged as exc:
            return ToolResult.failure("动作模板报价已变更", str(exc), "motion_quote_changed", validation_failed=True)
        except motion_render.ApprovalRequired as exc:
            return ToolResult.failure("动作模板尚未确认", str(exc), "motion_approval_required", validation_failed=True)
        if isinstance(args, ToolResult):
            return args
    template = getattr(ctx, "fixed_video_template", None)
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
    retry_source = None
    corrected_retry = False
    if args.action == "retry_rejected":
        retry_source = await _guided_retry_source(args.job_id or "", ctx)
        if retry_source is None:
            return ToolResult(title="Video retry unavailable",
                              output="Only an explicitly retried production can resume a confirmed unaccepted shot.")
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
            return ToolResult(title="Video retry unavailable", output="The stored shot request is incomplete.")
    if args.action == "models":
        result = await _execute_models(ctx)
        if template:
            result.output += "\nConfirmed template slots: " + json.dumps(template.slots(), ensure_ascii=False)
            result.metadata["template_slots"] = template.slots()
        return result
    if args.action == "prepare_template":
        from tool.video_template import prepare

        try:
            from light import video_templates
            if args.template_id.startswith(video_templates.PREFIX):
                plan = await video_templates.references(args.template_id, ctx)
                return ToolResult(title="模板参考素材", output=json.dumps(plan, ensure_ascii=False),
                                  metadata={"template_id": args.template_id})
            plan = await prepare(args.template_id, ctx)
        except Exception as exc:
            return ToolResult(title="广告模板暂不可用", output=_public_error(exc))
        return ToolResult(title=plan["name"], output=json.dumps(plan, ensure_ascii=False),
                          metadata={"template_id": args.template_id, "shots": len(plan["shots"])})
    if args.action == "status" and not args.job_id:
        return await _execute_list(ctx)
    if args.action == "await_ready":
        from light import motion_batch

        if (parent := await motion_batch.parent_for_wait(ctx, args)) is not None:
            return await motion_batch.await_result(ctx, parent)
        previous = []
        confirmed_slots = {}
        if template:
            from light.fixed_template import shot_jobs

            slots = await shot_jobs(ctx, template)
            all_jobs = [job for _, job in slots.values()]
            confirmed_slots = {job.id: slot for slot, (_, job) in slots.items()}
            previous = [job for job in all_jobs if job.status in _SEGMENT_TERMINAL
                        and not (job.request_data or {}).get("background_review")]
            ids = [job.id for job in all_jobs if job not in previous]
        else:
            ids = list(dict.fromkeys(args.job_ids + ([args.job_id] if args.job_id else [])))
        if not ids and not previous:
            return ToolResult.failure("No video jobs to wait for", "Submit a shot before waiting for its result.", "missing_video_jobs")
        jobs = await video_ready.wait_for_ready("segment", ids, ctx) if ids else []
        if isinstance(jobs, ToolResult):
            return jobs
        jobs = previous + jobs
        if any(motion_batch.is_child(job) for job in jobs):
            return ToolResult.failure("片段属于另一条制作", "请从该动作模板制作查看整条视频。", "motion_batch_stale")
        from video import shot_review
        reviewed_ids = [job.id for job in jobs if (job.request_data or {}).get("background_review") and job.status == "completed"]
        reviews = await shot_review.owned(ctx, jobs=reviewed_ids) if reviewed_ids else {}
        receipts = []
        for job in jobs:
            number = confirmed_slots.get(job.id, (job.request_data or {}).get("shot"))
            receipt = {"job_id": job.id, "shot": number, "status": job.status}
            if job.status == "completed":
                attached = await _attach_completed(job, ctx)
                receipt["asset_id"] = job.output_asset_id
                if (job.result_data or {}).get("soundtrack_fallback"):
                    from light.motion_soundtrack import fallback_notice

                    receipt["delivery_notice"] = fallback_notice()
                if attached and (job.request_data or {}).get("motion_approval_hash"):
                    receipt["delivered_as"] = "final"
                if job.id in reviews:
                    review = reviews[job.id]
                    if review.state == "ready":
                        receipt["review"] = {k: v for k, v in review.report.items() if k != "clip"}
                    else:
                        receipt["review_error"] = (review.report or {}).get("error", "Review unavailable")
            elif job.status == "submitting":
                receipt["error"] = "Submission outcome unknown; reconcile this job before any fresh take."
            else:
                receipt["error"] = motion_render.failure_feedback(job) or job.error or job.status
                if reason := motion_render.failure_reason(job):
                    receipt.update(motion_failure=reason, do_not_resubmit=True)
                await video_ready.acknowledge_failure(job)
            receipts.append(receipt)
        received = {job.id for job in jobs}
        batch = {"jobs": receipts, "pending_job_ids": [key for key in ids if key not in received]}
        if any("error" in receipt for receipt in receipts):
            return ToolResult.failure("A shot did not complete", json.dumps(batch, ensure_ascii=False),
                                      "video_shot_failed", preserve_output=True, **batch)
        if any("review_error" in receipt for receipt in receipts):
            return ToolResult.failure("A shot review did not complete", json.dumps(batch, ensure_ascii=False),
                                      "video_shot_review_failed", preserve_output=True, **batch)
        motion_final = len(receipts) == 1 and receipts[0].get("delivered_as") == "final"
        title = "Final motion video ready" if motion_final else "Shot results ready for review"
        return ToolResult(title=title, output=json.dumps(batch, ensure_ascii=False, separators=(",", ":")),
                          metadata=batch)
    if args.action == "validate":
        return await _execute_validate(args, ctx)
    if args.action == "fetch":
        return await _execute_fetch(args, ctx)
    if args.action == "attach":
        return await _execute_attach(args, ctx)
    if args.action == "submit":
        from billing.media import InsufficientMediaCredits, hold_for_submit

        accepted_task_id = ""
        rate_limit_retried = False
        motion_send_started = False
        try:
            approved = await _resolve_open_submission(args, ctx)
            workshop_take = isinstance(args, WorkshopTake)
            motion_hash = None
            pinned_motion = approved.get("motion_pin")
            grouped_motion = bool(pinned_motion and len(pinned_motion["motion_spec"]["segments"]) > 1)
            if pinned_motion:
                motion_hash = content_hash(motion_render.request_payload(args))
                existing = await _existing_job_for_key(ctx, "segment", args.idempotency_key or "")
                if existing:
                    if (existing.session_id != ctx.session_id or existing.model != motion_render.model(pinned_motion)
                            or (existing.request_data or {}).get("motion_approval_hash") != motion_hash):
                        raise _RequestError("本次动作模板提交键已被其他请求使用，请恢复当前制作后再试。")
                    return await _existing_submission_result(existing, await _job_asset(existing), ctx)
                from light import motion_admissions

                if motion_admissions.paused():
                    return ToolResult.failure("动作模板暂时暂停", motion_admissions.MESSAGE, motion_admissions.CODE,
                                              submission_outcome="not_sent")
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
            if not workshop_take:
                await _check_submit_budget(ctx)
            prompt = approved["prompt"]
            resolution = approved["resolution"]
            ratio = approved["ratio"]
            duration = approved["duration"]
            generate_audio = approved["generate_audio"]
            watermark = approved["watermark"]
            try:
                target, settings = _configured_target(approved.get("model"))
            except Exception as exc:
                return ToolResult.failure("Video generation is not configured", _public_error(exc), "video_not_configured")
            from video import h3_queue

            queue_h3 = h3_queue.configured_for(target)
            # A marketing-autopilot run fixes model/resolution and owns the budget:
            # enforce both here so a paid submit can never drift from the template.
            from autopilot import ledger as _autopilot
            from billing.partner import quote_generation_for_session as _quote_generation

            _autopilot.check_lock(ctx.session_id, model_id=target.model, resolution=resolution)
            if not pinned_motion:
                _quote = await _quote_generation(ctx.session_id, target.model, resolution, None if duration == -1 else duration)
                if _quote.snapshot.get("partner") and _quote.credits is None:
                    raise _RequestError(f"This resolution is not offered by your tariff tier: {_quote.snapshot.get('reason')}")
                if getattr(target, "channel", "ark") == "runninghub" and _quote.credits is None:
                    raise _RequestError("RunningHub video has no verified price for these parameters; no paid request was submitted")
                if getattr(target, "channel", "ark") == "jusuanhub" and _quote.credits is None:
                    raise _RequestError("星海云 H3 尚未配置此规格的积分价格，当前请求未提交。")
            if not grouped_motion:
                rejected = await _run_rejected_submission(ctx, target)
                if rejected is not None:
                    return _rejected_submission_result(
                        rejected.id, rejected.result_data["submit_error"], blocked=True
                    )
            seed = approved.get("seed")
            if ratio not in _RATIOS:
                raise RuntimeError(f"unsupported ratio: {ratio}")
            private_voice = {"private_voice": True} if pinned_motion else {}
            inputs, roles = await _resolve_open_inputs(approved["input_assets"], ctx, **private_voice)
            from core.oss import get_oss
            from tool import video_providers

            from core.config import get_config as _get_config

            provider_image_keys = await _prepare_provider_inputs(
                target, approved, inputs, roles, ctx, save_copies=True,
            )
            if pinned_motion:
                _quote = await _quote_motion(approved, roles, ctx)
            elif _quote.credits is not None and inputs:
                # A vendor that bills reference material adds it to this take's price.
                from billing.media import with_input_fees
                from video.media_probe import ensure_meta

                reference_seconds = 0.0
                for row, role in zip(inputs, roles, strict=True):
                    if role == "reference_video":
                        facts = getattr(row, "meta", None) or {}
                        if not facts.get("duration_sec"):
                            facts = await ensure_meta(row.id, user_id=ctx.user_id) or {}
                        reference_seconds += float(facts.get("duration_sec") or 0)
                _quote = with_input_fees(
                    _quote, images=sum(role != "reference_video" and row.mime.startswith("image/")
                                       for row, role in zip(inputs, roles, strict=True)),
                    video_seconds=reference_seconds)
            _autopilot.guard_paid_step(ctx.session_id, kind="generation", credits=_quote.credits if _quote.credits is not None else 0,
                                       note=f"{target.model} {resolution} {duration}s")
            channel = getattr(target, "channel", "ark")
            refs = [] if queue_h3 else _presigned_provider_refs(
                inputs,
                input_url_ttl_seconds=settings.provider_input_url_ttl_seconds,
                roles=roles,
                **({"provider_image_keys": provider_image_keys} if provider_image_keys else {}),
            )
            if channel == "comfyui":
                for ref, row in zip(refs, inputs, strict=True):
                    ref.update(object_key=provider_image_keys.get(row.id, row.oss_key), mime=row.mime)
            provider_content = _ark_reference_content(refs) if channel == "ark" else []
            h3_options = {key: approved[key] for key in ("h3_profile", "poster_motion_region")
                          if approved.get(key) is not None}
            soundtrack = None
            if workshop_take and args.soundtrack:
                soundtrack = args.soundtrack.model_dump(mode="json")
            elif (pinned_motion and len(pinned_motion["motion_spec"]["segments"]) == 1
                  and pinned_motion["motion_spec"].get("use_original_soundtrack")):
                soundtrack = {"edition_id": pinned_motion["id"]}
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
                **({"motion_approval_hash": motion_hash,
                    "motion_dialogue_check": not pinned_motion["motion_spec"].get("use_original_soundtrack", False)}
                   if motion_hash else {}),
                **({"motion_batch": args.idempotency_key.rsplit(":", 3)[0],
                    "motion_dispatch_fence": not queue_h3} if grouped_motion else {}),
                **({"motion_queue_approval": {"edition_id": pinned_motion["id"],
                                              "request": motion_render.request_payload(args)}}
                   if queue_h3 and pinned_motion else {}),
                **({"motion_workshop": True} if workshop_take else {}),
                **({"motion_soundtrack": soundtrack} if soundtrack else {}),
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
            request_hash = content_hash(
                {
                    "kind": "segment",
                    "model": target.model,
                    "prompt": prompt,
                    "request_data": logical_request_data,
                }
            )
            prompt_hash = None
            if not grouped_motion and getattr(settings, "dedupe", False):
                input_digests = await _input_content_digests(
                    inputs, get_oss(), **({"provider_keys": provider_image_keys} if pinned_motion else {}),
                )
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
                            **({"motion_soundtrack": soundtrack} if soundtrack else {}),
                            **h3_options,
                        },
                    )
            # Same-key reconciliation takes precedence over a different take
            # still running with identical content (possibly in another chat).
            admitted = await _existing_job_for_key(ctx, "segment", args.idempotency_key or "")
            if template and admitted and admitted.session_id != ctx.session_id:
                raise _RequestError("This template slot belongs to a different conversation.")
            if retry_source:
                if (getattr(target, "channel", None) != "jusuanhub"
                        or saved.get("provider_route_fingerprint") != request_data["provider_route_fingerprint"]
                        or (not corrected_retry and (admitted is None or admitted.id != retry_source.id
                                                     or retry_source.request_hash != request_hash))):
                    raise _RequestError("This shot's original request or provider route no longer matches. No video was submitted.")
                if corrected_retry:
                    retry_source = None  # normal idempotent admission under the corrected key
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
                            "status": running.status,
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
            batch_parent_id = None
            if grouped_motion:
                from db.base import get_db_session
                from light import motion_batch

                async with get_db_session() as db:
                    batch_parent = await motion_batch.parent_for(db, ctx.session_id, ctx.user_id, request_data["motion_batch"])
                    batch_parent_id = batch_parent.id if batch_parent else None

            async with hold_for_submit(ctx.session_id, credits=_quote.credits, step="视频生成",
                                       already_admitted=grouped_motion or (admitted is not None and retry_source is None)), \
                    _credit_cap.reserve(ctx.session_id, step="generation", credits=_quote.credits,
                                        note=f"{target.model} {resolution} {duration}s", exclude_job_id=batch_parent_id,
                                        already_admitted=admitted is not None and retry_source is None):
                job, asset, created = await _create_pending_job(
                    ctx=ctx,
                    kind="segment",
                    idempotency_key=args.idempotency_key or "",
                    model=target.model,
                    prompt=prompt,
                    request_data=request_data,
                    filename=None,
                    request_hash=request_hash,
                    prompt_hash=prompt_hash,
                    transient=ctx.transient_output,
                    queue_h3=queue_h3,
                )
                if retry_source and not created:
                    created = await _claim_guided_retry(retry_source, ctx, queue_h3=queue_h3)
                    job = await _owned_job(job.id, ctx, "segment")
                    asset = await _job_asset(job)
            if created and h3_queue.owns(job):
                lines = _job_lines(job, asset)
                if approved.get("dropped"):
                    lines.append(f"dropped={'; '.join(approved['dropped'])}")
                lines.append("Submit the other shots, then wait on these job IDs.")
                return ToolResult(title="Video generation queued", output="\n".join(lines),
                                  metadata={"job_id": job.id, "status": job.status, "retry_after_seconds": 5})
            if not created:
                return await _existing_submission_result(job, asset, ctx)

            # A new key denotes a new take, including identical prompts. Only
            # same-key retries return existing work above. Content similarity
            # must never silently replace a paid generation with an old clip.

            from core.config import get_config as _get_config

            pool_prompt = None
            if getattr(target, "comfy_workers", ()):
                from tool.comfy_pool import NoAvailableWorker, reserve
                try:
                    target, pool_prompt = await reserve(target, job.id)
                except NoAvailableWorker as exc:
                    await _update_job(job.id, status="failed", error=str(exc), completed_at=datetime.now(timezone.utc))
                    await _mark_asset(job.output_asset_id, status="failed")
                    return ToolResult(title="视频执行机暂不可用", output=str(exc),
                                      metadata={"job_id": job.id, "status": "failed", "submission_outcome": "not_sent"})

            if channel == "ark":
                content: list[dict[str, Any]] = [
                    {"type": "text", "text": prompt},
                    *provider_content,
                ]
                payload: dict[str, Any] = {
                    "model": target.model,
                    "content": content,
                    "resolution": resolution,
                    "ratio": ratio,
                    "duration": duration,
                    "generate_audio": generate_audio,
                    "watermark": watermark,
                }
                if seed is not None:
                    payload["seed"] = seed
                submit_path = None
            else:
                submit_path, payload = video_providers.build_payload(
                    target,
                    prompt=prompt,
                    refs=refs,
                    resolution=resolution,
                    ratio=ratio,
                    duration=duration,
                    generate_audio=generate_audio,
                    watermark=watermark,
                    seed=seed,
                    declared=video_providers.declared_model(target.model, _get_config()),
                    **h3_options,
                )

            if pool_prompt:
                payload["comfy_prompt_id"] = pool_prompt

            async def record_pool_dispatch(task_id):
                persisted = await _update_job(job.id, expected_statuses={"submitting", "queued"},
                                              provider_task_id=task_id, status="queued", attempt=1,
                                              started_at=datetime.now(timezone.utc))
                if not persisted:
                    raise RuntimeError("ComfyUI 作业已变更，停止本次提交。")

            async def send_once():
                if submit_path is None:
                    return await _provider_submit(target, payload)
                if pool_prompt:
                    return await video_providers.submit(target, submit_path, payload, before_post=record_pool_dispatch)
                if channel == "jusuanhub":
                    return await video_providers.submit(target, submit_path, payload, idempotency_key=job.id)
                return await video_providers.submit(target, submit_path, payload)

            async def submit_and_persist_provider_identity():
                nonlocal accepted_task_id, rate_limit_retried, motion_send_started
                from agent.trajectory import retain_derived_media_inputs, service_scope
                retained_media = {}
                asset_urls = {}
                for ref, row in zip(refs, inputs):
                    url = ref["url"]
                    if row.id in provider_image_keys and not (pinned_motion and ref["kind"] == "audio"):
                        retained_media.update(await retain_derived_media_inputs(ctx, [url], row.id))
                    if url not in retained_media:
                        asset_urls[url] = row.id
                async with service_scope(ctx, job=job,
                        asset_urls=asset_urls, **({"retained_media": retained_media} if retained_media else {})):
                    if grouped_motion:
                        motion_send_started = await motion_batch.claim_child_dispatch(ctx, job)
                        if not motion_send_started:
                            raise _RequestError("本次分段制作已结束，当前片段未提交。")
                    try:
                        submitted = await send_once()
                    except Exception as first_error:
                        if pinned_motion or workshop_take:
                            raise
                        # Ordinary generation may retry one known refusal with the same provider key.
                        delay = video_providers.submission_retry_delay(first_error, channel=channel)
                        if delay is None:
                            raise
                        status = first_error.response.status_code
                        rate_limit_retried = status == 429
                        log.info("video submit temporarily rejected job_id=%s model=%s status=%s; one retry in %.1fs",
                                 job.id, target.model, status, delay)
                        await asyncio.sleep(delay)
                        submitted = await send_once()
                    if submit_path is not None and getattr(target, "channel", "ark") == "task":
                        submitted = {
                            **submitted,
                            **(submitted.get("data") if isinstance(submitted.get("data"), dict) else {}),
                        }
                # Retain the accepted identity even if its first DB write fails.
                accepted_task_id = video_providers.extract_task_id(target, submitted)
                submitted_state = _provider_state(submitted, target)
                # A provider may return a terminal state from the initial POST. In
                # our state machine, "completed" means the output is already safe
                # in OSS, so retain an in-progress state until finalization wins
                # the database claim and completes that transfer.
                stored_state = "in_progress" if submitted_state == "completed" else submitted_state
                terminal = (_provider_failure(target, submitted, stored_state, job)
                            if stored_state in {"failed", "cancelled"} else {"error": None})
                persisted = await _update_job(
                    job.id,
                    expected_statuses={"submitting", "queued"} if pool_prompt else {"submitting"},
                    provider_task_id=accepted_task_id,
                    status=stored_state,
                    attempt=1,
                    started_at=datetime.now(timezone.utc),
                    **terminal,
                )
                if not persisted:
                    log.warning("video submit receipt arrived after state changed job_id=%s provider_state=%s",
                                job.id, submitted_state)
                return submitted, submitted_state if persisted else None

            try:
                await ctx.update_output(f"Submitting the asynchronous {target.model} video task…")
            except asyncio.CancelledError:
                # The paid operation below still needs an auditable terminal or
                # provider-owned identity even when the chat turn is interrupted.
                log.info("video generation output update interrupted; securing submit state")
            critical_submit = asyncio.create_task(submit_and_persist_provider_identity())
            try:
                response, state = await asyncio.shield(critical_submit)
            except asyncio.CancelledError:
                log.info("video generation turn interrupted; waiting to persist provider task identity")
                response, state = await critical_submit
            job = await _owned_job(job.id, ctx, "segment")
            if state == "completed":
                await ctx.update_output("Provider completed; copying the video to OSS…")
                job = await _finalize_segment(job, response, ctx, settings, target)
                asset = await _job_asset(job)
                await _attach_completed(job, ctx)
            elif state in {"failed", "cancelled"}:
                await _mark_asset(job.output_asset_id, status="failed")
                job = await _owned_job(job.id, ctx, "segment")
            lines = await _tool_job_lines(job, ctx, asset)
            if video_ready.managed(job) and job.status not in _SEGMENT_TERMINAL:
                video_ready.watch(job)
                if not (job.request_data or {}).get("background_review"):
                    wait_call = "await_ready without IDs" if template else "await_ready(job_ids=[outstanding IDs])"
                    lines.append(f"background=true; submit other ready shots and check completed assets. When blocked use {wait_call} once.")
            if approved.get("dropped"):
                # Degrading must stay visible: a caller who asked for a seed
                # deserves to know it was not honoured, even though the shot
                # itself is exactly what they asked for.
                lines.append(f"dropped={'; '.join(approved['dropped'])}")
            workspace_path = await _try_materialize(job, ctx)
            if workspace_path:
                lines.append(f"workspace_path={workspace_path}")
            metadata = {
                "job_id": job.id, "status": job.status,
                "asset_id": asset.id if asset and asset.status == "ready" else None,
                "workspace_path": workspace_path, "retry_after_seconds": 5,
            }
            if job.status in {"failed", "cancelled"}:
                code = (job.result_data or {}).get("failure_code") or "video_shot_failed"
                if reason := motion_render.failure_reason(job):
                    metadata.update(motion_failure=reason, do_not_resubmit=True)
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
        except QuestionSuspended:
            # The switch card was filed before any job existed; the call waits for it.
            raise
        except RunRevoked as exc:
            if "job" in locals() and created:
                # A refused dispatch never reached the provider: close the job.
                await _close_refused_submit(job.id, exc)
            raise
        except Exception as exc:
            if "job" in locals() and created:
                log.warning("video submit/reconcile failed job_id=%s model=%s error_type=%s accepted=%s",
                            job.id, target.model, type(exc).__name__, bool(accepted_task_id))
                provider_task_id = accepted_task_id
                if provider_task_id:
                    # The POST definitely returned a provider identity.  Keep
                    # the paid task reconcilable instead of converting a local
                    # persistence/transfer failure into an unrecoverable bill.
                    current = await _owned_job(job.id, ctx, "segment")
                    if current:
                        reconciled = await _update_job(
                            job.id,
                            expected_statuses={"submitting", "queued", "in_progress"},
                            provider_task_id=provider_task_id,
                            status="in_progress",
                            attempt=max(1, current.attempt or 0),
                            error=("Provider task accepted; local reconciliation pending. " + _public_error(exc)),
                        )
                        current = await _owned_job(job.id, ctx, "segment")
                    else:
                        reconciled = False
                    if current:
                        current_asset = await _job_asset(current)
                        return ToolResult(
                            title=(
                                "Video segment ready"
                                if current.status == "completed"
                                else "Video generation accepted; reconciliation pending" if reconciled
                                else "Video generation status"
                            ),
                            output="\n".join(await _tool_job_lines(current, ctx, current_asset)),
                            metadata={
                                "job_id": current.id,
                                "status": current.status,
                                "retry_after_seconds": 5,
                            },
                        )
                if grouped_motion and not motion_send_started:
                    message = motion_render.FAILURE_MESSAGES["not_sent"]
                    await _update_job(job.id, expected_statuses={"submitting"}, status="failed", error=message,
                                      result_data={"motion_failure": "not_sent", "completion_delivery_pending": True},
                                      completed_at=datetime.now(timezone.utc))
                    await _mark_asset(job.output_asset_id, status="failed")
                    return ToolResult.failure("片段未提交", message, "motion_generation_not_sent",
                                              job_id=job.id, status="failed", submission_outcome="not_sent")
                rejection = video_providers.submission_rejection(exc, channel=getattr(target, "channel", None))
                if (pinned_motion or workshop_take) and "critical_submit" in locals():
                    response = getattr(exc, "response", None)
                    reason = (motion_render.provider_failure_reason(video_providers._bounded_json(response), rejection=rejection)
                              if rejection and response is not None else "submission_unknown")
                    message = motion_render.FAILURE_MESSAGES[reason]
                    refusal = rejection or {"code": "motion_submit_unconfirmed", "submission_outcome": "ambiguous",
                                            "http_status": getattr(response, "status_code", None)}
                    evidence = {"motion_failure": reason, "failure_code": "motion_generation_failed",
                                "submit_error": {**refusal, "retryable": False, "message": message}}
                    await _update_job(job.id, status="failed", error=message, result_data=evidence,
                                      completed_at=datetime.now(timezone.utc))
                    await _mark_asset(job.output_asset_id, status="failed")
                    return ToolResult.failure("动作模板生成未完成", message, "motion_generation_failed",
                                              job_id=job.id, status="failed", motion_failure=reason,
                                              submission_outcome="ambiguous" if reason == "submission_unknown" else "rejected",
                                              do_not_resubmit=True)
                if rejection is None and getattr(target, "channel", "ark") == "runninghub" and "critical_submit" in locals():
                    rejection = {
                        "http_status": None, "code": "runninghub_ambiguous_submit",
                        "submission_outcome": "ambiguous", "retryable": False,
                        "message": "RunningHub 提交结果未确认，可能已创建付费任务；请核对渠道任务记录，勿自动重复提交。",
                    }
                if rejection is not None and "critical_submit" in locals():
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
                    await _update_job(
                        job.id, status="failed", error=rejection["message"],
                        result_data={"submit_error": rejection}, completed_at=datetime.now(timezone.utc),
                    )
                    await _mark_asset(job.output_asset_id, status="failed")
                    return _rejected_submission_result(job.id, rejection)
                await _update_job(
                    job.id,
                    status="failed",
                    error=(
                        "Submission outcome may be ambiguous; do not automatically submit a second paid task. "
                        + _public_error(exc)
                    ),
                    completed_at=datetime.now(timezone.utc),
                )
                await _mark_asset(job.output_asset_id, status="failed")
                if "critical_submit" in locals():
                    return ToolResult(
                        title="Video generation submit failed",
                        output=(
                            f"job_id={job.id}\nstatus=failed\nsubmission_outcome=ambiguous\n"
                            f"{_public_error(exc)}\n"
                            "instruction=The provider may have accepted this paid task. Do not "
                            "resubmit or switch to another model without asking the person."
                        ),
                        metadata={"job_id": job.id, "status": "failed", "error": True,
                                  "failure_code": "video_submit_outcome_unknown",
                                  "submission_outcome": "ambiguous", "do_not_resubmit": True},
                    )
            if isinstance(exc, motion_render.QuoteChanged):
                code = "motion_quote_changed"
            elif isinstance(exc, motion_render.ApprovalRequired):
                code = "motion_approval_required"
            else:
                code = "video_submission_refused" if isinstance(exc, _RequestError) else "video_submission_failed"
            return ToolResult.failure("Video generation submit failed", _public_error(exc), code,
                                      validation_failed=isinstance(exc, _RequestError))

    from light import motion_batch

    if (not batch_cancel and args.action in {"status", "cancel", "wait"}
            and (args.job_id or "").startswith(motion_batch.PARENT_ID_PREFIX)):
        if args.action == "status":
            parent = await _owned_job(args.job_id, ctx, "render")
            if (parent and (parent.request_data or {}).get("motion_batch")
                    and parent.session_id == getattr(ctx, "session_id", None)):
                return await motion_batch.control(ctx, parent)
        elif (parent := await motion_batch.parent_for_wait(ctx, args)) is not None:
            return await motion_batch.control(ctx, parent, cancel=args.action == "cancel")
    job = await _owned_job(args.job_id or "", ctx, "segment")
    if not job or (motion_batch.is_child(job) and not (batch_cancel and args.action == "cancel")):
        return ToolResult.failure("Video job not found", "Use the visible job ID for the finished production.", "video_job_not_found")
    if (job.request_data or {}).get("motion_workshop"):
        from light.motion_workshop_media import job_state

        if job.session_id != ctx.session_id:
            return ToolResult.failure("工坊作业不可用", "请在原工作草稿中获取作业状态。", "MOTION_WORKSHOP_JOB")
        if args.action == "cancel" and job_state(job) == "outcome_unknown":
            return ToolResult.failure("工坊作业受理未确认", "请先核对原任务。", "MOTION_WORKSHOP_UNKNOWN_OUTCOME")
    if args.action == "cancel" and job.status in _SEGMENT_TERMINAL:
        asset = await _job_asset(job)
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
    from video import h3_queue

    queued_h3 = h3_queue.owns(job)
    if args.action == "cancel" and queued_h3:
        if not await h3_queue.cancel_waiting(job.id, ctx):
            return ToolResult.failure("Video cancellation unavailable", "The worker has started submitting this shot.",
                                      "video_dispatch_started")
        return ToolResult(title="Video generation cancelled", output=f"job_id={job.id}\nstatus=cancelled",
                          metadata={"job_id": job.id, "status": "cancelled"})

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
        target, settings = _configured_target(job.model or None)
        from tool.comfy_pool import owner
        target = owner(target, job.request_data)
    except Exception:
        route_block_reason = "provider_route_unavailable"
    if job.provider_task_id and target is not None:
        from tool.video_providers import provider_route_mismatch

        if provider_route_mismatch(job.request_data, target):
            route_snapshot = (
                job.request_data if isinstance(job.request_data, dict) else {}
            )
            stored_fingerprint = route_snapshot.get("provider_route_fingerprint")
            if "provider_route_fingerprint" not in route_snapshot:
                route_block_reason = "legacy_provider_route_unverifiable"
            elif not isinstance(stored_fingerprint, str) or not stored_fingerprint.strip():
                route_block_reason = "provider_route_identity_invalid"
            else:
                route_block_reason = "provider_route_changed_since_submission"
    if job.provider_task_id and provider_route_required and route_block_reason:
        # The current endpoint/account has no authority to answer for this paid
        # task. Leave the durable job untouched for its original route.
        return await _provider_route_blocked_result(job, reason=route_block_reason)
    poll_interval_seconds = float(getattr(settings, "poll_interval_seconds", 5))
    if args.action == "cancel":
        if job.provider_task_id and job.status != "transfer_failed":
            try:
                from agent.trajectory import service_scope
                async with service_scope(ctx, job=job):
                    await _provider_cancel(target, job.provider_task_id)
            except Exception as exc:
                return ToolResult(title="Video cancellation failed", output=_public_error(exc))
        cancel_note = (
            "cancelled locally; the gateway channel has no upstream cancel and the provider task may still complete"
            if getattr(target, "channel", "ark") != "ark"
            else "cancelled"
        )
        cancelled = await _update_job(
            job.id, status="cancelled", completed_at=datetime.now(timezone.utc), error=cancel_note,
            **({"expected_statuses": {"queued", "in_progress", "transfer_failed", "submitting"}} if batch_cancel else {}),
        )
        if not batch_cancel or cancelled:
            await _mark_asset(job.output_asset_id, status="failed")
        job = await _owned_job(job.id, ctx, "segment")
        return ToolResult(title="Video generation cancelled", output="\n".join(await _tool_job_lines(job, ctx)))

    is_wait = args.action == "wait"
    deadline = asyncio.get_running_loop().time() + (args.wait_seconds if is_wait else 0)
    version = _job_snapshot_version(job)
    timed_out = False
    while job.status not in _SEGMENT_TERMINAL:
        if job.status == "transfer_failed" and transfer.exhausted(getattr(job, "result_data", None)):
            job = await _stop_exhausted_transfer(job)
            if job.status in _SEGMENT_TERMINAL:
                break
        if is_wait and args.after_version and version > args.after_version:
            break
        if queued_h3:
            if not is_wait:
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                timed_out = True
                break
            await asyncio.sleep(min(poll_interval_seconds, remaining))
            job = await _owned_job(job.id, ctx, "segment")
            version = _job_snapshot_version(job)
            continue
        if job.status == "finalizing":
            finalization = _SEGMENT_FINALIZATION_TASKS.get(job.id)
            # This decision is frozen before the route guard. Do not promote a
            # previously young/tracked finalization to provider recovery later
            # in the same call: the clock may cross the threshold, or a task's
            # done callback may remove it, after the guard has already passed.
            if recover_stale_finalization:
                await _update_job(
                    job.id,
                    status="transfer_failed",
                    error="recovering a stale OSS finalization",
                )
                job = await _owned_job(job.id, ctx, "segment")
                version = _job_snapshot_version(job)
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
                    job = await _owned_job(job.id, ctx, "segment")
            except Exception as exc:
                if _is_timeout_error(exc):
                    timed_out = True
                    job = await _owned_job(job.id, ctx, "segment")
                    break
                return ToolResult(
                    title="Video status check failed", output=_public_error(exc)
                )
            version = _job_snapshot_version(job)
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
            from agent.trajectory import service_scope
            async with service_scope(ctx, job=job):
                if is_wait:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        timed_out = True
                        break
                    data = await asyncio.wait_for(_job_provider_status(target, job), timeout=remaining)
                else:
                    data = await _job_provider_status(target, job)
            state = _provider_state(data, target)
            if state == "completed":
                await ctx.update_output("Provider completed; copying the video to OSS…")
                finalization = _start_segment_finalization(
                    job, data, ctx, settings, target
                )
                if is_wait:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        timed_out = True
                        job = await _owned_job(job.id, ctx, "segment")
                        break
                    job = await asyncio.wait_for(
                        asyncio.shield(finalization), timeout=remaining
                    )
                else:
                    job = await asyncio.shield(finalization)
            elif state in {"failed", "cancelled"}:
                await _update_job(
                    job.id,
                    status=state,
                    **_provider_failure(target, data, state, job),
                )
                await _mark_asset(job.output_asset_id, status="failed")
                job = await _owned_job(job.id, ctx, "segment")
            else:
                if state != job.status or getattr(job, "error", None):
                    await _update_job(job.id, status=state, error=None)
                    job = await _owned_job(job.id, ctx, "segment")
            version = _job_snapshot_version(job)
        except Exception as exc:
            if is_wait and _is_timeout_error(exc):
                timed_out = True
                job = await _owned_job(job.id, ctx, "segment")
                break
            return ToolResult.failure("Video status check failed", _public_error(exc), "video_status_failed")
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

    asset = await _job_asset(job)
    workspace_path = None
    if job.status == "failed":
        await video_ready.acknowledge_failure(job)
    if job.status == "completed":
        attached = await _attach_completed(job, ctx)
        job = await _owned_job(job.id, ctx, "segment")
        workspace_path = await _try_materialize(job, ctx)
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
    lines = await _tool_job_lines(job, ctx, asset, retry_after=retry_delay)
    if workspace_path:
        lines.append(f"workspace_path={workspace_path}")
    version = _job_snapshot_version(job)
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
    ambiguous_submit = job.status == "submitting" and not job.provider_task_id
    if ambiguous_submit:
        lines.extend(
            [
                "recovery=ambiguous_submit_without_provider_task_id",
                "instruction=do_not_resubmit; cancel or obtain operator review before creating a revision",
            ]
        )
    metadata = {
        "job_id": job.id,
        "status": job.status,
        "asset_id": asset.id if asset and asset.status == "ready" else None,
        "attached": attached,
        "ambiguous_submit": ambiguous_submit,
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
        if reason := motion_render.failure_reason(job):
            metadata.update(motion_failure=reason, do_not_resubmit=True)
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
        target = _configured_transcription_target()
        from core.config import get_config
        from core.oss import get_oss

        video_settings = get_config().video_generation
        oss = get_oss()
    except Exception as exc:
        return ToolResult(title="Transcription is not configured", output=_public_error(exc))

    if args.action == "submit":
        created = False
        try:
            source = await _find_owned_asset(args.asset_id or "", ctx)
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
            if (language_name := getattr(ctx, "production_output_language", "")) and not args.language:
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
            job, _unused, created = await _create_pending_job(
                ctx=ctx,
                kind="stt",
                idempotency_key=args.idempotency_key or "",
                model=target.model,
                prompt=None,
                request_data=request_data,
                filename=None,
                request_hash=content_hash({"kind": "stt", "request_data": request_data}),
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
            await _update_job(job.id, status="transcribing", started_at=datetime.now(timezone.utc))
            audio_url = oss.presign_get(
                source.oss_key, expires_sec=video_settings.provider_input_url_ttl_seconds
            )
            from agent.trajectory import service_scope
            async with service_scope(ctx, job=job, asset_urls={audio_url: source.id}):
                transcript = await _provider_transcribe(target, audio_url, language)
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
            await _update_job(
                job.id,
                status="completed",
                result_data={"transcript": transcript,
                             "credits": format(credits.normalize(), "f") if credits is not None else None},
                error=None,
                completed_at=datetime.now(timezone.utc),
            )
            job = await _owned_job(job.id, ctx, "stt")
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
                await _close_refused_submit(job.id, exc)
            raise
        except Exception as exc:
            if created:
                await _update_job(
                    job.id,
                    status="failed",
                    error=_public_error(exc),
                    completed_at=datetime.now(timezone.utc),
                )
            return ToolResult(title="Transcription failed", output=_public_error(exc),
                              metadata={"budget_stop": True} if isinstance(exc, ledger.BudgetStop) else {})

    job = await _owned_job(args.job_id or "", ctx, "stt")
    if not job:
        return ToolResult(
            title="Transcription job not found", output="No owned STT job has that job_id."
        )

    if args.action == "cancel":
        if job.status in {"completed", "failed", "cancelled"}:
            return ToolResult(
                title="Nothing to cancel", output="\n".join(await _tool_transcription_lines(job, ctx))
            )
        await _update_job(
            job.id,
            status="cancelled",
            error="cancelled",
            completed_at=datetime.now(timezone.utc),
        )
        job = await _owned_job(job.id, ctx, "stt")
        return ToolResult(title="Transcription cancelled", output="\n".join(await _tool_transcription_lines(job, ctx)))

    if args.action == "retry":
        if job.status != "failed":
            return ToolResult(
                title="Retry not available", output="Only a failed transcription can be retried."
            )
        try:
            source = await _find_owned_asset(
                (job.request_data or {}).get("source_asset_id") or "", ctx
            )
            if not source:
                raise RuntimeError("the source audio asset is no longer available")
            await _reserve_automatic_transcription(ctx, source, target.model)
            await _update_job(job.id, status="transcribing", error=None, completed_at=None)
            audio_url = oss.presign_get(
                source.oss_key, expires_sec=video_settings.provider_input_url_ttl_seconds
            )
            from agent.trajectory import service_scope
            async with service_scope(ctx, job=job, asset_urls={audio_url: source.id}):
                transcript = await _provider_transcribe(
                    target, audio_url, (job.request_data or {}).get("language") or "zh")
            await _update_job(
                job.id,
                status="completed",
                result_data={"transcript": transcript},
                error=None,
                completed_at=datetime.now(timezone.utc),
            )
        except RunRevoked as exc:
            # The retry never reached the provider: the job stays failed.
            await _close_refused_submit(job.id, exc, status="failed")
            raise
        except Exception as exc:
            await _update_job(
                job.id,
                status="failed",
                error=_public_error(exc),
                completed_at=datetime.now(timezone.utc),
            )
            return ToolResult(title="Transcription retry failed", output=_public_error(exc),
                              metadata={"budget_stop": True} if isinstance(exc, ledger.BudgetStop) else {})
        job = await _owned_job(job.id, ctx, "stt")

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
Generate video. Use models for capabilities, validate for a free check, and prepare_template for reference frames. \
Submit approved shots with stable keys, without a separate fee confirmation. Honor the selected model and input roles. \
Use exact spoken_line or native H3 <d>[Chinese] …</d>; set no_speech for silent shots. Status without job_id recovers chat jobs. \
Use await_ready for all outstanding jobs and reviews. A requested fresh take uses a new key. \
retry_rejected requires App authorization. On request, retry_assembly reuses a motion batch's paid clips. fetch or attach delivers an owned asset. \
For fixed templates follow the workflow skill. Use submit_motion alone for the confirmed motion take."""

VIDEO_TRANSCRIBE_DESCRIPTION = """\
Transcribe owned audio/video directly using asset_id and idempotency_key. \
Returns speech and measured sentence/word times (seconds) for cuts and captions. \
Marketing autopilot reserves its duration-based quote before submitting or retrying. \
The recogniser expects the user's interface language; pass language (zh, en, vi) when the recording is in another."""

video_generate_tool = define_tool(
    "video_generate",
    description=VIDEO_GENERATE_DESCRIPTION,
    parameters=VideoGenerateArgs,
    execute=execute_generate,
    sandbox_required=False,
    parallel_safe=True,
    body_timeout=video_ready.body_timeout,
)


video_transcribe_tool = define_tool(
    "video_transcribe",
    description=VIDEO_TRANSCRIBE_DESCRIPTION,
    parameters=VideoTranscribeArgs,
    execute=execute_transcribe,
    # Transcribing an owned audio asset is backend-only; only the legacy
    # project path needs the desktop, and it checks for itself.
    sandbox_required=False,
    parallel_safe=True,
)
