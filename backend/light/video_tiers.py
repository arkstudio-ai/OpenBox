"""The three model choices for guided video production."""
from typing import Literal

from core.config import OpenBoxConfig, VideoTierConfig, get_config
from core.model_tiers import PRODUCT_DEFAULT_VIDEO_TIER
from light.mode import LightError
from tool.video_comfyui import MODEL as COMFYUI_H3
from tool.video_jusuanhub import MODEL as JUSUANHUB_H3, MODELS as CLOUD_H3
from tool.video_providers import declared_model, resolve_route
from tool.video_runninghub import MODEL as TURBO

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
    required_ratios = {"9:16"} if model == COMFYUI_H3 or model in CLOUD_H3 else {"adaptive", "9:16"}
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
    if model in CLOUD_H3:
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
            selected = resolution or row.resolution
            return row.model_for(selected), selected
        return None
    if tier == "fast" and (resolution := _comfy_resolution(config)):
        return COMFYUI_H3, resolution
    return ROUTES.get(tier)


def _available_resolutions(row: VideoTierConfig, config: OpenBoxConfig, template: str) -> list[str]:
    allow_local = template not in COMFYUI_INCOMPATIBLE_TEMPLATES or workbench_fast_available(config)
    return [res for res in row.resolutions
            if (row.model_for(res) != COMFYUI_H3 or allow_local)
            and _available(row.model_for(res), res, config)]


def available_tiers(config: OpenBoxConfig | None = None, *, template: str = "") -> list[VideoTier]:
    config = config or get_config()
    if config.model_tiers.product_video:
        return [row.tier for row in config.model_tiers.video if _available_resolutions(row, config, template)]
    available = []
    for tier in ROUTES:
        choice = _choice(tier, config)
        if not choice:
            continue
        model, resolution = choice
        if model in config.video_generation.hidden_models:
            continue
        if model == COMFYUI_H3 and template in COMFYUI_INCOMPATIBLE_TEMPLATES and not workbench_fast_available(config):
            continue
        if _available(model, resolution, config):
            available.append(tier)
    return available


def resolve_tier(tier: VideoTier, resolution: str | None = None, *, config: OpenBoxConfig | None = None,
                 template: str = "") -> tuple[str, str]:
    config = config or get_config()
    if config.model_tiers.product_video:
        row = next((row for row in config.model_tiers.video if row.tier == tier), None)
        if row:
            offered = _available_resolutions(row, config, template)
            resolution = resolution or (row.resolution if row.resolution in offered else next(iter(offered), None))
            if resolution not in offered:
                raise LightError("LIGHT_VIDEO_TIER_UNAVAILABLE", "The selected video model is unavailable.", 409)
    choice = _choice(tier, config, resolution)
    if not choice or not _available(*choice, config):
        raise LightError("LIGHT_VIDEO_TIER_UNAVAILABLE", "The selected video model is unavailable.", 409)
    return choice


def option_rows(config: OpenBoxConfig, offered: list[VideoTier], *, template: str = "") -> dict:
    if not config.model_tiers.product_video:
        return {}
    from api.metadata import _model_tiers

    presets = {row.tier: row for row in config.model_tiers.video}
    rows = []
    for row in _model_tiers(config)["video"]:
        if row["tier"] not in offered:
            continue
        preset = presets[row["tier"]]
        resolutions = _available_resolutions(preset, config, template)
        resolution = preset.resolution if preset.resolution in resolutions else resolutions[0]
        model = preset.model_for(resolution)
        choices = {res: preset.model_for(res) for res in resolutions if preset.model_for(res) != model}
        row.update(model=model, resolution=resolution, resolutions=resolutions,
                   prices={res: row["prices"][res] for res in resolutions if res in row["prices"]},
                   qualities={res: row["qualities"][res] for res in resolutions})
        if choices:
            row["models_by_resolution"] = choices
        else:
            row.pop("models_by_resolution", None)
        rows.append(row)
    return {"video_tier_options": rows}


def default_selection(config: OpenBoxConfig, offered: list[VideoTier], *, template: str = "") -> tuple:
    if not offered:
        return None, None
    tier = PRODUCT_DEFAULT_VIDEO_TIER if PRODUCT_DEFAULT_VIDEO_TIER in offered else offered[0]
    return tier, resolve_tier(tier, config=config, template=template)[1] if config.model_tiers.product_video else None


def saved_selection(config: OpenBoxConfig, form: dict, model: str | None, resolution: str | None) -> tuple:
    tier, selected = form.get("video_tier"), form.get("video_resolution")
    if not config.model_tiers.product_video:
        return tier, selected
    template = form.get("template", "")
    if model:
        for row in config.model_tiers.video:
            res = resolution or row.resolution
            if row.offers(model, res) and res in _available_resolutions(row, config, template):
                return row.tier, res
    if not model and selected:
        row = next((row for row in config.model_tiers.video if row.tier == tier), None)
        if tier == "fast" and selected == "1080p" and not (row and selected in row.resolutions):
            # Saved while the fast tier had no HD quality and the UI filed it here.
            tier = "low"
            row = next((row for row in config.model_tiers.video if row.tier == tier), None)
        if row and selected in _available_resolutions(row, config, template):
            return tier, selected
    return default_selection(config, available_tiers(config, template=template), template=template)
