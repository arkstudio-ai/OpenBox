"""Inbox participants run under the caller's Session lock and database transaction."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from .contracts import Settlement
from .registry import dispatcher, require_installed


@dataclass(frozen=True, slots=True)
class VoiceInput:
    session: Any
    asset_id: str
    text: str


@dataclass(frozen=True, slots=True)
class NewInput:
    session: Any
    origin: str
    origin_ref: dict


@dataclass(slots=True)
class BindInput:
    session: Any
    origin: str
    origin_ref: dict


@dataclass(frozen=True, slots=True)
class ClaimBoundary:
    session: Any


@dataclass(frozen=True, slots=True)
class SubmissionChanged:
    session: Any
    row: Any
    disposition: Literal["applied", "canceled", "not_applied"]
    now: Any


@dataclass(frozen=True, slots=True)
class TurnResult:
    """A terminal turn may have no Inbox rows (an explicit continuation)."""
    session: Any
    lease: Any
    result_message_id: str | None
    inbox_rows: Sequence
    outcome: str
    now: Any
    after_commit: list[Callable[[], Awaitable[None]]] = field(default_factory=list)

    async def deliver(self) -> None:
        """The owner awaits delivery after committing and publishing its local updates."""
        for deliver in self.after_commit:
            await deliver()


@dispatcher("propagate")
async def apply_inbox_locked(db, event) -> None:
    """Dispatch the exact transition in registration order. Any failure aborts the transaction."""
    registry = require_installed("apply an Inbox transition")
    if isinstance(event, Settlement):
        for participant in registry.settlement_participants:
            await participant.settled_locked(db, event)
        return
    for subscription in registry.inbox_handlers.get(type(event), ()):
        await subscription.apply_locked(db, event)


@dispatcher("propagate")
async def bind_voice_locked(db, session, asset_id: str, text: str) -> dict:
    """Exactly one handler must authenticate the recording before its reference enters the digest."""
    handlers = require_installed("bind a voice input").inbox_handlers.get(VoiceInput, ())
    if len(handlers) != 1:
        raise ValueError("Voice input requires one recording verifier")
    return await handlers[0].apply_locked(db, VoiceInput(session, asset_id, text))
