"""What a model id says about its route when configuration is silent: ``seed_profile``.

``agent.model.profile`` builds each model's profile from what configuration
declares; ``seed_profile`` fills every field it does not declare from rules
keyed on the model id, and logs once per model which fields it filled. Every
name-based rule of the model layer lives here: the transport and model
family, the context window, the output allowance, the reasoning tiers and how
each reaches the wire, image input, prompt caching, the prompt family, the
preferred editor and the image token rule. The channel is the exception: no
rule reads it from the id, a route that declares none uses Chat Completions.

Pure: no I/O, no configuration, no provider calls.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from agent.model.image_tokens import TileProfile
from agent.model.profile import FAST_TIERS, ModelProfile, ReasoningProfile, within_window
from core.config import PRODUCT_CHAT_EFFORTS, PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT
from core.log import create_logger

log = create_logger("agent.llm")

OUTPUT_TOKEN_MAX = 32000  # Fallback for unknown models
#: Room left for the visible answer once a thinking budget is reserved out of
#: the same allowance. Anthropic requires max_tokens > thinking.budget_tokens.
THINKING_OUTPUT_RESERVE = 8000
#: The adapter of a route that declares none: Chat Completions through LiteLLM.
DEFAULT_CHANNEL = "litellm"
#: Models already told which fields were seeded.
_SEEDED: set[str] = set()


def seed_profile(model_id: str, declared: Mapping[str, Any] | None = None) -> ModelProfile:
    """``model_id``'s profile: the ``declared`` fields as given, every other one from the id."""
    fields = dict(declared or {})
    channel = fields.setdefault("channel", DEFAULT_CHANNEL)
    rules = _rules(model_id)
    reasoning = fields.setdefault("reasoning", rules["reasoning"])
    derived = {
        "cache_mode": "markers" if rules["cache_markers"] else (
            "key" if channel == "responses" or rules["openai_compatible"] else "none"),
        "tool_dialect": "responses" if channel == "responses" else "litellm",
        "slow": reasoning.default_variant not in FAST_TIERS,
    }
    seeded = [name for name in (*_FROM_ID, *derived) if name not in fields]
    for name in seeded:
        fields[name] = derived[name] if name in derived else rules[name]
    if "max_output" in seeded:
        fields["max_output"] = within_window(fields["max_output"], fields["context_limit"])
    seeded.extend(name for name in ("channel", "reasoning") if name not in (declared or {}))
    if seeded and model_id and model_id not in _SEEDED:
        _SEEDED.add(model_id)
        log.info("model %s: %s seeded from the model id; declare them in models[] to fix them",
                 model_id, ", ".join(sorted(seeded)))
    return ModelProfile(model_id=model_id, declared=frozenset(declared or ()), **fields)


#: Profile fields read from the id alone (besides ``reasoning``).
_FROM_ID = ("context_limit", "max_output", "vision", "prompt_family", "prefers_patch", "image_token_rule",
            "openai_compatible", "reasoning_in_extra_body")


@lru_cache(maxsize=512)
def _rules(model_id: str) -> dict[str, Any]:
    provider = _detect_provider(model_id)
    family = _model_family(model_id)
    lowered = model_id.lower()
    return {
        "context_limit": _heuristic_context_limit(model_id),
        "max_output": _builtin_max_output_tokens(model_id),
        "reasoning": _seed_reasoning(model_id, provider, family),
        "vision": _seed_vision(lowered),
        "prompt_family": _prompt_family(lowered),
        "prefers_patch": any(name in lowered for name in ("codex", "gpt-5", "trinity")),
        "image_token_rule": _OPENAI_TILES.get(model_id),
        "openai_compatible": provider == "openai",
        "reasoning_in_extra_body": provider == "openai" or family == "deepseek",
        "cache_markers": prompt_cache_markers(model_id),
    }


# -- Families --------------------------------------------------------------------

def _detect_provider(model_id: str) -> str:
    """Detect the LLM provider from model_id prefix.

    Returns 'openai', 'anthropic', 'gemini', 'deepseek', etc.
    For models accessed via OpenAI-compatible proxy (openai/claude-*),
    returns 'openai' so we use OpenAI-compatible parameters.
    """
    prefix = model_id.split("/")[0].lower() if "/" in model_id else ""
    if prefix in ("openai", "azure"):
        return "openai"
    if prefix in ("anthropic",):
        return "anthropic"
    if prefix in ("gemini", "google", "vertex_ai", "vertexai"):
        return "gemini"
    if prefix in ("deepseek",):
        return "deepseek"
    # No prefix — infer from model name
    model_lower = model_id.lower()
    if "claude" in model_lower:
        return "anthropic"
    if "gpt" in model_lower or "o1" in model_lower or "o3" in model_lower:
        return "openai"
    if "gemini" in model_lower:
        return "gemini"
    if "deepseek" in model_lower:
        return "deepseek"
    return "unknown"


def _bare_model_id(model_id: str) -> str:
    """Strip only the transport prefix from a configured model id."""

    return model_id.split("/", 1)[1].lower() if "/" in model_id else model_id.lower()


def _model_family(model_id: str) -> str:
    """Return model family independently of its transport/provider prefix."""

    model = _bare_model_id(model_id)
    if "deepseek" in model:
        return "deepseek"
    if "claude" in model or any(name in model for name in ("opus-", "sonnet-")):
        return "claude"
    if "gemini" in model:
        return "gemini"
    if "qwen" in model:
        return "qwen"
    if re.search(r"(?:^|[-_.])gpt[-_.]?5(?:[-_.]|$)", model):
        return "gpt5"
    if re.search(r"(?:^|[-_.])o[134](?:[-_.]|$)", model):
        return "openai-reasoning"
    return ""


def prompt_cache_markers(model_id: str) -> bool:
    """Whether the route takes ``cache_control`` markers on messages.

    The explicit transport slot decides (``anthropic/``, ``bedrock/``); only a
    bare id falls back to its name. ``openai/claude-*`` goes through an
    OpenAI-compatible gateway, whose cache affinity is the request key.
    """
    lowered = model_id.lower()
    prefix = lowered.split("/", 1)[0] if "/" in lowered else ""
    if prefix:
        return prefix in {"anthropic", "bedrock"}
    return "claude" in lowered


# -- Context window and output allowance --------------------------------------------

#: Ordered (substrings, limit) rules — first match wins, so the narrower id
#: must come first: "gpt-5.4-mini" also contains "gpt-5.4", and matching the
#: wrong one would hand a 400k model a 1M budget and overflow every long run.
_CONTEXT_RULES: tuple[tuple[tuple[str, ...], int], ...] = (
    # GPT-5 is quoted with a much larger window direct from OpenAI, but the
    # gateways people actually route through — Codex-backed ones in
    # particular — cap it at 256k, and a deployment here was measured at
    # exactly that. Guessing high is the failure that hurts, so the default
    # matches the smaller real-world number and config raises it.
    (("gpt-5",), 256_000),
    (("gpt-4o", "o1", "o3"), 128_000),
    # Claude: the 4.5-era Haiku is the one that stayed at 200k.
    (("haiku-4-5", "haiku-4.5", "haiku-3", "claude-3"), 200_000),
    (("opus-5", "sonnet-5", "fable-5", "opus-4-8", "opus-4.8", "opus-4-7", "opus-4.7",
      "opus-4-6", "opus-4.6", "sonnet-4-6", "sonnet-4.6"), 1_000_000),
    (("claude",), 200_000),
    # DeepSeek V4 raised the whole line to 1M; the retiring legacy ids did not.
    (("deepseek-v4", "deepseek-v5"), 1_000_000),
    (("deepseek",), 128_000),
    (("gemini",), 1_000_000),
)


def _heuristic_context_limit(model_id: str) -> int:
    """Best guess at a context window from the model id alone.

    Only reached for models the config does not describe — a subagent override,
    or a fresh install running off the example config. Guessing too high is the
    dangerous direction: compaction never fires and the provider rejects the
    request outright, so unknown models get the conservative 200k.
    """
    lowered = model_id.lower()
    for names, limit in _CONTEXT_RULES:
        if any(name in lowered for name in names):
            return limit
    return 200_000


#: Built-in output allowance by id substring, first match wins.
#: GPT-5.4 / GPT-5.2 / GPT-5 Pro: 128K output tokens. GPT-5 family: 64K.
_OUTPUT_RULES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("gpt-5.4", "gpt-5.2", "gpt-5-pro"), 128_000),
    (("gpt-5",), 64_000),
)


def _builtin_max_output_tokens(model_id: str) -> int:
    """Built-in per-family output allowance; other models get 32K."""
    model_lower = model_id.lower()
    for names, limit in _OUTPUT_RULES:
        if any(name in model_lower for name in names):
            return limit
    return OUTPUT_TOKEN_MAX


# -- Image input -----------------------------------------------------------------

#: Families that are text-only regardless of how modern they are. DeepSeek
#: ships vision as separate `-vision-*` models rather than as a capability of
#: the base one, so the base ids must be excluded by name.
_TEXT_ONLY_FAMILIES = ("deepseek", "qwq", "o1-mini")
#: Substrings that re-enable vision inside an otherwise text-only family.
_VISION_MARKERS = ("vision", "-vl", "multimodal")


def _seed_vision(lowered: str) -> bool:
    """Unknown models are assumed to be multimodal (``agent.vision`` says why)."""
    if any(marker in lowered for marker in _VISION_MARKERS):
        return True
    return not any(family in lowered for family in _TEXT_ONLY_FAMILIES)


# OpenAI Images and vision, "Tile-based image tokenization"
# https://developers.openai.com/api/docs/guides/images-vision#tile-based-image-tokenization
_OPENAI_TILES = {
    "openai/gpt-4o": TileProfile(85, 170),
    "openai/gpt-4.1": TileProfile(85, 170),
    "openai/gpt-4o-mini": TileProfile(2833, 5667),
    "openai/gpt-5.1": TileProfile(70, 140),
}


# -- Prompt family and editor ------------------------------------------------------

def _prompt_family(lowered: str) -> str:
    """The per-family system prompt, routed as opencode's system.ts does.

    gpt-5 / codex → codex; gpt-* / o1 / o3 → openai (beast); gemini-* →
    gemini; claude* → anthropic; trinity → trinity; anything else (Qwen,
    DeepSeek, Kimi, GLM, MiniMax and unknown models) → qwen.
    """
    if "gpt-5" in lowered or "codex" in lowered:
        return "codex"
    if any(x in lowered for x in ("gpt-", "o1", "o3")):
        return "openai"
    if "gemini" in lowered:
        return "gemini"
    if "claude" in lowered:
        return "anthropic"
    if "trinity" in lowered:
        return "trinity"
    return "qwen"


# -- Reasoning ---------------------------------------------------------------------

_PRODUCT_CHAT_NAME = PRODUCT_CHAT_MODEL.split("/", 1)[1]
_COMMON_REASONING_VARIANTS = ("low", "medium", "high")
_NO_REASONING = ReasoningProfile()

#: Claude routes with native adaptive thinking (Anthropic ``output_config``).
_ADAPTIVE_CLAUDE = (
    "opus-4-6", "opus-4.6", "sonnet-4-6", "sonnet-4.6",
    "opus-4-7", "opus-4.7", "sonnet-4-7", "sonnet-4.7",
    "opus-5", "sonnet-5",
)


def _adaptive_claude(model: str) -> bool:
    return any(name in model for name in _ADAPTIVE_CLAUDE)


def pinned_reasoning(variant: str) -> ReasoningProfile:
    """A product tier's reasoning: the one ``variant``, and ``low`` to inspect a picture.

    The wire lists every effort the product chat model honours, so a chat
    route can lift the pin (``ReasoningProfile.unpinned``).
    """
    return ReasoningProfile((variant,), variant, {value: {"reasoning_effort": value} for value in PRODUCT_CHAT_EFFORTS},
                            vision_variant="low", pinned=True)


def _seed_reasoning(model_id: str, provider: str, family: str) -> ReasoningProfile:
    tiers = _reasoning_tiers(model_id, provider, family)
    if tiers.pinned or not tiers.variants:
        return tiers
    vision = next((value for value in ("none", "off", "low") if value in tiers.variants), None)
    wire = {variant: _reasoning_kwargs(model_id, provider, family, variant) for variant in tiers.variants}
    return ReasoningProfile(tiers.variants, tiers.default_variant, wire, vision_variant=vision)


def _reasoning_tiers(model_id: str, provider: str, family: str) -> ReasoningProfile:
    """The ordered, selectable reasoning controls the id implies.

    The family is derived after removing a transport prefix.  Deployments use
    ids such as ``openai/deepseek-v4-flash`` and
    ``openai/claude-opus-5``; treating ``openai`` as the family would expose
    GPT-only values that those upstream models reject.
    """

    model = _bare_model_id(model_id)

    if model == _PRODUCT_CHAT_NAME:
        return pinned_reasoning(PRODUCT_CHAT_VARIANT)

    if provider == "openai":
        if model == "gemini-4-neon-xhigh":
            return ReasoningProfile(("xhigh",), "xhigh")
        if model == "gemini-4-carbon-high":
            return ReasoningProfile(("high",), "high")
        if model == "gemini-3.8-flash-tiered":
            return _NO_REASONING

    if family == "deepseek":
        # DeepSeek's direct adapter owns these ids. `off` is intentionally not
        # rewritten to OpenAI's `none`; it disables thinking instead of being
        # sent as a reasoning_effort value.
        return ReasoningProfile(("off", "low", "high", "max"), "high")

    if family == "claude":
        # OpenAI-compatible gateways expose the harmonized three-level knob.
        # Native adaptive-thinking routes use Anthropic's low/medium/high
        # output_config. Older fixed-budget routes can additionally express a
        # max tier without asking LiteLLM to translate it.
        variants = (
            _COMMON_REASONING_VARIANTS
            if provider == "openai" or _adaptive_claude(model)
            else (*_COMMON_REASONING_VARIANTS, "max")
        )
        return ReasoningProfile(variants, "medium")

    if family == "gemini":
        return ReasoningProfile(_COMMON_REASONING_VARIANTS, "medium")

    if family == "qwen":
        # DashScope's Qwen 3.8 Max/Flash routes expose three distinct effort
        # tiers. ``none`` is the OpenAI-compatible spelling for disabling
        # thinking; aliases such as high/max only collapse to xhigh upstream,
        # so they are deliberately not duplicated in the picker.
        if model.startswith(("qwen3.8-max", "qwen3.8-flash")):
            return ReasoningProfile(("none", "low", "medium", "xhigh"), "xhigh")
        return _NO_REASONING

    if family == "openai-reasoning":
        if "deep-research" in model:
            return ReasoningProfile(("medium",), "medium")
        return ReasoningProfile(_COMMON_REASONING_VARIANTS, "medium")

    if family != "gpt5":
        return _NO_REASONING

    if "-chat" in model:
        match = re.search(r"gpt[-_.]?5[.-](\d+)", model)
        return ReasoningProfile(("medium",), "medium") if match else _NO_REASONING

    version_match = re.search(r"gpt[-_.]?5[.-](\d+)", model)
    version = int(version_match.group(1)) if version_match else None
    if "-pro" in model or ".pro" in model:
        if version is not None and version >= 2:
            return ReasoningProfile(("medium", "high", "xhigh"), "medium")
        return ReasoningProfile(("high",), "high")

    # Codex-hosted aliases have an explicit effort default and do not expose a
    # no-reasoning tier even when their numeric family is newer.
    if any(alias in model for alias in ("-luna", "-terra", "-sol")):
        default = "low" if "-sol" in model else "medium"
        return ReasoningProfile(("low", "medium", "high", "xhigh"), default)
    if version is not None and version >= 2:
        return ReasoningProfile(("none", "low", "medium", "high", "xhigh"), "none")
    if version == 1:
        return ReasoningProfile(("none", "low", "medium", "high"), "none")
    return ReasoningProfile(("minimal", "low", "medium", "high"), "medium")


def _reasoning_kwargs(model_id: str, provider: str, family: str, variant: str) -> dict:
    """Lower one of the id's reasoning tiers to provider request parameters."""

    model = _bare_model_id(model_id)

    if provider == "openai" and model in {"gemini-4-neon-xhigh", "gemini-4-carbon-high"}:
        return {}

    if family == "deepseek":
        if variant == "off":
            return {"thinking": {"type": "disabled"}}
        return {
            "thinking": {"type": "enabled"},
            "reasoning_effort": variant,
        }

    if family == "gemini":
        budget = {"low": 4096, "medium": 16000, "high": 24576}[variant]
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}

    if family == "qwen":
        # This is a non-standard DashScope field and must remain flat in the
        # OpenAI-compatible request body (the caller routes it via extra_body).
        return {"reasoning_effort": variant}

    if family == "claude":
        if provider == "openai":
            return {"reasoning_effort": variant}
        if _adaptive_claude(model):
            return {
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": variant},
            }
        budget = {"low": 1024, "medium": 10000, "high": 16000, "max": 32000}[variant]
        return {"thinking": {"type": "enabled", "budget_tokens": budget}}

    if family in ("gpt5", "openai-reasoning"):
        return {"reasoning_effort": variant}

    return {}
