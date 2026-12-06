"""Reseller contracts, membership, customer attribution, and coupons."""
from datetime import date, datetime

from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from db.base import Base, JSONType


class Reseller(Base):
    __tablename__ = "resellers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    contract_starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    contract_ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    settlement_info: Mapped[dict] = mapped_column(JSONType, nullable=False, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("status IN ('active', 'disabled', 'terminated')", name="ck_resellers_status"),
        CheckConstraint("contract_ends_at > contract_starts_at", name="ck_resellers_contract_dates"),
    )


class ResellerMember(Base):
    __tablename__ = "reseller_members"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    reseller_id: Mapped[str] = mapped_column(String(64), ForeignKey("resellers.id"), nullable=False)
    user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.id"), nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    max_discount_bps: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("reseller_id", "user_id", name="uq_reseller_members_reseller_user"),
        UniqueConstraint("reseller_id", "id", name="uq_reseller_members_reseller_identity"),
        Index("uq_reseller_members_active_user", "user_id", unique=True,
              postgresql_where=text("status = 'active'"), sqlite_where=text("status = 'active'")),
        CheckConstraint("role IN ('admin', 'sales')", name="ck_reseller_members_role"),
        CheckConstraint("status IN ('active', 'disabled')", name="ck_reseller_members_status"),
        CheckConstraint("max_discount_bps BETWEEN 0 AND 10000", name="ck_reseller_members_discount_bps"),
    )


class ResellerSalesInvitation(Base):
    __tablename__ = "reseller_sales_invitations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    reseller_id: Mapped[str] = mapped_column(String(64), ForeignKey("resellers.id"), nullable=False)
    inviter_member_id: Mapped[str] = mapped_column(String(64), nullable=False)
    target: Mapped[str] = mapped_column(String(64), nullable=False)
    target_user_id: Mapped[str | None] = mapped_column(String(64), ForeignKey("users.id"), nullable=True)
    max_discount_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(("reseller_id", "inviter_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
                             name="fk_reseller_sales_invitation_issuer"),
        CheckConstraint("max_discount_bps BETWEEN 0 AND 10000", name="ck_reseller_invitation_discount"),
        Index("ix_reseller_sales_invitation_expiry", "reseller_id", "expires_at"),
    )


class ResellerCustomer(Base):
    __tablename__ = "reseller_customers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), nullable=False)
    reseller_id: Mapped[str] = mapped_column(String(64), ForeignKey("resellers.id"), nullable=False)
    sales_member_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bound_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    binding_source: Mapped[str] = mapped_column(String(24), nullable=False)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ("reseller_id", "sales_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
            name="fk_reseller_customers_sales_member",
        ),
        Index("uq_reseller_customers_active_workspace", "workspace_id", unique=True,
              postgresql_where=text("released_at IS NULL"), sqlite_where=text("released_at IS NULL")),
        Index("ix_reseller_customers_reseller_sales", "reseller_id", "sales_member_id"),
        CheckConstraint("released_at >= bound_at", name="ck_reseller_customers_release_date"),
    )


class ResellerCustomerReport(Base):
    __tablename__ = "reseller_customer_reports"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    reseller_id: Mapped[str] = mapped_column(String(64), ForeignKey("resellers.id"), nullable=False)
    sales_member_id: Mapped[str] = mapped_column(String(64), nullable=False)
    phone_number: Mapped[str] = mapped_column(String(32), nullable=False)
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ("reseller_id", "sales_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
            name="fk_reseller_customer_reports_sales_member",
        ),
        Index("ix_reseller_customer_reports_phone_expiry", "phone_number", "expires_at"),
        CheckConstraint("expires_at > reported_at", name="ck_reseller_customer_reports_dates"),
    )


class ResellerCoupon(Base):
    __tablename__ = "reseller_coupons"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    reseller_id: Mapped[str] = mapped_column(String(64), ForeignKey("resellers.id"), nullable=False)
    created_by_user_id: Mapped[str] = mapped_column(String(64), ForeignKey("users.id"), nullable=False)
    issuer_member_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    plan_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    discount_bps: Mapped[int] = mapped_column(Integer, nullable=False)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ("reseller_id", "issuer_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
            name="fk_reseller_coupons_issuer_member",
        ),
        UniqueConstraint("code", name="uq_reseller_coupons_code"),
        Index("ix_reseller_coupons_reseller", "reseller_id"),
        CheckConstraint("code = upper(code)", name="ck_reseller_coupons_code_canonical"),
        CheckConstraint("scope IN ('subscription', 'topup')", name="ck_reseller_coupons_scope"),
        CheckConstraint("plan_id IS NULL OR (scope = 'subscription' AND plan_id IN ('pro', 'max'))",
                        name="ck_reseller_coupons_plan"),
        CheckConstraint("discount_bps BETWEEN 1 AND 9999", name="ck_reseller_coupons_discount_bps"),
        CheckConstraint("expires_at > valid_from", name="ck_reseller_coupons_dates"),
        CheckConstraint("status IN ('active', 'revoked')", name="ck_reseller_coupons_status"),
    )


class ResellerCouponRedemption(Base):
    __tablename__ = "reseller_coupon_redemptions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    coupon_id: Mapped[str] = mapped_column(String(64), ForeignKey("reseller_coupons.id"), nullable=False)
    order_id: Mapped[str] = mapped_column(String(64), ForeignKey("payment_orders.id"), nullable=False)
    workspace_id: Mapped[str] = mapped_column(String(64), ForeignKey("workspaces.id"), nullable=False)
    redeemed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("coupon_id", name="uq_reseller_coupon_redemptions_coupon"),
        UniqueConstraint("order_id", name="uq_reseller_coupon_redemptions_order"),
    )


class ResellerCommission(Base):
    __tablename__ = "reseller_commissions"

    order_id: Mapped[str] = mapped_column(String(64), ForeignKey("payment_orders.id"), primary_key=True)
    reseller_id: Mapped[str] = mapped_column(String(64), ForeignKey("resellers.id"), nullable=False)
    sales_member_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="pending")
    paid_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ("reseller_id", "sales_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
            name="fk_reseller_commissions_sales_member",
        ),
        CheckConstraint("status IN ('pending', 'available', 'settled', 'reversed')",
                        name="ck_reseller_commissions_status"),
        CheckConstraint("amount_fen >= 0 AND available_at >= paid_at", name="ck_reseller_commissions_amount_dates"),
        Index("ix_reseller_commissions_maturity", "reseller_id", "status", "available_at"),
    )


class ResellerStatement(Base):
    __tablename__ = "reseller_statements"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    reseller_id: Mapped[str] = mapped_column(String(64), ForeignKey("resellers.id"), nullable=False)
    month: Mapped[date] = mapped_column(Date, nullable=False)
    total_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    invoice_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    invoice_received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("reseller_id", "month", name="uq_reseller_statements_month"),
    )


class ResellerStatementLine(Base):
    __tablename__ = "reseller_statement_lines"

    order_id: Mapped[str] = mapped_column(String(64), ForeignKey("reseller_commissions.order_id"), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), primary_key=True)
    statement_id: Mapped[str] = mapped_column(String(64), ForeignKey("reseller_statements.id"), nullable=False)
    amount_fen: Mapped[int] = mapped_column(BigInteger, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint("(kind = 'commission' AND amount_fen >= 0) OR (kind = 'reversal' AND amount_fen <= 0)",
                        name="ck_reseller_statement_lines_kind_amount"),
        Index("ix_reseller_statement_lines_statement", "statement_id", "occurred_at"),
    )
