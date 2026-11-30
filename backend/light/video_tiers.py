"""The three model choices for guided video production."""
from typing import Literal

from core.config import OpenBoxConfig, get_config
from light.mode import LightError
from video.providers.comfyui import MODEL as COMFYUI_H3
from video.providers.router import declared_model, resolve_route
from video.providers.runninghub import MODEL as TURBO
from video.providers.jusuanhub import MODEL as JUSUANHUB_H3

VideoTier = Literal["low", "fast", "medium", "high"]
SEEDANCE = "doubao-seedance-2-0-260128"
ROUTES: dict[VideoTier, tuple[str, str]] = {
    "fast": (TURBO, "768p"),
    "medium": ("wan3.0-video", "720p"),
    "high": (SEEDANCE, "1080p"),
}
# These established templates build adaptive or ultra-wide provider requests.
COMFYUI_INCOMPATIBLE_TEMPLATES = {"silk_road", "soda_story"}


def _available(model: str, resolution: str, config: OpenBoxConfig) -> bool:
    entry = declared_model(model, config)
    if not entry or not entry.supports_first_last_frame or not entry.supports_generated_audio:
        return False
    if entry.resolutions and resolution not in entry.resolutions:
        return False
    required_ratios = {"9:16"} if model in {COMFYUI_H3, JUSUANHUB_H3} else {"adaptive", "9:16"}
    if entry.ratios and not required_ratios.issubset(entry.ratios):
        return False
    try:
        route = resolve_route(model, config)
    except RuntimeError:
        return False
    if not route.allow_submit:
        return False
    if model == COMFYUI_H3:
        return route.channel == "comfyui"
    if model == JUSUANHUB_H3:
        return route.channel == "jusuanhub"
    if model == TURBO:
        return route.channel == "runninghub"
    if model == SEEDANCE:
        if route.channel == "ark" and route.wire_format != "bossip_videos":
            return True
        return route.channel in {"ark", "sd2"} and entry.wire_shape == "metadata"
    return route.channel in {"dashscope", "task"} or (route.channel == "sd2" and entry.wire_shape == "metadata")


def comfyui_fast_available(config: OpenBoxConfig) -> bool:
    return _comfy_resolution(config) is not None


def _comfy_resolution(config: OpenBoxConfig) -> str | None:
    for row in config.model_tiers.video:
        if row.model == COMFYUI_H3 and (config.model_tiers.product_video or row.tier == "fast"):
            resolution = row.resolution or config.video_generation.default_resolution
            if _available(COMFYUI_H3, resolution, config):
                return resolution
    return None


def workbench_fast_available(config: OpenBoxConfig) -> bool:
    provider = config.provider.get("comfyui-local")
    return bool(provider and provider.options.get("workers") and comfyui_fast_available(config))


def comfyui_choice(config: OpenBoxConfig) -> tuple[str, str] | None:
    resolution = _comfy_resolution(config)
    return (COMFYUI_H3, resolution) if resolution else None


def _choice(tier: VideoTier, config: OpenBoxConfig, resolution: str | None = None) -> tuple[str, str] | None:
    if config.model_tiers.product_video:
        row = next((row for row in config.model_tiers.video if row.tier == tier), None)
        if row and (resolution is None or resolution in row.resolutions):
            return row.model, resolution or row.resolution
        return None
    if tier == "fast" and (resolution := _comfy_resolution(config)):
        return COMFYUI_H3, resolution
    return ROUTES.get(tier)


def available_tiers(config: OpenBoxConfig | None = None, *, template: str = "") -> list[VideoTier]:
    config = config or get_config()
    available = []
    tiers = [row.tier for row in config.model_tiers.video] if config.model_tiers.product_video else ROUTES
    for tier in tiers:
        choice = _choice(tier, config)
        if not choice:
            continue
        model, resolution = choice
        if model in config.video_generation.hidden_models:
            continue
        if config.model_tiers.product_video and template == "gallery_wishes" and model != COMFYUI_H3:
            continue
        if model == COMFYUI_H3 and template in COMFYUI_INCOMPATIBLE_TEMPLATES and not workbench_fast_available(config):
            continue
        if _available(model, resolution, config):
            available.append(tier)
    return available


def resolve_tier(tier: VideoTier, resolution: str | None = None, *, config: OpenBoxConfig | None = None) -> tuple[str, str]:
    config = config or get_config()
    choice = _choice(tier, config, resolution)
    if not choice or not _available(*choice, config):
        raise LightError("LIGHT_VIDEO_TIER_UNAVAILABLE", "The selected video model is unavailable.", 409)
    return choice


def option_rows(config: OpenBoxConfig, offered: list[VideoTier]) -> dict:
    if not config.model_tiers.product_video:
        return {}
    from video.catalog import tier_options

    return {"video_tier_options": [row for row in tier_options(config) if row["tier"] in offered]}


def saved_selection(config: OpenBoxConfig, form: dict, model: str | None, resolution: str | None) -> tuple:
    tier = form.get("video_tier")
    selected = form.get("video_resolution")
    if config.model_tiers.product_video and form.get("template") == "gallery_wishes" and (choice := comfyui_choice(config)):
        return "low", choice[1]
    if not config.model_tiers.product_video:
        return tier, selected
    if model:
        row = next((row for row in config.model_tiers.video if row.model == model), None)
        if row and (not resolution or resolution in row.resolutions):
            return row.tier, resolution or row.resolution
        return None, None
    if selected:
        return tier, selected
    # Old drafts stored only the guided tier. Translate the legacy local and Wan presets.
    if tier == "fast" and (choice := comfyui_choice(config)):
        return "low", choice[1]
    if tier == "medium":
        return "high", "720p"
    return tier, selected
