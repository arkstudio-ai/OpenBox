"""Clients receive the effective compaction ceiling, not a guessed percentage."""
import pytest

from api.metadata import get_config
from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT, ModelConfig, OpenBoxConfig


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved, expected", [(None, 80000), (50000, 50000)])
async def test_config_advertises_context_and_reasoning_output_ceiling(monkeypatch, reserved, expected):
    cfg = OpenBoxConfig(model=PRODUCT_CHAT_MODEL, models=[
        ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=100000, max_tokens=20000),
    ])
    cfg.compaction.reserved = reserved
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    result = await get_config()
    model = result["models"][0]
    assert (model["id"], model["max_tokens"]) == (PRODUCT_CHAT_MODEL, 20000)
    assert model["context_limit"] == 100000
    assert model["compaction"]["enabled"] is True
    assert model["compaction"]["threshold"] == expected
    assert model["compaction"]["variants"] == {PRODUCT_CHAT_VARIANT: expected}


async def test_fixed_model_uses_product_window_when_registry_omits_optional_limits(monkeypatch):
    cfg = OpenBoxConfig(models=[ModelConfig(id=PRODUCT_CHAT_MODEL)])
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    [model] = (await get_config())["models"]
    assert (model["context_limit"], model["max_tokens"]) == (1_050_000, 128_000)
    assert model["compaction"]["threshold"] == 840_000


async def test_fixed_model_with_shorter_configured_window_leaves_input_room(monkeypatch):
    cfg = OpenBoxConfig(models=[ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=20_000)])
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    [model] = (await get_config())["models"]
    assert (model["context_limit"], model["max_tokens"]) == (20_000, 10_000)
    assert model["compaction"]["threshold"] == 10_000


@pytest.mark.asyncio
async def test_config_does_not_advertise_auto_compaction_when_disabled(monkeypatch):
    cfg = OpenBoxConfig(model="openai/gpt-5")
    cfg.compaction.auto = False
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    result = await get_config()
    assert result["models"][0]["compaction"] == {
        "enabled": False, "threshold": None, "variants": {},
    }
