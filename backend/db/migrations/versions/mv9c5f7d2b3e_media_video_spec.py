"""Persist confirmed creator video specifications on each edition."""
from alembic import op
import sqlalchemy as sa
from db.base import JSONType

revision = "mv9c5f7d2b3e"
down_revision = "mt8b4e6c1a2d"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("media_template_editions", sa.Column("video_spec", JSONType, nullable=True))


def downgrade():
    op.drop_column("media_template_editions", "video_spec")
