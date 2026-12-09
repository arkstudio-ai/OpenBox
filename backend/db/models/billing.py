"""Durable workspace accounts; usage and payment history survive session deletion."""
from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from billing.meter import VIDEO, Meter
from db.base import Base, JSONType
from core.identifier import ascending

CREDITS = Numeric(28, 12)
DENOMINATION = Numeric(16, 0)


class CreditBalance(Base):
    __tablename__ = "credit_balances"
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), primary_key=True)
    meter: Mapped[Meter] = mapped_column(String(5), primary_key=True, default=VIDEO, server_default=VIDEO)
    balance: Mapped[Decimal] = mapped_column(CREDITS, nullable=False, default=Decimal(0))
    updated_at: Mapped[datetime] = mapped_column(nullable=False)
    __table_args__ = (CheckConstraint("meter IN ('video', 'gpt')", name="ck_credit_balances_meter"),)


class UsageEvent(Base):
    __tablename__ = "usage_events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_title: Mapped[str] = mapped_column(String(255), nullable=False)
    model_id: Mapped[str] = mapped_column(String(160), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    meter: Mapped[Meter] = mapped_column(String(5), nullable=False, default=VIDEO, server_default=VIDEO)
    tokens: Mapped[dict] = mapped_column(JSONType, nullable=False)
    total_tokens: Mapped[int] = mapped_column(BigInteger, nullable=False)
    credits: Mapped[Decimal | None] = mapped_column(CREDITS, nullable=True)
    # What the call cost us at the recorded cost basis (rates.json `cost` or an
    # admin rule). NULL = no cost basis existed when the row was written, not 0;
    # rows from before the basis existed are never backfilled.
    cost_credits: Mapped[Decimal | None] = mapped_column(CREDITS, nullable=True)
    credits_per_cny: Mapped[Decimal] = mapped_column(DENOMINATION, nullable=False, server_default="1")
    # charged | shadow | historical | unpriced. NULL price never means free.
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    pricing: Mapped[dict] = mapped_column(JSONType, nullable=False)
    # Original media reservation time; created_at remains the actual ledger posting time.
    media_admitted_at: Mapped[datetime | None] = mapped_column(nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False)
    __table_args__ = (
        Index("ix_usage_workspace_created", "workspace_id", "created_at", "id"),
        Index("ix_usage_message", "message_id"),
        Index("ix_usage_session_admission", "session_id", func.coalesce(media_admitted_at, created_at)),
        Index("ix_usage_model_created", "model_id", "created_at"),
        Index("ix_usage_workspace_meter_created", "workspace_id", "meter", "created_at"),
        CheckConstraint("meter IN ('video', 'gpt')", name="ck_usage_events_meter"),
        CheckConstraint("total_tokens >= 0", name="ck_usage_tokens_nonnegative"),
        CheckConstraint("credits IS NULL OR credits >= 0", name="ck_usage_credits_nonnegative"),
        CheckConstraint("cost_credits IS NULL OR cost_credits >= 0", name="ck_usage_cost_nonnegative"),
    )


class ImageChargeReservation(Base):
    """One quoted image operation, held until its owned outputs have settled.

    A paid provider call admitted by ``billing.media.hold_call`` is held here
    too, keyed ``held:`` with no outputs, until its own settlement drops it.
    """
    __tablename__ = "image_charge_reservations"
    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    session_id: Mapped[str] = mapped_column(String(64), nullable=False)
    first_asset_id: Mapped[str] = mapped_column(String(64), nullable=False)
    asset_ids: Mapped[list] = mapped_column(JSONType, nullable=False)
    model: Mapped[str] = mapped_column(String(160), nullable=False)
    tier: Mapped[str | None] = mapped_column(String(64))
    credits: Mapped[Decimal | None] = mapped_column(CREDITS)
    credits_per_cny: Mapped[Decimal] = mapped_column(DENOMINATION, nullable=False, server_default="1")
    price: Mapped[dict] = mapped_column(JSONType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False)
    check_after: Mapped[datetime] = mapped_column(nullable=False)
    __table_args__ = (Index("ix_image_charge_workspace", "workspace_id", "created_at"),
                      Index("ix_image_charge_session", "session_id", "created_at"),
                      Index("ix_image_charge_recovery", "check_after", "key"))


class BillingCompletionDelivery(Base):
    """First job output delivered in each of the three qualifying Light entries."""

    __tablename__ = "billing_completion_deliveries"
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), primary_key=True)
    part_id: Mapped[str] = mapped_column(String(64), nullable=False)
    asset_id: Mapped[str] = mapped_column(String(64), nullable=False)
    delivered_at: Mapped[datetime] = mapped_column(nullable=False)
    __table_args__ = (
        CheckConstraint("kind IN ('poster', 'menu', 'footage_edit')", name="ck_billing_completion_delivery_kind"),
    )


class PricingRule(Base):
    """An operator's price for one billable item, layered over ``rates.json``.

    Append-only: every edit is a new revision of the same ``key`` and the
    previous row gets ``superseded_at``. The current price is the newest
    un-superseded row; the table is therefore also the price history.
    ``sale`` and ``cost`` hold the same fragment shape as the rates.json entry
    they override (``billing.rules`` knows the shape per key kind).
    """
    __tablename__ = "pricing_rules"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    key: Mapped[str] = mapped_column(String(160), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    # active = this row prices the item; disabled = the item is unpriced
    # (recorded, refused under enforce) until reverted or re-priced.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    sale: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    cost: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    valid_from: Mapped[datetime | None] = mapped_column(nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    actor_user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    audit_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False)
    superseded_at: Mapped[datetime | None] = mapped_column(nullable=True)
    __table_args__ = (
        UniqueConstraint("key", "revision", name="uq_pricing_rules_key_revision"),
        Index("ix_pricing_rules_key_current", "key", "superseded_at"),
        CheckConstraint("status IN ('active', 'disabled')", name="ck_pricing_rules_status"),
    )


class CreditLedger(Base):
    __tablename__ = "credit_ledger"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    amount: Mapped[Decimal] = mapped_column(CREDITS, nullable=False)
    meter: Mapped[Meter] = mapped_column(String(5), nullable=False, default=VIDEO, server_default=VIDEO)
    balance_after: Mapped[Decimal] = mapped_column(CREDITS, nullable=False)
    credits_per_cny: Mapped[Decimal] = mapped_column(DENOMINATION, nullable=False, server_default="1")
    reference_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(nullable=False)
    __table_args__ = (
        Index("ix_ledger_workspace_created", "workspace_id", "created_at", "id"),
        CheckConstraint("meter IN ('video', 'gpt')", name="ck_credit_ledger_meter"),
    )


class PaymentOrder(Base):
    __tablename__ = "payment_orders"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), nullable=False)
    request_key: Mapped[str] = mapped_column(String(128), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    list_price_fen: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reseller_coupon_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("reseller_coupons.id", name="fk_payment_orders_reseller_coupon"), nullable=True,
    )
    reseller_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("resellers.id", name="fk_payment_orders_reseller"), nullable=True,
    )
    reseller_sales_member_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("reseller_members.id", name="fk_payment_orders_reseller_sales_member"), nullable=True,
    )
    settlement_price_fen: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    payment_fee_fen: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    invoicing_fee_fen: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="CNY")
    kind: Mapped[str] = mapped_column(String(24), nullable=False, default="topup", server_default="topup")
    product: Mapped[dict | None] = mapped_column(JSONType, nullable=True)
    credits: Mapped[Decimal] = mapped_column(CREDITS, nullable=False)
    credits_per_cny: Mapped[Decimal] = mapped_column(DENOMINATION, nullable=False, server_default="1")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    checkout_url: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    provider_order_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # The provider's *payment* id is globally unique within that provider.
    provider_payment_id: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    __table_args__ = (
        UniqueConstraint("workspace_id", "request_key", name="uq_payment_request"),
        UniqueConstraint("provider", "provider_payment_id", name="uq_provider_payment"),
        CheckConstraint("amount_fen > 0 AND credits > 0", name="ck_payment_positive"),
        Index("ix_payment_workspace_created", "workspace_id", "created_at"),
    )


class BillingRefund(Base):
    __tablename__ = "billing_refunds"

    order_id: Mapped[str] = mapped_column(String(64), ForeignKey("payment_orders.id"), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    initiated_by: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    quote: Mapped[dict] = mapped_column(JSONType, nullable=False)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    provider_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reclaimed_video_credits: Mapped[Decimal | None] = mapped_column(CREDITS, nullable=True)

    __table_args__ = (
        CheckConstraint("amount_fen > 0", name="ck_billing_refunds_positive"),
    )


class PaymentOrderRequest(Base):
    """Every retry key keeps pointing to its order, including after settlement."""
    __tablename__ = "payment_order_requests"
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), primary_key=True)
    request_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    order_id: Mapped[str] = mapped_column(String(64), ForeignKey("payment_orders.id"), nullable=False)


class CreativeTeamWorkspace(Base):
    """A workspace an operator marked as creative team: its usage is metered but never limited or debited."""
    __tablename__ = "creative_team_workspaces"
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), primary_key=True)
    granted_by: Mapped[str] = mapped_column(String(64), ForeignKey("users.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BillingSubscription(Base):
    __tablename__ = "billing_subscriptions"
    # Paid terms keep their order ID as the primary key for existing consumers.
    # Operator grants have their own identity and never fabricate paid orders.
    id: Mapped[str] = mapped_column(String(64), primary_key=True,
        default=lambda context: context.get_current_parameters().get("order_id") or ascending("subscription"))
    order_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("payment_orders.id"), nullable=True)
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), nullable=False)
    plan_id: Mapped[str] = mapped_column(String(24), nullable=False)
    cycle: Mapped[str] = mapped_column(String(16), nullable=False)
    plan: Mapped[dict] = mapped_column(JSONType, nullable=False)
    starts_at: Mapped[datetime] = mapped_column(nullable=False)
    ends_at: Mapped[datetime] = mapped_column(nullable=False)
    cancelled_at: Mapped[datetime | None] = mapped_column(nullable=True)
    __table_args__ = (
        UniqueConstraint("order_id", name="uq_subscription_order"),
        CheckConstraint("ends_at > starts_at", name="ck_subscription_dates"),
        Index("ix_subscription_workspace_dates", "workspace_id", "starts_at", "ends_at"),
    )
