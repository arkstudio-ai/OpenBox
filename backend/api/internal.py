"""Loopback-facing infrastructure callbacks."""
from __future__ import annotations

import hmac
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from auth.mobile import validate_claims
from core.config import get_config
from core.log import create_logger
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.user import User
from db.repository.cloud_desktop_repo import cloud_desktop_repo
from trajectory.audience import SessionAudienceQuery
from trajectory.config import admin_enabled

log = create_logger("api.internal")

router = APIRouter(prefix="/api/internal", tags=["internal"], include_in_schema=False)


@router.get("/tunnel-keys", response_class=PlainTextResponse)
async def tunnel_keys(
    fingerprint: str = Query(min_length=8, max_length=128),
    x_internal_token: str = Header(default=""),
):
    expected = get_config().internal_api_token
    if not expected or not hmac.compare_digest(x_internal_token, expected):
        return PlainTextResponse("", status_code=403)
    record = await cloud_desktop_repo.get_by_fingerprint(fingerprint)
    if (
        not record
        or record.get("tunnel_state") == "revoked"
        or not record.get("tunnel_pubkey")
        or not record.get("tunnel_port")
        or not record.get("tunnel_bind")
    ):
        return PlainTextResponse("")
    options = (
        'restrict,port-forwarding,'
        f'permitlisten="{record["tunnel_bind"]}:{record["tunnel_port"]}"'
    )
    return PlainTextResponse(f'{options} {record["tunnel_pubkey"]}\n')


def internal_token(x_internal_token: str = Header(default="")) -> None:
    """The tunnel-keys guard: X-Internal-Token must equal INTERNAL_API_TOKEN, which must be set.

    As a dependency it runs before body validation, so an unauthenticated
    caller learns nothing about the request schema.
    """
    expected = get_config().internal_api_token
    if not expected or not hmac.compare_digest(x_internal_token.encode(), expected.encode()):
        raise HTTPException(status_code=403)


# -- Trajectory worker callbacks (SPEC §8.12) --

TRAJECTORY_AUDIT_ACTIONS = frozenset({
    "admin.trajectory.list", "admin.trajectory.view", "admin.trajectory.payload",
    "admin.trajectory.payload_link", "admin.trajectory.export", "admin.trajectory.download", "trajectory.subscribe",
    # Lite view reads (4bb0d546:docs/SESSION_TRAJECTORY_LITE_PLAN.md §6.3).
    "admin.trajectory.lite_users", "admin.trajectory.lite_turns", "admin.trajectory.lite_turn",
    "admin.trajectory.lite_replay",
})


class TrajectoryViewerQuery(BaseModel):
    user_id: str = Field(min_length=1, max_length=64)
    client: str | None = Field(default=None, max_length=32)
    sid: str | None = Field(default=None, max_length=128)
    # Correlation only: the worker checks the token blacklist it shares with the backend.
    jti: str | None = Field(default=None, max_length=128)


class TrajectoryAudienceQuery(SessionAudienceQuery):
    user_id: str = Field(min_length=1, max_length=64)


async def trajectory_session_audience(query: TrajectoryAudienceQuery) -> dict:
    """Fresh business authority, including private descendants in a root trace.

    Platform admins retain ordinary workspace diagnostics. Private sessions
    additionally require the current owner and active workspace membership;
    delayed trace metadata cannot widen that audience or transfer old content
    to a new owner. A mixed trace is unavailable unless all private sources
    remain readable. This grants no execution or mutation authority.
    """
    from sqlalchemy import String, column, exists, or_, values
    from sqlalchemy.orm import aliased
    from db.models.session import Session
    from session.policy import readable_session

    # v2 certifies recorded source bindings as well as today's descendants.
    # A new worker must reject v1 replies from a backend that ignores sources.
    response = {"version": 2, "user_id": query.user_id, "allowed": []}
    if not query.targets or not admin_enabled(query.user_id):
        return response
    ids = [target.session_id for target in query.targets]
    family = select(Session.id.label("root_id"), Session.id.label("session_id")).where(
        Session.id.in_(ids)).cte("trace_audience_family", recursive=True)
    child = aliased(Session)
    # UNION, rather than UNION ALL, also terminates a corrupt cyclic ancestry.
    family = family.union(select(family.c.root_id, child.id).join(child, child.parent_id == family.c.session_id))
    source = aliased(Session)
    # Owner-only kinds (agent.extensions.SessionKindPolicy.owner_only) are private whatever their visibility.
    from agent.extensions import owner_only_kinds
    private_kinds = owner_only_kinds()
    private = or_(source.visibility != "workspace", *(source.kind == kind for kind in private_kinds))
    unreadable_source = exists(select(family.c.session_id).join(source, source.id == family.c.session_id).where(
        family.c.root_id == Session.id, private,
        ~readable_session(query.user_id, source.workspace_id, source))).correlate(Session)
    administrator = exists(select(User.id).where(User.id == query.user_id, User.role == "admin",
        User.is_active.is_(True), User.is_deleted.is_(False)))
    recorded = [(target.session_id, source.session_id, source.user_id, source.workspace_id)
                for target in query.targets for source in target.sources]
    recorded_allowed = True
    if recorded:
        bindings = values(column("root_id", String(64)), column("source_id", String(64)),
            column("user_id", String(64)), column("workspace_id", String(64))).data(recorded).cte("recorded_sources")
        original = aliased(Session)
        current_source = exists(select(original.id).where(original.id == bindings.c.source_id,
            original.user_id == bindings.c.user_id,
            original.workspace_id.is_not_distinct_from(bindings.c.workspace_id),
            original.is_deleted.is_(False),
            or_(~or_(original.visibility != "workspace", *(original.kind == kind for kind in private_kinds)),
                readable_session(query.user_id, original.workspace_id, original)))).correlate(bindings)
        recorded_allowed = ~exists(select(bindings.c.source_id).where(
            bindings.c.root_id == Session.id, ~current_source)).correlate(Session)
    async with get_db_session() as db:
        rows = (await db.execute(select(Session.id, Session.user_id, Session.workspace_id).where(
            Session.id.in_(ids), Session.is_deleted.is_(False), administrator, ~unreadable_source,
            recorded_allowed))).all()
    current = {(row.id, row.user_id, row.workspace_id) for row in rows}
    response["allowed"] = list(dict.fromkeys(target.session_id for target in query.targets
        if (target.session_id, target.user_id, target.workspace_id) in current))
    return response


@router.post("/trajectory/session-audience", dependencies=[Depends(internal_token)])
async def trajectory_audience(query: TrajectoryAudienceQuery) -> dict:
    return await trajectory_session_audience(query)


async def trajectory_viewer_facts(user_id: str, *, client: str | None, sid: str | None) -> dict:
    """Authority facts the trajectory worker cannot read itself.

    ``mobile_session_valid`` applies the rules of ``auth.mobile.validate_claims``
    to the token's client and mobile session; ``admin_enabled`` is the
    TRAJECTORY_ADMIN_* allowlist of this backend.
    """
    async with get_db_session() as db:
        user = await db.get(User, user_id)
        facts = {"user_id": user_id, "role": user.role if user is not None else None,
                 "is_active": bool(user is not None and user.is_active),
                 "is_deleted": bool(user is None or user.is_deleted)}
    try:
        await validate_claims({"sub": user_id, "client": client, "sid": sid})
        mobile_session_valid = True
    except HTTPException:
        mobile_session_valid = False
    return {**facts, "mobile_session_valid": mobile_session_valid, "admin_enabled": admin_enabled(user_id)}


@router.post("/trajectory/viewer", dependencies=[Depends(internal_token)])
async def trajectory_viewer(query: TrajectoryViewerQuery) -> dict:
    return await trajectory_viewer_facts(query.user_id, client=query.client, sid=query.sid)


def _clip(value: str | None, width: int) -> str | None:
    return value[:width] if isinstance(value, str) else value


class TrajectoryAuditEntry(BaseModel):
    """One worker audit fact; ``id`` becomes the ``audit_logs`` id, so redelivery is harmless."""
    id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    workspace_id: str | None = Field(default=None, max_length=64)
    action: str
    resource_type: str | None = None
    resource_id: str | None = None
    details: dict | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    created_at: datetime

    @field_validator("action")
    @classmethod
    def known_action(cls, value: str) -> str:
        if value not in TRAJECTORY_AUDIT_ACTIONS:
            raise ValueError("Unsupported trajectory audit action")
        return value

    @model_validator(mode="after")
    def fit_columns(self) -> TrajectoryAuditEntry:
        # Oversized request metadata is truncated, never a reason to lose the fact.
        self.resource_type = _clip(self.resource_type, 32)
        self.resource_id = _clip(self.resource_id, 128)
        self.ip_address = _clip(self.ip_address, 45)
        self.user_agent = _clip(self.user_agent, 512)
        if self.created_at.tzinfo is None:
            self.created_at = self.created_at.replace(tzinfo=timezone.utc)
        return self


class TrajectoryAuditBatch(BaseModel):
    entries: list[TrajectoryAuditEntry] = Field(max_length=500)


async def _insert_audit(entries: list[TrajectoryAuditEntry]) -> int:
    async with get_db_session() as db:
        existing = set((await db.scalars(select(AuditLog.id).where(
            AuditLog.id.in_([entry.id for entry in entries])))).all())
        written = 0
        for entry in entries:
            if entry.id in existing:
                continue
            existing.add(entry.id)
            db.add(AuditLog(id=entry.id, user_id=entry.user_id, workspace_id=entry.workspace_id,
                            action=entry.action, resource_type=entry.resource_type,
                            resource_id=entry.resource_id, details=entry.details,
                            ip_address=entry.ip_address, user_agent=entry.user_agent,
                            created_at=entry.created_at))
            written += 1
    return written


async def write_trajectory_audit(entries: list[TrajectoryAuditEntry]) -> int:
    """Write delivered worker audit facts once each; returns the number of new rows."""
    if not entries:
        return 0
    try:
        return await _insert_audit(entries)
    except IntegrityError:
        # An entry the database refuses (an actor that no longer exists) must
        # not keep the rest of its batch out of the audit log.
        written = 0
        for entry in entries:
            try:
                written += await _insert_audit([entry])
            except IntegrityError:
                log.warning("Dropped trajectory audit entry id=%s action=%s", entry.id, entry.action)
        return written


@router.post("/trajectory/audit", dependencies=[Depends(internal_token)])
async def trajectory_audit(batch: TrajectoryAuditBatch) -> dict:
    written = await write_trajectory_audit(batch.entries)
    return {"accepted": len(batch.entries), "written": written}


# -- Lite trajectory view (4bb0d546:docs/SESSION_TRAJECTORY_LITE_PLAN.md §14): credits per turn, failed-turn alerts --

class TrajectoryUsageWindow(BaseModel):
    key: str = Field(min_length=1, max_length=128)
    session_id: str | None = Field(default=None, min_length=1, max_length=64)
    user_id: str | None = Field(default=None, min_length=1, max_length=64)
    from_at: datetime
    to_at: datetime

    @model_validator(mode="after")
    def one_scope(self) -> "TrajectoryUsageWindow":
        if bool(self.session_id) == bool(self.user_id):
            raise ValueError("A usage window names a session or a user")
        if self.to_at < self.from_at:
            raise ValueError("A usage window ends after it starts")
        return self


class TrajectoryUsageQuery(BaseModel):
    windows: list[TrajectoryUsageWindow] = Field(max_length=200)
    # Also answer what each window's credits were charged for, by usage kind.
    breakdown: bool = False

    @model_validator(mode="after")
    def unique_keys(self) -> "TrajectoryUsageQuery":
        if len({window.key for window in self.windows}) != len(self.windows):
            raise ValueError("Usage window keys must be unique")
        return self


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def trajectory_turn_usage(query: TrajectoryUsageQuery) -> dict:
    """Video credits charged inside each window.

    A turn's window is its session between the turn's start and end; a user's
    window is everything of theirs in a period. Media charges carry no message
    id, so time is the only join the trace side can offer. Windows without a
    single charged row answer null, not 0: the lite view then says "未计费".
    With ``breakdown`` the answer also carries, per window that was charged,
    the same total split by ``usage_events.kind`` (largest first).
    """
    from decimal import Decimal
    from billing.denomination import video_ratio
    from billing.meter import VIDEO
    from db.models.billing import UsageEvent
    result: dict[str, str | None] = {window.key: None for window in query.windows}
    parts: dict[str, dict[str, list]] = {}
    if not query.windows:
        return {"credits": result, "breakdown": {}} if query.breakdown else {"credits": result}
    by_session = [w for w in query.windows if w.session_id]
    by_user = [w for w in query.windows if w.user_id]
    async with get_db_session() as db:
        for windows, column in ((by_session, UsageEvent.session_id), (by_user, UsageEvent.user_id)):
            if not windows:
                continue
            scopes = {w.session_id or w.user_id for w in windows}
            start = min(_utc(w.from_at) for w in windows)
            end = max(_utc(w.to_at) for w in windows)
            rows = (await db.execute(select(column, UsageEvent.created_at, UsageEvent.credits, UsageEvent.kind, UsageEvent.credits_per_cny).where(
                column.in_(scopes), UsageEvent.meter == VIDEO, UsageEvent.status == "charged", UsageEvent.credits.is_not(None),
                UsageEvent.created_at >= start, UsageEvent.created_at <= end))).all()
            totals: dict[str, Decimal] = {}
            ratio = video_ratio()
            for scope, created_at, credits, kind, event_ratio in rows:
                credits = Decimal(credits) * ratio / event_ratio
                moment = _utc(created_at)
                for w in windows:
                    if (w.session_id or w.user_id) == scope and _utc(w.from_at) <= moment <= _utc(w.to_at):
                        totals[w.key] = totals.get(w.key, Decimal(0)) + Decimal(credits)
                        part = parts.setdefault(w.key, {}).setdefault(kind, [Decimal(0), 0])
                        part[0] += Decimal(credits)
                        part[1] += 1
            for key, total in totals.items():
                result[key] = format(total.normalize(), "f")
    if not query.breakdown:
        return {"credits": result}
    return {"credits": result, "breakdown": {
        key: [{"kind": kind, "credits": format(total.normalize(), "f"), "count": count}
              for kind, (total, count) in sorted(kinds.items(), key=lambda item: (-item[1][0], item[0]))]
        for key, kinds in parts.items()}}


@router.post("/trajectory/usage", dependencies=[Depends(internal_token)])
async def trajectory_usage(query: TrajectoryUsageQuery) -> dict:
    return await trajectory_turn_usage(query)


class TrajectoryTurnAlert(BaseModel):
    turn_id: str = Field(min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=64)
    user_id: str = Field(min_length=1, max_length=64)
    workspace_id: str | None = Field(default=None, max_length=64)
    username: str | None = Field(default=None, max_length=128)
    session_title: str | None = Field(default=None, max_length=255)
    reason: str | None = Field(default=None, max_length=500)
    started_at: datetime | None = None


class TrajectoryAlertBatch(BaseModel):
    turns: list[TrajectoryTurnAlert] = Field(max_length=100)


async def trajectory_turn_alerts(batch: TrajectoryAlertBatch) -> dict:
    """One inbox row per platform admin per failed turn; idempotent on (admin, turn).

    No tool output, model text or error detail enters the notice: the body
    names the user and the session, the link opens the lite turn page.
    """
    from notifications.inbox import add_inbox
    from notifications.templates import compact, render_template
    if not batch.turns:
        return {"alerted": 0, "admins": 0}
    written = 0
    async with get_db_session() as db:
        admins = list((await db.execute(select(User.id).where(
            User.role == "admin", User.is_active.is_(True), User.is_deleted.is_(False)))).scalars())
        for turn in batch.turns:
            who = turn.username or turn.user_id
            what = turn.session_title or "未命名会话"
            title, body = render_template("trajectory_turn_failed", compact(f"{who} · {what}", 60))
            link = {"kind": "admin_trajectory_turn", "userId": turn.user_id, "sessionId": turn.session_id,
                    "turnId": turn.turn_id}
            for admin_id in admins:
                await add_inbox(db, user_id=admin_id, workspace_id=None, kind="trajectory_turn_failed",
                                title=title, body=body, link=link, source_key=f"trajectory:{turn.turn_id}:failed")
                written += 1
        await db.commit()
    return {"alerted": written, "admins": len(admins)}


@router.post("/trajectory/alerts", dependencies=[Depends(internal_token)])
async def trajectory_alerts(batch: TrajectoryAlertBatch) -> dict:
    return await trajectory_turn_alerts(batch)
