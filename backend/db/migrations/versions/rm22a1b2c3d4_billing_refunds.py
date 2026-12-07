"""Durable idempotency and audit snapshots for subscription refunds.

Revision ID: rm22a1b2c3d4
Revises: rm21a1b2c3d4
"""
from alembic import op
import sqlalchemy as sa

from db.base import JSONType

revision = "rm22a1b2c3d4"
down_revision = "rm21a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "billing_refunds",
        sa.Column("order_id", sa.String(64), sa.ForeignKey("payment_orders.id"), primary_key=True),
        sa.Column("request_id", sa.String(64), unique=True, nullable=False),
        sa.Column("initiated_by", sa.String(64), nullable=False),
        sa.Column("amount_fen", sa.BigInteger(), nullable=False),
        sa.Column("quote", JSONType, nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reclaimed_video_credits", sa.Numeric(28, 12)),
        sa.CheckConstraint("amount_fen > 0", name="ck_billing_refunds_positive"),
    )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM billing_refunds LIMIT 1")):
        raise RuntimeError("Refund request IDs and receipts must be retained")
    op.drop_table("billing_refunds")
