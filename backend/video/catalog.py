"""Public video models, resolutions, tier labels and prices across product surfaces."""


def product_presets(config):
    """None for open model selection, including configurations without tier presets."""
    tiers = getattr(config, "model_tiers", None)
    return tiers.video if getattr(tiers, "product_video", False) else None


def model_options(config) -> list[dict]:
    """Selectable video models for the composer picker.

    Declared entries are authoritative. When a deployment declares none, the
    single configured default is still returned so the picker always has
    something real to show rather than an empty menu.
    """
    from video.providers.router import selectable_video_models

    settings = config.video_generation
    presets = product_presets(config)
    if presets is not None:
        models = {model.id: model for model in selectable_video_models(settings)}
        return [
            {"id": row.model, "name": row.label, "channel": models[row.model].channel,
             "tier": row.label, "resolutions": list(row.resolutions),
             "max_duration_seconds": models[row.model].max_duration_seconds}
            for row in presets if row.model in models
        ]
    if not settings.models:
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
    return [
        {
            "id": m.id,
            "name": m.name or m.id,
            "channel": m.channel,
            "tier": m.tier,
            "resolutions": list(m.resolutions or []),
            "max_duration_seconds": m.max_duration_seconds,
        }
        for m in selectable_video_models(settings)
    ]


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
        resolutions = list(row.resolutions or entry.get("resolutions") or [])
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
