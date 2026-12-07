"""Admission and display for the workspace's GPT quota."""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from billing.meter import GPT
from billing.plans import plan_catalog, subscription_gpt_allowance
from billing.service import BillingError
from billing.subscriptions import CHINA, active_subscription, allowance_period
from core.ui_language import DEFAULT, ui_language_for
from db.models.billing import UsageEvent
from db.models.workspace import Workspace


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

    def public(self) -> dict:
        return {
            "used_percent": min(100, int(self.used * 100 / self.limit)) if self.limit > 0 else 100,
            "reset_at": self.reset_at,
        }

    async def require_available(self, user_id: str | None) -> None:
        if self.used >= self.limit:
            raise GPTQuotaExceeded(self.reset_at, await ui_language_for(user_id))


async def quota_for_workspace(db: AsyncSession, workspace_id: str, at: datetime, *,
                              admission: bool = False) -> GPTQuota:
    subscription = await active_subscription(db, workspace_id, at)
    scope = [UsageEvent.workspace_id == workspace_id, UsageEvent.meter == GPT,
             UsageEvent.status.in_(("charged", "shadow"))]
    if subscription is not None:
        if admission:
            from billing.refunds import require_gpt_entitlement

            await require_gpt_entitlement(db, subscription)
        limit = subscription_gpt_allowance(subscription.plan)
        start, reset = allowance_period(at, "weekly")
        scope.extend((UsageEvent.created_at >= start, UsageEvent.created_at < reset))
    else:
        from billing.completion_reward import eligible_personal_workspace, reward_granted

        workspace = await db.get(Workspace, workspace_id)
        if not eligible_personal_workspace(workspace):
            return GPTQuota(Decimal(0))
        plan = plan_catalog().plan("free")
        limit = plan.gpt_lifetime_allowance
        if plan.gpt_completed_lifetime_allowance is not None and await reward_granted(db, workspace_id):
            limit = plan.gpt_completed_lifetime_allowance
        reset = None
        scope.append(UsageEvent.created_at >= workspace.created_at)
    if not limit:
        return GPTQuota(limit, reset_at=reset)
    used = await db.scalar(select(func.coalesce(func.sum(UsageEvent.credits), 0)).where(*scope))
    return GPTQuota(limit, used, reset)
