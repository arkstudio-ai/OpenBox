"""The agent can plan against the selected media route before a paid call."""
import json
from io import BytesIO
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from core.config import OpenBoxConfig
from db.repository.preference_repo import PgPreferenceRepo
from image.request import ImageGenArgs, InputImage
from image.tools import generate
from image.tools.generate import image_gen_tool
from tests.unit.test_video_fresh_generation import _context
from video.providers import jusuanhub
from video.tools.production import video_generate_tool


@pytest.fixture
def config(monkeypatch):
    config = OpenBoxConfig(
        provider={"images": {"api_key": "never-emit-this-secret"},
                  "runninghub": {"api_key": "another-secret", "base_url": "https://private.invalid"},
                  "jusuanhub": {"api_key": "test", "base_url": "https://video.invalid"}},
        image_generation={"provider": "images", "model": "gpt-image-2",
                          "runninghub_model": "seedream-v5-pro"},
        video_generation={"model": jusuanhub.MODEL, "models": [
            {"id": jusuanhub.MODEL, "channel": "jusuanhub", "provider": "jusuanhub"}, {"id": "other-video", "channel": "sd2"}]},
    )
    monkeypatch.setattr("core.config.get_config", lambda: config)
    return config


@pytest.fixture
def forbid_paid(monkeypatch):
    # Any invocation of one of these is observable even if an entry point catches the exception.
    calls = Mock(side_effect=AssertionError("read-only request entered the paid pipeline"))
    for target in ("billing.media.precheck_compose", "image.tools.generate._fingerprint",
                   "image.tools.generate._call_provider", "image.providers.runninghub.submit_task",
                   "image.tools.generate._notify_image_failure", "light.example_gate.before",
                   "video.providers.generation.dispatch"):
        monkeypatch.setattr(target, calls)
    yield
    calls.assert_not_called()


async def test_query_and_validate_follow_the_user_selection_without_payment(config, forbid_paid, monkeypatch):
    ctx = await _context()
    async def call(channel=None, **args):
        if channel is None:
            return await image_gen_tool.execute(args, ctx)
        # Only a server caller names another channel (light/wan_remake.py passes one).
        return await generate.execute(ImageGenArgs.model_validate(args), ctx, channel=channel)

    current = await call(action="models")
    gpt, = json.loads(current.output)["models"]
    assert gpt["model"] == "gpt-image-2" and gpt["capabilities"]["max_variants"] == 4
    assert gpt["capabilities"]["transparent"] is False
    preview = await call(action="validate", prompt="A pear", n=4, size="1920x1080")
    assert preview.metadata["valid"] and preview.metadata["provider_options"]["size"] != "1920x1080"
    choices = await call(action="models", model_scope="available")
    assert [m["channel"] for m in choices.metadata["models"]] == ["default", "runninghub"]
    assert "secret" not in choices.output and "private.invalid" not in choices.output

    # The per-user channel preference was removed: a stored value no longer moves the route.
    await PgPreferenceRepo().upsert(ctx.user_id, extra={"image_generation_provider": "runninghub"})
    assert json.loads((await call(action="models")).output) == json.loads(current.output)
    current = await call("runninghub", action="models")
    rh, = current.metadata["models"]
    assert rh["model"] == "seedream-v5-pro" and rh["capabilities"]["max_variants"] == 1
    assert rh["capabilities"]["mask"] is False
    stale = await call("runninghub", action="validate", expected_model=gpt["model"], prompt="Keep the previous model")
    assert stale.metadata["failure_code"] == "image_model_changed" and stale.metadata["valid"] is False
    typo = await call(actoin="validate", prompt="A pear")
    assert typo.metadata.get("error_code") == "invalid_arguments"
    for options in ({"n": 2}, {"output_format": "webp"}, {"background": "transparent"}):
        invalid = await call("runninghub", action="validate", prompt="A pear", **options)
        assert invalid.metadata["valid"] is False, invalid.output
    preview = await call("runninghub", action="validate", prompt="A pear", size="2048x2896")
    assert preview.metadata["valid"] and preview.metadata["model"] == rh["model"]
    options = preview.metadata["provider_options"]
    assert options["width"] * options["height"] <= rh["capabilities"]["size"]["max_pixels"]

    monkeypatch.setattr("light.example_gate.before", AsyncMock(return_value=None))
    stale = await call("runninghub", expected_model=gpt["model"], prompt="Generate only with my original choice")
    assert stale.metadata["failure_code"] == "image_model_changed"

    config.provider["runninghub"].base_url = ""
    unavailable = await call("runninghub", action="models", model_scope="available")
    assert unavailable.metadata["selected_channel"] == "runninghub"
    assert unavailable.metadata["models"][0] == {"channel": "runninghub", "available": False}
    rejected = await call("runninghub", action="validate", prompt="Keep my selection")
    assert rejected.metadata["valid"] is False


async def test_preflight_checks_input_ownership_without_creating_an_asset(config, forbid_paid, monkeypatch):
    ctx = await _context()
    monkeypatch.setattr("core.oss.get_oss", lambda: object())
    result = await image_gen_tool.execute({"action": "validate", "prompt": "Edit", "input_images": ["unknown-asset"]}, ctx)
    assert result.metadata["valid"] is False and "owned by this user" in result.output


@pytest.mark.parametrize(("mode", "valid"), [("RGB", False), ("RGBA", True)])
async def test_mask_preflight_checks_owned_png_bytes(config, forbid_paid, monkeypatch, mode, valid):
    ctx = await _context()
    picture = BytesIO()
    Image.new(mode, (4, 4)).save(picture, format="PNG")
    item = InputImage("asset", "owned.png", "image/png", picture.getvalue(), "owned/asset")
    monkeypatch.setattr("core.oss.get_oss", lambda: object())
    monkeypatch.setattr("image.tools.generate._find_owned_asset", AsyncMock(return_value=item))
    monkeypatch.setattr("image.tools.generate._download_asset", AsyncMock(return_value=item))
    result = await image_gen_tool.execute({"action": "validate", "prompt": "Edit the region",
                                          "input_images": ["source"], "mask_image": "mask"}, ctx)
    assert result.metadata["valid"] is valid, result.output
    if not valid:
        assert "alpha" in result.output


async def test_video_query_narrows_to_selection_and_uses_the_execution_limits(config, forbid_paid, monkeypatch):
    ctx = await _context()
    monkeypatch.setattr("video.tools.production._session_video_model_id", AsyncMock(return_value=jusuanhub.MODEL))
    monkeypatch.setattr(jusuanhub, "MAX_PROMPT", 9)
    scoped = await video_generate_tool.execute({"action": "models", "model_scope": "selected"}, ctx)
    assert scoped.metadata["models"] == [jusuanhub.MODEL] and "other-video" not in scoped.output
    assert "prompt<=9" in scoped.output
    full = await video_generate_tool.execute({"action": "models"}, ctx)
    assert "other-video" in full.metadata["models"]
    assert "other-video" in full.metadata["unconfigured_models"]
    assert not scoped.metadata["unconfigured_models"]
    assert "duration=5-15s" in scoped.output and "duration=-1 ok" not in scoped.output
    assert "resolution" in scoped.output and "544p" in scoped.output
    options = {"action": "validate", "duration": 5, "ratio": "9:16", "resolution": "768p",
               "generate_audio": True, "watermark": False}
    short = await video_generate_tool.execute({**options, "prompt": "x" * 9}, ctx)
    assert short.metadata.get("valid") is True, short.output
    long = await video_generate_tool.execute({**options, "prompt": "x" * 10}, ctx)
    assert long.metadata.get("valid") is False and "1–9" in long.output, long.output


@pytest.mark.parametrize("scope", ["selected", "available"])
async def test_video_query_reports_when_selected_route_cannot_submit(config, forbid_paid, monkeypatch, scope):
    ctx = await _context()
    monkeypatch.setattr("video.tools.production._session_video_model_id", AsyncMock(return_value="other-video"))
    result = await video_generate_tool.execute({"action": "models", "model_scope": scope}, ctx)
    assert "other-video" in result.metadata["unconfigured_models"]
    assert "tell the user" in result.output
    assert "local rendering" in result.output
