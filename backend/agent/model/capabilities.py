"""What a configured model can do: the model capability table.

Every name-based decision the model layer makes about a model id lives here,
once: the transport family, the model family, which adapter sends the request,
the output allowance, the reasoning controls and how they reach the wire, and
how prompt caching is expressed. ``model_capabilities`` resolves them into one
``ModelCapabilities`` record that the facade (``agent.llm``) attaches to each
request, so an adapter reads a field instead of matching the model name again.

Declarations win over the built-in rules: ``models[].context_limit`` sets the
context window and ``models[].vision`` the image input, and the limits a
product tier declares (``core.config.declared_model_limits``) replace the
guess from the id. ``models[].max_tokens`` only lowers the output allowance,
and one response never takes more than half the window. Everything else is the
built-in rule.

Pure: no I/O beyond reading the loaded configuration, no provider calls.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT, declared_model_limits
from core.log import create_logger

log = create_logger("agent.llm")

Channel = Literal["responses", "litellm"]

OUTPUT_TOKEN_MAX = 32000  # Fallback for unknown models
#: Room left for the visible answer once a thinking budget is reserved out of
#: the same allowance. Anthropic requires max_tokens > thinking.budget_tokens.
THINKING_OUTPUT_RESERVE = 8000


# -- The record ----------------------------------------------------------------

@dataclass(frozen=True)
class ReasoningProfile:
    """Selectable effort ids for one exact model route.

    Values are model-owned rather than one global enum: DeepSeek's strongest
    tier is ``max``, while recent GPT-5 models call the equivalent tier
    ``xhigh``.  Keeping that distinction here lets the API advertise only
    values the selected model can actually honor.
    """

    variants: tuple[str, ...] = ()
    default_variant: str | None = None


@dataclass(frozen=True)
class ModelCapabilities:
    """One model route's capabilities, resolved once per request."""

    model_id: str
    #: Transport family from the id's prefix (``openai`` also covers Azure and
    #: OpenAI-compatible gateways): openai | anthropic | gemini | deepseek | unknown.
    provider: str
    #: Model family after the transport prefix: deepseek | claude | gemini |
    #: qwen | gpt5 | openai-reasoning, or "" when none matches.
    family: str
    #: The adapter that sends the request, which is also its tool dialect.
    channel: Channel
    #: Context window in tokens (``models[].context_limit``, else the family rule).
    context_window: int
    #: Output allowance of one response (built-in, lowered by ``models[].max_tokens``).
    max_output_tokens: int
    #: Function tools and ``tool_choice``. Every route the adapters reach takes them.
    tool_calling: bool
    reasoning: ReasoningProfile
    #: Chat Completions: reasoning parameters go through ``extra_body`` verbatim
    #: instead of LiteLLM's per-provider translation.
    reasoning_in_extra_body: bool
    #: Image input (``models[].vision``, else the family rule).
    image_input: bool
    #: The adapter can carry OpenAI's native Tool Search. Whether a request uses
    #: it is still the configured gate in ``agent.native_tool_search``.
    native_tool_search: bool
    #: OpenAI-compatible wire: pooled SDK client, upstream finish evidence.
    openai_compatible: bool
    #: Prompt caching by ``cache_control`` markers on messages (Anthropic, Bedrock).
    cache_markers: bool
    #: Prompt caching by the request-level ``prompt_cache_key`` parameter.
    cache_key_param: bool


def get_model_context_limit(model_id: str) -> int:
    """Get the context window limit for a model.

    Priority:
    1. Config models[].context_limit (user override in openbox.json)
    2. The window a product tier declares for the model
    3. Model-family heuristic (built-in defaults)
    """
    # 1. Check config for per-model override
    try:
        from core.config import get_config
        config = get_config()
        for m in config.models:
            if m.id == model_id and m.context_limit:
                return m.context_limit
    except Exception:
        pass

    declared = declared_model_limits(model_id)
    if declared is not None:
        return declared[1]
    # 3. Model-family heuristic
    return _heuristic_context_limit(model_id)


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


def model_capabilities(model_id: str) -> ModelCapabilities:
    """Resolve ``model_id``'s row of the capability table."""
    from agent.vision import supports_vision

    provider = _detect_provider(model_id)
    channel = model_channel(model_id)
    openai_compatible = provider == "openai"
    family = _model_family(model_id)
    return ModelCapabilities(
        model_id=model_id,
        provider=provider,
        family=family,
        channel=channel,
        context_window=get_model_context_limit(model_id),
        max_output_tokens=_get_max_output_tokens(model_id),
        tool_calling=True,
        reasoning=reasoning_profile(model_id),
        reasoning_in_extra_body=openai_compatible or family == "deepseek",
        image_input=supports_vision(model_id),
        native_tool_search=channel == "responses",
        openai_compatible=openai_compatible,
        cache_markers=prompt_cache_markers(model_id),
        cache_key_param=channel == "responses" or openai_compatible,
    )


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


# -- Channel and prompt caching ----------------------------------------------------

def model_channel(model_id: str) -> Channel:
    """The adapter for ``model_id``.

    GPT-5.x models only expose reasoning summaries through the Responses API,
    NOT through Chat Completions. Claude models return reasoning_content via
    Chat Completions, so they don't need this path.
    """
    if _detect_provider(model_id) == "openai" and "gpt-5" in model_id.lower():
        return "responses"
    return "litellm"


def _needs_responses_api(model_id: str) -> bool:
    """Check if a model needs the OpenAI Responses API for reasoning content."""
    return model_channel(model_id) == "responses"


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


# -- Output allowance ---------------------------------------------------------------

#: Built-in output allowance by id substring, first match wins.
#: GPT-5.4 / GPT-5.2 / GPT-5 Pro: 128K output tokens. GPT-5 family: 64K.
_OUTPUT_RULES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("gpt-5.4", "gpt-5.2", "gpt-5-pro"), 128_000),
    (("gpt-5",), 64_000),
)


def _builtin_max_output_tokens(model_id: str) -> int:
    """The declared output allowance, else the per-family one; other models get 32K."""
    declared = declared_model_limits(model_id)
    if declared is not None:
        return declared[0]
    model_lower = model_id.lower()
    for names, limit in _OUTPUT_RULES:
        if any(name in model_lower for name in names):
            return limit
    return OUTPUT_TOKEN_MAX


def _configured_max_tokens(model_id: str) -> int | None:
    try:
        from core.config import get_config
        models = get_config().models or []
    except Exception:
        return None
    for item in models:
        if str(getattr(item, "id", "") or "") == model_id:
            value = getattr(item, "max_tokens", None)
            return value if isinstance(value, int) and value > 0 else None
    return None


def _get_max_output_tokens(model_id: str) -> int:
    """Return the max_output_tokens for a model.

    The catalogue's ``models[].max_tokens`` caps one response: it can lower
    the built-in allowance but never raise it. Provider maximums above the
    built-in values are not verified (a value over the provider's limit is a
    400 on every request), and an entry that omits the field carries
    ``ModelConfig``'s 200,000 default, which must not become a request value.
    One response never takes more than half the context window, so a small
    configured window keeps room for the input.
    """
    builtin = _builtin_max_output_tokens(model_id)
    configured = _configured_max_tokens(model_id)
    allowance = min(builtin, configured) if configured else builtin
    return min(allowance, max(256, get_model_context_limit(model_id) // 2))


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


def reasoning_profile(model_id: str) -> ReasoningProfile:
    """Return the ordered, selectable reasoning controls for ``model_id``.

    The family is derived after removing a transport prefix.  Deployments use
    ids such as ``openai/deepseek-v4-flash`` and
    ``openai/claude-opus-5``; treating ``openai`` as the family would expose
    GPT-only values that those upstream models reject.
    """

    model = _bare_model_id(model_id)
    family = _model_family(model_id)
    provider = _detect_provider(model_id)

    if model == _PRODUCT_CHAT_NAME:
        return ReasoningProfile((PRODUCT_CHAT_VARIANT,), PRODUCT_CHAT_VARIANT)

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


def validate_reasoning_variant(model_id: str, variant: str | None,
                               reasoning: ReasoningProfile | None = None) -> str | None:
    """Validate one explicit model-owned variant before provider I/O.

    ``reasoning`` replaces the model's own controls: a conversation's chat
    route may offer its own (``agent.extensions.ChatStep``).
    """

    if variant is None:
        return None
    if reasoning is None and _bare_model_id(model_id) == _PRODUCT_CHAT_NAME:
        return PRODUCT_CHAT_VARIANT
    value = variant.strip()
    profile = reasoning or reasoning_profile(model_id)
    if not value or value not in profile.variants:
        supported = ", ".join(profile.variants) if profile.variants else "none"
        raise ValueError(
            f"model {model_id!r} does not support reasoning variant {variant!r}; "
            f"supported variants: {supported}"
        )
    return value


def _reasoning_kwargs(model_id: str, variant: str) -> dict:
    """Lower a validated model-owned variant to provider request parameters."""

    provider = _detect_provider(model_id)
    family = _model_family(model_id)
    model = _bare_model_id(model_id)

    if model == _PRODUCT_CHAT_NAME:
        return {"reasoning_effort": variant}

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
        profile = reasoning_profile(model_id)
        effort = "xhigh" if variant == "max" and "xhigh" in profile.variants else variant
        return {"reasoning_effort": effort}

    return {}


def vision_reasoning_variant(model_id: str) -> str | None:
    """Effort for direct visual inspection, selected by the server."""
    if _bare_model_id(model_id) == _PRODUCT_CHAT_NAME:
        return "low"
    variants = reasoning_profile(model_id).variants
    return next((value for value in ("none", "off", "low") if value in variants), None)


def _get_variant_kwargs(model_id: str, variant: str | None, visual_inspection: bool = False,
                        reasoning: ReasoningProfile | None = None) -> dict:
    """Map a selected model-owned variant to provider-specific parameters.

    Invalid historical values are dropped here as a final replay safeguard.
    New API input is rejected earlier by :func:`validate_reasoning_variant`.
    """

    if visual_inspection and _bare_model_id(model_id) == _PRODUCT_CHAT_NAME:
        return _reasoning_kwargs(model_id, "low")
    profile = reasoning or reasoning_profile(model_id)
    selected = variant or profile.default_variant
    if not selected:
        return {}
    try:
        selected = validate_reasoning_variant(model_id, selected, reasoning)
    except ValueError:
        # Old messages may carry the former cross-model `max`/`xhigh` aliases.
        # Preserve replay without advertising or accepting those aliases on a
        # new request for a model that calls its strongest tier differently.
        variants = profile.variants
        if selected in ("max", "xhigh") and "high" in variants:
            selected = "xhigh" if "xhigh" in variants else "high"
        else:
            log.debug(f"dropping unusable reasoning effort {variant!r} for {model_id}")
            return {}
    assert selected is not None
    return _reasoning_kwargs(model_id, selected)
