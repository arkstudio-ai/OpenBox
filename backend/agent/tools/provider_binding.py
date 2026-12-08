"""Select native tool search for a single provider binding and retain its portable fallback."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
from typing import TYPE_CHECKING

from agent.model.llm import provider_api_base
from agent.model.tool_payload import FrozenProviderTools
from agent.tools.prompt_visibility import build_tool_visibility_fragment
from core.log import create_logger

if TYPE_CHECKING:
    from agent.model.native_tool_search import NativeCapabilityKey

log = create_logger("agent.tool_binding")


async def bind_native_tool_search(provider_step, system, ctx, *, mode, model_id, config,
                                  session_id, user_id, provider_binding) -> None:
    """Bind an eligible native plan to this attempt's catalogue, tools and prompts."""
    runtime = provider_step.catalogue.runtime
    provider_step.native_plan = None
    if (mode != "native_auto" or not runtime.provider_plan.deferred_ids
            or provider_step.catalogue.availability == "unavailable"):
        return
    exposure = config.tool_exposure
    from agent.model.native_tool_search import (
        NATIVE_CAPABILITY_CACHE, NativeCapabilityKey,
        build_openai_responses_native_plan,
        decide_native_adapter,
        native_config_generation,
    )
    from session.internal_parts import get_provider_fallback_status

    exposure_dump = exposure.model_dump(mode="json")
    config_generation = native_config_generation(
        exposure_dump,
        catalogue_generation=runtime.eligible_catalog.generation,
    )
    provider_step.capability_key = NativeCapabilityKey(
        adapter="openai_responses_tool_search_v1",
        binding_digest=provider_step.binding.provider_digest,
        config_generation=config_generation,
    )
    stored_capability = await get_provider_fallback_status(
        session_id=session_id,
        user_id=user_id,
        capability_key_digest=provider_step.capability_key.digest(),
    )
    if stored_capability is not None:
        stored_status, expires_at, stored_reason = stored_capability
        remaining_ttl = max(1, int((expires_at - datetime.now(timezone.utc)).total_seconds()))
        NATIVE_CAPABILITY_CACHE.record(
            session_id,
            provider_step.capability_key,
            stored_status,
            ttl_seconds=remaining_ttl,
            reason=stored_reason,
        )

    catalog_provider_names = {
        entry.provider_name
        for entry in runtime.eligible_catalog.entries.values()
    }
    native_synthetic = {
        provider_name: tool
        for provider_name, tool in runtime.provider_tools.items()
        if provider_name not in catalog_provider_names
    }
    candidate_native_plan = build_openai_responses_native_plan(
        runtime.eligible_catalog,
        runtime.provider_plan,
        synthetic_tools=native_synthetic,
    )
    configured_endpoint = provider_api_base(model_id, config=config)
    native_decision = decide_native_adapter(
        requested_mode=mode,
        model_id=model_id,
        configured_endpoint=configured_endpoint,
        binding=provider_binding,
        endpoint_allowlist=exposure.native_endpoint_allowlist,
        model_allowlist=exposure.native_model_allowlist,
        config_generation=config_generation,
        session_id=session_id,
        cache=NATIVE_CAPABILITY_CACHE,
        has_deferred_tools=bool(runtime.provider_plan.deferred_ids),
        catalogue_wire_chars=candidate_native_plan.catalogue_wire_chars,
        catalogue_wire_hard_chars=exposure.native_wire_hard_chars,
    )
    if not native_decision.enabled:
        log.info("native_tool_search_fallback reason=%s", native_decision.reason)
        return

    provider_step.native_plan = candidate_native_plan
    ctx.exposure.native_portable_tools = FrozenProviderTools.freeze(provider_step.tools, "responses")
    ctx.exposure.native_portable_system = list(system)
    provider_step.tools = {
        name: tool for name, tool in provider_step.tools.items() if name != "capability_search"
    }
    ctx.exposure.native_plan = provider_step.native_plan
    ctx.exposure.native_binding = provider_binding
    ctx.exposure.native_capability_key = provider_step.capability_key
    ctx.exposure.native_reveal_ttl_seconds = exposure.reveal_ttl_seconds
    ctx.exposure.native_max_persisted_reveals = exposure.max_persisted_reveals

    ctx.exposure.native_record_capability = partial(
        _record_native_capability, session_id=session_id, user_id=user_id,
        key=provider_step.capability_key, ttl_seconds=exposure.reveal_ttl_seconds,
    )
    # The tool visibility fragment is the system prompt's last part (agent/loop.py _build_step_system).
    system[-1] = build_tool_visibility_fragment(
        strategy="native_openai", resident_prompts=provider_step.catalogue.prompt.resident,
    )


async def _record_native_capability(
    status: str,
    reason: str = "",
    *, session_id: str, user_id: str, key: "NativeCapabilityKey", ttl_seconds: int,
) -> None:
    """Native tool search callback: remember whether this binding supports it."""
    from agent.model.native_tool_search import NATIVE_CAPABILITY_CACHE
    from session.internal_parts import set_provider_fallback_status
    if status not in {"supported", "unsupported"}:
        raise ValueError("invalid native capability status")
    NATIVE_CAPABILITY_CACHE.record(
        session_id,
        key,
        status,
        ttl_seconds=ttl_seconds,
        reason=reason,
    )
    await set_provider_fallback_status(
        session_id=session_id,
        user_id=user_id,
        capability_key_digest=key.digest(),
        status=status,
        ttl_seconds=ttl_seconds,
        reason=reason,
    )
