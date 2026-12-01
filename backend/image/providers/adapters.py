"""Provider-specific validation, preparation and submission of a single paid image request."""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from image.providers import runninghub, volcengine
from image.providers.failures import mark_not_sent
from image.providers.sizes import size_options, validate_size
from image.request import MAX_INPUTS, MAX_PROMPT, MAX_VARIANTS, ImageGenArgs, InputImage, ProviderTarget
from tool.framework.tool import ToolContext


class UnsupportedRequest(ValueError):
    """A provider capability or input limit rejected before paying for a submission."""


@dataclass(frozen=True)
class SubmittedImages:
    handle: str
    receipt: dict[str, str]
    collect: Callable[[], Awaitable[list[bytes]]]


@dataclass(frozen=True)
class PreparedImages:
    """A dispatch and the exact metadata used to reserve, fingerprint and charge it."""
    submit: Callable[[ToolContext, str], Awaitable[list[bytes] | SubmittedImages]]
    size: str
    quality: str
    label: str
    note: str | None = None
    tier: str | None = None
    effect_context: dict[str, Any] = field(default_factory=dict)
    provider_options: dict[str, Any] = field(default_factory=dict)


def _signed_inputs(images: list[InputImage], oss, *, ttl: int, limit_mb: int, label: str) -> dict[str, str]:
    urls = {}
    for image in images:
        if len(image.data) > limit_mb * 1024 * 1024:
            raise UnsupportedRequest(f"{image.name} is larger than the {limit_mb} MB {label} accepts")
        urls[oss.presign_get(image.oss_key, expires_sec=ttl)] = image.asset_id
    return urls


@dataclass(frozen=True)
class ImageAdapter(ABC):
    target: ProviderTarget
    args: ImageGenArgs
    size: str
    quality: str
    output_format: str

    @staticmethod
    @abstractmethod
    def capabilities(model: str) -> dict:
        """Public limits for a resolved route; excludes credentials and network addresses."""

    @abstractmethod
    def check(self) -> str | None:
        """Return a size error or raise UnsupportedRequest for an unsupported capability."""

    @abstractmethod
    def prepare(self, images, mask, oss, *, send_images, download) -> PreparedImages:
        """Bind ownership-checked input bytes to the provider request without submitting it."""


class ImagesAPI(ImageAdapter):
    @staticmethod
    def capabilities(model: str) -> dict:
        return {"max_variants": MAX_VARIANTS, "max_input_images": MAX_INPUTS, "max_prompt": MAX_PROMPT,
                "mask": True, "transparent": False if model.lower() == "gpt-image-2" else "provider-dependent",
                "formats": ["png", "jpeg", "webp"], "quality": ["auto", "low", "medium", "high"],
                "size": size_options(model), "compression": "jpeg/webp"}

    def check(self) -> str | None:
        if self.args.background == "transparent" and self.capabilities(self.target.model)["transparent"] is False:
            raise UnsupportedRequest(f"The configured {self.target.model} API does not support background=transparent.")
        return validate_size(self.target.model, self.size)

    def prepare(self, images, mask, oss, *, send_images, download) -> PreparedImages:
        return self._immediate(images, mask, send_images, size=self.size, quality=self.quality)

    def _immediate(self, images, mask, send_images, *, size, quality,
                   urls=None, tier=None, note=None) -> PreparedImages:
        async def submit(ctx, key):
            async with asyncio.timeout(self.target.timeout_seconds):
                return await send_images(self.target, self.args, ctx=ctx, operation_key=key,
                                         size=size, quality=quality, output_format=self.output_format,
                                         images=images, mask=mask, **({"image_urls": urls} if urls is not None else {}))

        return PreparedImages(submit, size, quality, self.target.model, note=note, tier=tier,
                              provider_options={"size": size, "format": self.output_format,
                                                "quality": "provider-managed" if urls is not None else quality})


class Seedream(ImagesAPI):
    @staticmethod
    def capabilities(model: str) -> dict:
        return {"max_variants": volcengine.MAX_VARIANTS, "max_input_images": volcengine.MAX_INPUTS,
                "max_input_mib": volcengine.MAX_INPUT_MB, "max_prompt": MAX_PROMPT,
                "mask": False, "transparent": {"requires_input_count": volcengine.TRANSPARENT_INPUTS, "format": "png"},
                "formats": volcengine.OUTPUT_FORMATS, "quality": "provider-managed", "compression": False,
                "size": {"input": "auto or WIDTHxHEIGHT", "fit_to_pixel_range": [volcengine.MIN_PIXELS, volcengine.MAX_PIXELS]}}

    def check(self) -> str | None:
        why = volcengine.unsupported(n=self.args.n, mask=bool(self.args.mask_image),
                                     background=self.args.background, input_count=len(self.args.input_images),
                                     output_format=self.output_format)
        if why:
            raise UnsupportedRequest(why)
        try:
            volcengine.plan_request(size=self.size)
        except volcengine.ImageRequestRefused as exc:
            return str(exc)
        return None

    def prepare(self, images, mask, oss, *, send_images, download) -> PreparedImages:
        urls = _signed_inputs(images, oss, ttl=volcengine.INPUT_URL_TTL_SECONDS,
                              limit_mb=volcengine.MAX_INPUT_MB, label="Seedream")
        plan = volcengine.plan_request(size=self.size, input_size=runninghub.image_dimensions(images[0].data) if images else None)
        return self._immediate(images, mask, send_images, urls=list(urls), size=plan.size,
                               quality="auto", tier=plan.tier, note=plan.note)


class RunningHub(ImageAdapter):
    @staticmethod
    def capabilities(model: str) -> dict:
        entry = runninghub.MODELS[model]
        size = ({"edge_range": runninghub.EDGE_RANGE, "max_pixels": entry.max_pixels} if entry.shape == "size"
                else {"generate_ratios": entry.text_ratios, "edit_ratios": entry.image_ratios, "tiers": entry.resolutions})
        return {"max_variants": runninghub.MAX_VARIANTS, "max_input_images": entry.max_inputs,
                "max_input_mib": entry.max_input_mb, "max_prompt": entry.max_prompt,
                "mask": False, "transparent": False, "quality": "provider-managed", "compression": False,
                "formats": runninghub.PIXEL_FORMATS if entry.shape == "size" else "provider-managed",
                "size": {"input": "auto or WIDTHxHEIGHT", **size}}

    def check(self) -> str | None:
        model = runninghub.MODELS[self.target.model]
        why = runninghub.unsupported(model, n=self.args.n, mask=bool(self.args.mask_image),
                                     background=self.args.background, input_count=len(self.args.input_images),
                                     prompt=self.args.prompt)
        if why:
            raise UnsupportedRequest(why)
        if model.shape == "size" and self.output_format not in runninghub.PIXEL_FORMATS:
            raise UnsupportedRequest(f"{model.name} outputs png or jpeg only")
        try:
            runninghub.plan_request(model, prompt=self.args.prompt, size=self.size,
                                    image_urls=["https://check.invalid"] * len(self.args.input_images),
                                    output_format=self.output_format)
        except runninghub.ImageRequestRefused as exc:
            return str(exc)
        return None

    def prepare(self, images, mask, oss, *, send_images, download) -> PreparedImages:
        from video.providers.router import provider_route_fingerprint

        model = runninghub.MODELS[self.target.model]
        urls = _signed_inputs(images, oss, ttl=runninghub.INPUT_URL_TTL_SECONDS,
                              limit_mb=model.max_input_mb, label=model.name)
        plan = runninghub.plan_request(model, prompt=self.args.prompt, size=self.size,
                                       image_urls=list(urls), output_format=self.output_format,
                                       input_size=runninghub.image_dimensions(images[0].data) if images else None)
        route = runninghub.route_for(self.target.provider, self.target.model,
                                     self.target.api_key, self.target.base_url)

        async def submit(ctx, key):
            from agent.driver import LeaseLostError
            from question.runtime import RunRevoked
            from trajectory.capture import service_scope
            try:
                async with service_scope(ctx, asset_urls=urls):
                    handle = await runninghub.submit_task(route, plan)
            except (RunRevoked, LeaseLostError) as exc:
                mark_not_sent(exc)
                raise

            async def progress(state, elapsed):
                await ctx.update_output(f"RunningHub image task {state} ({int(elapsed)}s)…")

            async def collect():
                data = await runninghub.wait_for_task(route, handle, timeout=self.target.timeout_seconds,
                                                      progress=progress, should_stop=ctx.abort.is_set)
                try:
                    return [await download(url) for url in runninghub.result_urls(data)[:1]]
                except Exception as exc:
                    raise runninghub.ImageTaskPending(handle, "the finished image could not be downloaded yet") from exc

            return SubmittedImages(handle, {"task_id": handle, "endpoint": plan.endpoint}, collect)

        return PreparedImages(submit, self.size, self.quality, f"{model.name} ({self.target.model})",
                              note=plan.note, tier=plan.tier,
                              provider_options={key: plan.body[key] for key in ("width", "height", "aspectRatio", "resolution", "outputFormat")
                                                if key in plan.body}, effect_context={
                                  "channel": "runninghub", "endpoint": plan.endpoint, "billing_tier": plan.tier,
                                  "provider_route_fingerprint": provider_route_fingerprint(route),
                              })


def adapter_for(target: ProviderTarget) -> type[ImageAdapter]:
    if target.channel == "runninghub":
        return RunningHub
    if target.channel == "openai":
        return Seedream if volcengine.is_model(target.model) else ImagesAPI
    raise ValueError(f"Unknown image provider channel: {target.channel}")


def configured_target(channel: str = "default") -> tuple[ProviderTarget, object]:
    from core.config import get_config

    config = get_config()
    settings = config.image_generation
    if channel == "runninghub":
        settings = settings.model_copy(update={"provider": settings.runninghub_provider,
                                               "model": settings.runninghub_model})
    elif channel == "gpt-image-2":
        settings = settings.model_copy(update={"provider": "openai", "model": "gpt-image-2"})
    elif channel != "default":
        raise ValueError("Unknown image generation channel")
    provider_name = settings.provider.strip() or config.model.split("/", 1)[0]
    provider = config.provider.get(provider_name)
    if not provider:
        raise RuntimeError(
            f"image_generation.provider '{provider_name}' has no matching provider entry in openbox.json"
        )
    if not provider.api_key:
        raise RuntimeError(
            f"provider.{provider_name}.api_key is empty; configure it in openbox.json via an environment placeholder"
        )
    model = settings.model.rsplit("/", 1)[-1].strip()
    if not model:
        raise RuntimeError("image_generation.model is empty in openbox.json")
    if channel == "runninghub" and model not in runninghub.MODELS:
        raise RuntimeError("Configured RunningHub image model has no adapter")
    if model in runninghub.MODELS and not provider.base_url:
        raise RuntimeError("RunningHub images require a configured base URL")
    target = ProviderTarget(
        provider=provider_name,
        model=model,
        api_key=provider.api_key,
        base_url=provider.base_url.rstrip("/") if provider.base_url else None,
        timeout_seconds=settings.timeout_seconds,
        channel="runninghub" if model in runninghub.MODELS else "openai",
    )
    return target, settings
