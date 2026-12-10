"""Persist private creative-team motion workshop drafts."""
from alembic import op
import sqlalchemy as sa

from db.base import JSONType

revision = "mw02a2b3c4d5"
down_revision = "mm01a2b3c4d5"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "motion_workshops",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("workspace_id", sa.String(64), sa.ForeignKey("workspaces.id"), nullable=False),
        sa.Column("owner_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("session_id", sa.String(64), sa.ForeignKey("sessions.id"), nullable=False, unique=True),
        sa.Column("edition_id", sa.String(64), sa.ForeignKey("media_template_editions.id")),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("data", JSONType, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_motion_workshops_workspace_id", "motion_workshops", ["workspace_id"])
    op.create_index("ix_motion_workshops_owner_id", "motion_workshops", ["owner_id"])


def downgrade():
    # Published editions and stored evidence do not depend on this draft table.
    op.drop_table("motion_workshops")
