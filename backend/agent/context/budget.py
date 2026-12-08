"""Request-shaped context measurement shared by chat and compaction.

The wire estimate includes the current input. Carry a measured underestimate
forward only when the provider binding and the earlier prefix still match.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from agent.model.image_tokens import route_image_profile
from agent.model.tool_payload import FrozenProviderTools, ToolDialect, measure_wire_input, request_tool_definitions
from models.message import TokenUsage


@dataclass(frozen=True)
class RequestPrefix:
    system: list[str] = field(default_factory=list)
    tools: Mapping = field(default_factory=dict)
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

    @property
    def fits_window(self) -> bool:
        """The hard limit: the request and its output reservation fit the model's window."""
        return self.input_tokens + self.output_tokens <= self.context_limit


@dataclass(slots=True)
class AttemptMeasurement:
    """One completed measurement, released before the transport attempt runs."""

    last: tuple[tuple, ContextBudget] | None = None


def _measurement_key(value):
    """Freeze ordered JSON containers, sharing immutable text and inline image strings."""
    if isinstance(value, dict):
        return (dict, tuple((_measurement_key(key), _measurement_key(item)) for key, item in value.items()))
    if isinstance(value, (tuple, list)):
        return (list, tuple(map(_measurement_key, value)))
    if value is None or isinstance(value, str):
        return value
    # JSON spells true, 1 and 1.0 differently, although Python compares them equal.
    return (type(value), str(value))


def stage_summary_threshold(model_id: str) -> int | None:
    from agent.extensions import long_context_cutoff

    # The price step of the registered model meter (agent.extensions.ModelMeter).
    cutoff = long_context_cutoff(model_id)
    # Leave about 8% for the next tool result and tokenizer estimation error.
    # Round down to whole thousands (250k for the 272k price step).
    return (cutoff * 92 // 100_000 * 1000 or None) if cutoff else None


def count_payload(value: Any, *, model_id: str = "") -> int:
    """Count complete text/schema content without treating image bytes as text."""
    return measure_wire_input(value, image_profile=route_image_profile(model_id))[0]


def _wire_messages(model_id: str, messages: list[dict], prefix: RequestPrefix) -> tuple[ToolDialect, dict]:
    from agent.model.llm import build_litellm_messages, build_responses_input, model_profile

    if model_profile(model_id).tool_dialect == "responses":
        return "responses", {"input": build_responses_input(messages, prefix.system)}
    return "litellm", {"messages": build_litellm_messages(prefix.system, messages, model_id)}


def _wire_tools(dialect: ToolDialect, payload: dict, prefix: RequestPrefix) -> list[dict]:
    from agent.model.llm import history_has_tool_calls

    if dialect == "responses" and prefix.native_plan is not None:
        return list(prefix.native_plan.tools)
    noop = dialect == "litellm" and not prefix.tools and history_has_tool_calls(payload["messages"])
    return request_tool_definitions(prefix.tools, dialect, include_noop=noop)


def request_payload(model_id: str, messages: list[dict], prefix: RequestPrefix) -> dict:
    dialect, payload = _wire_messages(model_id, messages, prefix)
    payload["tools"] = _wire_tools(dialect, payload, prefix)
    return payload


def threshold_tokens(model_id: str, *, output_tokens: int = 0) -> int:
    from agent.context.compaction import get_model_context_limit
    from core.config import get_config

    return get_config().compaction.input_threshold(get_model_context_limit(model_id), output_tokens)


def _calibrated_input(estimated: int, estimator: str, model_id: str, messages: list[dict], prefix: RequestPrefix,
                      definitions: list[dict], previous: TokenUsage | None) -> int:
    """Carry the observed estimation error forward only for the exact frozen prefix."""
    anchor = previous.input_anchor if previous else None
    if (anchor is None or anchor.estimator != estimator or previous.input <= anchor.estimated_tokens
            or not prefix.binding_digest or prefix.native_plan is not None or len(messages) < anchor.message_count):
        return estimated

    from session.request_checkpoint import model_prompt_shape_digest, model_tool_definition_digest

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
                    previous_usage: TokenUsage | None = None,
                    memo: AttemptMeasurement | None = None) -> ContextBudget:
    from agent.context.compaction import get_model_context_limit
    from agent.timing import span
    from agent.model.llm import request_output_tokens

    output = request_output_tokens(model_id, prefix.variant, max_output_tokens)
    limit = get_model_context_limit(model_id)
    threshold = threshold_tokens(model_id, output_tokens=output)
    dialect, payload = _wire_messages(model_id, messages, prefix)
    # A non-empty frozen binding owns immutable wire bytes. A hit never needs
    # to decode its schemas. Live tools, native plans and history-dependent
    # noop tools still compare the full definitions that would be sent.
    frozen = (memo is not None and prefix.native_plan is None
              and isinstance(prefix.tools, FrozenProviderTools) and bool(prefix.tools)
              and prefix.tools.dialect == dialect)
    if not frozen:
        payload["tools"] = _wire_tools(dialect, payload, prefix)
    image_profile = route_image_profile(model_id)
    if memo is not None:
        # Compare the wire bytes, not the identity of mutable message/schema lists.
        # Calibration also consumes the original, pre-adapter message prefix.
        anchor = previous_usage.input_anchor if previous_usage else None
        calibration = (
            (previous_usage.input, anchor.model_dump(), prefix.system, messages[:anchor.message_count])
            if anchor is not None and prefix.native_plan is None else None
        )
        inputs = (model_id, prefix.binding_digest, prefix.variant, prefix.tool_choice, prefix.cache_key,
                  prefix.native_plan is not None, output, limit, threshold, image_profile, payload,
                  prefix.tools.wire_json if frozen else None, calibration)
        key = _measurement_key(inputs)
        if memo.last is not None and memo.last[0] == key:
            return memo.last[1]

    with span("request.measure_context"):
        if frozen:
            payload["tools"] = _wire_tools(dialect, payload, prefix)
        estimated, estimator = measure_wire_input(payload, image_profile=image_profile)
        budget = ContextBudget(
            input_tokens=_calibrated_input(estimated, estimator, model_id, messages, prefix, payload["tools"], previous_usage),
            estimated_input_tokens=estimated, estimator=estimator,
            output_tokens=output, context_limit=limit, threshold=threshold,
        )
    if memo is not None:
        memo.last = key, budget
    return budget


def summary_output_tokens(model_id: str, prefix: RequestPrefix) -> int:
    from agent.context.compaction import get_model_context_limit
    from agent.model.llm import request_output_tokens
    from core.config import get_config

    requested = min(get_config().compaction.max_tokens, max(256, get_model_context_limit(model_id) // 4))
    return request_output_tokens(model_id, prefix.variant, requested)
