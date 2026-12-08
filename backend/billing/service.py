"""Transactional ledger. A balance row serializes writes for its workspace and meter."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from billing.denomination import ONE, snapshot_ratio, video_quote, video_ratio
from billing.meter import GPT, VIDEO, Meter, meter_for_usage
from billing.pricing import catalogue, normalize_usage, quote
from core.identifier import ascending as generate_id
from db.base import get_db_session
from db.models.billing import CreditBalance, CreditLedger, UsageEvent
from db.models.session import Session


class BillingError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def billing_mode() -> str:
    mode = os.environ.get("BILLING_MODE", "shadow").lower()
    if mode not in {"off", "shadow", "enforce"}:
        raise ValueError("BILLING_MODE must be off, shadow or enforce")
    return mode


def now() -> datetime:
    return datetime.now(timezone.utc)


async def lock_balance(db: AsyncSession, workspace_id: str, *, meter: Meter = VIDEO) -> CreditBalance:
    # Upsert handles first-use races; locking also serializes idempotency checks.
    if db.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    await db.execute(insert(CreditBalance).values(
        workspace_id=workspace_id, meter=meter, balance=Decimal(0), updated_at=now(),
    ).on_conflict_do_nothing(index_elements=["workspace_id", "meter"]))
    return (await db.scalars(select(CreditBalance).where(
        CreditBalance.workspace_id == workspace_id, CreditBalance.meter == meter,
    ).with_for_update().execution_options(populate_existing=True))).one()


def post_ledger(db: AsyncSession, account: CreditBalance, *, amount: Decimal,
                kind: str, reference_id: str, key: str, meter: Meter = VIDEO,
                ratio: Decimal | None = None) -> None:
    """Caller owns the balance lock and idempotency check; commit together."""
    if account.meter != meter:
        raise ValueError("Ledger meter must match the locked balance")
    if ratio is None:
        ratio = video_ratio() if meter == VIDEO else ONE
    account.balance += amount
    account.updated_at = now()
    db.add(CreditLedger(id=generate_id("ledger"), workspace_id=account.workspace_id,
                        idempotency_key=key, kind=kind, amount=amount, meter=meter,
                        credits_per_cny=ratio,
                        balance_after=account.balance, reference_id=reference_id, created_at=now()))


async def precheck_balance(workspace_id: str, *, legacy_partner_weekly: bool = False) -> None:
    """Refuse new work up front when enforce mode would refuse its first call.

    The meter checks the balance before every LLM call and surfaces a refusal
    as a session error event, which a machine client only sees after it has
    already been told its prompt was accepted. The public API asks here first
    so an empty account answers ``402`` instead of a ``202`` that fails later.
    Same rule as the meter: the period allowance is credited before the
    check, and anything at or below zero is refused.
    """
    if billing_mode() != "enforce":
        return
    async with get_db_session() as db:
        account = await lock_balance(db, workspace_id)
        from billing.creative_team import is_creative_team
        from billing.subscriptions import ensure_period_allowance
        await ensure_period_allowance(db, account, now(), legacy_partner_weekly=legacy_partner_weekly)
        if not await is_creative_team(db, workspace_id):
            await require_spendable_balance(db, account)


async def require_spendable_balance(db: AsyncSession, account: CreditBalance) -> Decimal:
    from billing.refunds import held_video_credits

    held = await held_video_credits(db, account.workspace_id)
    available = account.balance - held
    if available <= 0:
        message = "积分正在退款处理中，暂不可使用" if held else "积分不足，请先充值后继续"
        raise BillingError("INSUFFICIENT_CREDITS", message)
    return available


@dataclass
class UsageMeter:
    event_id: str
    workspace_id: str
    model_id: str
    started_at: datetime
    rates: dict
    mode: str
    finished: bool = False
    #: (tariff, tier name, tier) when the session bills against a partner tariff.
    partner: tuple | None = None
    meter: Meter = VIDEO
    #: Creative team workspace: the event is priced and recorded, the balance is not debited.
    unlimited: bool = False

    @property
    def expose_credits(self) -> bool:
        """Only the video ledger is a user-visible credit balance."""
        return self.meter == VIDEO

    @classmethod
    async def start(cls, *, model_id: str, session_id: str, user_id: str = "",
                    message_id: str = "", kind: str = "chat") -> UsageMeter | None:
        mode = billing_mode()
        if mode == "off":
            return None
        rates, started = catalogue(), now()
        async with get_db_session() as db:
            session = await db.get(Session, session_id)
            if session is None:
                # Unscoped desktop utilities do not have a billable workspace.
                if mode == "enforce":
                    raise BillingError("BILLING_SESSION_REQUIRED", "A billable session is required")
                return None
            workspace_id = session.workspace_id  # never an HTTP workspace header
            partner_pricing = None
            is_partner = bool(getattr(session, "api_key_id", None))
            partner_descendant = False
            meter = meter_for_usage(kind, partner=is_partner)
            if meter == GPT:
                from billing.partner import spends_partner_credits

                # Task and scheduled sessions under /v1 keep spending credits
                # at platform prices, as they did before the GPT allowance.
                if await spends_partner_credits(db, session):
                    meter, partner_descendant = VIDEO, True
            if is_partner:
                from billing import partner as partner_mod
                tariff, _revision = await partner_mod.tariff_for_workspace(workspace_id)
                picked = partner_mod.llm_tier(tariff, model_id)
                if picked is not None:
                    partner_pricing = (tariff, picked[0], picked[1])
            account = None
            if meter == VIDEO:
                from billing.subscriptions import ensure_period_allowance
                account = await lock_balance(db, workspace_id)
                await ensure_period_allowance(db, account, started, legacy_partner_weekly=is_partner or partner_descendant)
            preview = quote(model_id, {"input": 0, "output": 0}, at=started, rates=rates, meter=meter)
            if partner_pricing is not None:
                from billing.partner import quote_llm
                preview = video_quote(quote_llm(*partner_pricing, {"input": 0, "output": 0},
                    platform=preview if preview.credits is not None else None), video_ratio(rates))
            from billing.creative_team import is_creative_team
            unlimited = await is_creative_team(db, workspace_id)
            if mode == "enforce":
                if preview.credits is None:
                    raise BillingError("MODEL_UNPRICED", "This model has no verified credit price")
                if unlimited:
                    pass
                elif meter == GPT:
                    from billing.gpt_quota import require_gpt_start
                    # Refunding and GPT admission serialize the entitlement
                    # check and insertion of its pending usage receipt.
                    await lock_balance(db, workspace_id)
                    started = now()
                    await require_gpt_start(db, session_id, workspace_id, user_id or session.user_id, started,
                                            message_id=message_id)
                else:
                    await require_spendable_balance(db, account)
            event_id = generate_id("usage")
            db.add(UsageEvent(id=event_id, idempotency_key=f"llm:{event_id}",
                workspace_id=workspace_id, user_id=user_id or session.user_id,
                session_id=session_id, message_id=message_id or None,
                session_title=session.title or session_id, model_id=model_id, kind=kind,
                meter=meter, credits_per_cny=snapshot_ratio(preview.snapshot),
                tokens={}, total_tokens=0, credits=None, status="pending",
                pricing=preview.snapshot, created_at=started))
        return cls(event_id, workspace_id, model_id, started, rates, mode,
                   partner=partner_pricing, meter=meter, unlimited=unlimited)

    async def finish(self, usage: dict | None) -> Decimal | None:
        """Exactly one settlement, including cancellation after provider usage arrived.

        Missing provider usage remains visibly unreported, never a zero-priced call.
        Enforce is post-call settlement: in-flight calls can leave a negative balance;
        the next call is blocked. No token consumption is silently forgiven.
        """
        normalized = normalize_usage(usage) if usage else None
        price = quote(self.model_id, normalized, at=self.started_at, rates=self.rates, meter=self.meter) if normalized else None
        if price is not None and self.partner is not None:
            from billing.partner import quote_llm
            price = video_quote(quote_llm(*self.partner, normalized,
                platform=price if price.credits is not None else None), video_ratio(self.rates))
        status = "unreported"
        changes = {}
        if normalized is not None:
            status = "unpriced" if price.credits is None else "charged" if self.mode == "enforce" else "shadow"
            changes = {"tokens": normalized, "total_tokens": normalized["total"], "credits": price.credits,
                       "cost_credits": price.cost, "pricing": price.snapshot,
                       "credits_per_cny": snapshot_ratio(price.snapshot)}
        async with get_db_session() as db:
            account = await lock_balance(db, self.workspace_id) if self.meter == VIDEO else None
            settled_id = await db.scalar(update(UsageEvent).where(
                UsageEvent.id == self.event_id, UsageEvent.status == "pending",
            ).values(status=status, **changes).returning(UsageEvent.id))
            if settled_id is None:
                event = await db.get(UsageEvent, self.event_id)
                self.finished = True
                return event.credits
            if status == "charged" and account is not None and not self.unlimited:
                post_ledger(db, account, amount=-price.credits, kind="usage",
                            reference_id=settled_id, key=f"usage:{settled_id}", ratio=snapshot_ratio(price.snapshot))
        self.finished = True
        return price.credits if price else None
