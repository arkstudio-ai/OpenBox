"""What one step's tool definitions cost on the wire, and its tool_payload log line.

``measure_step_tool_payload`` measures the provider-visible tool
definitions of a step (or the native tool search plan that replaces them);
the loop enforces the hard limits on the result before any provider
request, then ``log_step_tool_payload`` writes the step's ``tool_payload``
line and the exposure budget's warnings. Moved out of ``run_loop``
unchanged, logging as agent.loop (4bb0d546:docs/kernel-refactor/core-split.md).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from agent.model.llm import history_has_tool_calls
from agent.model.tool_payload import measure_tool_definitions
from core.log import create_logger

# The moved code keeps the logger it had in agent/loop.py.
log = create_logger("agent.loop")


@dataclass(frozen=True)
class StepToolPayload:
    """The measured tool payload of one step."""

    metrics: Any                      # agent.model.tool_payload measurement
    revealed_provider_names: set[str]
    catalogue_wire_chars: int
    initial_visible_chars: int
    catalogue_wire_proxy_tokens: int
    initial_visible_proxy_tokens: int
    provider_tool_count: int


def measure_step_tool_payload(tools, runtime, native_plan, payload_dialect: str,
                              llm_messages: list[dict]) -> StepToolPayload:
    """Measure the step's provider tools; a native plan's own sizes win."""
    payload_sources = {}
    revealed_provider_names: set[str] = set()
    for provider_name in tools:
        canonical_id = runtime.provider_to_canonical.get(provider_name)
        entry = (
            runtime.eligible_catalog.entries.get(canonical_id)
            if canonical_id is not None else None
        )
        payload_sources[provider_name] = entry.source if entry else "synthetic"
        if (
            canonical_id is not None
            and runtime.provider_plan.reasons.get(canonical_id) == "revealed"
        ):
            revealed_provider_names.add(provider_name)
    payload_metrics = measure_tool_definitions(
        tools,
        payload_dialect,
        sources=payload_sources,
        revealed_ids=revealed_provider_names,
        include_noop=(
            payload_dialect == "litellm"
            and not tools
            and history_has_tool_calls(llm_messages)
        ),
    )
    catalogue_wire_chars = (
        native_plan.catalogue_wire_chars
        if native_plan is not None
        else payload_metrics.catalogue_wire_definition_chars
    )
    initial_visible_chars = (
        native_plan.initial_visible_chars
        if native_plan is not None
        else payload_metrics.initial_model_visible_definition_chars
    )
    catalogue_wire_proxy_tokens = (
        native_plan.catalogue_wire_proxy_tokens
        if native_plan is not None
        else payload_metrics.catalogue_wire_proxy_tokens
    )
    initial_visible_proxy_tokens = (
        native_plan.initial_visible_proxy_tokens
        if native_plan is not None
        else payload_metrics.initial_model_visible_proxy_tokens
    )
    provider_tool_count = (
        len(native_plan.tools)
        if native_plan is not None
        else payload_metrics.tool_count
    )
    return StepToolPayload(
        metrics=payload_metrics,
        revealed_provider_names=revealed_provider_names,
        catalogue_wire_chars=catalogue_wire_chars,
        initial_visible_chars=initial_visible_chars,
        catalogue_wire_proxy_tokens=catalogue_wire_proxy_tokens,
        initial_visible_proxy_tokens=initial_visible_proxy_tokens,
        provider_tool_count=provider_tool_count,
    )


def log_step_tool_payload(payload: StepToolPayload, *, tools, runtime, native_plan, exposure_mode: str,
                          requested_exposure_mode: str, exposure_config) -> None:
    """The step's ``tool_payload`` line, a warning past the active limit, and budget warnings."""
    payload_metrics = payload.metrics
    largest_payload_items = ",".join(
        f"{item.tool_id}:{item.definition_chars}"
        for item in payload_metrics.largest_items
    )
    reason_counts: dict[str, int] = {}
    for reason in runtime.provider_plan.reasons.values():
        family = reason.split(":", 1)[0]
        reason_counts[family] = reason_counts.get(family, 0) + 1
    visible_names = sorted(tools)
    visible_name_preview = ",".join(visible_names[:40])
    if len(visible_names) > 40:
        visible_name_preview += f",...(+{len(visible_names) - 40})"
    payload_log = (
        f"tool_payload mode={exposure_mode} "
        f"configured_mode={requested_exposure_mode} "
        f"strategy={'native_openai' if native_plan is not None else runtime.provider_plan.strategy} "
        f"dialect={payload_metrics.dialect} "
        f"count={payload.provider_tool_count} "
        f"direct_count={len(runtime.provider_plan.direct_ids)} "
        f"deferred_count={len(runtime.provider_plan.deferred_ids)} "
        f"discovery_count={len(runtime.provider_plan.discovery_ids)} "
        f"revealed_count={len(payload.revealed_provider_names)} "
        f"catalogue_wire_chars={payload.catalogue_wire_chars} "
        f"initial_visible_chars={payload.initial_visible_chars} "
        f"revealed_visible_chars={payload_metrics.revealed_model_visible_definition_chars} "
        f"proxy_tokens={payload.catalogue_wire_proxy_tokens} "
        f"sources={dict(payload_metrics.source_counts)} "
        f"reasons={reason_counts} "
        f"visible_ids={visible_name_preview} "
        f"largest={largest_payload_items}"
    )
    if (
        payload.initial_visible_chars > exposure_config.active_hard_chars
    ):
        # legacy_eager is a migration exception: warn without changing
        # the model-visible set.  The 128K provider ceiling above is
        # still fail-closed.
        log.warning(payload_log)
    else:
        log.info(payload_log)
    if runtime.budget_result is not None:
        for warning in runtime.budget_result.warnings:
            log.warning("tool_exposure_budget %s", warning)
