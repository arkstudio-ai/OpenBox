"""Request-shaped context measurement shared by chat and compaction.

The local tokenizer is an estimate for non-OpenAI routes. Provider usage is
an additional lower bound, never an excuse to omit newly added input.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from agent.model.tool_payload import build_tool_definitions, measure_proxy_tokens
from models.message import TokenUsage


@dataclass(frozen=True)
class RequestPrefix:
    system: list[str] = field(default_factory=list)
    tools: dict = field(default_factory=dict)
    variant: str | None = None
    cache_key: str = ""
    native_plan: Any = None
    binding_digest: str = ""
    tool_choice: str | None = None


@dataclass(frozen=True)
class ContextBudget:
    input_tokens: int
    output_tokens: int
    context_limit: int
    threshold: int
    estimated_input_tokens: int
    estimator: str

    @property
    def under_pressure(self) -> bool:
        return self.input_tokens >= self.threshold


def stage_summary_threshold(model_id: str) -> int | None:
    from agent.extensions import long_context_cutoff

    # The price step of the registered model meter (agent.extensions.ModelMeter).
    cutoff = long_context_cutoff(model_id)
    # Leave about 8% for the next tool result and tokenizer estimation error.
    # Round down to whole thousands (250k for the 272k price step).
    return (cutoff * 92 // 100_000 * 1000 or None) if cutoff else None


def _measure_payload(value: Any) -> tuple[int, str]:
    """Count the input, tagging the text estimator and the image/serialization rules."""
    images = 0

    def normalized(item):
        nonlocal images
        if isinstance(item, dict):
            kind = item.get("type")
            # In a JSON schema's properties, "type" can itself be a nested
            # schema object. Only provider content blocks carry a string tag.
            if isinstance(kind, str) and kind in {"image_url", "input_image"}:
                images += 1
                return {"type": "image", "detail": item.get("detail", "auto")}
            return {key: normalized(child) for key, child in item.items()}
        if isinstance(item, (list, tuple)):
            return [normalized(child) for child in item]
        return item

    text = json.dumps(normalized(value), ensure_ascii=False, separators=(",", ":"), default=str)
    # 4K/image is a conservative proxy for ordinary desktop screenshots.
    # Exact image pricing is provider-specific; observed usage also calibrates
    # the next request and overflow recovery remains available.
    tokens, estimator = measure_proxy_tokens(text)
    return tokens + images * 4096, f"request-v1/{estimator}"


def count_payload(value: Any) -> int:
    """Count complete text/schema content without treating image bytes as text."""
    return _measure_payload(value)[0]


def request_payload(model_id: str, messages: list[dict], prefix: RequestPrefix) -> dict:
    from agent.model.llm import (_needs_responses_api, build_litellm_messages,
                           build_responses_input, history_has_tool_calls)

    if _needs_responses_api(model_id):
        definitions = (list(prefix.native_plan.tools) if prefix.native_plan is not None
                       else build_tool_definitions(prefix.tools, "responses"))
        return {"input": build_responses_input(messages, prefix.system), "tools": definitions}
    prepared = build_litellm_messages(prefix.system, messages, model_id)
    return {"messages": prepared, "tools": build_tool_definitions(
        prefix.tools, "litellm", include_noop=not prefix.tools and history_has_tool_calls(prepared),
    )}


def threshold_tokens(model_id: str, *, output_tokens: int = 0) -> int:
    from agent.context.compaction import get_model_context_limit
    from core.config import get_config

    cfg = get_config().compaction
    limit = get_model_context_limit(model_id)
    reserved = max(cfg.reserved or 0, output_tokens)
    return max(1, min(int(limit * cfg.threshold_ratio), limit - reserved))


def _calibrated_input(estimated: int, estimator: str, model_id: str, messages: list[dict], prefix: RequestPrefix,
                      definitions: list[dict], previous: TokenUsage | None) -> int:
    """Carry the observed estimation error forward only for the exact frozen prefix."""
    anchor = previous.input_anchor if previous else None
    if (anchor is None or anchor.estimator != estimator or previous.input <= anchor.estimated_tokens
            or not prefix.binding_digest or prefix.native_plan is not None or len(messages) < anchor.message_count):
        return estimated

    from session.agent_event_log import model_prompt_shape_digest, model_tool_definition_digest

    digest = model_prompt_shape_digest(
        system=prefix.system, messages=messages[:anchor.message_count], model_id=model_id,
        provider_binding_digest=prefix.binding_digest,
        tool_schema_digest=model_tool_definition_digest(definitions),
        tool_choice=prefix.tool_choice, variant=prefix.variant, prompt_cache_key=prefix.cache_key,
    )
    if digest != anchor.prompt_digest:
        return estimated
    return estimated + previous.input - anchor.estimated_tokens


def measure_request(model_id: str, messages: list[dict], prefix: RequestPrefix,
                    *, max_output_tokens: int | None = None,
                    previous_usage: TokenUsage | None = None) -> ContextBudget:
    from agent.context.compaction import get_model_context_limit
    from agent.timing import span
    from agent.model.llm import request_output_tokens

    with span("request.measure_context"):
        output = request_output_tokens(model_id, prefix.variant, max_output_tokens)
        payload = request_payload(model_id, messages, prefix)
        estimated, estimator = _measure_payload(payload)
        return ContextBudget(
            input_tokens=_calibrated_input(estimated, estimator, model_id, messages, prefix, payload["tools"], previous_usage),
            estimated_input_tokens=estimated, estimator=estimator,
            output_tokens=output,
            context_limit=get_model_context_limit(model_id),
            threshold=threshold_tokens(model_id, output_tokens=output),
        )


def summary_output_tokens(model_id: str, prefix: RequestPrefix) -> int:
    from agent.context.compaction import get_model_context_limit
    from agent.model.llm import request_output_tokens
    from core.config import get_config

    requested = min(get_config().compaction.max_tokens, max(256, get_model_context_limit(model_id) // 4))
    return request_output_tokens(model_id, prefix.variant, requested)
