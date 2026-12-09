"""The pure fold of one Agent-event prefix into its public and model Surfaces.

``agent_events`` is the Agent kernel's source of truth; ``session.event_append``
writes it. The public projector rebuilds the API/UI Surface without private
replay data; the model projector rebuilds the exact model-visible Surface plus
API-hidden tool/provider replay identity. Both are ``EventFold`` applied one
event at a time, with no database, and projection fails closed on a sequence
gap. The fold also keeps the logical turn of every Message (``turn_index``),
which tail repair and stable event ranges read.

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
kept.  Every reader of stored payloads goes through the fold.  Stored events
are never rewritten, and prefix digests cite the stored bytes.
A version no upgrade reaches, or one newer than N, is refused.  A bump takes
two releases so a rollback never meets a version it cannot read: the first
raises ``FORMAT_VERSIONS`` to N and adds the upgrade while writers keep
writing N - 1 (the ``*_SCHEMA_VERSION`` constants); the second raises the
writer's constant to N.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import json
import re
from typing import Any

from agent.extensions import evidence_kinds
from db.models.agent_event import AgentEvent
from db.models.part import PRIVATE_TOOL_PART_FIELDS
from models.message import MessageWithParts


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


def json_safe_copy(value: Any, *, sort_keys: bool = True) -> Any:
    """Return a detached JSON value while preserving ordinary Unicode text.

    ``sort_keys=False`` keeps each object's key order (a stored row body).
    """
    # Fail before appending if a supposedly canonical payload is not JSON.
    # PostgreSQL JSONB also rejects NUL bytes, so canonicalization strips them
    # before encoding. Replacing the encoded ``\\u0000`` spelling would also
    # corrupt a legitimate user example containing those six literal bytes.
    encoded = json.dumps(
        _without_nul(value),
        ensure_ascii=False,
        sort_keys=sort_keys,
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
#: The seeds whose model versions ``event_append._model_seed_markers`` reads.
_SEED_MARKER_KINDS = frozenset({"surface.seed", "surface.model_seed"})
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


@dataclass(frozen=True, slots=True)
class SurfaceDelta:
    """What one event changes in the public Surface: one Message or Part state, or removed Messages.

    The fold applies it to its maps (``EventFold.apply``); the transcript writer
    applies it to the rows (``session.transcript_writer``). Both take it from
    ``surface_delta``, so the two cannot disagree on what an event changes.
    """

    message: dict[str, Any] | None = None
    part: dict[str, Any] | None = None
    removed: tuple[str, ...] = ()


def surface_delta(kind: str, payload: Mapping[str, Any], session_id: str | None) -> SurfaceDelta | None:
    """The public Surface change of one event other than a seed; None when it changes nothing there.

    Validates what the event alone can show. Whether a Part's Message exists
    is the fold's to check, against the prefix before it.
    """
    if kind in {"message.created", "message.updated"}:
        state = payload.get("message")
        if not isinstance(state, dict):
            raise AgentEventProjectionError("Message event has no state")
        if not str(state.get("id") or "") or str(state.get("session_id")) != session_id:
            raise AgentEventProjectionError("Message event targets another Session")
        return SurfaceDelta(message=state)
    if kind in _PART_EVENT_KINDS:
        state = payload.get("part")
        if not isinstance(state, dict):
            raise AgentEventProjectionError("Part event has no state")
        if (
            not str(state.get("id") or "")
            or not str(state.get("message_id") or "")
            or str(state.get("session_id")) != session_id
        ):
            raise AgentEventProjectionError("Part event has no owning Message")
        return SurfaceDelta(part=state)
    if kind == "surface.messages_removed":
        removed = payload.get("message_ids")
        if not isinstance(removed, list):
            raise AgentEventProjectionError("Surface removal has no Message ids")
        return SurfaceDelta(removed=tuple(str(message_id) for message_id in removed))
    return None


# Digests of the newest prefixes, for a caller that compares two adjacent ones.
_RECENT_DIGESTS = 256


def _event_id(event: AgentEvent | Mapping[str, Any]) -> str | None:
    value = event.get("id") if isinstance(event, Mapping) else getattr(event, "id", None)
    return str(value) if value is not None else None


def _state_sort_key(state: Mapping[str, Any]) -> tuple[str, str]:
    return str(state.get("created_at") or ""), str(state.get("id") or "")


@dataclass(frozen=True, slots=True)
class _ProjectedMessage:
    """One Message's model projection and the stored objects it was projected from."""

    state: dict[str, Any]
    parts: tuple[Any, ...]
    identities: tuple[dict[str, Any] | None, ...]
    model: MessageWithParts


def _same_objects(left: tuple[Any, ...], right: tuple[Any, ...]) -> bool:
    return len(left) == len(right) and all(a is b for a, b in zip(left, right))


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
        "last_turn_event", "last_removal_event_id", "shared", "seed_markers",
        "_surface", "_projected", "_replayed",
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
        # The stored model versions of the first two seed events, as the
        # seed probe reads them (event_append._model_seed_markers).
        self.seed_markers: tuple[Any, ...] = ()
        # Caches of model_surface (see there); never part of the fold's state.
        self._surface: CanonicalModelSurface | None = None
        self._projected: dict[str, _ProjectedMessage] = {}
        self._replayed: dict[str, tuple[dict[str, Any], ProviderReplayRecord]] = {}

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
        copy.seed_markers = self.seed_markers
        # Shared, not copied: model_surface replaces a fold's caches whole.
        copy._surface = None
        copy._projected = self._projected
        copy._replayed = self._replayed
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
        self._surface = None
        stored = _json_copy(_event_value(event, "payload"))
        payload = _current_format("event", kind, stored)
        if payload is None:
            raise AgentEventProjectionError("unsupported Agent event payload version")
        if kind in _SEED_MARKER_KINDS and len(self.seed_markers) < 2:
            model = stored.get("model") if isinstance(stored, Mapping) else None
            self.seed_markers += (model.get("version") if isinstance(model, Mapping) else None,)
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

        delta = surface_delta(kind, payload, session_id)
        if delta is not None:
            if delta.message is not None:
                message_id = str(delta.message["id"])
                self.messages[message_id] = delta.message
                if message_id not in self.parts:
                    self.parts[message_id] = {}
                    self._owned_parts.add(message_id)
            elif delta.part is not None:
                message_id = str(delta.part["message_id"])
                if message_id not in self.messages:
                    raise AgentEventProjectionError("Part event has no owning Message")
                self._parts_of(message_id)[str(delta.part["id"])] = delta.part
            for message_id in delta.removed:
                self.messages.pop(message_id, None)
                self.parts.pop(message_id, None)
                self._owned_parts.discard(message_id)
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
        return [{**message, "parts": parts} for message, parts in self._ordered_messages()]

    def _ordered_messages(self) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
        """Each stored Message state with its stored Part states, both in Surface order."""
        return [
            (message, sorted((self.parts.get(str(message["id"])) or {}).values(), key=_state_sort_key))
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
        """Exactly ``project_model_agent_events`` of this prefix, shared and read only.

        A fold returns the same surface until it applies another event. Its
        Messages and replay records are reused, not copied: a fold extended
        from this one reprojects only a Message whose stored state, Parts or
        tool identities changed (stored states are never mutated, so the same
        objects mean the same projection). A caller that changes a Message
        works on its own copy (``memory.tool_projection``,
        ``assistant.projection``, ``agent.context.compaction``).
        """
        if self._surface is not None:
            return self._surface
        if not self.model:
            raise RuntimeError("This EventFold was built for the public Surface only")
        if not self.sequence:
            raise AgentEventProjectionError("Session has no canonical Agent events")
        if self.excluded_message_ids - self.known_message_ids:
            raise AgentEventProjectionError(
                "model Surface exclusion references an unknown Message"
            )
        self._raise_model_error()
        if self.unknown_replay_ids - self.known_message_ids:
            raise AgentEventProjectionError("invalid provider replay item")
        if not self.has_model_seed:
            raise AgentEventProjectionError(
                "canonical model seed is missing; seed legacy Session before loading"
            )

        # Replacement/exclusion only select and reorder whole messages. Detach
        # their contents once below, after discarded messages have been removed.
        ordered = self._ordered_messages()
        # ``initial`` lives to the end of the call, so no other object takes
        # one of its ids while ``stored_of`` maps them to stored states.
        initial = [{**message, "parts": parts} for message, parts in ordered]
        stored_of = {id(state): message for state, (message, _parts) in zip(initial, ordered)}
        model_states = initial
        for replacement in self.replacements:
            model_states = _apply_replacement_projection(model_states, replacement)

        model_states = [
            state
            for state in model_states
            if str(state.get("id") or "") not in self.excluded_message_ids
        ]

        models: list[MessageWithParts] = []
        projected: dict[str, _ProjectedMessage] = {}
        for state in model_states:
            message_id = str(state.get("id") or "")
            parts = tuple(state.get("parts") or ())
            identities = tuple(
                self.identities.get(str(part.get("id") or "")) if isinstance(part, Mapping) else None
                for part in parts
            )
            stored = stored_of.get(id(state))
            known = self._projected.get(message_id)
            if (known is not None and known.state is stored and _same_objects(known.parts, parts)
                    and _same_objects(known.identities, identities)):
                model = known.model
            else:
                model = self._project_message(state)
            if stored is not None:
                projected[message_id] = _ProjectedMessage(stored, parts, identities, model)
            models.append(model)

        projected_message_ids = {str(item.get("id")) for item in model_states}
        replayed: dict[str, tuple[dict[str, Any], ProviderReplayRecord]] = {}
        for item in sorted(
            self.provider_items.values(),
            key=lambda item: (
                str(item.get("created_at") or ""),
                int(item.get("stream_seq") or 0),
                int(item.get("origin_seq") or 0),
                str(item.get("id") or ""),
            ),
        ):
            if str(item.get("message_id")) not in projected_message_ids:
                continue
            known_replay = self._replayed.get(str(item["id"]))
            record = (known_replay[1] if known_replay is not None and known_replay[0] is item
                      else ProviderReplayRecord(**deepcopy(item)))
            replayed[str(item["id"])] = (item, record)
        surface = CanonicalModelSurface(
            session_id=str(self.session_id),
            event_sequence=self.sequence,
            event_digest=str(self.digest),
            replacement_generation=len(self.replacements),
            messages=tuple(models),
            provider_replay=tuple(record for _item, record in replayed.values()),
        )
        # Replaced whole, never updated in place: a clone shares these until
        # its own call, and another thread may be reading them.
        self._projected, self._replayed, self._surface = projected, replayed, surface
        return surface

    def _project_message(self, state: Mapping[str, Any]) -> MessageWithParts:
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
            return MessageWithParts.model_validate(value)
        except Exception as exc:
            raise AgentEventProjectionError(
                f"invalid model Surface Message {value.get('id')}"
            ) from exc

    def _raise_model_error(self) -> None:
        if self.model_error is not None:
            error = self.model_error
            try:
                fresh = type(error)(*error.args)
            except Exception:
                fresh = AgentEventProjectionError(str(error))
            raise fresh from None

    def private_state(self) -> tuple[dict[str, dict[str, Any]], tuple[ProviderReplayRecord, ...]]:
        """The un-compacted private sidecars of the public Surface, for rebuild and fork.

        Tool identities of the Parts still present and provider replay of the
        Messages still present, ordered by origin. Replacements and model
        exclusions do not apply: they shape model context, not the copied rows.
        """
        if not self.model:
            raise RuntimeError("This EventFold was built for the public Surface only")
        if not self.sequence:
            raise AgentEventProjectionError("Session has no canonical Agent events")
        self._raise_model_error()
        if self.unknown_replay_ids - self.known_message_ids:
            raise AgentEventProjectionError("invalid provider replay item")
        if not self.has_model_seed:
            raise AgentEventProjectionError("canonical model seed is missing")
        present = {part_id for parts in self.parts.values() for part_id in parts}
        identities = {
            part_id: deepcopy(identity)
            for part_id, identity in self.identities.items()
            if part_id in present
        }
        providers = tuple(
            ProviderReplayRecord(**deepcopy(item))
            for item in sorted(
                self.provider_items.values(),
                key=lambda value: (int(value["origin_seq"]), str(value["id"])),
            )
            if str(item["message_id"]) in self.messages
        )
        return identities, providers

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
    return EventFold.replay(events).private_state()
