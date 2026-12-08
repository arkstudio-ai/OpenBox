"""Canonical append-only Agent history and deterministic Surface projections.

``agent_events`` is the Agent kernel's source of truth.  The public projector
rebuilds the API/UI Surface without private replay data; the model projector
rebuilds the exact model-visible Surface plus API-hidden tool/provider replay
identity.  ``messages``/``parts`` and ``internal_parts`` are rebuildable read
models only.  Every mutation is appended in the same owner/fenced transaction
as its read-model write, and projection fails closed on a sequence gap.

Legacy Sessions are upgraded lazily: their current relational Surface is
captured once, followed by one private model seed.  After that boundary no
Agent context reader is allowed to fall back to mutable SQL rows.

Before every provider attempt the Loop freezes the complete provider-shaped
request, hashes it without persisting prompt bytes, then appends
``model.requested`` with an expected sequence+digest compare-and-swap.  Event
drift forces a fresh projection and payload build; a stale payload is never
sent after its checkpoint.

Kinds.  The kernel lists its own kinds; a product registers the evidence kinds
it appends at startup (``KernelExtensions.add_evidence_kinds``).  Evidence is
what no projection is built from, and append marks it ``ignorable: true`` in
the payload.  The fold skips an unknown kind that carries the mark and refuses
one that does not, so a session written by a newer release, or by a product
this process does not run, still loads after a rollback.

Versions.  Three stored formats carry a version: the event payload, the
public Surface seed and the model Surface seed.  Readers work in version N
(``FORMAT_VERSIONS``) and accept N and N - 1: each step has one upgrade
function from N - 1 to N (``FORMAT_UPGRADES``), which the fold applies as it
reads; a value from before N - 1 is readable only while the older steps are
kept.  ``project_private_event_state`` and ``rebuild_sql_read_model_from_events``
still read stored payloads directly, so a bump checks them too.  Stored events
are never rewritten, and prefix digests cite the stored bytes.
A version no upgrade reaches, or one newer than N, is refused.  A bump takes
two releases so a rollback never meets a version it cannot read: the first
raises ``FORMAT_VERSIONS`` to N and adds the upgrade while writers keep
writing N - 1 (the ``*_SCHEMA_VERSION`` constants); the second raises the
writer's constant to N.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import asyncio
import hashlib
import json
import os
import re
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import JSON, delete, event as sa_event, func, select, type_coerce
from sqlalchemy.ext.asyncio import AsyncSession

from agent.extensions import evidence_kinds, session_kind, transient_operation
from core.identifier import ascending
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.internal_part import InternalPart
from db.models.message import Message
from db.models.part import Part, PRIVATE_TOOL_PART_FIELDS, public_part_data
from db.models.session import Session
from models.message import MessageWithParts
from session.internal_parts import begin_session_write


EVENT_SCHEMA_VERSION = 1
SURFACE_SCHEMA_VERSION = 1
MODEL_SURFACE_SCHEMA_VERSION = 1
#: The version readers work in, per stored format: an event payload, a public
#: Surface seed, a model Surface seed. Writers write the constants above, which
#: may trail these by one step during a bump ("Versions" in the module doc).
FORMAT_VERSIONS = {
    "event": EVENT_SCHEMA_VERSION,
    "surface": SURFACE_SCHEMA_VERSION,
    "model_surface": MODEL_SURFACE_SCHEMA_VERSION,
}
#: One upgrade per step and format: ``FORMAT_UPGRADES[format][v](kind, value)``
#: returns a new value at ``v + 1`` (``kind`` is the event's). Applied on read;
#: nothing stored is rewritten. Empty while every format is at its first version.
FORMAT_UPGRADES: dict[str, dict[int, Callable[[str, dict[str, Any]], dict[str, Any]]]] = {
    "event": {},
    "surface": {},
    "model_surface": {},
}
RunFence = tuple[str, str, int]
# Replay is pure CPU work. Keep a long transcript from stalling unrelated
# SSE streams on the ASGI loop, as trajectory file hashing already does.
PROJECTION_THREAD_MIN_EVENTS = 128
_PROJECTION_FIELDS = (
    "session_id", "sequence", "event_key", "kind", "run_id", "generation",
    "turn_id", "step_id", "message_id", "part_id", "tool_call_id", "payload",
)


class AgentEventProjectionError(ValueError):
    """The immutable stream cannot be projected without guessing."""


class AgentEventPrefixDriftError(AgentEventProjectionError):
    """A caller tried to dispatch against a prefix that is no longer current."""


@dataclass(frozen=True, slots=True)
class ProviderReplayRecord:
    """API-hidden provider transcript item reconstructed from Agent events."""

    id: str
    message_id: str
    kind: str
    capability_key_digest: str
    response_chain_id: str
    stream_seq: int
    origin_seq: int
    dedupe_key: str | None
    data: dict[str, Any]
    created_at: str


@dataclass(frozen=True, slots=True)
class _ProjectedPrefix:
    """Identity of a model view read under the dispatching run's fence."""

    user_id: str
    run_fence: RunFence
    event_id: str
    digest: str
    replacement_generation: int
    turn_id: str | None


@dataclass(frozen=True, slots=True)
class CanonicalModelSurface:
    """One immutable Agent-event prefix and its model-context projection."""

    session_id: str
    event_sequence: int
    event_digest: str
    replacement_generation: int
    messages: tuple[MessageWithParts, ...]
    provider_replay: tuple[ProviderReplayRecord, ...]
    _checkpoint: _ProjectedPrefix | None = field(default=None, repr=False, compare=False)

    def provider_replay_for(
        self,
        capability_key_digest: str,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return private replay grouped by Message for one exact binding."""
        digest = str(capability_key_digest or "").lower()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for record in self.provider_replay:
            if record.capability_key_digest != digest:
                continue
            grouped.setdefault(record.message_id, []).append({
                "stream_seq": record.stream_seq,
                "data": deepcopy(record.data),
            })
        for records in grouped.values():
            records.sort(key=lambda item: int(item["stream_seq"]))
        return grouped


@dataclass(frozen=True, slots=True)
class CanonicalTailRepair:
    repaired_tools: int = 0
    closed_steps: int = 0
    closed_messages: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.repaired_tools or self.closed_steps or self.closed_messages)


class AgentEventParityReport(BaseModel):
    """Machine-readable evidence that canonical events match their read model."""

    model_config = ConfigDict(frozen=True)

    session_id: str
    tracked: bool
    event_count: int
    last_sequence: int
    sequence_contiguous: bool
    projection_matches: bool
    balanced: bool
    require_closed: bool
    open_turn_ids: tuple[str, ...] = ()
    open_step_ids: tuple[str, ...] = ()
    open_tool_part_ids: tuple[str, ...] = ()
    unfinished_message_ids: tuple[str, ...] = ()
    error: str | None = None
    ok: bool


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


def _without_nul(value: Any) -> Any:
    """Remove actual NUL bytes without changing a literal ``\\u0000`` sample."""
    # Most leaves are strings or JSON scalars. Avoid the abstract Mapping
    # check at every leaf of every replayed event.
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {
            str(key).replace("\x00", ""): _without_nul(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_without_nul(item) for item in value]
    if isinstance(value, Mapping):
        return _without_nul(dict(value))
    return value


def json_safe_copy(value: Any) -> Any:
    """Return a detached JSON value while preserving ordinary Unicode text."""
    # Fail before appending if a supposedly canonical payload is not JSON.
    # PostgreSQL JSONB also rejects NUL bytes, so canonicalization strips them
    # before encoding. Replacing the encoded ``\\u0000`` spelling would also
    # corrupt a legitimate user example containing those six literal bytes.
    encoded = json.dumps(
        _without_nul(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return json.loads(encoded)


def _json_copy(value: Any) -> Any:
    return json_safe_copy(value)


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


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
        fence_session_id, run_id, generation = run_fence
        if fence_session_id != session_id:
            from agent.driver import LeaseLostError

            raise LeaseLostError("Agent event fence targets another session")
        from agent.driver import _assert_owned_driver_fence_locked
        from question import runtime

        # Load and lock the row once. Lock order remains Session -> Driver;
        # execution revocation is checked afterwards while both locks hold.
        session_row = await runtime.lock_for_write(db, session_id, user_id)
        await _assert_owned_driver_fence_locked(
            db,
            session_id=session_id,
            user_id=user_id,
            run_id=run_id,
            generation=generation,
        )
        if runtime.bound_ticket(session_id) is not None:
            execution = await runtime.execution_locked(db, session_id, user_id)
            runtime.assert_current_locked(execution, session_id)
        return session_row
    from session.internal_parts import lock_fenced
    return await lock_fenced(db, session_id, user_id)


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
    return event


async def _surface_snapshot_locked(
    db: AsyncSession,
    session_row: Session,
) -> dict[str, Any]:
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
    by_message: dict[str, list[dict[str, Any]]] = {}
    for part in parts:
        by_message.setdefault(part.message_id, []).append(public_part_state(part))
    return {
        "version": SURFACE_SCHEMA_VERSION,
        "session_id": session_row.id,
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
    existing = (await db.execute(
        select(AgentEvent.id).where(AgentEvent.session_id == session_row.id).limit(1)
    )).scalar_one_or_none()
    if existing is not None:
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


async def ensure_model_seed_locked(
    db: AsyncSession,
    session_row: Session,
) -> AgentEvent | None:
    """Ensure public and model initialization, returning any newly appended seed."""
    # Seed payloads may contain the entire pre-migration transcript. Only the
    # model version and the existence of a second marker matter on a warm log.
    version = type_coerce(AgentEvent.payload, JSON)[("model", "version")]
    markers = (await db.execute(select(version).where(
        AgentEvent.session_id == session_row.id,
        AgentEvent.kind.in_(("surface.seed", "surface.model_seed")),
    ).order_by(AgentEvent.sequence).limit(2))).scalars().all()
    if markers:
        if markers[0] in readable_versions("model_surface") or len(markers) > 1:
            return None
    else:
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


async def append_message_events_locked(
    db: AsyncSession,
    session_row: Session,
    message: Message,
    *,
    operation: str,
    run_fence: RunFence | None,
    logical_turn_id: str | None = None,
) -> tuple[AgentEvent, ...]:
    if operation not in {"created", "updated"}:
        raise ValueError("unsupported Message event operation")
    safe_error = sanitize_message_error(message.error)
    if message.error != safe_error:
        message.error = safe_error
        await db.flush()
    state = public_message_state(message)
    turn_id = await _logical_turn_id_locked(
        db,
        session_row,
        message,
        run_fence=run_fence,
        explicit_turn_id=logical_turn_id,
    )
    events: list[AgentEvent] = []
    # A server interruption note records the prior stop. It is context for the
    # next prompt, not another accepted prompt requiring an Assistant answer.
    assistant_stop_note = False
    if (not session_kind(session_row).interruption_note_opens_turn and message.role == "user"
            and str(message.client_message_id or "").startswith("tabort:")):
        bodies = list((await db.scalars(select(Part.data).where(Part.message_id == message.id,
            Part.session_id == session_row.id, Part.user_id == session_row.user_id, Part.type == "text"))).all())
        assistant_stop_note = bool(bodies) and all(
            body.get("synthetic") is True and body.get("origin") == "system_recovery" for body in bodies)
    if operation == "created" and message.role == "user" and not assistant_stop_note:
        existing_start = None
        if run_fence is not None:
            _, run_id, generation = run_fence
            existing_start = (await db.execute(select(AgentEvent.id).where(
                AgentEvent.session_id == session_row.id,
                AgentEvent.run_id == run_id,
                AgentEvent.generation == generation,
                AgentEvent.kind == "turn.started",
                AgentEvent.turn_id == turn_id,
            ).limit(1))).scalar_one_or_none()
        if existing_start is None:
            events.append(await append_agent_event_locked(
                db,
                session_row,
                kind="turn.started",
                payload={"message_id": message.id},
                run_fence=run_fence,
                turn_id=turn_id,
                message_id=message.id,
            ))
    events.append(await append_agent_event_locked(
        db,
        session_row,
        kind=f"message.{operation}",
        payload={"message": state},
        run_fence=run_fence,
        turn_id=turn_id,
        message_id=message.id,
    ))
    terminal = message.role == "assistant" and (
        bool(message.error)
        or (
            message.finish is not None
            and message.finish not in {"tool_calls", "tool-calls", "compact"}
        )
    )
    if operation == "updated" and terminal:
        events.append(await append_agent_event_locked(
            db,
            session_row,
            kind="turn.finished",
            payload={
                "message_id": message.id,
                "finish": message.finish,
                "error": deepcopy(message.error),
            },
            run_fence=run_fence,
            turn_id=turn_id,
            message_id=message.id,
        ))
    return tuple(events)


async def _logical_turn_id_locked(
    db: AsyncSession,
    session_row: Session,
    message: Message,
    *,
    run_fence: RunFence | None,
    explicit_turn_id: str | None = None,
) -> str:
    """Resolve one stable logical Turn across Inbox step boundaries."""
    if explicit_turn_id is not None:
        if not explicit_turn_id or len(explicit_turn_id) > 256:
            raise ValueError("logical turn id must be 1..256 characters")
        return explicit_turn_id
    if run_fence is not None:
        _, run_id, generation = run_fence
        started = (await db.execute(select(AgentEvent.turn_id).where(
            AgentEvent.session_id == session_row.id,
            AgentEvent.run_id == run_id,
            AgentEvent.generation == generation,
            AgentEvent.kind == "turn.started",
            AgentEvent.turn_id.is_not(None),
        ).order_by(AgentEvent.sequence).limit(1))).scalar_one_or_none()
        if started:
            return str(started)
    # A question resume has a fresh run but still answers the same logical
    # turn. Its parent can be a later Inbox steer inside that turn, so the
    # parent Message id is not necessarily the turn id.
    anchor_id = message.id if message.role == "user" else message.parent_id
    if anchor_id:
        inherited = (await db.execute(select(AgentEvent.turn_id).where(
            AgentEvent.session_id == session_row.id,
            AgentEvent.user_id == session_row.user_id,
            AgentEvent.message_id == anchor_id,
            AgentEvent.kind.in_(("turn.started", "message.created")),
            AgentEvent.turn_id.is_not(None),
        ).order_by(AgentEvent.sequence).limit(1))).scalar_one_or_none()
        if inherited:
            return str(inherited)
    return message.id if message.role == "user" else (message.parent_id or message.id)


async def append_part_event_locked(
    db: AsyncSession,
    session_row: Session,
    part: Part,
    message: Message,
    *,
    operation: str,
    run_fence: RunFence | None,
) -> AgentEvent:
    if operation not in {"created", "updated"}:
        raise ValueError("unsupported Part event operation")
    if (
        part.session_id != session_row.id
        or part.user_id != session_row.user_id
        or part.message_id != message.id
    ):
        raise AgentEventProjectionError("Part event crosses its Session owner")
    safe_data = sanitize_public_part_data(
        public_part_data(deepcopy(part.data or {}))
    )
    if part.data != safe_data:
        part.data = safe_data
        await db.flush()
    state = public_part_state(part)
    data = state["data"]
    part_type = str(data.get("type") or part.type)
    turn_id = await _logical_turn_id_locked(
        db,
        session_row,
        message,
        run_fence=run_fence,
    )
    step_id: str | None = message.id if message.role == "assistant" else None
    tool_call_id: str | None = None
    if part_type == "step-start":
        kind = "step.started"
    elif part_type == "step-finish":
        kind = "step.finished"
    elif part_type == "tool":
        raw_call_id = str(data.get("call_id") or part.id)
        tool_call_id = raw_call_id if len(raw_call_id) <= 256 else hashlib.sha256(
            raw_call_id.encode("utf-8")
        ).hexdigest()
        status = getattr(data.get("status"), "value", data.get("status"))
        if status in {"completed", "error"}:
            kind = "tool.result"
        elif operation == "created":
            kind = "tool.called"
        else:
            kind = "tool.updated"
    else:
        kind = f"part.{operation}"
    return await append_agent_event_locked(
        db,
        session_row,
        kind=kind,
        payload={
            "part": state,
            "model": {"tool_identity": private_part_state(part)},
        },
        run_fence=run_fence,
        turn_id=turn_id,
        step_id=step_id,
        message_id=message.id,
        part_id=part.id,
        tool_call_id=tool_call_id,
    )


async def append_surface_remove_locked(
    db: AsyncSession,
    session_row: Session,
    *,
    message_ids: Sequence[str],
    run_fence: RunFence | None = None,
) -> AgentEvent:
    ordered = list(message_ids)
    if not ordered or len(set(ordered)) != len(ordered):
        raise ValueError("Surface removal ids must be non-empty and unique")
    return await append_agent_event_locked(
        db,
        session_row,
        kind="surface.messages_removed",
        payload={"message_ids": ordered},
        run_fence=run_fence,
        message_id=ordered[0],
    )


async def append_provider_replay_event_locked(
    db: AsyncSession,
    session_row: Session,
    row: InternalPart,
    *,
    run_fence: RunFence | None,
) -> AgentEvent:
    """Append one private provider replay item in its SQL insert transaction."""
    if (
        row.session_id != session_row.id
        or row.user_id != session_row.user_id
        or row.kind == "tool_reveal"
    ):
        raise AgentEventProjectionError("provider replay crosses its Session owner")
    replay = private_provider_state(row)
    return await append_agent_event_locked(
        db,
        session_row,
        kind="provider.transcript",
        payload={"provider_replay": replay},
        run_fence=run_fence,
        message_id=row.message_id,
        part_id=row.id,
        idempotency_key=f"provider-replay:{row.id}",
    )


def _event_value(event: AgentEvent | Mapping[str, Any], name: str) -> Any:
    return event.get(name) if isinstance(event, Mapping) else getattr(event, name)


def _model_exclusion_ids(payload: Mapping[str, Any]) -> tuple[str, ...]:
    """Validate one immutable model-only Message exclusion payload."""
    raw_ids = payload.get("message_ids")
    if (
        not isinstance(raw_ids, list)
        or not raw_ids
        or len(raw_ids) > 8
        or any(
            not isinstance(message_id, str)
            or not message_id
            or len(message_id) > 160
            for message_id in raw_ids
        )
    ):
        raise AgentEventProjectionError(
            "model Surface exclusion has invalid Message ids"
        )
    message_ids = tuple(raw_ids)
    if len(set(message_ids)) != len(message_ids):
        raise AgentEventProjectionError(
            "model Surface exclusion has duplicate Message ids"
        )
    reason = payload.get("reason")
    if not isinstance(reason, str) or not reason or len(reason) > 96:
        raise AgentEventProjectionError(
            "model Surface exclusion has an invalid reason"
        )
    source_item_id = payload.get("source_item_id")
    if source_item_id is not None and (
        not isinstance(source_item_id, str)
        or not source_item_id
        or len(source_item_id) > 160
    ):
        raise AgentEventProjectionError(
            "model Surface exclusion has an invalid source item"
        )
    return message_ids


def readable_versions(format: str) -> frozenset[int]:
    """The stored versions of ``format`` this reader accepts: the current one and each one its upgrades reach."""
    current = FORMAT_VERSIONS[format]
    accepted = {current}
    while current - 1 in FORMAT_UPGRADES[format]:
        current -= 1
        accepted.add(current)
    return frozenset(accepted)


def _current_format(format: str, kind: str, value: Mapping[str, Any]) -> dict[str, Any] | None:
    """``value`` in the current version of ``format``, upgraded one step at a time; None when unreadable."""
    current = FORMAT_VERSIONS[format]
    version = value.get("version")
    if version == current:
        return dict(value) if not isinstance(value, dict) else value
    if not isinstance(version, int) or isinstance(version, bool) or version not in readable_versions(format):
        return None
    upgraded: Mapping[str, Any] = value
    while version != current:
        upgraded = FORMAT_UPGRADES[format][version](kind, _json_copy(upgraded))
        version += 1
        if not isinstance(upgraded, Mapping) or upgraded.get("version") != version:
            raise AgentEventProjectionError(f"{format} upgrade did not produce version {version}")
    return dict(upgraded)


def model_excluded_message_ids(
    events: Iterable[AgentEvent | Mapping[str, Any]],
) -> frozenset[str]:
    """Return the monotonic set hidden from model context, never public audit."""
    excluded: set[str] = set()
    for event in events:
        if str(_event_value(event, "kind")) != "surface.model_exclusion":
            continue
        payload = _event_value(event, "payload")
        payload = (_current_format("event", "surface.model_exclusion", payload)
                   if isinstance(payload, Mapping) else None)
        if payload is None:
            raise AgentEventProjectionError(
                "model Surface exclusion has an unsupported payload"
            )
        excluded.update(_model_exclusion_ids(payload))
    return frozenset(excluded)


_PART_EVENT_KINDS = frozenset({
    "part.created",
    "part.updated",
    "step.started",
    "step.finished",
    "tool.called",
    "tool.updated",
    "tool.result",
})
_MODEL_SEED_KINDS = frozenset({"surface.seed", "surface.model_seed", "surface.model_import"})
# Lifecycle and provenance records are immutable evidence only.  A
# compaction replacement describes which projected Surface range its
# summary shadows, while the compatible SQL Surface continues to keep
# the visible transcript rows.  Fork lineage likewise never inserts or
# removes a Message by itself.  These are the kernel's own: a product
# registers the evidence kinds it appends at startup
# (``KernelExtensions.add_evidence_kinds``).
_EVIDENCE_EVENT_KINDS = frozenset({
    "turn.started",
    "turn.finished",
    "turn.recovered",
    "surface.replacement",
    "surface.model_seed",
    "surface.model_import",
    "provider.transcript",
    "model.requested",
    "attachment.delivery_failed",
    "session.forked",
    "inbox.accepted",
    "inbox.claimed",
    "inbox.canceled",
    "inbox.settled",
})
#: Evidence the model fold or the turn map still reads: a reader that did not
#: know one of these would project something else, so none is ignorable.
_PROJECTED_EVIDENCE_KINDS = frozenset({
    "turn.started", "surface.replacement", "surface.model_seed", "surface.model_import", "provider.transcript",
})
#: Every kind the kernel itself appends or projects.
_KERNEL_EVENT_KINDS = _EVIDENCE_EVENT_KINDS | _PART_EVENT_KINDS | _MODEL_SEED_KINDS | {
    "message.created", "message.updated", "surface.messages_removed", "surface.model_exclusion",
}
#: Payload flag of an event no projection is built from. A reader that does not
#: know its kind skips it instead of failing: a newer writer's evidence (or one a
#: product registered only there) must not make the session unreadable after a
#: rollback. The kernel sets it at append, from the kind; callers cannot.
IGNORABLE = "ignorable"


def _ignorable(kind: str) -> bool:
    """Whether an event of ``kind`` is written as skippable evidence."""
    if kind in _PROJECTED_EVIDENCE_KINDS:
        return False
    return kind in _EVIDENCE_EVENT_KINDS or (kind not in _KERNEL_EVENT_KINDS and kind in evidence_kinds())


def _without_ignorable(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key != IGNORABLE}


# Digests of the newest prefixes, for a caller that compares two adjacent ones.
_RECENT_DIGESTS = 256


def _event_id(event: AgentEvent | Mapping[str, Any]) -> str | None:
    value = event.get("id") if isinstance(event, Mapping) else getattr(event, "id", None)
    return str(value) if value is not None else None


def _state_sort_key(state: Mapping[str, Any]) -> tuple[str, str]:
    return str(state.get("created_at") or ""), str(state.get("id") or "")


class EventFold:
    """The canonical projections of one Event prefix, built one event at a time.

    Replaying a whole prefix through ``apply`` is exactly what
    ``project_agent_events`` and ``project_model_agent_events`` do. The fold
    also keeps what the next event needs, so a long-lived Session (the
    personal assistant's single conversation) is not replayed from its first
    event for every model step: ``load_event_fold_locked`` resumes the fold of
    the previous prefix and applies only the events after it.

    A fold is mutated only by ``apply`` on a private copy (``clone``); a fold
    that was published to the cache is never mutated again. Stored message and
    Part states are never mutated either, so copies share them. Errors that
    concern only the model projection are kept and raised by
    ``model_surface``; the public projection behaves as it always has.
    """

    __slots__ = (
        "session_id", "user_id", "model", "sequence", "last_event_id", "digest",
        "recent_digests", "_hasher", "messages", "parts", "_owned_parts", "seeded",
        "identities", "provider_items", "replacements", "has_model_seed",
        "known_message_ids", "unknown_replay_ids", "excluded_message_ids",
        "model_error", "turns_by_run", "turn_refs", "last_turn_ref",
        "last_started_ref", "first_turn_sequence", "parent_turn_refs",
        "last_turn_event", "last_removal_event_id", "shared",
    )

    def __init__(self, *, user_id: str | None = None, model: bool = True) -> None:
        self.session_id: str | None = None
        self.user_id = user_id
        self.model = model
        self.sequence = 0
        self.last_event_id: str | None = None
        self.digest: str | None = None
        self.recent_digests: dict[int, str] = {}
        # The prefix digest hashes the canonical JSON list of every event's
        # immutable state. Feeding the list incrementally keeps that value.
        self._hasher = hashlib.sha256(b"[")
        self.messages: dict[str, dict[str, Any]] = {}
        self.parts: dict[str, dict[str, dict[str, Any]]] = {}
        self._owned_parts: set[str] = set()
        self.seeded = False
        self.identities: dict[str, dict[str, Any]] = {}
        self.provider_items: dict[str, dict[str, Any]] = {}
        self.replacements: list[dict[str, Any]] = []
        self.has_model_seed = False
        self.known_message_ids: set[str] = set()
        self.unknown_replay_ids: set[str] = set()
        self.excluded_message_ids: set[str] = set()
        self.model_error: Exception | None = None
        self.turns_by_run: dict[tuple[str, int], str] = {}
        self.turn_refs: dict[str, frozenset[tuple[tuple[str, int], str]]] = {}
        self.last_turn_ref: dict[str, tuple[tuple[str, int], str]] = {}
        self.last_started_ref: dict[str, tuple[tuple[str, int], str]] = {}
        # Question resumes written before a run anchored itself name their
        # parent User as the turn. turn_index() maps them to that User's turn:
        # where each Message first joined a run, the first/last sequence of
        # such Assistant events per (Message, run, turn) and whether that
        # reference also has other events, and each Message's newest event.
        self.first_turn_sequence: dict[str, int] = {}
        self.parent_turn_refs: dict[tuple[str, tuple[str, int], str], tuple[int, int, bool]] = {}
        self.last_turn_event: dict[str, tuple[int, bool]] = {}
        self.last_removal_event_id: str | None = None
        self.shared = False

    @classmethod
    def replay(cls, events: Iterable[AgentEvent | Mapping[str, Any]], *, model: bool = True) -> "EventFold":
        fold = cls(model=model)
        for event in events:
            fold.apply(event)
        if not fold.sequence:
            raise AgentEventProjectionError("Session has no canonical Agent events")
        return fold

    def clone(self) -> "EventFold":
        """A private copy that may apply further events; this fold is unchanged."""
        copy = object.__new__(EventFold)
        copy.session_id = self.session_id
        copy.user_id = self.user_id
        copy.model = self.model
        copy.sequence = self.sequence
        copy.last_event_id = self.last_event_id
        copy.digest = self.digest
        copy.recent_digests = dict(self.recent_digests)
        copy._hasher = self._hasher.copy()
        copy.messages = dict(self.messages)
        copy.parts = dict(self.parts)
        copy._owned_parts = set()
        copy.seeded = self.seeded
        copy.identities = dict(self.identities)
        copy.provider_items = dict(self.provider_items)
        copy.replacements = list(self.replacements)
        copy.has_model_seed = self.has_model_seed
        copy.known_message_ids = set(self.known_message_ids)
        copy.unknown_replay_ids = set(self.unknown_replay_ids)
        copy.excluded_message_ids = set(self.excluded_message_ids)
        copy.model_error = self.model_error
        copy.turns_by_run = dict(self.turns_by_run)
        copy.turn_refs = dict(self.turn_refs)
        copy.last_turn_ref = dict(self.last_turn_ref)
        copy.last_started_ref = dict(self.last_started_ref)
        copy.first_turn_sequence = dict(self.first_turn_sequence)
        copy.parent_turn_refs = dict(self.parent_turn_refs)
        copy.last_turn_event = dict(self.last_turn_event)
        copy.last_removal_event_id = self.last_removal_event_id
        copy.shared = False
        return copy

    def digest_at(self, sequence: int) -> str | None:
        """The prefix digest at one of the newest sequences, if still kept."""
        return self.recent_digests.get(int(sequence))

    # -- applying events -------------------------------------------------

    def apply(self, event: AgentEvent | Mapping[str, Any]) -> None:
        if self.shared:
            raise RuntimeError("A published EventFold is immutable; clone it first")
        sequence = int(_event_value(event, "sequence"))
        if sequence != self.sequence + 1:
            raise AgentEventProjectionError(
                f"Agent event sequence gap: expected {self.sequence + 1}, got {sequence}"
            )
        session_id = str(_event_value(event, "session_id"))
        if self.session_id is None:
            self.session_id = session_id
        elif session_id != self.session_id:
            raise AgentEventProjectionError("Agent event stream crosses Session ids")
        kind = str(_event_value(event, "kind"))
        stored = _json_copy(_event_value(event, "payload"))
        payload = _current_format("event", kind, stored)
        if payload is None:
            raise AgentEventProjectionError("unsupported Agent event payload version")
        state_bytes = None
        if self.model:
            # Hash before the public fold takes ownership of payload objects. The
            # digest cites the stored bytes, not an upgraded copy.
            state_bytes = _canonical_bytes({
                "sequence": sequence,
                "event_key": str(_event_value(event, "event_key")),
                "kind": kind,
                "run_id": _event_value(event, "run_id"),
                "generation": _event_value(event, "generation"),
                "turn_id": _event_value(event, "turn_id"),
                "step_id": _event_value(event, "step_id"),
                "message_id": _event_value(event, "message_id"),
                "part_id": _event_value(event, "part_id"),
                "tool_call_id": _event_value(event, "tool_call_id"),
                "payload": stored,
            })
            self._note_known_messages(payload)
        self._apply_public(kind, payload)
        if self.model:
            if self.model_error is None:
                try:
                    self._apply_model(kind, payload)
                except Exception as exc:  # raised again by model_surface()
                    # Keep no traceback: it would pin the caller's frames
                    # (and their event batch) for as long as the fold is cached.
                    self.model_error = exc.with_traceback(None)
            self._apply_turns(event, kind, sequence, payload)
            if self.sequence:
                self._hasher.update(b",")
            self._hasher.update(state_bytes)
            final = self._hasher.copy()
            final.update(b"]")
            self.digest = final.hexdigest()
            self.recent_digests[sequence] = self.digest
            self.recent_digests.pop(sequence - _RECENT_DIGESTS, None)
        event_id = _event_id(event)
        if kind == "surface.messages_removed":
            self.last_removal_event_id = event_id
        self.sequence = sequence
        self.last_event_id = event_id

    def _parts_of(self, message_id: str) -> dict[str, dict[str, Any]]:
        """The Part map of one Message, copied before this fold first writes it."""
        if message_id not in self._owned_parts:
            self.parts[message_id] = dict(self.parts.get(message_id) or {})
            self._owned_parts.add(message_id)
        return self.parts[message_id]

    def _note_known_messages(self, payload: Mapping[str, Any]) -> None:
        message = payload.get("message")
        if isinstance(message, Mapping) and message.get("id"):
            self.known_message_ids.add(str(message["id"]))
            self.unknown_replay_ids.discard(str(message["id"]))
        surface = payload.get("surface")
        if isinstance(surface, Mapping):
            for item in surface.get("messages") or []:
                if isinstance(item, Mapping) and item.get("id"):
                    self.known_message_ids.add(str(item.get("id")))
                    self.unknown_replay_ids.discard(str(item.get("id")))

    def _apply_public(self, kind: str, payload: dict[str, Any]) -> None:
        session_id = self.session_id
        if kind == "surface.seed":
            if self.seeded or self.messages or self.parts:
                raise AgentEventProjectionError("Surface seed must be the first state event")
            surface = payload.get("surface")
            surface = _current_format("surface", kind, surface) if isinstance(surface, dict) else None
            if surface is None:
                raise AgentEventProjectionError("invalid Surface seed")
            if str(surface.get("session_id")) != session_id:
                raise AgentEventProjectionError("Surface seed targets another Session")
            for message in surface.get("messages") or []:
                state = _json_copy(message)
                message_id = str(state.get("id") or "")
                if not message_id or str(state.get("session_id")) != session_id:
                    raise AgentEventProjectionError("invalid seeded Message")
                seeded_parts = state.pop("parts", [])
                self.messages[message_id] = state
                parts = self.parts[message_id] = {}
                self._owned_parts.add(message_id)
                for part in seeded_parts:
                    part_state = _json_copy(part)
                    part_id = str(part_state.get("id") or "")
                    if (
                        not part_id
                        or str(part_state.get("message_id")) != message_id
                        or str(part_state.get("session_id")) != session_id
                    ):
                        raise AgentEventProjectionError("invalid seeded Part")
                    parts[part_id] = part_state
            self.seeded = True
            return

        if kind in {"message.created", "message.updated"}:
            state = payload.get("message")
            if not isinstance(state, dict):
                raise AgentEventProjectionError("Message event has no state")
            message_id = str(state.get("id") or "")
            if not message_id or str(state.get("session_id")) != session_id:
                raise AgentEventProjectionError("Message event targets another Session")
            self.messages[message_id] = state
            if message_id not in self.parts:
                self.parts[message_id] = {}
                self._owned_parts.add(message_id)
            return

        if kind in _PART_EVENT_KINDS:
            state = payload.get("part")
            if not isinstance(state, dict):
                raise AgentEventProjectionError("Part event has no state")
            message_id = str(state.get("message_id") or "")
            part_id = str(state.get("id") or "")
            if (
                not part_id
                or message_id not in self.messages
                or str(state.get("session_id")) != session_id
            ):
                raise AgentEventProjectionError("Part event has no owning Message")
            self._parts_of(message_id)[part_id] = state
            return

        if kind == "surface.messages_removed":
            removed = payload.get("message_ids")
            if not isinstance(removed, list):
                raise AgentEventProjectionError("Surface removal has no Message ids")
            for message_id in removed:
                self.messages.pop(str(message_id), None)
                self.parts.pop(str(message_id), None)
                self._owned_parts.discard(str(message_id))
            return

        if kind == "surface.model_exclusion":
            # The public/API projection deliberately retains these Messages
            # as immutable delivery/audit evidence. Only the model projector
            # applies the monotonic exclusion.
            excluded = _model_exclusion_ids(payload)
            if self.model:
                self.excluded_message_ids.update(excluded)
            return

        if kind in _EVIDENCE_EVENT_KINDS or kind in evidence_kinds():
            return
        if payload.get(IGNORABLE) is True:
            # Evidence of a kind this reader does not know: a newer release, or a
            # product this process does not run, wrote it. Nothing is projected from it.
            return
        raise AgentEventProjectionError(f"unsupported Agent event kind: {kind}")

    def _apply_model(self, kind: str, payload: Mapping[str, Any]) -> None:
        if kind in _MODEL_SEED_KINDS:
            raw_model = payload.get("model")
            if raw_model is None:
                return
            seed = _validate_model_seed(raw_model)
            self.has_model_seed = True
            for part_id, raw_identity in seed["part_replay"].items():
                identity = _validate_tool_identity(raw_identity)
                if identity is not None:
                    self.identities[str(part_id)] = identity
            for raw_item in seed["provider_replay"]:
                self._add_provider_item(raw_item)
            return
        if kind in _PART_EVENT_KINDS:
            part = payload.get("part")
            part_id = str(part.get("id") or "") if isinstance(part, Mapping) else ""
            raw_model = payload.get("model")
            if isinstance(raw_model, Mapping) and "tool_identity" in raw_model:
                identity = _validate_tool_identity(raw_model.get("tool_identity"))
                if identity is None:
                    self.identities.pop(part_id, None)
                else:
                    self.identities[part_id] = identity
            return
        if kind == "provider.transcript":
            self._add_provider_item(payload.get("provider_replay"))
            return
        if kind == "surface.messages_removed":
            # Tool identities stay keyed by Part; only Parts still present are
            # ever projected, so a removed Part's identity is never read.
            removed = {str(item) for item in payload.get("message_ids") or []}
            for item_id, item in list(self.provider_items.items()):
                if str(item.get("message_id")) in removed:
                    self.provider_items.pop(item_id, None)
            return
        if kind == "surface.replacement":
            self.replacements.append(payload)

    def _add_provider_item(self, raw_item: Any) -> None:
        item = _provider_replay_shape(raw_item)
        message_id = str(item.get("message_id") or "")
        if message_id not in self.known_message_ids:
            # A later event may still introduce it; model_surface() decides.
            self.unknown_replay_ids.add(message_id)
        self.provider_items[str(item["id"])] = item

    def _apply_turns(
        self,
        event: AgentEvent | Mapping[str, Any],
        kind: str,
        sequence: int,
        payload: Mapping[str, Any],
    ) -> None:
        run_id = _event_value(event, "run_id")
        generation = _event_value(event, "generation")
        if not run_id or generation is None:
            return
        run = (str(run_id), int(generation))
        turn_id = _event_value(event, "turn_id")
        message_id = _event_value(event, "message_id")
        if kind == "turn.started" and turn_id:
            self.turns_by_run.setdefault(run, str(turn_id))
        if not message_id or kind not in {"message.created", "message.updated", "turn.started"}:
            return
        message_id = str(message_id)
        fallback = str(turn_id or message_id or "")
        ref = (run, fallback)
        refs = self.turn_refs.get(message_id)
        known = refs is not None and ref in refs
        if not known:
            self.turn_refs[message_id] = (refs or frozenset()) | {ref}
        self.last_turn_ref[message_id] = ref
        if kind == "turn.started":
            self.last_started_ref[message_id] = ref
        self.first_turn_sequence.setdefault(message_id, sequence)
        state = payload.get("message")
        names_parent = (
            kind != "turn.started"
            and isinstance(state, Mapping)
            and state.get("role") == "assistant"
            and fallback == str(state.get("parent_id") or "")
        )
        key = (message_id, run, fallback)
        seen = self.parent_turn_refs.get(key)
        if names_parent:
            self.parent_turn_refs[key] = (
                (sequence, sequence, known) if seen is None else (seen[0], sequence, seen[2])
            )
        elif seen is not None and not seen[2]:
            self.parent_turn_refs[key] = (seen[0], seen[1], True)
        self.last_turn_event[message_id] = (sequence, names_parent)

    # -- projections -----------------------------------------------------

    def public_messages(self) -> list[dict[str, Any]]:
        """The public Surface Messages in order, sharing this fold's states (read only)."""
        return [
            {**message, "parts": sorted((self.parts.get(str(message["id"])) or {}).values(),
                                        key=_state_sort_key)}
            for message in sorted(self.messages.values(), key=_state_sort_key)
        ]

    def public_surface(self) -> dict[str, Any]:
        """Exactly ``project_agent_events`` of this prefix, detached from the fold."""
        if not self.sequence:
            raise AgentEventProjectionError("Session has no canonical Agent events")
        return {
            "version": SURFACE_SCHEMA_VERSION,
            "session_id": self.session_id,
            "messages": [deepcopy(message) for message in self.public_messages()],
        }

    def model_surface(self) -> CanonicalModelSurface:
        """Exactly ``project_model_agent_events`` of this prefix."""
        if not self.model:
            raise RuntimeError("This EventFold was built for the public Surface only")
        if not self.sequence:
            raise AgentEventProjectionError("Session has no canonical Agent events")
        if self.excluded_message_ids - self.known_message_ids:
            raise AgentEventProjectionError(
                "model Surface exclusion references an unknown Message"
            )
        if self.model_error is not None:
            error = self.model_error
            try:
                fresh = type(error)(*error.args)
            except Exception:
                fresh = AgentEventProjectionError(str(error))
            raise fresh from None
        if self.unknown_replay_ids - self.known_message_ids:
            raise AgentEventProjectionError("invalid provider replay item")
        if not self.has_model_seed:
            raise AgentEventProjectionError(
                "canonical model seed is missing; seed legacy Session before loading"
            )

        # Replacement/exclusion only select and reorder whole messages. Detach
        # their contents once below, after discarded messages have been removed.
        model_states = self.public_messages()
        for replacement in self.replacements:
            model_states = _apply_replacement_projection(model_states, replacement)

        model_states = [
            state
            for state in model_states
            if str(state.get("id") or "") not in self.excluded_message_ids
        ]

        models: list[MessageWithParts] = []
        projected_message_ids = {str(item.get("id")) for item in model_states}
        for state in model_states:
            value = deepcopy(dict(state))
            model_parts: list[dict[str, Any]] = []
            for part in value.get("parts") or []:
                if not isinstance(part, Mapping):
                    raise AgentEventProjectionError("invalid projected Part")
                part_id = str(part.get("id") or "")
                # ``value`` already owns a deep copy of this Part's full data.
                data = dict(part.get("data") or {})
                identity = self.identities.get(part_id)
                if identity is not None and identity.get("provider_dialect") == "nested":
                    # Nested invocations are durable UI/audit evidence. The model
                    # requested only their parent batch, whose result includes
                    # their output; never invent additional provider tool calls.
                    continue
                if identity is not None:
                    data.update(identity)
                model_parts.append(data)
            value["parts"] = model_parts
            try:
                models.append(MessageWithParts.model_validate(value))
            except Exception as exc:
                raise AgentEventProjectionError(
                    f"invalid model Surface Message {value.get('id')}"
                ) from exc

        replay = tuple(
            ProviderReplayRecord(**deepcopy(item))
            for item in sorted(
                self.provider_items.values(),
                key=lambda item: (
                    str(item.get("created_at") or ""),
                    int(item.get("stream_seq") or 0),
                    int(item.get("origin_seq") or 0),
                    str(item.get("id") or ""),
                ),
            )
            if str(item.get("message_id")) in projected_message_ids
        )
        return CanonicalModelSurface(
            session_id=str(self.session_id),
            event_sequence=self.sequence,
            event_digest=str(self.digest),
            replacement_generation=len(self.replacements),
            messages=tuple(models),
            provider_replay=replay,
        )

    def turn_index(self) -> tuple[
        dict[tuple[str, int], str],
        dict[str, tuple[str, int, str]],
        dict[str, tuple[str, int, str]],
    ]:
        """Logical Agent turns for tail repair: by run, by Message, and turn starts.

        A run's turn is its first ``turn.started``; until that event exists,
        an event's own turn id (or Message id) stands in. An Assistant event of
        such a run that names its parent User as the turn, written after that
        User joined a run, belongs to the User's turn (older question resumes
        did not anchor their run). Every event of one Message must belong to
        one logical turn. Fresh dicts: callers may change them.
        """
        turns_by_run = dict(self.turns_by_run)
        user_turns: dict[str, tuple[str, int]] = {}
        for message_id, refs in self.turn_refs.items():
            if (self.messages.get(message_id) or {}).get("role") != "user":
                continue
            turns = sorted({turns_by_run.get(run, fallback) for run, fallback in refs})
            if len(turns) > 1:
                raise AgentEventProjectionError(
                    f"Message {message_id} crosses logical Agent turns: {turns[0]} -> {turns[1]}"
                )
            user_turns[message_id] = (turns[0], self.first_turn_sequence[message_id])

        def ref_turns(message_id: str, run: tuple[str, int], fallback: str) -> set[str]:
            if run in turns_by_run:
                return {turns_by_run[run]}
            parent_ref = self.parent_turn_refs.get((message_id, run, fallback))
            if parent_ref is None:
                return {fallback}
            first, last, other_events = parent_ref
            parent = user_turns.get(fallback)
            if parent is None:
                return {fallback}
            turns = {fallback} if other_events or first < parent[1] else set()
            if last > parent[1]:
                turns.add(parent[0])
            return turns

        message_turn: dict[str, tuple[str, int, str]] = {}
        for message_id, refs in self.turn_refs.items():
            turns = sorted(set().union(*(ref_turns(message_id, run, fallback) for run, fallback in refs)))
            if len(turns) > 1:
                raise AgentEventProjectionError(
                    f"Message {message_id} crosses logical Agent turns: {turns[0]} -> {turns[1]}"
                )
            run, fallback = self.last_turn_ref[message_id]
            turn = turns_by_run.get(run, fallback)
            sequence, names_parent = self.last_turn_event[message_id]
            if names_parent and run not in turns_by_run:
                parent = user_turns.get(fallback)
                if parent is not None and parent[1] < sequence:
                    turn = parent[0]
            message_turn[message_id] = (run[0], run[1], turn)
        started_by_message = {
            message_id: (run[0], run[1], turns_by_run.get(run, fallback))
            for message_id, (run, fallback) in self.last_started_ref.items()
        }
        return turns_by_run, message_turn, started_by_message


def project_agent_events(
    events: Iterable[AgentEvent | Mapping[str, Any]],
) -> dict[str, Any]:
    """Purely rebuild the canonical public Message/Part Surface."""
    return EventFold.replay(events, model=False).public_surface()


def _immutable_event_state(event: AgentEvent | Mapping[str, Any]) -> dict[str, Any]:
    return {
        "sequence": int(_event_value(event, "sequence")),
        "event_key": str(_event_value(event, "event_key")),
        "kind": str(_event_value(event, "kind")),
        "run_id": _event_value(event, "run_id"),
        "generation": _event_value(event, "generation"),
        "turn_id": _event_value(event, "turn_id"),
        "step_id": _event_value(event, "step_id"),
        "message_id": _event_value(event, "message_id"),
        "part_id": _event_value(event, "part_id"),
        "tool_call_id": _event_value(event, "tool_call_id"),
        "payload": _json_copy(_event_value(event, "payload")),
    }


def event_prefix_digest(
    events: Sequence[AgentEvent | Mapping[str, Any]],
) -> str:
    """Digest an exact immutable prefix after validating contiguous sequence."""
    if not events:
        raise AgentEventProjectionError("Session has no canonical Agent events")
    expected = 1
    for event in events:
        sequence = int(_event_value(event, "sequence"))
        if sequence != expected:
            raise AgentEventProjectionError(
                f"Agent event sequence gap: expected {expected}, got {sequence}"
            )
        expected += 1
    return hashlib.sha256(_canonical_bytes(
        [_immutable_event_state(event) for event in events]
    )).hexdigest()


def _validate_model_seed(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AgentEventProjectionError("model Surface seed is missing")
    seed = _current_format("model_surface", "", _json_copy(value))
    if seed is None:
        raise AgentEventProjectionError("unsupported model Surface seed version")
    if not isinstance(seed.get("part_replay"), Mapping):
        raise AgentEventProjectionError("invalid model ToolPart seed")
    if not isinstance(seed.get("provider_replay"), list):
        raise AgentEventProjectionError("invalid provider replay seed")
    return seed


def _validate_tool_identity(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise AgentEventProjectionError("invalid ToolPart replay identity")
    required = set(PRIVATE_TOOL_PART_FIELDS)
    if set(value) != required:
        raise AgentEventProjectionError("partial ToolPart replay identity")
    digest = str(value.get("provider_binding_digest") or "").lower()
    sequence = value.get("stream_seq")
    if (
        not re.fullmatch(r"[0-9a-f]{64}", digest)
        or not isinstance(sequence, int)
        or isinstance(sequence, bool)
        or sequence < 0
        or not str(value.get("canonical_tool_id") or "")
        or not str(value.get("wire_tool_name") or "")
        or not str(value.get("provider_dialect") or "")
    ):
        raise AgentEventProjectionError("invalid ToolPart replay identity")
    return _json_copy({**dict(value), "provider_binding_digest": digest})


def _provider_replay_shape(value: Any) -> dict[str, Any]:
    """Validate one provider replay item except whether its Message exists."""
    if not isinstance(value, Mapping):
        raise AgentEventProjectionError("invalid provider replay item")
    item = _json_copy(value)
    required = {
        "id",
        "message_id",
        "kind",
        "capability_key_digest",
        "response_chain_id",
        "stream_seq",
        "origin_seq",
        "data",
        "created_at",
    }
    allowed = required | {"dedupe_key"}
    if not required.issubset(item) or not set(item).issubset(allowed):
        raise AgentEventProjectionError("partial provider replay item")
    item.setdefault("dedupe_key", None)
    digest = str(item.get("capability_key_digest") or "").lower()
    dedupe_key = item.get("dedupe_key")
    if (
        not str(item.get("id") or "")
        or not str(item.get("kind") or "").startswith("provider_")
        or not re.fullmatch(r"[0-9a-f]{64}", digest)
        or not isinstance(item.get("stream_seq"), int)
        or isinstance(item.get("stream_seq"), bool)
        or item["stream_seq"] < 0
        or not isinstance(item.get("origin_seq"), int)
        or isinstance(item.get("origin_seq"), bool)
        or item["origin_seq"] < 1
        or (
            dedupe_key is not None
            and not re.fullmatch(r"[0-9a-f]{64}", str(dedupe_key).lower())
        )
        or not isinstance(item.get("data"), Mapping)
    ):
        raise AgentEventProjectionError("invalid provider replay item")
    item["capability_key_digest"] = digest
    item["dedupe_key"] = (
        str(dedupe_key).lower() if dedupe_key is not None else None
    )
    return item


def _validate_provider_replay(value: Any, *, session_message_ids: set[str]) -> dict[str, Any]:
    item = _provider_replay_shape(value)
    if str(item.get("message_id") or "") not in session_message_ids:
        raise AgentEventProjectionError("invalid provider replay item")
    return item


def _apply_replacement_projection(
    messages: list[dict[str, Any]],
    replacement: Mapping[str, Any],
) -> list[dict[str, Any]]:
    visible_ids = {str(item.get("id")) for item in messages}
    if str(replacement.get("summary_message_id") or "") not in visible_ids:
        # A later regenerate/dismiss removed the summary: either the whole
        # compaction attempt, or (before regenerate refused summary ids) the
        # summary alone. Immutable provenance stays in history but no longer
        # shadows rows; a boundary left behind reads like a failed attempt.
        return list(messages)
    if str(replacement.get("boundary_user_message_id") or "") not in visible_ids:
        raise AgentEventProjectionError("partial compaction replacement Surface")
    source = replacement.get("source")
    if not isinstance(source, Mapping):
        raise AgentEventProjectionError("compaction replacement has no source")
    # A fork retains the original immutable provenance descriptor verbatim,
    # including its source Session ids/digest, and supplies a separate list of
    # remapped child ids for projection. Native replacements use their cited
    # source ids directly.
    covered = replacement.get(
        "projected_covered_message_ids",
        source.get("covered_message_ids"),
    )
    boundary_id = str(replacement.get("boundary_user_message_id") or "")
    summary_id = str(replacement.get("summary_message_id") or "")
    tail_start_id = replacement.get("tail_start_id")
    if (
        not isinstance(covered, list)
        or not covered
        or not all(isinstance(item, str) and item for item in covered)
        or len(set(covered)) != len(covered)
        or not boundary_id
        or not summary_id
        or (tail_start_id is not None and not isinstance(tail_start_id, str))
    ):
        raise AgentEventProjectionError("invalid compaction replacement descriptor")
    covered_ids = set(covered)
    original = list(messages)
    retained = [item for item in original if str(item.get("id")) not in covered_ids]
    boundary_index = next(
        (index for index, item in enumerate(retained)
         if str(item.get("id")) == boundary_id),
        -1,
    )
    if boundary_index < 0:
        raise AgentEventProjectionError("compaction replacement boundary is absent")
    result = retained[boundary_index:]
    summary_index = next(
        (index for index, item in enumerate(result)
         if str(item.get("id")) == summary_id),
        -1,
    )
    if summary_index < 0:
        raise AgentEventProjectionError("compaction replacement summary is absent")
    if not tail_start_id:
        return result
    original_boundary = next(
        (index for index, item in enumerate(original)
         if str(item.get("id")) == boundary_id),
        -1,
    )
    tail_index = next(
        (index for index, item in enumerate(original)
         if str(item.get("id")) == tail_start_id),
        -1,
    )
    if original_boundary < 0 or tail_index >= original_boundary:
        raise AgentEventProjectionError("compaction replacement tail is invalid")
    if tail_index < 0:
        # Dismissing a failed turn removes its Messages after the replacement
        # was committed, and that turn may be where the tail began. The tail
        # still begins right after the summarised range, so it now starts at
        # the first Message after the last surviving covered one. Stored
        # events stay as they are; Sessions dismissed this way read again.
        tail_index = 1 + max(
            (index for index, item in enumerate(original[:original_boundary])
             if str(item.get("id")) in covered_ids),
            default=-1,
        )
    tail = [
        item for item in original[tail_index:original_boundary]
        if str(item.get("id")) not in covered_ids
    ]
    return result[:summary_index + 1] + tail + result[summary_index + 1:]


def project_model_agent_events(
    events: Iterable[AgentEvent | Mapping[str, Any]],
) -> CanonicalModelSurface:
    """Purely rebuild model context and private replay from Agent events."""
    return EventFold.replay(events).model_surface()


def project_private_event_state(
    events: Iterable[AgentEvent | Mapping[str, Any]],
) -> tuple[dict[str, dict[str, Any]], tuple[ProviderReplayRecord, ...]]:
    """Project un-compacted private sidecars for rebuild/fork operations."""
    ordered = list(events)
    public = project_agent_events(ordered)
    public_message_ids = {
        str(message.get("id")) for message in public.get("messages") or []
    }
    known_message_ids = set(public_message_ids)
    for event in ordered:
        payload = _event_value(event, "payload")
        if not isinstance(payload, Mapping):
            continue
        message = payload.get("message")
        if isinstance(message, Mapping) and message.get("id"):
            known_message_ids.add(str(message["id"]))
        surface = payload.get("surface")
        if isinstance(surface, Mapping):
            known_message_ids.update(
                str(item.get("id"))
                for item in surface.get("messages") or []
                if isinstance(item, Mapping) and item.get("id")
            )
    identities: dict[str, dict[str, Any]] = {}
    provider_items: dict[str, dict[str, Any]] = {}
    has_seed = False
    for event in ordered:
        kind = str(_event_value(event, "kind"))
        payload = _json_copy(_event_value(event, "payload"))
        if kind in {"surface.seed", "surface.model_seed", "surface.model_import"}:
            raw_seed = payload.get("model")
            if raw_seed is None:
                continue
            seed = _validate_model_seed(raw_seed)
            has_seed = True
            for part_id, raw_identity in seed["part_replay"].items():
                identity = _validate_tool_identity(raw_identity)
                if identity is not None:
                    identities[str(part_id)] = identity
            for raw_item in seed["provider_replay"]:
                item = _validate_provider_replay(
                    raw_item,
                    session_message_ids=known_message_ids,
                )
                provider_items[str(item["id"])] = item
        elif kind in {
            "part.created", "part.updated", "step.started", "step.finished",
            "tool.called", "tool.updated", "tool.result",
        }:
            part = payload.get("part")
            part_id = str(part.get("id") or "") if isinstance(part, Mapping) else ""
            raw_model = payload.get("model")
            if isinstance(raw_model, Mapping) and "tool_identity" in raw_model:
                identity = _validate_tool_identity(raw_model.get("tool_identity"))
                if identity is None:
                    identities.pop(part_id, None)
                else:
                    identities[part_id] = identity
        elif kind == "provider.transcript":
            item = _validate_provider_replay(
                payload.get("provider_replay"),
                session_message_ids=known_message_ids,
            )
            provider_items[str(item["id"])] = item
        elif kind == "surface.messages_removed":
            removed = {str(item) for item in payload.get("message_ids") or []}
            for item_id, item in list(provider_items.items()):
                if str(item.get("message_id")) in removed:
                    provider_items.pop(item_id, None)
    if not has_seed:
        raise AgentEventProjectionError("canonical model seed is missing")
    visible_part_ids = {
        str(part.get("id"))
        for message in public.get("messages") or []
        for part in message.get("parts") or []
        if isinstance(part, Mapping)
    }
    identities = {
        part_id: deepcopy(identity)
        for part_id, identity in identities.items()
        if part_id in visible_part_ids
    }
    providers = tuple(
        ProviderReplayRecord(**item)
        for item in sorted(
            provider_items.values(),
            key=lambda value: (int(value["origin_seq"]), str(value["id"])),
        )
        if str(item["message_id"]) in public_message_ids
    )
    return identities, providers


def _balance_diagnostics(
    surface: Mapping[str, Any],
    events: Sequence[AgentEvent],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    excluded_message_ids = model_excluded_message_ids(events)
    started_turns: set[tuple[str, int, str]] = set()
    finished_turns: set[tuple[str, int, str]] = set()
    waiting_turns: set[tuple[str, int, str]] = set()
    canonical_turn_by_run: dict[tuple[str, int], str] = {}
    for event in events:
        if (
            event.kind == "turn.started"
            and event.run_id
            and event.generation is not None
            and event.turn_id
        ):
            canonical_turn_by_run.setdefault(
                (event.run_id, int(event.generation)),
                event.turn_id,
            )
    for event in events:
        if not event.run_id or event.generation is None or not event.turn_id:
            continue
        run_identity = (event.run_id, int(event.generation))
        identity = (
            *run_identity,
            canonical_turn_by_run.get(run_identity, event.turn_id),
        )
        if event.kind == "turn.started":
            started_turns.add(identity)
        elif event.kind == "turn.finished":
            finished_turns.add(identity)
            if event.payload.get("finish") == "waiting_input":
                waiting_turns.add(identity)

    # A terminal marker closes only the User boundary it actually answered.
    # Inbox steer can append another User to the same logical generation after
    # an earlier Assistant already emitted turn.finished. Re-open that turn
    # until a terminal Assistant covers the newest User.
    message_turn: dict[str, tuple[str, int, str]] = {}
    ambiguous_messages: set[str] = set()
    resumed_turns = {
        (event.run_id, int(event.generation), event.turn_id)
        for event in events if event.kind == "assistant.control.resumed" and event.run_id
        and event.generation is not None and event.turn_id
        and event.payload.get("trigger_message_id") == event.turn_id
    }
    recovery_links = {
        (event.run_id, int(event.generation), event.turn_id):
            (event.payload["from_run_id"], event.payload["from_generation"], event.turn_id)
        for event in events if event.kind == "turn.recovered" and event.run_id
        and event.generation is not None and event.turn_id
        and event.payload.get("trigger_message_id") == event.turn_id
        and isinstance(event.payload.get("from_run_id"), str)
        and type(event.payload.get("from_generation")) is int
        and 0 < event.payload["from_generation"] < event.generation
    }
    resumed_turns.update(recovery_links)
    for event in events:
        if (
            event.kind not in {
                "message.created",
                "message.updated",
                "turn.started",
            }
            or not event.message_id
            or not event.run_id
            or event.generation is None
            or not event.turn_id
        ):
            continue
        run_identity = (event.run_id, int(event.generation))
        identity = (
            *run_identity,
            canonical_turn_by_run.get(run_identity, event.turn_id),
        )
        if event.kind == "turn.started" and identity in resumed_turns:
            # Explicit continuation shares the original user anchor; it does
            # not reassign that Message away from its original closed run.
            continue
        previous = message_turn.get(event.message_id)
        if previous is not None and previous[2] != identity[2]:
            ambiguous_messages.add(event.message_id)
        else:
            message_turn[event.message_id] = identity
    for message_id in ambiguous_messages:
        message_turn.pop(message_id, None)

    grouped: dict[tuple[str, int, str], list[Mapping[str, Any]]] = {}
    for message in surface.get("messages") or []:
        identity = message_turn.get(str(message.get("id") or ""))
        if identity is not None:
            grouped.setdefault(identity, []).append(message)
    order = {str(item.get("id") or ""): i for i, item in enumerate(surface.get("messages") or [])}
    for identity in resumed_turns:
        group = grouped.setdefault(identity, [])
        present = {str(item.get("id") or "") for item in group}
        for message in surface.get("messages") or []:
            message_id = str(message.get("id") or "")
            original = message_turn.get(message_id)
            if (message.get("role") == "user" and original and original[2] == identity[2]
                    and original[1] <= identity[1] and message_id not in present):
                group.append(message)
        group.sort(key=lambda item: order[str(item.get("id") or "")])
    # A reserved takeover continues an accepted boundary without creating
    # another User. Its canonical link lets a later terminal receipt close
    # the interrupted generations as well. An unfinished successor still
    # fails the semantic boundary check below; original tool evidence remains.
    for child, parent in sorted(recovery_links.items(), key=lambda item: item[0][1], reverse=True):
        members = {str(message.get("id") or ""): message
            for identity in (parent, child) for message in grouped.get(identity, [])}
        grouped[parent] = sorted(members.values(), key=lambda message: order[str(message.get("id") or "")])
        if child in finished_turns:
            finished_turns.add(parent)
    # A durable Question releases its Driver lease. Applying its answer changes
    # the waiting Assistant back to tool_calls, and a new lease continues the
    # same User boundary. Judge that original turn against all subsequent steps
    # with the same logical anchor, as recovery does. An unfinished continuation
    # or a terminal reply to another User must still leave this turn open.
    for identity in waiting_turns & started_turns:
        grouped[identity] = [
            message for message in surface.get("messages") or []
            if (candidate := message_turn.get(str(message.get("id") or ""))) is not None
            and candidate[2] == identity[2] and candidate[1] >= identity[1]
        ]
    for identity, group in grouped.items():
        semantic_group = [
            item
            for item in group
            if str(item.get("id") or "") not in excluded_message_ids
        ]
        # A fully failed attachment boundary remains a closed public audit
        # turn (User + synthetic error Assistant), while a mixed boundary is
        # judged solely by the Messages that were eligible for model input.
        if not semantic_group:
            semantic_group = group
        users = [
            item for item in semantic_group if item.get("role") == "user"
        ]
        last = semantic_group[-1] if semantic_group else None
        if (
            not users
            or last is None
            or last.get("role") != "assistant"
            or str(last.get("parent_id") or "")
            != str(users[-1].get("id") or "")
            or not _terminal_message_state(last)
        ):
            finished_turns.discard(identity)
    open_turn_ids = tuple(sorted(
        f"{run_id}:{generation}:{turn_id}"
        for run_id, generation, turn_id in started_turns
        if (run_id, generation, turn_id) not in finished_turns
    ))

    open_steps: list[str] = []
    open_tools: list[str] = []
    unfinished_messages: list[str] = []
    for message in surface.get("messages") or []:
        message_id = str(message.get("id") or "")
        if (
            message.get("role") == "assistant"
            and message.get("finish") is None
            and not message.get("error")
        ):
            unfinished_messages.append(message_id)
        starts: dict[int, int] = {}
        finishes: dict[int, int] = {}
        for part in message.get("parts") or []:
            data = part.get("data") if isinstance(part, dict) else None
            if not isinstance(data, dict):
                continue
            part_type = data.get("type") or part.get("type")
            if part_type == "step-start":
                step = int(data.get("step") or 0)
                starts[step] = starts.get(step, 0) + 1
            elif part_type == "step-finish":
                step = int(data.get("step") or 0)
                finishes[step] = finishes.get(step, 0) + 1
            elif part_type == "tool" and data.get("status") in {"pending", "running"}:
                open_tools.append(str(part.get("id") or data.get("id") or ""))
        for step, count in starts.items():
            if count > finishes.get(step, 0):
                open_steps.extend(
                    f"{message_id}:{step}" for _ in range(count - finishes.get(step, 0))
                )
    return (
        open_turn_ids,
        tuple(sorted(open_steps)),
        tuple(sorted(part_id for part_id in open_tools if part_id)),
        tuple(sorted(message_id for message_id in unfinished_messages if message_id)),
    )


async def bootstrap_agent_event_log(
    session_id: str,
    *,
    user_id: str,
) -> AgentEvent | None:
    """Seed one legacy Session without changing its live Surface."""
    async with get_db_session() as db:
        session_row = await prepare_agent_event_write(
            db,
            session_id=session_id,
            user_id=user_id,
            run_fence=None,
        )
        seeded = await ensure_model_seed_locked(db, session_row)
        return seeded if seeded is not None and seeded.kind == "surface.seed" else None


async def _load_events_locked(
    db: AsyncSession,
    session_row: Session,
) -> list[AgentEvent]:
    """Read the locked prefix; callers must project it before using its state."""
    return list((await db.execute(select(AgentEvent).where(
        AgentEvent.session_id == session_row.id,
        AgentEvent.user_id == session_row.user_id,
    ).order_by(AgentEvent.sequence))).scalars().all())


# Process-local folds of recently used long Sessions. A fold is reused only
# after its last event is found unchanged at the same sequence (event ids are
# unique), and published only after the transaction that read it commits.
FOLD_CACHE_SIZE = max(0, int(os.environ.get("OPENBOX_EVENT_FOLD_CACHE", "16") or 0))
# Shorter Sessions replay faster than they would occupy the cache.
FOLD_CACHE_MIN_EVENTS = 64
FOLD_READ_BATCH = 2000
_FOLD_CACHE: OrderedDict[tuple[str, str], EventFold] = OrderedDict()
_FOLD_COLUMNS = ("id", *_PROJECTION_FIELDS)
_STAGED_FOLDS = "agent_event_folds"
# Tests install a checker that compares every loaded fold with a full replay.
_FOLD_VERIFIER = None


def clear_event_fold_cache() -> None:
    _FOLD_CACHE.clear()


def _publish_fold(fold: EventFold) -> None:
    if FOLD_CACHE_SIZE <= 0 or fold.sequence < FOLD_CACHE_MIN_EVENTS or not fold.model:
        return
    key = (str(fold.session_id), str(fold.user_id))
    current = _FOLD_CACHE.get(key)
    if current is not None and current is not fold and current.sequence > fold.sequence:
        return
    fold.shared = True
    _FOLD_CACHE[key] = fold
    _FOLD_CACHE.move_to_end(key)
    while len(_FOLD_CACHE) > FOLD_CACHE_SIZE:
        _FOLD_CACHE.popitem(last=False)


def _publish_staged_folds(session) -> None:
    # SQLAlchemy also reports releasing a SAVEPOINT as a commit; wait for the real one.
    if session.in_nested_transaction():
        return
    staged = session.info.get(_STAGED_FOLDS)
    if staged:
        folds = list(staged.values())
        staged.clear()
        for fold in folds:
            _publish_fold(fold)


def _discard_staged_folds(session) -> None:
    staged = session.info.get(_STAGED_FOLDS)
    if staged:
        staged.clear()


def _stage_fold(db: AsyncSession, fold: EventFold) -> None:
    """Publish this fold once the transaction that read its events commits."""
    session = db.sync_session
    staged = session.info.get(_STAGED_FOLDS)
    if staged is None:
        staged = session.info[_STAGED_FOLDS] = {}
        sa_event.listen(session, "after_commit", _publish_staged_folds)
        sa_event.listen(session, "after_rollback", _discard_staged_folds)
    staged[(str(fold.session_id), str(fold.user_id))] = fold


async def _event_rows(
    db: AsyncSession,
    session_row: Session,
    *,
    first_sequence: int,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    query = select(*(getattr(AgentEvent, name) for name in _FOLD_COLUMNS)).where(
        AgentEvent.session_id == session_row.id,
        AgentEvent.user_id == session_row.user_id,
        AgentEvent.sequence >= first_sequence,
    ).order_by(AgentEvent.sequence)
    if limit is not None:
        query = query.limit(limit)
    return [dict(row._mapping) for row in (await db.execute(query)).all()]


async def _fold_rows(fold: EventFold, rows: Sequence[Mapping[str, Any]]) -> None:
    """Apply plain event values; long runs go to a thread off the ASGI loop."""
    if len(rows) < PROJECTION_THREAD_MIN_EVENTS:
        for row in rows:
            fold.apply(row)
        return

    def apply_all() -> None:
        for row in rows:
            fold.apply(row)

    # Cancellation abandons the private fold; it was never published.
    await asyncio.to_thread(apply_all)


async def load_event_fold_locked(
    db: AsyncSession,
    session_row: Session,
    base: EventFold | None = None,
) -> EventFold:
    """The fold of this Session's current prefix, read under the caller's lock.

    ``base`` (or the cached fold of an earlier prefix) is extended with only
    the newer events after checking its last event is unchanged; otherwise
    the whole prefix is replayed. The result may be shared: never ``apply``
    to it directly.
    """
    key = (session_row.id, session_row.user_id)
    start = base if base is not None else _FOLD_CACHE.get(key)
    if start is not None and (start.session_id, start.user_id) == key and start.model:
        rows = await _event_rows(db, session_row, first_sequence=start.sequence)
        if rows and rows[0]["sequence"] == start.sequence and rows[0]["id"] == start.last_event_id:
            fold = start
            if len(rows) > 1:
                fold = start.clone() if start.shared else start
                await _fold_rows(fold, rows[1:])
            _stage_fold(db, fold)
            if _FOLD_VERIFIER is not None:
                await _FOLD_VERIFIER(db, session_row, fold)
            return fold
        if base is None and _FOLD_CACHE.get(key) is start:
            _FOLD_CACHE.pop(key, None)
    fold = EventFold(user_id=session_row.user_id)
    first = 1
    while True:
        rows = await _event_rows(db, session_row, first_sequence=first, limit=FOLD_READ_BATCH)
        if rows:
            await _fold_rows(fold, rows)
            first = int(rows[-1]["sequence"]) + 1
        if len(rows) < FOLD_READ_BATCH:
            break
    if not fold.sequence:
        raise AgentEventProjectionError("Session has no canonical Agent events")
    _stage_fold(db, fold)
    if _FOLD_VERIFIER is not None:
        await _FOLD_VERIFIER(db, session_row, fold)
    return fold


def _fold_model_surface(fold: EventFold) -> CanonicalModelSurface:
    return fold.model_surface()


async def _project_fold(projector, fold: EventFold, *args):
    """Project a fold under the caller's lock, off the ASGI loop when it is long."""
    if fold.sequence < PROJECTION_THREAD_MIN_EVENTS:
        return projector(fold, *args)
    # The fold is private to this call or published (immutable); the thread
    # only reads it. Cancellation discards the pure computation.
    return await asyncio.to_thread(projector, fold, *args)


def _terminal_message_state(message: Mapping[str, Any]) -> bool:
    if message.get("error"):
        return True
    finish = message.get("finish")
    return bool(finish and finish not in {"tool_calls", "tool-calls", "compact"})


def _part_body(part: Mapping[str, Any]) -> dict[str, Any]:
    raw = part.get("data")
    return dict(raw) if isinstance(raw, Mapping) else {}


def _step_balance(parts: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    starts: list[dict[str, Any]] = []
    finishes = 0
    for part in parts:
        data = _part_body(part)
        part_type = data.get("type") or part.get("type")
        if part_type == "step-start":
            starts.append(data)
        elif part_type == "step-finish":
            finishes += 1
    return starts, finishes


#: Recovery codes on a tool part closed by tail repair.
TOOL_NOT_STARTED = "tool_not_started"
TOOL_OUTCOME_UNKNOWN = "tool_outcome_unknown"
QUESTION_NOT_ANSWERED = "question_not_answered"
RECOVERY_ERRORS = {
    TOOL_NOT_STARTED: "Tool was not started before recovery. It was not executed.",
    TOOL_OUTCOME_UNKNOWN: (
        "Tool outcome is unknown after recovery. Do not retry automatically; "
        "inspect external state or ask the user."
    ),
    QUESTION_NOT_ANSWERED: (
        "The question was not answered in this conversation. Ask again if the answer is still needed."
    ),
}


async def close_open_parts_locked(
    db: AsyncSession,
    session_row: Session,
    message_row: Message,
    part_rows: Sequence[Part],
    *,
    run_fence: RunFence | None,
    now: datetime,
    close_questions: bool = False,
) -> tuple[int, int]:
    """Close one Assistant Message's open parts; ``(repaired tools, closed steps)``.

    The one tail-repair step both repairs share (the canonical tail below and
    the Task rejoin in ``agent.recovery``): a pending tool becomes an error
    that says it was not started, a running one an error whose outcome is
    unknown (never replayed), and every step-start without a step-finish gets
    one. Each change appends its part event under ``run_fence``, in part
    order, then the closing step-finishes. Whether the Message itself is
    closed, and its event, is the caller's rule.

    A card waiting for an answer is the question runtime's while its
    checkpoint can still be answered; only ``close_questions`` (a copy that
    has no checkpoint, such as a fork) closes it, as a cancelled question.
    """
    starts: list[dict[str, Any]] = []
    finishes = 0
    repaired_tools = 0
    for part_row in part_rows:
        data = deepcopy(part_row.data or {})
        part_type = data.get("type") or part_row.type
        if part_type == "step-start":
            starts.append(data)
        elif part_type == "step-finish":
            finishes += 1
        elif part_type == "tool":
            status = getattr(data.get("status"), "value", data.get("status"))
            if status == "waiting_input" and close_questions:
                code = QUESTION_NOT_ANSWERED
            elif status in {"pending", "running"}:
                code = TOOL_NOT_STARTED if status == "pending" else TOOL_OUTCOME_UNKNOWN
            else:
                continue
            metadata = dict(data.get("metadata") or {})
            metadata.update({"recovery_code": code, "recovered_at": now.isoformat()})
            if code == QUESTION_NOT_ANSWERED:
                # The clients' existing label for a card that can no longer be answered.
                metadata["question_status"] = "cancelled"
                data["title"] = "Question cancelled"
            data.update({"status": "error", "error": RECOVERY_ERRORS[code], "metadata": metadata})
            part_row.data = data
            await append_part_event_locked(
                db, session_row, part_row, message_row,
                operation="updated", run_fence=run_fence,
            )
            repaired_tools += 1
    closed_steps = 0
    for start in starts[finishes:]:
        from models.message import StepFinishPart

        finish = StepFinishPart(
            id=ascending("part"),
            step=int(start.get("step") or 0),
            session_id=session_row.id,
            message_id=message_row.id,
            duration=0.0,
            snapshot=start.get("snapshot"),
        )
        finish_row = Part(
            id=finish.id,
            message_id=message_row.id,
            session_id=session_row.id,
            user_id=session_row.user_id,
            type="step-finish",
            data=finish.model_dump(),
            created_at=now,
        )
        db.add(finish_row)
        await db.flush()
        await append_part_event_locked(
            db, session_row, finish_row, message_row,
            operation="created", run_fence=run_fence,
        )
        closed_steps += 1
    return repaired_tools, closed_steps


async def repair_canonical_tail_locked(
    db: AsyncSession,
    session_row: Session,
    *,
    run_fence: RunFence | None,
    target_user_message_id: str | None = None,
    allow_unanchored_assistant: bool = False,
) -> CanonicalTailRepair:
    """Conservatively close an old open tail before model context is served.

    The transaction is authorized by the current/maintenance fence, while
    appended lifecycle events retain the interrupted run's logical identity.
    An exact currently-active generation is never repaired underneath itself.
    """
    fold = await load_event_fold_locked(db, session_row)
    return await _repair_projected_tail_locked(
        db,
        session_row,
        fold=fold,
        run_fence=run_fence,
        target_user_message_id=target_user_message_id,
        allow_unanchored_assistant=allow_unanchored_assistant,
    )


async def _repair_projected_tail_locked(
    db: AsyncSession,
    session_row: Session,
    *,
    fold: EventFold,
    run_fence: RunFence | None,
    target_user_message_id: str | None = None,
    allow_unanchored_assistant: bool = False,
) -> CanonicalTailRepair:
    """Repair the prefix already read and validated under this Session lock."""
    # The fold's shared states are read only here; repairs append new events.
    messages = fold.public_messages()
    if not messages:
        return CanonicalTailRepair()
    messages_by_id = {str(item["id"]): item for item in messages}
    excluded_message_ids = frozenset(fold.excluded_message_ids)

    def model_turn_members(
        users: list[dict[str, Any]],
        assistants: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        visible_users = [
            item
            for item in users
            if str(item.get("id") or "") not in excluded_message_ids
        ]
        visible_assistants = [
            item
            for item in assistants
            if str(item.get("id") or "") not in excluded_message_ids
        ]
        if visible_users or visible_assistants:
            return visible_users, visible_assistants
        # A boundary whose every Message was excluded from model context is
        # still retained as a closed public audit turn. Never synthesize new
        # model-visible content for it during recovery.
        return users, assistants

    current_identity = (
        (run_fence[1], int(run_fence[2])) if run_fence is not None else None
    )
    current_trigger_message_id: str | None = None
    if run_fence is not None:
        # Task/direct triggers are accepted before Driver reservation, so the
        # immutable User event can legitimately be unowned. Once this exact
        # Driver is running/finalizing, anchor its bound trigger durably before
        # a synthetic User (compaction/steering) can become the first owned
        # turn.started. Reserved recovery still requires original Event evidence.
        from db.models.agent_driver import AgentDriverState

        driver = (await db.execute(select(AgentDriverState).where(
            AgentDriverState.session_id == session_row.id,
            AgentDriverState.user_id == session_row.user_id,
            AgentDriverState.run_id == run_fence[1],
            AgentDriverState.generation == run_fence[2],
        ))).scalar_one_or_none()
        if (
            driver is not None
            and driver.phase in {"running", "finalizing"}
            and driver.trigger_message_id
        ):
            current_trigger_message_id = str(driver.trigger_message_id)
    if run_fence is None:
        from db.models.agent_driver import AgentDriverState
        from agent.driver import _aware, _database_now, _is_live

        driver = (await db.execute(select(AgentDriverState).where(
            AgentDriverState.session_id == session_row.id,
            AgentDriverState.user_id == session_row.user_id,
        ).with_for_update())).scalar_one_or_none()
        if driver is not None:
            clock_result = await db.execute(select(_database_now(db)))
            database_now = _aware(clock_result.scalar_one())
            clock_result.close()
            assert database_now is not None
            if _is_live(driver, database_now):
                return CanonicalTailRepair()

    # A recovered legacy User already exists in surface.seed; it has no
    # message.created event. Its turn.started is the durable anchor for
    # repaired assistant updates on subsequent reads (including pruning).
    canonical_turn_by_run, message_turn, started_by_message = fold.turn_index()

    if current_trigger_message_id is not None and current_identity is not None and not allow_unanchored_assistant:
        existing = message_turn.get(current_trigger_message_id)
        if messages_by_id.get(current_trigger_message_id, {}).get("role") != "user":
            raise AgentEventProjectionError("Driver trigger has no User Message")
        logical = (
            str(current_identity[0]),
            int(current_identity[1]),
            existing[2] if existing is not None else current_trigger_message_id,
        )
        if current_identity not in canonical_turn_by_run:
            await append_agent_event_locked(
                db,
                session_row,
                kind="turn.started",
                payload={"message_id": current_trigger_message_id},
                run_fence=run_fence,
                turn_id=logical[2],
                message_id=current_trigger_message_id,
            )
        canonical_turn_by_run.setdefault(current_identity, logical[2])
        message_turn[current_trigger_message_id] = logical
        started_by_message.setdefault(current_trigger_message_id, logical)

    # One logical turn may span several run leases (a durable question yields
    # its lease and resumes after the answer). The user anchor and all its
    # assistant steps stay in the same repair group across those runs.
    identities_by_turn = {}
    for identity in message_turn.values():
        identities_by_turn.setdefault(identity[2], identity)
    if current_trigger_message_id is not None and current_identity is not None and not allow_unanchored_assistant:
        anchor = message_turn.get(current_trigger_message_id)
        if anchor is not None:
            identities_by_turn[anchor[2]] = (*current_identity, anchor[2])
    for message_id, identity in tuple(message_turn.items()):
        message_turn[message_id] = identities_by_turn[identity[2]]

    # A recovery reply is appended at recovery time, possibly after a newer
    # User. Logical membership is durable; adjacency in the public timeline
    # is not. Keep public/model ordering intact and group only for repair.
    logical_members: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    for item in messages:
        identity = message_turn.get(str(item.get("id") or ""))
        if identity is not None:
            logical_members.setdefault(identity, []).append(item)
    visited: set[tuple[str, int, str]] = set()

    groups: list[
        tuple[
            list[dict[str, Any]],
            list[dict[str, Any]],
            tuple[str, int, str] | None,
        ]
    ] = []
    index = 0
    while index < len(messages):
        identity = message_turn.get(str(messages[index].get("id") or ""))
        if identity is not None:
            index += 1
            if identity in visited:
                continue
            visited.add(identity)
            users: list[dict[str, Any]] = []
            assistants: list[dict[str, Any]] = []
            for item in logical_members[identity]:
                role = str(item.get("role") or "")
                if role == "user":
                    users.append(item)
                elif role == "assistant":
                    assistants.append(item)
                else:
                    raise AgentEventProjectionError("logical turn has invalid role")
            if not users and assistants:
                if not allow_unanchored_assistant:
                    raise AgentEventProjectionError(
                        "assistant tail has no User turn anchor"
                    )
                parent_ids = {
                    str(item.get("parent_id") or "") for item in assistants
                }
                # An imported Assistant-only legacy tail has no SQL User row.
                # Older maintenance passes may already have attached one
                # deterministic logical identity; retain only that exact
                # unanchored shape. A non-empty parent is accepted solely when
                # it equals the logical turn id, never as a cross-turn alias.
                if parent_ids not in ({""}, {str(identity[2])}):
                    raise AgentEventProjectionError(
                        "Assistant parent crosses its logical turn"
                    )
                users = [{
                    "id": str(identity[2]),
                    "role": "user",
                    "agent": assistants[-1].get("agent"),
                    "model": assistants[-1].get("model"),
                    "client_message_id": None,
                    "_unanchored": True,
                }]
            if not users:
                raise AgentEventProjectionError("logical turn has no User Message")
            raw_user_ids = {str(item.get("id") or "") for item in users}
            if not users[-1].get("_unanchored") and any(
                str(item.get("parent_id") or "") not in raw_user_ids
                for item in assistants
            ):
                raise AgentEventProjectionError(
                    "Assistant parent crosses its logical turn"
                )
            users, assistants = model_turn_members(users, assistants)
            if not users:
                raise AgentEventProjectionError(
                    "model-visible Assistant has no User turn anchor"
                )
            user_ids = {str(item.get("id") or "") for item in users}
            if not users[-1].get("_unanchored") and any(
                str(item.get("parent_id") or "") not in user_ids
                for item in assistants
            ):
                raise AgentEventProjectionError(
                    "model-visible Assistant parent crosses its logical turn"
                )
            groups.append((users, assistants, identity))
            continue

        users: list[dict[str, Any]] = []
        while (index < len(messages)
               and str(messages[index].get("role")) == "user"
               and str(messages[index].get("id") or "") not in message_turn):
            users.append(messages[index])
            index += 1
        assistants: list[dict[str, Any]] = []
        while (index < len(messages)
               and str(messages[index].get("role")) != "user"
               and str(messages[index].get("id") or "") not in message_turn):
            assistants.append(messages[index])
            index += 1
        if users:
            identities = [
                started_by_message[str(item.get("id") or "")]
                for item in users
                if str(item.get("id") or "") in started_by_message
            ]
            users, assistants = model_turn_members(users, assistants)
            if not users:
                raise AgentEventProjectionError(
                    "model-visible Assistant has no User turn anchor"
                )
            groups.append((users, assistants, identities[-1] if identities else None))
        elif assistants:
            if not allow_unanchored_assistant:
                # Imported/corrupt transcripts without a User anchor fail
                # closed on normal model loads. Explicit recovery of a known
                # legacy driver may still conservatively close its tools.
                raise AgentEventProjectionError("assistant tail has no User turn anchor")
            anchor = str(assistants[-1].get("parent_id") or "")
            groups.append(([{
                "id": anchor or f"legacy-anchor:{assistants[-1]['id']}",
                "role": "user",
                "agent": assistants[-1].get("agent"),
                "model": assistants[-1].get("model"),
                "client_message_id": None,
                "_unanchored": True,
            }], assistants, None))

    now = datetime.now(timezone.utc)
    repaired_tools = 0
    closed_steps = 0
    closed_messages = 0

    async def synthesize_aborted_reply(
        last_user: Mapping[str, Any],
        logical_fence: RunFence | None,
    ) -> None:
        nonlocal closed_messages
        terminal = Message(
            id=ascending("message"),
            session_id=session_row.id,
            user_id=session_row.user_id,
            role="assistant",
            agent=last_user.get("agent"),
            model_id=last_user.get("model"),
            parent_id=str(last_user["id"]),
            created_at=now,
        )
        db.add(terminal)
        await db.flush()
        await append_message_events_locked(
            db,
            session_row,
            terminal,
            operation="created",
            run_fence=logical_fence,
        )
        terminal.finish = "aborted"
        await append_message_events_locked(
            db,
            session_row,
            terminal,
            operation="updated",
            run_fence=logical_fence,
        )
        if terminal.parent_id in excluded_message_ids:
            # Closing an audit-only failed input must not introduce an orphan
            # Assistant into the model view after its old error was removed.
            await append_agent_event_locked(db, session_row, kind="surface.model_exclusion",
                payload={"message_ids": [terminal.id], "reason": "recovery_of_excluded_input"},
                run_fence=logical_fence, message_id=terminal.id,
                idempotency_key=f"recovery-exclusion:{terminal.id}")
        closed_messages += 1

    for users, assistants, logical in groups:
        last_user = users[-1]
        user_ids = [str(item.get("id") or "") for item in users]
        if target_user_message_id is not None and (
            target_user_message_id not in user_ids
            and not any(
                str(item.get("parent_id") or "") == target_user_message_id
                for item in assistants
            )
        ):
            continue
        if logical is not None and (logical[0], logical[1]) == current_identity:
            continue

        last_assistant = assistants[-1] if assistants else None
        open_parts = False
        for assistant in assistants:
            for part in assistant.get("parts") or []:
                if not isinstance(part, Mapping):
                    continue
                data = _part_body(part)
                status = getattr(data.get("status"), "value", data.get("status"))
                if (data.get("type") or part.get("type")) == "tool" and status in {
                    "pending", "running",
                }:
                    open_parts = True
            starts, finishes = _step_balance([
                part for part in assistant.get("parts") or []
                if isinstance(part, Mapping)
            ])
            open_parts = open_parts or len(starts) > finishes
        latest_user_parented = bool(
            last_user.get("_unanchored")
            or (logical is None and last_assistant is not None
                and not last_assistant.get("parent_id"))
            or (
                last_assistant is not None
                and str(last_assistant.get("parent_id") or "")
                == str(last_user.get("id") or "")
            )
        )
        needs_repair = bool(
            not latest_user_parented
            or last_assistant is None
            or not _terminal_message_state(last_assistant)
            or open_parts
        )
        if not needs_repair:
            continue

        # A standalone interruption note is intentionally a context record,
        # not a prompt requiring an Assistant reply. It will be grouped with a
        # later real User Message; when it is the tail, simply leave it alone.
        if (
            not assistants
            and len(users) == 1
            and str(last_user.get("client_message_id") or "").startswith("tabort:")
        ):
            continue

        legacy_implicit_parent = logical is None and not last_user.get("_unanchored")
        turn_id = logical[2] if logical is not None else str(last_user["id"])
        if logical is None and last_user.get("_unanchored"):
            # There is no original User/run identity to recover for an
            # imported Assistant-only tail. Repair its read model and append
            # mutation evidence, but do not fabricate a balanced Agent turn
            # around a User Message that never existed.
            logical_fence = None
        elif logical is None:
            logical = (
                "legacy-tail-" + hashlib.sha256(
                    f"{session_row.id}:{turn_id}".encode("utf-8")
                ).hexdigest()[:40],
                1,
                turn_id,
            )
            await append_agent_event_locked(
                db,
                session_row,
                kind="turn.started",
                payload={"message_id": str(last_user["id"]), "recovered": True},
                run_fence=(session_row.id, logical[0], logical[1]),
                turn_id=turn_id,
                message_id=str(last_user["id"]),
                idempotency_key=f"tail-repair-start:{turn_id}",
            )
            logical_fence = (session_row.id, logical[0], logical[1])
        else:
            logical_fence = (session_row.id, logical[0], logical[1])

        rows = list((await db.execute(select(Message).where(
            Message.id.in_([str(item["id"]) for item in assistants]),
            Message.session_id == session_row.id,
            Message.user_id == session_row.user_id,
        ).order_by(Message.created_at, Message.id))).scalars().all()) if assistants else []
        if len(rows) != len(assistants):
            raise AgentEventProjectionError("open-tail SQL Message read model drifted")

        if not rows:
            await synthesize_aborted_reply(last_user, logical_fence)
            continue

        for row in rows:
            part_rows = list((await db.execute(select(Part).where(
                Part.message_id == row.id,
                Part.session_id == session_row.id,
                Part.user_id == session_row.user_id,
            ).order_by(Part.created_at, Part.id))).scalars().all())
            touched = False
            if legacy_implicit_parent and not row.parent_id:
                # The legacy grouping above already established this parent.
                # Persist it when assigning a durable logical turn so the next
                # read can validate the same relationship without guessing.
                row.parent_id = str(last_user["id"])
                touched = True
            row_tools, row_steps = await close_open_parts_locked(
                db, session_row, row, part_rows, run_fence=logical_fence, now=now,
            )
            repaired_tools += row_tools
            closed_steps += row_steps
            touched = touched or bool(row_tools or row_steps)
            if row is rows[-1] and not _terminal_message_state(messages_by_id[str(row.id)]):
                row.finish = "aborted"
                touched = True
                closed_messages += 1
            if touched:
                await append_message_events_locked(
                    db, session_row, row, operation="updated", run_fence=logical_fence,
                )
        if not latest_user_parented:
            await synthesize_aborted_reply(last_user, logical_fence)
    return CanonicalTailRepair(
        repaired_tools=repaired_tools,
        closed_steps=closed_steps,
        closed_messages=closed_messages,
    )


async def load_canonical_model_surface(
    session_id: str,
    *,
    user_id: str,
    run_fence: RunFence | None = None,
    repair_tail: bool = True,
) -> CanonicalModelSurface:
    """Load model context only from one stable, owner-checked Event prefix."""
    async with get_db_session() as db:
        session_row = await prepare_agent_event_write(
            db,
            session_id=session_id,
            user_id=user_id,
            run_fence=run_fence,
        )
        await ensure_model_seed_locked(db, session_row)
        fold = await load_event_fold_locked(db, session_row)
        if repair_tail:
            repaired = await _repair_projected_tail_locked(
                db,
                session_row,
                fold=fold,
                run_fence=run_fence,
            )
            # A legacy recovery may append only lifecycle evidence when its
            # mutable SQL tail has already changed. Check the head as well as
            # the repair counters before reusing the original prefix.
            head = fold.sequence
            if not repaired.changed:
                head = await db.scalar(select(func.max(AgentEvent.sequence)).where(
                    AgentEvent.session_id == session_id,
                    AgentEvent.user_id == user_id,
                ))
            if repaired.changed or head != fold.sequence:
                # Recovery appends events: extend the fold with them, inside
                # this same locked transaction.
                fold = await load_event_fold_locked(db, session_row, fold)
        surface = await _project_fold(_fold_model_surface, fold)
        if run_fence is None or fold.last_event_id is None:
            return surface
        _, run_id, generation = run_fence
        return replace(surface, _checkpoint=_ProjectedPrefix(
            user_id, run_fence, fold.last_event_id, surface.event_digest,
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
    resource_desktop_id: str | None = None,
    resource_images: list[dict] | None = None,
) -> CanonicalModelSurface:
    """CAS and cite the exact Event prefix immediately before dispatch.

    Callers must first build their complete provider request from a canonical
    candidate Surface.  This transaction refuses to append a checkpoint if
    any Event arrived while that request was being built; the caller must
    re-project and rebuild instead of sending the stale payload. A projected
    candidate lets dispatch reuse its detached model view once this lock
    confirms the same immutable head. Other callers receive a fresh view.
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
        if resource_desktop_id is not None:
            if not isinstance(resource_desktop_id, str) or not 1 <= len(resource_desktop_id) <= 128:
                raise ValueError("Invalid provider desktop identity")
            from assistant.resource_control import capture_desktop_context_locked
            payload["resource_context"] = await capture_desktop_context_locked(
                db, session_row, resource_desktop_id, images=resource_images, run_fence=run_fence)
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


def _parse_iso(value: Any) -> datetime:
    if not isinstance(value, str):
        raise AgentEventProjectionError("canonical timestamp is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AgentEventProjectionError("canonical timestamp is invalid") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


async def rebuild_sql_read_model_from_events(
    session_id: str,
    *,
    user_id: str,
) -> dict[str, Any]:
    """Recreate all three mutable transcript tables from canonical events."""
    async with get_db_session() as db:
        session_row = await prepare_agent_event_write(
            db,
            session_id=session_id,
            user_id=user_id,
            run_fence=None,
        )
        events = await _load_events_locked(db, session_row)
        public = project_agent_events(events)
        model = project_model_agent_events(events)

        identities: dict[str, dict[str, Any]] = {}
        providers: dict[str, dict[str, Any]] = {}
        public_message_ids = {
            str(item.get("id")) for item in public.get("messages") or []
        }
        known_messages = set(public_message_ids)
        for event in events:
            payload = event.payload if isinstance(event.payload, Mapping) else {}
            message_state = payload.get("message")
            if isinstance(message_state, Mapping) and message_state.get("id"):
                known_messages.add(str(message_state["id"]))
            seed_surface = payload.get("surface")
            if isinstance(seed_surface, Mapping):
                known_messages.update(
                    str(item.get("id"))
                    for item in seed_surface.get("messages") or []
                    if isinstance(item, Mapping) and item.get("id")
                )
        for event in events:
            payload = _json_copy(event.payload)
            if event.kind in {"surface.seed", "surface.model_seed", "surface.model_import"}:
                raw_seed = payload.get("model")
                if isinstance(raw_seed, Mapping):
                    seed = _validate_model_seed(raw_seed)
                    for part_id, raw_identity in seed["part_replay"].items():
                        identity = _validate_tool_identity(raw_identity)
                        if identity is not None:
                            identities[str(part_id)] = identity
                    for raw_item in seed["provider_replay"]:
                        item = _validate_provider_replay(
                            raw_item,
                            session_message_ids=known_messages,
                        )
                        providers[str(item["id"])] = item
            elif event.kind in {
                "part.created", "part.updated", "step.started", "step.finished",
                "tool.called", "tool.updated", "tool.result",
            }:
                part = payload.get("part")
                part_id = str(part.get("id") or "") if isinstance(part, Mapping) else ""
                raw_model = payload.get("model")
                if isinstance(raw_model, Mapping) and "tool_identity" in raw_model:
                    identity = _validate_tool_identity(raw_model.get("tool_identity"))
                    if identity is None:
                        identities.pop(part_id, None)
                    else:
                        identities[part_id] = identity
            elif event.kind == "provider.transcript":
                item = _validate_provider_replay(
                    payload.get("provider_replay"),
                    session_message_ids=known_messages,
                )
                providers[str(item["id"])] = item
            elif event.kind == "surface.messages_removed":
                removed = {str(value) for value in payload.get("message_ids") or []}
                for item_id, item in list(providers.items()):
                    if str(item.get("message_id")) in removed:
                        providers.pop(item_id, None)

        await db.execute(delete(InternalPart).where(
            InternalPart.session_id == session_id,
            InternalPart.user_id == user_id,
        ))
        await db.execute(delete(Part).where(
            Part.session_id == session_id,
            Part.user_id == user_id,
        ))
        await db.execute(delete(Message).where(
            Message.session_id == session_id,
            Message.user_id == user_id,
        ))
        for message in public.get("messages") or []:
            role = str(message.get("role") or "")
            row = Message(
                id=str(message["id"]),
                session_id=session_id,
                user_id=user_id,
                role=role,
                client_message_id=message.get("client_message_id"),
                agent=message.get("agent"),
                model=message.get("model") if role == "user" else None,
                model_id=message.get("model") if role == "assistant" else None,
                variant=message.get("variant"),
                parent_id=message.get("parent_id"),
                tokens=deepcopy(message.get("tokens")),
                finish=message.get("finish"),
                summary=message.get("summary"),
                error=deepcopy(message.get("error")),
                reaction=message.get("reaction"),
                reaction_reason=message.get("reaction_reason"),
                format=deepcopy(message.get("format")),
                structured=deepcopy(message.get("structured")),
                created_at=_parse_iso(message.get("created_at")),
            )
            db.add(row)
            for part in message.get("parts") or []:
                part_id = str(part["id"])
                db.add(Part(
                    id=part_id,
                    message_id=row.id,
                    session_id=session_id,
                    user_id=user_id,
                    type=str(part.get("type") or "text"),
                    data=deepcopy(dict(part.get("data") or {})),
                    **identities.get(part_id, {}),
                    created_at=_parse_iso(part.get("created_at")),
                ))
        await db.flush()
        for item in sorted(providers.values(), key=lambda value: value["origin_seq"]):
            if str(item["message_id"]) not in public_message_ids:
                continue
            db.add(InternalPart(
                id=str(item["id"]),
                session_id=session_id,
                message_id=str(item["message_id"]),
                user_id=user_id,
                kind=str(item["kind"]),
                capability_key_digest=str(item["capability_key_digest"]),
                response_chain_id=str(item["response_chain_id"]),
                stream_seq=int(item["stream_seq"]),
                origin_seq=int(item["origin_seq"]),
                dedupe_key=item.get("dedupe_key"),
                data=deepcopy(item["data"]),
                created_at=_parse_iso(item["created_at"]),
            ))
        await db.flush()
        rebuilt = await _surface_snapshot_locked(db, session_row)
        if rebuilt != public:
            raise AgentEventProjectionError("rebuilt SQL Surface differs from events")
        # Force private projection validation before committing the rebuilt rows.
        if model.session_id != session_id:
            raise AgentEventProjectionError("rebuilt model Surface crosses Session")
        return rebuilt


async def verify_agent_event_parity(
    session_id: str,
    *,
    user_id: str,
    require_closed: bool = True,
) -> AgentEventParityReport:
    """Compare a pure event projection with the current SQL read model.

    ``require_closed`` additionally rejects open turn/step/tool/message tails.
    This catches a retry or crash that left orphan assistant attempts even when
    the immutable log and mutable tables faithfully agree about those rows.
    """
    async with get_db_session() as db:
        session_row = (
            await db.execute(select(Session).where(
                Session.id == session_id,
                Session.user_id == user_id,
                Session.is_deleted == False,  # noqa: E712
            ))
        ).scalar_one_or_none()
        if session_row is None:
            raise LookupError("session not found")
        events = list((await db.execute(
            select(AgentEvent).where(
                AgentEvent.session_id == session_id,
                AgentEvent.user_id == user_id,
            ).order_by(AgentEvent.sequence)
        )).scalars().all())
        live = await _surface_snapshot_locked(db, session_row)

    tracked = bool(events)
    last_sequence = int(events[-1].sequence) if events else 0
    contiguous = bool(events) and [event.sequence for event in events] == list(
        range(1, len(events) + 1)
    )
    error: str | None = None
    projected: dict[str, Any] | None = None
    if events:
        try:
            projected = project_agent_events(events)
        except AgentEventProjectionError as exc:
            error = str(exc)
    projection_matches = projected == live if projected is not None else False
    diagnostics_surface = projected if projected is not None else live
    open_turns, open_steps, open_tools, unfinished = _balance_diagnostics(
        diagnostics_surface,
        events,
    )
    balanced = not (open_turns or open_steps or open_tools or unfinished)
    ok = tracked and contiguous and projection_matches and (
        balanced or not require_closed
    )
    return AgentEventParityReport(
        session_id=session_id,
        tracked=tracked,
        event_count=len(events),
        last_sequence=last_sequence,
        sequence_contiguous=contiguous,
        projection_matches=projection_matches,
        balanced=balanced,
        require_closed=require_closed,
        open_turn_ids=open_turns,
        open_step_ids=open_steps,
        open_tool_part_ids=open_tools,
        unfinished_message_ids=unfinished,
        error=error,
        ok=ok,
    )
