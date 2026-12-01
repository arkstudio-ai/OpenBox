"""Public video models, resolutions, tier labels and prices across product surfaces."""


def product_presets(config):
    """None for open model selection, including configurations without tier presets."""
    tiers = getattr(config, "model_tiers", None)
    return tiers.video if getattr(tiers, "product_video", False) else None


def _common_choices(*limits):
    declared = [values for values in limits if values]
    if not declared:
        return []
    return [value for value in declared[0] if all(value in other for other in declared[1:])]


def model_specs(entry, config, preset=None) -> dict:
    """Intersect deployment settings, product tier and the wire protocol actually used at submission."""
    from video.providers import comfyui, dashscope, jusuanhub, runninghub
    from video.providers.router import effective_reference_support

    channel = entry.channel
    guidance = ""
    native_resolutions = native_ratios = span = None
    if channel == "comfyui":
        provider = config.provider.get(entry.provider or (config.video_generation.channel_providers or {}).get("comfyui", ""))
        guidance = comfyui.model_guidance(provider)
        native_resolutions, native_ratios, span = tuple(comfyui.MEGAPIXELS), sorted(comfyui.RATIOS), comfyui.DURATION
    elif channel in ("runninghub", "dashscope", "jusuanhub"):
        wire = {"runninghub": runninghub, "dashscope": dashscope, "jusuanhub": jusuanhub}[channel]
        guidance = wire.model_guidance()
        native_resolutions, native_ratios, span = wire.RESOLUTIONS, sorted(wire.RATIOS), wire.DURATION
        if channel == "runninghub":
            native_ratios.append("adaptive")  # Required for user-selected first frames.
    elif channel == "sd2" and entry.supports_reference_video and not effective_reference_support(entry)["video"]:
        guidance = "this configured adapter cannot carry video references; do not infer native vendor capabilities or silently extract/rebuild frames"

    durations = [bounds for bounds in (span, entry.duration_range) if bounds]
    if durations:
        low = max(lo for lo, _ in durations)
        high = min(hi for _, hi in durations)
        span = (low, min(high, entry.max_duration_seconds or high))
    resolutions = _common_choices(preset.resolutions if preset else None, entry.resolutions, native_resolutions)
    ratios = _common_choices(entry.ratios, native_ratios)
    requires_resolution = native_resolutions or entry.resolutions or (preset and preset.resolutions)
    requires_ratio = native_ratios or entry.ratios
    available = not ((requires_resolution and not resolutions) or (requires_ratio and not ratios)
                     or (span and span[0] > span[1]))
    return {"available": available, "resolutions": resolutions, "ratios": ratios, "duration": span,
            "max_duration": span[1] if span else entry.max_duration_seconds,
            "smart_duration": entry.supports_smart_duration and channel not in ("comfyui", "runninghub", "jusuanhub"),
            "guidance": guidance}


def model_options(config) -> list[dict]:
    """Selectable video models for the composer picker.

    Declared entries are authoritative. When a deployment declares none, the
    single configured default is still returned so the picker always has
    something real to show rather than an empty menu.
    """
    from video.providers.router import selectable_video_models

    settings = config.video_generation
    presets = product_presets(config)
    if presets is None and not settings.models:
        if settings.model in settings.hidden_models:
            return []
        return [{
            "id": settings.model,
            "name": settings.model,
            "channel": "ark",
            "tier": "",
            "resolutions": [],
            "max_duration_seconds": None,
        }]
    models = {m.id: m for m in selectable_video_models(settings)}
    if presets is None:
        entries = [(model, None) for model in models.values()]
    else:
        entries = [(models[preset.model], preset) for preset in presets if preset.model in models]
    choices = []
    for model, preset in entries:
        specs = model_specs(model, config, preset)
        if specs["available"]:
            choices.append({"id": model.id, "name": preset.label if preset else (model.name or model.id),
                            "channel": model.channel, "tier": preset.label if preset else model.tier,
                            "resolutions": specs["resolutions"], "max_duration_seconds": specs["max_duration"]})
    return choices


def tier_options(config, *, rates=None) -> list[dict]:
    from billing.media import quote_generation
    from billing.pricing import catalogue
    from core.model_tiers import video_quality
    from video.providers.runninghub import MODEL as runninghub_h3
    from video.providers.comfyui import MODEL as comfyui_h3

    rows = getattr(getattr(config, "model_tiers", None), "video", ())
    if not rows:
        return []
    if rates is None:
        rates = catalogue()
    offered = {m["id"]: m for m in model_options(config)}
    product_video = product_presets(config) is not None
    video = []
    for row in rows:
        entry = offered.get(row.model)
        if entry is None:
            # Declared but filtered out by allowed_models after validation.
            continue
        resolutions = entry["resolutions"]
        if row.resolutions:
            resolutions = [value for value in row.resolutions if not resolutions or value in resolutions]
            if not resolutions:
                continue
        default = row.resolution or config.video_generation.default_resolution
        if resolutions and default not in resolutions:
            default = resolutions[0]
        # The per-second price beside each resolution comes from the table
        # the estimate bills against, so the picker never promises a number
        # the card then contradicts. Unpriced resolutions are simply blank.
        prices: dict[str, str] = {}
        currency = ""
        for res in resolutions:
            quote = quote_generation(row.model, res, 1.0, rates=rates)
            if quote.credits is not None:
                prices[res] = quote.snapshot["per_second"]
                currency = quote.snapshot.get("currency", currency)
        video.append({
            "tier": row.tier,
            "model": row.model,
            "label": row.label,
            "description": row.description,
            "resolutions": resolutions,
            "resolution": default,
            "prices": prices,
            "currency": currency,
            **({"qualities": {res: video_quality(res) for res in resolutions}} if product_video else {}),
            **({"replaces_models": [runninghub_h3]} if not product_video and row.tier == "fast" and row.model == comfyui_h3
               and runninghub_h3 not in offered else {}),
        })

    return video


def business_video_tiers(config, videos):
    """Expose every configured preset with the same labels as web and mobile."""
    from core.model_tiers import video_label
    presets = tier_options(config)
    offered = {row["id"]: row for row in videos}
    result = []
    for row in presets:
        if row["model"] not in offered:
            continue
        result.append({"id": row["tier"], "name": video_label(row["tier"], row.get("label", "")), "model": row["model"],
                       "resolution": row["resolution"], "resolutions": row["resolutions"],
                       "description": row["description"],
                       **({"qualities": row["qualities"]} if "qualities" in row else {}),
                       "capabilities": offered[row["model"]]})
    return result
