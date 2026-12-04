"""Reserve image spend before dispatch and retain its settlement evidence."""
from alembic import op
import sqlalchemy as sa
from db.base import JSONType

revision = "im24a7c9e31f"
down_revision = "va719d3c82ef"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("image_charge_reservations",
        sa.Column("key", sa.String(160), primary_key=True),
        sa.Column("workspace_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=False),
        sa.Column("first_asset_id", sa.String(64), nullable=False),
        sa.Column("asset_ids", JSONType(), nullable=False),
        sa.Column("model", sa.String(160), nullable=False), sa.Column("tier", sa.String(64)),
        sa.Column("credits", sa.Numeric(28, 12)), sa.Column("price", JSONType(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False), sa.Column("check_after", sa.DateTime(timezone=True), nullable=False))
    for name, columns in (("workspace", ["workspace_id", "created_at"]), ("session", ["session_id", "created_at"]),
                          ("recovery", ["check_after", "key"])):
        op.create_index("ix_image_charge_" + name, "image_charge_reservations", columns)


def downgrade():
    op.drop_table("image_charge_reservations")
