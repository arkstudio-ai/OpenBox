"""Permission system: rule evaluation, ask/reply for user authorization."""
import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Any, Literal

from pydantic import BaseModel, Field

from bus import bus
from bus.events import PERMISSION_ASKED, PERMISSION_GRANTED, PERMISSION_REPLIED
from core.identifier import generate_id
from core.log import create_logger
from core.wildcard import match as wildcard_match

log = create_logger("permission")

PermissionAction = Literal["once", "always", "reject"]


class Rule(BaseModel):
    permission: str
    pattern: str
    action: Literal["allow", "deny", "ask"]


class PermissionRequest(BaseModel):
    id: str
    user_id: str = "default"
    session_id: str
    tool: str
    input: dict[str, Any] = {}
    patterns: list[str] = []
    always: list[str] = []  # Patterns stored when the user clicks "always allow"; empty stores none
    metadata: dict[str, Any] = {}
    created_at: str = ""
    expires_at: str | None = None
    assistant: dict | None = None
    # Where an "always" reply is granted: the project and the kind of execution
    # space (agent.execution_space.execution_space_kind). Server-side only: left
    # out of the card and of the assistant's frozen request (its binding keeps
    # them), and carried between workers explicitly (``ask`` stores them with
    # the request in Redis).
    project_id: str | None = Field(default=None, exclude=True)
    execution_space_kind: str | None = Field(default=None, exclude=True)


Ruleset = list[Rule]


@dataclass
class PendingPermission:
    """A permission request waiting for user response."""
    request: PermissionRequest
    event: asyncio.Event = field(default_factory=asyncio.Event)
    result: PermissionAction | None = None
    error_message: str | None = None
    trace_context: dict | None = None


# State
_pending: dict[str, PendingPermission] = {}
# Remembered "always" replies by (user_id, project_id, execution_space_kind).
# A grant answers asks in its project and kind of execution space; an unset
# part matches any. Rows stored before grants carried a project or a kind keep
# them unset and are still honoured as they were (compatibility).
_approved: dict[tuple[str, str | None, str | None], Ruleset] = {}
_loaded_users: set[str] = set()


#: How long an unlinked request waits for its reply. Assistant-linked
#: requests carry their own durable expiry (assistant.permission_requests).
PERMISSION_REQUEST_TTL_SECONDS = 300

#: A stored reply outlives any wait for it; its wake-up message may be lost.
REPLY_TTL_SECONDS = 24 * 60 * 60


def _trace_permission(request: PermissionRequest, event_type: str, data: dict | None = None,
                      *, saved: dict | None = None) -> dict | None:
    """Enqueue a permission fact under the call that asked; no transaction, never raises."""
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
    }, context=context, event_id=f"{event_type}:{request.id}")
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


async def _persist_rule(
    user_id: str,
    rule: Rule,
    *,
    project_id: str | None = None,
    execution_space_kind: str | None = None,
    raise_on_error: bool = False,
) -> bool:
    """Persist a single permission rule to DB/FS, for one project and kind of execution space when given."""
    try:
        if _use_db():
            from db.repository.permission_repo import PgPermissionRepo
            repo = PgPermissionRepo()
            await repo.create_rule(
                user_id=user_id, id=generate_id(), project_id=project_id or None,
                execution_space_kind=execution_space_kind or None,
                permission=rule.permission, pattern=rule.pattern, action=rule.action,
            )
        else:
            from storage import storage
            existing = await storage.read(["permissions", user_id]) or []
            existing.append({"permission": rule.permission, "pattern": rule.pattern, "action": rule.action,
                             **({"project_id": project_id} if project_id else {}),
                             **({"execution_space_kind": execution_space_kind} if execution_space_kind else {})})
            await storage.write(["permissions", user_id], existing)
        return True
    except Exception as e:
        log.warning(f"Failed to persist permission rule: {e}")
        if raise_on_error:
            raise
        return False


def _cache_rule(user_id: str, rule: Rule, project_id: str | None = None,
                execution_space_kind: str | None = None) -> None:
    """Merge one persisted grant into this worker without duplicating it."""
    user_rules = _get_user_approved(user_id, project_id, execution_space_kind)
    if not any(existing == rule for existing in user_rules):
        user_rules.append(rule)


def _reply_scope(data: dict[str, Any]) -> tuple[str | None, str | None]:
    """The project and execution-space kind a reply's grants belong to; an unset part matches any."""
    return tuple(value if isinstance(value, str) and value else None
                 for value in (data.get("project_id"), data.get("execution_space_kind")))


def _rules_from_reply(data: dict[str, Any]) -> list[Rule]:
    """Validate the bounded rule projection carried between workers."""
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


def _apply_reply_data(pending: PendingPermission, data: dict[str, Any]) -> None:
    """Apply a local or Redis reply and synchronize this worker's grant cache."""
    action = data.get("action")
    pending.result = action if action in {"once", "always", "reject"} else None
    pending.error_message = data.get("message")
    if pending.result == "always":
        request = pending.request
        for rule in _rules_from_reply(data):
            _cache_rule(request.user_id, rule, request.project_id, request.execution_space_kind)


def _resolve_related_pending(pending: PendingPermission) -> None:
    """Apply session-scoped always/reject behavior on the waiting worker."""
    action = pending.result
    if action not in {"always", "reject"}:
        return
    for request_id, other in list(_pending.items()):
        if request_id == pending.request.id:
            continue
        # Linked approvals require their own durable decision; another card's
        # Always/Reject must not resolve an already waiting request implicitly.
        if pending.request.assistant or other.request.assistant:
            continue
        if (
            other.request.user_id != pending.request.user_id
            or other.request.session_id != pending.request.session_id
        ):
            continue
        if action == "always":
            # Each waiting request is answered by the grants of its own scope.
            user_rules = _rules_for(other.request.user_id, other.request.project_id,
                                    other.request.execution_space_kind)
            all_ok = all(
                evaluate(other.request.tool, pattern, user_rules).action == "allow"
                for pattern in other.request.patterns
            )
            if not all_ok:
                continue
            other.result = "always"
        else:
            other.result = "reject"
        _pending.pop(request_id, None)
        other.event.set()


async def _record_always_grant(
    user_id: str,
    request: PermissionRequest,
) -> list[Rule]:
    """Durably record an always reply, for the request's scope, before acknowledging it to any worker."""
    await load_persisted_rules(user_id)
    rules = [
        Rule(permission=request.tool, pattern=pattern, action="allow")
        for pattern in request.always
    ]
    scope = request.project_id, request.execution_space_kind
    existing = _get_user_approved(user_id, *scope)
    for rule in rules:
        if any(current == rule for current in existing):
            continue
        await _persist_rule(user_id, rule, project_id=scope[0], execution_space_kind=scope[1], raise_on_error=True)
        _cache_rule(user_id, rule, *scope)
    return rules


def _get_redis_client():
    """Get the Redis client from the bus module, if available."""
    return bus._redis_client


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


async def _wait_via_redis(request_id: str, pending: PendingPermission) -> None:
    """Wait for a permission reply via Pub/Sub plus a durable response key."""
    redis_client = _get_redis_client()
    channel_name = f"perm_reply:{request_id}"
    response_key = f"perm_resp:{request_id}"
    pubsub = redis_client.pubsub()
    await pubsub.subscribe(channel_name)
    try:
        while True:
            if pending.event.is_set():
                return
            try:
                durable = await redis_client.get(response_key)
            except Exception:
                durable = None
            if durable:
                try:
                    reply_data = json.loads(durable)
                    _apply_reply_data(pending, reply_data)
                    _resolve_related_pending(pending)
                    return
                except (json.JSONDecodeError, TypeError) as exc:
                    log.warning(f"Invalid durable permission reply: {exc}")
            message = await pubsub.get_message(
                ignore_subscribe_messages=True, timeout=1.0
            )
            if message is not None and message["type"] == "message":
                try:
                    reply_data = json.loads(message["data"])
                    _apply_reply_data(pending, reply_data)
                    _resolve_related_pending(pending)
                    return
                except (json.JSONDecodeError, KeyError, TypeError) as e:
                    log.warning(f"Invalid permission reply message: {e}")
            else:
                if await _read_recorded_reply(request_id, pending):
                    return
                await asyncio.sleep(0.01)
    finally:
        try:
            await pubsub.unsubscribe(channel_name)
            await pubsub.aclose()
        except Exception:
            pass


async def _read_recorded_reply(request_id: str, pending: PendingPermission) -> bool:
    """A stored reply survives loss of its Redis wake-up notification."""
    redis_client = _get_redis_client()
    if redis_client is None:
        return False
    try:
        raw = await redis_client.get(f"perm_reply:{request_id}")
        reply_data = json.loads(raw) if raw else None
    except Exception as e:
        log.debug(f"Stored permission reply unavailable: {type(e).__name__}")
        return False
    if not isinstance(reply_data, dict):
        return False
    # The stored reply names its request's owner and session, so no other
    # request can hand this waiter a decision.
    if (reply_data.get("user_id") != pending.request.user_id
            or reply_data.get("session_id") != pending.request.session_id):
        return False
    action = reply_data.get("action")
    if action not in {"once", "always", "reject"}:
        return False
    pending.result, pending.error_message = action, reply_data.get("message")
    return True


async def _push_waiting(request):
    """The person is being asked; a failing observer is logged and the wait goes on (``observe``)."""
    from agent.extensions import ApprovalWaiting, observe
    from question.runtime import current_run
    await observe(ApprovalWaiting(request, current_run.get()))


async def _push_resolved(request_id, user_id):
    """The wait ended, decided or not; a failing observer is logged (``observe``)."""
    from agent.extensions import ApprovalResolved, observe
    await observe(ApprovalResolved(request_id, user_id))


async def _wait_linked(pending):
    """A bound request waits on the durable decision of the product that bound it (``ApprovalInteraction.consume``)."""
    from agent.extensions import approval_application_failed, consume_approval
    while True:
        try:
            decision = await consume_approval(pending.request)
        except PermissionUnavailableError:
            raise
        except Exception as error:
            log.warning("Permission application deferred: %s", type(error).__name__)
            try:
                await approval_application_failed(pending.request)
            except Exception:
                pass
            decision = None
        if decision is not None:
            _apply_reply_data(pending, decision)
            _trace_permission(pending.request, "permission.resolved", {
                "decision": decision["action"], "source_kind": "user", "reply_id": decision["reply_id"],
                "command_id": decision["command_id"],
                "status": "denied" if decision["action"] == "reject" else "completed",
            }, saved=pending.trace_context)
            bus.publish(PERMISSION_REPLIED, {**decision, "id": pending.request.id,
                "userId": pending.request.user_id})
            return
        # Local wake hints only shorten the wait. Lost Redis keys, subscribe
        # races and other API workers cannot prevent authoritative SQL polling.
        pending.event.clear()
        try:
            await asyncio.wait_for(pending.event.wait(), timeout=1.0)
        except TimeoutError:
            pass


def _request_seconds_left(request: PermissionRequest) -> float:
    if request.expires_at is None:
        return PERMISSION_REQUEST_TTL_SECONDS
    return (datetime.fromisoformat(request.expires_at) - datetime.now(timezone.utc)).total_seconds()


async def _wait_legacy(pending: PendingPermission, redis_client) -> None:
    """Wait for an unlinked reply until the request expires."""
    deadline = asyncio.timeout(max(0, _request_seconds_left(pending.request)))
    try:
        async with deadline:
            await _push_waiting(pending.request)
            if redis_client is not None:
                try:
                    await _wait_via_redis(pending.request.id, pending)
                except Exception as e:
                    log.warning(f"Redis wait failed, falling back to local: {e}")
                else:
                    return
            await pending.event.wait()
    except TimeoutError as exc:
        if not deadline.expired():
            raise
        raise PermissionUnavailableError() from exc


async def ask(
    session_id: str,
    permission: str,
    patterns: list[str],
    input_data: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    config_rules: Ruleset | None = None,
    guard_rules: Ruleset | None = None,
    authority_rulesets: list[Ruleset] | tuple[Ruleset, ...] | None = None,
    authority_guard_rulesets: list[Ruleset] | tuple[Ruleset, ...] | None = None,
    always: list[str] | None = None,
    user_id: str = "default",
    allow_prompt: bool = True,
    project_id: str | None = None,
    execution_space_kind: str | None = None,
) -> None:
    """Check permission and block until authorized if needed.

    ``always`` is what an "always" reply remembers (the asked patterns when
    None, nothing when empty). ``project_id`` and ``execution_space_kind``
    are the scope it is remembered for, and the scope whose grants may
    answer this ask.

    Raises:
        PermissionDeniedError: If denied by rule
        PermissionRejectedError: If rejected by user
        PermissionUnavailableError: If the request expired
    """
    if input_data is None:
        input_data = {}
    if metadata is None:
        metadata = {}

    user_rules = _rules_for(user_id, project_id, execution_space_kind)
    planes = PermissionPlanes(config_rules or [], guard_rules or [], tuple(authority_rulesets or ()),
                              tuple(authority_guard_rulesets or ()))

    # Resolve the complete call before publishing a prompt. Trusted
    # config/Agent policy is authoritative: persisted user approvals may only
    # resolve an ``ask`` and can never turn a current deny into allow. Checking
    # every target first also prevents an early ask from skipping a later deny
    # in multi-file tools.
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

    if not needs_confirmation:
        return
    if not allow_prompt:
        raise PermissionApprovalRequiredError(permission)

    request_id = generate_id()
    created_at = datetime.now(timezone.utc)
    request = PermissionRequest(
        id=request_id,
        user_id=user_id,
        session_id=session_id,
        tool=permission,
        input=input_data,
        patterns=patterns,
        always=patterns if always is None else always,
        metadata=metadata,
        created_at=created_at.isoformat(),
        expires_at=(created_at + timedelta(seconds=PERMISSION_REQUEST_TTL_SECONDS)).isoformat(),
        project_id=project_id or None,
        execution_space_kind=execution_space_kind or None,
    )

    # A bound request comes back with the expiry frozen in its durable event
    # (ApprovalInteraction.register).
    from agent.extensions import register_approval
    request = await register_approval(request)
    request_id = request.id
    trace = _trace_permission(request, "permission.requested", {"source_kind": "user"})
    pending = PendingPermission(request=request, trace_context=trace)
    _pending[request_id] = pending
    redis_client = _get_redis_client()

    if redis_client is not None:
        try:
            await redis_client.setex(
                f"perm_req:{request_id}",
                PERMISSION_REQUEST_TTL_SECONDS,
                json.dumps({**request.model_dump(), "project_id": request.project_id,
                            "execution_space_kind": request.execution_space_kind, "trace_context": trace}),
            )
        except Exception as e:
            log.warning(f"Failed to store permission request in Redis: {e}")

    bus.publish(PERMISSION_ASKED, {**request.model_dump(), "userId": user_id})

    try:
        if request.assistant:
            # The durable decision decides expiry (``fresh``), not a local clock.
            await _push_waiting(request)
            await _wait_linked(pending)
        else:
            await _wait_legacy(pending, redis_client)
    finally:
        if pending.result is None:
            _trace_permission(request, "permission.expired", {
                "status": "cancelled", "reason": "wait_ended_without_reply",
            }, saved=trace)
            if request.assistant:
                from agent.extensions import close_approval
                try:
                    await close_approval(request)
                except Exception as error:
                    log.warning("Permission closure deferred: %s", type(error).__name__)
        await _push_resolved(request_id, user_id)
        _pending.pop(request_id, None)
        if redis_client is not None:
            try:
                await redis_client.delete(
                    f"perm_req:{request_id}",
                    f"perm_resp:{request_id}",
                )
            except Exception:
                pass

    if pending.result not in {"once", "always"}:
        if pending.error_message:
            raise PermissionCorrectedError(pending.error_message)
        raise PermissionRejectedError()


async def _consume_redis_request(redis_client, request_id: str, raw: str) -> str | None:
    """Claim one request after ownership validation, atomically when supported."""
    key = f"perm_req:{request_id}"
    getdel = getattr(redis_client, "getdel", None)
    if callable(getdel):
        return await getdel(key)
    # Compatibility for older/fake clients. Production Redis clients expose
    # GETDEL; this fallback preserves the legacy behavior without pretending it
    # is an atomic distributed claim.
    await redis_client.delete(key)
    return raw


async def reply(
    request_id: str,
    action: PermissionAction,
    message: str | None = None,
    user_id: str = "default",
    **reply_binding,
) -> dict | None:
    """Handle a reply, durably recording ``always`` before acknowledgement."""
    if action not in {"once", "always", "reject"}:
        raise ValueError("Invalid permission action")

    from agent.extensions import refuse_approval_reply, take_approval_reply
    receipt = await take_approval_reply(request_id, action, message, user_id, **reply_binding)
    if receipt is not None:
        return receipt

    redis_client = _get_redis_client()
    request_data = None
    raw_request = None
    if redis_client is not None:
        try:
            raw_request = await redis_client.get(f"perm_req:{request_id}")
            if raw_request:
                request_data = json.loads(raw_request)
        except Exception as exc:
            log.warning(f"Failed to read permission request from Redis: {exc}")

    # Do not consume either representation until the authenticated owner has
    # been checked. A wrong-user request must not be able to destroy the real
    # user's pending prompt.
    pending = _pending.get(request_id)
    owner_id = (
        pending.request.user_id
        if pending is not None
        else (request_data or {}).get("user_id")
    )
    if owner_id and owner_id != user_id:
        raise PermissionError("Permission request does not belong to current user")
    if pending is None and request_data is None:
        raise KeyError("Permission request not found")

    request = (
        pending.request
        if pending is not None
        else PermissionRequest.model_validate(request_data)
    )
    # A product refuses a reply it did not take over for a request it owns
    # (ApprovalInteraction.refuse_reply: a legacy request of a linked Task).
    await refuse_approval_reply(request)

    # Only unbound requests reach this point; bound ones were answered by
    # their product above or refused as legacy.
    if _request_seconds_left(request) <= 0:
        raise KeyError("Permission request expired")

    consumed_request = None
    if redis_client is not None and raw_request is not None:
        consumed_request = await _consume_redis_request(
            redis_client, request_id, raw_request
        )
        if consumed_request is None:
            raise KeyError("Permission request already replied")

    # Claim the in-process representation before the first persistence await.
    # Without this pop, two concurrent local Always clicks can both observe the
    # same PendingPermission and create duplicate durable grants.
    if pending is not None:
        _pending.pop(request_id, None)

    try:
        granted_rules = (
            await _record_always_grant(user_id, request)
            if action == "always"
            else []
        )
    except Exception:
        # Persistence failed before acknowledgement. Restore the distributed
        # request so the user may retry rather than silently degrading Always to
        # a one-shot approval. A restored request keeps its original expiry.
        ttl = ceil(_request_seconds_left(request))
        if redis_client is not None and consumed_request is not None and ttl > 0:
            try:
                await redis_client.setex(
                    f"perm_req:{request_id}", ttl, consumed_request
                )
            except Exception:
                pass
        if pending is not None and ttl > 0:
            _pending[request_id] = pending
        raise

    reply_data = {
        "action": action,
        "message": message,
        "user_id": user_id,
        "session_id": request.session_id,
        "project_id": request.project_id,
        "execution_space_kind": request.execution_space_kind,
        "granted_rules": [rule.model_dump() for rule in granted_rules],
    }
    reply_payload = json.dumps(reply_data)

    durable_delivery = False
    published_delivery = False
    if redis_client is not None:
        try:
            await redis_client.setex(
                f"perm_resp:{request_id}", 300, reply_payload
            )
            durable_delivery = True
        except Exception as exc:
            log.warning(f"Failed to store permission reply in Redis: {exc}")

    if pending is not None:
        _apply_reply_data(pending, reply_data)
        _resolve_related_pending(pending)
        pending.event.set()

    if redis_client is not None:
        try:
            await redis_client.setex(f"perm_reply:{request_id}", REPLY_TTL_SECONDS, reply_payload)
        except Exception as e:
            log.warning(f"Failed to store permission reply in Redis: {e}")
        try:
            await redis_client.publish(f"perm_reply:{request_id}", reply_payload)
            published_delivery = True
        except Exception as exc:
            log.warning(f"Failed to publish permission reply to Redis: {exc}")

    if pending is None and redis_client is not None and not (
        durable_delivery or published_delivery
    ):
        ttl = ceil(_request_seconds_left(request))
        if consumed_request is not None and ttl > 0:
            try:
                await redis_client.setex(
                    f"perm_req:{request_id}", ttl, consumed_request
                )
            except Exception:
                pass
        raise RuntimeError("Permission reply could not reach its waiting worker")

    # This global event removes the UI card and synchronizes warmed workers'
    # in-memory grant caches. Workers that were offline reload the durable rule.
    trace = pending.trace_context if pending else (request_data or {}).get("trace_context")
    _trace_permission(request, "permission.resolved", {
        "decision": action, "message": message, "source_kind": "user",
        "status": "denied" if action == "reject" else "completed",
    }, saved=trace)
    await _push_resolved(request_id, user_id)
    bus.publish(PERMISSION_REPLIED, {
        "userId": user_id,
        "id": request_id,
        "request_id": request_id,
        "session_id": request.session_id,
        "action": action,
        "project_id": request.project_id,
        "execution_space_kind": request.execution_space_kind,
        "granted_rules": reply_data["granted_rules"],
    })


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
    for rule in _rules_from_reply(data):
        _cache_rule(user_id, rule, *_reply_scope(data))


bus.subscribe(PERMISSION_GRANTED, _sync_grants_from_bus)


def list_pending(user_id: str | None = None) -> list[PermissionRequest]:
    """List all pending permission requests."""
    requests = [p.request for p in _pending.values()]
    if user_id is None:
        return requests
    return [r for r in requests if r.user_id == user_id]


class PermissionApprovalRequiredError(Exception):
    """A non-interactive permission check would need the ordinary approval flow."""


class PermissionDeniedError(Exception):
    def __init__(self, permission: str, pattern: str):
        super().__init__(f"Permission denied: {permission} for {pattern}")
        self.permission = permission
        self.pattern = pattern


class PermissionRejectedError(Exception):
    def __init__(self):
        super().__init__("The user rejected permission to use this tool call.")


class PermissionCorrectedError(Exception):
    def __init__(self, message: str):
        super().__init__(f"The user rejected with feedback: {message}")
        self.feedback = message


class PermissionUnavailableError(Exception):
    def __init__(self):
        super().__init__("The original permission request is no longer valid; no approval was applied.")
