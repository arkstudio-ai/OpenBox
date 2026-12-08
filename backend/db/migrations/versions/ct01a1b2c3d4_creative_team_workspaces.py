"""Mark workspaces whose usage is metered without a quota or a balance debit."""
from alembic import op
import sqlalchemy as sa

revision = "ct01a1b2c3d4"
down_revision = "rf06a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "creative_team_workspaces",
        sa.Column("workspace_id", sa.String(64), sa.ForeignKey("workspaces.id"), primary_key=True),
        sa.Column("granted_by", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("creative_team_workspaces")
