"""Resolve session kinds, history guards and auxiliary context."""
from __future__ import annotations

from typing import Any
from .contracts import PLAIN_SESSION_KIND, SessionKindPolicy, ToolRestriction
from .registry import dispatcher, extensions


# ---------------------------------------------------------------------------
# Session kinds, session creation and tool restrictions: the kernel's lookups.
# A policy's exception always reaches the caller unchanged.
# ---------------------------------------------------------------------------


@dispatcher("propagate")
def session_kind(subject: Any) -> SessionKindPolicy:
    """The policy of a kind (a ``Session.kind`` value, or anything with ``.kind``); plain when unregistered."""
    kind = subject if isinstance(subject, str) or subject is None else getattr(subject, "kind", None)
    return extensions().session_kinds.get(kind or "normal", PLAIN_SESSION_KIND)


@dispatcher("propagate")
def agent_session_kind(agent_name: str | None) -> SessionKindPolicy | None:
    """The registered kind that binds this agent, or None."""
    if not agent_name:
        return None
    for policy in extensions().session_kinds.values():
        if policy.bound_agent == agent_name:
            return policy
    return None


@dispatcher("propagate")
def reserved_agents() -> frozenset[str]:
    """Agents bound to a registered kind: no session of another kind runs them."""
    return frozenset(policy.bound_agent for policy in extensions().session_kinds.values()
                     if policy.bound_agent is not None)


@dispatcher("propagate")
def owner_only_kinds() -> tuple[str, ...]:
    """Kinds only their owner ever sees, in registration order."""
    return tuple(kind for kind, policy in extensions().session_kinds.items() if policy.owner_only)


@dispatcher("propagate")
def reserved_tools(kind: str | None) -> frozenset[str]:
    """Tool ids reserved to registered kinds other than ``kind``."""
    reserved: frozenset[str] = frozenset()
    for other, policy in extensions().session_kinds.items():
        if other != (kind or "normal"):
            reserved |= policy.reserved_tools
    return reserved


@dispatcher("propagate")
def guard_history_part(part: dict, *, projected_kind: str | None = None) -> dict:
    """A request's copy of a history part after every kind's guard.

    ``projected_kind``: the kind whose step view projected this history; only
    that kind's guard sees it as ``verified``.
    """
    for kind, policy in extensions().session_kinds.items():
        part = policy.guard_history_part(part, verified=projected_kind == kind)
    return part


@dispatcher("propagate")
async def session_created_locked(db, row, *, source_session_id: str | None = None) -> None:
    """Every session creation participant, in registration order, inside the caller's transaction."""
    for participant in extensions().session_creations:
        await participant.created_locked(db, row, source_session_id=source_session_id)


@dispatcher("propagate")
def tool_restrictions() -> tuple[ToolRestriction, ...]:
    return extensions().tool_restrictions


@dispatcher("propagate")
async def suggestion_context(user_id: str) -> list[str]:
    """Every auxiliary context's text for next-step suggestions, in registration order."""
    parts = []
    for context in extensions().auxiliary_contexts:
        text = await context.suggestions(user_id)
        if text:
            parts.append(text)
    return parts


@dispatcher("propagate")
def reaction_reasons() -> frozenset[str]:
    return extensions().reaction_reasons


@dispatcher("propagate")
def evidence_kinds() -> frozenset[str]:
    """Agent event kinds products registered as evidence only (the event fold skips them)."""
    return extensions().evidence_kinds
