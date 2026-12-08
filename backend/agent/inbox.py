"""Durable main-Agent input queue and exact driver wake protocol.

The public transcript is materialized only after a driver generation has been
reserved.  Acceptance, however, commits first, so an API worker can disappear
at every boundary without losing input or creating an unfenced Message.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace
from typing import Any, Callable, Collection, Literal, Sequence
import uuid
import weakref

from sqlalchemy import JSON, func, or_, select, type_coerce

from agent.extensions.inbox import (
    BindInput, ClaimBoundary, NewInput, SubmissionChanged, TurnResult, apply_inbox_locked, bind_voice_locked,
)
from core.identifier import ascending
from core.log import create_logger
from db.base import get_db_session
from db.models.agent_driver import AgentDriverState
from db.models.agent_inbox import AgentInboxItem
from db.models.file_asset import FileAsset
from db.models.message import Message as MessageRow
from agent.input_origin import InputOrigin, NON_HUMAN_ORIGINS, checked_origin


log = create_logger("agent.inbox")

Delivery = Literal["followup", "steer", "inject"]
Target = Literal["next-turn", "next-step"]
InboxState = Literal["accepted", "claimed", "canceled", "settled"]

MAX_PROMPT_CHARS = 65_536
MAX_ATTACHMENTS = 32
MAX_OUTPUT_FORMAT_BYTES = 256 * 1024
MAX_STEP_BATCH = 32
CLAIM_SECONDS = 5 * 60
WAIT_POLL_SECONDS = 0.25
MAX_DURABLE_DELIVERY_ATTEMPTS = 3

DELIVERY_TERMINAL_ERROR = {
    "name": "AttachmentDeliveryError",
    "code": "ATTACHMENT_DELIVERY_FAILED",
    "message": (
        "A required attachment could not be delivered. "
        "This request was not sent to the model."
    ),
}
#: A claimed input whose generation start_run refused: a pending card owned the turn.
WAITING_INPUT_ERROR = {
    "name": "TaskWaitingInput",
    "code": "TASK_WAITING_INPUT",
    "message": (
        "This input was not run: the conversation was waiting for the user to handle a card "
        "(for example a cloud desktop verification). It was not sent to the model."
    ),
}
#: Settled outcomes of claimed input that never reached the model.
NEVER_RAN_OUTCOMES = ("delivery_error", "not_run")


class InboxError(RuntimeError):
    """Base error for durable inbox invariants."""


class InboxIdempotencyConflict(InboxError):
    """A stable client id was reused for different input."""


class InboxAttachmentError(InboxError):
    """One or more accepted attachment identities cannot be materialized."""

    def __init__(self, item_ids: Sequence[str], message: str):
        super().__init__(message)
        self.item_ids = tuple(item_ids)


class InboxAttachmentDeliveryPending(InboxError):
    """A claimed attachment failed transiently and remains recoverable."""

    def __init__(self, item_ids: Sequence[str]):
        super().__init__("claimed attachment delivery remains pending")
        self.item_ids = tuple(item_ids)


@dataclass(frozen=True, slots=True)
class InboxReceipt:
    id: str
    user_id: str
    project_id: str
    session_id: str
    client_id: str | None
    delivery: Delivery
    target: Target
    state: InboxState
    message_id: str | None
    result_message_id: str | None
    run_id: str | None
    generation: int | None
    turn_id: str | None
    step_id: str | None
    outcome: str | None
    error: dict | None
    delivery_attempts: int
    delivery_last_error: dict | None
    created: bool = False
    origin: InputOrigin = "unknown"
    origin_ref: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ClaimedBatch:
    receipts: tuple[InboxReceipt, ...]
    attachment_ids: tuple[str, ...]
    messages: tuple[Any, ...]

    @property
    def empty(self) -> bool:
        return not self.receipts


@dataclass(frozen=True, slots=True)
class AttachmentDeliveryResult:
    runnable_item_ids: tuple[str, ...]
    terminal_item_ids: tuple[str, ...]
    result_message_id: str | None = None
    direct_trigger: bool = False

    @property
    def should_run_provider(self) -> bool:
        return self.direct_trigger or bool(self.runnable_item_ids)


@dataclass(slots=True)
class _ItemWaiters:
    event: asyncio.Event = field(default_factory=asyncio.Event)
    count: int = 0


_item_events: dict[str, _ItemWaiters] = {}
_wake_tasks: dict[tuple[str, str], asyncio.Task] = {}
_wake_locks: weakref.WeakValueDictionary[tuple[str, str], asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _wake_lock(key: tuple[str, str]) -> asyncio.Lock:
    lock = _wake_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _wake_locks[key] = lock
    return lock


def _notify(item_ids: Sequence[str]) -> None:
    for item_id in item_ids:
        waiters = _item_events.get(item_id)
        if waiters is not None:
            waiters.event.set()


def _acquire_item_waiter(item_id: str) -> _ItemWaiters:
    waiters = _item_events.get(item_id)
    if waiters is None:
        waiters = _ItemWaiters()
        _item_events[item_id] = waiters
    waiters.count += 1
    return waiters


def _release_item_waiter(item_id: str, waiters: _ItemWaiters) -> None:
    waiters.count -= 1
    if waiters.count <= 0 and _item_events.get(item_id) is waiters:
        _item_events.pop(item_id, None)


async def _database_utcnow(db) -> datetime:
    expression = (
        func.clock_timestamp()
        if db.get_bind().dialect.name == "postgresql"
        else func.current_timestamp()
    )
    result = await db.execute(select(expression))
    value = result.scalar_one()
    result.close()
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _target(delivery: Delivery) -> Target:
    if delivery == "followup":
        return "next-turn"
    if delivery in {"steer", "inject"}:
        return "next-step"
    raise ValueError("unsupported inbox delivery")


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def _request_digest(
    *,
    delivery: Delivery,
    prompt: str,
    attachments: Sequence[str],
    agent: str | None,
    model: str | None,
    video_model: str | None,
    video_resolution: str | None = None,
    variant: str | None,
    output_format: dict | None,
    origin: InputOrigin = "unknown",
    origin_ref: dict | None = None,
) -> str:
    # Language and timezone describe the device at first acceptance. A retry
    # after switching settings must return the original receipt.
    from core.device_locale import ORIGIN_KEY
    origin_ref = {key: value for key, value in (origin_ref or {}).items() if key != ORIGIN_KEY}
    return hashlib.sha256(
        _canonical_json(
            {
                "delivery": delivery,
                "prompt": prompt,
                "attachments": list(attachments),
                "agent": agent,
                "model": model,
                "video_model": video_model,
                "video_resolution": video_resolution,
                "variant": variant,
                "output_format": output_format,
                **({"origin": origin, "origin_ref": origin_ref or {}}
                   if origin != "unknown" or origin_ref else {}),
            }
        )
    ).hexdigest()


#: Client ids the platform itself writes. A user message carrying one is a
#: system continuation (materialised as synthetic text), never a person's
#: prompt, so external callers may not use these prefixes.
SYSTEM_CLIENT_PREFIXES = ("sjr:", "tabort:", "vjob:")


def is_system_client_id(client_id: str | None) -> bool:
    return bool(client_id) and client_id.startswith(SYSTEM_CLIENT_PREFIXES)


def _validate_input(
    *,
    prompt: str,
    attachments: Sequence[str],
    client_id: str | None,
    output_format: dict | None,
    system: bool = False,
) -> tuple[str, ...]:
    if not isinstance(prompt, str) or not prompt or len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError(f"prompt must be 1..{MAX_PROMPT_CHARS} characters")
    if client_id is not None:
        if (
            not client_id
            or len(client_id) > 64
            or (is_system_client_id(client_id) and not system)
        ):
            raise ValueError("invalid or reserved inbox client id")
    if len(attachments) > MAX_ATTACHMENTS:
        raise ValueError(f"at most {MAX_ATTACHMENTS} attachments are allowed")
    normalized: list[str] = []
    for asset_id in attachments:
        if not isinstance(asset_id, str) or not asset_id or len(asset_id) > 64:
            raise ValueError("attachment ids must be 1..64 character strings")
        if asset_id in normalized:
            raise ValueError("attachment ids must be unique")
        normalized.append(asset_id)
    if output_format is not None:
        if not isinstance(output_format, dict):
            raise ValueError("output format must be an object")
        if len(_canonical_json(output_format)) > MAX_OUTPUT_FORMAT_BYTES:
            raise ValueError("output format is too large")
    return tuple(normalized)


def _receipt(row: AgentInboxItem, *, created: bool = False) -> InboxReceipt:
    return InboxReceipt(
        id=row.id,
        user_id=row.user_id,
        project_id=row.project_id,
        session_id=row.session_id,
        client_id=row.client_id,
        delivery=row.delivery,  # type: ignore[arg-type]
        target=row.target,  # type: ignore[arg-type]
        state=row.state,  # type: ignore[arg-type]
        message_id=row.message_id,
        result_message_id=row.result_message_id,
        run_id=row.run_id,
        generation=row.generation,
        turn_id=row.turn_id,
        step_id=row.step_id,
        outcome=row.outcome,
        error=dict(row.error) if isinstance(row.error, dict) else None,
        delivery_attempts=int(row.delivery_attempts or 0),
        delivery_last_error=(
            dict(row.delivery_last_error)
            if isinstance(row.delivery_last_error, dict)
            else None
        ),
        created=created,
        origin=row.origin or "unknown",
        origin_ref=dict(row.origin_ref or {}),
    )


async def _owned_attachments_locked(
    db,
    *,
    user_id: str,
    attachment_ids: Sequence[str],
    workspace_id: str | None = None,
) -> dict[str, FileAsset]:
    if not attachment_ids:
        return {}
    from assets.service import owned_ready_query
    rows = list(
        (
            await db.execute(
                owned_ready_query(user_id, workspace_id).where(FileAsset.id.in_(attachment_ids))
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    return {row.id: row for row in rows}


async def _validate_owned_attachments_locked(
    db,
    *,
    user_id: str,
    attachment_ids: Sequence[str],
    workspace_id: str | None = None,
) -> dict[str, FileAsset]:
    by_id = await _owned_attachments_locked(
        db,
        user_id=user_id,
        attachment_ids=attachment_ids,
        workspace_id=workspace_id,
    )
    missing = [asset_id for asset_id in attachment_ids if asset_id not in by_id]
    if missing:
        raise InboxAttachmentError((), "attachment is missing, deleted, or not ready")
    return by_id


async def accept_inbox_item(
    *,
    session_id: str,
    user_id: str,
    delivery: Delivery,
    prompt: str,
    attachments: Sequence[str] = (),
    client_id: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    video_model: str | None = None,
    video_resolution: str | None = None,
    variant: str | None = None,
    output_format: dict | None = None,
    origin: InputOrigin = "unknown",
    origin_ref: dict | None = None,
    system: bool = False,
    voice_asset_id: str | None = None,
) -> InboxReceipt:
    """Persist one idempotent input before attempting to own its Session.

    ``system`` marks a platform-written continuation (a reserved client id
    prefix); it is materialised as a synthetic user message and, unless the
    caller named a more specific origin, recorded as ``system_recovery``.
    """
    from session.agent_event_log import prepare_agent_event_write

    async with get_db_session() as db:
        owner = await prepare_agent_event_write(
            db, session_id=session_id, user_id=user_id, run_fence=None,
        )
        result = await accept_inbox_item_locked(
            db, owner,
            delivery=delivery, prompt=prompt, attachments=attachments, client_id=client_id,
            agent=agent, model=model, video_model=video_model,
            video_resolution=video_resolution, variant=variant, output_format=output_format,
            origin=origin, origin_ref=origin_ref, system=system, voice_asset_id=voice_asset_id,
        )
    return result


async def accept_inbox_item_locked(
    db,
    owner,
    *,
    delivery: Delivery,
    prompt: str,
    attachments: Sequence[str] = (),
    client_id: str | None = None,
    agent: str | None = None,
    model: str | None = None,
    video_model: str | None = None,
    video_resolution: str | None = None,
    variant: str | None = None,
    output_format: dict | None = None,
    origin: InputOrigin = "unknown",
    origin_ref: dict | None = None,
    system: bool = False,
    voice_asset_id: str | None = None,
) -> InboxReceipt:
    """Accept input inside a caller-owned Session transaction and row lock.

    Used by question continuations so their answer and attached input commit
    together. The caller schedules the run only after that transaction commits.
    """
    from session.agent_event_log import append_agent_event_locked, ensure_surface_seed_locked

    session_id, user_id = owner.id, owner.user_id
    if system and origin == "unknown":
        origin = "system_recovery"
    origin_ref = checked_origin(origin, origin_ref, user_id=user_id)
    if origin == "task_result" and delivery != "followup":
        raise ValueError("task reports must be queued as followup input")
    from agent.extensions import agent_session_kind, session_kind
    policy = session_kind(owner)
    if policy.bound_agent is not None and agent not in {None, policy.bound_agent}:
        raise ValueError(policy.refusal("agent"))
    bound = agent_session_kind(agent)
    if bound is not None and bound.kind != owner.kind:
        raise ValueError(bound.refusal("reserved"))
    target = _target(delivery)
    normalized_attachments = _validate_input(
        prompt=prompt,
        attachments=attachments,
        client_id=client_id,
        output_format=output_format,
        system=system,
    )
    if voice_asset_id:
        if origin != "human" or not client_id or attachments:
            raise ValueError("Voice requires a human client identity and no attachments")
        voice_ref = await bind_voice_locked(db, owner, voice_asset_id, prompt)
        origin_ref = {**origin_ref, "voice_message": voice_ref}
    digest = _request_digest(
        delivery=delivery,
        prompt=prompt,
        attachments=normalized_attachments,
        agent=agent,
        model=model,
        video_model=video_model,
        video_resolution=video_resolution,
        variant=variant,
        output_format=output_format,
        origin=origin, origin_ref=origin_ref,
    )
    existing = None
    if client_id is not None:
        existing = (
            await db.execute(
                select(AgentInboxItem)
                .where(
                    AgentInboxItem.user_id == user_id,
                    AgentInboxItem.session_id == session_id,
                    AgentInboxItem.client_id == client_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
    if existing is not None:
        session_prompt = origin == "human" and (origin_ref or {}).get("entrypoint") == "session_prompt"
        # Ordinary clients can retry a receipt created before chat selection
        # was fixed. Check the same request with the receipt's frozen choices.
        fixed_chat_retry = (
            session_prompt
            and existing.request_digest == _request_digest(
                delivery=delivery, prompt=prompt, attachments=normalized_attachments,
                agent=agent, model=existing.model, video_model=video_model,
                video_resolution=video_resolution, variant=existing.variant, output_format=output_format,
                origin=origin, origin_ref=origin_ref,
            )
        )
        legacy_human_retry = (
            # Linking may add routing metadata; the unchanged digest still
            # proves the original input lacked authenticated origin data.
            origin == "human" and existing.origin == "unknown" and not origin_ref.get("selected_skills")
            and existing.request_digest == _request_digest(
                delivery=delivery, prompt=prompt, attachments=normalized_attachments,
                agent=agent, model=existing.model if session_prompt else model, video_model=video_model,
                video_resolution=video_resolution, variant=existing.variant if session_prompt else variant,
                output_format=output_format,
            )
        )
        if existing.request_digest != digest and not (fixed_chat_retry or legacy_human_retry):
            raise InboxIdempotencyConflict(
                "inbox client id is already bound to different input"
            )
        result = _receipt(existing)
    else:
        await apply_inbox_locked(db, NewInput(owner, origin, origin_ref))
        await _validate_owned_attachments_locked(
            db,
            user_id=user_id,
            attachment_ids=normalized_attachments,
            workspace_id=owner.workspace_id,
        )
        if origin == "human" and origin_ref.get("prompt_delivery") == "replace":
            from agent.driver import mark_run_abort_locked
            previous_run = await mark_run_abort_locked(db, session_id, user_id, include_expired=True)
            if previous_run is not None:
                origin_ref = {**origin_ref, "replaces_run_id": previous_run.run_id,
                              "replaces_generation": previous_run.generation}
        now = await _database_utcnow(db)
        # Server-only proposal binding is not part of the client's request
        # digest: a replay must keep the first admitted baseline unchanged.
        binding = BindInput(owner, origin, origin_ref)
        await apply_inbox_locked(db, binding)
        origin_ref = binding.origin_ref
        row = AgentInboxItem(
            id=ascending("inbox"),
            user_id=user_id,
            project_id=owner.project_id,
            session_id=session_id,
            client_id=client_id,
            request_digest=digest,
            delivery=delivery,
            target=target,
            prompt=prompt,
            origin=origin,
            origin_ref=origin_ref,
            attachments=list(normalized_attachments),
            agent=agent,
            model=model,
            video_model=video_model,
            video_resolution=video_resolution,
            variant=variant,
            output_format=output_format,
            state="accepted",
            message_id=None,
            result_message_id=None,
            run_id=None,
            generation=None,
            turn_id=None,
            step_id=None,
            claim_token=None,
            claim_owner=None,
            claim_expires_at=None,
            outcome=None,
            error=None,
            delivery_attempts=0,
            delivery_last_error=None,
            accepted_at=now,
            claimed_at=None,
            canceled_at=None,
            settled_at=None,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        await db.flush()
        await ensure_surface_seed_locked(db, owner)
        await append_agent_event_locked(
            db,
            owner,
            kind="inbox.accepted",
            payload={
                "item_id": row.id,
                "state": "accepted",
                "delivery": delivery,
                "target": target,
                "client_id": client_id,
                "request_digest": digest,
                "attachment_count": len(normalized_attachments),
                "origin": origin,
                "origin_ref": origin_ref,
            },
            idempotency_key=f"inbox:{row.id}:accepted",
        )
        result = _receipt(row, created=True)
        from question.runtime import _after_commit
        _after_commit(db, lambda: _notify((result.id,)))
    return result


async def get_inbox_item(
    item_id: str,
    *,
    user_id: str,
    session_id: str | None = None,
) -> InboxReceipt | None:
    async with get_db_session() as db:
        clauses = [AgentInboxItem.id == item_id, AgentInboxItem.user_id == user_id]
        if session_id is not None:
            clauses.append(AgentInboxItem.session_id == session_id)
        row = (
            await db.execute(select(AgentInboxItem).where(*clauses))
        ).scalar_one_or_none()
        return _receipt(row) if row is not None else None


_ATTACHMENT_LIST = "\n\n[attachments]\n"


def _typed_input(row: AgentInboxItem) -> dict:
    """What the person typed into one input, for their composer.

    Clients repeat in the text what they also send as fields: a leading
    ``@skill:name`` per selected Skill (both clients) and an ``[attachments]``
    list of sandbox paths (Web). Both are removed so a resend does not repeat them.
    """
    reference = row.origin_ref or {}
    skills = [name for name in reference.get("selected_skills") or [] if isinstance(name, str)]
    text = (row.prompt or "").split(_ATTACHMENT_LIST, 1)[0]
    prefix = " ".join(f"@skill:{name}" for name in skills)
    if prefix and text.startswith(prefix):
        text = text[len(prefix):].lstrip()
    return {"id": row.id, "client_message_id": reference.get("client_message_id") or row.client_id,
            "text": text, "selected_skills": skills, "attachments": list(row.attachments or [])}


async def stop_unclaimed_inputs(
    session_id: str, user_id: str, *, typed_entrypoints: Collection[str],
) -> tuple[tuple[str, ...], list[dict]]:
    """Cancel all unclaimed input for Stop and hand back what the person typed, in send order.

    One transaction, so no input is canceled without its words coming back.
    Only input from ``typed_entrypoints`` comes back; platform input and text a
    product wrote for the person (a Light production request) are only canceled.
    """
    from session.agent_event_log import prepare_agent_event_write

    async with get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id=session_id, user_id=user_id, run_fence=None)
        canceled = await _cancel_accepted_locked(db, owner, reason="user_stop")
        # The rows are already in this session's identity map; get() reads no SQL.
        rows = [await db.get(AgentInboxItem, item_id) for item_id in canceled]
        typed = [_typed_input(row) for row in rows if row.origin not in NON_HUMAN_ORIGINS
                 and (row.origin_ref or {}).get("entrypoint") in typed_entrypoints]
    return canceled, typed


async def wait_for_inbox_terminal(
    item_id: str,
    *,
    user_id: str,
    timeout: float | None = None,
) -> InboxReceipt:
    """Wait for this exact item, polling so another worker can settle it."""
    loop = asyncio.get_running_loop()
    deadline = None if timeout is None else loop.time() + timeout
    waiters = _acquire_item_waiter(item_id)
    try:
        while True:
            # A settlement racing this SQL read must remain visible to the
            # subsequent wait, even if the read returns its older snapshot.
            waiters.event.clear()
            receipt = await get_inbox_item(item_id, user_id=user_id)
            if receipt is None:
                raise LookupError("inbox item not found")
            if receipt.state in {"canceled", "settled"}:
                return receipt
            remaining = None if deadline is None else deadline - loop.time()
            if remaining is not None and remaining <= 0:
                raise TimeoutError("inbox item did not settle before the deadline")
            wait_for = (
                WAIT_POLL_SECONDS
                if remaining is None
                else min(WAIT_POLL_SECONDS, remaining)
            )
            try:
                await asyncio.wait_for(waiters.event.wait(), timeout=wait_for)
            except asyncio.TimeoutError:
                pass
    finally:
        _release_item_waiter(item_id, waiters)


def human_input():
    """Input a person typed (or legacy input of unknown origin): it supersedes a waiting card."""
    return or_(AgentInboxItem.origin.is_(None),
               AgentInboxItem.origin.not_in(tuple(sorted(NON_HUMAN_ORIGINS))))


def _replacement_prompt():
    return type_coerce(AgentInboxItem.origin_ref, JSON)["prompt_delivery"].as_string() == "replace"


def _turn_order():
    # A new ordinary chat interrupts the running generation. Its turn precedes
    # opted-in queued followups, including when another worker owns the wake.
    return (_replacement_prompt().desc().nulls_last(),
            AgentInboxItem.created_at, AgentInboxItem.id)


async def first_superseding_input_locked(db, *, session_id: str, user_id: str) -> AgentInboxItem | None:
    """While a card owns the next turn, only the oldest human followup may be claimed.

    Materializing it invalidates the card (session._insert_user_message_locked),
    so it runs first; queued platform input keeps its FIFO order for afterwards.
    """
    return await db.scalar(select(AgentInboxItem).where(
        AgentInboxItem.session_id == session_id, AgentInboxItem.user_id == user_id,
        AgentInboxItem.state == "accepted", AgentInboxItem.outcome.is_(None), AgentInboxItem.delivery == "followup",
        AgentInboxItem.target == "next-turn", human_input(),
    ).order_by(*_turn_order()).limit(1).with_for_update())


async def _selected_boundary_rows(
    db,
    *,
    session_id: str,
    user_id: str,
    include_next_turn: bool,
) -> list[AgentInboxItem]:
    # A report-only generation never consumes an intervening human steer or
    # another result. The caller holds the Session/Driver boundary lock.
    active_report = await db.scalar(select(AgentInboxItem.id).where(
        AgentInboxItem.session_id == session_id, AgentInboxItem.user_id == user_id,
        AgentInboxItem.origin == "task_result", AgentInboxItem.state == "claimed",
    ).limit(1))
    if active_report:
        return []
    from question.runtime import admission_blocked_locked
    blocked = await admission_blocked_locked(db, session_id)
    # A pending card only allows a person to start a superseding turn.
    if blocked and not include_next_turn:
        return []
    next_step = []
    # Transitional: `outcome IS NULL` here and in the wake queries keeps input
    # parked by v2 builds from 5f3000c5 unclaimed until a Stop cancels it.
    # Removal condition: docs/plans/stop-returns-queued-input.md.
    pending = select(AgentInboxItem).where(
        AgentInboxItem.session_id == session_id, AgentInboxItem.user_id == user_id,
        AgentInboxItem.state == "accepted", AgentInboxItem.outcome.is_(None),
    )
    if not blocked:
        next_step = list(await db.scalars(pending.where(AgentInboxItem.target == "next-step")
            .order_by(AgentInboxItem.created_at, AgentInboxItem.id).limit(MAX_STEP_BATCH).with_for_update()))
    if not include_next_turn:
        return next_step
    turns = pending.where(AgentInboxItem.target == "next-turn")
    if blocked:
        turns = turns.where(human_input())
    queued = list(await db.scalars(turns.order_by(*_turn_order()).limit(MAX_STEP_BATCH).with_for_update()))
    if not queued:
        return next_step
    if (queued[0].origin_ref or {}).get("prompt_delivery") == "replace":
        # Multiple ordinary messages preempt the same generation. The new
        # generation sees each intent and attachment in original send order.
        return next_step + [row for row in queued if (row.origin_ref or {}).get("prompt_delivery") == "replace"]
    if queued[0].origin == "task_result":
        return next_step or queued[:1]
    return next_step + queued[:1]


async def _claim_inbox_boundary_once(
    lease,
    *,
    step: int,
    include_next_turn: bool,
    fault: Callable[[str], None] | None = None,
) -> ClaimedBatch:
    """Claim and materialize one exact boundary under the current run fence."""
    if step < 1:
        raise ValueError("inbox step must be positive")
    run_fence = (lease.session_id, lease.run_id, lease.generation)
    messages: list[Any] = []
    claimed_ids: list[str] = []
    attachment_ids: list[str] = []
    receipts: list[InboxReceipt] = []
    async with get_db_session() as db:
        from agent.driver import WORKER_ID, bind_trigger_message_locked
        from models.message import FilePart, FileRelation
        from project.workspace import asset_sandbox_path
        from session.agent_event_log import (
            append_agent_event_locked,
            prepare_agent_event_write,
        )
        from session.session import _insert_user_message_locked

        owner = await prepare_agent_event_write(
            db,
            session_id=lease.session_id,
            user_id=lease.user_id,
            run_fence=run_fence,
        )
        await apply_inbox_locked(db, ClaimBoundary(owner))
        from agent.extensions import HoldPoint, hold_locked
        # A product's hold (a paused Task) keeps the input accepted (agent.extensions.HoldCheck).
        if await hold_locked(db, owner, HoldPoint.INPUT_CLAIM) is not None:
            return ClaimedBatch((), (), ())
        from agent.extensions import session_kind
        # A kind may order its own turns (the assistant's main queue); None keeps the Inbox order.
        rows = await session_kind(owner).select_turn_locked(db, owner, include_next_turn=include_next_turn)
        if rows is None:
            rows = await _selected_boundary_rows(
                db, session_id=lease.session_id, user_id=lease.user_id,
                include_next_turn=include_next_turn,
            )
        # An already reserved worker can reach its first claim after a new
        # input committed its preemption. Leave that input for the successor.
        if not rows or any((row.origin_ref or {}).get("replaces_run_id") == lease.run_id for row in rows):
            return ClaimedBatch((), (), ())
        if fault is not None:
            fault("selected")

        all_assets: list[str] = []
        for row in rows:
            all_assets.extend(row.attachments or [])
        assets = await _owned_attachments_locked(
            db,
            user_id=lease.user_id,
            attachment_ids=tuple(dict.fromkeys(all_assets)),
            workspace_id=owner.workspace_id,
        )
        invalid_rows = [
            row
            for row in rows
            if any(asset_id not in assets for asset_id in (row.attachments or []))
        ]
        if invalid_rows:
            # The transaction still rolls back as one unit, but only broken
            # queue rows are identified for cancellation. Valid neighbours stay
            # accepted and are claimed on the caller's immediate retry.
            raise InboxAttachmentError(
                [row.id for row in invalid_rows],
                "attachment is missing, deleted, or not ready",
            )

        message_ids = {row.id: ascending("message") for row in rows}
        existing_turn_id = (
            await db.execute(
                select(AgentInboxItem.turn_id)
                .where(
                    AgentInboxItem.session_id == lease.session_id,
                    AgentInboxItem.user_id == lease.user_id,
                    AgentInboxItem.run_id == lease.run_id,
                    AgentInboxItem.generation == lease.generation,
                    AgentInboxItem.state == "claimed",
                    AgentInboxItem.turn_id.is_not(None),
                )
                .order_by(
                    AgentInboxItem.claimed_at,
                    AgentInboxItem.id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        driver_trigger = (
            await db.execute(
                select(AgentDriverState.trigger_message_id).where(
                    AgentDriverState.session_id == lease.session_id,
                    AgentDriverState.user_id == lease.user_id,
                    AgentDriverState.run_id == lease.run_id,
                    AgentDriverState.generation == lease.generation,
                )
            )
        ).scalar_one_or_none()
        # Turn identity is stable across every next-step boundary. A direct
        # regenerate/command uses its existing trigger; an Inbox-started turn
        # uses the first materialized boundary tail.
        turn_id = existing_turn_id or driver_trigger or message_ids[rows[-1].id]
        step_id = f"{lease.run_id}:{lease.generation}:{step}"
        batch_ref = {"input_batch_id": message_ids[rows[-1].id]} if len(rows) > 1 else {}
        now = await _database_utcnow(db)
        # SQLite's statement clock is second-resolution. A next-step claim in
        # that same second must still sort after the Assistant that requested
        # it; otherwise both SQL and event public Surfaces become U,U,U,U,A,A
        # instead of the canonical U,U,U,A,U,A sequence.
        latest_created = (
            await db.execute(
                select(func.max(MessageRow.created_at)).where(
                    MessageRow.session_id == lease.session_id,
                    MessageRow.user_id == lease.user_id,
                )
            )
        ).scalar_one_or_none()
        if latest_created is not None:
            if latest_created.tzinfo is None:
                latest_created = latest_created.replace(tzinfo=timezone.utc)
            if latest_created >= now:
                now = latest_created + timedelta(microseconds=1)
        for ordinal, row in enumerate(rows):
            message_id = message_ids[row.id]
            parts = []
            for asset_id in row.attachments or []:
                asset = assets[asset_id]
                if not asset.session_id:
                    asset.session_id = lease.session_id
                if not asset.project_id:
                    asset.project_id = owner.project_id
                parts.append(
                    FilePart(
                        id=ascending("part"),
                        path=asset_sandbox_path(
                            lease.user_id,
                            owner.project_id,
                            asset.name,
                            asset_id=asset.id,
                        ),
                        mime_type=asset.mime,
                        asset_id=asset.id,
                        oss_key=asset.oss_key,
                        size=asset.size,
                        relation=FileRelation(
                            group_id=f"message:{message_id}:attachments",
                            role="input",
                            kind="user_attachment",
                            label=asset.name,
                        ),
                        session_id=lease.session_id,
                        message_id=message_id,
                    )
                )
                if asset_id not in attachment_ids:
                    attachment_ids.append(asset_id)

            message = await _insert_user_message_locked(
                db,
                session_id=lease.session_id,
                text=row.prompt,
                agent=row.agent or owner.agent or "build",
                model=row.model or owner.model,
                synthetic=row.origin in NON_HUMAN_ORIGINS or is_system_client_id(row.client_id),
                origin=row.origin or "unknown",
                origin_ref={**(row.origin_ref or {}), "inbox_id": row.id, **batch_ref},
                variant=row.variant,
                # Inbox deduplication uses a canonical domain hash. Human UI
                # echoes retain their original client identity so a streamed
                # Message arriving before its HTTP receipt still reconciles.
                client_message_id=((row.origin_ref or {}).get("client_message_id") or row.client_id)
                                  if row.origin == "human" else row.client_id,
                output_format=row.output_format,
                user_id=lease.user_id,
                run_fence=run_fence,
                logical_turn_id=turn_id,
                bind_trigger=False,
                message_id=message_id,
                additional_parts=tuple(parts),
                session_row=owner,
                now=now + timedelta(microseconds=ordinal),
            )
            claim_token = uuid.uuid4().hex
            row.state = "claimed"
            row.message_id = message_id
            row.run_id = lease.run_id
            row.generation = lease.generation
            row.turn_id = turn_id
            row.step_id = step_id
            row.claim_token = claim_token
            row.claim_owner = WORKER_ID
            row.claim_expires_at = now + timedelta(seconds=CLAIM_SECONDS)
            row.claimed_at = now
            row.updated_at = now
            await apply_inbox_locked(db, SubmissionChanged(owner, row, "applied", now))
            await append_agent_event_locked(
                db,
                owner,
                kind="inbox.claimed",
                payload={
                    "item_id": row.id,
                    "state": "claimed",
                    "delivery": row.delivery,
                    "target": row.target,
                    "message_id": message_id,
                    "claim_token": claim_token,
                    "origin": row.origin or "unknown",
                    "origin_ref": row.origin_ref or {},
                },
                run_fence=run_fence,
                turn_id=turn_id,
                step_id=step_id,
                message_id=message_id,
                idempotency_key=(
                    f"inbox:{row.id}:claimed:{lease.run_id}:{lease.generation}:{step_id}"
                ),
            )
            messages.append(message)
            claimed_ids.append(row.id)
        await session_kind(owner).claimed_locked(db, owner, rows, run_fence=run_fence, turn_id=turn_id)
        if fault is not None:
            fault("materialized")

        # The final Message is the context tail and therefore the exact replay
        # anchor for this boundary. Binding shares the transaction with every
        # Message/Part and claimed lifecycle event above.
        await bind_trigger_message_locked(
            db,
            session_id=lease.session_id,
            user_id=lease.user_id,
            run_id=lease.run_id,
            generation=lease.generation,
            message_id=turn_id,
        )
        final_row = rows[-1]
        if final_row.video_model is not None:
            owner.video_model = final_row.video_model.strip() or None
        if final_row.video_resolution is not None:
            owner.video_resolution = final_row.video_resolution.strip() or None
        if final_row.video_model is not None or final_row.video_resolution is not None:
            from core.config import get_config
            from core.model_tiers import resolve_video_model_for_quality

            owner.video_model = resolve_video_model_for_quality(get_config(), owner.video_model, owner.video_resolution)
        owner.updated_at = now
        await db.flush()
        if fault is not None:
            fault("bound")
        receipts = [_receipt(row) for row in rows]

    from session.session import _publish_user_message

    for message in messages:
        _publish_user_message(message, user_id=lease.user_id, run_fence=run_fence)
    _notify(claimed_ids)
    return ClaimedBatch(tuple(receipts), tuple(attachment_ids), tuple(messages))


async def claim_inbox_boundary(
    lease,
    *,
    step: int,
    include_next_turn: bool,
    fault: Callable[[str], None] | None = None,
) -> ClaimedBatch:
    """Claim a boundary while isolating invalid durable attachments per item.

    An asset can be deleted after acceptance but before a step boundary.  The
    one transaction that selected it is rolled back, then only the affected
    queue rows are canceled and selection is retried under the same exact
    Driver lease.  This keeps valid FIFO neighbours flowing both at the first
    turn and at later steer/inject boundaries. Delivering the claimed files is
    the caller's next step (``deliver_step_inputs`` inside a run).
    """
    while True:
        try:
            return await _claim_inbox_boundary_once(
                lease,
                step=step,
                include_next_turn=include_next_turn,
                fault=fault,
            )
        except InboxAttachmentError as exc:
            if not exc.item_ids:
                raise
            await cancel_inbox_items(
                session_id=lease.session_id,
                user_id=lease.user_id,
                item_ids=exc.item_ids,
                reason=str(exc),
                error_code="ASSISTANT_ASSET_UNAVAILABLE",
            )


async def run_has_claimed_turn(lease, *, db=None) -> bool:
    """Whether this logical driver already started its one logical turn.

    A wake can begin with only ``next-step`` input (for example an idle
    ``steer``).  That still closes the generation's turn boundary: a followup
    accepted after the claim is busy input for the *next* generation, not a
    late addition to this one. ``db``: read in the caller's transaction
    instead of a new one.
    """
    if db is None:
        async with get_db_session() as own:
            return await run_has_claimed_turn(lease, db=own)
    if (
        await db.execute(
            select(AgentInboxItem.id)
            .where(
                AgentInboxItem.session_id == lease.session_id,
                AgentInboxItem.user_id == lease.user_id,
                AgentInboxItem.run_id == lease.run_id,
                AgentInboxItem.generation == lease.generation,
                AgentInboxItem.state == "claimed",
            )
            .limit(1)
        )
    ).scalar_one_or_none() is not None:
        return True
    trigger = (
        await db.execute(
            select(AgentDriverState.trigger_message_id).where(
                AgentDriverState.session_id == lease.session_id,
                AgentDriverState.user_id == lease.user_id,
                AgentDriverState.run_id == lease.run_id,
                AgentDriverState.generation == lease.generation,
            )
        )
    ).scalar_one_or_none()
    # An exact claimed row above identifies an Inbox-started turn. Any
    # remaining bound trigger is explicit (regenerate/plan/command) and
    # owns the turn even when it points at a historical Inbox Message.
    return trigger is not None


async def has_pending_next_step(session_id: str, *, user_id: str) -> bool:
    async with get_db_session() as db:
        value = (
            await db.execute(
                select(AgentInboxItem.id)
                .where(
                    AgentInboxItem.session_id == session_id,
                    AgentInboxItem.user_id == user_id,
                    AgentInboxItem.state == "accepted", AgentInboxItem.outcome.is_(None),
                    AgentInboxItem.target == "next-step",
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        return value is not None


async def settle_claimed_inbox_items(
    lease,
    *,
    result_message_id: str | None,
    outcome: str,
    error: dict | None = None,
    turn_completed: bool = False,
) -> tuple[str, ...]:
    """Settle every item consumed by one exact driver generation.

    ``turn_completed`` marks a completed logical turn. The registered
    settlement participants (memory's extraction receipt) run inside this
    transaction, after the kernel's own writes (agent.extensions.Settlement).
    """
    run_fence = (lease.session_id, lease.run_id, lease.generation)
    settled: list[str] = []
    async with get_db_session() as db:
        from session.agent_event_log import (
            append_agent_event_locked,
            prepare_agent_event_write,
        )

        owner = await prepare_agent_event_write(
            db,
            session_id=lease.session_id,
            user_id=lease.user_id,
            run_fence=run_fence,
        )
        if result_message_id is not None:
            result_exists = (
                await db.execute(
                    select(MessageRow.id).where(
                        MessageRow.id == result_message_id,
                        MessageRow.session_id == lease.session_id,
                        MessageRow.user_id == lease.user_id,
                    )
                )
            ).scalar_one_or_none()
            if result_exists is None:
                raise InboxError("inbox result Message does not belong to its Session")
        rows = list(
            (
                await db.execute(
                    select(AgentInboxItem)
                    .where(
                        AgentInboxItem.session_id == lease.session_id,
                        AgentInboxItem.user_id == lease.user_id,
                        AgentInboxItem.run_id == lease.run_id,
                        AgentInboxItem.generation == lease.generation,
                        AgentInboxItem.state == "claimed",
                    )
                    .order_by(AgentInboxItem.created_at, AgentInboxItem.id)
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        now = await _database_utcnow(db)
        for row in rows:
            if row.message_id is None:
                raise InboxError("terminal attachment failure has no user Message")
            row.state = "settled"
            row.result_message_id = result_message_id
            row.outcome = outcome[:24]
            row.error = error
            row.claim_expires_at = None
            row.settled_at = now
            row.updated_at = now
            await append_agent_event_locked(
                db,
                owner,
                kind="inbox.settled",
                payload={
                    "item_id": row.id,
                    "state": "settled",
                    "outcome": row.outcome,
                    "result_message_id": result_message_id,
                    "error": error,
                },
                run_fence=run_fence,
                turn_id=row.turn_id,
                step_id=row.step_id,
                message_id=row.message_id,
                idempotency_key=(
                    f"inbox:{row.id}:settled:{lease.run_id}:{lease.generation}"
                ),
            )
            settled.append(row.id)
        result = TurnResult(owner, lease, result_message_id, rows, outcome, now)
        await apply_inbox_locked(db, result)
        from agent.extensions import Settlement, settle_participants_locked
        await settle_participants_locked(db, Settlement(
            session=owner, lease=lease, result_message_id=result_message_id, inbox_rows=rows,
            outcome=outcome, turn_completed=turn_completed, now=now,
        ))
    _notify(settled)
    if settled:
        from bus import bus
        from bus.events import AGENT_INBOX_UPDATED
        bus.publish(AGENT_INBOX_UPDATED, {"userId": lease.user_id, "sessionId": lease.session_id})
    await result.deliver()
    return tuple(settled)


async def cancel_inbox_items(
    *,
    session_id: str,
    user_id: str,
    item_ids: Sequence[str] | None = None,
    reason: str = "canceled",
    error_code: str | None = None,
) -> tuple[str, ...]:
    """Cancel accepted input only; a claimed item belongs to its exact run."""
    from session.agent_event_log import prepare_agent_event_write

    if item_ids is not None and not item_ids:
        return ()
    async with get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id=session_id, user_id=user_id, run_fence=None)
        filters = () if item_ids is None else (AgentInboxItem.id.in_(item_ids),)
        return await _cancel_accepted_locked(db, owner, *filters, reason=reason, error_code=error_code)


async def _cancel_accepted_locked(db, owner, *filters, reason: str, error_code: str | None = None) -> tuple[str, ...]:
    from question.runtime import _after_commit
    from session.agent_event_log import append_agent_event_locked, ensure_surface_seed_locked

    rows = (await db.scalars(select(AgentInboxItem).where(
        AgentInboxItem.session_id == owner.id, AgentInboxItem.user_id == owner.user_id,
        AgentInboxItem.state == "accepted", *filters,
    ).order_by(AgentInboxItem.created_at, AgentInboxItem.id).with_for_update())).all()
    if not rows:
        return ()
    await ensure_surface_seed_locked(db, owner)
    now = await _database_utcnow(db)
    error = {"message": reason[:512], **({"code": error_code} if error_code else {})}
    for row in rows:
        row.state = row.outcome = "canceled"
        row.error = error
        row.canceled_at = row.updated_at = now
        await apply_inbox_locked(db, SubmissionChanged(owner, row, "canceled", now))
        await append_agent_event_locked(db, owner, kind="inbox.canceled",
            payload={"item_id": row.id, "state": "canceled", "reason": error["message"],
                     **({"code": error_code} if error_code else {})},
            idempotency_key=f"inbox:{row.id}:canceled")
    canceled = tuple(row.id for row in rows)
    _after_commit(db, lambda: _notify(canceled))
    return canceled


async def _has_waking_input(session_id: str, user_id: str) -> bool:
    from question.runtime import admission_blocked_locked
    waking = (
        select(AgentInboxItem.id)
        .where(
            AgentInboxItem.session_id == session_id,
            AgentInboxItem.user_id == user_id,
            AgentInboxItem.state == "accepted", AgentInboxItem.outcome.is_(None),
            AgentInboxItem.delivery.in_(("followup", "steer")),
        )
        .limit(1)
    )
    # While a pending card owns the next turn, only a person's own followup
    # wakes the session (it supersedes the card). Reserving a generation for
    # platform input there would be refused by start_run.
    superseding = waking.where(AgentInboxItem.delivery == "followup", human_input())

    async def runnable(db) -> bool:
        if (await db.execute(waking)).scalar_one_or_none() is None:
            return False
        if await admission_blocked_locked(db, session_id):
            return (await db.execute(superseding)).scalar_one_or_none() is not None
        return True

    # Most wakes find nothing to run. Answer those with a plain read instead
    # of the Session write lock; input accepted afterwards wakes again, and so
    # does a card that stops waiting (its answer's run ends with a wake, and
    # periodic recovery covers expiry and cancellation).
    async with get_db_session() as db:
        if not await runnable(db):
            return False
    async with get_db_session() as db:
        from db.models.session import Session
        from session.internal_parts import begin_session_write
        await begin_session_write(db)
        owner = await db.scalar(select(Session).where(
            Session.id == session_id, Session.user_id == user_id, Session.is_deleted.is_(False),
        ).with_for_update())
        if owner is None:
            return False
        await apply_inbox_locked(db, ClaimBoundary(owner))
        from agent.extensions import HoldPoint, hold_locked
        if await hold_locked(db, owner, HoldPoint.INPUT_CLAIM) is not None:
            return False
        return await runnable(db)


async def _reserve_and_claim(session_id: str, user_id: str):
    if not await _has_waking_input(session_id, user_id):
        return None
    from agent.driver import DriverBusyError, DriverRecoveryRequiredError, reserve_run
    from agent.extensions import Outcome, outcome_of

    try:
        try:
            lease = await reserve_run(session_id, user_id)
        except DriverRecoveryRequiredError as exc:
            if not exc.record.abort_requested:
                return None
            from agent.recovery import repair_interrupted_session
            repaired = await repair_interrupted_session(session_id, user_id, recovered=exc.record)
            if repaired.skipped:
                return None
            lease = await reserve_run(session_id, user_id)
    except (DriverBusyError, LookupError):
        return None
    except Exception as exc:
        # A hold check's refusal (a paused Task) leaves the input accepted for a later wake.
        if outcome_of(exc) is Outcome.ABORT:
            return None
        raise
    try:
        # An invalid attachment cancels only its item inside claim_inbox_boundary,
        # which then retries the remaining FIFO input under this reservation.
        batch = await claim_inbox_boundary(lease, step=1, include_next_turn=True)
        if batch.empty:
            # Nothing claimable after all (a card may own the next turn):
            # keep what the session shows at rest instead of "idle".
            from question.runtime import publish_status, resting_status
            status = await resting_status(session_id, user_id)
            await lease.release(session_status=status)
            await publish_status(session_id, user_id, status)
            return None
        return lease, batch
    except BaseException:
        await lease.release(session_status="error")
        raise


@dataclass(frozen=True, slots=True)
class _ClaimedDeliveryItem:
    id: str
    attachments: tuple[str, ...]
    origin_ref: dict
    delivery_attempts: int
    delivery_last_error: dict | None


async def _claimed_delivery_items(
    lease,
    *,
    item_ids: Sequence[str] | None,
) -> tuple[_ClaimedDeliveryItem, ...]:
    async with get_db_session() as db:
        query = select(AgentInboxItem).where(
            AgentInboxItem.session_id == lease.session_id,
            AgentInboxItem.user_id == lease.user_id,
            AgentInboxItem.run_id == lease.run_id,
            AgentInboxItem.generation == lease.generation,
            AgentInboxItem.state == "claimed",
        )
        if item_ids is not None:
            if not item_ids:
                return ()
            query = query.where(AgentInboxItem.id.in_(item_ids))
        rows = list(
            (
                await db.execute(
                    query.order_by(
                        AgentInboxItem.created_at,
                        AgentInboxItem.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        return tuple(
            _ClaimedDeliveryItem(
                id=row.id,
                attachments=tuple(row.attachments or ()),
                origin_ref=dict(row.origin_ref or {}),
                delivery_attempts=int(row.delivery_attempts or 0),
                delivery_last_error=(
                    dict(row.delivery_last_error)
                    if isinstance(row.delivery_last_error, dict)
                    else None
                ),
            )
            for row in rows
        )


def _safe_delivery_failure(
    error: BaseException,
    *,
    expected_asset_ids: Sequence[str],
) -> dict:
    """Return bounded, non-secret evidence suitable for SQL and AgentEvent."""
    from sandbox.assets import AssetDeliveryError
    from sandbox.entitlement import SandboxSubscriptionRequired
    from sandbox.wuying_desktop_service import DesktopNotReady

    if isinstance(error, SandboxSubscriptionRequired):
        return {"code": error.code, "message": error.detail,
                "retryable": False, "missing_asset_ids": []}
    if isinstance(error, InboxAttachmentError):
        return {"code": "asset_unavailable", "message": "The attachment is no longer available.",
                "retryable": False, "missing_asset_ids": []}
    if isinstance(error, DesktopNotReady):
        # Its status payload can contain instance credentials and endpoints.
        # Keep the actionable cause, never serialize that payload or repr.
        return {"code": "sandbox_not_ready", "message": "云桌面尚未连接，附件暂时无法传入。",
                "retryable": True, "missing_asset_ids": []}

    if isinstance(error, AssetDeliveryError):
        code = (
            error.code
            if error.code in {"asset_unavailable", "delivery_failed", "asset_origin_unavailable",
                "asset_source_changed", "resource_preparation_unavailable", "private_runtime_unavailable"}
            else "delivery_failed"
        )
        retryable = bool(error.retryable)
        expected = set(expected_asset_ids)
        missing = [
            asset_id[:64]
            for asset_id in error.missing_asset_ids
            if isinstance(asset_id, str) and asset_id in expected
        ][:MAX_ATTACHMENTS]
    else:
        code = "delivery_failed"
        retryable = True
        missing = []
    return {
        "code": code,
        "message": (
            "This attachment cannot enter this session's runtime: it is not the session owner's current "
            "file in this workspace, or the session is the assistant's own conversation."
            if code == "private_runtime_unavailable" else
            "Attachment preparation was blocked or its previous outcome is unconfirmed. Inspect current files before retrying."
            if code == "resource_preparation_unavailable" else "The attachment is no longer available."
            if not retryable
            else "Attachment transfer did not complete."
        ),
        "retryable": retryable,
        "missing_asset_ids": missing,
    }


def delivery_terminal_error(failure: dict | None, *, attempts: int = 0) -> dict:
    """Preserve the safe cause in the closing message, including no-Part failures."""
    failure = failure or {}
    error = {**DELIVERY_TERMINAL_ERROR, "delivery_attempts": attempts}
    if failure:
        error.update(reason_code=failure.get("code"), retryable=failure.get("retryable"),
                     last_error=dict(failure))
    from sandbox.entitlement import SandboxSubscriptionRequired
    if failure.get("code") == SandboxSubscriptionRequired.code:
        error.update(code=SandboxSubscriptionRequired.code,
                     message=SandboxSubscriptionRequired.detail
                     + " 本次请求尚未发送给模型，原请求和参考附件已保留；新建会话不会解除此限制。")
    elif failure.get("code") == "sandbox_not_ready":
        error.update(code="SANDBOX_NOT_READY",
                     message="云桌面尚未连接，附件暂时无法传入。本次请求尚未发送给模型，原请求和参考附件已保留；"
                     "请在云桌面连接恢复后继续原任务，无需重新上传或新建任务。")
    return error


async def _record_delivery_failure(
    lease,
    *,
    item_id: str,
    error: dict,
) -> tuple[int, bool]:
    """Increment one exact claim's durable attempt counter under its fence."""
    run_fence = (lease.session_id, lease.run_id, lease.generation)
    async with get_db_session() as db:
        from session.agent_event_log import (
            append_agent_event_locked,
            prepare_agent_event_write,
        )

        owner = await prepare_agent_event_write(
            db,
            session_id=lease.session_id,
            user_id=lease.user_id,
            run_fence=run_fence,
        )
        row = (
            await db.execute(
                select(AgentInboxItem)
                .where(
                    AgentInboxItem.id == item_id,
                    AgentInboxItem.session_id == lease.session_id,
                    AgentInboxItem.user_id == lease.user_id,
                    AgentInboxItem.run_id == lease.run_id,
                    AgentInboxItem.generation == lease.generation,
                    AgentInboxItem.state == "claimed",
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise InboxError("attachment delivery claim lost its exact inbox fence")
        attempt = min(int(row.delivery_attempts or 0) + 1, 1000)
        durable_error = {**error, "attempt": attempt}
        row.delivery_attempts = attempt
        row.delivery_last_error = durable_error
        row.updated_at = await _database_utcnow(db)
        await append_agent_event_locked(
            db,
            owner,
            kind="inbox.claimed",
            payload={
                "item_id": row.id,
                "state": "claimed",
                "delivery_status": "failed",
                "attempt": attempt,
                "error": durable_error,
            },
            run_fence=run_fence,
            turn_id=row.turn_id,
            step_id=row.step_id,
            message_id=row.message_id,
            idempotency_key=(
                f"inbox:{row.id}:delivery_failed:"
                f"{lease.run_id}:{lease.generation}:{attempt}"
            ),
        )
        terminal = (
            not bool(durable_error.get("retryable"))
            or attempt >= MAX_DURABLE_DELIVERY_ATTEMPTS
        )
        return attempt, terminal


async def _record_delivery_success(lease, *, item_id: str) -> None:
    """Clear a resolved last error while retaining the cumulative attempt count."""
    run_fence = (lease.session_id, lease.run_id, lease.generation)
    async with get_db_session() as db:
        from session.agent_event_log import (
            append_agent_event_locked,
            prepare_agent_event_write,
        )

        owner = await prepare_agent_event_write(
            db,
            session_id=lease.session_id,
            user_id=lease.user_id,
            run_fence=run_fence,
        )
        row = (
            await db.execute(
                select(AgentInboxItem)
                .where(
                    AgentInboxItem.id == item_id,
                    AgentInboxItem.session_id == lease.session_id,
                    AgentInboxItem.user_id == lease.user_id,
                    AgentInboxItem.run_id == lease.run_id,
                    AgentInboxItem.generation == lease.generation,
                    AgentInboxItem.state == "claimed",
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if row is None:
            raise InboxError("attachment delivery claim lost its exact inbox fence")
        if row.delivery_last_error is None:
            return
        row.delivery_last_error = None
        row.updated_at = await _database_utcnow(db)
        await append_agent_event_locked(
            db,
            owner,
            kind="inbox.claimed",
            payload={
                "item_id": row.id,
                "state": "claimed",
                "delivery_status": "succeeded",
                "attempts": int(row.delivery_attempts or 0),
            },
            run_fence=run_fence,
            turn_id=row.turn_id,
            step_id=row.step_id,
            message_id=row.message_id,
            idempotency_key=(
                f"inbox:{row.id}:delivery_succeeded:"
                f"{lease.run_id}:{lease.generation}:{row.delivery_attempts}"
            ),
        )


def _consumed_inputs(session_id, user_id, trigger_message_id):
    return select(AgentInboxItem.message_id).where(
        AgentInboxItem.session_id == session_id, AgentInboxItem.user_id == user_id,
        AgentInboxItem.turn_id == trigger_message_id, AgentInboxItem.state.in_(("claimed", "settled")),
        or_(AgentInboxItem.outcome.is_(None), AgentInboxItem.outcome.not_in(NEVER_RAN_OUTCOMES)))


async def latest_turn_input_locked(db, *, session_id, user_id, trigger_message_id):
    """The newest consumed boundary, retaining the original logical trigger."""
    inputs = _consumed_inputs(session_id, user_id, trigger_message_id)
    return await db.scalar(select(MessageRow.id).where(
        MessageRow.session_id == session_id, MessageRow.user_id == user_id, MessageRow.role == "user",
        or_(MessageRow.id == trigger_message_id, MessageRow.id.in_(inputs)),
    ).order_by(MessageRow.created_at.desc(), MessageRow.id.desc()).limit(1))


async def current_run_input_texts(session_id: str, user_id: str, run_id: str, generation: int):
    """Text parts from the fenced logical turn, including its trigger and every consumed steer."""
    from db.models.part import Part
    from models.message import TextPart

    trigger = select(AgentDriverState.trigger_message_id).where(
        AgentDriverState.session_id == session_id, AgentDriverState.user_id == user_id,
        AgentDriverState.run_id == run_id, AgentDriverState.generation == generation).scalar_subquery()
    inputs = _consumed_inputs(session_id, user_id, trigger)
    async with get_db_session() as db:
        rows = await db.scalars(select(Part).where(
            Part.session_id == session_id, Part.user_id == user_id, Part.type == "text",
            or_(Part.message_id == trigger, Part.message_id.in_(inputs))).order_by(Part.created_at, Part.id))
        return [TextPart.model_validate({**row.data, "id": row.id, "message_id": row.message_id}) for row in rows]


async def create_delivery_error_locked(db, owner, *, lease, parent_id, turn_id, error, now):
    """Create one fenced terminal error inside the caller's settlement transaction.

    ``lease`` only names the fence (session_id, user_id, run_id, generation).
    """
    from session.agent_event_log import append_message_events_locked, ensure_surface_seed_locked
    parent = await db.scalar(select(MessageRow).where(MessageRow.id == parent_id,
        MessageRow.session_id == lease.session_id, MessageRow.user_id == lease.user_id,
        MessageRow.role == "user")) if parent_id else None
    if parent is None:
        raise InboxError("closing reply lost its user Message")
    latest_created = await db.scalar(select(func.max(MessageRow.created_at)).where(
        MessageRow.session_id == lease.session_id, MessageRow.user_id == lease.user_id))
    if latest_created is not None:
        if latest_created.tzinfo is None:
            latest_created = latest_created.replace(tzinfo=timezone.utc)
        if latest_created >= now:
            now = latest_created + timedelta(microseconds=1)
    await ensure_surface_seed_locked(db, owner)
    assistant = MessageRow(id=ascending("message"), session_id=lease.session_id,
        user_id=lease.user_id, role="assistant", parent_id=parent_id,
        model_id=parent.model or parent.model_id, agent=parent.agent, created_at=now)
    db.add(assistant)
    await db.flush()
    fence = (lease.session_id, lease.run_id, lease.generation)
    await append_message_events_locked(db, owner, assistant, operation="created",
        run_fence=fence, logical_turn_id=turn_id)
    assistant.finish, assistant.error = "error", dict(error)
    await db.flush()
    await append_message_events_locked(db, owner, assistant, operation="updated",
        run_fence=fence, logical_turn_id=turn_id)
    return assistant


def delivery_error_payloads(assistant):
    return ({"id": assistant.id, "session_id": assistant.session_id, "role": "assistant",
             "parts": [], "created_at": assistant.created_at.isoformat(),
             "parent_id": assistant.parent_id, "model": assistant.model_id, "agent": assistant.agent},
            {"id": assistant.id, "role": "assistant", "finish": "error", "error": dict(assistant.error)})


@dataclass(frozen=True, slots=True)
class NeverRan:
    """How claimed input that never reached the model is settled and explained."""
    outcome: str
    reason: str  # the surface.model_exclusion reason
    closing_error: dict
    row_error: Callable[[AgentInboxItem], dict]


DELIVERY_FAILED = NeverRan("delivery_error", "inbox_delivery_error", DELIVERY_TERMINAL_ERROR,
    lambda row: delivery_terminal_error(row.delivery_last_error,
                                       attempts=int(row.delivery_attempts or 0)))
WAITING_INPUT = NeverRan("not_run", "inbox_waiting_input", WAITING_INPUT_ERROR,
                         lambda row: dict(WAITING_INPUT_ERROR))


async def close_never_ran_locked(db, owner, rows: Sequence[AgentInboxItem], *, fence, why: NeverRan,
                                 close_turn: bool, now):
    """Settle claimed input that never reached the model, inside the caller's transaction.

    ``fence`` is the exact (session, run, generation) the rows were claimed
    under: the live lease, or the original identity of a released generation
    (written without a Driver, like a canceled suspended turn). With
    ``close_turn`` a fenced closing Assistant answers the last input and ends
    the turn its claim opened. The inputs and that reply stay in the public
    transcript but leave the model's context. No task result is recorded here.
    Returns (settled ids, closing Assistant or None, settlement time).
    """
    from session.agent_event_log import append_agent_event_locked

    _session_id, run_id, generation = fence
    closing = None
    if close_turn and rows:
        identity = SimpleNamespace(session_id=owner.id, user_id=owner.user_id,
                                   run_id=run_id, generation=generation)
        closing_error = why.closing_error
        if why is DELIVERY_FAILED:
            failures = [row.delivery_last_error or {} for row in rows]
            if len({failure.get("code") for failure in failures}) == 1:
                closing_error = delivery_terminal_error(failures[-1],
                    attempts=max(int(row.delivery_attempts or 0) for row in rows))
        closing = await create_delivery_error_locked(db, owner, lease=identity,
            parent_id=rows[-1].message_id, turn_id=rows[-1].turn_id, error=closing_error, now=now)
        now = closing.created_at
    settled: list[str] = []
    for row in rows:
        if row.message_id is None:
            raise InboxError("never-ran input has no user Message")
        row.state = "settled"
        row.result_message_id = closing.id if closing is not None else None
        row.outcome = why.outcome
        row.error = why.row_error(row)
        row.claim_expires_at = None
        row.settled_at = now
        row.updated_at = now
        excluded_message_ids = [row.message_id, *((closing.id,) if closing is not None else ())]
        await append_agent_event_locked(
            db, owner, kind="surface.model_exclusion",
            payload={"message_ids": excluded_message_ids, "reason": why.reason, "source_item_id": row.id},
            run_fence=fence, turn_id=row.turn_id, step_id=row.step_id, message_id=row.message_id,
            idempotency_key=f"inbox:{row.id}:model-exclusion:{run_id}:{generation}",
        )
        await append_agent_event_locked(
            db, owner, kind="inbox.settled",
            payload={"item_id": row.id, "state": "settled", "outcome": row.outcome,
                     "result_message_id": row.result_message_id, "error": row.error},
            run_fence=fence, turn_id=row.turn_id, step_id=row.step_id, message_id=row.message_id,
            idempotency_key=f"inbox:{row.id}:settled:{run_id}:{generation}",
        )
        settled.append(row.id)
    return settled, closing, now


def publish_closing(closing, *, user_id: str, session_id: str, generation: int | None) -> None:
    """Show a committed closing reply in open clients (never before its commit).

    A closing written under an older, released generation omits it: clients
    drop transcript frames older than the newest generation they have seen.
    """
    if closing is None:
        return
    from bus import bus
    from bus.events import MESSAGE_CREATED, MESSAGE_UPDATED

    created, updated = delivery_error_payloads(closing)
    base = {"userId": user_id, "sessionId": session_id,
            **({"generation": generation} if generation is not None else {})}
    bus.publish(MESSAGE_CREATED, {**base, "message": created})
    bus.publish(MESSAGE_UPDATED, {**base, "message": updated})


async def _settle_delivery_failures(
    lease,
    *,
    item_ids: Sequence[str],
    close_turn: bool,
) -> tuple[tuple[str, ...], str | None]:
    """Atomically close terminal delivery failures and, when needed, their turn."""
    if not item_ids:
        return (), None
    run_fence = (lease.session_id, lease.run_id, lease.generation)
    result = None
    async with get_db_session() as db:
        from session.agent_event_log import prepare_agent_event_write

        owner = await prepare_agent_event_write(
            db,
            session_id=lease.session_id,
            user_id=lease.user_id,
            run_fence=run_fence,
        )
        rows = list(
            (
                await db.execute(
                    select(AgentInboxItem)
                    .where(
                        AgentInboxItem.id.in_(item_ids),
                        AgentInboxItem.session_id == lease.session_id,
                        AgentInboxItem.user_id == lease.user_id,
                        AgentInboxItem.run_id == lease.run_id,
                        AgentInboxItem.generation == lease.generation,
                        AgentInboxItem.state == "claimed",
                    )
                    .order_by(
                        AgentInboxItem.created_at,
                        AgentInboxItem.id,
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return (), None
        now = await _database_utcnow(db)
        settled, closing, now = await close_never_ran_locked(
            db, owner, rows, fence=run_fence, why=DELIVERY_FAILED, close_turn=close_turn, now=now)
        if close_turn:
            result = TurnResult(owner, lease, closing.id, rows, "delivery_error", now)
            await apply_inbox_locked(db, result)

    _notify(settled)
    publish_closing(closing, user_id=lease.user_id, session_id=lease.session_id, generation=lease.generation)
    if result is not None:
        await result.deliver()
    return tuple(settled), closing.id if closing is not None else None


async def settle_refused_claims(lease) -> tuple[str, ...]:
    """Close the input this generation claimed when start_run refused to run it.

    A pending card (or an answer about to resume it) owned the turn, so no
    provider step ever started. Each input is settled not_run with a closing
    reply that ends its turn, both hidden from the model's context, and its
    task submission is recorded as not applied. No task result is recorded:
    nothing ran, so nothing may be reported as done.
    """
    run_fence = (lease.session_id, lease.run_id, lease.generation)
    async with get_db_session() as db:
        from session.agent_event_log import prepare_agent_event_write

        owner = await prepare_agent_event_write(
            db, session_id=lease.session_id, user_id=lease.user_id, run_fence=run_fence,
        )
        rows = list((await db.scalars(select(AgentInboxItem).where(
            AgentInboxItem.session_id == lease.session_id, AgentInboxItem.user_id == lease.user_id,
            AgentInboxItem.run_id == lease.run_id, AgentInboxItem.generation == lease.generation,
            AgentInboxItem.state == "claimed",
        ).order_by(AgentInboxItem.created_at, AgentInboxItem.id).with_for_update())).all())
        if not rows:
            return ()
        now = await _database_utcnow(db)
        settled, closing, now = await close_never_ran_locked(
            db, owner, rows, fence=run_fence, why=WAITING_INPUT, close_turn=True, now=now)
        for row in rows:
            await apply_inbox_locked(db, SubmissionChanged(owner, row, "not_applied", now))
    _notify(settled)
    publish_closing(closing, user_id=lease.user_id, session_id=lease.session_id, generation=lease.generation)
    log.warning("Refused generation settled its claimed input session=%s generation=%s items=%s",
                lease.session_id, lease.generation, len(settled))
    return tuple(settled)


async def deliver_claimed_attachments(
    lease,
    *,
    item_ids: Sequence[str] | None = None,
    expected_asset_ids: Sequence[str] | None = None,
    opens_turn: bool = True,
) -> AttachmentDeliveryResult:
    from agent.driver import bind_current_lease, reset_current_lease
    from agent.extensions import HoldPoint, require_unheld

    # Delivery happens before run_loop binds its context. Bind this exact
    # owner so every desktop request also sees a hold committed mid-delivery.
    token = bind_current_lease(lease)
    try:
        await require_unheld(lease.session_id, lease.user_id, HoldPoint.ATTACHMENTS, abort=lease.abort)
        return await _deliver_claimed_attachments(lease, item_ids=item_ids,
            expected_asset_ids=expected_asset_ids, opens_turn=opens_turn)
    finally:
        reset_current_lease(token)


async def deliver_step_inputs(lease, batch: ClaimedBatch, *, opens_turn: bool,
                              retry: Sequence[str] = ()) -> tuple[str, ...]:
    """Deliver the files of input a running generation claimed; return the ids still undelivered.

    The boundary that opens the turn keeps the wake path's contract: when all
    of its input failed for good a closing error ends the turn, and a
    transient failure raises ``InboxAttachmentDeliveryPending`` so the run is
    kept for recovery before any model call. A later boundary only adds input
    to a turn that is already running: a permanent failure settles that input
    alone (no closing reply, no turn result), and a transient one keeps it
    claimed with its error. Its ids are returned for the caller to pass back
    as ``retry`` at the next boundary while the turn goes on.
    """
    undelivered: list[str] = []
    for item_ids, expected in ((tuple(retry), None),
                               (tuple(receipt.id for receipt in batch.receipts), batch.attachment_ids)):
        if not item_ids:
            continue
        try:
            await deliver_claimed_attachments(lease, item_ids=item_ids, expected_asset_ids=expected,
                                              opens_turn=opens_turn)
        except InboxAttachmentDeliveryPending as pending:
            if opens_turn:
                raise
            undelivered.extend(pending.item_ids)
    return tuple(undelivered)


def uses_guided_asset_delivery(session, origin_ref: dict | None) -> bool:
    from agent.tools.catalogue_sources import use_asset_references
    return use_asset_references(session, origin_ref)



async def _deliver_claimed_attachments(
    lease,
    *,
    item_ids: Sequence[str] | None = None,
    expected_asset_ids: Sequence[str] | None = None,
    opens_turn: bool = True,
) -> AttachmentDeliveryResult:
    """Strictly deliver each exact claimed item with bounded durable recovery.

    A failed item never lets its attachment contract degrade to best effort.
    Permanent failures settle only that item; transient failures raise
    ``InboxAttachmentDeliveryPending`` with the item still claimed. If the
    entire boundary that ``opens_turn`` is terminal, a fenced Assistant error
    closes the public turn so neither this worker nor a future recovery
    invokes the model. A later boundary never closes the running turn.
    """
    rows = await _claimed_delivery_items(lease, item_ids=item_ids)
    expected = tuple(dict.fromkeys(expected_asset_ids or ()))
    from session.session import get_session
    session = await get_session(lease.session_id, user_id=lease.user_id)
    # A kind that never prepares a sandbox keeps attachments as asset references.
    from agent.extensions import session_kind
    references_only = session is not None and not session_kind(session).uses_sandbox
    if not rows:
        if not expected:
            return AttachmentDeliveryResult((), (), direct_trigger=True)
        from agent.attachment_delivery import deliver_unclaimed_attachments
        return await deliver_unclaimed_attachments(lease, expected, references_only=references_only)

    row_expected = tuple(
        dict.fromkeys(asset_id for row in rows for asset_id in row.attachments)
    )
    if expected_asset_ids is not None and set(expected) != set(row_expected):
        raise InboxError("claimed attachment set drifted from its durable Parts")

    runnable: list[str] = []
    terminal: list[str] = []
    pending: list[str] = []
    from sandbox.assets import deliver_asset_ids

    for row in rows:
        if not row.attachments:
            runnable.append(row.id)
            continue
        prior = row.delivery_last_error or {}
        if (
            prior.get("retryable") is False
            or row.delivery_attempts >= MAX_DURABLE_DELIVERY_ATTEMPTS
        ):
            terminal.append(row.id)
            continue
        asset_references_only = references_only or uses_guided_asset_delivery(session, row.origin_ref)
        try:
            if asset_references_only:
                async with get_db_session() as db:
                    await _validate_owned_attachments_locked(db, user_id=lease.user_id,
                        attachment_ids=row.attachments, workspace_id=session.workspace_id)
            else:
                await deliver_asset_ids(
                    lease.session_id,
                    lease.user_id,
                    list(row.attachments),
                    strict=True,
                    expected_asset_ids=list(row.attachments),
                    delivery_id=row.id,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            from agent.extensions import Outcome, outcome_of
            # A hold (a paused Task) stops delivery without spending an attempt.
            if outcome_of(exc) is Outcome.ABORT:
                raise
            safe_error = _safe_delivery_failure(
                exc,
                expected_asset_ids=row.attachments,
            )
            _attempt, is_terminal = await _record_delivery_failure(
                lease,
                item_id=row.id,
                error=safe_error,
            )
            (terminal if is_terminal else pending).append(row.id)
        else:
            if row.delivery_last_error is not None:
                await _record_delivery_success(lease, item_id=row.id)
            runnable.append(row.id)

    result_message_id = None
    if terminal:
        _settled, result_message_id = await _settle_delivery_failures(
            lease,
            item_ids=terminal,
            close_turn=opens_turn and not runnable and not pending,
        )
    if pending:
        raise InboxAttachmentDeliveryPending(pending)
    return AttachmentDeliveryResult(
        runnable_item_ids=tuple(runnable),
        terminal_item_ids=tuple(terminal),
        result_message_id=result_message_id,
    )


async def _deliver_claimed_batch(
    lease,
    batch: ClaimedBatch,
) -> AttachmentDeliveryResult:
    return await deliver_claimed_attachments(
        lease,
        item_ids=[receipt.id for receipt in batch.receipts],
        expected_asset_ids=batch.attachment_ids,
    )


async def _drive_claimed(lease, batch: ClaimedBatch) -> None:
    current = (lease, batch)
    while current is not None:
        active_lease, active_batch = current
        try:
            delivery = await _deliver_claimed_batch(active_lease, active_batch)
        except asyncio.CancelledError:
            await active_lease.preserve_for_recovery(session_status="error")
            raise
        except Exception:
            # Message/Parts and claim are already durable. Running the model
            # without those declared files would be a false success, so expire
            # this exact reserved marker for strict recovery instead.
            log.exception(
                "Inbox strict attachment delivery failed session=%s generation=%s",
                active_lease.session_id,
                active_lease.generation,
            )
            await active_lease.preserve_for_recovery(session_status="error")
            return
        if not delivery.should_run_provider:
            await active_lease.release(session_status="error")
            current = await _reserve_and_claim(
                active_lease.session_id,
                active_lease.user_id,
            )
            continue
        from agent.loop import run_loop

        try:
            await run_loop(
                active_lease.session_id,
                user_id=active_lease.user_id,
                lease=active_lease,
            )
        except asyncio.CancelledError:
            # ``run_loop`` normally settles its own lease. If cancellation
            # lands just before that boundary, this idempotently preserves the
            # claimed generation for recovery rather than leaving a renewing
            # orphan in the local activity registry.
            await active_lease.preserve_for_recovery(session_status="error")
            raise
        except Exception:
            await active_lease.preserve_for_recovery(session_status="error")
            raise
        current = await _reserve_and_claim(
            active_lease.session_id,
            active_lease.user_id,
        )


async def wake_inbox_session(session_id: str, user_id: str) -> str | None:
    """Reserve/claim now and start the loop only after that commit succeeds."""
    key = (user_id, session_id)
    async with _wake_lock(key):
        existing = _wake_tasks.get(key)
        if existing is not None and not existing.done():
            return None
        claimed = await _reserve_and_claim(session_id, user_id)
        if claimed is None:
            return None
        lease, batch = claimed
        # Context providers (memory recall) start while the run starts up;
        # the run adopts that work if it still matches.
        from agent.extensions import claim_context
        claim_context(lease, batch)
        task = asyncio.create_task(
            _drive_claimed(lease, batch),
            name=f"agent-inbox-wake:{session_id}:{lease.generation}",
        )
        _wake_tasks[key] = task

    def done(completed: asyncio.Task) -> None:
        if _wake_tasks.get(key) is completed:
            _wake_tasks.pop(key, None)
        try:
            completed.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("Inbox driver failed session=%s", session_id)

    task.add_done_callback(done)
    return lease.run_id


def schedule_inbox_wake(session_id: str, user_id: str) -> None:
    """Best-effort local wake; periodic recovery is the durable fallback."""

    async def wake() -> None:
        # The task copied its caller's context. A run that ends with this wake
        # must not stay bound to it: a claimed human message would otherwise
        # look like that run's own step input and leave a waiting card in place.
        from question.runtime import auxiliary_run, current_run
        current_run.set(None)
        auxiliary_run.set(None)
        try:
            await wake_inbox_session(session_id, user_id)
        except Exception:
            log.exception("Could not schedule inbox wake session=%s", session_id)

    asyncio.create_task(wake(), name=f"agent-inbox-dispatch:{session_id}")


async def claimable_inbox_sessions() -> list[tuple[str, str]]:
    """FIFO waking candidates for a recovery pass, independent of Drivers."""
    async with get_db_session() as db:
        rows = (
            await db.execute(
                select(
                    AgentInboxItem.session_id,
                    AgentInboxItem.user_id,
                    func.min(AgentInboxItem.created_at).label("oldest"),
                )
                .where(
                    AgentInboxItem.state == "accepted", AgentInboxItem.outcome.is_(None),
                    AgentInboxItem.delivery.in_(("followup", "steer")),
                )
                .group_by(
                    AgentInboxItem.session_id,
                    AgentInboxItem.user_id,
                )
                .order_by("oldest", AgentInboxItem.session_id)
            )
        ).all()
        return [(row.session_id, row.user_id) for row in rows]


async def resume_claimable_inbox_sessions() -> list[str]:
    """Wake every session with claimable input; one session's failure is logged and the pass goes on."""
    resumed: list[str] = []
    for session_id, user_id in await claimable_inbox_sessions():
        try:
            run_id = await wake_inbox_session(session_id, user_id)
        except Exception:
            log.exception("Inbox recovery wake failed session=%s", session_id)
            continue
        if run_id is not None:
            resumed.append(session_id)
    return resumed


async def rebind_recovered_claims(record, lease) -> int:
    """Move claimed inbox ownership to an exact reserved-driver takeover."""
    run_fence = (lease.session_id, lease.run_id, lease.generation)
    rebound: list[str] = []
    async with get_db_session() as db:
        from agent.driver import WORKER_ID
        from session.agent_event_log import (
            append_agent_event_locked,
            prepare_agent_event_write,
        )

        owner = await prepare_agent_event_write(
            db,
            session_id=lease.session_id,
            user_id=lease.user_id,
            run_fence=run_fence,
        )
        rows = list(
            (
                await db.execute(
                    select(AgentInboxItem)
                    .where(
                        AgentInboxItem.session_id == record.session_id,
                        AgentInboxItem.user_id == record.user_id,
                        AgentInboxItem.run_id == record.run_id,
                        AgentInboxItem.generation == record.generation,
                        AgentInboxItem.state == "claimed",
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        now = await _database_utcnow(db)
        for row in rows:
            row.run_id = lease.run_id
            row.generation = lease.generation
            row.claim_token = uuid.uuid4().hex
            row.claim_owner = WORKER_ID
            row.claim_expires_at = now + timedelta(seconds=CLAIM_SECONDS)
            row.updated_at = now
            await append_agent_event_locked(
                db,
                owner,
                kind="inbox.claimed",
                payload={
                    "item_id": row.id,
                    "state": "claimed",
                    "message_id": row.message_id,
                    "claim_token": row.claim_token,
                    "recovered_from": {
                        "run_id": record.run_id,
                        "generation": record.generation,
                    },
                    "origin": row.origin or "unknown",
                    "origin_ref": row.origin_ref or {},
                },
                run_fence=run_fence,
                turn_id=row.turn_id,
                step_id=row.step_id,
                message_id=row.message_id,
                idempotency_key=(
                    f"inbox:{row.id}:rebound:{lease.run_id}:{lease.generation}"
                ),
            )
            rebound.append(row.id)
    _notify(rebound)
    return len(rebound)


async def _settle_unstarted_claims(item) -> int:
    """Close one released generation's expired claims that no run ever started.

    Only an idle Driver, no question-runtime run, an expired claim and no reply
    at all to any of its inputs qualify; everything is re-checked under the
    Session lock. The rows keep their original (run, generation) fence and no
    generation is reserved. Settling is a state change of claimed rows, so a
    repeat finds nothing; it also repairs claims stranded before this existed.
    """
    from db.models.question import SessionExecution
    from session.agent_event_log import prepare_agent_event_write

    fence = (item.session_id, item.run_id, item.generation)
    async with get_db_session() as db:
        try:
            owner = await prepare_agent_event_write(
                db, session_id=item.session_id, user_id=item.user_id, run_fence=None,
            )
        except LookupError:
            return 0
        driver = await db.scalar(select(AgentDriverState).where(
            AgentDriverState.session_id == item.session_id).with_for_update())
        if driver is not None and (driver.phase != "idle" or driver.run_id is not None):
            return 0
        execution = await db.get(SessionExecution, item.session_id)
        if execution is not None and execution.run_id is not None:
            return 0
        now = await _database_utcnow(db)
        rows = list((await db.scalars(select(AgentInboxItem).where(
            AgentInboxItem.session_id == item.session_id, AgentInboxItem.user_id == item.user_id,
            AgentInboxItem.run_id == item.run_id, AgentInboxItem.generation == item.generation,
            AgentInboxItem.state == "claimed",
        ).order_by(AgentInboxItem.created_at, AgentInboxItem.id).with_for_update())).all())
        def expired(row) -> bool:
            deadline = row.claim_expires_at
            if deadline is not None and deadline.tzinfo is None:
                deadline = deadline.replace(tzinfo=timezone.utc)
            return deadline is not None and deadline <= now
        if not rows or not all(expired(row) for row in rows) or any(row.message_id is None for row in rows):
            return 0
        replied = await db.scalar(select(MessageRow.id).where(
            MessageRow.session_id == item.session_id, MessageRow.user_id == item.user_id,
            MessageRow.role == "assistant", MessageRow.parent_id.in_([row.message_id for row in rows]),
        ).limit(1))
        if replied is not None:
            return 0
        settled, closing, now = await close_never_ran_locked(
            db, owner, rows, fence=fence, why=WAITING_INPUT, close_turn=True, now=now)
        for row in rows:
            await apply_inbox_locked(db, SubmissionChanged(owner, row, "not_applied", now))
    _notify(settled)
    publish_closing(closing, user_id=item.user_id, session_id=item.session_id, generation=None)
    log.warning("Unstarted expired claims settled session=%s generation=%s items=%s",
                item.session_id, item.generation, len(settled))
    return len(settled)


async def settle_orphaned_claims() -> int:
    """Converge terminal claims whose owning Driver already disappeared.

    A claim with a live or expired non-idle Driver remains Driver recovery's
    responsibility.  This scanner covers the narrow crash after transcript
    completion/release but before inbox settlement committed.
    """
    async with get_db_session() as db:
        candidates = list(
            (
                await db.execute(
                    select(AgentInboxItem)
                    .where(
                        AgentInboxItem.state == "claimed",
                        AgentInboxItem.claim_expires_at.is_not(None),
                        AgentInboxItem.claim_expires_at <= func.current_timestamp(),
                    )
                    .order_by(AgentInboxItem.created_at, AgentInboxItem.id)
                )
            )
            .scalars()
            .all()
        )
    settled = 0
    seen: set[tuple[str, str, str, int]] = set()
    for item in candidates:
        if not item.run_id or item.generation is None:
            continue
        identity = (item.session_id, item.user_id, item.run_id, item.generation)
        if identity in seen:
            continue
        seen.add(identity)
        try:
            settled += await _settle_orphaned_generation(item)
        except Exception:
            log.exception("Orphaned claim settlement deferred session=%s generation=%s",
                          item.session_id, item.generation)
    return settled


async def _settle_orphaned_generation(item: AgentInboxItem) -> int:
    async with get_db_session() as db:
        driver = await db.get(AgentDriverState, item.session_id)
        if driver is not None and driver.phase != "idle":
            return 0
        triggers = await db.scalars(select(AgentInboxItem.message_id).where(
            AgentInboxItem.session_id == item.session_id, AgentInboxItem.user_id == item.user_id,
            AgentInboxItem.run_id == item.run_id, AgentInboxItem.generation == item.generation,
            AgentInboxItem.state == "claimed", AgentInboxItem.message_id.is_not(None),
        ))
        trigger_ids = triggers.all()
        if not trigger_ids:
            return 0
        latest = await db.scalar(select(MessageRow).where(
            MessageRow.session_id == item.session_id, MessageRow.user_id == item.user_id,
            MessageRow.role == "assistant", MessageRow.parent_id.in_(trigger_ids),
        ).order_by(MessageRow.created_at.desc(), MessageRow.id.desc()).limit(1))
    if latest is None:
        # A generation that start_run refused (a pending card owned the
        # turn) was released without settling what it claimed. Nothing ran,
        # so close it under its own fence; a maintenance generation would
        # only move the generation cards and steering are bound to.
        return await _settle_unstarted_claims(item)
    finished = latest.error is not None or latest.finish not in (None, "tool_calls", "tool-calls", "compact")
    # There is no live fence left, so settle through a short exact
    # maintenance generation instead of writing lifecycle evidence unfenced.
    from agent.driver import (
        DriverBusyError,
        DriverRecoveryRequiredError,
        reserve_run,
    )

    try:
        lease = await reserve_run(
            item.session_id, item.user_id, initial_phase="finalizing"
        )
    except (DriverBusyError, DriverRecoveryRequiredError, LookupError):
        return 0
    try:
        if finished:
            # The run crashed after its answer and before settling: rebind the
            # old logical claim to the maintenance generation before the
            # ordinary settle helper records its exact new fence.
            await rebind_recovered_claims(item, lease)
            ids = await settle_claimed_inbox_items(
                lease, result_message_id=latest.id, outcome="recovered",
                turn_completed=latest.finish == "stop" and latest.error is None,
            )
        else:
            # A run revoked mid-reply (a Stop whose own settlement failed, or
            # a build before it settled) left its turn open.
            from agent.recovery import settle_stopped_generation
            ids = await settle_stopped_generation(item, lease)
        await lease.release(session_status="idle")
        return len(ids)
    except BaseException:
        try:
            await lease.preserve_for_recovery(session_status="error")
        except Exception:
            log.exception("Orphaned generation could not preserve its recovery lease session=%s", item.session_id)
        raise


async def quiesce_inbox_tasks(*, timeout: float = 10.0) -> None:
    tasks = [task for task in _wake_tasks.values() if not task.done()]
    if not tasks:
        return
    try:
        await asyncio.wait_for(
            asyncio.gather(
                *(asyncio.shield(task) for task in tasks), return_exceptions=True
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        # Do not cancel durable Agent work during normal shutdown; its Driver
        # expiry and accepted/claimed inbox rows are the next process's recovery.
        log.warning("Inbox drivers did not quiesce within %.1fs", timeout)
