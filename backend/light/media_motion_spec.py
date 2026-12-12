"""Platform-owned motion references and the directions shared with merchants."""

import json
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from db.models.media_template import MOTION_OWNER_ID as MOTION_OWNER_ID, MOTION_WORKSPACE_ID as MOTION_WORKSPACE_ID
from light.media_video_spec import VideoSpec
from light.video_templates import _portable
from tool.video_jusuanhub import LIMITS, METASO_MODEL, RATIOS

MOTION_OSS_PREFIX = "media-templates/motion/"
WHITEBOX_AUDIO_GUIDANCE = "<Video 1> audio is for rhythm only. Do not repeat its speech or reproduce its soundtrack."
# Wan 3.0 and Metaso H3 both reject a reference video longer than 15 seconds
# (measured 2026-12-12), so one whitebox can drive at most one 15-second take.
SEGMENT_SECONDS = 15
MIN_SEGMENT_SECONDS = LIMITS[METASO_MODEL]["480p"][0]
MAX_SEGMENTS = 5
MAX_TEMPLATE_SECONDS = SEGMENT_SECONDS * MAX_SEGMENTS


def segment_durations(total: int) -> list[int]:
    """Full 15-second takes, then one shorter take for what is left."""
    full, rest = divmod(int(total), SEGMENT_SECONDS)
    return [SEGMENT_SECONDS] * full + ([rest] if rest or not full else [])


def valid_segment_durations(durations: list[int], total: int) -> bool:
    """The author's cut points: as many parts as 15-second takes need, each 4 to 15 seconds, adding up to the total."""
    return (len(durations) == len(segment_durations(total)) and sum(durations) == total
            and all(isinstance(part, int) and MIN_SEGMENT_SECONDS <= part <= SEGMENT_SECONDS for part in durations))


def valid_template_duration(total: int) -> bool:
    return (MIN_SEGMENT_SECONDS <= total <= MAX_TEMPLATE_SECONDS
            and segment_durations(total)[-1] >= MIN_SEGMENT_SECONDS)


def motion_segment_prompt(continuity: str, prompt: str) -> str:
    """Use the same description in each independently generated segment."""
    return (
        "Character, clothing and location shared throughout the video (keep these consistent):\n"
        f"{continuity.strip()}\n\n{prompt.strip()}"
    )


def rules_for_segment(skeleton, number: int):
    return [item for item in skeleton if item.segment in (None, number)]

ObjectKey = Annotated[str, Field(
    max_length=512, pattern=r"^media-templates/motion/(?:[a-zA-Z0-9][a-zA-Z0-9._-]*/)*[a-zA-Z0-9][a-zA-Z0-9._-]*$",
)]
DirectionText = Annotated[str, Field(min_length=1, max_length=7000), AfterValidator(_portable)]
SkeletonKey = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z][a-zA-Z0-9_]*$")]
ImageRequirement = Literal["optional", "required"]
HandheldShape = Literal["none", "compact", "long", "wide", "other"]
SampleImageRole = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]


def whitebox_prompt_with_rhythm(prompt: str, *, has_audio: bool) -> str:
    if has_audio and WHITEBOX_AUDIO_GUIDANCE not in prompt:
        return f"{WHITEBOX_AUDIO_GUIDANCE}\n{prompt}"
    return prompt


class _Spec(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


class SpeechWindow(_Spec):
    from_sec: float = Field(ge=0)
    to_sec: float = Field(gt=0)
    speaker: DirectionText
    chars: int | None = Field(default=None, gt=0)


class Segment(_Spec):
    whitebox_key: ObjectKey
    duration_sec: int = Field(strict=True, ge=LIMITS[METASO_MODEL]["480p"][0], le=15)
    aspect_ratio: str
    action: DirectionText
    has_audio: bool = Field(default=False, exclude_if=lambda value: not value)
    speech: list[SpeechWindow] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def check_media(self):
        if self.aspect_ratio not in RATIOS:
            raise ValueError("whitebox aspect ratio must be supported by Metaso-MiniMax-H3")
        if any(not window.from_sec < window.to_sec <= self.duration_sec for window in self.speech):
            raise ValueError("speech windows must fall within the whitebox duration")
        return self


class SkeletonItem(_Spec):
    key: SkeletonKey
    fact: DirectionText
    physical: DirectionText | None = None
    segment: int | None = Field(default=None, ge=1, le=MAX_SEGMENTS, exclude_if=lambda value: value is None)
    max_chars: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def check_cap(self):
        if self.max_chars is not None and self.key != "speech":
            raise ValueError("max_chars applies to the speech skeleton item")
        return self


class Direction(_Spec):
    name: DirectionText
    example: DirectionText


# The reference pictures a template takes, each "optional" or "required". A template names its own:
# none, one, or several people and objects. The two legacy keys keep their built-in names.
LEGACY_IMAGE_KEYS = ("hero_image", "product_image")
MAX_REFERENCE_IMAGES = 8
ImageNeeds = Annotated[dict[SampleImageRole, ImageRequirement], Field(max_length=MAX_REFERENCE_IMAGES)]
ImageName = Annotated[str, Field(min_length=1, max_length=40)]
ImageNames = Annotated[dict[SampleImageRole, ImageName], Field(max_length=MAX_REFERENCE_IMAGES)]


def default_needs() -> dict:
    return {key: "optional" for key in LEGACY_IMAGE_KEYS}


def check_image_names(needs: dict, names: dict) -> None:
    if set(names) - set(needs):
        raise ValueError("need_names may only name pictures listed in needs")
    if missing := [key for key in needs if key not in LEGACY_IMAGE_KEYS and key not in names]:
        raise ValueError(f"reference pictures need a name: {', '.join(missing)}")


class DialogueOverride(_Spec):
    reason: str = Field(min_length=1, max_length=1000)
    operator_id: str = Field(min_length=1, max_length=64)
    created_at: datetime


class WorkshopSampleReview(_Spec):
    sample_id: str = Field(min_length=1, max_length=64)
    idea: str = Field(min_length=1, max_length=120)
    expected_dialogue: str
    transcript: str
    dialogue_override: DialogueOverride


class SegmentExample(_Spec):
    prompt: DirectionText
    mapping: dict[SkeletonKey, DirectionText] = Field(default_factory=dict, max_length=64)


class Sample(_Spec):
    output_key: ObjectKey
    prompt: DirectionText
    mapping: dict[SkeletonKey, DirectionText] = Field(min_length=1, max_length=64)
    model: Literal[METASO_MODEL]
    continuity: DirectionText | None = Field(default=None, exclude_if=lambda value: value is None)
    segments: list[SegmentExample] = Field(default_factory=list, max_length=MAX_SEGMENTS,
                                          exclude_if=lambda value: not value)
    # Older experiments may be useful previews without modeling a complete adaptation.
    preview_only: bool = Field(default=False, exclude_if=lambda value: not value)
    workshop_review: WorkshopSampleReview | None = Field(default=None, exclude_if=lambda value: value is None)
    workshop_image_sources: dict[SampleImageRole, Literal["generated", "uploaded"]] = Field(
        default_factory=dict, max_length=12, exclude_if=lambda value: not value,
    )


class Source(_Spec):
    original_key: ObjectKey | None = None
    whitebox_prompt: str | None = Field(default=None, min_length=1, max_length=12000)
    whitebox_model: str | None = Field(default=None, min_length=1, max_length=120)
    soundtrack_start_sec: float | None = Field(default=None, ge=0, le=3600, exclude_if=lambda value: value is None)
    segment_starts: list[Annotated[float, Field(ge=0, le=3600)]] = Field(
        default_factory=list, max_length=MAX_SEGMENTS, exclude_if=lambda value: not value,
    )


class VoiceReference(_Spec):
    key: ObjectKey
    mime: Literal["audio/wav", "audio/mpeg", "audio/mp4"]
    duration_sec: float = Field(ge=2, le=15)

    @property
    def extension(self) -> str:
        return {"audio/wav": "wav", "audio/mpeg": "mp3", "audio/mp4": "m4a"}[self.mime]


class MotionSpec(_Spec):
    segments: list[Segment] = Field(min_length=1, max_length=MAX_SEGMENTS)
    skeleton: list[SkeletonItem] = Field(min_length=1, max_length=64)
    core: DirectionText
    directions: list[Direction] = Field(default_factory=list, max_length=32)
    scope: str = Field(default="general", min_length=1, max_length=32, pattern=r"^[a-z][a-z0-9_]*$")
    industry_hints: dict[DirectionText, DirectionText] = Field(default_factory=dict, max_length=32)
    needs: ImageNeeds = Field(default_factory=default_needs)
    need_names: ImageNames = Field(default_factory=dict, exclude_if=lambda value: not value)
    handheld_shape: HandheldShape | None = Field(default=None, exclude_if=lambda value: value is None)
    samples: list[Sample] = Field(min_length=1, max_length=16)
    source: Source | None = None
    use_original_soundtrack: bool = Field(default=False, exclude_if=lambda value: not value)
    voice_reference: VoiceReference | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def check_public_content(self):
        check_image_names(self.needs, self.need_names)
        keys = {item.key for item in self.skeleton}
        if len(keys) != len(self.skeleton):
            raise ValueError("skeleton keys must be unique")
        if any(sample.mapping.keys() != keys for sample in self.samples):
            raise ValueError("each sample mapping must cover every skeleton key")
        if all(sample.preview_only for sample in self.samples):
            raise ValueError("at least one sample must be usable as an adaptation example")
        count = len(self.segments)
        if count > 1 and (not valid_segment_durations([part.duration_sec for part in self.segments], self.duration_sec)
                          or any(part.aspect_ratio != self.segments[0].aspect_ratio for part in self.segments)):
            raise ValueError("multi-part motion templates require segments of 4 to 15 seconds adding up to the "
                             "total, and one aspect ratio")
        if any(item.segment is not None and item.segment > count for item in self.skeleton):
            raise ValueError("a skeleton item refers to a nonexistent segment")
        starts = self.source.segment_starts if self.source else []
        if self.use_original_soundtrack:
            from light.motion_soundtrack import DIALOGUE_ERROR, SOURCE_ERROR, VOICE_ERROR, check_contiguous
            from video.minimax_h3 import dialogue

            if self.voice_reference:
                raise ValueError(VOICE_ERROR)
            prompts = (text for sample in self.samples
                       for text in (sample.prompt, sample.continuity or "", *(part.prompt for part in sample.segments)))
            if any(segment.speech for segment in self.segments) or any(dialogue(prompt) for prompt in prompts):
                raise ValueError(DIALOGUE_ERROR)
            if (not self.source or not self.source.original_key or self.source.soundtrack_start_sec is None
                    or (starts and self.source.soundtrack_start_sec != starts[0])):
                raise ValueError(SOURCE_ERROR)
            check_contiguous(starts)
        if starts and (len(starts) != count or starts != sorted(set(starts))):
            raise ValueError("source segment starts must be distinct and ordered")
        expected_keys = [{item.key for item in rules_for_segment(self.skeleton, number)}
                         for number in range(1, count + 1)]
        for sample in self.samples:
            if count == 1 and not (sample.segments or sample.continuity):
                continue
            if not sample.continuity or len(sample.segments) != count:
                raise ValueError("each sample needs continuity and directions for every segment")
            if any(part.mapping.keys() != applicable
                   for part, applicable in zip(sample.segments, expected_keys, strict=True)):
                raise ValueError("sample segment mappings must cover their applicable skeleton items")
        private_keys = {part.whitebox_key for part in self.segments}
        if len(private_keys) != count:
            raise ValueError("each segment must have a distinct whitebox")
        if self.voice_reference:
            private_keys.add(self.voice_reference.key)
        if self.source and self.source.original_key:
            private_keys.add(self.source.original_key)
        if any(sample.output_key in private_keys for sample in self.samples):
            raise ValueError("sample output must differ from the source and whitebox")
        public = json.dumps(self.public_spec(), ensure_ascii=False)
        if MOTION_OSS_PREFIX in public or (self.source and self.source.whitebox_prompt
                                          and json.dumps(self.source.whitebox_prompt, ensure_ascii=False)[1:-1] in public):
            raise ValueError("public directions must not contain platform keys or the private whitebox prompt")
        return self

    @property
    def duration_sec(self) -> int:
        return sum(segment.duration_sec for segment in self.segments)

    @property
    def has_dialogue(self) -> bool:
        return any(segment.speech for segment in self.segments)

    def video_spec(self) -> dict:
        segment = self.segments[0]
        offset = 0
        spans = []
        for part in self.segments:
            end = offset + part.duration_sec
            spans.append((offset, end))
            offset = end
        return VideoSpec(mode="motion", duration_sec=offset, aspect_ratio=segment.aspect_ratio,
                         shot_spans=spans).model_dump(mode="json")

    def public_spec(self) -> dict:
        public = self.model_dump(mode="json", exclude_none=True, exclude={
            "source": True,
            "voice_reference": True,
            "segments": {"__all__": {"whitebox_key"}},
            "samples": {"__all__": {"output_key", "preview_only", "workshop_review", "workshop_image_sources"}},
        })
        public["samples"] = [example for sample, example in zip(self.samples, public["samples"], strict=True)
                             if not sample.preview_only]
        return public
