"""Add reseller relationships and nullable order snapshots.

Revision ID: rm11a1b2c3d4
Revises: rm04a1b2c3d4
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "rm11a1b2c3d4"
down_revision = "rm04a1b2c3d4"
branch_labels = None
depends_on = None

RESELLER_TABLES = (
    "resellers", "reseller_members", "reseller_customers", "reseller_customer_reports",
    "reseller_coupons", "reseller_coupon_redemptions",
)
ORDER_AMOUNTS = ("list_price_fen", "settlement_price_fen", "payment_fee_fen", "invoicing_fee_fen")
ORDER_REFERENCES = {
    "reseller_coupon_id": ("reseller_coupons", "fk_payment_orders_reseller_coupon"),
    "reseller_id": ("resellers", "fk_payment_orders_reseller"),
    "reseller_sales_member_id": ("reseller_members", "fk_payment_orders_reseller_sales_member"),
}


def upgrade():
    id_type = sa.String(64)
    instant = sa.DateTime(timezone=True)
    op.create_table(
        "resellers",
        sa.Column("id", id_type, primary_key=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("contract_starts_at", instant, nullable=False),
        sa.Column("contract_ends_at", instant, nullable=False),
        sa.Column("settlement_info", sa.JSON().with_variant(JSONB(), "postgresql"), nullable=False, server_default="{}"),
        sa.Column("created_at", instant, nullable=False),
        sa.Column("updated_at", instant, nullable=False),
        sa.CheckConstraint("status IN ('active', 'disabled', 'terminated')", name="ck_resellers_status"),
        sa.CheckConstraint("contract_ends_at > contract_starts_at", name="ck_resellers_contract_dates"),
    )
    op.create_table(
        "reseller_members",
        sa.Column("id", id_type, primary_key=True),
        sa.Column("reseller_id", id_type, sa.ForeignKey("resellers.id"), nullable=False),
        sa.Column("user_id", id_type, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("max_discount_bps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_at", instant, nullable=False),
        sa.UniqueConstraint("reseller_id", "user_id", name="uq_reseller_members_reseller_user"),
        sa.UniqueConstraint("reseller_id", "id", name="uq_reseller_members_reseller_identity"),
        sa.CheckConstraint("role IN ('admin', 'sales')", name="ck_reseller_members_role"),
        sa.CheckConstraint("status IN ('active', 'disabled')", name="ck_reseller_members_status"),
        sa.CheckConstraint("max_discount_bps BETWEEN 0 AND 10000", name="ck_reseller_members_discount_bps"),
    )
    active_member = sa.text("status = 'active'")
    op.create_index("uq_reseller_members_active_user", "reseller_members", ["user_id"], unique=True,
                    postgresql_where=active_member, sqlite_where=active_member)
    op.create_table(
        "reseller_customers",
        sa.Column("id", id_type, primary_key=True),
        sa.Column("workspace_id", id_type, sa.ForeignKey("workspaces.id"), nullable=False),
        sa.Column("reseller_id", id_type, sa.ForeignKey("resellers.id"), nullable=False),
        sa.Column("sales_member_id", id_type, nullable=True),
        sa.Column("bound_at", instant, nullable=False),
        sa.Column("binding_source", sa.String(24), nullable=False),
        sa.Column("released_at", instant, nullable=True),
        sa.ForeignKeyConstraint(
            ("reseller_id", "sales_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
            name="fk_reseller_customers_sales_member",
        ),
        sa.CheckConstraint("released_at >= bound_at", name="ck_reseller_customers_release_date"),
    )
    active_customer = sa.text("released_at IS NULL")
    op.create_index("uq_reseller_customers_active_workspace", "reseller_customers", ["workspace_id"],
                    unique=True, postgresql_where=active_customer, sqlite_where=active_customer)
    op.create_index("ix_reseller_customers_reseller_sales", "reseller_customers", ["reseller_id", "sales_member_id"])
    op.create_table(
        "reseller_customer_reports",
        sa.Column("id", id_type, primary_key=True),
        sa.Column("reseller_id", id_type, sa.ForeignKey("resellers.id"), nullable=False),
        sa.Column("sales_member_id", id_type, nullable=False),
        sa.Column("phone_number", sa.String(32), nullable=False),
        sa.Column("reported_at", instant, nullable=False),
        sa.Column("expires_at", instant, nullable=False),
        sa.ForeignKeyConstraint(
            ("reseller_id", "sales_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
            name="fk_reseller_customer_reports_sales_member",
        ),
        sa.CheckConstraint("expires_at > reported_at", name="ck_reseller_customer_reports_dates"),
    )
    op.create_index("ix_reseller_customer_reports_phone_expiry", "reseller_customer_reports",
                    ["phone_number", "expires_at"])
    op.create_table(
        "reseller_coupons",
        sa.Column("id", id_type, primary_key=True),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("reseller_id", id_type, sa.ForeignKey("resellers.id"), nullable=False),
        sa.Column("created_by_user_id", id_type, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("issuer_member_id", id_type, nullable=True),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("plan_id", sa.String(16), nullable=True),
        sa.Column("discount_bps", sa.Integer(), nullable=False),
        sa.Column("valid_from", instant, nullable=False),
        sa.Column("expires_at", instant, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_at", instant, nullable=False),
        sa.ForeignKeyConstraint(
            ("reseller_id", "issuer_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
            name="fk_reseller_coupons_issuer_member",
        ),
        sa.UniqueConstraint("code", name="uq_reseller_coupons_code"),
        sa.CheckConstraint("code = upper(code)", name="ck_reseller_coupons_code_canonical"),
        sa.CheckConstraint("scope IN ('subscription', 'topup')", name="ck_reseller_coupons_scope"),
        sa.CheckConstraint("plan_id IS NULL OR (scope = 'subscription' AND plan_id IN ('pro', 'max'))",
                           name="ck_reseller_coupons_plan"),
        sa.CheckConstraint("discount_bps BETWEEN 1 AND 9999", name="ck_reseller_coupons_discount_bps"),
        sa.CheckConstraint("expires_at > valid_from", name="ck_reseller_coupons_dates"),
        sa.CheckConstraint("status IN ('active', 'revoked')", name="ck_reseller_coupons_status"),
    )
    op.create_index("ix_reseller_coupons_reseller", "reseller_coupons", ["reseller_id"])
    op.create_table(
        "reseller_coupon_redemptions",
        sa.Column("id", id_type, primary_key=True),
        sa.Column("coupon_id", id_type, sa.ForeignKey("reseller_coupons.id"), nullable=False),
        sa.Column("order_id", id_type, sa.ForeignKey("payment_orders.id"), nullable=False),
        sa.Column("workspace_id", id_type, sa.ForeignKey("workspaces.id"), nullable=False),
        sa.Column("redeemed_at", instant, nullable=False),
        sa.UniqueConstraint("coupon_id", name="uq_reseller_coupon_redemptions_coupon"),
        sa.UniqueConstraint("order_id", name="uq_reseller_coupon_redemptions_order"),
    )
    for name in ORDER_AMOUNTS:
        op.add_column("payment_orders", sa.Column(name, sa.BigInteger(), nullable=True))
    for column, (table, constraint) in ORDER_REFERENCES.items():
        if op.get_bind().dialect.name == "sqlite":
            op.execute(f"ALTER TABLE payment_orders ADD COLUMN {column} VARCHAR(64) REFERENCES {table}(id)")
        else:
            op.add_column("payment_orders", sa.Column(
                column, id_type, sa.ForeignKey(f"{table}.id", name=constraint), nullable=True,
            ))


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        tables = ", ".join(("payment_orders", *RESELLER_TABLES))
        op.execute(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE")
    order_columns = (*ORDER_AMOUNTS, *ORDER_REFERENCES)
    if any(connection.scalar(sa.text(f"SELECT 1 FROM {table} LIMIT 1")) for table in RESELLER_TABLES) or (
        connection.scalar(sa.text("SELECT 1 FROM payment_orders WHERE "
                                  + " OR ".join(f"{name} IS NOT NULL" for name in order_columns) + " LIMIT 1"))
    ):
        raise RuntimeError("Reseller migration downgrade refused because reseller records exist")
    if connection.dialect.name != "sqlite":
        for _, constraint in ORDER_REFERENCES.values():
            op.drop_constraint(constraint, "payment_orders", type_="foreignkey")
    for column in order_columns:
        op.drop_column("payment_orders", column)
    for table in reversed(RESELLER_TABLES):
        op.drop_table(table)
