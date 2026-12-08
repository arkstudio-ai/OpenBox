"""Allow author submissions without a trial and record independent admin trials."""

from alembic import op
import sqlalchemy as sa

revision = "mt9c5e7f2a4b"
down_revision = "mw1a2b3c4d5e"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "media_template_admin_trials",
        sa.Column("session_id", sa.String(64), sa.ForeignKey("sessions.id"), primary_key=True),
        sa.Column("edition_id", sa.String(64), sa.ForeignKey("media_template_editions.id"), nullable=False),
        sa.Column("output_asset_id", sa.String(64), sa.ForeignKey("file_assets.id")),
        sa.Column("confirmed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("session_id", "edition_id", name="uq_media_template_admin_trial_edition"),
    )
    op.create_index("ix_media_template_admin_trials_edition_id", "media_template_admin_trials", ["edition_id"])
    op.alter_column("media_template_submissions", "trial_session_id", nullable=True)
    op.alter_column("media_template_reviews", "trial_session_id", nullable=True)
    op.add_column("media_template_reviews", sa.Column("admin_trial_session_id", sa.String(64)))
    op.create_foreign_key(
        "fk_media_template_reviews_admin_trial", "media_template_reviews", "media_template_admin_trials",
        ["admin_trial_session_id", "edition_id"], ["session_id", "edition_id"],
    )


def downgrade():
    # PostgreSQL rejects restoring NOT NULL once trial-free submissions exist.
    op.alter_column("media_template_submissions", "trial_session_id", nullable=False)
    op.alter_column("media_template_reviews", "trial_session_id", nullable=False)
    op.drop_constraint("fk_media_template_reviews_admin_trial", "media_template_reviews", type_="foreignkey")
    op.drop_column("media_template_reviews", "admin_trial_session_id")
    op.drop_table("media_template_admin_trials")
