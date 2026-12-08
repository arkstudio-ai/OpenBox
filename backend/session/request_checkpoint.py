"""The model view a provider request is built from, and the checkpoint that cites it.

Before every provider attempt the Loop freezes the complete provider-shaped
request, hashes it without persisting prompt bytes, then appends
``model.requested`` with an expected sequence+digest compare-and-swap.  Event
drift forces a fresh projection and payload build; a stale payload is never
sent after its checkpoint.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
import hashlib
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.extensions import session_kind
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.session import Session
from session.event_append import (
    append_agent_event_locked,
    ensure_model_seed_locked,
    model_seed_current,
    prepare_agent_event_write,
)
from session.event_fold import (
    AgentEventPrefixDriftError,
    CanonicalModelSurface,
    EventFold,
    RunFence,
    _ProjectedPrefix,
    _canonical_bytes,
    _json_copy,
)
from session.fold_cache import _project_fold, _publish_fold, load_event_fold_locked


def _fold_model_surface(fold: EventFold) -> CanonicalModelSurface:
    return fold.model_surface()


async def _owned_session(db: AsyncSession, session_id: str, user_id: str) -> Session:
    """The owner's Session row, read without a lock; refused as ``lock_for_write`` refuses it."""
    row = await db.scalar(select(Session).where(
        Session.id == session_id, Session.user_id == user_id, Session.is_deleted.is_(False),
    ))
    if row is not None:
        return row
    from question import runtime
    from session.internal_parts import SessionNotFound

    ticket = runtime.bound_ticket(session_id)
    if ticket is not None and ticket.user_id == user_id and await db.scalar(select(Session.id).where(
            Session.id == session_id, Session.user_id == user_id, Session.is_deleted.is_(True))):
        # A run bound to a Session its owner deleted is revoked, as at a write.
        raise runtime.RunRevoked(ticket, "deleted", "read")
    raise SessionNotFound("session not found")


async def load_canonical_model_surface(
    session_id: str,
    *,
    user_id: str,
    run_fence: RunFence | None = None,
) -> CanonicalModelSurface:
    """Model context from one owner-checked Event prefix, read without writing.

    No write fence is taken and nothing is appended: before a step reads, the
    run closes older open turns and anchors its own with
    ``session.tail_repair.repair_canonical_tail``. ``run_fence`` names the run
    whose request will cite this prefix; ``checkpoint_model_request`` checks
    it. The one write is a legacy Session's missing model seed, appended once
    in a transaction of its own before the read.
    """
    async with get_db_session(read_only=True) as db:
        session_row = await _owned_session(db, session_id, user_id)
        if await model_seed_current(db, session_row):
            return await _read_model_surface(db, session_row, run_fence)
    async with get_db_session() as db:
        session_row = await prepare_agent_event_write(
            db, session_id=session_id, user_id=user_id, run_fence=run_fence,
        )
        await ensure_model_seed_locked(db, session_row)
    async with get_db_session(read_only=True) as db:
        return await _read_model_surface(db, await _owned_session(db, session_id, user_id), run_fence)


async def _read_model_surface(
    db: AsyncSession,
    session_row: Session,
    run_fence: RunFence | None,
) -> CanonicalModelSurface:
    fold = await load_event_fold_locked(db, session_row)
    surface = await _project_fold(_fold_model_surface, fold)
    # A read transaction commits nothing, and every event it read was committed.
    _publish_fold(fold)
    if run_fence is None or fold.last_event_id is None:
        return surface
    _, run_id, generation = run_fence
    return replace(surface, _checkpoint=_ProjectedPrefix(
        session_row.user_id, run_fence, fold.last_event_id, surface.event_digest,
        surface.replacement_generation, fold.turns_by_run.get((run_id, generation)),
    ))


def model_tool_schema_digest(tools: Mapping[str, Any]) -> str:
    """Hash provider-visible tool schemas without storing the schemas again."""
    payload: dict[str, Any] = {}
    for name, tool in sorted(tools.items()):
        if hasattr(tool, "model_dump"):
            state = tool.model_dump(mode="json")
        elif hasattr(tool, "to_json"):
            state = tool.to_json()
        elif isinstance(tool, Mapping):
            state = dict(tool)
        else:
            parameters = getattr(tool, "parameters", {})
            if hasattr(parameters, "model_json_schema"):
                parameters = parameters.model_json_schema()
            state = {
                "name": getattr(tool, "name", name),
                "description": getattr(tool, "description", ""),
                "parameters": getattr(tool, "raw_schema", None) or parameters,
            }
        payload[str(name)] = _json_copy(state)
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def model_tool_definition_digest(
    definitions: Sequence[Mapping[str, Any]],
    *,
    alternate_definitions: Sequence[Sequence[Mapping[str, Any]]] = (),
) -> str:
    """Hash the exact ordered tool definitions handed to the provider.

    ``model_tool_schema_digest`` is useful before provider serialization.  A
    request checkpoint needs the stricter boundary: provider wrappers, the
    compatibility ``_noop`` definition, and native Tool Search entries are all
    part of the request shape.  Only this digest is persisted; definitions and
    their descriptions never enter ``model.requested``.
    """
    payload = {
        "version": 1,
        "primary": [_json_copy(dict(definition)) for definition in definitions],
        "alternates": [
            [_json_copy(dict(definition)) for definition in alternate]
            for alternate in alternate_definitions
        ],
    }
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def model_prompt_shape_digest(
    *,
    system: Sequence[str],
    messages: Sequence[Mapping[str, Any]],
    model_id: str,
    provider_binding_digest: str,
    tool_schema_digest: str,
    tool_choice: str | None,
    variant: str | None,
    prompt_cache_key: str = "",
    alternate_prompt_shape_digests: Sequence[str] = (),
) -> str:
    """Fingerprint the exact semantic arguments of one provider dispatch.

    The raw prompt (including resolved image data) is used only inside this
    one-way computation and is never returned or written to the Event Log.
    Binding and serialized-tool digests bind provider-only request structure
    without copying credentials, headers, or tool descriptions into the
    checkpoint payload.
    """
    for name, value in {
        "provider_binding_digest": provider_binding_digest,
        "tool_schema_digest": tool_schema_digest,
    }.items():
        if not re.fullmatch(r"[0-9a-f]{64}", str(value or "").lower()):
            raise ValueError(f"{name} must be a full lowercase SHA-256 digest")
    alternates = []
    for value in alternate_prompt_shape_digests:
        digest = str(value or "").lower()
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError(
                "alternate_prompt_shape_digests must contain full lowercase "
                "SHA-256 digests"
            )
        alternates.append(digest)
    payload = {
        "version": 1,
        "system": _json_copy(list(system)),
        "messages": _json_copy([dict(message) for message in messages]),
        "model_id": str(model_id),
        "provider_binding_digest": provider_binding_digest.lower(),
        "tool_schema_digest": tool_schema_digest.lower(),
        "tool_choice": tool_choice,
        "variant": variant,
        # This is already a salted, non-reversible tenant/session affinity
        # digest. Binding it here proves the request-level cache parameter
        # without persisting raw tenant identity.
        "prompt_cache_key": str(prompt_cache_key or ""),
        "alternate_prompt_shape_digests": alternates,
    }
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


async def checkpoint_model_request(
    session_id: str,
    *,
    user_id: str,
    run_fence: RunFence,
    request_id: str,
    model_id: str,
    provider_binding_digest: str,
    tool_schema_digest: str,
    prompt_shape_digest: str,
    expected_event_sequence: int,
    expected_event_digest: str,
    projected_candidate: CanonicalModelSurface | None = None,
    turn_id: str | None = None,
    step_id: str | None = None,
    message_id: str | None = None,
    kind_context: dict | None = None,
    resource_context: Callable[[AsyncSession, Session], Awaitable[dict | None]] | None = None,
) -> CanonicalModelSurface:
    """CAS and cite the exact Event prefix immediately before dispatch.

    Callers must first build their complete provider request from a canonical
    candidate Surface.  This transaction refuses to append a checkpoint if
    any Event arrived while that request was being built; the caller must
    re-project and rebuild instead of sending the stale payload. A projected
    candidate lets dispatch reuse its detached model view once this lock
    confirms the same immutable head. Other callers receive a fresh view.
    ``resource_context`` binds the request to its execution space in this
    transaction (agent.execution_space.request_context_capture).
    """
    digests = {
        "provider_binding_digest": provider_binding_digest,
        "tool_schema_digest": tool_schema_digest,
        "prompt_shape_digest": prompt_shape_digest,
        "expected_event_digest": expected_event_digest,
    }
    for name, value in digests.items():
        if not re.fullmatch(r"[0-9a-f]{64}", str(value or "").lower()):
            raise ValueError(f"{name} must be a full lowercase SHA-256 digest")
    if not isinstance(expected_event_sequence, int) or expected_event_sequence < 1:
        raise ValueError("expected_event_sequence must be a positive integer")
    if not request_id or len(request_id) > 256:
        raise ValueError("request_id must be 1..256 characters")

    async with get_db_session() as db:
        session_row = await prepare_agent_event_write(
            db,
            session_id=session_id,
            user_id=user_id,
            run_fence=run_fence,
        )
        from agent.extensions import HoldPoint, require_unheld_locked
        await require_unheld_locked(db, session_row, HoldPoint.CHECKPOINT)
        proof = projected_candidate._checkpoint if projected_candidate is not None else None
        if (proof is not None and proof.run_fence == run_fence and proof.user_id == user_id
                and projected_candidate.session_id == session_id
                and proof.digest == projected_candidate.event_digest == expected_event_digest.lower()
                and projected_candidate.replacement_generation == proof.replacement_generation
                and projected_candidate.event_sequence == expected_event_sequence):
            # Event IDs are immutable and unique, the same invariant used by load_event_fold_locked.
            # Recheck the owner-scoped head while holding the writer fence, even on a cache hit.
            head = (await db.execute(select(AgentEvent.id, AgentEvent.sequence).where(
                AgentEvent.session_id == session_id, AgentEvent.user_id == user_id,
            ).order_by(AgentEvent.sequence.desc()).limit(1))).one_or_none()
            if head != (proof.event_id, expected_event_sequence):
                raise AgentEventPrefixDriftError("Agent event prefix drift before model dispatch")
            snapshot = projected_candidate
            checkpoint_turn_id = proof.turn_id or turn_id
        else:
            await ensure_model_seed_locked(db, session_row)
            fold = await load_event_fold_locked(db, session_row)
            if fold.sequence != expected_event_sequence or fold.digest != expected_event_digest.lower():
                raise AgentEventPrefixDriftError(
                    "Agent event prefix drift before model dispatch: "
                    f"expected sequence {expected_event_sequence} digest {expected_event_digest.lower()}, "
                    f"found sequence {fold.sequence} digest {fold.digest}")
            snapshot = await _project_fold(_fold_model_surface, fold)
            _, request_run_id, request_generation = run_fence
            checkpoint_turn_id = fold.turns_by_run.get((request_run_id, request_generation), turn_id)
        payload: dict[str, Any] = {
            "request_id": request_id,
            "session_id": session_id,
            "event_sequence": snapshot.event_sequence,
            "event_digest": snapshot.event_digest,
            "replacement_generation": snapshot.replacement_generation,
            "model_id": model_id,
            "provider_binding_digest": provider_binding_digest.lower(),
            "tool_schema_digest": tool_schema_digest.lower(),
            "prompt_shape_digest": prompt_shape_digest.lower(),
        }
        if kind_context:
            # What the session's kind records of its step view (agent.extensions.SessionKindPolicy).
            payload.update(session_kind(session_row).model_request_context(kind_context) or {})
        if resource_context is not None:
            context = await resource_context(db, session_row)
            if context is not None:
                payload["resource_context"] = context
        await append_agent_event_locked(
            db,
            session_row,
            kind="model.requested",
            payload=payload,
            run_fence=run_fence,
            turn_id=checkpoint_turn_id,
            step_id=step_id,
            message_id=message_id,
            idempotency_key=f"model-request:{request_id}",
        )
        return snapshot
