"""Record reseller commissions on successful receipts.

Revision ID: rm21a1b2c3d4
Revises: rm07a1b2c3d4
"""
from alembic import op
import sqlalchemy as sa

revision = "rm21a1b2c3d4"
down_revision = "rm07a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "reseller_commissions",
        sa.Column("order_id", sa.String(64), sa.ForeignKey("payment_orders.id"), primary_key=True),
        sa.Column("reseller_id", sa.String(64), sa.ForeignKey("resellers.id"), nullable=False),
        sa.Column("sales_member_id", sa.String(64)),
        sa.Column("amount_fen", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.Column("reversed_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["reseller_id", "sales_member_id"], ["reseller_members.reseller_id", "reseller_members.id"],
            name="fk_reseller_commissions_sales_member",
        ),
        sa.CheckConstraint("status IN ('pending', 'available', 'settled', 'reversed')",
                           name="ck_reseller_commissions_status"),
        sa.CheckConstraint("amount_fen >= 0 AND available_at >= paid_at", name="ck_reseller_commissions_amount_dates"),
    )
    op.create_index("ix_reseller_commissions_maturity", "reseller_commissions",
                    ["reseller_id", "status", "available_at"])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM reseller_commissions LIMIT 1")):
        raise RuntimeError("Export and preserve reseller commission history before removing the table")
    op.drop_table("reseller_commissions")
