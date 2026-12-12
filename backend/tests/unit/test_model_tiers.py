"""Composer tier presets: what the config accepts and what /config serves."""
import pytest
from pydantic import ValidationError

from core.config import (
    ModelConfig,
    ModelTiersConfig,
    OpenBoxConfig,
    VideoGenerationConfig,
    VideoModelConfig,
)


def _config(**overrides) -> OpenBoxConfig:
    base = dict(
        model="openai/gemini-3.8-flash",
        models=[
            ModelConfig(id="openai/gemini-3.8-flash"),
            ModelConfig(id="openai/qwen3.8-max"),
            ModelConfig(id="openai/qwen3.8-flash"),
        ],
        video_generation=VideoGenerationConfig(
            model="wan3.0-video",
            default_resolution="720p",
            models=[
                VideoModelConfig(id="video-sd-1080p-pro", channel="sd2", resolutions=["1080p"]),
                VideoModelConfig(id="wan3.0-video", channel="sd2", resolutions=["480p", "720p", "1080p"]),
                VideoModelConfig(id="MiniMax-H3", channel="sd2", resolutions=["480p", "512p", "768p", "2k"]),
            ],
        ),
    )
    base.update(overrides)
    return OpenBoxConfig(**base)


GOOD_TIERS = {
    "chat": [
        {"tier": "high", "model": "openai/qwen3.8-max", "variant": "xhigh"},
        {"tier": "medium", "model": "openai/gemini-3.8-flash", "variant": "medium"},
        {"tier": "low", "model": "openai/qwen3.8-flash", "variant": "low"},
    ],
    "video": [
        {"tier": "high", "model": "video-sd-1080p-pro", "label": "高清", "description": "画质优先"},
        {"tier": "medium", "model": "wan3.0-video", "label": "标准", "resolutions": ["720p", "1080p"]},
        {"tier": "low", "model": "MiniMax-H3", "label": "省钱", "resolutions": ["512p", "768p"], "resolution": "768p"},
    ],
}


def test_ultra_video_tier_sits_above_high_and_stays_video_only():
    """The ultra tier (Seedance 2.5) is a fifth video preset; chat keeps three."""
    from api.metadata import _model_tiers
    model = VideoModelConfig(id="doubao-seedance-2-5-260628", channel="ark",
                             resolutions=["480p", "720p", "1080p"], duration_range=(4, 30),
                             wire_shape="metadata")
    config = _config()
    video = config.video_generation.model_copy(update={
        "models": [*config.video_generation.models, model],
    })
    cfg = _config(video_generation=video, model_tiers={
        **GOOD_TIERS, "video": [{
            "tier": "ultra", "model": model.id, "label": "极致", "resolution": "1080p",
        }, *GOOD_TIERS["video"]],
    })
    tiers = _model_tiers(cfg)["video"]
    assert [t["tier"] for t in tiers] == ["ultra", "high", "medium", "low"]
    assert tiers[0]["resolution"] == "1080p"
    assert tiers[0]["prices"] == {"480p": "447", "720p": "1005", "1080p": "2490"}
    with pytest.raises(ValidationError):
        _config(model_tiers={"chat": [{"tier": "ultra", "model": "openai/qwen3.8-max"}]})


def test_declared_tiers_load():
    config = _config(model_tiers=GOOD_TIERS)
    assert [t.tier for t in config.model_tiers.chat] == ["high", "medium", "low"]
    assert config.model_tiers.video[2].resolution == "768p"
    assert config.model_tiers.video[0].label == "高清"


def test_empty_is_the_default_and_means_no_tiers():
    assert _config().model_tiers == ModelTiersConfig()


def test_product_chat_presets_publish_fixed_effort_and_credit_prices():
    from agent.llm import _get_variant_kwargs
    from api.metadata import _model_tiers
    from billing import pricing

    rates = pricing.base_catalogue()
    config = _config(model_tiers={"product_chat": True, "video": GOOD_TIERS["video"]})
    served = _model_tiers(config)
    assert config.model == "openai/gpt-6.3-astra"
    assert served["product_chat"] and len(served["video"]) == len(GOOD_TIERS["video"])
    assert [(r["tier"], r["model"], r["variant"]) for r in served["chat"]] == [
        ("standard", "openai/gpt-6.3-astra", "medium"),
    ]
    assert served["chat"][0]["prices"]["output"] == "8"
    assert _get_variant_kwargs(config.model, None) == {"reasoning_effort": "medium"}
    assert rates["models"]["gemini-4-neon-xhigh"]["input"] == "3"


def test_chat_tier_must_name_a_declared_model():
    """A typo here would be a picker entry the prompt route refuses."""
    with pytest.raises(ValidationError, match="not a declared model"):
        _config(model_tiers={"chat": [{"tier": "high", "model": "openai/gpt-9"}]})


def test_video_tier_must_name_a_declared_model_and_one_of_its_resolutions():
    with pytest.raises(ValidationError, match="not a declared video model"):
        _config(model_tiers={"video": [{"tier": "high", "model": "sora-9"}]})
    with pytest.raises(ValidationError, match="which declares"):
        _config(model_tiers={"video": [{"tier": "high", "model": "video-sd-1080p-pro", "resolutions": ["480p"]}]})
    with pytest.raises(ValidationError, match="the tier offers"):
        _config(model_tiers={"video": [{"tier": "medium", "model": "wan3.0-video", "resolutions": ["720p"], "resolution": "480p"}]})


def test_video_tier_respects_allowed_models():
    video = VideoGenerationConfig(
        model="wan3.0-video",
        models=[VideoModelConfig(id="wan3.0-video", channel="sd2"), VideoModelConfig(id="MiniMax-H3", channel="sd2")],
        allowed_models=["wan3.0-video"],
    )
    with pytest.raises(ValidationError, match="allowed_models excludes"):
        _config(video_generation=video, model_tiers={"video": [{"tier": "low", "model": "MiniMax-H3"}]})


def test_a_tier_declared_twice_is_refused():
    with pytest.raises(ValidationError, match="declares a tier twice"):
        _config(model_tiers={"chat": [
            {"tier": "high", "model": "openai/qwen3.8-max"},
            {"tier": "high", "model": "openai/qwen3.8-flash"},
        ]})


def test_undeclared_video_catalogue_only_allows_the_single_default():
    video = VideoGenerationConfig(model="doubao-seedance-2-0-260128")
    ok = _config(video_generation=video, model_tiers={"video": [{"tier": "medium", "model": "doubao-seedance-2-0-260128"}]})
    assert ok.model_tiers.video[0].model == "doubao-seedance-2-0-260128"
    with pytest.raises(ValidationError, match="only 'doubao-seedance-2-0-260128' is configured"):
        _config(video_generation=video, model_tiers={"video": [{"tier": "high", "model": "wan3.0-video"}]})


def test_config_route_serves_resolved_tiers():
    from api.metadata import _model_tiers

    served = _model_tiers(_config(model_tiers=GOOD_TIERS))
    high, medium, low = served["video"]
    # One resolution declared → that is the tier, and it is priced.
    assert high["label"] == "高清" and high["description"] == "画质优先"
    assert high["resolutions"] == ["1080p"] and high["resolution"] == "1080p"
    assert high["prices"] == {"1080p": "150"} and high["currency"] == "CNY"
    # A narrowed tier keeps the deployment default when it offers it.
    assert medium["resolutions"] == ["720p", "1080p"] and medium["resolution"] == "720p"
    assert medium["prices"] == {"720p": "360", "1080p": "750"}
    # An explicit default wins over the deployment default.
    assert low["resolution"] == "768p" and low["prices"]["512p"] == "51"


def test_config_route_ignores_legacy_chat_presets():
    from api.metadata import _model_tiers

    served = _model_tiers(_config(model_tiers={"chat": [
        {"tier": "high", "model": "openai/qwen3.8-max", "variant": "high"},
    ]}))
    [tier] = served["chat"]
    assert (tier["tier"], tier["model"], tier["variant"]) == ("standard", "openai/gpt-6.3-astra", "medium")


def test_config_route_fills_the_default_resolution():
    from api.metadata import _model_tiers

    served = _model_tiers(_config(model_tiers={"video": [
        {"tier": "medium", "model": "wan3.0-video"},
    ]}))
    assert served["video"][0]["resolution"] == "720p"
    assert served["video"][0]["resolutions"] == ["480p", "720p", "1080p"]
    assert served["video"][0]["label"] == ""


def test_config_route_leaves_unpriced_resolutions_blank():
    """A resolution the rate table does not know is offered, just unpriced."""
    from api.metadata import _model_tiers

    video = VideoGenerationConfig(
        model="mystery-video",
        models=[VideoModelConfig(id="mystery-video", channel="sd2", resolutions=["720p"])],
    )
    served = _model_tiers(_config(video_generation=video, model_tiers={"video": [
        {"tier": "medium", "model": "mystery-video"},
    ]}))
    assert served["video"][0]["prices"] == {}
    assert served["video"][0]["currency"] == ""


def test_get_config_includes_tiers(monkeypatch):
    import asyncio

    from api import metadata
    from core import config as config_mod

    monkeypatch.setattr(config_mod, "_config", _config(model_tiers=GOOD_TIERS))
    payload = asyncio.run(metadata.get_config())
    assert payload["model_tiers"]["chat"][0]["model"] == "openai/gpt-6.3-astra"
    assert payload["model_tiers"]["video"][1]["resolution"] == "720p"
    assert payload["model_tiers"]["video"][1]["prices"]["1080p"] == "750"


def test_fast_video_tier_has_its_own_model_default_and_authoritative_prices():
    from api.metadata import _model_tiers
    config = _config()
    model = VideoModelConfig(id='MiniMax-H3-Max-Turbo', channel='runninghub',
                              resolutions=['480p', '768p'])
    video = config.video_generation.model_copy(update={
        'models': [*config.video_generation.models, model],
        'model': model.id, 'default_resolution': '768p',
    })
    cfg = _config(video_generation=video, model_tiers={
        **GOOD_TIERS, 'video': [*GOOD_TIERS['video'], {
            'tier': 'fast', 'model': model.id, 'label': '快速', 'resolution': '768p',
        }],
    })
    tiers = _model_tiers(cfg)['video']
    assert [t['tier'] for t in tiers] == ['high', 'medium', 'low', 'fast']
    assert tiers[-1]['resolution'] == '768p' and tiers[-1]['prices'] == {'480p': '150', '768p': '231'}
    assert cfg.video_generation.model == model.id
    # A fourth video tier must not create a fourth chat tier.
    with pytest.raises(ValidationError):
        _config(model_tiers={'chat': [{'tier': 'fast', 'model': 'openai/qwen3.8-flash'}]})


def test_product_chat_route_inherits_the_previous_routes_gateway():
    from core.config import PREVIOUS_PRODUCT_CHAT_MODELS, PRODUCT_CHAT_MODEL, OpenBoxConfig

    previous = PREVIOUS_PRODUCT_CHAT_MODELS[0]
    config = OpenBoxConfig.model_validate({
        "model": previous,
        "models": [{"id": previous, "name": "Old", "provider": "uee", "first_progress_timeout_seconds": 90}],
        "model_tiers": {"product_chat": True},
    })
    route = next(row for row in config.models if row.id == PRODUCT_CHAT_MODEL)
    assert (route.provider, route.first_progress_timeout_seconds, route.name) == ("uee", 90, None)
    assert config.model == PRODUCT_CHAT_MODEL
