"""Run identities and the refusals a fenced boundary raises.

Most kernel modules need these only to type a ticket or to catch a refusal.
They live apart from the Driver (``agent.driver``) and the question runtime
(``question.runtime``), which raise them and import much of the kernel, so
importing a type does not join that import cycle
(``tests/unit/test_kernel_structure.py``). This module imports no other kernel
module except ``session.status``, itself a leaf, for the signal a revocation
sets.
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass

#: Revocations remembered per process; beyond this the oldest go first.
_REVOKED_LIMIT = 4096
_revoked: OrderedDict[str, str] = OrderedDict()


@dataclass(frozen=True)
class RunTicket:
    session_id: str
    user_id: str
    generation: int
    run_id: str


@dataclass(frozen=True)
class AuxiliaryTicket:
    """Title and suggestions work: it may outlive its run, never its turn."""
    session_id: str
    user_id: str
    generation: int
    run_id: str
    purpose: str


def revoke(run_id: str, reason: str) -> None:
    """Stop a run in this process: boundaries refuse it and its loop is signalled.

    Only that run's own abort signal is set. A session-wide stop would reach a
    newer run of the session, or wait for the next run to start.
    """
    if not run_id:
        return
    _revoked[run_id] = reason
    _revoked.move_to_end(run_id)
    while len(_revoked) > _REVOKED_LIMIT:
        _revoked.popitem(last=False)
    from session.status import abort_run
    abort_run(run_id)


def revocation_reason(run_id: str) -> str | None:
    """Why this process revoked the run, or None."""
    return _revoked.get(run_id)


def is_revoked(run_id: str) -> bool:
    return run_id in _revoked


class RunRevoked(Exception):
    """A superseded, replaced, expired or deleted run reached a fenced boundary.

    Deliberately neither a ValueError nor a TrajectoryError: ordinary handlers
    must not turn it into a tool or step failure. Raising it revokes the run in
    this process, so a handler that swallows it still stops the loop at its
    next boundary.
    """

    def __init__(self, ticket, reason: str, boundary: str):
        super().__init__(f"Run {ticket.run_id} is {reason}; {boundary} refused")
        self.ticket = ticket
        self.reason = reason
        self.boundary = boundary
        revoke(ticket.run_id, reason)


class LeaseLostError(RuntimeError):
    """This worker is stale and must not make another external dispatch."""


class DriverBusyError(RuntimeError):
    """Another non-expired generation currently owns this conversation."""

    def __init__(self, session_id: str, run_id: str | None, generation: int):
        super().__init__(f"session {session_id} is already running")
        self.session_id = session_id
        self.run_id = run_id
        self.generation = generation


class DriverQuotaExceededError(DriverBusyError):
    """A provider-capable generation would exceed the durable cluster quota."""

    def __init__(self, session_id: str, *, user_id: str, used: int, limit: int):
        super().__init__(session_id, None, 0)
        self.user_id = user_id
        self.used = used
        self.limit = limit
        self.args = (f"concurrent Agent quota exceeded for {user_id}: {used}/{limit}",)


class StaleRecoveryError(RuntimeError):
    """An expired marker changed before this recovery worker could claim it."""


@dataclass(frozen=True, slots=True)
class RecoveredDriver:
    """Durable wake metadata captured before an expired owner is fenced out.

    ``turn_epoch``, ``run_origin`` and ``run_progress`` are the facts of the
    run it leased. The takeover ends that run before it clears them
    (``question.runtime.end_expired_run_locked``), and a repair settles the
    run's turn from them (``question.runtime.recover_turn_locked``).
    """

    session_id: str
    user_id: str
    run_id: str | None
    generation: int
    phase: str
    trigger_message_id: str | None
    abort_requested: bool = False
    turn_epoch: int | None = None
    run_origin: str | None = None
    run_progress: bool = False


class DriverRecoveryRequiredError(DriverBusyError):
    """An expired non-idle generation must be repaired before replacement.

    Ordinary callers are deliberately not allowed to overwrite the durable
    marker.  It is the only identity recovery can use to close an open
    Assistant step and classify pending/running tool outcomes honestly.
    """

    def __init__(self, record: RecoveredDriver):
        super().__init__(record.session_id, record.run_id, record.generation)
        self.record = record
