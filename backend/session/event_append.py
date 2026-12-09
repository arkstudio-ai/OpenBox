"""Appending to the canonical Agent event log, and the states events carry.

``messages``/``parts`` and ``internal_parts`` are read models of the log
(``session.event_fold`` folds it). Every mutation is appended in the same
owner/fenced transaction as its read-model write: ``prepare_agent_event_write``
takes that fence, ``append_agent_event_locked`` appends one event under it.
A change to the transcript rows and its events is written by
``session.transcript_writer`` alone; other events here are evidence.

Legacy Sessions are upgraded lazily: their current relational Surface is
captured once, followed by one private model seed.  After that boundary no
Agent context reader is allowed to fall back to mutable SQL rows.

Provider errors and provider-owned metadata are sanitized at the write
boundaries below, before SQL, events and SSE see them.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Any

from sqlalchemy import JSON, event as sa_event, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from agent.extensions import transient_operation
from core.identifier import ascending
from db.models.agent_event import AgentEvent
from db.models.internal_part import InternalPart
from db.models.message import Message
from db.models.part import Part, PRIVATE_TOOL_PART_FIELDS, public_part_data
from db.models.session import Session
from session.event_fold import (
    EVENT_SCHEMA_VERSION,
    IGNORABLE,
    MODEL_SURFACE_SCHEMA_VERSION,
    SURFACE_SCHEMA_VERSION,
    AgentEventProjectionError,
    RunFence,
    _canonical_bytes,
    _ignorable,
    _json_copy,
    _without_ignorable,
    readable_versions,
)
from session.internal_parts import begin_session_write


# Provider errors and provider-owned metadata are not public transcript data.
# This denylist is deliberately *not* applied to an arbitrary event payload:
# user text, tool inputs/outputs and ordinary structured content must survive
# byte-for-byte (apart from PostgreSQL's unsupported NUL byte).  Callers apply
# it only at the narrow provider-error/private-metadata write boundaries.
_PRIVATE_NORMALIZED_KEYS = {
    re.sub(r"[^a-z0-9]", "", key.casefold())
    for key in {
        *PRIVATE_TOOL_PART_FIELDS,
        "provider_id",
        "provider_headers",
        "headers",
        "authorization",
        "api_key",
        "apikey",
        "access_key",
        "secret_access_key",
        "credential",
        "credentials",
        "password",
        "private_key",
        "client_secret",
        "access_token",
        "refresh_token",
        "token",
        "secret",
    }
}
_PRIVATE_NORMALIZED_SUFFIXES = (
    "authorization",
    "apikey",
    "accesskey",
    "secretaccesskey",
    "credential",
    "credentials",
    "password",
    "privatekey",
    "clientsecret",
    "accesstoken",
    "refreshtoken",
    "providerheaders",
)
_SECRET_ASSIGNMENT_RE = re.compile(
    r"(?i)(\b(?:[a-z0-9]+[_-])*(?:authorization|api[_-]?key|"
    r"secret[_-]?access[_-]?key|access[_-]?token|refresh[_-]?token|"
    r"auth[_-]?token|session[_-]?token|password|client[_-]?secret|"
    r"private[_-]?key)\b\s*[:=]\s*(?:bearer\s+)?[\"']?)"
    r"([^\s,;}\"']+)"
)
_PROVIDER_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")


def _is_private_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
    return normalized in _PRIVATE_NORMALIZED_KEYS or normalized.endswith(
        _PRIVATE_NORMALIZED_SUFFIXES
    )


def sanitize_provider_private(value: Any) -> Any:
    """Remove credentials from a provider-owned error/metadata subtree."""
    if isinstance(value, Mapping):
        return {
            str(key): sanitize_provider_private(item)
            for key, item in value.items()
            if not _is_private_key(str(key))
        }
    if isinstance(value, (list, tuple)):
        return [sanitize_provider_private(item) for item in value]
    if isinstance(value, str):
        value = _SECRET_ASSIGNMENT_RE.sub(r"\1[REDACTED]", value)
        return _PROVIDER_KEY_RE.sub("sk-[REDACTED]", value)
    return value


def sanitize_message_error(value: Any) -> dict[str, Any] | None:
    """Sanitize one provider failure before SQL, events and SSE see it."""
    if value is None:
        return None
    sanitized = sanitize_provider_private(value)
    if isinstance(sanitized, Mapping):
        return dict(sanitized)
    return {"message": str(sanitized)}


def _memory_marker(data: Mapping[str, Any]) -> str:
    """What a memory read keeps in chat history: references, never the text."""
    metadata = data.get("metadata")
    refs = metadata.get("transient_memory_refs") if isinstance(metadata, Mapping) else None
    references = refs.get("references") if isinstance(refs, Mapping) else None
    return json.dumps({"status": "stored_without_text",
                       "references": references if isinstance(references, list) else [],
                       "note": "Memory text is read fresh for the assistant and never kept in chat history."},
                      ensure_ascii=False)


def strip_memory_text(data: dict[str, Any]) -> dict[str, Any]:
    """Replace a memory read's output with references; other parts pass through.

    That text belongs to its person alone: workspace members can open this
    chat, and the assistant re-reads the text under current permissions when
    it needs it (memory.tool_projection). Also applied when history is read,
    for parts saved before this rule.
    """
    if str(data.get("type") or "") != "tool":
        return data
    if data.get("tool") == "memory_forget":
        # The owner reads the detailed card through the question API. Shared
        # history (including cards saved before this rule) keeps no summary.
        data = deepcopy(data)
        for container in (data, data.get("state")):
            if isinstance(container, dict) and isinstance(container.get("metadata"), dict):
                if "questions" in container["metadata"]:
                    container["metadata"]["questions"] = ["确认是否忘记这条记忆。"]
        return data
    if not transient_operation(data.get("tool"), data):
        return data
    data = dict(data)
    if data.get("output"):
        data["output"] = _memory_marker(data)
    state = data.get("state")
    if isinstance(state, Mapping) and state.get("output"):
        data["state"] = {**dict(state), "output": _memory_marker(data)}
    return data


def sanitize_public_part_data(value: Mapping[str, Any]) -> dict[str, Any]:
    """Sanitize only provider-owned fields of an otherwise exact Part body."""
    data = strip_memory_text(deepcopy(dict(value)))
    if str(data.get("type") or "") == "tool":
        if data.get("metadata") is not None:
            data["metadata"] = sanitize_provider_private(data["metadata"])
        if data.get("error") is not None:
            data["error"] = sanitize_provider_private(data["error"])
        state = data.get("state")
        if isinstance(state, Mapping):
            state_copy = deepcopy(dict(state))
            if state_copy.get("metadata") is not None:
                state_copy["metadata"] = sanitize_provider_private(
                    state_copy["metadata"]
                )
            if state_copy.get("error") is not None:
                state_copy["error"] = sanitize_provider_private(
                    state_copy["error"]
                )
            data["state"] = state_copy
    return data


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def public_message_state(row: Message) -> dict[str, Any]:
    """The complete public relational Message state, excluding provider wire data."""
    tokens = deepcopy(row.tokens)
    if isinstance(tokens, dict):
        tokens.pop("context_progress", None)
    return _json_copy({
        "id": row.id,
        "session_id": row.session_id,
        "role": row.role,
        "created_at": _iso(row.created_at),
        "client_message_id": row.client_message_id,
        "agent": row.agent,
        # Assistant model identity is stored in ``model_id``; user messages
        # store the requested/base selection in ``model``. Keeping this role
        # mapping identical to the reconnect API prevents a live model badge
        # from disappearing after refresh without exposing ``provider_id``.
        "model": row.model_id if row.role == "assistant" else row.model,
        "variant": row.variant,
        "parent_id": row.parent_id,
        "finish": row.finish,
        "summary": row.summary,
        "tokens": tokens,
        "error": sanitize_message_error(row.error),
        "reaction": row.reaction,
        "reaction_reason": row.reaction_reason,
        "format": deepcopy(row.format),
        "structured": deepcopy(row.structured),
    })


def public_part_state(row: Part) -> dict[str, Any]:
    """The public Part row; replay identity columns never enter the payload."""
    return _json_copy({
        "id": row.id,
        "message_id": row.message_id,
        "session_id": row.session_id,
        "type": row.type,
        "created_at": _iso(row.created_at),
        "data": sanitize_public_part_data(
            public_part_data(deepcopy(row.data or {}))
        ),
    })


def private_part_state(row: Part) -> dict[str, Any] | None:
    """Return validated API-hidden replay identity for a ToolPart."""
    values = {
        "canonical_tool_id": row.canonical_tool_id,
        "wire_tool_name": row.wire_tool_name,
        "provider_binding_digest": row.provider_binding_digest,
        "provider_dialect": row.provider_dialect,
        "stream_seq": row.stream_seq,
    }
    present = [value is not None for value in values.values()]
    if not any(present):
        return None
    if not all(present):
        raise AgentEventProjectionError("partial ToolPart replay identity")
    digest = str(values["provider_binding_digest"] or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise AgentEventProjectionError("invalid ToolPart provider binding digest")
    sequence = values["stream_seq"]
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 0:
        raise AgentEventProjectionError("invalid ToolPart stream sequence")
    return _json_copy({**values, "provider_binding_digest": digest})


def private_provider_state(row: InternalPart) -> dict[str, Any]:
    """Return replay data safe to retain in canonical private Agent history."""
    digest = str(row.capability_key_digest or "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise AgentEventProjectionError("invalid provider replay binding digest")
    if row.stream_seq < 0 or row.origin_seq < 1:
        raise AgentEventProjectionError("invalid provider replay ordering")
    return _json_copy({
        "id": row.id,
        "message_id": row.message_id,
        "kind": row.kind,
        "capability_key_digest": digest,
        "response_chain_id": row.response_chain_id,
        "stream_seq": row.stream_seq,
        "origin_seq": row.origin_seq,
        "dedupe_key": row.dedupe_key,
        "data": sanitize_provider_private(deepcopy(row.data or {})),
        "created_at": _iso(row.created_at),
    })


async def prepare_agent_event_write(
    db: AsyncSession,
    *,
    session_id: str,
    user_id: str,
    run_fence: RunFence | None,
) -> Session:
    """Acquire the sequence/read-model transaction fence.

    PostgreSQL serializes by the owning Session row. Desktop SQLite acquires a
    write transaction before its first read. If this is an Agent-owned write,
    the existing Driver exact fence is held until this transaction commits.
    """
    await begin_session_write(db)
    if run_fence is not None:
        from agent.driver import assert_run_fence_locked
        from question import runtime

        # Load and lock the row once. Lock order remains Session -> Driver;
        # execution revocation is checked afterwards while both locks hold.
        session_row = await runtime.lock_for_write(db, session_id, user_id)
        await assert_run_fence_locked(db, run_fence, session_id=session_id, user_id=user_id,
                                      session_locked=True)
        ticket = runtime.bound_ticket(session_id)
        if ticket is not None:
            execution = await runtime.execution_locked(db, session_id, user_id)
            # The exact fence above found the fence's run holding the Driver row:
            # the write rule needs no second read of it for that run's writes.
            await runtime.assert_current_locked(
                db, execution, session_id, **({"serving_run_id": ticket.run_id} if ticket.run_id == run_fence[1] else {}))
        return session_row
    from session.internal_parts import lock_fenced
    return await lock_fenced(db, session_id, user_id)


# What this transaction has already read from the logs it holds locked, so a
# transaction that appends several events reads each fact once:
#
# - ``logged``: Sessions whose log it has seen non-empty (seeded, or found with
#   an event); ``ensure_surface_seed_locked`` has nothing more to do for them.
# - ``run_turns``: the logical turn of a (Session, run, generation), from its
#   first ``turn.started`` (the transcript writer's). A later event cannot
#   precede that one.
#
# Both are forgotten when the transaction (or a savepoint) ends. Forgetting is
# always safe; it costs one more read.
_LOG_MEMO = "agent_event_log_memo"


@dataclass(slots=True)
class _LogMemo:
    logged: set[str] = field(default_factory=set)
    run_turns: dict[tuple[str, str, int], str] = field(default_factory=dict)


def _log_memo(db: AsyncSession) -> _LogMemo:
    session = db.sync_session
    memo = session.info.get(_LOG_MEMO)
    if memo is None:
        memo = session.info[_LOG_MEMO] = _LogMemo()
        sa_event.listen(session, "after_commit", _forget_log_memo)
        sa_event.listen(session, "after_soft_rollback", _forget_log_memo)
    return memo


def _forget_log_memo(session, *_args) -> None:
    memo = session.info.get(_LOG_MEMO)
    if memo is not None:
        memo.logged.clear()
        memo.run_turns.clear()


def _event_key(
    *,
    kind: str,
    run_id: str | None,
    generation: int | None,
    turn_id: str | None,
    step_id: str | None,
    message_id: str | None,
    part_id: str | None,
    tool_call_id: str | None,
    payload: dict[str, Any],
    idempotency_key: str | None,
    event_id: str,
) -> str:
    associations = {
        "kind": kind,
        "run_id": run_id,
        "generation": generation,
        "turn_id": turn_id,
        "step_id": step_id,
        "message_id": message_id,
        "part_id": part_id,
        "tool_call_id": tool_call_id,
    }
    if idempotency_key is not None:
        # The caller-provided logical identity is stable across retries. The
        # stored-row comparison below then rejects a changed payload instead
        # of silently accepting a second meaning for the same operation.
        identity = {"idempotency_key": idempotency_key, **associations}
    else:
        # State may legitimately return to an earlier value (A -> B -> A).
        # A payload-derived key would mistake that third transition for a
        # retry of the first and silently leave projection behind the read
        # model.  Ordinary transitions therefore get an occurrence identity;
        # callers use ``idempotency_key`` only when they possess a genuine,
        # stable operation id.
        identity = {"event_id": event_id, **associations, "payload": payload}
    return hashlib.sha256(_canonical_bytes(identity)).hexdigest()


async def append_agent_event_locked(
    db: AsyncSession,
    session_row: Session,
    *,
    kind: str,
    payload: Mapping[str, Any],
    run_fence: RunFence | None = None,
    turn_id: str | None = None,
    step_id: str | None = None,
    message_id: str | None = None,
    part_id: str | None = None,
    tool_call_id: str | None = None,
    idempotency_key: str | None = None,
) -> AgentEvent:
    """Append one immutable event while the owning Session row is locked."""
    if not kind or len(kind) > 48:
        raise ValueError("Agent event kind must be 1..48 characters")
    run_id: str | None = None
    generation: int | None = None
    if run_fence is not None:
        fence_session_id, run_id, generation = run_fence
        if fence_session_id != session_row.id:
            raise ValueError("Agent event run fence targets another session")
        if not run_id or isinstance(generation, bool) or generation < 1:
            raise ValueError("Agent event run identity is invalid")

    clean_payload = _json_copy({**_without_ignorable(payload), "version": EVENT_SCHEMA_VERSION})
    if _ignorable(kind):
        clean_payload[IGNORABLE] = True
    event_id = ascending("aevt")
    key = _event_key(
        kind=kind,
        run_id=run_id,
        generation=generation,
        turn_id=turn_id,
        step_id=step_id,
        message_id=message_id,
        part_id=part_id,
        tool_call_id=tool_call_id,
        payload=clean_payload,
        idempotency_key=idempotency_key,
        event_id=event_id,
    )
    if idempotency_key is not None:
        existing = (
            await db.execute(
                select(AgentEvent).where(
                    AgentEvent.session_id == session_row.id,
                    AgentEvent.event_key == key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            expected = (
                existing.user_id == session_row.user_id
                and existing.kind == kind
                and existing.run_id == run_id
                and existing.generation == generation
                and existing.turn_id == turn_id
                and existing.step_id == step_id
                and existing.message_id == message_id
                and existing.part_id == part_id
                and existing.tool_call_id == tool_call_id
                and _without_ignorable(existing.payload) == _without_ignorable(clean_payload)
            )
            if not expected:
                raise AgentEventProjectionError("Agent event idempotency conflict")
            return existing

    sequence = select(func.coalesce(func.max(AgentEvent.sequence), 0) + 1).where(
        AgentEvent.session_id == session_row.id
    ).scalar_subquery()
    event = AgentEvent(
        id=event_id,
        session_id=session_row.id,
        user_id=session_row.user_id,
        sequence=sequence,
        event_key=key,
        kind=kind,
        run_id=run_id,
        generation=generation,
        turn_id=turn_id,
        step_id=step_id,
        message_id=message_id,
        part_id=part_id,
        tool_call_id=tool_call_id,
        payload=clean_payload,
        created_at=datetime.now(timezone.utc),
    )
    db.add(event)
    await db.flush()
    _log_memo(db).logged.add(session_row.id)
    return event


async def _surface_snapshot_locked(
    db: AsyncSession,
    session_row: Session,
) -> dict[str, Any]:
    messages, parts = await _surface_rows_locked(db, session_row)
    return surface_snapshot_of(session_row.id, messages, parts)


async def _surface_rows_locked(db: AsyncSession, session_row: Session) -> tuple[list[Message], list[Part]]:
    """The Session's Message and Part rows in Surface order."""
    messages = list((await db.execute(
        select(Message).where(
            Message.session_id == session_row.id,
            Message.user_id == session_row.user_id,
        ).order_by(Message.created_at, Message.id)
    )).scalars().all())
    parts: list[Part] = []
    if messages:
        # Like main's unbounded history reader, a legacy seed must not grow
        # one SQL bind per message (asyncpg caps a statement at 32767). Join
        # the owned Messages to preserve both sides' isolation predicates.
        parts = list((await db.execute(
            select(Part).join(Message, Part.message_id == Message.id).where(
                Message.session_id == session_row.id,
                Message.user_id == session_row.user_id,
                Part.session_id == session_row.id,
                Part.user_id == session_row.user_id,
            ).order_by(Part.created_at, Part.id)
        )).scalars().all())
    return messages, parts


def surface_snapshot_of(session_id: str, messages: Sequence[Message], parts: Sequence[Part]) -> dict[str, Any]:
    """The public Surface of these loaded rows; reads only loaded columns, so a thread may build it."""
    by_message: dict[str, list[dict[str, Any]]] = {}
    for part in parts:
        by_message.setdefault(part.message_id, []).append(public_part_state(part))
    return {
        "version": SURFACE_SCHEMA_VERSION,
        "session_id": session_id,
        "messages": [
            {**public_message_state(message), "parts": by_message.get(message.id, [])}
            for message in messages
        ],
    }


async def _sanitize_read_model_locked(
    db: AsyncSession,
    session_row: Session,
) -> None:
    """Normalize legacy provider-owned fields before seeding the read model."""
    messages = list((await db.execute(select(Message).where(
        Message.session_id == session_row.id,
        Message.user_id == session_row.user_id,
    ))).scalars().all())
    for row in messages:
        safe_error = sanitize_message_error(row.error)
        if row.error != safe_error:
            row.error = safe_error
    if messages:
        parts = list((await db.execute(select(Part).join(Message, Part.message_id == Message.id).where(
            Message.session_id == session_row.id,
            Message.user_id == session_row.user_id,
            Part.session_id == session_row.id,
            Part.user_id == session_row.user_id,
        ))).scalars().all())
        for row in parts:
            safe_data = sanitize_public_part_data(
                public_part_data(deepcopy(row.data or {}))
            )
            if row.data != safe_data:
                row.data = safe_data
    await db.flush()


async def _model_snapshot_locked(
    db: AsyncSession,
    session_row: Session,
) -> dict[str, Any]:
    """Capture private replay read models for a one-time legacy seed."""
    part_rows = list((await db.execute(select(Part).where(
        Part.session_id == session_row.id,
        Part.user_id == session_row.user_id,
    ).order_by(Part.created_at, Part.id))).scalars().all())
    part_replay = {
        row.id: identity
        for row in part_rows
        if (identity := private_part_state(row)) is not None
    }
    provider_rows = list((await db.execute(select(InternalPart).where(
        InternalPart.session_id == session_row.id,
        InternalPart.user_id == session_row.user_id,
        InternalPart.kind != "tool_reveal",
    ).order_by(InternalPart.origin_seq, InternalPart.id))).scalars().all())
    return {
        "version": MODEL_SURFACE_SCHEMA_VERSION,
        "part_replay": part_replay,
        "provider_replay": [private_provider_state(row) for row in provider_rows],
    }


async def ensure_surface_seed_locked(
    db: AsyncSession,
    session_row: Session,
) -> AgentEvent | None:
    """Capture legacy relational rows once before the first canonical mutation."""
    logged = _log_memo(db).logged
    if session_row.id in logged:
        return None
    existing = (await db.execute(
        select(AgentEvent.id).where(AgentEvent.session_id == session_row.id).limit(1)
    )).scalar_one_or_none()
    if existing is not None:
        logged.add(session_row.id)
        return None
    await _sanitize_read_model_locked(db, session_row)
    snapshot = await _surface_snapshot_locked(db, session_row)
    model = await _model_snapshot_locked(db, session_row)
    return await append_agent_event_locked(
        db,
        session_row,
        kind="surface.seed",
        payload={"surface": snapshot, "model": model},
        idempotency_key=f"surface-seed:{SURFACE_SCHEMA_VERSION}",
    )


async def _model_seed_markers(db: AsyncSession, session_row: Session) -> list[Any]:
    """The model versions of the first two seed events: one statement on a warm log."""
    # Seed payloads may contain the entire pre-migration transcript. Only the
    # model version and the existence of a second marker matter on a warm log.
    version = type_coerce(AgentEvent.payload, JSON)[("model", "version")]
    return list((await db.execute(select(version).where(
        AgentEvent.session_id == session_row.id,
        AgentEvent.kind.in_(("surface.seed", "surface.model_seed")),
    ).order_by(AgentEvent.sequence).limit(2))).scalars().all())


def _model_seeded(markers: Sequence[Any]) -> bool:
    return bool(markers) and (markers[0] in readable_versions("model_surface") or len(markers) > 1)


async def model_seed_current(db: AsyncSession, session_row: Session) -> bool:
    """Whether the log already holds the model seed ``ensure_model_seed_locked`` would append."""
    return _model_seeded(await _model_seed_markers(db, session_row))


def model_seed_folded(db: AsyncSession, session_row: Session, fold) -> bool:
    """``model_seed_current`` from the fold of the log this transaction read, without its statement."""
    if not _model_seeded(fold.seed_markers):
        return False
    # As ensure_model_seed_locked: a later write of this transaction skips its probe.
    _log_memo(db).logged.add(session_row.id)
    return True


async def ensure_model_seed_locked(
    db: AsyncSession,
    session_row: Session,
) -> AgentEvent | None:
    """Ensure public and model initialization, returning any newly appended seed."""
    markers = await _model_seed_markers(db, session_row)
    if markers:
        _log_memo(db).logged.add(session_row.id)
    if _model_seeded(markers):
        return None
    if not markers:
        # A new public seed includes the model snapshot. Logs with events but
        # no markers retain the legacy private-only bootstrap below.
        seed = await ensure_surface_seed_locked(db, session_row)
        if seed is not None:
            return seed
    await _sanitize_read_model_locked(db, session_row)
    model = await _model_snapshot_locked(db, session_row)
    return await append_agent_event_locked(
        db,
        session_row,
        kind="surface.model_seed",
        payload={"model": model},
        idempotency_key=f"surface-model-seed:{MODEL_SURFACE_SCHEMA_VERSION}",
    )
