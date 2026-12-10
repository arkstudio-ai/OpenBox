"""Store platform-owned motion template references and tags."""

from alembic import op
import sqlalchemy as sa

from db.base import JSONType

revision = "mm01a2b3c4d5"
down_revision = "ct01a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("media_template_editions", sa.Column("motion_spec", JSONType, nullable=True))
    op.add_column("media_template_editions", sa.Column("tags", JSONType, nullable=True))


def downgrade():
    # Old servers cannot render motion editions. Keep their lineage and previews off the catalogue.
    op.execute("UPDATE media_template_editions SET status = 'withdrawn' "
               "WHERE status = 'listed' AND video_spec ->> 'mode' = 'motion'")
    op.drop_column("media_template_editions", "tags")
    op.drop_column("media_template_editions", "motion_spec")
