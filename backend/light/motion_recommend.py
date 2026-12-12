"""Safe catalog criteria and deterministic motion-template recommendations."""

import unicodedata
from collections.abc import Collection
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from db.base import get_db_session
from light import examples, taxonomy
from light.media_motion_spec import SEGMENT_SECONDS, TEMPLATE_DURATIONS, HandheldShape, ImageRequirement, MotionSpec
from tool.video_jusuanhub import LIMITS, METASO_MODEL, RATIOS

Topic = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]


def _topics(tags: Collection[str]) -> set[str]:
    return {" ".join(unicodedata.normalize("NFKC", tag).casefold().split()) for tag in tags}


class MotionFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    aspect_ratio: str | None = Field(default=None, max_length=5)
    duration_sec: int | None = Field(default=None, ge=LIMITS[METASO_MODEL]["480p"][0], le=TEMPLATE_DURATIONS[-1])
    has_dialogue: bool | None = None
    hero_image: ImageRequirement | None = None
    product_image: ImageRequirement | None = None
    handheld_shape: HandheldShape | None = None
    tags: list[Topic] = Field(default_factory=list, max_length=16)

    @field_validator("aspect_ratio")
    @classmethod
    def supported_ratio(cls, value):
        if value is not None and value not in RATIOS:
            raise ValueError("unsupported motion template aspect ratio")
        return value

    @field_validator("duration_sec")
    @classmethod
    def supported_duration(cls, value: int | None) -> int | None:
        if value is not None and value > SEGMENT_SECONDS and value not in TEMPLATE_DURATIONS:
            raise ValueError("unsupported motion template duration")
        return value

    def matches(self, motion: MotionSpec, tags: Collection[str]) -> bool:
        segment = motion.segments[0]
        return (self.aspect_ratio in (None, segment.aspect_ratio)
                and self.duration_sec in (None, motion.duration_sec)
                and self.has_dialogue in (None, motion.has_dialogue)
                and self.hero_image in (None, motion.needs.get("hero_image", "optional"))
                and self.product_image in (None, motion.needs.get("product_image", "optional"))
                and self.handheld_shape in (None, motion.handheld_shape)
                and _topics(self.tags).issubset(_topics(tags)))


async def recommend(user_id: str, filters: MotionFilters | None = None, *, scene: str | None = None,
                    workspace_id: str | None = None, industry: str | None = None, topic_tags: Collection[str] = (),
                    exclude_ids: Collection[str] = (), limit: int = 3) -> list[dict]:
    """Rank relevant industry editions first, filling the remainder from universal editions."""
    from light import media_templates
    from store.service import get_store

    known = await taxonomy.refresh()
    if industry is None:
        store = await get_store(workspace_id) if workspace_id else None
        industry = store["category"] if store else (await examples.shop_context(user_id))["industry"]
    if not known.industry(industry):
        industry = None

    topics = _topics(topic_tags)
    async with get_db_session() as db:
        rows = await media_templates.motion_candidates(db, filters or MotionFilters(), scene=scene, industry=industry)
        candidates = [row for row in rows if row[0].id not in exclude_ids and (industry or not row[0].industries)]
        # The catalog query provides newest-first date and ID tie-breaks.
        candidates.sort(key=lambda row: (not bool(row[0].industries), -len(topics & _topics(row[0].tags or []))))
        return [media_templates.item(edition, family, motion=motion)
                for edition, family, motion in candidates[:max(0, min(limit, 3))]]
