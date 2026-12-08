"""Permission rules: evaluation, and the grants an "always" approval stores.

Asking the person is an approval card (``question.approvals``): a call whose
check ends in ``PermissionApprovalRequiredError`` files one, and an "always"
answer stores its rules here (``record_grant_locked``, ``remember_grant``).
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel

from bus import bus
from bus.events import PERMISSION_GRANTED
from core.identifier import generate_id
from core.log import create_logger
from core.wildcard import match as wildcard_match

log = create_logger("permission")


class Rule(BaseModel):
    permission: str
    pattern: str
    action: Literal["allow", "deny", "ask"]


class PermissionRequest(BaseModel):
    """One decision as the permission trajectory facts describe it."""
    id: str
    user_id: str = "default"
    session_id: str
    tool: str
    input: dict[str, Any] = {}
    patterns: list[str] = []
    created_at: str = ""


Ruleset = list[Rule]


# Remembered "always" replies by (user_id, project_id, execution_space_kind).
# A grant answers asks in its project and kind of execution space; an unset
# part matches any. Rows stored before grants carried a project or a kind keep
# them unset and are still honoured as they were (compatibility).
_approved: dict[tuple[str, str | None, str | None], Ruleset] = {}
_loaded_users: set[str] = set()


def _trace_permission(request: PermissionRequest, event_type: str, data: dict | None = None,
                      *, saved: dict | None = None, key: str | None = None) -> dict | None:
    """Enqueue a permission fact under the call that asked; no transaction, never raises.

    The fact's id is its type and request; ``key`` tells apart a fact the
    request may get again later (an approval card's wait ended, its card did not).
    """
    from agent.recording import current, emit, enabled, parse_identity, saved_identity as identity
    if not enabled(request.user_id):
        return None
    base = identity(saved)
    context = parse_identity(base) if base else current()
    if (context is None or context.user_id != request.user_id
            or (context.source_session_id or context.session_id) != request.session_id):
        return None
    emit(event_type, {
        "permission_id": request.id, "tool": request.tool,
        "requested_arguments": request.input, "patterns": request.patterns,
        "requested_at": request.created_at, "timing_source": "session_timestamps",
        **(data or {}),
    }, context=context, event_id=f"{event_type}:{request.id}" + (f":{key}" if key else ""))
    return context.to_dict()


def _trace_rule(session_id: str, user_id: str, permission: str, pattern: str,
                input_data: dict, action: str):
    from agent.recording import enabled
    if not enabled(user_id):
        return
    request = PermissionRequest(id=generate_id(), user_id=user_id, session_id=session_id,
                                tool=permission, input=input_data, patterns=[pattern],
                                created_at=datetime.now(timezone.utc).isoformat())
    context = _trace_permission(request, "permission.requested", {"source_kind": "policy"})
    _trace_permission(request, "permission.resolved", {
        "decision": action, "source_kind": "policy",
        "status": "completed" if action == "allow" else "denied",
    }, saved=context)


def _get_user_approved(user_id: str, project_id: str | None = None,
                       execution_space_kind: str | None = None) -> Ruleset:
    """The grants a user gave with exactly this scope (created empty if needed)."""
    return _approved.setdefault((user_id, project_id or None, execution_space_kind or None), [])


def _rules_for(user_id: str, project_id: str | None, execution_space_kind: str | None) -> Ruleset:
    """The grants that answer an ask in this project and kind, broadest scope first."""
    project_id, execution_space_kind = project_id or None, execution_space_kind or None
    scopes = dict.fromkeys([(None, None), (None, execution_space_kind),
                            (project_id, None), (project_id, execution_space_kind)])
    return [rule for project, kind in scopes for rule in _approved.get((user_id, project, kind), ())]


def _use_db() -> bool:
    try:
        from db.base import _engine
        return _engine is not None
    except ImportError:
        return False


async def load_persisted_rules(user_id: str = "default") -> None:
    """Load persisted permission rules from DB/FS into _approved[user_id]."""
    if user_id in _loaded_users:
        return
    _loaded_users.add(user_id)
    try:
        if _use_db():
            from db.repository.permission_repo import PgPermissionRepo
            repo = PgPermissionRepo()
            rows = await repo.list_rules(user_id)
            for row in rows:
                _get_user_approved(user_id, row.get("project_id"), row.get("execution_space_kind")).append(Rule(
                    permission=row["permission"],
                    pattern=row.get("pattern") or "*",
                    action=row.get("action") or "allow",
                ))
            if rows:
                log.info(f"Loaded {len(rows)} persisted permission rules for user {user_id}")
        else:
            from storage import storage
            data = await storage.read(["permissions", user_id])
            if data and isinstance(data, list):
                for item in data:
                    _get_user_approved(user_id, item.get("project_id"),
                                       item.get("execution_space_kind")).append(Rule.model_validate(item))
                log.info(f"Loaded {len(data)} persisted permission rules from FS")
    except Exception as e:
        log.warning(f"Failed to load persisted permissions: {e}")


def _cache_rule(user_id: str, rule: Rule, project_id: str | None = None,
                execution_space_kind: str | None = None) -> None:
    """Merge one persisted grant into this worker without duplicating it."""
    user_rules = _get_user_approved(user_id, project_id, execution_space_kind)
    if not any(existing == rule for existing in user_rules):
        user_rules.append(rule)


def _grant_scope(data: dict[str, Any]) -> tuple[str | None, str | None]:
    """The project and execution-space kind a grant event's rules belong to; an unset part matches any."""
    return tuple(value if isinstance(value, str) and value else None
                 for value in (data.get("project_id"), data.get("execution_space_kind")))


def _granted_rules(data: dict[str, Any]) -> list[Rule]:
    """The allow rules a grant event carries between workers, validated."""
    raw_rules = data.get("granted_rules") or []
    if not isinstance(raw_rules, list):
        return []
    rules: list[Rule] = []
    for raw in raw_rules:
        if not isinstance(raw, dict):
            continue
        try:
            rule = Rule.model_validate(raw)
        except Exception:
            continue
        if rule.action == "allow":
            rules.append(rule)
    return rules


def evaluate(permission: str, pattern: str, *rulesets: Ruleset) -> Rule:
    """Evaluate permission rules. Last-match-wins."""
    merged = []
    for rs in rulesets:
        merged.extend(rs)

    match = None
    for rule in merged:
        if wildcard_match(permission, rule.permission) and wildcard_match(pattern, rule.pattern):
            match = rule

    return match or Rule(permission=permission, pattern="*", action="ask")


def evaluate_guard(permission: str, pattern: str, ruleset: Ruleset) -> Rule:
    """Evaluate a deployment guard without treating no-match as an ask.

    Ordinary permission evaluation intentionally defaults to ``ask``. A guard
    is instead a restriction floor layered over the ordinary policy, so an
    unmatched guard must be neutral while an explicitly matched ``ask`` must
    remain visible even when a later Agent rule says ``allow``.
    """
    return evaluate(
        permission,
        pattern,
        [Rule(permission="*", pattern="*", action="allow"), *ruleset],
    )


@dataclass(frozen=True)
class PermissionPlanes:
    """Evaluate each authority independently; an allow in one cannot undo another's denial."""
    trusted: Ruleset
    guards: Ruleset = field(default_factory=list)
    inherited: tuple[Ruleset, ...] = ()
    inherited_guards: tuple[Ruleset, ...] = ()

    def decision(self, permission: str, target: str) -> Literal["guard_deny", "deny", "ask", "allow"]:
        guard_actions = [evaluate_guard(permission, target, plane).action
                         for plane in (self.guards, *self.inherited_guards) if plane]
        if "deny" in guard_actions:
            return "guard_deny"
        actions = [evaluate(permission, target, plane).action for plane in (self.trusted, *self.inherited)]
        if "deny" in actions:
            return "deny"
        return "ask" if "ask" in actions or "ask" in guard_actions else "allow"


CataloguePermissions = PermissionPlanes | Ruleset | None


def disabled_tools(tools: list[str], ruleset: Ruleset, permissions: dict[str, str] | None = None) -> set[str]:
    """Find tools that are denied by rules.

    ``permissions`` names the permission a tool's rules use when it is not the
    tool's id (the editing tools share ``edit``: ``PermissionSubjects.whole_tool``).
    """
    result = set()
    for tool in tools:
        permission = (permissions or {}).get(tool, tool)
        for rule in reversed(ruleset):
            if wildcard_match(permission, rule.permission):
                if rule.pattern == "*" and rule.action == "deny":
                    result.add(tool)
                break
    return result


async def check(
    session_id: str,
    permission: str,
    patterns: list[str],
    input_data: dict[str, Any] | None = None,
    config_rules: Ruleset | None = None,
    guard_rules: Ruleset | None = None,
    authority_rulesets: list[Ruleset] | tuple[Ruleset, ...] | None = None,
    authority_guard_rulesets: list[Ruleset] | tuple[Ruleset, ...] | None = None,
    user_id: str = "default",
    project_id: str | None = None,
    execution_space_kind: str | None = None,
) -> None:
    """Decide one permission for every target; return when all are allowed.

    Trusted config/Agent policy is authoritative: the person's stored grants
    of this project and kind of execution space (``project_id``,
    ``execution_space_kind``) may only answer an ``ask`` and never turn a
    current deny into allow. Every target is decided first, so an early ask
    never hides a later deny in a multi-file tool.

    Raises:
        PermissionDeniedError: a rule denies a target
        PermissionApprovalRequiredError: the person has to approve (an approval card)
    """
    input_data = input_data or {}
    user_rules = _rules_for(user_id, project_id, execution_space_kind)
    planes = PermissionPlanes(config_rules or [], guard_rules or [], tuple(authority_rulesets or ()),
                              tuple(authority_guard_rulesets or ()))
    needs_confirmation = False
    for pattern in patterns:
        decision = planes.decision(permission, pattern)
        if decision in {"deny", "guard_deny"}:
            _trace_rule(session_id, user_id, permission, pattern, input_data, "deny")
            raise PermissionDeniedError(permission, pattern)
        if decision == "allow":
            _trace_rule(session_id, user_id, permission, pattern, input_data, "allow")
            continue
        user_rule = evaluate(permission, pattern, user_rules)
        if user_rule.action == "deny":
            _trace_rule(session_id, user_id, permission, pattern, input_data, "deny")
            raise PermissionDeniedError(permission, pattern)
        if user_rule.action == "allow":
            _trace_rule(session_id, user_id, permission, pattern, input_data, "allow")
            continue
        needs_confirmation = True
    if needs_confirmation:
        raise PermissionApprovalRequiredError(permission)


async def record_grant_locked(db, user_id: str, rules: list[Rule], project_id: str | None,
                              execution_space_kind: str | None) -> list[Rule]:
    """Store an "always" answer's rules in the caller's transaction; the rules it granted.

    A rule already stored with the same scope is not stored twice. The caller
    merges the result into the caches once it commits (``remember_grant``).
    """
    from sqlalchemy import select
    from db.models.permission import PermissionRule
    scope = (PermissionRule.project_id.is_(None) if not project_id else PermissionRule.project_id == project_id,
             PermissionRule.execution_space_kind.is_(None) if not execution_space_kind
             else PermissionRule.execution_space_kind == execution_space_kind)
    stored = set((await db.execute(select(PermissionRule.permission, PermissionRule.pattern).where(
        PermissionRule.user_id == user_id, PermissionRule.action == "allow", *scope))).all())
    now = datetime.now(timezone.utc)
    for rule in rules:
        if (rule.permission, rule.pattern) not in stored:
            stored.add((rule.permission, rule.pattern))
            db.add(PermissionRule(id=generate_id(), user_id=user_id, project_id=project_id or None,
                                  execution_space_kind=execution_space_kind or None, permission=rule.permission,
                                  pattern=rule.pattern, action=rule.action, created_at=now))
    return rules


def remember_grant(user_id: str, rules: list[Rule], project_id: str | None,
                   execution_space_kind: str | None) -> None:
    """After the grant committed: cache it here, and tell every other worker (``permission.granted``)."""
    for rule in rules:
        _cache_rule(user_id, rule, project_id, execution_space_kind)
    bus.publish(PERMISSION_GRANTED, {"userId": user_id, "project_id": project_id,
                                     "execution_space_kind": execution_space_kind,
                                     "granted_rules": [rule.model_dump() for rule in rules]})


def _sync_grants_from_bus(event: dict[str, Any]) -> None:
    """Keep already-warm worker caches coherent with durable Always replies."""
    data = event.get("data") or {}
    user_id = data.get("userId") or data.get("user_id")
    if not isinstance(user_id, str) or not user_id:
        return
    for rule in _granted_rules(data):
        _cache_rule(user_id, rule, *_grant_scope(data))


bus.subscribe(PERMISSION_GRANTED, _sync_grants_from_bus)


class PermissionApprovalRequiredError(Exception):
    """The call needs the person's approval (``question.approvals``)."""


class PermissionDeniedError(Exception):
    def __init__(self, permission: str, pattern: str):
        super().__init__(f"Permission denied: {permission} for {pattern}")
        self.permission = permission
        self.pattern = pattern


class PermissionRejectedError(Exception):
    def __init__(self):
        super().__init__("The user rejected permission to use this tool call.")


class PermissionUnavailableError(Exception):
    def __init__(self):
        super().__init__("The original permission request is no longer valid; no approval was applied.")
