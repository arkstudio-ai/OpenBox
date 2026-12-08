"""Clients receive the effective compaction ceiling, not a guessed percentage."""
import pytest

from api.metadata import get_config
from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT, ModelConfig, OpenBoxConfig


@pytest.mark.asyncio
@pytest.mark.parametrize("reserved, expected", [(None, 80000), (50000, 50000)])
async def test_config_advertises_context_and_reasoning_output_ceiling(monkeypatch, reserved, expected):
    # Clients see only the pinned product chat route and its one variant.
    cfg = OpenBoxConfig(model=PRODUCT_CHAT_MODEL, models=[
        ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=100000),
    ])
    cfg.compaction.reserved = reserved
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    monkeypatch.setattr("agent.model.llm.request_output_tokens",
                        lambda model, variant=None: 64000 if variant == PRODUCT_CHAT_VARIANT else 8192)
    result = await get_config()
    model = result["models"][0]
    assert model["id"] == PRODUCT_CHAT_MODEL
    assert model["context_limit"] == 100000
    assert model["compaction"]["enabled"] is True
    assert model["compaction"]["threshold"] == expected
    assert model["compaction"]["variants"] == {PRODUCT_CHAT_VARIANT: 36000}


@pytest.mark.asyncio
async def test_config_does_not_advertise_auto_compaction_when_disabled(monkeypatch):
    cfg = OpenBoxConfig(model="openai/gpt-5")
    cfg.compaction.auto = False
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    result = await get_config()
    assert result["models"][0]["compaction"] == {
        "enabled": False, "threshold": None, "variants": {},
    }
