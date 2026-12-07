"""Attribute late media settlements to their original admission."""
from alembic import op
import sqlalchemy as sa

revision = "cb24e8a7d319"
down_revision = "im24a7c9e31f"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("usage_events", sa.Column("media_admitted_at", sa.DateTime(timezone=True)))
    # Match only owned durable receipts. Preserve posting dates and balances.
    op.execute("""
        UPDATE usage_events AS u SET media_admitted_at =
            CASE WHEN j.kind IN ('compose','render') THEN coalesce(j.started_at, j.created_at) ELSE j.created_at END
        FROM video_jobs AS j
        WHERE u.session_id = j.session_id AND u.user_id = j.user_id AND (
            (u.kind = 'video_generate' AND j.kind = 'segment' AND u.idempotency_key = 'generate:' || j.id) OR
            (u.kind = 'video_compose' AND j.kind IN ('render','compose') AND u.idempotency_key = 'compose:' || j.id) OR
            (u.kind = 'video_transcribe' AND j.kind = 'stt' AND u.idempotency_key = 'transcribe:' || j.id))
    """)
    effects = sa.table("external_effects", sa.column("safe_context", sa.JSON),
                       sa.column("submitting_at"), sa.column("tenant_id"), sa.column("session_id"), sa.column("adapter"))
    usage = sa.table("usage_events", sa.column("kind"), sa.column("session_id"), sa.column("user_id"),
                     sa.column("idempotency_key"), sa.column("media_admitted_at"))
    key = effects.c.safe_context["billing_key"].as_string()
    original = sa.select(effects.c.tenant_id, effects.c.session_id, key.label("key"),
                         sa.func.min(effects.c.submitting_at).label("admitted_at")).where(
        effects.c.adapter == "image_gen", key != "image:", effects.c.submitting_at.is_not(None),
    ).group_by(effects.c.tenant_id, effects.c.session_id, key).having(sa.func.count() == 1).subquery()
    op.execute(usage.update().where(
        usage.c.kind == "image_gen", usage.c.user_id == original.c.tenant_id,
        usage.c.session_id == original.c.session_id, usage.c.idempotency_key == original.c.key,
    ).values(media_admitted_at=original.c.admitted_at))
    op.create_index("ix_usage_session_admission", "usage_events",
                    ["session_id", sa.text("coalesce(media_admitted_at, created_at)")])


def downgrade():
    op.drop_index("ix_usage_session_admission", table_name="usage_events")
    op.drop_column("usage_events", "media_admitted_at")
