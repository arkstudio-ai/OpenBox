"""Commercial terms copied from bossip/apps/center/src/billing/plans.config.yaml."""
import os
from functools import lru_cache
from pathlib import Path
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from billing.denomination import read_ratio


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Literal["free", "pro", "max"]
    prices_fen: dict[Literal["monthly", "yearly"], int]
    # The legacy snapshots store credits in the pre-conversion denomination.
    credits: Decimal = Field(default=Decimal(0), ge=0)
    monthly_video_credits: Decimal | None = Field(default=None, ge=0)
    signup_video_credits: Decimal | None = Field(default=None, ge=0)
    completion_video_credits: Decimal = Field(default=Decimal(0), ge=0)
    settlement_price_fen: int | None = Field(default=None, ge=0)
    payment_fee_fen: int | None = Field(default=None, ge=0)
    credit_period: Literal["weekly", "monthly"]
    recommended: bool = False
    #: Welcome credits posted once when a workspace is created (billing/signup_gift.py);
    #: 0 disables the gift. Only the free plan is read.
    signup_gift_credits: Decimal = Field(default=Decimal("0"), ge=0)
    gpt_weekly_allowance: Decimal = Field(default=Decimal("0"), ge=0)
    gpt_lifetime_allowance: Decimal = Field(default=Decimal("0"), ge=0)
    gpt_completed_lifetime_allowance: Decimal | None = Field(default=None, ge=0)

    def video_allowance(self, ratio: Decimal) -> Decimal:
        return self.monthly_video_credits if self.monthly_video_credits is not None else self.credits * ratio

    def welcome_credits(self, ratio: Decimal) -> Decimal:
        return self.signup_video_credits if self.signup_video_credits is not None else self.signup_gift_credits * ratio

    @model_validator(mode="after")
    def validate_prices(self):
        if "monthly" not in self.prices_fen:
            raise ValueError("Monthly billing requires a price")
        if any(price < 0 or price > 100_000_000 for price in self.prices_fen.values()):
            raise ValueError("Invalid plan price")
        if self.id == "free" and any(self.prices_fen.values()):
            raise ValueError("The free plan must be free")
        if self.id != "free" and any(price == 0 for price in self.prices_fen.values()):
            raise ValueError("Paid plans require a positive price")
        if self.monthly_video_credits is not None and self.id != "free":
            if self.monthly_video_credits <= 0 or self.credit_period != "monthly":
                raise ValueError("Paid tiers grant video credits per monthly term")
            if self.settlement_price_fen is None or self.payment_fee_fen != Decimal(self.settlement_price_fen) * Decimal("0.02"):
                raise ValueError("A paid tier requires a settlement price and a 2% payment fee")
        if self.gpt_completed_lifetime_allowance is not None and self.gpt_completed_lifetime_allowance < self.gpt_lifetime_allowance:
            raise ValueError("Completion cannot reduce the GPT lifetime quota")
        return self


class TopupRules(BaseModel):
    min_amount_fen: int = Field(ge=100)
    max_amount_fen: int = Field(le=100_000_000)
    presets_fen: list[int]
    credits_per_yuan: str = "1"

    @field_validator("credits_per_yuan", mode="before")
    @classmethod
    def validate_denomination(cls, value) -> str:
        return str(read_ratio(value))

    @model_validator(mode="after")
    def validate_range(self):
        if self.min_amount_fen > self.max_amount_fen or any(
            not self.min_amount_fen <= value <= self.max_amount_fen for value in self.presets_fen
        ):
            raise ValueError("Invalid top-up range or presets")
        return self


class PlanCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    currency: Literal["CNY"]
    plans: list[Plan]
    topup: TopupRules

    @model_validator(mode="after")
    def validate_plans(self):
        if sorted(plan.id for plan in self.plans) != ["free", "max", "pro"]:
            raise ValueError("Exactly one free, pro and max plan is required")
        return self

    def public(self) -> dict:
        public = self.model_dump(mode="json", exclude={
            "plans": {"__all__": {"gpt_weekly_allowance", "gpt_lifetime_allowance",
                "gpt_completed_lifetime_allowance", "settlement_price_fen", "payment_fee_fen",
                "signup_video_credits", "completion_video_credits", "monthly_video_credits"}},
        })
        ratio = read_ratio(self.topup.credits_per_yuan)
        for plan, row in zip(self.plans, public["plans"]):
            row["prices_fen"] = {"monthly": plan.prices_fen["monthly"]}
            row["credits"] = str(plan.video_allowance(ratio))
            row["signup_gift_credits"] = str(plan.welcome_credits(ratio))
        return public

    def plan(self, plan_id: str) -> Plan:
        return next(plan for plan in self.plans if plan.id == plan_id)


@lru_cache(maxsize=8)
def _load(path: str) -> PlanCatalog:
    return PlanCatalog.model_validate_json(Path(path).read_text())


def plan_catalog() -> PlanCatalog:
    return _load(os.environ.get("BILLING_PLANS_FILE") or str(Path(__file__).with_name("plans.json")))


def subscription_gpt_allowance(snapshot: dict) -> Decimal:
    plan = Plan.model_validate(snapshot)
    if "gpt_weekly_allowance" in snapshot:
        if plan.monthly_video_credits is not None or plan.gpt_weekly_allowance:
            return plan.gpt_weekly_allowance
        # Replayed legacy orders may have been serialized with a zero default.
    return plan_catalog().plan(plan.id).gpt_weekly_allowance


def check_deployment_plans() -> None:
    """Fail startup explicitly when a mounted catalog still sells legacy plans."""
    catalog = plan_catalog()
    free = catalog.plan("free")
    if (any(set(plan.prices_fen) != {"monthly"} or plan.monthly_video_credits is None for plan in catalog.plans)
            or free.monthly_video_credits != 0 or free.signup_video_credits is None
            or not free.completion_video_credits or free.gpt_completed_lifetime_allowance is None
            or not free.gpt_lifetime_allowance
            or any(not plan.gpt_weekly_allowance for plan in catalog.plans if plan.id != "free")):
        raise RuntimeError("Update BILLING_PLANS_FILE to the monthly-only catalog with video grants and GPT quotas")
