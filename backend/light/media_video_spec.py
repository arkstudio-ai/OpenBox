"""Portable filming and edit requirements for a creator's video template."""
from __future__ import annotations

import asyncio
import json
import math
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select

from core.oss import get_oss
from db.models.video_job import VideoJob
from light import media_source_cuts
from light.mode import LightError
from video.timeline import Timeline


class VideoSpec(BaseModel):
    """Fields shown to the author for confirmation. Times are on the final edit."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    mode: Literal["remake", "replace", "motion"] = Field(default="remake", description=(
        "Remake with the next user's materials, even when only the product or words change. "
        "Propose replace only for editing the actual original footage. Motion is reserved for platform references."
    ))
    duration_sec: float | None = Field(default=None, gt=0)
    aspect_ratio: str | None = Field(default=None, pattern=r"^[1-9]\d{0,3}:[1-9]\d{0,3}$")
    # Each pair is the in/out time on the final timeline, including transition overlaps.
    shot_spans: list[tuple[float, float]] = Field(default_factory=list, max_length=512)
    section_ends: list[int] | None = Field(default=None, min_length=1, max_length=512, description=(
        "Optional last one-based shot of each narrative section, including the final shot."
    ))
    replaceable: str = Field(default="", max_length=1200)
    requires_original_audio: bool = False

    replacement_shots: list[int] | None = Field(default=None, max_length=512)

    @field_validator("replaceable")
    @classmethod
    def portable_fields(cls, value):
        from light.video_templates import _portable

        return _portable(value)

    @model_validator(mode="after")
    def check_spans(self):
        if self.section_ends and (self.section_ends != sorted(set(self.section_ends))
                                  or self.section_ends[0] < 1 or self.section_ends[-1] != len(self.shot_spans)):
            raise ValueError("section ends must be increasing shot numbers covering the edit")
        if self.requires_original_audio and self.mode != "replace":
            raise ValueError("requires_original_audio applies to footage replacement")
        if self.replacement_shots is not None and (
            self.mode != "replace" or not self.shot_spans or
            any(index < 1 or index > len(self.shot_spans) for index in self.replacement_shots)
        ):
            raise ValueError("replacement_shots must refer to confirmed, one-based shot numbers in replace mode")
        if not self.shot_spans:
            return self
        previous_start, previous_end = -1.0, 0.0
        for start, end in self.shot_spans:
            if not (0 <= start < end and previous_start < start <= previous_end + 0.05 and end > previous_end):
                raise ValueError("shot spans must cover the final edit in chronological order")
            previous_start, previous_end = start, end
        if self.duration_sec is not None and abs(previous_end - self.duration_sec) > 0.15:
            raise ValueError("the last shot must end at the confirmed duration")
        self.duration_sec = self.duration_sec or previous_end
        return self


def ratio(width, height):
    if not all(isinstance(value, int) and 0 < value < 10000 for value in (width, height)):
        return None
    divisor = math.gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def _legacy_fields(recipe):
    # Read explicit delivery specifications only. A shot length in prose is not a total.
    seconds = re.search(r"(?:只交付|复用时交付|完整视频|原样复刻为|做成约|默认交付约|成片(?:总?时长)?[：:为]|总时长|交付规格[：:])\s*[*：:约为 ]*(\d+(?:\.\d+)?)\s*(?:秒|seconds?\b)", recipe, re.I)
    aspect = re.search(r"(?<!\d)(\d{1,3})\s*[:：∶]\s*(\d{1,3})\s*(?:横屏|竖屏|画幅)", recipe)
    if not aspect:
        aspect = re.search(r"(?:横屏|竖屏|画幅)\s*[（(:：]?\s*(\d{1,3})\s*[:：∶]\s*(\d{1,3})", recipe)
    # A numbered editorial shot list can survive even when the old output was flattened.
    rows = re.findall(r"第\s*(\d+)\s*镜\s*[｜:：]?\s*(\d+(?:\.\d+)?)\s*[–—~至-]\s*(\d+(?:\.\d+)?)\s*秒", recipe)
    spans = []
    duration = float(seconds[1]) if seconds and float(seconds[1]) > 0 else None
    if duration and rows and [int(n) for n, _, _ in rows] == list(range(1, len(rows) + 1)):
        candidate = [(float(a), float(b)) for _, a, b in rows]
        if (candidate[0][0] == 0 and abs(candidate[-1][1] - duration) <= 0.05
                and all(b > a and (i == 0 or abs(a - candidate[i - 1][1]) < 0.01)
                        for i, (a, b) in enumerate(candidate))):
            spans = candidate
    # Legacy recipes describe how the example was made. Only a structured choice
    # can require the next user to supply and edit that original file.
    return VideoSpec(duration_sec=duration, shot_spans=spans,
                     aspect_ratio=ratio(int(aspect[1]), int(aspect[2])) if aspect else None)


def as_remake(spec):
    return {**spec, "mode": "remake", "replacement_shots": None, "requires_original_audio": False}


async def probe(asset):
    url = get_oss().presign_get(asset.oss_key, 300, internal=True)
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-rw_timeout", "12000000", "-select_streams", "v:0",
        "-show_entries", "format=duration:stream=width,height:stream_side_data=rotation",
        "-of", "json", url, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), 25)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"Timeout reading source asset {asset.id}") from None
    if proc.returncode:
        raise RuntimeError(f"Cannot read source asset {asset.id}")
    info = json.loads(output)
    video = info["streams"][0]
    width, height = video["width"], video["height"]
    if any(abs(item.get("rotation", 0)) % 180 == 90 for item in video.get("side_data_list", [])):
        width, height = height, width
    duration = float(info["format"]["duration"])
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Source file has no measurable duration")
    return {"duration_sec": duration, "width": width, "height": height}


def retime(spec, seconds):
    if spec.get("mode") == "motion" or not seconds or seconds == spec.get("duration_sec"):
        return spec
    spans = spec.get("shot_spans") or []
    end = spans[-1][1] if spans else None
    return {**spec, "duration_sec": seconds, "shot_spans": [
        [round(start * seconds / end, 4), round(stop * seconds / end, 4)] for start, stop in spans
    ]}


async def resolve(db, asset, recipe, confirmed: VideoSpec | None, *, require_source=False):
    declared = confirmed or _legacy_fields(recipe)
    meta = asset.meta or {}
    job = await db.scalar(select(VideoJob).where(
        VideoJob.output_asset_id == asset.id, VideoJob.user_id == asset.user_id,
        VideoJob.session_id == asset.session_id, VideoJob.kind.in_(("compose", "render")), VideoJob.status == "completed",
    ).order_by(VideoJob.completed_at.desc(), VideoJob.id.desc()).limit(1))
    request = (job.request_data or {}) if job else {}
    raw = request.get("timeline")
    timeline = None
    if isinstance(raw, dict):
        try:
            timeline = Timeline.model_validate(raw)
        except ValueError:
            pass  # Older or externally produced timelines may have only measured media facts.
    observed = next((v for v in (meta.get("duration_sec"), (job.result_data or {}).get("duration_sec") if job else None,
                                 timeline.duration_sec if timeline else None)
                     if isinstance(v, (int, float)) and math.isfinite(v) and v > 0), None)
    measured_ratio = ratio(meta.get("width"), meta.get("height"))
    if not measured_ratio and timeline and raw.get("canvas"):
        measured_ratio = ratio(timeline.canvas.width, timeline.canvas.height)
    if not observed and require_source:
        try:
            measured = await probe(asset)
        except (OSError, RuntimeError, ValueError, KeyError, IndexError) as exc:
            raise LightError("MEDIA_TEMPLATE_SOURCE_DURATION", "暂时无法读取所选成片的时长，请重试保存。", 409) from exc
        observed = measured["duration_sec"]
        measured_ratio = measured_ratio or ratio(measured["width"], measured["height"])
    duration = observed or declared.duration_sec
    aspect = measured_ratio or declared.aspect_ratio
    if aspect:
        aspect = ratio(*map(int, aspect.split(":")))
    proposed = [list(span) for span in declared.shot_spans]
    spans = proposed
    matching_edit = timeline and timeline.duration_sec and duration and abs(timeline.duration_sec - duration) <= 0.15
    source_edit = matching_edit and len(timeline.shots) > 1
    if source_edit:
        spans = [list(span) for span in timeline.shot_spans()]
    elif proposed and duration and abs(proposed[-1][1] - duration) > 0.15:
        # A flattened export proves its length, but cannot substantiate these cut points.
        spans = [[0, duration]] if len(proposed) == 1 else []
    if require_source and duration:
        if matching_edit:
            nested = await media_source_cuts.edit_spans(db, asset, timeline)
            if len(nested) > 1 or (source_edit and declared.mode == "remake"):
                spans, source_edit = nested, True
        try:
            cuts = await media_source_cuts.detect(asset)
        except (OSError, TimeoutError, ValueError, RuntimeError) as exc:
            raise LightError("MEDIA_TEMPLATE_SOURCE_CUTS", "暂时无法读取所选成片的画面切点，请重试保存。", 409) from exc
        # An export may consist of one or two containers holding an entire edited sequence.
        # Without an edit list, hard cuts on the rendered media supersede old prose timings.
        has_overlaps = any(a[1] > b[0] for a, b in zip(spans, spans[1:]))
        if not spans or (cuts and not source_edit and not has_overlaps):
            spans = [[0, duration]]
        spans = media_source_cuts.split_spans(spans, cuts)
        if len(spans) > 512:
            raise LightError("MEDIA_TEMPLATE_SOURCE_CUTS", "所选成片超过 512 个分镜。", 422)
    if declared.replacement_shots is not None and proposed != spans:
        if len(proposed) != len(spans) or any(
            max(abs(a - c), abs(b - d)) > 0.05 for (a, b), (c, d) in zip(proposed, spans)
        ):
            raise LightError("MEDIA_TEMPLATE_REPLACEMENT_CUTS", "请按所选成片的实际剪辑时间核对要替换的镜号。", 409)
    result = {"mode": declared.mode, "duration_sec": duration, "aspect_ratio": aspect,
              "replaceable": declared.replaceable, "replacement_shots": declared.replacement_shots,
              "requires_original_audio": declared.requires_original_audio, "shot_spans": spans}
    if declared.section_ends:
        ends = []
        for index in declared.section_ends:
            stop = proposed[index - 1][1]
            match = next((n for n, (_, end) in enumerate(spans, 1) if abs(end - stop) <= 0.05), None)
            if match is None or (ends and match <= ends[-1]):
                raise LightError("MEDIA_TEMPLATE_SECTION_CUTS", "请按所选成片的切点核对制作说明中的分段。", 409)
            ends.append(match)
        if ends[-1] != len(spans):
            raise LightError("MEDIA_TEMPLATE_SECTION_CUTS", "最后一段须包含成片最后一个镜头。", 409)
        result["section_ends"] = ends
    return result


def check_inputs(spec, materials, custom_duration):
    if spec.get("needs_confirmation"):
        raise LightError("MEDIA_TEMPLATE_SPEC_CONFLICT",
                         f"模板规格 {label(spec)} 与原作 {label(spec, source=True)} 不一致，请在模板制作说明中确认交付规格并保存修订版。", 409,
                         template_spec=label(spec, unit="s"), source_spec=label(spec, source=True, unit="s"))
    if not (custom_duration or spec.get("duration_sec")):
        raise LightError("MEDIA_TEMPLATE_DURATION_MISSING", "缺少成片总时长，请在模板制作说明中确认总时长并保存修订版。", 409)
    if spec.get("mode") == "replace" and not any(m["mime"].startswith("video/") for m in materials):
        raise LightError("MEDIA_TEMPLATE_SOURCE_REQUIRED", "请先选择本次获准复用的原片（含原人物画面和所需原声），再进行局部替换。", 409)


def label(spec, *, source=False, unit="秒"):
    seconds = spec.get("source_duration_sec", spec.get("duration_sec")) if source else spec.get("duration_sec")
    aspect = spec.get("source_aspect_ratio", spec.get("aspect_ratio")) if source else spec.get("aspect_ratio")
    return " · ".join(filter(None, (f"{seconds:g} {unit}" if seconds else "", aspect)))
