"""Creative-team drafting, verified media stages and submission for motion templates."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from typing import Annotated, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator, model_validator
from sqlalchemy import JSON, and_, or_, select, type_coerce

from assets.service import owned_ready_query
from billing.creative_team import is_creative_team
from core.identifier import ascending
from core.log import create_logger
from core.oss import OssNotConfigured, get_oss
from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.media_template import MediaTemplateEdition, MediaTemplateReview
from db.models.motion_workshop import MotionWorkshop
from db.models.session import Session
from light import motion_admissions
from light.media_motion_spec import (LEGACY_IMAGE_KEYS, MAX_SEGMENTS, MAX_TEMPLATE_SECONDS, Direction,
                                     HandheldShape, ImageNames, ImageNeeds, MotionSpec, SampleImageRole, SkeletonItem,
                                     SpeechWindow, check_image_names, default_needs, motion_segment_prompt,
                                     rules_for_segment, segment_durations, valid_segment_durations,
                                     valid_template_duration)
from light.mode import LightError, _iso
from tool.tool import ToolContext
from tool.video_jusuanhub import METASO_MODEL
from tool.video_providers import VideoRequestError
from video.minimax_h3 import _words, dialogue, tag_workshop_dialogue

ENTRY = "motion_workshop"
AssetId = Annotated[str, StringConstraints(min_length=1, max_length=64)]
Token = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")]
Title = Annotated[str, StringConstraints(min_length=1, max_length=120)]
Ratio = Literal["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]
Stage = Literal["start_whitebox", "refresh", "review_whitebox", "draft_rules", "start_sample",
                "transcribe_sample", "review_sample", "cancel", "abandon_unknown", "submit", "reopen", "withdraw"]
GENERATION = {"start_whitebox", "start_sample"}
DRAIN_ACTIONS = {"refresh", "cancel", "abandon_unknown"}
GENERATION_RESERVATION_GRACE_SECONDS = 60
IMAGE_WAIT_SECONDS = 10 * 60
IMAGE_POLL_LEASE_SECONDS = 60
IMAGE_POLL_TIMEOUT_SECONDS = 45
_SOUNDTRACK_SCAN_LIMIT = 10
_SOUNDTRACK_WORKER_LIMIT = 2
_soundtrack_scan_after: tuple[datetime, str] | None = None
_soundtrack_workers: dict[str, asyncio.Task] = {}
log = create_logger(__name__)
TERMINAL = {"completed", "failed", "cancelled"}
SOURCE_FIELDS = {"source_asset_id", "whitebox_prompt", "whitebox_model", "start_sec", "duration_sec", "aspect_ratio",
                 "segment_starts", "retain_source_audio"}
AUTHORED_RULE_FIELDS = {"directions", "scope", "industry_hints", "needs", "need_names"}
_DIALOGUE_MARKER = re.compile(r"</?d(?:\s|>)", re.I)
WHITEBOX_PROMPT = (
    "把参考视频转换成灰白色 3D 白模预演。保留原片的所有动作、人物位置、运镜、切点和时间节奏，"
    "保留道具形状和街道结构。把人物全部换成无五官、无服装细节的纯白关节人偶，"
    "道具和环境采用无纹理灰白材质。画面不出现任何文字、标题、标牌文字或字幕。"
    "\n\n请补充原片的关键动作和时间点："
)


class WorkshopFields(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class CreateDraft(WorkshopFields):
    title: Title


# What a published template says when the author leaves the motion description blank.
ACTION_FROM_WHITEBOX = "动作、走位和运镜以白模为准。"


class SegmentRules(WorkshopFields):
    action: str = Field(default="", max_length=7000)
    speech: list[SpeechWindow] = Field(default_factory=list, max_length=32)


class Rules(WorkshopFields):
    # Optional: the whitebox already fixes the motion, so the text is only a note.
    action: str = Field(default="", max_length=7000)
    speech: list[SpeechWindow] = Field(default_factory=list, max_length=32)
    segments: list[SegmentRules] = Field(default_factory=list, max_length=MAX_SEGMENTS, exclude_if=lambda value: not value)
    skeleton: list[SkeletonItem] = Field(min_length=1, max_length=64)
    core: str = Field(min_length=1, max_length=7000)
    directions: list[Direction] = Field(default_factory=list, max_length=32)
    scope: str = Field(default="general", max_length=32, pattern=r"^[a-z][a-z0-9_]*$")
    industry_hints: dict[str, str] = Field(default_factory=dict, max_length=32)
    needs: ImageNeeds = Field(default_factory=default_needs)
    need_names: ImageNames = Field(default_factory=dict)

    @model_validator(mode="after")
    def named_pictures(self):
        check_image_names(self.needs, self.need_names)
        return self


class Spoken(WorkshopFields):
    speaker: Literal["hero"]
    text: str = Field(min_length=1, max_length=500)


def sample_dialogue_prompt(prompt: str, script: list[str]) -> str:
    """Validate authored tags or prepare the provider prompt from the script fields."""
    try:
        tagged = dialogue(prompt)
        if len(_DIALOGUE_MARKER.findall(prompt)) != 2 * len(tagged):
            raise VideoRequestError("Malformed H3 dialogue tag")
    except VideoRequestError:
        raise LightError("MOTION_WORKSHOP_DIALOGUE_TAG_FORMAT",
                         "提示词里的对白标签格式有误。可以删除标签，由系统按逐句台词补写。", 422) from None

    if not tagged and script:
        try:
            return tag_workshop_dialogue(prompt, script)
        except VideoRequestError:
            raise LightError("MOTION_WORKSHOP_DIALOGUE_LINE_FORMAT",
                             "请在逐句台词中填写原句和实际语言的文字，不要写标签或尖括号。", 422) from None

    for number, (prompt_line, script_line) in enumerate(zip_longest(tagged, script), 1):
        if prompt_line is None or script_line is None or _words(prompt_line) != _words(script_line):
            raise LightError(
                "MOTION_WORKSHOP_DIALOGUE_TAG_MISMATCH",
                f"第 {number} 句台词不一致。提示词中写的是「{prompt_line or '没有这句'}」，"
                f"台词框中写的是「{script_line or '没有这句'}」。",
                422, line_number=number, prompt_line=prompt_line, script_line=script_line,
            )
    return prompt


ImageMode = Literal["upload", "generate", "model"]


class PlanImage(WorkshopFields):
    mode: ImageMode = "generate"
    asset_id: AssetId | None = None


class SamplePart(WorkshopFields):
    prompt: str = Field(min_length=1, max_length=7000)
    mapping: dict[str, str] = Field(default_factory=dict, max_length=64)
    spoken_lines: list[Spoken] = Field(default_factory=list, max_length=32)
    no_speech: bool = False

    @model_validator(mode="after")
    def valid_dialogue(self):
        if bool(self.spoken_lines) == self.no_speech:
            raise ValueError("填写逐句台词或声明无对白。")
        return self

    def check_prompt_dialogue(self) -> str:
        return sample_dialogue_prompt(self.prompt, [line.text for line in self.spoken_lines])


class SamplePlan(WorkshopFields):
    id: Token
    idea: Title
    prompt: str = Field(default="", max_length=7000)
    mapping: dict[str, str] = Field(default_factory=dict, max_length=64)
    spoken_lines: list[Spoken] = Field(default_factory=list, max_length=32)
    no_speech: bool = False
    continuity: str = Field(default="", max_length=2000, exclude_if=lambda value: not value)
    segments: list[SamplePart] = Field(default_factory=list, max_length=MAX_SEGMENTS, exclude_if=lambda value: not value)
    hero_image_id: AssetId | None = None
    product_image_id: AssetId | None = None
    # Where each picture comes from: the author's upload, one the workshop generates,
    # or none at all, leaving the video model to cast it from the prompt and the whitebox.
    hero_image_mode: ImageMode = "generate"
    product_image_mode: ImageMode = "generate"
    # Pictures for the template's own slots beyond the two legacy ones, keyed by slot.
    extra_images: dict[SampleImageRole, PlanImage] = Field(default_factory=dict, max_length=8)
    # The author's own prompt for a picture the workshop generates, by slot; empty uses the default.
    image_prompts: dict[SampleImageRole, Annotated[str, StringConstraints(max_length=2000)]] = Field(
        default_factory=dict, max_length=8, exclude_if=lambda value: not value)

    def image(self, key: str) -> PlanImage:
        if key in LEGACY_IMAGE_KEYS:
            return PlanImage(mode=getattr(self, f"{key}_mode"), asset_id=getattr(self, f"{key}_id"))
        return self.extra_images.get(key) or PlanImage()
    resolution: Literal["480p", "768p", "1080p", "2k"] = "768p"

    @model_validator(mode="after")
    def valid_dialogue(self):
        if self.segments:
            if not self.continuity or self.spoken_lines or self.no_speech:
                raise ValueError("请填写全片共用的人物、服装和场景，并在各段中填写台词。")
        elif (not self.prompt or not self.mapping or bool(self.spoken_lines) == self.no_speech):
            raise ValueError("填写样片提示词和对应表，再填写逐句台词或声明无对白。")
        return self

    def check_prompt_dialogue(self) -> str:
        if self.segments:
            prepared = [part.check_prompt_dialogue() for part in self.segments]
            return prepared[0]
        return sample_dialogue_prompt(self.prompt, [line.text for line in self.spoken_lines])

    def expected_dialogue(self) -> str:
        lines = (line for part in self.segments for line in part.spoken_lines) if self.segments else self.spoken_lines
        return " ".join(line.text for line in lines)

    def is_silent(self) -> bool:
        return all(part.no_speech for part in self.segments) if self.segments else self.no_speech


class VoiceUpload(WorkshopFields):
    kind: Literal["upload"]
    asset_id: AssetId


class VoiceWindow(WorkshopFields):
    kind: Literal["source"]
    start_sec: float = Field(ge=0, le=3600)
    duration_sec: float = Field(ge=2, le=15)


class EditDraft(WorkshopFields):
    revision: int = Field(ge=1)
    title: Title | None = None
    source_asset_id: AssetId | None = None
    whitebox_prompt: str | None = Field(default=None, max_length=12000)
    start_sec: float | None = Field(default=None, ge=0, le=3600)
    use_original_soundtrack: bool | None = None
    duration_sec: int | None = Field(default=None, strict=True, ge=4, le=MAX_TEMPLATE_SECONDS)
    segment_starts: list[Annotated[float, Field(ge=0, le=3600)]] | None = Field(default=None, max_length=MAX_SEGMENTS)
    aspect_ratio: Ratio | None = None
    retain_source_audio: bool | None = None
    whitebox_model: Literal["wan3.0-video", METASO_MODEL] | None = None
    rules: Rules | None = None
    voice_reference: Annotated[VoiceUpload | VoiceWindow, Field(discriminator="kind")] | None = None
    sample_plans: list[SamplePlan] | None = Field(default=None, max_length=3)
    scene: Token | None = None
    #: Every type the template is filed under; ``scene`` is the first for older clients.
    scenes: list[Token] | None = Field(default=None, max_length=32)
    industries: list[Token] | None = Field(default=None, max_length=32)
    handheld_shape: HandheldShape | None = None
    tags: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48)]] | None = Field(
        default=None, max_length=24,
    )

    @field_validator("sample_plans")
    @classmethod
    def distinct_samples(cls, plans):
        if plans and (len({plan.id for plan in plans}) != len(plans)
                      or len({plan.idea.casefold() for plan in plans}) != len(plans)):
            raise ValueError("每条样片需要不同的标识和立意。")
        return plans

    @field_validator("tags")
    @classmethod
    def distinct_tags(cls, tags):
        return list(dict.fromkeys(tags)) if tags is not None else None


class DraftAction(WorkshopFields):
    revision: int = Field(ge=1)
    request_id: Token
    action: Stage
    sample_id: Token | None = None
    segment: int | None = Field(default=None, ge=1, le=MAX_SEGMENTS)
    # start_sample only: make the sample's pictures and stop before the video model is called.
    images_only: bool = False
    # With images_only: make just this one picture again (a "帮我生成" slot); the others stay as they are.
    image_role: Token | None = None
    approved: bool | None = None
    override_reason: str | None = Field(default=None, max_length=1000)
    resolution_reason: str | None = Field(default=None, max_length=1000)


T = TypeVar("T", bound=BaseModel)


def _parse(model: type[T], value) -> T:
    try:
        return model.model_validate(value)
    except (ValidationError, ValueError) as exc:
        # Pydantic renders rejected input by default; never echo private prompts.
        errors = exc.errors(include_input=False, include_url=False) if isinstance(exc, ValidationError) else []
        detail = errors[0]["msg"] if errors else "请检查输入。"
        raise LightError("MOTION_WORKSHOP_INVALID", detail, 422) from None


def _error(message: str, status=409) -> LightError:
    return LightError("MOTION_WORKSHOP_STATE", message, status)


async def _permit(db, workspace_id: str) -> None:
    if not await is_creative_team(db, workspace_id):
        raise LightError("MOTION_WORKSHOP_FORBIDDEN", "模板工坊仅供创意团队工作区使用。", 403)


async def _owned(db, user_id: str, workspace_id: str, draft_id: str, *, lock=False) -> MotionWorkshop:
    await _permit(db, workspace_id)
    stmt = select(MotionWorkshop).where(MotionWorkshop.id == draft_id, MotionWorkshop.owner_id == user_id,
                                       MotionWorkshop.workspace_id == workspace_id, MotionWorkshop.deleted_at.is_(None))
    row = await db.scalar(stmt.with_for_update() if lock else stmt)
    if row is None:
        raise _error("找不到这个工坊草稿。", 404)
    return row


async def _edition_status(db, row) -> str:
    if not row.edition_id or row.data.get("reopened"):
        return "draft"
    edition = await db.get(MediaTemplateEdition, row.edition_id)
    return edition.status if edition else "draft"


async def _assets(db, row, requested: dict[str, str], *, lock=False) -> dict:
    if not requested:
        return {}
    statement = owned_ready_query(row.owner_id, row.workspace_id).where(FileAsset.id.in_(requested))
    assets = await db.scalars(statement.with_for_update() if lock else statement)
    found = {asset.id: asset for asset in assets}
    if any(key not in found or not found[key].mime.startswith(kind + "/") for key, kind in requested.items()):
        raise _error("资料缺失或类型不符，请重新选择当前工作区的素材。", 422)
    return found


async def _signed(db, row, ids) -> dict[str, str]:
    if not ids:
        return {}
    try:
        oss = get_oss()
    except OssNotConfigured:
        return {}
    assets = await db.scalars(owned_ready_query(row.owner_id, row.workspace_id).where(FileAsset.id.in_(ids)))
    return {asset.id: oss.presign_get(asset.oss_key) for asset in assets}


def _prompt_view(plan, key, task) -> dict:
    # Only a picture the workshop draws for this slot has a prompt to show and edit.
    if task["source"] != "generated" or plan.image(key).asset_id or plan.image(key).mode != "generate":
        return {}
    return {"generation_prompt": _image_prompt(plan, key, task.get("name")),
            "default_prompt": _image_prompt(plan, key, task.get("name"), default=True),
            **({"prompt_edited": True} if (plan.image_prompts.get(key) or "").strip() else {})}


async def preview_sample(user_id, workspace_id, draft_id, sample_id: str, segment: int | None = None) -> dict:
    """Exactly what generating this sample would send to the video model, worked out without sending anything.

    Pictures already made (or uploaded, or kept for a single segment) are shown; the ones still to be made are
    marked pending. The prompt is the final one, with the picture introductions the video model will read.
    """
    from light import motion_workshop_media as media

    async with get_db_session() as db:
        row = await _owned(db, user_id, workspace_id, draft_id)
        data = dict(row.data)
        if not whiteboxes_approved(data) or not data.get("rules"):
            raise _error("先确认每段白模并保存改编规则。")
        plan = _plan(data, sample_id)
        operation = {"action": "start_sample", "request_id": "preview", "sample_id": sample_id,
                     "key": f"motion-workshop:{row.id}:preview:{sample_id}"}
        only = None
        if segment is not None and segment_count(data) > 1:
            only = _segment_number(data, segment)
            _kept_parts(data, plan, sample_id, only)
            operation["only_segment"] = only
        operation = await _prepare_sample_images(db, row, data, operation)
        ctx = await _ctx(db, row)
        spec = specification(data, [plan])
        takes = []
        for number in [only] if only else range(1, segment_count(data) + 1):
            args = _video_sample_args(data, plan, operation, number, spec=spec)
            options = _sample_kwargs(data, plan, operation, number)
            prompt = await media.validate_sample(ctx, *args, **options)
            inputs = [{"role": "reference_video", "asset_id": args[0], "slot": "whitebox"}]
            inputs += [{"role": "reference_image", "slot": key, "source": task["source"], "name": task.get("name"),
                        "asset_id": task.get("asset_id"), **({} if task.get("asset_id") else {"pending": True}),
                        **_prompt_view(plan, key, task)}
                       for key, task in operation["image_tasks"].items() if task["source"] != "none"]
            if options.get("voice_asset_id"):
                inputs.append({"role": "reference_audio", "asset_id": options["voice_asset_id"], "slot": "voice"})
            take = spec.segments[number - 1]
            takes.append({"segment": number, "model": media.METASO_MODEL, "prompt": prompt,
                          "duration": take.duration_sec, "ratio": take.aspect_ratio, "resolution": plan.resolution,
                          "inputs": inputs,
                          "left_to_model": [key for key, task in operation["image_tasks"].items()
                                            if task["source"] == "none"]})
        signed = await _signed(db, row, {item["asset_id"] for take in takes for item in take["inputs"]
                                         if item.get("asset_id")})
        for take in takes:
            take["inputs"] = [{**item, "media_url": signed.get(item.get("asset_id"))} for item in take["inputs"]]
        return {"sample_id": sample_id, "takes": takes,
                **({"original_soundtrack": True} if data.get("use_original_soundtrack") else {})}


async def _submitted(db, row, data) -> dict[str, list[dict]]:
    """What each sample actually sent to the video model: the prompt and the reference files, by segment."""
    from db.models.video_job import VideoJob

    jobs: dict[str, tuple[str, int]] = {}
    kept = data.get("sample_segment_results", {})
    for sample_id, record in (data.get("samples") or {}).items():
        parts = next((parts for parts in (record.get("parts"), (kept.get(sample_id) or {}).get("parts"))
                      if parts and any(part.get("job_id") for part in parts)), [])
        if parts:
            jobs |= {part["job_id"]: (sample_id, part["segment"]) for part in parts if part.get("job_id")}
        elif record.get("job_id"):
            jobs[record["job_id"]] = (sample_id, 1)
    if not jobs:
        return {}
    rows = await db.scalars(select(VideoJob).where(VideoJob.id.in_(jobs), VideoJob.user_id == row.owner_id,
                                                   VideoJob.session_id == row.session_id))
    found = {job.id: job for job in rows}
    names = {asset.id: asset for asset in await db.scalars(owned_ready_query(row.owner_id, row.workspace_id).where(
        FileAsset.id.in_({asset for job in found.values() for asset in (job.request_data or {}).get("input_asset_ids", [])})))}
    out: dict[str, list[dict]] = {}
    for job_id, (sample_id, segment) in jobs.items():
        if not (job := found.get(job_id)):
            continue
        request = job.request_data or {}
        inputs = [{"role": role, "asset_id": asset, "mime": names[asset].mime, "name": names[asset].name}
                  for role, asset in zip(request.get("roles", []), request.get("input_asset_ids", []), strict=False)
                  if asset in names]
        out.setdefault(sample_id, []).append({
            "segment": segment, "job_id": job.id, "model": job.model, "prompt": job.prompt or "",
            "duration": request.get("duration"), "resolution": request.get("resolution"), "inputs": inputs,
            **({"output_asset_id": job.output_asset_id} if job.output_asset_id else {})})
    for takes in out.values():
        takes.sort(key=lambda take: take["segment"])
    return out


async def _show(db, row) -> dict:
    data = row.data
    boxes = whiteboxes(data)
    whitebox = next((record for record in boxes if record), None)
    samples = data.get("samples", {})
    silent_samples = {plan["id"] for plan in data.get("sample_plans", [])
                      if plan.get("no_speech") or (plan.get("segments") and all(part.get("no_speech") for part in plan["segments"]))}
    source_id = data.get("source_asset_id")
    voice_id = (data.get("voice_reference") or {}).get("asset_id")
    status = await _edition_status(db, row)
    rejection_reason = None
    if row.edition_id and (status == "rejected" or data.get("reopened")):
        rejection_reason = await db.scalar(
            select(MediaTemplateReview.reason).where(MediaTemplateReview.edition_id == row.edition_id,
                                                      MediaTemplateReview.decision == "rejected")
            .order_by(MediaTemplateReview.created_at.desc()).limit(1)
        )
    ids = {record["asset_id"] for record in [*boxes, *samples.values()] if record and record.get("asset_id")}
    submitted = await _submitted(db, row, data)
    ids |= {item["asset_id"] for takes in submitted.values() for take in takes for item in take["inputs"]}
    ids |= {take["output_asset_id"] for takes in submitted.values() for take in takes if take.get("output_asset_id")}
    if source_id:
        ids.add(source_id)
    if voice_id:
        ids.add(voice_id)
    signed = await _signed(db, row, ids)

    def preview(record):
        return {**record, "media_url": signed.get(record.get("asset_id"))}

    def sample_preview(sample_id, record):
        if data.get("use_original_soundtrack"):
            record = {key: value for key, value in record.items()
                      if key not in {"transcript", "dialogue_matches", "dialogue_override", "transcription_error"}}
        elif sample_id in silent_samples and (record.get("transcript") or "").strip():
            record = {**record, "dialogue_matches": False,
                      "approved": bool(record.get("approved") and record.get("dialogue_override"))}
        # A segmented sample whose parts were kept can have a single segment made again.
        kept = sample_id in data.get("sample_segment_results", {}) and record.get("asset_id")
        sent = [{**take, "inputs": [{**item, "media_url": signed.get(item["asset_id"])} for item in take["inputs"]],
                 **({"output_url": signed.get(take["output_asset_id"])} if take.get("output_asset_id") else {})}
                for take in submitted.get(sample_id, [])]
        return {"sample_id": sample_id, **preview(record), **({"segments_kept": True} if kept else {}),
                **({"submitted": sent} if sent else {})}

    active = data.get("active")
    sample_images = {}
    if data.get("generated_sample_images"):
        for plan in data.get("sample_plans", []):
            ready = _cached_images(data, plan)
            if ready:
                parsed = _parse(SamplePlan, plan)
                sample_images[plan["id"]] = [_image_view(role, image) for role, image in ready.items()
                                            if not parsed.image(role).asset_id]

    return {
        **{key: value for key, value in data.items() if key not in {
            "active", "last_request", "reopened", "samples", "whitebox", "whitebox_fallback", "sample_fallbacks",
            "sample_image_attempts", "generated_sample_images", "whiteboxes", "whitebox_fallbacks",
            "sample_segment_attempts", "sample_segment_results", "suggested_speech",
        }},
        "id": row.id, "session_id": row.session_id, "revision": row.revision, "title": row.title,
        "status": status, "edition_id": row.edition_id, "rejection_reason": rejection_reason,
        "source_media_url": signed.get(source_id), "updated_at": _iso(row.updated_at),
        "voice_reference_media_url": signed.get(voice_id),
        "retain_source_audio": data.get("retain_source_audio", False),
        "whitebox_model": _whitebox_model(data),
        "whitebox": preview(whitebox) if whitebox else None,
        **({"segment_starts": segment_starts(data), "whiteboxes": [preview(box) if box else None for box in boxes]}
           if len(boxes) > 1 else {}),
        "samples": [sample_preview(key, record) for key, record in samples.items()],
        "active": _active_view(active) if active else None,
        "sample_images": sample_images,
    }


async def list_drafts(user_id: str, workspace_id: str) -> list[dict]:
    async with get_db_session() as db:
        await _permit(db, workspace_id)
        rows = await db.scalars(select(MotionWorkshop).where(
            MotionWorkshop.owner_id == user_id, MotionWorkshop.workspace_id == workspace_id,
            MotionWorkshop.deleted_at.is_(None),
        ).order_by(MotionWorkshop.updated_at.desc()).limit(50))
        return [{"id": row.id, "title": row.title, "revision": row.revision, "session_id": row.session_id,
                 "status": await _edition_status(db, row), "updated_at": _iso(row.updated_at)} for row in rows]


async def create(user_id: str, workspace_id: str, body: CreateDraft) -> dict:
    from session.session import create_session

    async with get_db_session() as db:
        await _permit(db, workspace_id)
        motion_admissions.require_open()
    draft_id = ascending("motion-ws")

    async def bind(db, session):
        await _permit(db, workspace_id)
        motion_admissions.require_open()
        stamp = datetime.now(timezone.utc)
        db.add(MotionWorkshop(id=draft_id, workspace_id=workspace_id, owner_id=user_id, session_id=session.id,
                              title=body.title, revision=1, created_at=stamp, updated_at=stamp,
                              data={"start_sec": 0, "duration_sec": 15, "aspect_ratio": "16:9", "whitebox_prompt": WHITEBOX_PROMPT,
                                    "sample_plans": [], "samples": {}, "tags": [], "industries": []}))

    await create_session(user_id=user_id, workspace_id=workspace_id, title=body.title,
                         visibility="private", light_entry=ENTRY, on_created=bind)
    return await get(user_id, workspace_id, draft_id)


async def get(user_id, workspace_id, draft_id) -> dict:
    async with get_db_session() as db:
        return await _show(db, await _owned(db, user_id, workspace_id, draft_id))


async def soft_delete_locked(db, row: MotionWorkshop, *, edition_id: str | None = None) -> None:
    from light.media_templates import soft_delete_family

    if row.deleted_at:
        return
    motion_admissions.require_open()
    if row.data.get("active"):
        raise LightError("MOTION_WORKSHOP_DELETE_ACTIVE", "请先完成或取消当前步骤，再删除草稿。", 409)
    stamp = (await soft_delete_family(db, f"mf_{row.id}", edition_id or row.edition_id)
             if row.edition_id else datetime.now(timezone.utc))
    row.deleted_at = stamp


async def delete(user: dict, workspace_id: str, draft_id: str) -> None:
    from notifications.testing import check_admin

    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft_id, with_for_update=True)
        if row is None:
            raise _error("找不到这个工坊草稿。", 404)
        if (row.owner_id, row.workspace_id) != (user["user_id"], workspace_id):
            await check_admin(db, user)
        await soft_delete_locked(db, row)


def _save(row, data):
    if row.data != data:
        row.data = data
        row.revision += 1
        row.updated_at = datetime.now(timezone.utc)


def _check_revision(row, revision):
    if row.revision != revision:
        raise LightError("MOTION_WORKSHOP_CHANGED", "草稿已更新，请刷新后继续。", 409)


def _plan(data, sample_id) -> SamplePlan:
    match = next((record for record in data.get("sample_plans", []) if record["id"] == sample_id), None)
    if match is None:
        raise _error("请选择本草稿的一条样片。", 422)
    plan = _parse(SamplePlan, match)
    plan.check_prompt_dialogue()
    return plan


def _rules_match(current, proposed) -> bool:
    if current == proposed:
        return True
    if current is None or proposed is None:
        return False
    try:
        return Rules.model_validate(current) == Rules.model_validate(proposed)
    except ValidationError:
        return False


def _replace_rules(data, rules) -> None:
    if not _rules_match(data.get("rules"), rules):
        data.update(rules=rules, samples={})
        data.pop("sample_fallbacks", None)


def _completed_transcript(record) -> bool:
    return isinstance(record.get("transcript"), str) and not record.get("transcription_error")


def dialogue_passed(plan: SamplePlan, record: dict, *, original_soundtrack=False) -> bool:
    if original_soundtrack:
        return plan.is_silent() and not record.get("soundtrack_fallback")
    if record.get("dialogue_matches") is True and not (plan.is_silent() and (record.get("transcript") or "").strip()):
        return True
    override = record.get("dialogue_override") or {}
    return bool(_completed_transcript(record) and override.get("reason") and override.get("operator_id")
                and override.get("created_at"))


def _whitebox_model(data) -> str:
    from light.motion_workshop_media import WAN_MODEL

    return data.get("whitebox_model") or WAN_MODEL


def segment_seconds(data) -> list[int]:
    """Each segment runs from its start to the next one's; the last one to the end of the template."""
    starts = segment_starts(data)
    if len(starts) == 1:
        return [data["duration_sec"]]
    ends = [*starts[1:], data["start_sec"] + data["duration_sec"]]
    return [round(end - start) for start, end in zip(starts, ends, strict=True)]


def segment_count(data) -> int:
    return len(segment_durations(data["duration_sec"]))


def segment_starts(data) -> list[float]:
    seconds = segment_durations(data["duration_sec"])
    starts = data.get("segment_starts")
    if starts and len(starts) == len(seconds):
        return starts
    return [data["start_sec"] + sum(seconds[:index]) for index in range(len(seconds))]


def _segment_number(data, number) -> int:
    count = segment_count(data)
    if number is None and count == 1:
        return 1
    if number is None or not 1 <= number <= count:
        raise _error("请选择要制作或检查的片段。", 422)
    return number


def whiteboxes(data) -> list[dict | None]:
    if segment_count(data) == 1:
        return [data.get("whitebox")]
    return [data.get("whiteboxes", {}).get(str(number)) for number in range(1, segment_count(data) + 1)]


def whiteboxes_approved(data) -> bool:
    return all(record and record.get("approved") for record in whiteboxes(data))


def _whitebox(data, number) -> dict:
    return whiteboxes(data)[number - 1] or {}


def _set_whitebox(data, number, record) -> None:
    if segment_count(data) == 1:
        data["whitebox"] = record
    else:
        data["whiteboxes"] = {**data.get("whiteboxes", {}), str(number): record}


def _active_duration(data, number: int | None = None) -> int:
    return segment_seconds(data)[(number or 1) - 1]


def _sample_spec(plan, key) -> dict:
    if plan.segments:
        all_mapping = {name: value for part in reversed(plan.segments) for name, value in part.mapping.items()}
        return {"output_key": key, "prompt": plan.segments[0].check_prompt_dialogue(), "mapping": all_mapping, "model": METASO_MODEL,
                "continuity": plan.continuity,
                "segments": [{"prompt": part.check_prompt_dialogue(), "mapping": part.mapping} for part in plan.segments]}
    return {"output_key": key, "prompt": plan.prompt, "mapping": plan.mapping, "model": METASO_MODEL}


def _check_original_soundtrack(data, plans: list[SamplePlan]) -> bool:
    from light.motion_soundtrack import DIALOGUE_ERROR, SOURCE_ERROR, VOICE_ERROR, check_contiguous

    if not data.get("use_original_soundtrack"):
        return False
    if data.get("voice_reference"):
        raise LightError("MOTION_WORKSHOP_SOUNDTRACK_VOICE", VOICE_ERROR, 422)
    rules = data.get("rules") or {}
    if (rules.get("speech") or any(part.get("speech") for part in rules.get("segments", []))
            or any(not plan.is_silent() for plan in plans)):
        raise LightError("MOTION_WORKSHOP_SOUNDTRACK_DIALOGUE", DIALOGUE_ERROR, 422)
    if not data.get("source_asset_id"):
        raise LightError("MOTION_WORKSHOP_SOUNDTRACK_SOURCE", SOURCE_ERROR, 422)
    try:
        check_contiguous(segment_starts(data))
    except ValueError as exc:
        raise LightError("MOTION_WORKSHOP_SOUNDTRACK_CONTIGUOUS", str(exc), 422) from None
    return True


def specification(data, plans: list[SamplePlan], *, keys: dict | None = None) -> MotionSpec:
    rules = _parse(Rules, data.get("rules"))
    soundtrack = _check_original_soundtrack(data, plans)
    source = dict((keys or {}).get("source") or {})
    if soundtrack:
        source.update(original_key=source.get("original_key", "media-templates/motion/workshop/source"),
                      soundtrack_start_sec=segment_starts(data)[0])
    count = segment_count(data)
    if count > 1 and len(rules.segments) != count:
        raise _error("请为每个片段保存动作与台词时间段。", 422)
    if count == 1 and (rules.segments or any(plan.segments for plan in plans)):
        raise _error("单段模板请仅填写一组规则和样片。", 422)
    keys = keys or {"whiteboxes": [f"media-templates/motion/workshop/whitebox-{number}.mp4"
                                   for number in range(1, count + 1)],
                    "samples": {plan.id: f"media-templates/motion/workshop/sample-{plan.id}.mp4"
                                for plan in plans}}
    whitebox_keys = keys.get("whiteboxes") or [keys["whitebox"]]
    values = rules.model_dump(exclude={"action", "speech", "segments"}, mode="json")
    return _parse(MotionSpec, {
        **values,
        "handheld_shape": data.get("handheld_shape"),
        "segments": [
            {"whitebox_key": key, "duration_sec": _active_duration(data, number), "aspect_ratio": data["aspect_ratio"],
             "has_audio": ((_whitebox(data, number).get("facts") or {}).get("has_audio") is True),
             "action": notes.action or ACTION_FROM_WHITEBOX, "speech": [entry.model_dump() for entry in notes.speech]}
            for number, (key, notes) in enumerate(
                zip(whitebox_keys, rules.segments if count > 1 else [rules], strict=True), 1,
            )
        ],
        "samples": [_sample_spec(plan, keys["samples"][plan.id]) for plan in plans],
        **({"source": source} if source else {}),
        "use_original_soundtrack": soundtrack,
        **({"voice_reference": keys["voice_reference"]} if "voice_reference" in keys else {}),
    })


async def _voice_change(user_id, workspace_id, draft_id, body: EditDraft) -> dict:
    from light import motion_voice
    from light.motion_soundtrack import VOICE_ERROR

    selection = body.voice_reference
    async with get_db_session() as db:
        row = await _owned(db, user_id, workspace_id, draft_id)
        await _require_editable(db, row, body.revision)
        original_soundtrack = (body.use_original_soundtrack if "use_original_soundtrack" in body.model_fields_set
                               else row.data.get("use_original_soundtrack"))
        if original_soundtrack:
            raise LightError("MOTION_WORKSHOP_SOUNDTRACK_VOICE", VOICE_ERROR, 422)
        if isinstance(selection, VoiceUpload):
            asset = (await _assets(db, row, {selection.asset_id: "audio"}))[selection.asset_id]
        else:
            source_id = body.source_asset_id if "source_asset_id" in body.model_fields_set else row.data.get("source_asset_id")
            ctx = await _ctx(db, row)
    if isinstance(selection, VoiceUpload):
        if asset.source != "user":
            raise LightError("MOTION_WORKSHOP_VOICE_FORMAT", "请选择自己上传的音频文件。", 422)
        return {"kind": "upload", "asset_id": asset.id, **await motion_voice.workshop_voice_facts(asset)}
    if not source_id:
        raise LightError("MOTION_WORKSHOP_VOICE_WINDOW", "请先选用带声音的原片。", 422)
    asset_id, facts = await motion_voice.extract(
        ctx, source_id, selection.start_sec, selection.duration_sec,
    )
    return {"kind": "source", "asset_id": asset_id, "source_asset_id": source_id,
            "start_sec": selection.start_sec, "window_sec": selection.duration_sec, **facts}


async def _require_editable(db, row, revision) -> None:
    motion_admissions.require_open()
    _check_revision(row, revision)
    if await _edition_status(db, row) != "draft" or row.data.get("active"):
        raise _error("请先完成或取消当前步骤，再修改草稿。")


async def edit(user_id, workspace_id, draft_id, body: EditDraft) -> dict:
    # FFprobe and FFmpeg run before taking the write lock. A concurrent editor's
    # revision or state change wins even if this request's extraction completes.
    voice = await _voice_change(user_id, workspace_id, draft_id, body) if body.voice_reference else None
    async with get_db_session() as db:
        row = await _owned(db, user_id, workspace_id, draft_id, lock=True)
        await _require_editable(db, row, body.revision)
        for plan in body.sample_plans or []:
            plan.check_prompt_dialogue()
        changes = body.model_dump(mode="json", exclude_unset=True, exclude={"revision", "title"})
        for key in changes.keys() - {"source_asset_id", "rules", "scene", "handheld_shape", "voice_reference"}:
            if changes[key] is None:
                raise _error("请为所选字段提供有效值。", 422)
        if "rules" in changes and _rules_match(row.data.get("rules"), changes["rules"]):
            changes.pop("rules")
        if changes.get("retain_source_audio") is False and "retain_source_audio" not in row.data:
            changes.pop("retain_source_audio")
        if changes.get("whitebox_model") == _whitebox_model(row.data):
            changes.pop("whitebox_model")
        if changes.get("use_original_soundtrack") is False and "use_original_soundtrack" not in row.data:
            changes.pop("use_original_soundtrack")
        if changes.get("source_asset_id"):
            await _assets(db, row, {changes["source_asset_id"]: "video"})
        source_id = changes.get("source_asset_id", row.data.get("source_asset_id"))
        if voice:
            await _assets(db, row, {voice["asset_id"]: "audio"})
            changes["voice_reference"] = voice
        elif "voice_reference" not in changes:
            previous_voice = row.data.get("voice_reference") or {}
            if previous_voice.get("kind") == "source" and previous_voice.get("source_asset_id") != source_id:
                changes["voice_reference"] = None
        data = {**row.data, **changes}
        if ("source_asset_id" in changes and not data.get("source_asset_id") and data.get("use_original_soundtrack")
                and "use_original_soundtrack" not in changes):
            data["use_original_soundtrack"] = False
        if (not valid_template_duration(data["duration_sec"])
                and data["duration_sec"] != row.data.get("duration_sec")):
            raise _error(f"模板时长请填 4 至 {MAX_TEMPLATE_SECONDS} 秒。每 15 秒为一段，最后一段至少 4 秒。", 422)
        count = segment_count(data)
        if "segment_starts" not in changes and (
            data["start_sec"] != row.data.get("start_sec") or count != segment_count(row.data)
        ):
            data.pop("segment_starts", None)
        starts = segment_starts(data)
        if (len(starts) != count or starts != sorted(set(starts)) or starts[0] != data["start_sec"]
                or any(start > 3600 for start in starts)):
            raise _error("各片段开始时间需按顺序排列，第一段须与原片起点相同。", 422)
        cut_changed = any(data.get(key) != row.data.get(key) for key in ("duration_sec", "start_sec", "segment_starts"))
        if count > 1 and cut_changed and (any(not float(start - data["start_sec"]).is_integer() for start in starts)
                          or not valid_segment_durations(segment_seconds(data), data["duration_sec"])):
            raise _error("每段从这一段的切点到下一段的切点，须是整秒，且 4 至 15 秒。", 422)
        if count == segment_count(row.data) and starts == segment_starts(row.data):
            if "segment_starts" in row.data:
                data["segment_starts"] = row.data["segment_starts"]
            else:
                data.pop("segment_starts", None)
        if body.rules:
            if count > 1 and len(body.rules.segments) != count:
                raise _error("请为每个片段保存动作与台词时间段。", 422)
            if count == 1 and body.rules.segments:
                raise _error("单段模板请仅填写一组规则和样片。", 422)
            if any(item.segment is not None and item.segment > count for item in body.rules.skeleton):
                raise _error("要点指向了不存在的片段。", 422)
        if body.sample_plans:
            for plan in body.sample_plans:
                if count > 1 and len(plan.segments) != count:
                    raise _error("请为样片填写各片段的提示词和台词。", 422)
                if count == 1 and plan.segments:
                    raise _error("单段模板请仅填写一组规则和样片。", 422)
        rules = data.get("rules") or {}
        if data.get("suggested_speech") != rules.get("speech"):
            data.pop("suggested_speech", None)
        if data.get("use_original_soundtrack") and data.get("suggested_speech"):
            data["rules"] = {**rules, "speech": []}
            data.pop("suggested_speech")

        changed = {key for key in set(data) | set(row.data) if data.get(key) != row.data.get(key)}
        if data.get("use_original_soundtrack"):
            _check_original_soundtrack(data, [_parse(SamplePlan, plan) for plan in data.get("sample_plans", [])])
            if changed & {"use_original_soundtrack", "source_asset_id", "start_sec", "duration_sec", "segment_starts"}:
                ctx = await _ctx(db, row)
                # Audio extraction can take seconds. Drop the read-only lock
                # and compare the revision again before saving the checked window.
                await db.commit()
                await _inspect_soundtrack(ctx, data)
                await db.refresh(row, with_for_update=True)
                await _permit(db, workspace_id)
                if row.deleted_at:
                    raise _error("请先完成或取消当前步骤，再修改草稿。")
                await _require_editable(db, row, body.revision)
        pending_box_review = data.get("whitebox_fallback") or data.get("whitebox_fallbacks")
        sample_fields = {"rules", "sample_plans", "voice_reference", "use_original_soundtrack"}
        if pending_box_review and changed & sample_fields and not changed & SOURCE_FIELDS:
            raise _error("请先确认或拒绝新白模，再修改规则和样片。")
        if changed & SOURCE_FIELDS:
            data.update(whitebox=None, rules=None, samples={})
            data.pop("suggested_speech", None)
            data.pop("whitebox_fallback", None)
            data.pop("whitebox_fallbacks", None)
            data.pop("whiteboxes", None)
            data.pop("sample_fallbacks", None)
            data.pop("sample_segment_attempts", None)
        elif changed & {"rules", "voice_reference", "use_original_soundtrack"}:
            data["samples"] = {}
            data.pop("sample_fallbacks", None)
        elif "sample_plans" in changed:
            if data.pop("step_image_error", None):
                data.pop("step_error", None)
            previous = {plan["id"]: plan for plan in row.data.get("sample_plans", [])}
            keep = {plan["id"] for plan in data["sample_plans"] if plan == previous.get(plan["id"])}
            data["samples"] = {key: value for key, value in data.get("samples", {}).items() if key in keep}
            if "sample_segment_attempts" in data:
                remaining = {plan["id"] for plan in data["sample_plans"]}
                data["sample_segment_attempts"] = {key: value for key, value in data["sample_segment_attempts"].items()
                                                   if key in remaining}
            data["sample_fallbacks"] = {key: value for key, value in data.get("sample_fallbacks", {}).items()
                                        if key in keep}
        if "scenes" in changes:
            data["scene"] = data["scenes"][0] if data["scenes"] else None
        elif "scene" in changes:
            data["scenes"] = [data["scene"]] if data["scene"] else []
        if "industries" in changed and data.get("rules"):
            # The rules keep one industry code for older readers; the chosen industries decide it.
            chosen = data["industries"]
            data["rules"] = {**data["rules"], "scope": chosen[0] if len(chosen) == 1 else "general"}
        if body.title and row.title != body.title:
            row.title = body.title
            # A title participates in the edition snapshot too.
            data.pop("last_request", None)
            if row.data == data:
                row.revision += 1
                row.updated_at = datetime.now(timezone.utc)
        _save(row, data)
        return await _show(db, row)


async def _inspect_soundtrack(ctx, data) -> None:
    from light import motion_workshop_media as media

    asset = await media._asset(ctx, data["source_asset_id"], "video")
    await _check_soundtrack_asset(asset.oss_key, data)


async def _check_soundtrack_asset(oss_key, data) -> None:
    from core.oss import OssError, OssNotConfigured
    from light import motion_soundtrack

    track = motion_soundtrack.Soundtrack(oss_key, segment_starts(data)[0])
    try:
        await motion_soundtrack.validate_source(get_oss(), track, data["duration_sec"])
    except motion_soundtrack.UnavailableSoundtrack as exc:
        code = ("MOTION_WORKSHOP_SOUNDTRACK_WINDOW" if str(exc) == motion_soundtrack.WINDOW_ERROR
                else "MOTION_WORKSHOP_SOUNDTRACK_SOURCE")
        raise LightError(code, str(exc), 422) from None
    except (motion_soundtrack.SoundtrackError, OssError, OssNotConfigured, TimeoutError):
        raise LightError("MOTION_WORKSHOP_SOUNDTRACK_PROBE", "暂时无法检查原片音轨，可以重试。", 503) from None


async def _ctx(db, row) -> ToolContext:
    session = await db.get(Session, row.session_id)
    if (session is None or session.is_deleted or session.user_id != row.owner_id
            or session.workspace_id != row.workspace_id or session.light_entry != ENTRY):
        raise _error("工坊工作会话已不可用。")
    return ToolContext(session_id=session.id, user_id=session.user_id,
                       workspace_id=session.workspace_id, project_id=session.project_id)


def _selected(data, name, sample_id=None, segment=1):
    if name == "start_sample":
        return data.get("samples", {}).get(sample_id) or {}
    return _whitebox(data, segment)


def _result(data, operation, result):
    name, sample_id = operation["action"], operation.get("sample_id")
    record = {**result, "approved": False}
    number = operation.get("segment", 1)
    previous = _selected(data, name, sample_id, number)
    if record["status"] not in TERMINAL:
        data["active"] = {**operation, "job_id": record.get("job_id"), "status": record["status"]}
        if previous.get("asset_id"):
            return
    if record["status"] in {"failed", "cancelled"} and previous.get("asset_id"):
        data["step_error"] = record.get("error") or "本次尝试未完成，已保留此前结果。"
        return
    if name == "start_whitebox":
        if record["status"] == "completed" and previous.get("approved"):
            if not _measured_ok(record):
                data["step_error"] = "新白模未通过检查，已保留此前确认的白模和样片。"
                return
            saved = {key: data[key] for key in ("rules", "samples", "sample_fallbacks") if key in data}
            if segment_count(data) == 1:
                data["whitebox_fallback"] = {**saved, "whitebox": previous}
            else:
                data["whitebox_fallbacks"] = {**data.get("whitebox_fallbacks", {}), str(number): {
                    **saved, "whitebox": previous,
                }}
        _set_whitebox(data, number, record)
        if record["status"] == "completed":
            data.update(rules=None, samples={})
            data.pop("sample_fallbacks", None)
    else:
        if record["status"] == "completed" and previous.get("approved"):
            data["sample_fallbacks"] = {**data.get("sample_fallbacks", {}), sample_id: previous}
        data["samples"] = {**data.get("samples", {}), sample_id: record}


def _finish(data, request_id):
    data["active"] = None
    data["last_request"] = request_id


def _image_context(data, plan) -> str:
    # A replacement upload does not change the brief for the other role.
    if plan.get("segments"):
        rules = data.get("rules") or {}
        values = [plan["idea"], plan["continuity"], rules.get("needs"), rules.get("need_names")]
    else:
        values = [_whitebox(data, 1).get("asset_id"), data.get("rules"), plan["idea"], plan["prompt"], plan["mapping"]]
    return _fingerprint(values)


def _image_prompt(plan: "SamplePlan", role: str, name: str | None, *, default: bool = False) -> str:
    """What the image model is asked for this picture: the author's own prompt, or the slot's brief plus the idea."""
    from light.motion_workshop_media import image_role

    if not default and (custom := (plan.image_prompts.get(role) or "").strip()):
        return custom
    brief = motion_segment_prompt(plan.continuity, plan.idea) if plan.segments else plan.prompt
    return f"{image_role(role, name).generation_prompt}\n{brief}"


def _cached_images(data, plan) -> dict:
    cached = data.get("generated_sample_images", {}).get(plan["id"])
    # A segmented draft keeps its references under "whiteboxes"; the legacy single slot may be empty.
    if cached and _whitebox(data, 1).get("asset_id") and cached["context"] == _image_context(data, plan):
        return cached["roles"]
    return {}


def _image_view(role, image) -> dict:
    return {"role": role, **{key: image[key] for key in ("status", "source", "asset_id", "error", "name") if key in image}}


def _seconds_since(instant: str | None) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(instant)).total_seconds() if instant else float("inf")


def _can_abandon_images(operation) -> bool:
    return _seconds_since(operation.get("reserved_at")) >= IMAGE_WAIT_SECONDS


def _active_view(operation):
    operation = _legacy_image_operation(operation)
    view = {key: operation[key] for key in ("action", "request_id", "sample_id", "job_id", "status", "segment")
            if key in operation}
    if operation.get("parts"):
        view["parts"] = [_part_view(part) for part in operation["parts"]]
    if operation.get("status") == "preparing_images":
        view["image_tasks"] = [_image_view(role, image) for role, image in operation["image_tasks"].items()]
        view["can_abandon"] = _can_abandon_images(operation)
    return view


def _legacy_image_operation(operation):
    # Earlier drafts may only have a provider task ID, without recoverable
    # provider/account evidence. Preserve it and offer the normal exit.
    if operation.get("accepted_hero") and "image_tasks" not in operation:
        return {**operation, "status": "preparing_images", "image_tasks": {
            "hero_image": {"source": "generated", "status": "in_progress", "legacy": True,
                           "receipt": operation["accepted_hero"]},
        }}
    return operation


def _remember_images(data, operation, status, reason=None):
    attempt = {"key": operation["key"], "sample_id": operation["sample_id"],
               "image_tasks": operation["image_tasks"], "status": status}
    if reason:
        attempt["resolution"] = reason
    data["sample_image_attempts"] = {**data.get("sample_image_attempts", {}), operation["request_id"]: attempt}


def _save_ready_image(data, operation, role, image):
    cache = dict(data.get("generated_sample_images", {}))
    entry = cache.get(operation["sample_id"], {})
    roles = entry["roles"] if entry.get("context") == operation["image_context"] else {}
    cache[operation["sample_id"]] = {"context": operation["image_context"], "roles": {
        **roles, role: {key: image[key] for key in ("source", "status", "asset_id", "prompt") if key in image},
    }}
    data["generated_sample_images"] = cache


def _close_images(data, operation, request_id, status, message, *, reason=None, role=None):
    _remember_images(data, operation, status, reason)
    result = {"status": status, "error": message}
    if role:
        result["failure_code"] = "MOTION_WORKSHOP_IMAGE_FAILED"
        result["image_error"] = {"role": role, "reason": message}
        data["step_image_error"] = {**result["image_error"], "sample_id": operation["sample_id"]}
    _result(data, operation, result)
    if role or reason:
        data["step_error"] = message
    _finish(data, request_id)


def _fingerprint(values) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _part_key(operation, number):
    return f"{operation['key']}:segment-{number}"


def _part_view(part):
    return {key: part[key] for key in ("segment", "status", "error", "failure_code", "job_id") if key in part}


def _video_sample_args(data, plan, operation, number=1, *, spec=None):
    from light.motion_render import MotionSpokenLine

    part = plan.segments[number - 1] if plan.segments else plan
    prompt = motion_segment_prompt(plan.continuity, part.prompt) if plan.segments else part.prompt
    key = _part_key(operation, number) if plan.segments else operation["key"]
    return (_whitebox(data, number)["asset_id"], spec or specification(data, [plan]), prompt, part.mapping,
            [MotionSpokenLine.model_validate(line.model_dump()) for line in part.spoken_lines],
            operation["image_tasks"], key)


def _sample_kwargs(data, plan, operation, number=1):
    part = plan.segments[number - 1] if plan.segments else plan
    options = {"no_speech": part.no_speech, "resolution": plan.resolution}
    if plan.segments:
        options.update(segment=number, peers=[_part_key(operation, offset)
                                              for offset in range(1, len(plan.segments) + 1) if number != offset])
    return {**options, **_sample_voice(data, no_speech=part.no_speech)}


def _sample_voice(data, *, no_speech: bool = False):
    voice = data.get("voice_reference")
    return {"voice_asset_id": voice["asset_id"]} if voice and not no_speech else {}


def _generated_image_ids(data):
    # Explicitly reusing a generated asset does not turn it into an upload.
    records = [entry["roles"] for entry in data.get("generated_sample_images", {}).values()]
    records.extend(attempt["image_tasks"] for attempt in data.get("sample_image_attempts", {}).values())
    return {image.get("asset_id") or (image.get("receipt") or {}).get("asset_id")
            for images in records for image in images.values() if image.get("source") == "generated"}


async def _prepare_sample_images(db, row, data, operation):
    from light import motion_workshop_media as media

    plan = _plan(data, operation["sample_id"])
    plan_data = plan.model_dump(mode="json")
    cached = _cached_images(data, plan_data)
    generated = _generated_image_ids(data)
    image_tasks = {}
    rules = data.get("rules") or {}
    names = rules.get("need_names") or {}
    kept_images = _kept_images(data, plan, operation["sample_id"]) if operation.get("only_segment") else {}
    if role := operation.get("image_role"):
        chosen = plan.image(role) if role in rules.get("needs", default_needs()) else None
        if chosen is None:
            raise _error("这条样片没有这个配图位。", 422)
        if chosen.mode in {"model", "upload"} or chosen.asset_id:
            raise _error("只有选了「帮我生成」的配图可以单独生成。", 422)
        # Only this picture is made; the cache keeps the others for this brief.
        task = {"status": "queued", "source": "generated", **({"name": names[role]} if role in names else {})}
        return {**operation, "status": "preparing_images", "image_tasks": {role: task},
                "image_context": _image_context(data, plan_data)}
    for key in rules.get("needs", default_needs()):
        chosen = plan.image(key)
        mode = chosen.mode
        if kept_images:
            # Remaking one segment: no new pictures, the kept segments' ones.
            image_tasks[key] = kept_images[key]
        elif mode == "model":
            image_tasks[key] = {"status": "ready", "source": "none"}
        elif asset_id := chosen.asset_id:
            image_tasks[key] = {"status": "ready", "asset_id": asset_id,
                                "source": "generated" if asset_id in generated else "uploaded"}
        elif mode == "upload":
            raise LightError("MOTION_WORKSHOP_ASSET", "有参考图选了「自己上传」但还没上传。请上传，或改选其他方式。", 422)
        elif key in cached and (cached[key].get("prompt") or _image_prompt(plan, key, names.get(key), default=True)) \
                != _image_prompt(plan, key, names.get(key)):
            # The author changed this picture's prompt since it was made: make it again.
            image_tasks[key] = {"status": "queued", "source": "generated"}
        elif key in cached:
            asset_id = cached[key]["asset_id"]
            asset = await db.scalar(owned_ready_query(row.owner_id, row.workspace_id).where(
                FileAsset.id == asset_id, FileAsset.session_id == row.session_id, FileAsset.mime.startswith("image/")))
            image_tasks[key] = dict(cached[key]) if asset else {"status": "queued", "source": "generated"}
        else:
            image_tasks[key] = {"status": "queued", "source": "generated"}
    image_tasks = {key: {**task, "name": names[key]} if key in names else task for key, task in image_tasks.items()}
    operation = {**operation, "status": "preparing_images", "image_tasks": image_tasks,
                 "image_context": _image_context(data, plan_data)}
    ctx = await _ctx(db, row)
    spec = specification(data, [plan])
    for number in range(1, segment_count(data) + 1):
        await media.validate_sample(ctx, *_video_sample_args(data, plan, operation, number, spec=spec),
                                    **_sample_kwargs(data, plan, operation, number))
    return operation


def _image_work(tasks, touched):
    # At most one role's I/O for this attempt holds a current lease. Commit
    # its ready asset before polling a sibling that could end the attempt.
    if any(_seconds_since(task.get("lease_at")) < task.get("lease_seconds", IMAGE_POLL_LEASE_SECONDS)
           for task in tasks.values()):
        return None
    for role, task in tasks.items():
        if task["status"] == "queued":
            return role, True
    for role, task in tasks.items():
        if (role not in touched and task["status"] == "in_progress" and task.get("receipt")
                and not task.get("legacy") and _seconds_since(task.get("lease_at")) >= IMAGE_POLL_LEASE_SECONDS):
            return role, False
    return None


def _matching_image_operation(row, key):
    active = row.data.get("active") or {}
    return active if active.get("key") == key and active.get("status") == "preparing_images" else None


def _with_image_task(operation, role, task):
    return {**operation, "image_tasks": {**operation["image_tasks"], role: task}}


async def _advance_sample_images(user_id, workspace_id, draft_id, operation_key):
    from light import motion_workshop_images as images, motion_workshop_media as media

    touched = set()
    while True:
        async with get_db_session() as db:
            row = await _owned(db, user_id, workspace_id, draft_id, lock=True)
            current = _matching_image_operation(row, operation_key)
            if not current or motion_admissions.paused():
                return None
            tasks = current["image_tasks"]
            if all(task["status"] == "ready" for task in tasks.values()) and current.get("images_only"):
                # The author asked for the pictures alone: they are cached for this brief; no video is sent.
                data = dict(row.data)
                _remember_images(data, current, "ready")
                _finish(data, current["request_id"])
                _save(row, data)
                return None
            if all(task["status"] == "ready" for task in tasks.values()):
                # Claim video dispatch once in durable storage. Only the caller
                # that wins this transition can send the original video key.
                reserved = {**current, "status": "submitting", "reserved_at": datetime.now(timezone.utc).isoformat()}
                data = {**row.data, "active": reserved}
                _remember_images(data, reserved, "ready")
                _save(row, data)
                return reserved
            work = _image_work(tasks, touched)
            if not work:
                return None
            role, start = work
            touched.add(role)
            ctx = await _ctx(db, row)
            lease = uuid4().hex
            role_key = "ws-img-" + hashlib.sha256(f"{operation_key}:{role}".encode()).hexdigest()
            previous_task = tasks[role]
            task = {**previous_task, "status": "in_progress", "lease": lease, "role_key": role_key,
                    "lease_at": datetime.now(timezone.utc).isoformat(),
                    "lease_seconds": IMAGE_WAIT_SECONDS if start else IMAGE_POLL_LEASE_SECONDS}
            plan = _plan(row.data, current["sample_id"])
            image_prompt = _image_prompt(plan, role, task.get("name"))
            task["prompt"] = image_prompt
            _save(row, {**row.data, "active": _with_image_task(current, role, task)})

        async def record_receipt(receipt, claimed_role=role, claimed_lease=lease, claimed_key=role_key):
            async with get_db_session() as db:
                row = await _owned(db, user_id, workspace_id, draft_id, lock=True)
                current = _matching_image_operation(row, operation_key)
                same_role = current and current["image_tasks"].get(claimed_role) or {}
                accepted = bool(receipt.get("task_id"))
                if (same_role.get("role_key") != claimed_key or
                        (not accepted and same_role.get("lease") != claimed_lease)):
                    # Retain a late provider receipt privately for audit. A
                    # retired attempt can never make a new dispatch claim.
                    if accepted:
                        history = dict(row.data.get("sample_image_attempts", {}))
                        attempt = history.get(attempt_id) or {}
                        archived = attempt.get("image_tasks", {}).get(claimed_role, {})
                        if attempt.get("key") == operation_key and archived.get("role_key") == claimed_key:
                            history[attempt_id] = _with_image_task(attempt, claimed_role, {**archived, "receipt": receipt})
                            _save(row, {**row.data, "sample_image_attempts": history})
                    return False
                saved = {**same_role, "receipt": receipt}
                _save(row, {**row.data, "active": _with_image_task(current, claimed_role, saved)})
                return True

        attempt_id = current["request_id"]
        # Release the draft lock during external I/O so cancel and abandon can
        # retire the attempt even while a query or image download is in flight.
        defer_start = start and motion_admissions.paused()
        try:
            if defer_start:
                result = None
            elif start:
                result = await images.start_image(ctx, image_prompt, role_key, record_receipt)
            else:
                async with asyncio.timeout(IMAGE_POLL_TIMEOUT_SECONDS):
                    result = await images.poll_image(ctx, task["receipt"])
        except (TimeoutError, OSError):
            result = {"status": "pending"}

        async with get_db_session() as db:
            row = await _owned(db, user_id, workspace_id, draft_id, lock=True)
            current = _matching_image_operation(row, operation_key)
            if not current or current["image_tasks"][role].get("lease") != lease:
                return None
            if defer_start:
                # No request was sent. Give this exact role back to refresh.
                _save(row, {**row.data, "active": _with_image_task(current, role, previous_task)})
                return None
            task = {key: value for key, value in current["image_tasks"][role].items()
                    if key not in {"lease", "lease_at", "lease_seconds"}}
            data = dict(row.data)
            if result["status"] == "ready":
                task.update(status="ready", asset_id=result["asset_id"])
                _save_ready_image(data, current, role, task)
            elif result["status"] == "failed":
                code = result.get("reason") or "image_generation_failed"
                task.update(status="failed", error=code)
                current = _with_image_task(current, role, task)
                _close_images(data, current, current["request_id"], "failed", code, role=role)
                _save(row, data)
                return None
            data["active"] = _with_image_task(current, role, task)
            _save(row, data)


def _sample_assets(operation):
    tasks = operation["image_tasks"]
    return {**{f"{role}_id": tasks.get(role, {}).get("asset_id") for role in LEGACY_IMAGE_KEYS},
            "images": {role: task["asset_id"] for role, task in tasks.items() if task.get("asset_id")},
            "image_sources": {role: task["source"] for role, task in tasks.items() if task.get("asset_id")}}


def _sample_part_status(parts):
    states = {part["status"] for part in parts}
    if "outcome_unknown" in states and states <= TERMINAL | {"outcome_unknown"}:
        return "outcome_unknown"
    if not states <= TERMINAL:
        return "in_progress"
    if states == {"completed"}:
        return "completed"
    return "failed" if "failed" in states else "cancelled"


def _part_fingerprint(data, plan, operation, number, spec):
    whitebox_id, _, prompt, mapping, lines, _tasks, _key = _video_sample_args(data, plan, operation, number, spec=spec)
    return _fingerprint([
        whitebox_id, spec.segments[number - 1].model_dump(mode="json"),
        [item.model_dump(mode="json") for item in rules_for_segment(spec.skeleton, number)],
        prompt, mapping, [line.model_dump(mode="json") for line in lines],
        plan.segments[number - 1].no_speech, plan.resolution, data.get("voice_reference"),
        *([True] if data.get("use_original_soundtrack") else []),
    ])


def _kept_images(data, plan, sample_id) -> dict[str, dict]:
    """The pictures the kept segments were made with; a segment made again must use the very same ones."""
    results = data["sample_segment_results"][sample_id]
    if results["identity"]["content"] != _image_context(data, plan.model_dump(mode="json")):
        raise _error("这条样片的配图说明变了，其他段不能沿用，请整条重新生成。")
    images = results["identity"]["images"]
    sources = (data.get("samples", {}).get(sample_id) or {}).get("image_sources") or {}
    tasks = {}
    for key in (data.get("rules") or {}).get("needs", default_needs()):
        chosen = plan.image(key)
        kept = images.get(key)
        if chosen.mode == "model" and kept is None:
            tasks[key] = {"status": "ready", "source": "none"}
        elif kept and (chosen.asset_id == kept or (chosen.mode != "model" and not chosen.asset_id)):
            tasks[key] = {"status": "ready", "asset_id": kept, "source": sources.get(key, "generated")}
        else:
            raise _error("这条样片的配图换过了，其他段不能沿用，请整条重新生成。")
    return tasks


def _kept_parts(data, plan, sample_id, only: int) -> dict[int, dict]:
    """The finished parts of the last sample that can stay while segment `only` is made again."""
    results = data.get("sample_segment_results", {}).get(sample_id)
    if not results:
        raise _error("这条样片还没有可沿用的分段结果，请整条生成一次。")
    spec = specification(data, [plan])
    probe = {"key": "", "image_tasks": {}}
    done = {part["segment"]: part for part in results["parts"] if part.get("status") == "completed" and part.get("asset_id")}
    kept = {}
    for number in range(1, len(plan.segments) + 1):
        if number == only:
            continue
        part = done.get(number)
        if not part or part.get("fingerprint") != _part_fingerprint(data, plan, probe, number, spec):
            raise _error(f"第 {number} 段的提示词、台词或设置改过了，不能沿用，请整条重新生成。")
        kept[number] = part
    _kept_images(data, plan, sample_id)
    return kept


async def _run_sample_segments(db, row, ctx, data, operation, *, dispatch, cancel):
    from light import motion_assembly, motion_soundtrack, motion_workshop_media as media
    from session.internal_parts import begin_session_write

    sample_id = operation["sample_id"]
    plan = _plan(data, sample_id)
    spec = specification(data, [plan])
    identity = {"content": operation["image_context"], "images": _sample_assets(operation)["images"]}
    prior = data.get("sample_segment_attempts", {}).get(sample_id) or {}
    parts = operation.get("parts")
    first_dispatch = dispatch and not parts and operation.get("status") != "outcome_unknown"
    if not parts:
        numbers = range(1, len(plan.segments) + 1)
        fingerprints = {number: _part_fingerprint(data, plan, operation, number, spec) for number in numbers}
        recovered = {}
        if only := operation.get("only_segment"):
            try:
                kept = _kept_parts(data, plan, sample_id, only)
                if data["sample_segment_results"][sample_id].get("identity") != identity:
                    raise _error("这条样片的配图变了，其他段不能沿用，请整条重新生成。")
                ready = {asset.id for asset in await db.scalars(owned_ready_query(ctx.user_id, ctx.workspace_id).where(
                    FileAsset.id.in_([part["asset_id"] for part in kept.values()]),
                    FileAsset.session_id == ctx.session_id, FileAsset.mime.startswith("video/")))}
                if missing := [number for number, part in kept.items() if part["asset_id"] not in ready]:
                    raise _error(f"第 {missing[0]} 段的成片已不可用，请整条重新生成。")
            except LightError as exc:
                _result(data, operation, {"status": "failed", "error": str(exc), "failure_code": exc.code,
                                          **_sample_assets(operation)})
                _finish(data, operation["request_id"])
                _save(row, data)
                return
            recovered = kept
        elif prior.get("identity") == identity:
            completed = {part["asset_id"]: part for part in prior["parts"]
                         if part["status"] == "completed" and part.get("asset_id")
                         and fingerprints.get(part["segment"]) == part.get("fingerprint")}
            if completed:
                ready = await db.scalars(owned_ready_query(ctx.user_id, ctx.workspace_id).where(
                    FileAsset.id.in_(completed), FileAsset.session_id == ctx.session_id, FileAsset.mime.startswith("video/"),
                ))
                recovered = {completed[asset.id]["segment"]: completed[asset.id] for asset in ready}
        parts = [recovered.get(number, {"segment": number, "status": "submitting", "fingerprint": fingerprints[number]})
                 for number in numbers]

    async def advance(part):
        if part["status"] in TERMINAL:
            return part
        number = part["segment"]
        key = _part_key(operation, number)
        may_send = part["status"] == "submitting" and (first_dispatch or part.get("dispatch_deferred") is True)
        try:
            known = part if part.get("job_id") else await media.existing(ctx, key)
            if known and known.get("job_id"):
                if known["status"] in TERMINAL:
                    result = known
                else:
                    result = await (media.cancel(ctx, known["job_id"]) if cancel else media.status(ctx, known["job_id"]))
            elif cancel and part["status"] != "outcome_unknown":
                result = {"status": "cancelled"}
            elif may_send and not cancel:
                if motion_admissions.paused():
                    return {**part, "dispatch_deferred": True}
                result = await media.start_sample(ctx, *_video_sample_args(data, plan, operation, number, spec=spec),
                                                  **_sample_kwargs(data, plan, operation, number))
            elif _seconds_since(operation.get("reserved_at")) < GENERATION_RESERVATION_GRACE_SECONDS:
                return part
            else:
                result = {"status": "outcome_unknown", "failure_code": "MOTION_WORKSHOP_UNKNOWN_OUTCOME",
                          "error": "暂未确认服务商是否受理，请先检查原作业。"}
        except LightError as exc:
            if not (dispatch or may_send):
                raise
            # The tool reserves a job before any provider call. If it wrote a
            # receipt, preserve it and let normal status recovery check it.
            result = await media.existing(ctx, key)
            if not result:
                if exc.code == motion_admissions.CODE and may_send and not cancel:
                    return {**part, "dispatch_deferred": True}
                result = {"status": "outcome_unknown" if exc.code == "MOTION_WORKSHOP_UNKNOWN_OUTCOME" else "failed",
                          "error": str(exc), "failure_code": exc.code}
        saved = {**part, **{key: result[key] for key in ("status", "job_id", "asset_id", "error", "failure_code")
                           if key in result}}
        saved.pop("dispatch_deferred", None)
        if saved["status"] == "completed" and not saved.get("asset_id"):
            saved.update(status="failed", error="该片段没有可用的成片素材。")
        return saved

    parts = await asyncio.gather(*(advance(part) for part in parts))
    status = _sample_part_status(parts)
    result = {"status": status, "parts": [_part_view(part) for part in parts], **_sample_assets(operation)}
    histories = dict(data.get("sample_segment_attempts", {}))
    if status == "completed":
        attempts = dict(operation.get("soundtrack_processing") or {})
        if not attempts and prior.get("identity") == identity and prior.get("parts") == parts:
            attempts = dict(prior.get("soundtrack_processing") or {})
            attempts.pop("delivery_failures", None)
        if cancel and attempts:
            attempts.pop("lease", None)
            attempts.pop("lease_until", None)
            histories[sample_id] = {"identity": identity, "parts": parts, "soundtrack_processing": attempts}
            data["sample_segment_attempts"] = histories
            _result(data, operation, {**result, "status": "cancelled"})
            _finish(data, operation["request_id"])
            _save(row, data)
            return
        if not motion_soundtrack.retry_due(attempts):
            return

        lease = None
        if data.get("use_original_soundtrack"):
            now = datetime.now(timezone.utc)
            lease = uuid4().hex
            attempts.update(lease=lease, lease_until=(now + motion_soundtrack.MIX_LEASE).isoformat())
            operation = {**operation, "parts": parts, "soundtrack_processing": attempts}
            _result(data, operation, {**result, "status": "in_progress"})
            _save(row, data)
            await db.commit()

        def matches(current):
            return (current.get("key") == operation["key"]
                    and (current.get("soundtrack_processing") or {}).get("lease") == lease)

        async def assert_current():
            async with get_db_session() as current_db:
                current = await _owned(current_db, ctx.user_id, ctx.workspace_id, row.id)
                if not matches(current.data.get("active") or {}):
                    raise _error("当前样片操作已变化，请刷新。")

        async def record_failure(error):
            return motion_soundtrack.schedule_mix_retry(attempts, error, datetime.now(timezone.utc))

        try:
            track = {}
            if data.get("use_original_soundtrack"):
                source = await media._asset(ctx, data["source_asset_id"], "video")
                track = {"soundtrack": motion_soundtrack.Soundtrack(source.oss_key, segment_starts(data)[0]),
                         "on_soundtrack_failure": record_failure, "soundtrack_fallback": attempts.get("use_native", False),
                         "assert_current": assert_current}
            asset = await motion_assembly.assemble(ctx, [part["asset_id"] for part in parts],
                                                   identity=operation["key"], duration=data["duration_sec"],
                                                   durations=segment_seconds(data),
                                                   ratio=data["aspect_ratio"], private=True, **track)
        except LightError as exc:
            if exc.code == "MOTION_ASSEMBLY_SOUNDTRACK":
                result.update(status="in_progress", error=str(exc))
            elif lease and exc.code.startswith("MOTION_ASSEMBLY_") and exc.status in {503, 504}:
                failures = attempts.get("delivery_failures", 0) + 1
                attempts["delivery_failures"] = failures
                delays = motion_soundtrack.MIX_RETRY_DELAYS
                if failures <= len(delays):
                    attempts["next_retry_at"] = (datetime.now(timezone.utc)
                                                 + timedelta(seconds=delays[failures - 1])).isoformat()
                    result.update(status="in_progress", error="暂时无法完成样片，系统会使用原片段重试。")
                else:
                    attempts.pop("next_retry_at", None)
                    result.update(status="failed", error=str(exc), failure_code=exc.code)
            else:
                result.update(status="failed", error=str(exc), failure_code=exc.code)
                if attempts:
                    operation = {**operation, "soundtrack_processing": attempts}
        else:
            result["asset_id"] = asset.id
            if (getattr(asset, "meta", None) or {}).get("soundtrack_fallback"):
                result["soundtrack_fallback"] = True
        if lease:
            await begin_session_write(db)
            await db.refresh(row, with_for_update=True)
            if row.deleted_at or not matches(row.data.get("active") or {}):
                return
            data = dict(row.data)
            attempts.pop("lease", None)
            attempts.pop("lease_until", None)
    if result["status"] in TERMINAL:
        if result["status"] == "completed":
            histories.pop(sample_id, None)
            if result.get("asset_id"):
                data["sample_segment_results"] = {**data.get("sample_segment_results", {}),
                                                  sample_id: {"identity": identity, "parts": parts}}
        else:
            histories[sample_id] = {"identity": identity, "parts": parts,
                                    **({"soundtrack_processing": operation["soundtrack_processing"]}
                                       if "soundtrack_processing" in operation else {})}
            bad = next((part for part in parts if part["status"] == "failed"), None)
            if bad:
                result.update(error=f"第 {bad['segment']} 段生成失败：{bad.get('error') or '本次生成未完成。'}",
                              failure_code=bad.get("failure_code"))
        data["sample_segment_attempts"] = histories
        _result(data, operation, result)
        _finish(data, operation["request_id"])
    else:
        _result(data, {**operation, "parts": parts}, result)
    _save(row, data)


def _soundtrack_operation(data: dict, now: datetime) -> dict | None:
    from light.motion_soundtrack import retry_due

    active = data.get("active") or {}
    parts = active.get("parts") or []
    if (not data.get("use_original_soundtrack") or active.get("action") != "start_sample"
            or active.get("status") != "in_progress" or not active.get("key")
            or not 2 <= len(parts) <= MAX_SEGMENTS or len(parts) != segment_count(data)
            or any(part.get("status") != "completed" or not part.get("asset_id") for part in parts)
            or not retry_due(active.get("soundtrack_processing") or {}, now)):
        return None
    return active


async def _recover_soundtrack_sample(candidate, key: str) -> None:
    from session.internal_parts import begin_session_write

    try:
        async with get_db_session() as db:
            await begin_session_write(db)
            row = await _owned(db, candidate.owner_id, candidate.workspace_id, candidate.id, lock=True)
            operation = _soundtrack_operation(row.data, datetime.now(timezone.utc))
            if operation and operation["key"] == key and await _edition_status(db, row) == "draft":
                # The scan can reach assembly only through already completed parts.
                await _run(db, row, operation, dispatch=False, cancel=False)
    except Exception as exc:
        log.warning("Workshop soundtrack recovery failed draft=%s error=%s", candidate.id, type(exc).__name__)


async def sweep_soundtrack_samples() -> int:
    """Schedule due assembly without keeping the public video recovery scan waiting."""
    global _soundtrack_scan_after

    if len(_soundtrack_workers) >= _SOUNDTRACK_WORKER_LIMIT:
        return 0
    now = datetime.now(timezone.utc)
    data = type_coerce(MotionWorkshop.data, JSON)
    active = data["active"]
    processing = active["soundtrack_processing"]
    due = [processing[name].as_string() for name in ("next_retry_at", "lease_until")]
    conditions = [
        MotionWorkshop.deleted_at.is_(None), data["use_original_soundtrack"].as_boolean().is_(True),
        active["action"].as_string() == "start_sample", active["status"].as_string() == "in_progress",
        active["parts"][0]["status"].as_string() == "completed", active["parts"][1]["status"].as_string() == "completed",
        *(or_(field.is_(None), field <= now.isoformat()) for field in due),
    ]
    if _soundtrack_scan_after is not None:
        stamp, draft_id = _soundtrack_scan_after
        conditions.append(or_(MotionWorkshop.updated_at > stamp,
                              and_(MotionWorkshop.updated_at == stamp, MotionWorkshop.id > draft_id)))
    async with get_db_session() as db:
        worker_limit = 1 if db.get_bind().dialect.name == "sqlite" else _SOUNDTRACK_WORKER_LIMIT
        if len(_soundtrack_workers) >= worker_limit:
            return 0
        candidates = (await db.scalars(select(MotionWorkshop).where(*conditions)
                                      .order_by(MotionWorkshop.updated_at, MotionWorkshop.id)
                                      .limit(_SOUNDTRACK_SCAN_LIMIT))).all()
    scheduled = 0
    for candidate in candidates:
        if len(_soundtrack_workers) >= worker_limit:
            break
        _soundtrack_scan_after = (candidate.updated_at, candidate.id)
        if candidate.id in _soundtrack_workers:
            continue
        try:
            operation = _soundtrack_operation(candidate.data, now)
        except (AttributeError, TypeError, ValueError) as exc:
            log.warning("Invalid workshop soundtrack state draft=%s error=%s", candidate.id, type(exc).__name__)
            continue
        if not operation:
            continue
        task = asyncio.create_task(_recover_soundtrack_sample(candidate, operation["key"]))
        _soundtrack_workers[candidate.id] = task
        task.add_done_callback(lambda _task, draft_id=candidate.id: _soundtrack_workers.pop(draft_id, None))
        scheduled += 1
    else:
        if len(candidates) < _SOUNDTRACK_SCAN_LIMIT:
            _soundtrack_scan_after = None
    return scheduled


async def _abandon_sample_segments(db, ctx, data, operation, resolution, request_id):
    from light import motion_workshop_media as media

    parts = operation["parts"]
    for part in parts:
        if part["status"] == "outcome_unknown":
            await media.abandon_unknown(db, ctx, {**part, "key": _part_key(operation, part["segment"])}, resolution)
    parts = [{**part, "status": "cancelled"} if part["status"] == "outcome_unknown" else part for part in parts]
    sample_id = operation["sample_id"]
    assets = _sample_assets(operation)
    data["sample_segment_attempts"] = {**data.get("sample_segment_attempts", {}), sample_id: {
        "identity": {"content": operation["image_context"], "images": assets["images"]}, "parts": parts,
    }}
    _result(data, operation, {"status": "cancelled", "parts": [_part_view(part) for part in parts],
                              "error": "已确认服务商未受理，草稿已解锁。", **assets})
    data["last_unknown_resolution"] = {**resolution, "request_id": operation["request_id"]}
    _finish(data, request_id)


async def _run(db, row, operation, *, dispatch=False, cancel=False) -> None:
    from light import motion_workshop_media as media

    data = dict(row.data)
    ctx = await _ctx(db, row)
    name, sample_id, key = operation["action"], operation.get("sample_id"), operation["key"]
    if name == "start_sample" and segment_count(data) > 1:
        return await _run_sample_segments(db, row, ctx, data, operation, dispatch=dispatch, cancel=cancel)
    if name in GENERATION:
        known = {"job_id": operation["job_id"]} if operation.get("job_id") else await media.existing(ctx, key)
        if known:
            result = await (media.cancel(ctx, known["job_id"]) if cancel else media.status(ctx, known["job_id"]))
        elif cancel and operation.get("status") == "outcome_unknown":
            return
        elif cancel:
            result = {"status": "cancelled"}
        elif motion_admissions.paused():
            if dispatch:
                # This owner has the dispatch claim and has made no POST.
                # A later refresh may resume this key after the pause.
                _save(row, {**data, "active": {**operation, "dispatch_deferred": True}})
            return
        elif not dispatch and not operation.get("dispatch_deferred"):
            if operation.get("status") == "outcome_unknown":
                return
            reserved_at = operation.get("reserved_at")
            if reserved_at and (datetime.now(timezone.utc) - datetime.fromisoformat(reserved_at)).total_seconds() < GENERATION_RESERVATION_GRACE_SECONDS:
                # Reservation and original dispatch use separate transactions.
                # Leave a fresh reservation intact if another tab polls first.
                return
            # A refresh can recover a persisted job but may not send a paid
            # request if the original operation was interrupted before its receipt.
            result = {"status": "outcome_unknown", "failure_code": "MOTION_WORKSHOP_UNKNOWN_OUTCOME",
                      "error": "暂未确认服务商是否受理，请先检查原作业。"}
        elif name == "start_whitebox":
            number = operation.get("segment", 1)
            if segment_count(data) > 1:
                await media.validate_source_segments(ctx, data["source_asset_id"], segment_starts(data),
                                                     segment_seconds(data), data["aspect_ratio"])
            result = await media.start_whitebox(ctx, data["source_asset_id"], data["whitebox_prompt"],
                                                _active_duration(data, number), data["aspect_ratio"], key,
                                                start_sec=segment_starts(data)[number - 1],
                                                retain_source_audio=data.get("retain_source_audio", False),
                                                model=_whitebox_model(data))
        else:
            plan = _plan(data, sample_id)
            track = {}
            if data.get("use_original_soundtrack"):
                track["soundtrack"] = {"asset_id": data["source_asset_id"], "start_sec": data["start_sec"]}
            result = await media.start_sample(ctx, *_video_sample_args(data, plan, operation),
                                              **_sample_kwargs(data, plan, operation), **track)
        operation = {key: value for key, value in operation.items() if key != "dispatch_deferred"}
        if name == "start_sample" and "image_tasks" in operation:
            result = {**result, **_sample_assets(operation)}
        if name == "start_whitebox" and result.get("status") == "completed" and result.get("asset_id"):
            retain_source_audio = media.whitebox_has_audio(_whitebox_model(data),
                                                           data.get("retain_source_audio", False))
            facts = await media.inspect_whitebox(ctx, result["asset_id"], _active_duration(data, operation.get("segment", 1)),
                                                 data["aspect_ratio"],
                                                 retain_source_audio=retain_source_audio)
            result = {**result, "facts": facts, "retain_source_audio": retain_source_audio}
        _result(data, operation, result)
        if result["status"] in TERMINAL:
            _finish(data, operation["request_id"])
    elif name == "draft_rules":
        if not cancel:
            if motion_admissions.paused():
                return
            suggested = await media.draft_rules(ctx, data["source_asset_id"], data["whitebox"]["asset_id"],
                                               duration_sec=data["duration_sec"], source_start_sec=data["start_sec"])
            if suggested.get("status") in {"queued", "in_progress"}:
                return
            current = data.get("rules") or {}
            suggested = {**suggested, **{key: current[key] for key in AUTHORED_RULE_FIELDS if key in current}}
            if data.get("use_original_soundtrack"):
                suggested["speech"] = []
            rules = _parse(Rules, suggested).model_dump(mode="json")
            _replace_rules(data, rules)
            data["suggested_speech"] = rules["speech"]
        _finish(data, operation["request_id"])
    elif name == "transcribe_sample":
        record = data["samples"][sample_id]
        if not cancel and not data.get("use_original_soundtrack"):
            if motion_admissions.paused():
                return
            transcript = await media.transcribe(ctx, record["asset_id"])
            if transcript.get("status") in {"queued", "submitting", "in_progress"}:
                return
            plan = _plan(data, sample_id)
            expected = plan.expected_dialogue()
            text = transcript.get("text") or ""
            record = {key: value for key, value in record.items()
                      if key not in {"dialogue_override", "transcription_error"}}
            data["samples"] = {**data["samples"], sample_id: {
                **record, "transcript": text, "dialogue_matches": transcript.get("status") == "completed"
                and (not text.strip() if plan.is_silent() else _words(expected) == _words(text)), "approved": False,
                **({"transcription_error": "样片转写未完成。"} if transcript.get("status") != "completed" else {}),
            }}
        _finish(data, operation["request_id"])
    _save(row, data)


def _measured_ok(record) -> bool:
    """Duration, ratio and tracks are measured from the file and cannot be waived."""
    facts = record.get("facts") or {}
    return bool(facts.get("duration_matches") and facts.get("ratio_matches")
                and facts.get("has_audio") is record.get("retain_source_audio", False)
                and facts.get("has_subtitles") is False)


def _text_override(record) -> bool:
    override = record.get("text_override") or {}
    return bool(override.get("reason") and override.get("operator_id") and override.get("created_at"))


def _physical_ok(record) -> bool:
    """The frame text check is a model's reading, so an author may waive it with a recorded reason."""
    facts = record.get("facts") or {}
    return _measured_ok(record) and (facts.get("has_text") is not True or _text_override(record))


def _prepare(row, data, body):
    name, sample_id = body.action, body.sample_id
    if name == "start_whitebox":
        if not data.get("source_asset_id") or not data.get("whitebox_prompt"):
            raise _error("先选择原片并填写转白模提示词。")
        if data.get("whitebox_fallbacks"):
            raise _error("请先确认或拒绝新白模，再生成另一个片段。")
    elif name == "draft_rules":
        if not whiteboxes_approved(data):
            raise _error("请先检查并确认每段白模。")
        if segment_count(data) > 1:
            raise _error("多段模板请为每段手动填写规则。", 422)
    elif name == "start_sample":
        if not whiteboxes_approved(data) or not data.get("rules"):
            raise _error("先确认每段白模并保存改编规则。")
        _plan(data, sample_id)
    elif name == "transcribe_sample":
        _plan(data, sample_id)
        if not data.get("samples", {}).get(sample_id, {}).get("asset_id"):
            raise _error("样片生成完成后才能转写。")
    number = then = None
    if name == "start_whitebox":
        # A multi-segment template without a segment named makes every segment, one after another.
        number = 1 if body.segment is None and segment_count(data) > 1 else _segment_number(data, body.segment)
        if body.segment is None and segment_count(data) > 1:
            then = list(range(2, segment_count(data) + 1))
    only = None
    if body.images_only and (name != "start_sample" or body.segment is not None):
        raise _error("只有整条样片可以先单独生成配图。", 422)
    if body.image_role and not body.images_only:
        raise _error("单独生成某张配图时只生成配图。", 422)
    if name == "start_sample" and body.segment is not None:
        if segment_count(data) == 1:
            raise _error("单段模板请整条重新生成。", 422)
        only = _segment_number(data, body.segment)
        _kept_parts(data, _plan(data, sample_id), sample_id, only)
    return {"action": name, "request_id": body.request_id, "sample_id": sample_id,
            **({"segment": number} if number is not None and segment_count(data) > 1 else {}),
            **({"then": then} if then else {}),
            **({"only_segment": only} if only else {}),
            **({"images_only": True} if body.images_only else {}),
            **({"image_role": body.image_role} if body.image_role else {}),
            "key": f"motion-workshop:{row.id}:{row.revision}:{body.request_id}",
            **({"reserved_at": datetime.now(timezone.utc).isoformat()} if name in GENERATION else {})}


def _request_seen(data, request_id):
    return (request_id in {data.get("last_request"), (data.get("active") or {}).get("request_id")}
            or request_id in data.get("sample_image_attempts", {}))


async def action(user_id, workspace_id, draft_id, body: DraftAction) -> dict:
    if body.action not in DRAIN_ACTIONS and motion_admissions.paused():
        async with get_db_session() as db:
            row = await _owned(db, user_id, workspace_id, draft_id)
            if _request_seen(row.data, body.request_id):
                return await _show(db, row)
        motion_admissions.require_open()
    voice_archive, soundtrack_check = None, None
    if body.action == "submit":
        from light.motion_workshop_publish import prepare_soundtrack_check, prepare_voice_archive

        voice_archive = await prepare_voice_archive(user_id, workspace_id, draft_id, body)
        soundtrack_check = await prepare_soundtrack_check(user_id, workspace_id, draft_id, body)
    # Reserve an operation before contacting a provider. A crash between its
    # receipt and the draft write can resume the same persisted idempotency key.
    async with get_db_session() as db:
        row = await _owned(db, user_id, workspace_id, draft_id, lock=True)
        data = dict(row.data)
        current = _legacy_image_operation(data.get("active") or {})
        if _request_seen(data, body.request_id):
            return await _show(db, row)
        if current:
            data["active"] = current
        _check_revision(row, body.revision)
        name = body.action
        if name not in DRAIN_ACTIONS:
            motion_admissions.require_open()
        if name == "refresh" and current.get("status") == "preparing_images" and motion_admissions.paused():
            return await _show(db, row)
        status = await _edition_status(db, row)
        if name in {"reopen", "withdraw"}:
            if name == "withdraw":
                from light.motion_workshop_publish import withdraw_pending

                if status != "pending":
                    raise _error("只有待审核版本可以撤回审核。")
                await withdraw_pending(db, row)
            elif status not in {"listed", "rejected", "withdrawn"}:
                raise _error("上架、驳回或下架后可新建修订草稿。")
            data["reopened"] = True
            _finish(data, body.request_id)
        elif status != "draft":
            raise _error("当前版本已经提交审核。")
        elif name in {"cancel", "abandon_unknown"} and current.get("status") == "preparing_images":
            reason = None
            message = "已取消样片图片准备。"
            if name == "abandon_unknown":
                if not _can_abandon_images(current):
                    raise LightError("MOTION_WORKSHOP_RESOLUTION_UNAVAILABLE", "请等待样片图片准备完成，或取消本次生成。", 409)
                if not body.resolution_reason:
                    raise LightError("MOTION_WORKSHOP_IMAGE_RESOLUTION_REQUIRED", "请填写放弃等待样片图片的理由。", 422)
                reason = {"reason": body.resolution_reason, "operator_id": user_id,
                          "created_at": datetime.now(timezone.utc).isoformat()}
                message = "已放弃等待样片图片，草稿已解锁。"
            _close_images(data, current, body.request_id, "cancelled", message, reason=reason)
            current = {}
        elif name in {"refresh", "cancel"}:
            if not current:
                return await _show(db, row)
        elif name == "abandon_unknown":
            from light import motion_workshop_media as media

            if current.get("action") not in GENERATION or current.get("status") != "outcome_unknown":
                raise LightError("MOTION_WORKSHOP_RESOLUTION_UNAVAILABLE", "当前没有可放弃的受理不明作业。", 409)
            if not body.resolution_reason:
                raise LightError("MOTION_WORKSHOP_RESOLUTION_REQUIRED", "请写明如何确认服务商未受理原作业。", 422)
            resolution = {"reason": body.resolution_reason, "operator_id": user_id,
                          "created_at": datetime.now(timezone.utc).isoformat()}
            ctx = await _ctx(db, row)
            if current.get("parts"):
                await _abandon_sample_segments(db, ctx, data, current, resolution, body.request_id)
            else:
                await media.abandon_unknown(db, ctx, current, resolution)
                _result(data, current, {"job_id": current.get("job_id"), "status": "cancelled",
                                        "error": "已确认服务商未受理，草稿已解锁。"})
                data["last_unknown_resolution"] = {**resolution, "request_id": current["request_id"]}
                _finish(data, body.request_id)
            current = {}
        elif current:
            raise _error("请先完成或取消当前步骤。")
        elif name == "review_whitebox":
            number = _segment_number(data, body.segment)
            record = _whitebox(data, number)
            if not record.get("asset_id") or body.approved is None:
                raise _error("请先等待白模并确认人工检查结果。")
            facts = record.get("facts") or {}
            record = {key: value for key, value in record.items() if key != "text_override"}
            if body.approved and not _measured_ok(record):
                raise _error("白模的时长、画幅、音轨或字幕轨与设置不符，请重做。")
            if body.approved and facts.get("has_text") is True:
                if not (body.override_reason or "").strip():
                    raise LightError("MOTION_WORKSHOP_TEXT_OVERRIDE_REQUIRED", "请填写画面文字人工放行理由。", 409)
                record["text_override"] = {"reason": body.override_reason.strip(), "operator_id": user_id,
                                           "created_at": datetime.now(timezone.utc).isoformat()}
            if segment_count(data) == 1:
                previous = data.pop("whitebox_fallback", None)
            else:
                fallbacks = dict(data.get("whitebox_fallbacks", {}))
                previous = fallbacks.pop(str(number), None)
                data["whitebox_fallbacks"] = fallbacks
            _set_whitebox(data, number, {**record, "approved": body.approved})
            if not body.approved:
                if previous:
                    _set_whitebox(data, number, previous["whitebox"])
                    data.update({key: value for key, value in previous.items() if key != "whitebox"},
                                step_error="已恢复此前确认的白模、规则和样片。")
                else:
                    data.update(rules=None, samples={})
                    data.pop("sample_fallbacks", None)
            _finish(data, body.request_id)
        elif name == "review_sample":
            record = data.get("samples", {}).get(body.sample_id) or {}
            if not record.get("asset_id") or body.approved is None:
                raise _error("请先等待样片并确认人工检查结果。")
            plan = _plan(data, body.sample_id)
            original_soundtrack = bool(data.get("use_original_soundtrack"))
            if body.approved and not dialogue_passed(plan, record, original_soundtrack=original_soundtrack):
                if original_soundtrack:
                    from light.motion_soundtrack import SOURCE_ERROR

                    raise LightError("MOTION_WORKSHOP_SOUNDTRACK_SOURCE", SOURCE_ERROR, 422)
                if not _completed_transcript(record):
                    raise LightError("MOTION_WORKSHOP_DIALOGUE_NOT_READY", "请先完成样片转写。", 409)
                if not body.override_reason:
                    raise LightError("MOTION_WORKSHOP_DIALOGUE_OVERRIDE_REQUIRED", "请填写对白人工放行理由。", 409)
                record = {**record, "dialogue_override": {"reason": body.override_reason, "operator_id": user_id,
                                                         "created_at": datetime.now(timezone.utc).isoformat()}}
            if not body.approved:
                record = {key: value for key, value in record.items() if key != "dialogue_override"}
            fallbacks = dict(data.get("sample_fallbacks", {}))
            previous = fallbacks.pop(body.sample_id, None)
            data["sample_fallbacks"] = fallbacks
            if not body.approved and previous:
                data["samples"] = {**data["samples"], body.sample_id: previous}
                data["step_error"] = "已恢复这条样片此前确认的版本。"
            else:
                data["samples"] = {**data["samples"], body.sample_id: {**record, "approved": body.approved}}
            _finish(data, body.request_id)
        elif name == "submit":
            from light.motion_workshop_publish import submit

            row.edition_id = await submit(db, row, data, voice_archive=voice_archive, soundtrack_check=soundtrack_check)
            data.pop("reopened", None)
            _finish(data, body.request_id)
        else:
            data.pop("step_error", None)
            data.pop("step_image_error", None)
            current = _prepare(row, data, body)
            if name == "start_sample":
                current = await _prepare_sample_images(db, row, data, current)
            data["active"] = current
        _save(row, data)
        # Return the durable image stage immediately. The same automatic
        # refresh path drives generation on first load and after reload.
        if not current or body.action == "start_sample":
            return await _show(db, row)

    dispatch = body.action in GENERATION
    if current.get("status") == "preparing_images":
        current = await _advance_sample_images(user_id, workspace_id, draft_id, current["key"])
        if not current:
            return await get(user_id, workspace_id, draft_id)
        dispatch = True

    async with get_db_session() as db:
        if current["action"] == "start_sample":
            from session.internal_parts import begin_session_write

            await begin_session_write(db)
        row = await _owned(db, user_id, workspace_id, draft_id, lock=True)
        while current and row.data.get("active") == current:
            try:
                await _run(db, row, current, dispatch=dispatch, cancel=body.action == "cancel")
            except LightError as exc:
                data = dict(row.data)
                if current["action"] in GENERATION and exc.code == motion_admissions.CODE:
                    # Media preparation finished during the pause. Its final
                    # gate refused the provider call, so the same key can wait.
                    _save(row, {**data, "active": {**current, "dispatch_deferred": True}})
                elif exc.code == "MOTION_WORKSHOP_UNKNOWN_OUTCOME":
                    _result(data, current, {"status": "outcome_unknown", "error": str(exc)})
                    _save(row, data)
                elif (current["action"] in {"start_whitebox", "start_sample"} and not current.get("job_id")
                      and current.get("status") != "outcome_unknown"
                      and not (current["action"] == "start_sample" and segment_count(data) > 1)):
                    _result(data, current, {"status": "failed", "error": str(exc)})
                    _finish(data, current["request_id"])
                    _save(row, data)
                else:
                    raise
            current = None if body.action == "cancel" else _chain_whitebox(row, current)
            dispatch = True
        return await _show(db, row)


def _chain_whitebox(row, operation) -> dict | None:
    """After one segment's whitebox is made, start the next one the author asked for in the same click."""
    data = dict(row.data)
    if (operation["action"] != "start_whitebox" or not operation.get("then") or data.get("active")
            or data.get("step_error") or _whitebox(data, operation["segment"]).get("status") != "completed"):
        return None
    number, rest = operation["then"][0], operation["then"][1:]
    request_id = f"{operation['request_id'][:56]}-seg{number}"
    following = {"action": "start_whitebox", "request_id": request_id, "sample_id": None, "segment": number,
                 **({"then": rest} if rest else {}),
                 "key": f"motion-workshop:{row.id}:{row.revision}:{request_id}",
                 "reserved_at": datetime.now(timezone.utc).isoformat()}
    _save(row, {**data, "active": following})
    return following
