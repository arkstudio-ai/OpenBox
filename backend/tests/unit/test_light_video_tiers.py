"""Video tiers preserve the selected upstream model and the templates' frames."""
from types import SimpleNamespace

import pytest

from core.config import OpenBoxConfig
from light import silk_road, soda_story, video_tiers
from light.reference_plan import Shot
from tool import video_production, video_providers


@pytest.fixture
def tier_config(monkeypatch):
    config = OpenBoxConfig.model_validate({
        "provider": {
            "test": {"api_key": "test-only", "base_url": "https://video.invalid",
                     "options": {"wire_format": "bossip_videos"}},
        },
        "video_generation": {
            "provider": "test",
            "channel_providers": {"runninghub": "test", "dashscope": "test"},
            "models": [
                {"id": video_tiers.TURBO, "channel": "runninghub", "resolutions": ["480p", "768p"],
                 "duration_range": [5, 15], "supports_first_last_frame": True},
                {"id": "wan3.0-video", "channel": "dashscope", "resolutions": ["720p"],
                 "duration_range": [2, 30], "supports_first_last_frame": True},
                {"id": video_tiers.SEEDANCE, "channel": "ark", "wire_shape": "metadata",
                 "resolutions": ["1080p"], "duration_range": [4, 15]},
            ],
        },
    })
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr(video_tiers, "get_config", lambda: config)
    return config


@pytest.mark.parametrize("tier,model,resolution,min_duration,audio", [
    ("fast", "MiniMax-H3-Max-Turbo", "768p", 5, True),
    ("medium", "wan3.0-video", "720p", 2, False),
    ("high", "doubao-seedance-2-0-260128", "1080p", 4, False),
])
def test_both_templates_respect_the_chosen_tier(monkeypatch, tier_config, tier, model, resolution, min_duration, audio):
    assert video_tiers.available_tiers() == ["fast", "medium", "high"]
    assert video_tiers.resolve_tier(tier) == (model, resolution)
    shot = Shot(scene="餐馆", frame="空桌", action="把菜摆上桌", seconds=3)
    soda = soda_story.shot_request("soda", 1, shot, "head", model=model, resolution=resolution)
    monkeypatch.setattr(silk_road, "animate_endpoints", lambda *_: "在同一机位拍一小段动作")
    silk = silk_road.framed_shot_request(
        "silk", 9, SimpleNamespace(world=None),
        {"first_frame": "head", "last_frame": "tail"}, model=model, resolution=resolution,
    )
    assert (silk.duration, silk.generate_audio, silk.ratio) == (min_duration, audio, "adaptive")
    cuts = [
        {"source": f"asset_{index}", "duration_sec": max(12 if index < 8 else min_duration, 2) + .16,
         "frame_anchored": True}
        for index in range(1, 10)
    ]
    timeline = silk_road.cut_specs(cuts, "asset_black")
    assert timeline and all(0.25 <= section.speed <= 4 for section in timeline)
    for request in (soda, silk):
        assert (request.model, request.resolution) == (model, resolution)
        route = video_providers.resolve_route(model, tier_config)
        roles = tuple(item.role for item in request.input_assets)
        video_providers.validate_request(
            route, resolution=resolution, ratio=request.ratio, duration=request.duration,
            generate_audio=request.generate_audio, input_mimes=["image/jpeg"] * len(roles),
            declared=video_providers.declared_model(model, tier_config), roles=roles, prompt=request.prompt,
        )
    if tier == "high":
        width, height = silk_road.frame_size(model)
        assert 0.4 <= width / height <= 2.5
        route = video_providers.resolve_route(model, tier_config)
        payload = video_production._bossip_video_payload(route, {
            "resolution": resolution, "ratio": "adaptive", "duration": silk.duration,
            "content": [{"type": "text", "text": silk.prompt}, *[
                {"type": "image_url", "image_url": {"url": f"https://example.invalid/{role}.jpg"}, "role": role}
                for role in ("first_frame", "last_frame")
            ]],
        })
        assert payload["model"] == model
        assert [item["role"] for item in payload["metadata"]["content"]] == ["first_frame", "last_frame"]


def test_an_unavailable_model_cannot_be_substituted(tier_config):
    tier_config.video_generation.allowed_models = ["wan3.0-video"]
    assert video_tiers.available_tiers() == ["medium"]
    with pytest.raises(video_tiers.LightError) as error:
        video_tiers.resolve_tier("high")
    assert error.value.code == "LIGHT_VIDEO_TIER_UNAVAILABLE"


def test_the_fast_tier_prefers_the_metaso_route_when_it_is_declared(monkeypatch, tier_config):
    from api.metadata import _model_tiers
    from tool.video_jusuanhub import METASO_MODEL, result_url, validate
    from tool.video_providers import VideoRequestError
    from video.minimax_h3 import guidance

    data = tier_config.model_dump()
    data["model_tiers"]["product_video"] = True
    cloud = {"channel": "jusuanhub", "provider": "test", "supports_first_last_frame": True, "ratios": ["9:16", "16:9"]}
    data["video_generation"]["models"].extend([
        {"id": video_tiers.COMFYUI_H3, "channel": "comfyui", "provider": "test",
         "resolutions": ["480p", "720p"], "supports_first_last_frame": True},
        {"id": video_tiers.JUSUANHUB_H3, "resolutions": ["768p", "1080p"], **cloud},
    ])
    without = OpenBoxConfig.model_validate(data)
    fast = next(row for row in without.model_tiers.video if row.tier == "fast")
    assert (fast.model, fast.resolutions) == (video_tiers.JUSUANHUB_H3, ["768p"])  # no metaso: the next route

    data["video_generation"]["models"].append({"id": METASO_MODEL, "resolutions": ["480p", "768p", "1080p", "2k"], **cloud})
    data["video_generation"]["hidden_models"] = [video_tiers.COMFYUI_H3]  # gw2: the pool is retired
    config = OpenBoxConfig.model_validate(data)
    monkeypatch.setattr("core.config.get_config", lambda: config)
    low, fast = _model_tiers(config)["video"][:2]
    assert (low["label"], low["model"], low["resolution"]) == ("省钱档", video_tiers.JUSUANHUB_H3, "768p")
    assert low["qualities"] == {"768p": "standard", "1080p": "hd"} and low["prices"] == {"768p": "30", "1080p": "90"}
    assert "models_by_resolution" not in low
    assert (fast["label"], fast["model"], fast["resolution"]) == ("快速档", METASO_MODEL, "1080p")
    assert fast["qualities"] == {"768p": "standard", "1080p": "hd", "2k": "uhd"}
    assert fast["prices"] == {"768p": "45", "1080p": "105", "2k": "300"}
    assert video_tiers.COMFYUI_H3 in config.video_generation.hidden_models
    assert video_tiers.resolve_tier("fast", config=config) == (METASO_MODEL, "1080p")
    assert video_tiers.resolve_tier("fast", "2k", config=config) == (METASO_MODEL, "2k")
    assert video_tiers.resolve_tier("low", "1080p", config=config) == (video_tiers.JUSUANHUB_H3, "1080p")
    assert video_tiers.saved_selection(config, {"video_tier": "fast", "video_resolution": "1080p"}, None, None) == ("fast", "1080p")

    take = dict(ratio="9:16", generate_audio=True, watermark=False, input_mimes=[], roles=(), prompt="x")
    for resolution, seconds in (("480p", 4), ("1080p", 30), ("2k", 15)):
        validate(resolution=resolution, duration=seconds, model=METASO_MODEL, **take)
    for model, resolution, seconds in ((METASO_MODEL, "2k", 16), (METASO_MODEL, "768p", 31), (METASO_MODEL, "544p", 5),
                                       (video_tiers.JUSUANHUB_H3, "768p", 4), (video_tiers.JUSUANHUB_H3, "2k", 5)):
        with pytest.raises(VideoRequestError):
            validate(resolution=resolution, duration=seconds, model=model, **take)
    assert 'channel="cloud"' in guidance(METASO_MODEL)

    base = "https://metaso.cn/api/minimax"
    served = "https://files.metaso.cn/api/minimax/v2/video_generation/1/content?sig=x"
    assert result_url({"content": {"url": served}}, base) == served
    for url in ("https://evilmetaso.cn/a.mp4", "http://files.metaso.cn/a.mp4", "https://files.metaso.cn:8443/a.mp4"):
        with pytest.raises(VideoRequestError):
            result_url({"content": {"url": url}}, base)


def test_product_choices_are_shared_by_chat_and_guided_entries(monkeypatch, tier_config):
    from api.metadata import _model_tiers, _video_models
    from api.v1.quality import resolve_quality
    from assistant.model_choices import business_video_tiers, default_video_choice, resolve_video_tier
    from core.model_tiers import resolve_video_model_for_quality
    from light.production import _select_remake_model
    from tool.video_model_card import VideoChoice, default_choice, describe

    data = tier_config.model_dump()
    data["model_tiers"]["product_video"] = True
    models = data["video_generation"]["models"]
    models[1]["resolutions"] = ["480p", "720p", "1080p"]
    models.extend([
        {"id": video_tiers.COMFYUI_H3, "channel": "comfyui", "provider": "test",
         "resolutions": ["480p", "720p"], "supports_first_last_frame": True},
        {"id": video_tiers.JUSUANHUB_H3, "channel": "jusuanhub", "provider": "test",
         "resolutions": ["544p", "768p", "1080p"], "supports_first_last_frame": True},
    ])
    config = OpenBoxConfig.model_validate(data)
    monkeypatch.setattr("core.config.get_config", lambda: config)
    options = _model_tiers(config)["video"]
    assert [(item["label"], item["qualities"], item["prices"]) for item in options] == [
        ("省钱档", {"720p": "standard", "1080p": "hd"}, {"720p": "135", "1080p": "90"}),
        ("快速档", {"768p": "standard"}, {"768p": "30"}),
        ("质量档", {"720p": "standard", "1080p": "hd"}, {"720p": "360", "1080p": "750"}),
    ]
    offered = video_tiers.available_tiers(config)
    assert offered == ["low", "fast", "high"]
    assert video_tiers.option_rows(config, offered)["video_tier_options"] == options
    assert [item["name"] for item in _video_models(config)] == ["省钱档", "快速档", "质量档"]
    assert _video_models(config)[1]["resolutions"] == ["768p", "1080p"]
    inventory = {"video_tiers": business_video_tiers(config, _video_models(config)),
                 "default_video": config.video_generation.model,
                 "default_video_resolution": config.video_generation.default_resolution}
    assert default_choice(config) == VideoChoice(video_tiers.JUSUANHUB_H3, "768p")
    assert default_video_choice(inventory)["video_tier"] == "fast"
    assert resolve_quality("low", config, "1080p") == (video_tiers.JUSUANHUB_H3, "1080p")
    assert resolve_video_model_for_quality(config, video_tiers.COMFYUI_H3, "1080p") == video_tiers.JUSUANHUB_H3
    assert resolve_video_model_for_quality(config, video_tiers.COMFYUI_H3, "720p") == video_tiers.COMFYUI_H3
    for template in ("", "gallery_wishes", "silk_road"):
        available = video_tiers.available_tiers(config, template=template)
        assert video_tiers.default_selection(config, available, template=template) == ("fast", "768p")
        assert video_tiers.saved_selection(config, {"template": template}, None, None) == ("fast", "768p")
        session = SimpleNamespace(light_entry="video", video_model=None, video_resolution=None)
        _select_remake_model(session, {"template": template})
        assert (session.video_model, session.video_resolution) == (video_tiers.JUSUANHUB_H3, "768p")
    assert video_tiers.saved_selection(config, {}, video_tiers.JUSUANHUB_H3, "1080p") == ("low", "1080p")
    assert video_tiers.saved_selection(config, {}, "wan3.0-video", "1080p") == ("high", "1080p")
    old_card = {"video_tier": "fast", "video_tier_confirmed": True,
                "video_model": video_tiers.JUSUANHUB_H3, "video_resolution": "1080p"}
    resolve_video_tier(old_card, {**inventory, "product_video": True})
    assert old_card["video_tier"] == "low" and old_card["video_model"] == video_tiers.JUSUANHUB_H3
    for row in options:
        for resolution in row["resolutions"]:
            model = row.get("models_by_resolution", {}).get(resolution, row["model"])
            assert video_tiers.resolve_tier(row["tier"], resolution, config=config) == (model, resolution)
            chosen = {"video_tier": row["tier"], "video_tier_confirmed": True, "video_resolution": resolution}
            resolve_video_tier(chosen, inventory)
            assert chosen["video_model"] == model
    card = describe(config, VideoChoice(video_tiers.JUSUANHUB_H3, "1080p"))
    assert (card["tier_label"], card["quality_label"], card["per_second"]) == ("省钱档", "高清", "90")
    for tier, resolution in [("low", "480p"), ("fast", "1080p"), ("high", "480p"), ("medium", "1080p")]:
        with pytest.raises(video_tiers.LightError):
            video_tiers.resolve_tier(tier, resolution, config=config)
