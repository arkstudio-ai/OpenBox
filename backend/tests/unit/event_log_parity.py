"""Event-log parity, balance diagnostics and read-model rebuild, for tests.

The canonical Agent event log (session/event_fold.py) is the source of truth;
``messages``/``parts``/``internal_parts`` are its read models. These helpers
compare a pure projection with the live read model, report open turns, steps,
tools and messages, and rebuild the read model from events. Only tests use
them; they were moved out of the kernel module unchanged.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.internal_part import InternalPart
from db.models.message import Message
from db.models.part import Part
from db.models.session import Session
from session.event_append import _surface_snapshot_locked, ensure_model_seed_locked, prepare_agent_event_write
from session.event_fold import (
    AgentEventProjectionError,
    _json_copy,
    _validate_model_seed,
    _validate_provider_replay,
    _validate_tool_identity,
    model_excluded_message_ids,
    project_agent_events,
    project_model_agent_events,
)
from session.tail_repair import _terminal_message_state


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
