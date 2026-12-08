"""One model's profile: what it can do and how a request to it is shaped.

``model_profile(model_id)`` is the one place the model layer and its callers
ask about a model: which adapter sends the request (``channel``), the context
window and output allowance, the reasoning tiers and how each reaches the
wire, image input, prompt caching, the tool dialect, the prompt family, the
preferred editor, the response deadlines and the image token rule.

A field comes from configuration when configuration declares it: the
deployment's ``models[]`` entry first, then the product chat tier
(``core.config.PRODUCT_CHAT_TIERS``). ``agent.model.capabilities.seed_profile``
fills only what neither declares, from the model id, and says once per model
which fields it filled. Declared fields always win.

The profile is derived from the loaded configuration on each lookup (a scan
of ``models[]`` and string rules), so a reloaded or replaced configuration is
read at once.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from core.log import create_logger

log = create_logger("agent.llm")

#: Reasoning tiers that keep the short response deadlines.
FAST_TIERS = frozenset({None, "none", "minimal", "low"})


@dataclass(frozen=True)
class ReasoningProfile:
    """Selectable effort ids for one exact model route, and what each sends.

    Values are model-owned rather than one global enum: DeepSeek's strongest
    tier is ``max``, while recent GPT-5 models call the equivalent tier
    ``xhigh``. Keeping that distinction here lets the API advertise only
    values the selected model can actually honor.
    """

    variants: tuple[str, ...] = ()
    default_variant: str | None = None
    #: Each variant (and ``vision_variant``) lowered to provider parameters.
    wire: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: The effort the server picks for direct visual inspection.
    vision_variant: str | None = None
    #: A product tier fixes the effort: any requested variant is the default.
    pinned: bool = False


@dataclass(frozen=True)
class ModelProfile:
    """One model route, resolved from its configuration and, where that is silent, its id."""

    model_id: str
    #: The adapter that sends the request (``KernelExtensions.add_model_adapter``):
    #: ``litellm`` (Chat Completions through LiteLLM) or ``responses`` (the OpenAI Responses API).
    channel: str
    #: Context window in tokens.
    context_limit: int
    #: Output allowance of one response.
    max_output: int
    reasoning: ReasoningProfile
    #: Image input.
    vision: bool
    #: Prompt caching: ``markers`` (``cache_control`` on messages), ``key``
    #: (the request-level ``prompt_cache_key``) or ``none``.
    cache_mode: str
    #: The tool definition wrapper the channel sends: ``litellm`` or ``responses``.
    tool_dialect: str
    #: The per-family system prompt (agent/prompts/system.py).
    prompt_family: str
    #: ``apply_patch`` is the editor offered when both editors are eligible.
    prefers_patch: bool
    #: A request with the default reasoning takes the long response deadlines.
    slow: bool
    #: Tile rule for image input tokens on the plain official route; None estimates.
    image_token_rule: Any
    #: OpenAI-compatible wire: pooled SDK client, upstream finish evidence.
    openai_compatible: bool
    #: Chat Completions sends the reasoning parameters through ``extra_body``
    #: verbatim instead of LiteLLM's per-provider translation.
    reasoning_in_extra_body: bool
    #: The fields configuration declared; the others were seeded from the id.
    declared: frozenset[str] = frozenset()


def model_profile(model_id: str) -> ModelProfile:
    """``model_id``'s profile under the loaded configuration."""
    from agent.model.capabilities import seed_profile
    return seed_profile(model_id, declared_fields(model_id))


def declared_fields(model_id: str) -> dict[str, Any]:
    """The profile fields configuration declares for ``model_id``, the ``models[]`` entry over the tier."""
    from agent.model.capabilities import OUTPUT_TOKEN_MAX, pinned_reasoning
    from core.config import PRODUCT_CHAT_TIERS, get_config

    declared: dict[str, Any] = {}
    for _tier, model, variant, output, context, channel in PRODUCT_CHAT_TIERS:
        if model == model_id:
            declared.update(channel=channel, context_limit=context, max_output=output, vision=True,
                            reasoning=pinned_reasoning(variant))
    try:
        models = get_config().models or []
    except Exception:
        models = []
    entry = next((item for item in models if str(getattr(item, "id", "") or "") == model_id), None)
    if entry is None:
        return declared
    tier_window = declared.get("context_limit")
    for name, config_name in (("channel", "channel"), ("context_limit", "context_limit"),
                              ("max_output", "max_tokens"), ("vision", "vision")):
        value = _set(entry, config_name)
        if value is not None:
            declared[name] = value
    if tier_window and declared["context_limit"] < tier_window and _set(entry, "max_tokens") is None:
        # An entry that narrows the tier's window narrows the tier's allowance
        # with it: half the window, at most the built-in allowance.
        declared["max_output"] = min(OUTPUT_TOKEN_MAX, max(256, declared["context_limit"] // 2))
    return declared


def _set(entry: Any, name: str) -> Any:
    """The value ``entry`` gives ``name``; None when it leaves the field at its default.

    ``ModelConfig.max_tokens`` defaults to 200,000, which must not become a
    request value, so only a field the entry was given counts. A window or
    allowance of 0, or an empty channel, declares nothing.
    """
    value = getattr(entry, name, None)
    given = getattr(entry, "model_fields_set", None)
    if value is None or (given is not None and name not in given):
        return None
    if name == "vision":
        return value
    if name == "channel":
        return value or None
    return value if isinstance(value, int) and value > 0 else None


def get_model_context_limit(model_id: str) -> int:
    """The context window of ``model_id`` in tokens."""
    return model_profile(model_id).context_limit


# -- Reasoning, read from the profile ------------------------------------------------

def reasoning_profile(model_id: str) -> ReasoningProfile:
    """The ordered, selectable reasoning controls for ``model_id``."""
    return model_profile(model_id).reasoning


def validate_reasoning_variant(model_id: str, variant: str | None) -> str | None:
    """Validate one explicit model-owned variant before provider I/O."""
    if variant is None:
        return None
    reasoning = reasoning_profile(model_id)
    if reasoning.pinned:
        return reasoning.default_variant
    value = variant.strip()
    if not value or value not in reasoning.variants:
        supported = ", ".join(reasoning.variants) if reasoning.variants else "none"
        raise ValueError(
            f"model {model_id!r} does not support reasoning variant {variant!r}; "
            f"supported variants: {supported}"
        )
    return value


def vision_reasoning_variant(model_id: str) -> str | None:
    """Effort for direct visual inspection, selected by the server."""
    return reasoning_profile(model_id).vision_variant


def _get_variant_kwargs(model_id: str, variant: str | None, visual_inspection: bool = False) -> dict:
    """Map a selected model-owned variant to provider-specific parameters.

    Invalid historical values are dropped here as a final replay safeguard.
    New API input is rejected earlier by :func:`validate_reasoning_variant`.
    """
    reasoning = reasoning_profile(model_id)
    if visual_inspection and reasoning.pinned:
        return dict(reasoning.wire.get(reasoning.vision_variant) or {})
    selected = variant or reasoning.default_variant
    if not selected:
        return {}
    try:
        selected = validate_reasoning_variant(model_id, selected)
    except ValueError:
        # Old messages may carry the former cross-model `max`/`xhigh` aliases.
        # Preserve replay without advertising or accepting those aliases on a
        # new request for a model that calls its strongest tier differently.
        if selected in ("max", "xhigh") and "high" in reasoning.variants:
            selected = "xhigh" if "xhigh" in reasoning.variants else "high"
        else:
            log.debug(f"dropping unusable reasoning effort {variant!r} for {model_id}")
            return {}
    return dict(reasoning.wire.get(selected) or {})
