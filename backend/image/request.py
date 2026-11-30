"""Image tool input, selected provider route and ownership-checked source image."""
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class ImageGenArgs(BaseModel):
    prompt: str = Field(
        min_length=1,
        max_length=32_000,
        description="Production-ready image prompt. For edits, state what must remain unchanged.",
    )
    input_images: list[str] = Field(
        default_factory=list,
        max_length=16,
        description=(
            "Optional OSS asset IDs or absolute tenant-scoped sandbox attachment paths. "
            "When present, the tool edits/composites these images instead of generating from scratch."
        ),
    )
    mask_image: str | None = Field(
        default=None,
        description="Optional PNG mask as an OSS asset ID or attachment path; applies to the first input image.",
    )
    n: int = Field(default=1, ge=1, le=4, description="Variants of this one prompt to generate (1-4).")
    size: str | None = Field(
        default=None,
        description="Output size (auto or WIDTHxHEIGHT). Omit to use openbox.json.",
    )
    quality: Literal["low", "medium", "high", "auto"] | None = Field(
        default=None,
        description="Output quality. Omit to use openbox.json.",
    )
    output_format: Literal["png", "jpeg", "webp"] | None = Field(
        default=None,
        description="Output format. Omit to use openbox.json.",
    )
    output_compression: int | None = Field(
        default=None,
        ge=0,
        le=100,
        description="JPEG/WebP compression level (0-100). Ignored for PNG.",
    )
    background: Literal["auto", "opaque", "transparent"] | None = Field(
        default=None,
        description="Background mode. Native transparency depends on the configured image model's capabilities.",
    )
    filename: str | None = Field(
        default=None,
        max_length=160,
        description="Optional display filename for the OSS resource. A unique object key is always used.",
    )

    @field_validator("input_images", mode="before")
    @classmethod
    def _asset_references(cls, value):
        # Video inputs use {asset_id, role}; models sometimes carry the ID-only
        # wrapper into the adjacent image tool. Unwrap only that exact shape.
        # All IDs still pass the existing ownership/readiness resolver.
        if isinstance(value, list):
            return [item["asset_id"] if isinstance(item, dict) and set(item) == {"asset_id"}
                    else item for item in value]
        return value

    @model_validator(mode="after")
    def _dependent_options(self):
        if self.mask_image and not self.input_images:
            raise ValueError("mask_image requires at least one input_images entry")
        if self.background == "transparent" and self.output_format == "jpeg":
            raise ValueError("transparent background requires png or webp output")
        return self


@dataclass(frozen=True)
class ProviderTarget:
    provider: str
    model: str
    api_key: str
    base_url: str | None
    timeout_seconds: int
    #: "openai" (synchronous Images API) or "runninghub" (async task API),
    #: chosen by the configured model id (see tool/image_runninghub.MODELS).
    channel: str = "openai"


@dataclass(frozen=True)
class InputImage:
    asset_id: str
    name: str
    mime: str
    data: bytes
    oss_key: str = ""
