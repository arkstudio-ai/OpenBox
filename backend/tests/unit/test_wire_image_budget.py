import base64
from io import BytesIO
from unittest.mock import Mock

import pytest
from PIL import Image

from agent.context.budget import AttemptMeasurement, RequestPrefix, measure_request
from agent.model import image_tokens, tool_payload
from core.config import ModelConfig, OpenBoxConfig, ProviderConfig
from tests.unit.test_durable_questions import state  # noqa: F401


@pytest.fixture
def config(monkeypatch):
    cfg = OpenBoxConfig(provider={"openai": ProviderConfig()})
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    return cfg


def image_url(size=(1027, 725), fmt="PNG"):
    stream = BytesIO()
    Image.new("RGB", size).save(stream, format=fmt)
    return f"data:image/{fmt.lower()};base64," + base64.b64encode(stream.getvalue()).decode()


@pytest.mark.parametrize(("model", "base", "tile"), [
    ("openai/gpt-4o", 85, 170), ("openai/gpt-5.1", 70, 140),
    ("openai/gpt-4o-mini", 2833, 5667), ("openai/gpt-4.1", 85, 170),
])
def test_actual_request_prices_dimensions_and_channel_detail(config, monkeypatch, model, base, tile):
    # Isolate the image term while using the real projection, route and budget gate.
    monkeypatch.setattr(tool_payload, "measure_proxy_tokens", lambda text: (0, "test"))
    cfg = RequestPrefix()
    uri = image_url()
    message = {"role": "user", "content": "Inspect the screenshot", "_images": [uri]}
    sized = measure_request(model, [message], cfg)
    assert sized.input_tokens == base + 6 * tile
    assert sized.estimator == f"request-image-v2/tiles-{base}-{tile}/test"

    def detail_cost(detail, uri):
        part = ({"type": "input_image", "image_url": uri, "detail": detail}
                if model == "openai/gpt-5.1" else
                {"type": "image_url", "image_url": {"url": uri, "detail": detail}})
        return measure_request(model, [{"role": "user", "content": [part]}], cfg).input_tokens

    assert detail_cost("low", uri) == base
    assert detail_cost("high", image_url((512, 512), "JPEG")) == base + tile
    assert detail_cost("high", image_url((2048, 1536), "WEBP")) == base + 4 * tile
    assert detail_cost("auto", image_url((4096, 1024))) == base + 4 * tile


def test_unknown_routes_preserve_fallback_and_memo_tracks_endpoint(config, monkeypatch):
    monkeypatch.setattr(tool_payload, "measure_proxy_tokens", lambda text: (0, "test"))
    decoder = Mock(wraps=image_tokens._decode_header)
    monkeypatch.setattr(image_tokens, "_decode_header", decoder)
    messages = [{"role": "user", "_images": [image_url()], "content": ""}]
    model = "openai/gpt-4o"
    memo = AttemptMeasurement()

    def sized(route):
        return measure_request(route, messages, RequestPrefix(), memo=memo)

    official = sized(model)
    assert official.input_tokens == 1105
    assert sized(model) is official
    config.provider["gateway"] = ProviderConfig(base_url="https://gateway.example.test/v1")
    config.models = [ModelConfig(id=model, provider="gateway")]
    assert sized(model).input_tokens == 4096
    config.models.clear()
    config.provider["openai"].options = {"model": "aliased-deployment"}
    assert sized(model).input_tokens == 4096
    for route in ("openai/gpt-6.2-sol", "openai/gpt-4o-custom", "azure/gpt-4o"):
        assert sized(route).input_tokens == 4096
    assert decoder.call_count == 1


@pytest.mark.parametrize("url", [
    "https://unreachable.invalid/screenshot.png", "data:image/png;base64,@@@@",
    "data:image/webp;base64,UklGRgAAAABXRUJQVlA4WA==", "data:image/png;base64,", None,
])
def test_missing_or_unreadable_dimensions_fall_back(config, url, monkeypatch):
    lookup = Mock(side_effect=AssertionError("The budget must never resolve a remote image"))
    monkeypatch.setattr("socket.getaddrinfo", lookup)
    meter = image_tokens.WireImageMeter(image_tokens.route_image_profile("openai/gpt-4o-mini"))
    assert meter.tokens(url, "high") == 2833 + 8 * 5667
    assert meter.tokens(image_url(), {"unsupported": True}) == 2833 + 8 * 5667
    assert meter.tokens(image_url()[:-16], "high") == 2833 + 8 * 5667
    lookup.assert_not_called()


def test_repeated_images_count_per_occurrence_with_a_bounded_header_read(config, monkeypatch):
    monkeypatch.setattr(tool_payload, "measure_proxy_tokens", lambda text: (0, "test"))
    decoder = Mock(wraps=image_tokens._decode_header)
    monkeypatch.setattr(image_tokens, "_decode_header", decoder)
    stream = BytesIO()
    Image.effect_noise((1027, 725), 128).save(stream, format="PNG")
    uri = "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode()
    assert len(uri) > 500_000
    budget = measure_request("openai/gpt-4o", [{"role": "user", "_images": [uri, uri]}], RequestPrefix())
    assert budget.input_tokens == 2 * 1105
    assert decoder.call_count == 1
    _, head, tail, _ = decoder.call_args.args
    assert (len(head), len(tail)) == (48, 20)


def test_round_down_after_short_side_resize(config):
    profile = image_tokens.route_image_profile("openai/gpt-4o")
    # 1334 × 768 / 1000 = 1024.512, which rounds down to exactly two tiles.
    assert profile.estimate((1000, 1334)) == 85 + 4 * 170
    assert profile.estimate((1000, 1335)) == 85 + 6 * 170


def test_image_rule_changes_context_admission_for_same_model_on_different_endpoint(config):
    model = "openai/gpt-4o-mini"
    config.models = [ModelConfig(id=model, context_limit=10_000, max_tokens=256)]
    messages = [{"role": "user", "content": "Inspect the screenshot", "_images": [image_url()]}]
    assert measure_request(model, messages, RequestPrefix()).under_pressure
    config.provider["openai"].base_url = "https://gateway.example.test/v1"
    assert not measure_request(model, messages, RequestPrefix()).under_pressure


@pytest.mark.parametrize(("route", "vision", "allowance", "keep_latest"), [
    ("openai/gpt-5.1", True, 10_000, False),
    ("openai/gpt-5.1", True, 14_000, True),
    ("openai/gpt-4o-mini", True, 14_000, False),
    ("openai/gpt-4o-mini", False, 10_000, True),
])
async def test_compaction_tail_reserves_only_retained_screenshots(
    state, config, monkeypatch, route, vision, allowance, keep_latest,
):
    from agent.context.compaction import create_compaction
    from models.message import FilePart
    from session.session import get_messages, save_part
    from tests.unit.test_full_history import _seed

    config.models = [ModelConfig(id=route, vision=vision)]
    ids = await _seed("s1", "u1", turns=2)
    for i in range(4):
        await save_part(FilePart(
            path=f"/tmp/screen-{i}.png", asset_id=f"screen-{i}", mime_type="image/png",
            transient=True, session_id="s1", message_id=ids[-1],
        ), is_new=True, user_id="u1")
    history = await get_messages("s1", user_id="u1")
    # Selection runs before any asset resolution. The history window keeps the
    # three newest screenshots, each with an as-yet unknown size.
    store = Mock(side_effect=AssertionError("Tail selection fetched an image"))
    monkeypatch.setattr("core.oss.get_oss", store)
    compaction = await create_compaction(
        "s1", user_id="u1", model_id=route, messages=history, preserve_tokens=allowance,
    )
    boundary = next(part for part in compaction.parts if part.type == "compaction")
    assert boundary.tail_start_id == (ids[-2] if keep_latest else None)
    store.assert_not_called()
