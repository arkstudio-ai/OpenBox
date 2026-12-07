"""The one-time budget authorisation a person gives a marketing-autopilot cron job.

Replaces the per-step confirmation cards (plan §2.3): a cron run has nobody to
ask, so everything it may spend or decide is fixed here when the job is
created and only read at run time. Validation is strict (`extra=forbid`) so a
typo in a field name is a rejected job, not a silently ignored limit.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Literal

from billing.denomination import ONE
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

TEMPLATE_KIND = "marketing_autopilot"
TEMPLATE_VERSION = 2
ModelTier = Literal["high", "medium", "low"]
PublishMode = Literal["auto", "package"]
Visibility = Literal["public", "friends", "private"]
#: Forms `video_analyze` can report (video/analysis.py Form) that a recipe exists for.
CONTENT_FORMS: tuple[str, ...] = ("口播", "画面+旁白", "产品展示", "剧情", "混剪", "字幕型")
HOT_SOURCES: tuple[str, ...] = ("auto", "douhot", "douyin_public")


class Tolerances(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: Seconds a generated shot may deviate from its planned length.
    duration_deviation_sec: float = Field(default=2.0, ge=0, le=10)
    #: Transcript similarity a spoken shot must reach (口播 recipes only).
    stt_similarity: float = Field(default=0.85, ge=0.5, le=1.0)
    #: Regenerations allowed per shot before the video is dropped from the run.
    max_regenerations: int = Field(default=1, ge=0, le=2)


MAX_RUN_CREDITS = Decimal("600000")


class AutopilotTemplate(BaseModel):
    """Stored verbatim in `cron_jobs.template`; read by the marketing-autopilot skill."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["marketing_autopilot"] = TEMPLATE_KIND
    version: Literal[2] = TEMPLATE_VERSION
    #: Who the account is / what it sells — steers topic filtering and copy.
    account_profile: str = Field(default="", max_length=500)
    #: Hot-list categories to follow (热点宝 taxonomy labels); empty = whole board.
    categories: list[str] = Field(default_factory=list, max_length=10)
    hot_source: Literal["auto", "douhot", "douyin_public"] = "auto"
    credits_cap_per_run: Decimal = Field(gt=0, le=MAX_RUN_CREDITS)
    videos_per_run: int = Field(default=1, ge=1, le=5)
    model_tier: ModelTier = "medium"
    tolerances: Tolerances = Field(default_factory=Tolerances)
    publish_mode: PublishMode = "auto"
    visibility: Visibility = "public"
    content_forms: list[str] = Field(default_factory=lambda: list(CONTENT_FORMS), min_length=1, max_length=len(CONTENT_FORMS))
    topics_blocklist: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("content_forms")
    @classmethod
    def _known_forms(cls, forms: list[str]) -> list[str]:
        bad = [f for f in forms if f not in CONTENT_FORMS]
        if bad:
            raise ValueError(f"unknown content form(s) {bad}; allowed: {', '.join(CONTENT_FORMS)}")
        return list(dict.fromkeys(forms))

    @field_validator("topics_blocklist", "categories")
    @classmethod
    def _short_words(cls, words: list[str]) -> list[str]:
        cleaned = [w.strip() for w in words if w and w.strip()]
        if any(len(w) > 40 for w in cleaned):
            raise ValueError("each word must be 40 characters or fewer")
        return list(dict.fromkeys(cleaned))

    @field_validator("credits_cap_per_run", mode="before")
    @classmethod
    def _convert_presented_cap(cls, value, info: ValidationInfo):
        divisor = (info.context or {}).get("credit_divisor", ONE)
        if divisor == ONE:
            return value
        try:
            cap = Decimal(str(value)) * divisor
        except InvalidOperation as exc:
            raise ValueError("The budget must be a number") from exc
        if cap.is_finite() and cap > MAX_RUN_CREDITS:
            limit = format((MAX_RUN_CREDITS / divisor).normalize(), "f")
            raise ValueError(f"The budget cannot exceed {limit} credits per run")
        return cap

    @model_validator(mode="after")
    def _budget_can_buy_one_video(self, info: ValidationInfo) -> "AutopilotTemplate":
        from autopilot.tiers import minimum_credits_per_video

        floor = minimum_credits_per_video(self.model_tier)
        cap = self.credits_cap_per_run
        if cap < floor:
            divisor = (info.context or {}).get("credit_divisor", ONE)
            raise ValueError(
                f"The budget of {cap / divisor} credits cannot pay for one {self.model_tier}-tier video "
                f"(about {floor / divisor} credits with transcription and composition); raise the cap or lower the tier"
            )
        return self

    def public(self, credit_divisor: Decimal = ONE) -> dict:
        data = self.model_dump(mode="json")
        data["credits_cap_per_run"] = format(self.credits_cap_per_run / credit_divisor, "f")
        return data


def is_marketing_template(value: dict | None) -> bool:
    return bool(value and value.get("kind", TEMPLATE_KIND) == TEMPLATE_KIND)


def parse_template(value: dict | None, *, credit_divisor: Decimal = ONE) -> AutopilotTemplate | None:
    if value is None:
        return None
    return AutopilotTemplate.model_validate(value, context={"credit_divisor": credit_divisor})
