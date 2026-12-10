"""File a media template under industries; an empty list is every industry."""
from alembic import op
import sqlalchemy as sa

from db.base import JSONType

revision = "mx2b3c4d5e6f"
down_revision = "ct01a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("media_template_editions",
                  sa.Column("industries", JSONType, nullable=False, server_default=sa.text("'[]'")))


def downgrade():
    op.drop_column("media_template_editions", "industries")
