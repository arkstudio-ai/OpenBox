"""Monthly reseller statements and immutable paid line items.

Revision ID: rm24a1b2c3d4
Revises: rm22a1b2c3d4
"""
from alembic import op
import sqlalchemy as sa

revision = "rm24a1b2c3d4"
down_revision = "rm22a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "reseller_statements",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("reseller_id", sa.String(64), sa.ForeignKey("resellers.id"), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("total_fen", sa.BigInteger(), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("invoice_number", sa.String(128)),
        sa.Column("invoice_received_at", sa.DateTime(timezone=True)),
        sa.Column("payment_reference", sa.String(128)),
        sa.Column("paid_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("reseller_id", "month", name="uq_reseller_statements_month"),
    )
    op.create_table(
        "reseller_statement_lines",
        sa.Column("order_id", sa.String(64), sa.ForeignKey("reseller_commissions.order_id"), primary_key=True),
        sa.Column("kind", sa.String(12), primary_key=True),
        sa.Column("statement_id", sa.String(64), sa.ForeignKey("reseller_statements.id"), nullable=False),
        sa.Column("amount_fen", sa.BigInteger(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("(kind = 'commission' AND amount_fen >= 0) OR (kind = 'reversal' AND amount_fen <= 0)",
                           name="ck_reseller_statement_lines_kind_amount"),
    )
    op.create_index("ix_reseller_statement_lines_statement", "reseller_statement_lines",
                    ["statement_id", "occurred_at"])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM reseller_statements LIMIT 1")):
        raise RuntimeError("Preserve reseller statements before removing financial records")
    op.drop_table("reseller_statement_lines")
    op.drop_table("reseller_statements")
