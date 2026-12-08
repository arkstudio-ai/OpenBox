"""Inbox participants run under the caller's Session lock and database transaction."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from .contracts import Settlement
from .registry import dispatcher, require_installed


@dataclass(slots=True)
class InputOptions:
    """Product options on one input, opaque to the kernel; offered on every acceptance.

    Each handler takes the keys it owns out of ``pending``; a key nobody takes
    refuses the input. A handler may add a server-checked reference to
    ``origin_ref``. ``digest`` joins the request digest and ``columns`` are
    stored on a new Inbox row, so a handler that writes its keys there on every
    input keeps receipts from earlier releases matching.
    """
    session: Any
    prompt: str
    client_id: str | None
    attachments: Sequence[str]
    origin: str
    origin_ref: dict
    pending: dict
    digest: dict = field(default_factory=dict)
    columns: dict = field(default_factory=dict)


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
class ClaimedInputs:
    """The rows one claim turned into messages, oldest first, before the Session row is flushed."""
    session: Any
    rows: Sequence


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
