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
    _set_trial_nullable(True)
    op.add_column("media_template_reviews", sa.Column("admin_trial_session_id", sa.String(64)))
    fk = ("fk_media_template_reviews_admin_trial", "media_template_admin_trials",
          ["admin_trial_session_id", "edition_id"], ["session_id", "edition_id"])
    if _postgresql():
        op.create_foreign_key(fk[0], "media_template_reviews", *fk[1:])
    else:
        with op.batch_alter_table("media_template_reviews") as batch:
            batch.create_foreign_key(*fk)


def downgrade():
    # PostgreSQL rejects restoring NOT NULL once trial-free submissions exist.
    _set_trial_nullable(False)
    if _postgresql():
        op.drop_constraint("fk_media_template_reviews_admin_trial", "media_template_reviews", type_="foreignkey")
        op.drop_column("media_template_reviews", "admin_trial_session_id")
    else:
        with op.batch_alter_table("media_template_reviews") as batch:
            batch.drop_constraint("fk_media_template_reviews_admin_trial", type_="foreignkey")
            batch.drop_column("admin_trial_session_id")
    op.drop_table("media_template_admin_trials")


def _postgresql() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def _set_trial_nullable(nullable: bool) -> None:
    """PostgreSQL alters the columns in place; SQLite has no ALTER COLUMN, so it rebuilds the tables."""
    for table in ("media_template_submissions", "media_template_reviews"):
        if _postgresql():
            op.alter_column(table, "trial_session_id", nullable=nullable)
        else:
            with op.batch_alter_table(table) as batch:
                batch.alter_column("trial_session_id", existing_type=sa.String(64), nullable=nullable)
