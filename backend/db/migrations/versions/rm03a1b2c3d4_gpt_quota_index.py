"""Index per-workspace GPT usage windows.

Revision ID: rm03a1b2c3d4
Revises: rm02a1b2c3d4
"""

from alembic import op

revision = "rm03a1b2c3d4"
down_revision = "rm02a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_usage_workspace_meter_created", "usage_events", ["workspace_id", "meter", "created_at"])


def downgrade():
    op.drop_index("ix_usage_workspace_meter_created", table_name="usage_events")
