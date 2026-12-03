"""Bind replayed edit keys to the original paid composition."""

from alembic import op
import sqlalchemy as sa

revision = "va719d3c82ef"
down_revision = "mt8b4e6c1a2d"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "video_compose_aliases",
        sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("key", sa.String(180), primary_key=True),
        sa.Column("job_id", sa.String(64), sa.ForeignKey("video_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("intent_hash", sa.String(64), nullable=False),
    )


def downgrade():
    op.drop_table("video_compose_aliases")
