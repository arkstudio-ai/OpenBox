"""Freezing one provider request and proving it against the Event prefix.

A model request is built from one canonical Event prefix, frozen (deep
copies of system, messages and tool definitions), hashed and checkpointed
with a compare-and-swap on that prefix; if the prefix moved, the request is
rebuilt instead of sent. Moved out of ``agent/loop.py`` unchanged; the loop
re-exports these names (4bb0d546:docs/kernel-refactor/core-split.md).
"""
import asyncio
import copy
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agent.extensions import AdmissionReceiptCheck
from agent.model.llm import history_has_tool_calls
from agent.step_result import StepOutcome, StepResult
from agent.timing import span as latency_span
from agent.model.tool_payload import FrozenProviderTools, ToolDialect, request_tool_definitions


MAX_PROVIDER_PREFIX_REBUILDS = 8


@dataclass(frozen=True, slots=True)
class FrozenProviderAttempt:
    """Owned request arguments proven against one canonical Event prefix."""

    system: list[str]
    llm_messages: list[dict]
    tools: FrozenProviderTools
    model_id: str
    tool_choice: str | None
    user_variant: str | None
    prompt_cache_key: str
    tool_schema_digest: str
    prompt_shape_digest: str
    event_sequence: int
    event_digest: str
    native_plan: Any | None = None
    native_portable_tools: FrozenProviderTools | None = None
    native_portable_system: list[str] | None = None
    #: The provider tool definitions ``tool_schema_digest`` is taken over
    #: (``session.request_checkpoint.model_tool_definitions``).
    tool_definitions: dict | None = None


async def can_reuse_after_admission(
    before, after, *, run_fence: tuple[str, str, int], user_id: str, turn_id: str,
    identity: str, check_receipt: AdmissionReceiptCheck,
) -> bool:
    """Verify a single fenced event between otherwise identical request surfaces.

    The budget interprets the receipt in the same snapshot as the fold. The
    caller must still checkpoint the exact prefix before dispatching the bytes.
    """
    from types import SimpleNamespace
    from sqlalchemy import select
    from db.base import begin_snapshot, get_db_session
    from db.models.agent_event import AgentEvent
    from session.fold_cache import load_event_fold_locked

    session_id, run_id, generation = run_fence
    if (before.session_id != session_id or after.session_id != session_id
            or after.event_sequence != before.event_sequence + 1
            or after.replacement_generation != before.replacement_generation
            or after.messages != before.messages or after.provider_replay != before.provider_replay):
        return False
    async with get_db_session() as db:
        await begin_snapshot(db)
        fold = await load_event_fold_locked(db, SimpleNamespace(id=session_id, user_id=user_id))
        if (fold.digest_at(before.event_sequence) != before.event_digest
                or fold.digest_at(after.event_sequence) != after.event_digest):
            return False
        receipt = await db.scalar(select(AgentEvent).where(
            AgentEvent.session_id == session_id, AgentEvent.user_id == user_id,
            AgentEvent.sequence == after.event_sequence))
        if (receipt is None or receipt.run_id != run_id or receipt.generation != generation
                or receipt.turn_id != turn_id or receipt.step_id != identity or receipt.message_id is not None
                or receipt.part_id is not None or receipt.tool_call_id is not None):
            return False
        return await check_receipt(db, receipt)


async def _prepare_checkpointed_provider_attempt(
    *,
    load_surface: Callable[[], Awaitable[Any]],
    build_messages: Callable[[Any], Awaitable[list[dict]]],
    checkpoint: Callable[[Any, "FrozenProviderAttempt"], Awaitable[Any]],
    system: Sequence[str],
    tools: Mapping[str, Any],
    model_id: str,
    provider_binding_digest: str,
    payload_dialect: ToolDialect,
    tool_choice: str | None,
    user_variant: str | None,
    prompt_cache_key: str = "",
    native_plan: Any | None = None,
    native_portable_tools: Mapping[str, Any] | None = None,
    native_portable_system: Sequence[str] | None = None,
    max_prefix_rebuilds: int = MAX_PROVIDER_PREFIX_REBUILDS,
) -> FrozenProviderAttempt:
    """Build, hash and CAS one request; rebuild instead of sending on drift.

    ``checkpoint(candidate, prepared)`` receives the frozen request it cites.
    """
    from session.event_fold import AgentEventPrefixDriftError
    from session.request_checkpoint import (
        content_digest,
        model_prompt_shape_digest,
        model_tool_definition_digest,
        model_tool_definitions,
    )

    if max_prefix_rebuilds < 1:
        raise ValueError("max_prefix_rebuilds must be positive")
    for _rebuild in range(max_prefix_rebuilds):
        with latency_span("request.canonical_surface"):
            candidate = await load_surface()

        # Everything below is owned by this attempt. No Todo, image, system,
        # tool-schema or Event read is allowed after the checkpoint succeeds.
        try:
            with latency_span("request.project_messages"):
                built_messages = await build_messages(candidate)
        except AgentEventPrefixDriftError:
            # Candidate sizing may prune persisted tool output. Reload that
            # exact Event prefix before rebuilding, within the same bound.
            continue
        frozen_system = copy.deepcopy(list(system))
        frozen_messages = copy.deepcopy(list(built_messages))
        frozen_tools = FrozenProviderTools.freeze(tools, payload_dialect)
        frozen_native_plan = copy.deepcopy(native_plan)
        frozen_portable_tools = (
            FrozenProviderTools.freeze(native_portable_tools, "responses")
            if native_portable_tools is not None else None
        )
        frozen_portable_system = (
            copy.deepcopy(list(native_portable_system))
            if native_portable_system is not None
            else None
        )

        if frozen_native_plan is not None:
            primary_definitions = list(frozen_native_plan.tools)
        else:
            primary_definitions = request_tool_definitions(
                frozen_tools, payload_dialect, include_noop=(
                    payload_dialect == "litellm" and not frozen_tools and history_has_tool_calls(frozen_messages)
                ),
            )

        alternate_definitions: list[list[dict]] = []
        alternate_prompt_digests: list[str] = []
        if frozen_native_plan is not None and frozen_portable_tools is not None:
            portable_definitions = request_tool_definitions(
                frozen_portable_tools,
                "responses",
            )
            alternate_definitions.append(portable_definitions)
            portable_schema_digest = model_tool_definition_digest(
                portable_definitions,
            )
            alternate_prompt_digests.append(model_prompt_shape_digest(
                system=(
                    frozen_portable_system
                    if frozen_portable_system is not None
                    else frozen_system
                ),
                messages=[
                    message for message in frozen_messages
                    if "_responses_input_items" not in message
                ],
                model_id=model_id,
                provider_binding_digest=provider_binding_digest,
                tool_schema_digest=portable_schema_digest,
                tool_choice=tool_choice,
                variant=user_variant,
                prompt_cache_key=prompt_cache_key,
            ))

        tool_definitions = model_tool_definitions(
            primary_definitions,
            alternate_definitions=alternate_definitions,
        )
        tool_schema_digest = content_digest(tool_definitions)
        prompt_shape_digest = model_prompt_shape_digest(
            system=frozen_system,
            messages=frozen_messages,
            model_id=model_id,
            provider_binding_digest=provider_binding_digest,
            tool_schema_digest=tool_schema_digest,
            tool_choice=tool_choice,
            variant=user_variant,
            prompt_cache_key=prompt_cache_key,
            alternate_prompt_shape_digests=alternate_prompt_digests,
        )
        prepared = FrozenProviderAttempt(
            system=frozen_system,
            llm_messages=frozen_messages,
            tools=frozen_tools,
            model_id=model_id,
            tool_choice=tool_choice,
            user_variant=user_variant,
            prompt_cache_key=prompt_cache_key,
            tool_schema_digest=tool_schema_digest,
            prompt_shape_digest=prompt_shape_digest,
            event_sequence=int(candidate.event_sequence),
            event_digest=str(candidate.event_digest),
            native_plan=frozen_native_plan,
            native_portable_tools=frozen_portable_tools,
            native_portable_system=frozen_portable_system,
            tool_definitions=tool_definitions,
        )
        try:
            with latency_span("request.checkpoint"):
                await checkpoint(candidate, prepared)
        except AgentEventPrefixDriftError:
            continue
        return prepared

    raise AgentEventPrefixDriftError(
        "Agent event prefix did not stabilize before model dispatch after "
        f"{max_prefix_rebuilds} rebuilds"
    )


async def _acknowledge_dispatched_todo_notices(
    *,
    session_id: str,
    notices: Sequence[str],
    result: StepResult,
    abort: asyncio.Event,
    acknowledge: Callable[[str, list[str]], Awaitable[bool]],
) -> bool | None:
    """Ack once only after a complete, non-retry provider response."""
    if (
        not notices
        or result.outcome is not StepOutcome.CONTINUE
        or result.finish_reason in {None, "unknown", "aborted"}
        or abort.is_set()
    ):
        return None
    return await acknowledge(session_id, list(notices))
