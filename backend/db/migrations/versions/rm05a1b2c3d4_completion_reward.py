"""Keep the first verified delivery for each completion reward entry.

Revision ID: rm05a1b2c3d4
Revises: rm11a1b2c3d4
"""

import sqlalchemy as sa
from alembic import op

revision = "rm05a1b2c3d4"
down_revision = "rm11a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("billing_completion_deliveries",
        sa.Column("workspace_id", sa.String(64), sa.ForeignKey("workspaces.id"), primary_key=True),
        sa.Column("kind", sa.String(24), primary_key=True),
        sa.Column("part_id", sa.String(64), nullable=False),
        sa.Column("asset_id", sa.String(64), nullable=False),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('poster', 'menu', 'footage_edit')", name="ck_billing_completion_delivery_kind"),
        if_not_exists=True,
    )


def downgrade():
    # The preceding backend ignores these receipts. Retaining them preserves
    # entitlement evidence when the newer backend is installed again.
    pass
