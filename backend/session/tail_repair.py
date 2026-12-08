"""Closing an interrupted tail of the Agent event log before model context is served.

A crash, a lost lease or a stopped run can leave a turn open: a tool still
pending or running, a step without its finish, an Assistant without a terminal
state, or a User with no reply. Before a run reads its model context, the
older open turns of other runs are closed conservatively: an unstarted tool
says it was not executed, a running one that its outcome is unknown, and the
turn ends ``aborted``. The current run's own turn is never repaired.

``plan_tail_repair`` decides what to close from the fold alone, with no
database; ``repair_canonical_tail_locked`` reads the Driver, plans, then
writes the plan under the caller's Session lock.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.identifier import ascending
from db.base import get_db_session
from db.models.message import Message
from db.models.part import Part
from db.models.session import Session
from session.event_append import (
    append_agent_event_locked,
    append_message_events_locked,
    append_part_event_locked,
    ensure_model_seed_locked,
    prepare_agent_event_write,
)
from session.event_fold import AgentEventProjectionError, EventFold, RunFence
from session.fold_cache import load_event_fold_locked


@dataclass(frozen=True, slots=True)
class CanonicalTailRepair:
    repaired_tools: int = 0
    closed_steps: int = 0
    closed_messages: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.repaired_tools or self.closed_steps or self.closed_messages)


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


async def repair_canonical_tail(
    session_id: str,
    *,
    user_id: str,
    run_fence: RunFence | None = None,
) -> CanonicalTailRepair:
    """Close older open turns, in a write transaction of its own, before a step reads.

    A run calls this at each step start, then reads its context with
    ``load_canonical_model_surface``, which never repairs. Seeds a legacy
    Session first, as every canonical write does.
    """
    async with get_db_session() as db:
        session_row = await prepare_agent_event_write(
            db, session_id=session_id, user_id=user_id, run_fence=run_fence,
        )
        await ensure_model_seed_locked(db, session_row)
        return await repair_canonical_tail_locked(db, session_row, run_fence=run_fence)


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


#: A logical turn's identity: ``(run_id, generation, turn_id)``.
TurnIdentity = tuple[str, int, str]


@dataclass(frozen=True, slots=True)
class TurnRepair:
    """How one open logical turn is closed.

    ``run`` is the run identity its closing events carry (the interrupted
    run's, not the repairing transaction's); ``None`` writes them unfenced (an
    imported Assistant-only tail has no run to recover). ``legacy`` marks a
    turn without any run identity: repair first appends a recovered
    ``turn.started`` for ``turn_id`` under a run id derived from the Session
    and the turn, and gives its parentless Assistants ``last_user`` as parent.
    Every open part of ``assistant_ids`` is closed, and the newest of them is
    finished ``aborted`` when it is in ``unfinished``. ``reply`` adds an ``aborted``
    Assistant answering ``last_user``, hidden from the model when that User is
    (``reply_excluded``).
    """

    last_user: Mapping[str, Any]
    assistant_ids: tuple[str, ...]
    unfinished: frozenset[str]
    run: tuple[str, int] | None
    turn_id: str
    legacy: bool
    reply: bool
    reply_excluded: bool


@dataclass(frozen=True, slots=True)
class TailRepairPlan:
    """What tail repair writes for one fold: ``anchor`` first, then each turn in Surface order.

    ``anchor`` is ``(trigger message id, turn id)``: the current run is running
    but its trigger has no ``turn.started`` of this run yet.
    """

    anchor: tuple[str, str] | None = None
    turns: tuple[TurnRepair, ...] = ()


def plan_tail_repair(
    fold: EventFold,
    *,
    current_run: tuple[str, int] | None = None,
    current_trigger_message_id: str | None = None,
    target_user_message_id: str | None = None,
    allow_unanchored_assistant: bool = False,
) -> TailRepairPlan:
    """Decide, from the fold alone, which open turns repair closes and how.

    ``current_run`` is the run repairing (its own turn is never repaired);
    ``current_trigger_message_id`` is that run's bound trigger while its Driver
    is running or finalizing. ``target_user_message_id`` limits repair to the
    turn of that User. Raises ``AgentEventProjectionError`` for a tail that
    cannot be grouped into turns without guessing.
    """
    # The fold's shared states are only read here.
    messages = fold.public_messages()
    if not messages:
        return TailRepairPlan()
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

    # A recovered legacy User already exists in surface.seed; it has no
    # message.created event. Its turn.started is the durable anchor for
    # repaired assistant updates on subsequent reads (including pruning).
    canonical_turn_by_run, message_turn, started_by_message = fold.turn_index()

    anchor: tuple[str, str] | None = None
    if current_trigger_message_id is not None and current_run is not None and not allow_unanchored_assistant:
        existing = message_turn.get(current_trigger_message_id)
        if messages_by_id.get(current_trigger_message_id, {}).get("role") != "user":
            raise AgentEventProjectionError("Driver trigger has no User Message")
        logical = (
            str(current_run[0]),
            int(current_run[1]),
            existing[2] if existing is not None else current_trigger_message_id,
        )
        if current_run not in canonical_turn_by_run:
            anchor = (current_trigger_message_id, logical[2])
        canonical_turn_by_run.setdefault(current_run, logical[2])
        message_turn[current_trigger_message_id] = logical
        started_by_message.setdefault(current_trigger_message_id, logical)

    # One logical turn may span several run leases (a durable question yields
    # its lease and resumes after the answer). The user anchor and all its
    # assistant steps stay in the same repair group across those runs.
    identities_by_turn = {}
    for identity in message_turn.values():
        identities_by_turn.setdefault(identity[2], identity)
    if current_trigger_message_id is not None and current_run is not None and not allow_unanchored_assistant:
        trigger = message_turn.get(current_trigger_message_id)
        if trigger is not None:
            identities_by_turn[trigger[2]] = (*current_run, trigger[2])
    for message_id, identity in tuple(message_turn.items()):
        message_turn[message_id] = identities_by_turn[identity[2]]

    # A recovery reply is appended at recovery time, possibly after a newer
    # User. Logical membership is durable; adjacency in the public timeline
    # is not. Keep public/model ordering intact and group only for repair.
    logical_members: dict[TurnIdentity, list[dict[str, Any]]] = {}
    for item in messages:
        identity = message_turn.get(str(item.get("id") or ""))
        if identity is not None:
            logical_members.setdefault(identity, []).append(item)
    visited: set[TurnIdentity] = set()

    groups: list[tuple[list[dict[str, Any]], list[dict[str, Any]], TurnIdentity | None]] = []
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

        users = []
        while (index < len(messages)
               and str(messages[index].get("role")) == "user"
               and str(messages[index].get("id") or "") not in message_turn):
            users.append(messages[index])
            index += 1
        assistants = []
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
            anchor_id = str(assistants[-1].get("parent_id") or "")
            groups.append(([{
                "id": anchor_id or f"legacy-anchor:{assistants[-1]['id']}",
                "role": "user",
                "agent": assistants[-1].get("agent"),
                "model": assistants[-1].get("model"),
                "client_message_id": None,
                "_unanchored": True,
            }], assistants, None))

    turns: list[TurnRepair] = []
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
        if logical is not None and (logical[0], logical[1]) == current_run:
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

        legacy = logical is None and not last_user.get("_unanchored")
        turn_id = logical[2] if logical is not None else str(last_user["id"])
        if logical is not None:
            run: tuple[str, int] | None = (logical[0], logical[1])
        elif legacy:
            run = ("legacy-tail-" + hashlib.sha256(
                f"{fold.session_id}:{turn_id}".encode("utf-8")
            ).hexdigest()[:40], 1)
        else:
            # There is no original User/run identity to recover for an
            # imported Assistant-only tail. Repair its read model and append
            # mutation evidence, but do not fabricate a balanced Agent turn
            # around a User Message that never existed.
            run = None
        turns.append(TurnRepair(
            last_user=last_user,
            assistant_ids=tuple(str(item["id"]) for item in assistants),
            unfinished=frozenset(
                str(item["id"]) for item in assistants if not _terminal_message_state(item)
            ),
            run=run,
            turn_id=turn_id,
            legacy=legacy,
            reply=not latest_user_parented,
            reply_excluded=str(last_user["id"]) in excluded_message_ids,
        ))
    return TailRepairPlan(anchor=anchor, turns=tuple(turns))


async def _repair_projected_tail_locked(
    db: AsyncSession,
    session_row: Session,
    *,
    fold: EventFold,
    run_fence: RunFence | None,
    target_user_message_id: str | None = None,
    allow_unanchored_assistant: bool = False,
) -> CanonicalTailRepair:
    """Carry out ``plan_tail_repair`` for the prefix read under this Session lock."""
    if not fold.messages:
        return CanonicalTailRepair()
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

    plan = plan_tail_repair(
        fold,
        current_run=current_identity,
        current_trigger_message_id=current_trigger_message_id,
        target_user_message_id=target_user_message_id,
        allow_unanchored_assistant=allow_unanchored_assistant,
    )
    if plan.anchor is not None:
        trigger_id, turn_id = plan.anchor
        await append_agent_event_locked(
            db,
            session_row,
            kind="turn.started",
            payload={"message_id": trigger_id},
            run_fence=run_fence,
            turn_id=turn_id,
            message_id=trigger_id,
        )

    now = datetime.now(timezone.utc)
    repaired_tools = 0
    closed_steps = 0
    closed_messages = 0

    async def synthesize_aborted_reply(
        turn: TurnRepair,
        logical_fence: RunFence | None,
    ) -> None:
        nonlocal closed_messages
        last_user = turn.last_user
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
        if turn.reply_excluded:
            # Closing an audit-only failed input must not introduce an orphan
            # Assistant into the model view after its old error was removed.
            await append_agent_event_locked(db, session_row, kind="surface.model_exclusion",
                payload={"message_ids": [terminal.id], "reason": "recovery_of_excluded_input"},
                run_fence=logical_fence, message_id=terminal.id,
                idempotency_key=f"recovery-exclusion:{terminal.id}")
        closed_messages += 1

    for turn in plan.turns:
        logical_fence = (session_row.id, *turn.run) if turn.run is not None else None
        if turn.legacy:
            await append_agent_event_locked(
                db,
                session_row,
                kind="turn.started",
                payload={"message_id": str(turn.last_user["id"]), "recovered": True},
                run_fence=logical_fence,
                turn_id=turn.turn_id,
                message_id=str(turn.last_user["id"]),
                idempotency_key=f"tail-repair-start:{turn.turn_id}",
            )

        rows = list((await db.execute(select(Message).where(
            Message.id.in_(turn.assistant_ids),
            Message.session_id == session_row.id,
            Message.user_id == session_row.user_id,
        ).order_by(Message.created_at, Message.id))).scalars().all()) if turn.assistant_ids else []
        if len(rows) != len(turn.assistant_ids):
            raise AgentEventProjectionError("open-tail SQL Message read model drifted")

        for row in rows:
            part_rows = list((await db.execute(select(Part).where(
                Part.message_id == row.id,
                Part.session_id == session_row.id,
                Part.user_id == session_row.user_id,
            ).order_by(Part.created_at, Part.id))).scalars().all())
            touched = False
            if turn.legacy and not row.parent_id:
                # The legacy grouping already established this parent.
                # Persist it when assigning a durable logical turn so the next
                # read can validate the same relationship without guessing.
                row.parent_id = str(turn.last_user["id"])
                touched = True
            row_tools, row_steps = await close_open_parts_locked(
                db, session_row, row, part_rows, run_fence=logical_fence, now=now,
            )
            repaired_tools += row_tools
            closed_steps += row_steps
            touched = touched or bool(row_tools or row_steps)
            if row is rows[-1] and str(row.id) in turn.unfinished:
                row.finish = "aborted"
                touched = True
                closed_messages += 1
            if touched:
                await append_message_events_locked(
                    db, session_row, row, operation="updated", run_fence=logical_fence,
                )
        if turn.reply:
            await synthesize_aborted_reply(turn, logical_fence)
    return CanonicalTailRepair(
        repaired_tools=repaired_tools,
        closed_steps=closed_steps,
        closed_messages=closed_messages,
    )
