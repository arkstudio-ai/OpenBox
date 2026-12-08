"""The output allowance a configuration declares is the one sent.

``models[].max_tokens`` used to be able to lower the built-in per-family
allowance and never raise it, so the pinned route's declared 128,000 was sent
as 32,000. The model profile takes a declared field as it is; only an entry
that omits the field (and so carries ModelConfig's 200,000 default) falls back
to the id's allowance.
"""
import pytest

from agent.model.llm import OUTPUT_TOKEN_MAX, model_profile, request_output_tokens
from core.config import PRODUCT_CHAT_MODEL, ModelConfig, OpenBoxConfig


@pytest.fixture
def catalogue(monkeypatch):
    def install(*models, **fields):
        config = OpenBoxConfig(model=models[0].id if models else "openai/x", models=list(models), **fields)
        monkeypatch.setattr("core.config.get_config", lambda: config)
        return config
    return install


def test_configured_value_below_builtin_takes_effect(catalogue):
    catalogue(ModelConfig(id="openai/qwen3.8-flash", max_tokens=4096))
    assert model_profile("openai/qwen3.8-flash").max_output == 4096
    assert request_output_tokens("openai/qwen3.8-flash") == 4096


def test_a_declared_value_above_the_builtin_is_sent(catalogue):
    # The committed openbox.jsonc.example sets 64000 and 131072.
    catalogue(
        ModelConfig(id="openai/deepseek-v4-pro", max_tokens=64000),
        ModelConfig(id="openai/qwen3.8-max", max_tokens=131072),
    )
    assert request_output_tokens("openai/deepseek-v4-pro") == 64000
    assert request_output_tokens("openai/qwen3.8-max") == 131072


def test_the_pinned_route_sends_the_declared_tier_allowance(catalogue):
    """core/config.py declares 128,000 for the product chat tier, with or without a models[] entry."""
    catalogue()
    assert request_output_tokens(PRODUCT_CHAT_MODEL) == 128_000
    assert model_profile(PRODUCT_CHAT_MODEL).context_limit == 1_050_000
    catalogue(model_tiers={"product_chat": True})
    assert request_output_tokens(PRODUCT_CHAT_MODEL) == 128_000
    # A models[] entry overrides the tier.
    catalogue(ModelConfig(id=PRODUCT_CHAT_MODEL, max_tokens=64000))
    assert request_output_tokens(PRODUCT_CHAT_MODEL) == 64000


def test_an_allowance_nobody_declared_keeps_within_half_the_window(catalogue):
    """The tier's 128,000 or a seeded allowance takes at most half a narrower window; max_tokens is as given."""
    catalogue(ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=60_000))
    assert model_profile(PRODUCT_CHAT_MODEL).context_limit == 60_000
    assert request_output_tokens(PRODUCT_CHAT_MODEL) == 30_000
    catalogue(ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=200_000))
    assert request_output_tokens(PRODUCT_CHAT_MODEL) == 100_000
    catalogue(ModelConfig(id=PRODUCT_CHAT_MODEL, context_limit=60_000, max_tokens=50_000))
    assert request_output_tokens(PRODUCT_CHAT_MODEL) == 50_000
    catalogue(ModelConfig(id="openai/small-window", context_limit=8_192))
    assert request_output_tokens("openai/small-window") == 4_096


def test_omitted_field_default_is_not_sent(catalogue):
    catalogue(ModelConfig(id="openai/gpt-5.4"))
    assert ModelConfig(id="openai/gpt-5.4").max_tokens == 200000
    assert model_profile("openai/gpt-5.4").max_output == 128_000


def test_a_caller_allowance_is_capped_too(catalogue):
    """Compaction asks for 8,192 and the example cards for 12,000; the configured cap applied only without one."""
    from agent.model.llm import _model_request

    catalogue(ModelConfig(id="openai/qwen3.8-flash", max_tokens=4096))
    assert request_output_tokens("openai/qwen3.8-flash", None, 8192) == 4096
    assert request_output_tokens("openai/qwen3.8-flash", None, 12_000) == 4096
    assert request_output_tokens("openai/qwen3.8-flash", None, 2000) == 2000
    request = _model_request("openai/qwen3.8-flash", [], [], {}, variant=None, tool_choice=None, trace_ctx=None,
                             purpose="compaction", cache_key="", max_output_tokens=8192)
    assert request.output_tokens == 4096


def test_an_omitted_field_does_not_cap_a_caller_allowance(catalogue):
    catalogue(ModelConfig(id="openai/gpt-5.4"))
    assert request_output_tokens("openai/gpt-5.4", None, 8192) == 8192
    assert request_output_tokens("openai/other", None, 40_000) == 40_000


def test_the_thinking_budget_still_wins_over_the_cap(catalogue):
    # Anthropic requires max_tokens above thinking.budget_tokens (16,000 for high).
    catalogue(ModelConfig(id="anthropic/claude-3-7-sonnet", max_tokens=4096))
    assert request_output_tokens("anthropic/claude-3-7-sonnet", "high", 8192) == 16_000 + 8_000
    assert request_output_tokens("anthropic/claude-3-7-sonnet", "high") == 16_000 + 8_000


def test_undeclared_model_uses_builtin(catalogue):
    catalogue(ModelConfig(id="openai/qwen3.8-flash", max_tokens=1000))
    assert model_profile("openai/other").max_output == OUTPUT_TOKEN_MAX


def test_config_route_reports_the_cap_actually_sent(catalogue):
    from agent.context.compaction import get_model_context_limit
    from agent.vision import supports_vision
    from api.metadata import _chat_models

    config = catalogue(
        ModelConfig(id="openai/gpt-6.2-sol", max_tokens=4096),
        ModelConfig(id="openai/deepseek-v4-pro", max_tokens=64000),
    )
    rows = _chat_models(config, context_limit=get_model_context_limit, supports_vision=supports_vision)
    assert [row["max_tokens"] for row in rows] == [4096]
