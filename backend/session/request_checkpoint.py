"""The model view a provider request is built from, and the checkpoint that cites it.

Before every provider attempt the Loop freezes the complete provider-shaped
request, hashes it, then appends ``model.requested`` with an expected
sequence+digest compare-and-swap.  Event drift forces a fresh projection and
payload build; a stale payload is never sent after its checkpoint.

What the model saw is recorded, not only checked (``ModelRequestRecord``). The
checkpoint cites each system fragment, the tool-definition set and each
request-only addition (step instructions, Todo notices, recall, ...) by
digest, in order, with the read range and the rendering inputs; the bodies are
stored once per owner and digest in ``model_request_contents``, in the
checkpoint's transaction. Transient text (what was recalled from the person's
memory, ``agent.extensions.TransientText``) is cited by digest and source ids
and never stored. The projected history itself is the cited Event prefix, so
``load_model_request`` returns everything a request is rebuilt from
(``agent.context.request_messages.reconstruct_model_request``). A body no
request has cited for ``model_request_retention_days`` is deleted
(``prune_model_request_contents``); older requests keep their digests only.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from agent.extensions import TransientText, session_kind
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.model_request_content import ModelRequestContent
from db.models.session import Session
from session.event_append import (
    append_agent_event_locked,
    ensure_model_seed_locked,
    model_seed_current,
    model_seed_folded,
    prepare_agent_event_write,
)
from session.event_fold import (
    AgentEventPrefixDriftError,
    AgentEventProjectionError,
    CanonicalModelSurface,
    EventFold,
    RunFence,
    _ProjectedPrefix,
    _canonical_bytes,
    _current_format,
    _json_copy,
    project_model_agent_events,
)
from session.fold_cache import _event_rows, _project_fold, _publish_fold, load_event_fold_locked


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
        # The fold carries the seed markers, so a seeded log needs no probe.
        try:
            fold = await load_event_fold_locked(db, session_row)
        except AgentEventProjectionError:
            # A legacy Session may have no event yet; a seeded log raises
            # here as it would after the seeding below.
            if await model_seed_current(db, session_row):
                raise
        else:
            if model_seed_folded(db, session_row, fold):
                return await _read_model_surface(db, session_row, run_fence, fold)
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
    fold: EventFold | None = None,
) -> CanonicalModelSurface:
    if fold is None:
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


def content_digest(value: Any) -> str:
    """SHA-256 of a value's canonical JSON: the key a request body is cited and stored by."""
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def model_tool_definitions(
    definitions: Sequence[Mapping[str, Any]],
    *,
    alternate_definitions: Sequence[Sequence[Mapping[str, Any]]] = (),
) -> dict[str, Any]:
    """The exact ordered tool definitions handed to the provider, as one storable set.

    Provider wrappers, the compatibility ``_noop`` definition and native Tool
    Search entries are all part of the request shape; ``alternates`` are the
    portable fallback a native request may be retried with.
    """
    return {
        "version": 1,
        "primary": [_json_copy(dict(definition)) for definition in definitions],
        "alternates": [
            [_json_copy(dict(definition)) for definition in alternate]
            for alternate in alternate_definitions
        ],
    }


def model_tool_definition_digest(
    definitions: Sequence[Mapping[str, Any]],
    *,
    alternate_definitions: Sequence[Sequence[Mapping[str, Any]]] = (),
) -> str:
    """Hash the exact ordered tool definitions handed to the provider.

    ``model_tool_schema_digest`` is useful before provider serialization.  A
    request checkpoint needs the stricter boundary of ``model_tool_definitions``.
    ``model.requested`` carries only this digest; the set itself is stored once
    under it (``model_request_contents``).
    """
    return content_digest(model_tool_definitions(definitions, alternate_definitions=alternate_definitions))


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


#: Where a request-only addition goes. ``project``: a context source's history
#: projection gave the anchor message these parts (JSON ``{"parts": [...]}``,
#: ``{"kept": id}`` for a stored part); ``prefix``: ahead of the anchor
#: message's text inside the history projection, with its accepted time;
#: ``prepend``: ahead of the projected anchor message; ``replace``: in place of
#: the anchor's text; ``append``: a user message after everything before it.
ADDITION_PLACEMENTS = ("project", "prefix", "prepend", "replace", "append")


@dataclass(frozen=True, slots=True)
class RequestAddition:
    """Text one request puts on its projected history; never part of the history itself.

    ``anchor`` is the message it attaches to, or for ``append`` the last
    history message it follows. A ``transient`` body (what was recalled from
    the person's memory) is cited by its digest and ``sources`` only.
    """

    name: str
    at: str
    text: str
    anchor: str | None
    transient: bool = False
    sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RequestMessages:
    """How a request's messages were built from its Event prefix, beyond the prefix itself.

    The read range is ``first_message_id`` (the first message read, after the
    message being written is left out) through the cited prefix; ``history``
    False is a read scope that keeps only the current turn, for ``reason``.
    ``time_zone`` is the zone accepted-time prefixes fall back to, and
    ``reminders`` that the queued-input pass ran (it also drops the internal
    ``_synthetic``/``_ignored`` markers). ``additions`` are in the order applied.
    """

    first_message_id: str | None
    history: bool = True
    reason: str | None = None
    time_zone: str | None = None
    reminders: bool = False
    additions: tuple[RequestAddition, ...] = ()


@dataclass(frozen=True, slots=True)
class ModelRequestRecord:
    """What a frozen provider request was built from besides its Event prefix."""

    system: Sequence[str]
    tool_definitions: Mapping[str, Any]
    tool_choice: str | None
    variant: str | None
    prompt_cache_key: str
    messages: RequestMessages
    #: The system of the portable fallback of a native Tool Search request.
    portable_system: Sequence[str] | None = None


def _cite(text: str, kind: str, bodies: dict[str, tuple[str, Any]], *, transient: bool = False,
          sources: Sequence[str] = ()) -> dict[str, Any]:
    """One body's entry in ``model.requested``; a body that may be stored joins ``bodies``."""
    plain = str(text)
    digest = content_digest(plain)
    if transient or isinstance(text, TransientText):
        return {"digest": digest, "transient": True,
                "sources": [str(source) for source in (sources or getattr(text, "sources", ()))]}
    bodies.setdefault(digest, (kind, plain))
    return {"digest": digest}


def _record_payload(record: ModelRequestRecord, tool_schema_digest: str) -> tuple[dict[str, Any], dict]:
    """The checkpoint's fields for ``record``, and the bodies they cite by digest."""
    if content_digest(record.tool_definitions) != tool_schema_digest:
        raise ValueError("tool_definitions do not hash to tool_schema_digest")
    messages = record.messages
    bodies: dict[str, tuple[str, Any]] = {tool_schema_digest: ("tools", _json_copy(dict(record.tool_definitions)))}
    additions = []
    for addition in messages.additions:
        if addition.at not in ADDITION_PLACEMENTS:
            raise ValueError(f"unknown request addition placement {addition.at!r}")
        additions.append({"name": addition.name, "at": addition.at, "anchor": addition.anchor,
                          **_cite(addition.text, "addition", bodies, transient=addition.transient,
                                  sources=addition.sources)})
    payload: dict[str, Any] = {
        "system": [_cite(part, "system", bodies) for part in record.system],
        "additions": additions,
        "read_range": {"from": messages.first_message_id, "history": "full" if messages.history else "current_turn",
                       "reason": messages.reason},
        "rendering": {"time_zone": messages.time_zone, "reminders": messages.reminders},
        "parameters": {"tool_choice": record.tool_choice, "variant": record.variant,
                       "prompt_cache_key": str(record.prompt_cache_key or "")},
    }
    if record.portable_system is not None:
        payload["portable_system"] = [_cite(part, "system", bodies) for part in record.portable_system]
    return payload, bodies


#: A stored body cited again this long after it was stored or last refreshed is
#: refreshed, so its ``created_at`` is within a day of the last request citing it.
CITED_REFRESH = timedelta(days=1)


async def _store_bodies_locked(db: AsyncSession, user_id: str, bodies: Mapping[str, tuple[str, Any]]) -> None:
    """Write each body the owner has not stored, or stored over a day ago; one read when none is due."""
    now = datetime.now(timezone.utc)
    fresh = set(await db.scalars(select(ModelRequestContent.digest).where(
        ModelRequestContent.user_id == user_id, ModelRequestContent.digest.in_(list(bodies)),
        ModelRequestContent.created_at >= now - CITED_REFRESH)))
    rows = [{"user_id": user_id, "digest": digest, "kind": kind,
             "body": _canonical_bytes(value).decode("ascii"), "created_at": now}
            for digest, (kind, value) in bodies.items() if digest not in fresh]
    if rows:
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
        statement = insert(ModelRequestContent).values(rows)
        # A concurrent checkpoint of the same owner may store the same body first, and
        # the retention job may delete a stale one meanwhile: either way the row ends up
        # stored with this time. The job never deletes a fresh row (retention >= 2 days).
        await db.execute(statement.on_conflict_do_update(
            index_elements=["user_id", "digest"], set_={"created_at": statement.excluded.created_at}))


async def prune_model_request_contents(retention_days: int | None = None) -> int:
    """Delete the bodies no request has cited for ``retention_days``; the number deleted.

    The default is the configured ``model_request_retention_days``. A checkpoint
    refreshes a body it cites once a day (``_store_bodies_locked``), so a body is
    kept for at least ``retention_days - 1`` days after the last request citing it;
    an older request keeps its digests and rebuilds with those bodies missing.
    Run by the internal maintenance task ``model_request_contents_prune``.
    """
    if retention_days is None:
        from core.config import get_config
        retention_days = get_config().model_request_retention_days
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    async with get_db_session() as db:
        result = await db.execute(delete(ModelRequestContent).where(ModelRequestContent.created_at < cutoff))
        return result.rowcount or 0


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
    record: ModelRequestRecord | None = None,
) -> CanonicalModelSurface:
    """CAS and cite the exact Event prefix immediately before dispatch.

    Callers must first build their complete provider request from a canonical
    candidate Surface.  This transaction refuses to append a checkpoint if
    any Event arrived while that request was being built; the caller must
    re-project and rebuild instead of sending the stale payload. A projected
    candidate lets dispatch reuse its detached model view once this lock
    confirms the same immutable head. Other callers receive a fresh view.
    ``resource_context`` binds the request to its execution space in this
    transaction (agent.execution_space.request_context_capture). ``record``
    adds what the request was built from (module doc); its bodies are stored
    in this transaction, so the checkpoint never cites a body that is missing.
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
    recorded, bodies = _record_payload(record, tool_schema_digest.lower()) if record is not None else ({}, {})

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
            # Optional fields: a reader of version 1 that predates them ignores them.
            **recorded,
        }
        if kind_context:
            # What the session's kind records of its step view (agent.extensions.SessionKindPolicy).
            payload.update(session_kind(session_row).model_request_context(kind_context) or {})
        if resource_context is not None:
            context = await resource_context(db, session_row)
            if context is not None:
                payload["resource_context"] = context
        if bodies:
            await _store_bodies_locked(db, session_row.user_id, bodies)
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


@dataclass(frozen=True, slots=True)
class StoredModelRequest:
    """A ``model.requested`` checkpoint with the Event prefix and the stored bodies it cites."""

    payload: dict[str, Any]
    #: The message being written by the request, left out of the history it read.
    message_id: str | None
    surface: CanonicalModelSurface
    #: digest -> body, for every cited body the owner has stored (never a transient one).
    bodies: dict[str, Any]


def _cited_digests(payload: Mapping[str, Any]) -> list[str]:
    entries = [*payload.get("system", ()), *payload.get("portable_system", ()), *payload.get("additions", ())]
    return [payload["tool_schema_digest"], *(entry["digest"] for entry in entries)]


async def load_model_request(session_id: str, request_id: str, *, user_id: str) -> StoredModelRequest:
    """Read one owner's request checkpoint, the prefix it cites and its stored bodies, read-only.

    The prefix is re-folded from the Event log and must hash to the digest
    the checkpoint cites; every body must hash to its digest.
    """
    async with get_db_session(read_only=True) as db:
        session_row = await _owned_session(db, session_id, user_id)
        checkpoints = (await db.scalars(select(AgentEvent).where(
            AgentEvent.session_id == session_id, AgentEvent.user_id == user_id,
            AgentEvent.kind == "model.requested").order_by(AgentEvent.sequence))).all()
        event = next((row for row in checkpoints if row.payload.get("request_id") == request_id), None)
        if event is None:
            raise LookupError(f"no model request {request_id!r} in this session")
        payload = _current_format("event", event.kind, event.payload)
        if payload is None or "system" not in payload:
            raise AgentEventProjectionError("model request checkpoint does not record what the request was built from")
        rows = await _event_rows(db, session_row, first_sequence=1, limit=int(payload["event_sequence"]))
        surface = project_model_agent_events(rows)
        if surface.event_digest != payload["event_digest"]:
            raise AgentEventProjectionError("model request checkpoint cites a prefix the Event log does not hold")
        stored = (await db.execute(select(ModelRequestContent.digest, ModelRequestContent.body).where(
            ModelRequestContent.user_id == user_id,
            ModelRequestContent.digest.in_(_cited_digests(payload))))).all()
    bodies = {}
    for digest, body in stored:
        if hashlib.sha256(body.encode("ascii")).hexdigest() != digest:
            raise AgentEventProjectionError("stored model request body does not match its digest")
        bodies[digest] = json.loads(body)
    return StoredModelRequest(payload=payload, message_id=event.message_id, surface=surface, bodies=bodies)
