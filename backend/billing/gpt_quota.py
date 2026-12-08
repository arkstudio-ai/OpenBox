"""Admission and display for the workspace's GPT quota."""
from collections import OrderedDict
from dataclasses import dataclass
from contextvars import ContextVar, Token
from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.meter import GPT
from billing.plans import plan_catalog, subscription_gpt_allowance
from billing.service import BillingError, billing_mode
from billing.subscriptions import CHINA, active_subscription, allowance_period
from core.ui_language import DEFAULT, ui_language_for
from db.models.billing import BillingSubscription, UsageEvent
from db.models.workspace import Workspace


# Bound only by the fenced agent runner or an independent operation. A
# background task for another session or workspace cannot borrow the decision.
admitted_scope: ContextVar[tuple[str, str] | None] = ContextVar("gpt_quota_scope", default=None)


_EXHAUSTED = {
    "zh-CN": ("GPT 额度已用完。", "北京时间 {reset} 恢复。"),
    "en-US": ("Your GPT quota has been used up.", "It resets at {reset} Beijing time."),
    "vi-VN": ("Bạn đã dùng hết hạn mức GPT.", "Hạn mức đặt lại lúc {reset} theo giờ Bắc Kinh."),
}


class GPTQuotaExceeded(BillingError):
    def __init__(self, reset_at: datetime | None, language: str):
        message, reset = _EXHAUSTED.get(language, _EXHAUSTED[DEFAULT])
        if reset_at is not None:
            message += " " + reset.format(reset=reset_at.astimezone(CHINA).strftime("%Y-%m-%d %H:%M"))
        super().__init__("GPT_QUOTA_EXHAUSTED", message)
        self.reset_at = reset_at.isoformat() if reset_at is not None else None
        self.public_details = {"reset_at": self.reset_at}


@dataclass(frozen=True)
class GPTQuota:
    limit: Decimal
    used: Decimal = Decimal(0)
    reset_at: datetime | None = None
    #: Creative team workspace: usage is still counted, nothing is refused.
    unlimited: bool = False

    def public(self) -> dict:
        if self.unlimited:
            return {"used_percent": 0, "reset_at": None, "unlimited": True}
        return {
            "used_percent": min(100, int(self.used * 100 / self.limit)) if self.limit > 0 else 100,
            "reset_at": self.reset_at,
        }

    async def require_available(self, user_id: str | None) -> None:
        if not self.unlimited and self.used >= self.limit:
            raise GPTQuotaExceeded(self.reset_at, await ui_language_for(user_id))


async def quota_for_workspace(db: AsyncSession, workspace_id: str, at: datetime) -> GPTQuota:
    return (await quotas_for_workspaces(db, [workspace_id], at))[workspace_id]


async def quotas_for_workspaces(db: AsyncSession, workspace_ids: list[str], at: datetime) -> dict[str, GPTQuota]:
    from billing.completion_reward import eligible_personal_workspace, rewarded_workspaces

    quotas = {workspace_id: GPTQuota(Decimal(0)) for workspace_id in workspace_ids}
    if not quotas:
        return quotas
    active_term = select(BillingSubscription.id).where(
        BillingSubscription.workspace_id == Workspace.id, BillingSubscription.starts_at <= at,
        BillingSubscription.ends_at > at,
        or_(BillingSubscription.cancelled_at.is_(None), BillingSubscription.cancelled_at > at),
    ).order_by(BillingSubscription.starts_at.desc()).limit(1).correlate(Workspace).scalar_subquery()
    rows = (await db.execute(select(Workspace, BillingSubscription).outerjoin(
        BillingSubscription, BillingSubscription.id == active_term,
    ).where(Workspace.id.in_(workspace_ids)))).all()
    catalog = plan_catalog()
    free = catalog.plan("free")
    rewarded = await rewarded_workspaces(db, [
        workspace.id for workspace, term in rows if term is None and eligible_personal_workspace(workspace)
    ]) if free.gpt_completed_lifetime_allowance is not None else set()
    week_start, week_reset = allowance_period(at, "weekly")
    windows = []
    for workspace, term in rows:
        if term is not None:
            limit = subscription_gpt_allowance(term.plan)
            start, reset = week_start, week_reset
        elif eligible_personal_workspace(workspace):
            limit = free.gpt_completed_lifetime_allowance if workspace.id in rewarded else free.gpt_lifetime_allowance
            start, reset = workspace.created_at, None
        else:
            continue
        quotas[workspace.id] = GPTQuota(limit, reset_at=reset)
        if limit:
            scope = [UsageEvent.workspace_id == workspace.id, UsageEvent.created_at >= start]
            if reset is not None:
                scope.append(UsageEvent.created_at < reset)
            windows.append(and_(*scope))
    if windows:
        rows = await db.execute(select(UsageEvent.workspace_id, func.coalesce(func.sum(UsageEvent.credits), 0))
            .where(UsageEvent.meter == GPT, UsageEvent.status.in_(("charged", "shadow")), or_(*windows))
            .group_by(UsageEvent.workspace_id))
        for workspace_id, used in rows:
            quota = quotas[workspace_id]
            quotas[workspace_id] = GPTQuota(quota.limit, used, quota.reset_at)
    from billing.creative_team import creative_team_workspaces
    for workspace_id in await creative_team_workspaces(db, workspace_ids):
        quota = quotas[workspace_id]
        quotas[workspace_id] = GPTQuota(quota.limit, quota.used, quota.reset_at, unlimited=True)
    return quotas


# Runs of this process whose turn was admitted, so a turn's later steps and
# calls skip the owner lookup. Keyed by (session, run): a regenerate or a new
# turn gets a new run and is admitted again.
_admitted_runs: OrderedDict[tuple[str, str], None] = OrderedDict()
_ADMITTED_RUNS_KEPT = 4096


def _run_key(session_id: str | None) -> tuple[str, str] | None:
    from agent.driver import current_lease

    lease = current_lease() if session_id else None
    return (session_id, lease.run_id) if lease is not None and lease.session_id == session_id else None


def _remember_run(run: tuple[str, str] | None) -> None:
    if run is None:
        return
    _admitted_runs[run] = None
    _admitted_runs.move_to_end(run)
    while len(_admitted_runs) > _ADMITTED_RUNS_KEPT:
        _admitted_runs.popitem(last=False)


async def _turn_owner(db: AsyncSession, message_id: str, user_id: str, workspace_id: str):
    """The user message that started the turn ``message_id`` (an assistant step or its prompt) belongs to."""
    from db.models.message import Message

    message = await db.get(Message, message_id)
    if message is None or message.user_id != user_id:
        return None
    if message.role == "assistant":
        if not message.parent_id:
            return None
        message_id = message.parent_id
    return await quota_turn_message(db, message_id, user_id, workspace_id)


async def require_gpt_start(db: AsyncSession, session_id: str | None, workspace_id: str,
                            user_id: str, at: datetime, *, message_id: str | None = None) -> None:
    """Admit one GPT call. ``UsageMeter.start`` calls it under the workspace balance lock.

    A refund in progress refuses every call. The quota itself is checked once
    per user turn: the turn's initiating message records the admission
    (``Message.gpt_quota_admitted_at``), so the rest of the turn, its recovery
    after a restart and its child tasks finish even if the quota runs out
    meanwhile. Calls outside any turn are checked every time.
    """
    subscription = await active_subscription(db, workspace_id, at)
    if subscription is not None:
        from billing.refunds import require_gpt_entitlement

        await require_gpt_entitlement(db, subscription)
    if admitted_scope.get() == (session_id, workspace_id):
        return
    run = _run_key(session_id)
    if run in _admitted_runs:
        return
    owner = await _turn_owner(db, message_id, user_id, workspace_id) if message_id else None
    if owner is None or owner.gpt_quota_admitted_at is None:
        quota = await quota_for_workspace(db, workspace_id, at)
        await quota.require_available(user_id)
        if owner is None:
            return
        owner.gpt_quota_admitted_at = at.replace(tzinfo=None)
    _remember_run(run)


async def forget_turn_admission(session_id: str, user_id: str, message_id: str) -> None:
    """Make a regenerated turn pass the quota again.

    Regenerate is an explicit new attempt, even though the retained user
    message and its resumable lineage are reused. The regenerate route calls
    this after the replaced messages were deleted and before its run starts.
    """
    from db.base import get_db_session
    from db.models.session import Session

    async with get_db_session() as db:
        session = await db.get(Session, session_id)
        if session is None or session.user_id != user_id:
            return
        owner = await quota_turn_message(db, message_id, user_id, session.workspace_id)
        if owner is not None:
            owner.gpt_quota_admitted_at = None


async def admit_gpt_operation(session_id: str, user_id: str) -> Token | None:
    """Admit a standalone job once, while allowing jobs inside an admitted turn."""
    from billing.service import now
    from db.base import get_db_session
    from db.models.session import Session

    if billing_mode() != "enforce":
        return None
    async with get_db_session() as db:
        session = await db.get(Session, session_id)
        if session is None or session.user_id != user_id or session.is_deleted:
            raise BillingError("BILLING_SESSION_REQUIRED", "A billable session is required")
        if session.api_key_id or admitted_scope.get() == (session_id, session.workspace_id):
            return None
        from billing.partner import spends_partner_credits

        if await spends_partner_credits(db, session):
            return None
        await require_gpt_start(db, session_id, session.workspace_id, user_id, now())
        return admitted_scope.set((session_id, session.workspace_id))


async def _turn_parent(db: AsyncSession, message) -> str | None:
    from db.models.agent_inbox import AgentInboxItem
    from db.models.message import Message
    from db.models.part import Part
    from db.models.question import QuestionCheckpoint
    from db.models.subagent import SubagentActivation

    inbox = await db.scalar(select(AgentInboxItem).where(
        AgentInboxItem.session_id == message.session_id, AgentInboxItem.user_id == message.user_id,
        AgentInboxItem.message_id == message.id,
    ))
    question = select(QuestionCheckpoint.message_id).where(
        QuestionCheckpoint.session_id == message.session_id, QuestionCheckpoint.user_id == message.user_id,
        QuestionCheckpoint.status.in_(("answered", "rejected")),
    )
    parent = None
    origin = (inbox.origin_ref or {}) if inbox else {}
    if inbox and inbox.origin == "system_recovery" and origin.get("entrypoint") == "question_answer":
        parent = await db.scalar(question.where(QuestionCheckpoint.generation == origin.get("generation"))
            .order_by(QuestionCheckpoint.updated_at.desc(), QuestionCheckpoint.id.desc()).limit(1))
    elif (message.client_message_id or "").startswith("ask:"):
        question_id = message.client_message_id.removeprefix("ask:")
        system_part = await db.scalar(select(Part.id).where(Part.message_id == message.id, Part.type == "text",
            Part.data["origin"].as_string() == "system_recovery",
            Part.data["origin_ref"]["question_id"].as_string() == question_id,
        ).limit(1))
        if system_part:
            parent = await db.scalar(question.where(QuestionCheckpoint.id == question_id))
    if not parent:
        parent = await db.scalar(select(SubagentActivation.parent_message_id).where(
            SubagentActivation.child_trigger_message_id == message.id,
            SubagentActivation.child_session_id == message.session_id, SubagentActivation.user_id == message.user_id,
        ))
    if parent:
        return await db.scalar(select(Message.parent_id).where(Message.id == parent,
            Message.user_id == message.user_id, Message.role == "assistant"))
    if inbox and inbox.turn_id != message.id:
        return inbox.turn_id
    return None


async def quota_turn_message(db: AsyncSession, message_id: str, user_id: str, workspace_id: str):
    """Find the initiating user message through trusted inbox, answer and task records."""
    from db.models.message import Message
    from db.models.session import Session

    seen = set()
    owner = None
    while message_id and message_id not in seen:
        seen.add(message_id)
        row = await db.scalar(select(Message).join(Session, Session.id == Message.session_id).where(
            Message.id == message_id, Message.role == "user", Message.user_id == user_id,
            Session.workspace_id == workspace_id, Session.user_id == user_id,
            Session.is_deleted.is_(False), Session.api_key_id.is_(None),
        ))
        if row is None:
            break
        owner = row
        message_id = await _turn_parent(db, row)
    return owner
