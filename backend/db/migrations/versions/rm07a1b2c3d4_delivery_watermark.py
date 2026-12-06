"""Track private originals of watermarked deliveries.

Revision ID: rm07a1b2c3d4
Revises: rm05a1b2c3d4
"""
from alembic import op
import sqlalchemy as sa

revision = "rm07a1b2c3d4"
down_revision = "rm05a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("file_assets", sa.Column("watermark", sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM file_assets WHERE watermark IS NOT NULL LIMIT 1")):
        raise RuntimeError("Cannot downgrade while file assets retain links to private originals")
    op.drop_column("file_assets", "watermark")
