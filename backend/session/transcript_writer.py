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

A sample of writes (``transcript_parity_sample_rate``) is followed, once it
commits, by ``check_transcript_parity``: the fold of the whole log compared
with the rows, in one read snapshot. A mismatch is logged, never raised.

A Session that this transaction appends anything else to first is seeded by
the caller before that append (``prepare``): the seed must be its first event.

Removals are checked against the log before anything is written: a removal
that takes a committed compaction summary without its boundary, or that
would leave a readable model Surface unreadable, is refused with
``TranscriptConflictError``.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import random
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.extensions import session_kind
from core.log import create_logger
from db.models.agent_event import AgentEvent
from db.models.internal_part import InternalPart
from db.models.message import Message
from db.models.part import Part, public_part_data
from db.models.session import Session
from session import event_append
from session.event_append import (
    ensure_surface_seed_locked,
    private_part_state,
    private_provider_state,
    public_message_state,
    public_part_state,
    sanitize_message_error,
    sanitize_public_part_data,
)
from session.event_fold import (
    AgentEventProjectionError,
    EventFold,
    RunFence,
    json_safe_copy,
    surface_delta,
)


log = create_logger("session.transcript")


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
    # The refusal when the removal would take a compaction summary but keep
    # its boundary, in the words of the caller's action.
    summary_refusal: str = "A compaction summary cannot be removed while its compaction boundary stays"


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
    _sample_parity(db, session_row)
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
    events = await _append_message_events(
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
    events = await _append_message_events(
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
    event = await _append_part_event(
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

    await _check_removal(db, session_row, change)
    event = await _append_removal(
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


async def _check_removal(db, session_row, change: MessagesRemoved) -> None:
    """Refuse a removal the log's replacement records do not allow."""
    from session.fold_cache import _project_fold, load_event_fold_locked

    fold = await load_event_fold_locked(db, session_row)
    removed = set(change.message_ids)
    for replacement in fold.replacements:
        summary = str(replacement.get("summary_message_id") or "")
        boundary = str(replacement.get("boundary_user_message_id") or "")
        # A summary answers no prompt, and the boundary left behind would read
        # as a compaction that never finished.
        if summary in removed and summary in fold.messages and boundary not in removed:
            raise TranscriptConflictError(change.summary_refusal)
    # Projection is CPU work over the whole Session, done while the caller
    # holds the Session locks: a long Session builds it off the ASGI loop.
    problem = await _project_fold(_unreadable_after_removal, fold, list(change.message_ids))
    if problem is not None:
        raise TranscriptConflictError(f"Removing these messages would leave the conversation unreadable: {problem}")


def _unreadable_after_removal(fold: EventFold, message_ids: list[str]) -> str | None:
    """Why removing these Messages would make a readable model Surface unreadable, if it would.

    Only the Surface after the removal is built. The current one is built
    only when that fails, to tell a removal that breaks the Surface from one
    that was already unreadable, which is not this removal's doing.
    """
    trial = fold.clone()
    trial.apply({
        "id": None, "sequence": fold.sequence + 1, "session_id": fold.session_id, "event_key": "",
        "kind": "surface.messages_removed", "run_id": None, "generation": None, "turn_id": None,
        "step_id": None, "message_id": None, "part_id": None, "tool_call_id": None,
        "payload": {"message_ids": message_ids, "version": 1},
    })
    try:
        trial.model_surface()
        return None
    except AgentEventProjectionError as exc:
        problem = str(exc)
    try:
        fold.model_surface()
    except AgentEventProjectionError:
        return None
    return problem


# -- Provider replay and copies ------------------------------------------------


async def _add_provider_replay(db, session_row, change: ProviderReplayAdded, run_fence) -> InternalPart:
    row = change.row
    db.add(row)
    await db.flush()
    await _append_provider_replay(db, session_row, row, run_fence=run_fence)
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
    _sample_parity(db, session_row)


# -- Events ------------------------------------------------------------------
# The events of a change, appended after its rows are written.


async def _append_message_events(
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
    turn_id = await _logical_turn_id(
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
            events.append(await event_append.append_agent_event_locked(
                db,
                session_row,
                kind="turn.started",
                payload={"message_id": message.id},
                run_fence=run_fence,
                turn_id=turn_id,
                message_id=message.id,
            ))
    events.append(await event_append.append_agent_event_locked(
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
        events.append(await event_append.append_agent_event_locked(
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


async def _logical_turn_id(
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
        run_turns = event_append._log_memo(db).run_turns
        if (session_row.id, run_id, generation) in run_turns:
            return run_turns[session_row.id, run_id, generation]
        started = (await db.execute(select(AgentEvent.turn_id).where(
            AgentEvent.session_id == session_row.id,
            AgentEvent.run_id == run_id,
            AgentEvent.generation == generation,
            AgentEvent.kind == "turn.started",
            AgentEvent.turn_id.is_not(None),
        ).order_by(AgentEvent.sequence).limit(1))).scalar_one_or_none()
        if started:
            run_turns[session_row.id, run_id, generation] = str(started)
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


async def _append_part_event(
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
    turn_id = await _logical_turn_id(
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
    return await event_append.append_agent_event_locked(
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


async def _append_removal(
    db: AsyncSession,
    session_row: Session,
    *,
    message_ids: Sequence[str],
    run_fence: RunFence | None = None,
) -> AgentEvent:
    ordered = list(message_ids)
    if not ordered or len(set(ordered)) != len(ordered):
        raise ValueError("Surface removal ids must be non-empty and unique")
    return await event_append.append_agent_event_locked(
        db,
        session_row,
        kind="surface.messages_removed",
        payload={"message_ids": ordered},
        run_fence=run_fence,
        message_id=ordered[0],
    )


async def _append_provider_replay(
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
    return await event_append.append_agent_event_locked(
        db,
        session_row,
        kind="provider.transcript",
        payload={"provider_replay": replay},
        run_fence=run_fence,
        message_id=row.message_id,
        part_id=row.id,
        idempotency_key=f"provider-replay:{row.id}",
    )


# -- Sampled parity ------------------------------------------------------------


# Running parity checks, kept referenced until they finish.
_PARITY_TASKS: set[asyncio.Task] = set()


def _sampled(rate: float) -> bool:
    """Whether this write is followed by a parity check (tests replace it)."""
    return rate > 0 and random.random() < rate


def _sample_parity(db, session_row: Session) -> None:
    from core.config import get_config

    if not _sampled(get_config().transcript_parity_sample_rate):
        return
    from question.runtime import after_commit

    key = (session_row.id, session_row.user_id)

    def start() -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(check_transcript_parity(*key), name=f"transcript-parity:{key[0]}")
        _PARITY_TASKS.add(task)
        task.add_done_callback(_PARITY_TASKS.discard)

    after_commit(db, start)


async def check_transcript_parity(session_id: str, user_id: str) -> bool | None:
    """Whether the fold of the Session's log equals its rows, read in one snapshot.

    Logs a mismatch; None when the Session cannot be checked (no log, or the
    read failed). Never raises: production runs it on a sample of writes.
    """
    from db.base import begin_snapshot, get_db_session
    from session.event_append import _surface_rows_locked
    from session.fold_cache import _project_fold, load_event_fold_locked

    try:
        async with get_db_session(read_only=True) as db:
            await begin_snapshot(db)
            session_row = (await db.execute(select(Session).where(
                Session.id == session_id, Session.user_id == user_id,
            ))).scalar_one_or_none()
            if session_row is None or (await db.execute(select(AgentEvent.id).where(
                    AgentEvent.session_id == session_id).limit(1))).scalar_one_or_none() is None:
                return None
            fold = await load_event_fold_locked(db, session_row)
            messages, parts = await _surface_rows_locked(db, session_row)
            # Building every row's state and comparing is CPU work over the
            # whole Session: a long one runs off the ASGI loop, like projections.
            difference = await _project_fold(_parity_difference, fold, session_id, messages, parts)
    except Exception:
        log.warning("transcript parity check could not read session %s", session_id, exc_info=True)
        return None
    if difference is None:
        return True
    log.warning("transcript parity mismatch in session %s: %s", session_id, difference)
    return False


def _parity_difference(fold: EventFold, session_id: str, messages: list[Message], parts: list[Part]) -> str | None:
    """Where the loaded rows differ from the fold, or None. The fold's states are compared, not copied."""
    from session.event_append import surface_snapshot_of

    live = surface_snapshot_of(session_id, messages, parts)["messages"]
    projected = fold.public_messages()
    return None if projected == live else _first_difference(projected, live)


def _first_difference(projected: Sequence[Mapping[str, Any]], live: Sequence[Mapping[str, Any]]) -> str:
    events = {str(item.get("id")): item for item in projected}
    rows = {str(item.get("id")): item for item in live}
    if events.keys() != rows.keys():
        return (f"messages only in the log {sorted(events.keys() - rows.keys())[:5]}, "
                f"only in rows {sorted(rows.keys() - events.keys())[:5]}")
    for message_id, state in events.items():
        row = rows[message_id]
        if state == row:
            continue
        fields = sorted(key for key in set(state) | set(row) if key != "parts" and state.get(key) != row.get(key))
        parts = {str(part.get("id")): part for part in state.get("parts") or []}
        row_parts = {str(part.get("id")): part for part in row.get("parts") or []}
        differing = sorted(part_id for part_id in parts.keys() | row_parts.keys()
                           if parts.get(part_id) != row_parts.get(part_id))
        return f"message {message_id}: fields {fields}, parts {differing[:5]}"
    return "message order"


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
