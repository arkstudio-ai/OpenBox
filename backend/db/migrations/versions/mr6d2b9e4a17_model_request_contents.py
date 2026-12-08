"""Store each distinct system fragment, tool-definition set and request addition once.

``model.requested`` cites them by digest (docs/plans/v2-review-fixes.md, 重构 6).
Additive: a release without it never reads the table.
"""
from alembic import op
import sqlalchemy as sa

revision = "mr6d2b9e4a17"
down_revision = "pg5e2c8a1f93"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "model_request_contents",
        sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('system', 'tools', 'addition')", name="ck_model_request_contents_kind"),
    )


def downgrade():
    op.drop_table("model_request_contents")
