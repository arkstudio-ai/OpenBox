"""Save the source trace and portable steps for a video template edition."""
from alembic import op
import sqlalchemy as sa

from db.base import JSONType

revision = "mw1a2b3c4d5e"
down_revision = "mv9c5f7d2b3e"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_video_jobs_output_asset", "video_jobs", ["output_asset_id"])
    op.create_index("ix_image_gen_cache_asset_id", "image_gen_cache", ["asset_id"])
    op.add_column("media_template_editions", sa.Column("source_workflow", JSONType, nullable=True))


def downgrade():
    op.drop_index("ix_video_jobs_output_asset", table_name="video_jobs")
    op.drop_index("ix_image_gen_cache_asset_id", table_name="image_gen_cache")
    op.drop_column("media_template_editions", "source_workflow")
