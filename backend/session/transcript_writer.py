"""The one writer of a Session's transcript.

The transcript is the canonical event log (``session.event_fold``) and the
rows clients page through: ``messages`` and ``parts``, and the private
provider replay in ``internal_parts``. ``append(db, session_row, change)``
makes every change to them, in the caller's transaction and under the owning
Session's write lock (``prepare_agent_event_write``):

1. a legacy Session is seeded first, so its log starts from the rows it had;
2. the change's rows are written and its events appended;
3. the event's one-step delta (``event_fold.surface_delta``, the step the
   fold applies) is applied to the rows: a Message or Part row keeps exactly
   the public state its event carries (provider data sanitized in both), and
   a removal deletes the Messages it names with their Parts and private rows;
4. the trajectory fact the change carries is recorded in the transaction, and
   its bus announcement is published once the transaction commits. A change
   that carries neither is written silently (tail repair writes so).

A Session that this transaction appends anything else to first is seeded by
the caller before that append (``prepare``): the seed must be its first event.

Removals are checked against the log before anything is written: a removal
that takes a committed compaction summary without its boundary, or that
would leave a readable model Surface unreadable, is refused with
``TranscriptConflictError``.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from db.models.agent_event import AgentEvent
from db.models.internal_part import InternalPart
from db.models.message import Message
from db.models.part import Part, public_part_data
from db.models.session import Session
from session.event_append import (
    append_message_events_locked,
    append_part_event_locked,
    append_provider_replay_event_locked,
    append_surface_remove_locked,
    ensure_surface_seed_locked,
    sanitize_message_error,
    sanitize_public_part_data,
)
from session.event_fold import (
    AgentEventProjectionError,
    RunFence,
    json_safe_copy,
    surface_delta,
)


class TranscriptConflictError(ValueError):
    """The change would break an invariant of the log; nothing was written."""


@dataclass(frozen=True, slots=True)
class Fact:
    """A trajectory fact recorded with a change (``session.session.record_projection_in_tx``).

    ``data`` may be a function, called once the change is written (a fact that
    quotes the written row).
    """

    event_type: str
    data: Mapping[str, Any] | Callable[[], Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class PartCreated:
    """A new Part. ``data`` is its body; its ``id`` and ``type`` name the row.

    ``message`` is the owning Message row (read when omitted). ``identity`` is
    the API-hidden replay identity of a tool Part (``tool_part_identity``).
    ``stored`` is the row an earlier attempt of this same create already
    stored (an idempotent retry): nothing is written or appended, while the
    fact and announcement repeat. ``record`` records ``part.committed``;
    ``announce`` publishes ``part.created`` after commit.
    """

    data: Mapping[str, Any]
    message: Message | None = None
    created_at: datetime | None = None
    identity: Mapping[str, Any] | None = None
    stored: Part | None = None
    record: bool = False
    announce: bool = False


@dataclass(frozen=True, slots=True)
class PartUpdated:
    """A Part's new body (and, for a tool Part, its replay identity)."""

    part: Part
    data: Mapping[str, Any]
    message: Message | None = None
    identity: Mapping[str, Any] | None = None
    record: bool = False
    announce: bool = False


@dataclass(frozen=True, slots=True)
class MessageCreated:
    """A new Message with the Parts it is created with.

    Columns left None keep their table default; ``session_id`` and ``user_id``
    are the Session's. The rows are inserted together before the first event,
    because the turn a User Message opens depends on its Parts.
    ``turn_id`` names its logical turn (otherwise resolved from the run).
    ``announce`` is the ``message`` of the ``message.created`` bus event.
    """

    id: str
    role: str
    parent_id: str | None = None
    agent: str | None = None
    model: str | None = None
    model_id: str | None = None
    variant: str | None = None
    client_message_id: str | None = None
    format: dict | None = None
    finish: str | None = None
    summary: bool | None = None
    created_at: datetime | None = None
    parts: tuple[PartCreated, ...] = ()
    turn_id: str | None = None
    fact: Fact | None = None
    announce: Mapping[str, Any] | None = None


_MESSAGE_COLUMNS = (
    "id", "role", "parent_id", "agent", "model", "model_id", "variant",
    "client_message_id", "format", "finish", "summary", "created_at",
)


@dataclass(frozen=True, slots=True)
class MessageUpdated:
    """New values for a Message's columns.

    ``settle`` runs in the transaction after the values are written and before
    the event: a session kind's settlement of a finished Message, which may
    amend the row, and the event then carries the result.
    ``announce`` is the ``message`` of the ``message.updated`` bus event.
    """

    message: Message
    changes: Mapping[str, Any] = field(default_factory=dict)
    turn_id: str | None = None
    settle: Callable[[Message], Awaitable[None]] | None = None
    fact: Fact | None = None
    announce: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class MessagesRemoved:
    """Messages taken out of the Surface, with their Parts and private rows.

    Earlier events keep the removed branch, so it stays auditable.
    """

    message_ids: tuple[str, ...]
    fact: Fact | None = None


@dataclass(frozen=True, slots=True)
class ProviderReplayAdded:
    """One private provider transcript item (a row built by ``session.internal_parts``)."""

    row: InternalPart


@dataclass(frozen=True, slots=True)
class ProviderReplayImported:
    """Private provider replay copied into a Session (a fork).

    ``records`` are the items as its one ``surface.model_import`` event
    carries them (``private_provider_state``); a row is inserted for each.
    The event is appended under ``idempotency_key``.
    """

    records: tuple[Mapping[str, Any], ...]
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class SurfaceCopied:
    """The whole Surface of a new Session copied from another one (a fork).

    ``messages`` are Message columns, each with its Parts' columns under
    ``parts``. The Session must have no events yet: the seed, its first event,
    is the copied Surface.
    """

    messages: tuple[Mapping[str, Any], ...]


TranscriptChange = (
    MessageCreated | MessageUpdated | PartCreated | PartUpdated
    | MessagesRemoved | ProviderReplayAdded | ProviderReplayImported | SurfaceCopied
)


async def prepare(db: AsyncSession, session_row: Session) -> None:
    """Seed a legacy Session before this transaction appends anything else to its log."""
    await ensure_surface_seed_locked(db, session_row)


async def append(
    db: AsyncSession,
    session_row: Session,
    change: TranscriptChange,
    *,
    run_fence: RunFence | None = None,
) -> Message | Part | InternalPart | None:
    """Write one transcript change under the Session lock the caller holds.

    Returns the written Message or Part row (the provider replay row for
    ``ProviderReplayAdded``); None for a removal, an import or a copy.
    """
    if isinstance(change, SurfaceCopied):
        await _copy_surface(db, session_row, change)
        return None
    await ensure_surface_seed_locked(db, session_row)
    if isinstance(change, MessageCreated):
        written = await _create_message(db, session_row, change, run_fence)
    elif isinstance(change, MessageUpdated):
        written = await _update_message(db, session_row, change, run_fence)
    elif isinstance(change, PartCreated):
        written = await _create_part(db, session_row, change, run_fence)
    elif isinstance(change, PartUpdated):
        written = await _update_part(db, session_row, change, run_fence)
    elif isinstance(change, MessagesRemoved):
        await _remove_messages(db, session_row, change, run_fence)
        written = None
    elif isinstance(change, ProviderReplayAdded):
        written = await _add_provider_replay(db, session_row, change, run_fence)
    elif isinstance(change, ProviderReplayImported):
        await _import_provider_replay(db, session_row, change)
        written = None
    else:
        raise TypeError(f"not a transcript change: {type(change).__name__}")
    return written


# -- Messages ----------------------------------------------------------------


async def _create_message(db, session_row, change: MessageCreated, run_fence) -> Message:
    columns = {name: getattr(change, name) for name in _MESSAGE_COLUMNS}
    columns["created_at"] = columns["created_at"] or datetime.now(timezone.utc)
    row = Message(
        session_id=session_row.id,
        user_id=session_row.user_id,
        # A column left None keeps its table default (``summary`` is false).
        **{name: value for name, value in columns.items() if value is not None},
    )
    db.add(row)
    part_rows = [_new_part_row(session_row, spec, row, created_at=row.created_at) for spec in change.parts]
    db.add_all(part_rows)
    await db.flush()
    events = await append_message_events_locked(
        db, session_row, row, operation="created", run_fence=run_fence, logical_turn_id=change.turn_id,
    )
    _check_message_delta(session_row, row, events)
    await _record(db, session_row, change.fact, message_id=row.id)
    _announce_message(db, session_row, "created", change.announce, run_fence)
    for spec, part_row in zip(change.parts, part_rows):
        await _append_part(db, session_row, spec, part_row, row, created=True, run_fence=run_fence)
    return row


async def _update_message(db, session_row, change: MessageUpdated, run_fence) -> Message:
    row = change.message
    _check_owner(session_row, row)
    changes = dict(change.changes)
    if "error" in changes:
        changes["error"] = sanitize_message_error(changes["error"])
    for name, value in changes.items():
        if name not in _UPDATABLE_MESSAGE_COLUMNS:
            raise ValueError(f"Message column {name!r} is not an updatable transcript column")
        setattr(row, name, value)
    await db.flush()
    if change.settle is not None:
        await change.settle(row)
        await db.flush()
    events = await append_message_events_locked(
        db, session_row, row, operation="updated", run_fence=run_fence, logical_turn_id=change.turn_id,
    )
    _check_message_delta(session_row, row, events)
    await _record(db, session_row, change.fact, message_id=row.id)
    _announce_message(db, session_row, "updated", change.announce, run_fence)
    return row


#: The public columns a Message event carries, other than its identity and creation.
_UPDATABLE_MESSAGE_COLUMNS = frozenset({
    "parent_id", "agent", "model", "model_id", "variant", "client_message_id", "format", "finish",
    "summary", "tokens", "error", "reaction", "reaction_reason", "structured",
})


def _check_owner(session_row: Session, row: Message | Part) -> None:
    if row.session_id != session_row.id or row.user_id != session_row.user_id:
        raise AgentEventProjectionError("transcript row crosses its Session owner")


def _check_message_delta(session_row, row: Message, events: Sequence[AgentEvent]) -> None:
    """The Message event folds into this row (its error, the one sanitized column, is already the event's)."""
    for event in events:
        delta = surface_delta(event.kind, event.payload, session_row.id)
        if delta is not None and (delta.message is None or delta.message["id"] != row.id):
            raise AgentEventProjectionError("Message event does not fold into its row")


def _announce_message(db, session_row, operation: str, message: Mapping[str, Any] | None,
                      run_fence: RunFence | None) -> None:
    if message is None:
        return
    from bus.events import MESSAGE_CREATED, MESSAGE_UPDATED

    payload = {"userId": session_row.user_id, "sessionId": session_row.id, "message": dict(message)}
    if run_fence is not None:
        payload["generation"] = run_fence[2]
    _publish_after_commit(db, MESSAGE_CREATED if operation == "created" else MESSAGE_UPDATED, payload)


# -- Parts -------------------------------------------------------------------


def _clean_part_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """The Part body as its event carries it: public, sanitized, JSON-safe.

    The row keeps the caller's key order (the event's copy is canonical).
    """
    return json_safe_copy(sanitize_public_part_data(public_part_data(deepcopy(dict(data)))), sort_keys=False)


def _new_part_row(session_row: Session, spec: PartCreated, message: Message, *, created_at: datetime) -> Part:
    data = _clean_part_data(spec.data)
    part_id = str(data.get("id") or "")
    if not part_id:
        raise ValueError("a new Part needs its id")
    if (str(data.get("session_id") or session_row.id) != session_row.id
            or str(data.get("message_id") or message.id) != message.id):
        raise ValueError("Part body crosses its Session owner")
    return Part(
        id=part_id,
        message_id=message.id,
        session_id=session_row.id,
        user_id=session_row.user_id,
        type=str(data.get("type") or "text"),
        data=data,
        **dict(spec.identity or {}),
        created_at=spec.created_at or created_at,
    )


async def _owning_message(db, session_row, part_message_id: str, message: Message | None) -> Message:
    if message is None:
        message = await db.get(Message, part_message_id)
    if message is None or message.id != part_message_id:
        raise LookupError("message not found")
    _check_owner(session_row, message)
    return message


async def _create_part(db, session_row, change: PartCreated, run_fence) -> Part:
    if change.stored is not None:
        row = change.stored
        data = _clean_part_data(change.data)
        _check_owner(session_row, row)
        if not (
            row.id == data.get("id")
            and row.message_id == str(data.get("message_id") or row.message_id)
            and row.type == str(data.get("type") or "text")
            and row.data == data
            and all(getattr(row, key) == value for key, value in (change.identity or {}).items())
        ):
            raise ValueError("Part create idempotency conflict")
        message = await _owning_message(db, session_row, row.message_id, change.message)
        await _finish_part(db, session_row, change, row, message, created=True, run_fence=run_fence)
        return row
    message_id = str(change.data.get("message_id") or (change.message.id if change.message else ""))
    message = await _owning_message(db, session_row, message_id, change.message)
    row = _new_part_row(session_row, change, message, created_at=datetime.now(timezone.utc))
    db.add(row)
    await db.flush()
    await _append_part(db, session_row, change, row, message, created=True, run_fence=run_fence)
    return row


async def _update_part(db, session_row, change: PartUpdated, run_fence) -> Part:
    row = change.part
    _check_owner(session_row, row)
    message = await _owning_message(db, session_row, row.message_id, change.message)
    data = _clean_part_data(change.data)
    if str(data.get("session_id") or session_row.id) != session_row.id:
        raise ValueError("Part payload crosses its Session owner")
    row.data = data
    for name, value in (change.identity or {}).items():
        setattr(row, name, value)
    await db.flush()
    await _append_part(db, session_row, change, row, message, created=False, run_fence=run_fence)
    return row


async def _append_part(db, session_row, change: PartCreated | PartUpdated, row: Part, message: Message,
                       *, created: bool, run_fence) -> None:
    event = await append_part_event_locked(
        db, session_row, row, message, operation="created" if created else "updated", run_fence=run_fence,
    )
    delta = surface_delta(event.kind, event.payload, session_row.id)
    if delta is None or delta.part is None or delta.part["id"] != row.id or delta.part["data"] != row.data:
        raise AgentEventProjectionError("Part event does not fold into its row")
    await _finish_part(db, session_row, change, row, message, created=created, run_fence=run_fence)


async def _finish_part(db, session_row, change: PartCreated | PartUpdated, row: Part, message: Message,
                       *, created: bool, run_fence) -> None:
    if change.record:
        await _record(db, session_row, Fact("part.committed", {
            "part": deepcopy(row.data), "operation": "created" if created else "updated",
        }), message_id=row.message_id, part_id=row.id, message_role=message.role)
    if change.announce:
        from bus.events import PART_CREATED, PART_UPDATED

        payload = {
            "userId": session_row.user_id,
            "sessionId": session_row.id,
            "messageId": row.message_id,
            "part": {key: deepcopy(value) for key, value in row.data.items()
                     if key not in {"session_id", "message_id", "state"}},
        }
        if run_fence is not None:
            payload["generation"] = run_fence[2]
        _publish_after_commit(db, PART_CREATED if created else PART_UPDATED, payload)


# -- Removal -----------------------------------------------------------------


async def _remove_messages(db, session_row, change: MessagesRemoved, run_fence) -> None:
    from session.internal_parts import delete_internal_parts_for_messages_locked

    await _check_removal(db, session_row, change.message_ids)
    event = await append_surface_remove_locked(
        db, session_row, message_ids=list(change.message_ids), run_fence=run_fence,
    )
    # The rows deleted are the ones the fold drops. Lock order is
    # Session -> private event -> public Part/Message.
    removed = list(surface_delta(event.kind, event.payload, session_row.id).removed)
    await delete_internal_parts_for_messages_locked(db, session_row, removed)
    await db.execute(Part.__table__.delete().where(
        Part.message_id.in_(removed), Part.session_id == session_row.id, Part.user_id == session_row.user_id,
    ))
    await db.execute(Message.__table__.delete().where(
        Message.id.in_(removed), Message.session_id == session_row.id, Message.user_id == session_row.user_id,
    ))
    await _record(db, session_row, change.fact)


async def _check_removal(db, session_row, message_ids: Sequence[str]) -> None:
    """Refuse a removal the log's replacement records do not allow."""
    from session.fold_cache import load_event_fold_locked

    fold = await load_event_fold_locked(db, session_row)
    removed = set(message_ids)
    for replacement in fold.replacements:
        summary = str(replacement.get("summary_message_id") or "")
        boundary = str(replacement.get("boundary_user_message_id") or "")
        # A summary answers no prompt, and the boundary left behind would read
        # as a compaction that never finished.
        if summary in removed and summary in fold.messages and boundary not in removed:
            raise TranscriptConflictError(
                "A compaction summary cannot be regenerated; regenerate a reply instead"
            )
    try:
        fold.model_surface()
    except AgentEventProjectionError:
        # Already unreadable: this removal is not what breaks it.
        return
    trial = fold.clone()
    trial.apply({
        "id": None, "sequence": fold.sequence + 1, "session_id": session_row.id, "event_key": "",
        "kind": "surface.messages_removed", "run_id": None, "generation": None, "turn_id": None,
        "step_id": None, "message_id": None, "part_id": None, "tool_call_id": None,
        "payload": {"message_ids": list(message_ids), "version": 1},
    })
    try:
        trial.model_surface()
    except AgentEventProjectionError as exc:
        raise TranscriptConflictError(f"Removing these messages would leave the conversation unreadable: {exc}") \
            from None


# -- Provider replay and copies ------------------------------------------------


async def _add_provider_replay(db, session_row, change: ProviderReplayAdded, run_fence) -> InternalPart:
    row = change.row
    db.add(row)
    await db.flush()
    await append_provider_replay_event_locked(db, session_row, row, run_fence=run_fence)
    return row


async def _import_provider_replay(db, session_row, change: ProviderReplayImported) -> None:
    from session.event_append import append_agent_event_locked

    if not change.records:
        return
    now = datetime.now(timezone.utc)
    db.add_all([InternalPart(
        session_id=session_row.id,
        user_id=session_row.user_id,
        **{key: deepcopy(value) for key, value in record.items() if key != "created_at"},
        created_at=_stored_time(record.get("created_at"), now),
    ) for record in change.records])
    await db.flush()
    await append_agent_event_locked(
        db,
        session_row,
        kind="surface.model_import",
        payload={"model": {
            "version": 1,
            "part_replay": {},
            "provider_replay": [deepcopy(dict(record)) for record in change.records],
        }},
        idempotency_key=change.idempotency_key,
    )


def _stored_time(value: Any, fallback: datetime) -> datetime:
    """An event's ISO time as a row column (``fallback`` when it has none)."""
    if not isinstance(value, str):
        return fallback
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return fallback
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


async def _copy_surface(db, session_row, change: SurfaceCopied) -> None:
    for message in change.messages:
        columns = {key: value for key, value in message.items() if key != "parts"}
        db.add(Message(session_id=session_row.id, user_id=session_row.user_id, **columns))
        for part in message.get("parts") or ():
            db.add(Part(session_id=session_row.id, user_id=session_row.user_id, message_id=columns["id"], **part))
    await db.flush()
    # The seed is the complete copied Surface image: one event folds into all of it.
    if await ensure_surface_seed_locked(db, session_row) is None:
        raise TranscriptConflictError("a copied Surface needs a Session without events")


# -- Facts and announcements ---------------------------------------------------


async def _record(db, session_row, fact: Fact | None, *, message_role: str | None = None, **ids) -> None:
    if fact is None:
        return
    from session.session import record_projection_in_tx

    data = fact.data() if callable(fact.data) else fact.data
    await record_projection_in_tx(db, session_row.id, session_row.user_id, fact.event_type, dict(data),
                                  message_role=message_role, **ids)


def _publish_after_commit(db, topic: str, payload: dict[str, Any]) -> None:
    from bus import bus
    from question.runtime import after_commit

    after_commit(db, lambda: bus.publish(topic, payload))
