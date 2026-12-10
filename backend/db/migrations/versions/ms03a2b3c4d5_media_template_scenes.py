"""File a media template under several types; ``scene`` stays the first of them."""
from alembic import op
import sqlalchemy as sa

from db.base import JSONType

revision = "ms03a2b3c4d5"
down_revision = "mw02a2b3c4d5"
branch_labels = None
depends_on = None


def upgrade():
    # Empty means "only the type in ``scene``", so existing rows need no rewrite.
    op.add_column("media_template_editions",
                  sa.Column("scenes", JSONType, nullable=False, server_default=sa.text("'[]'")))


def downgrade():
    op.drop_column("media_template_editions", "scenes")
