"""Record template and workshop deletion without changing pinned editions."""

from alembic import op
import sqlalchemy as sa

revision = "md04a2b3c4d5"
down_revision = "ms03a2b3c4d5"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("media_templates", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("motion_workshops", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("motion_workshops", "deleted_at")
    op.drop_column("media_templates", "deleted_at")
