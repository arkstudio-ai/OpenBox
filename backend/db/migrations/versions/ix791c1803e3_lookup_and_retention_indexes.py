"""Index three reads that scanned their whole table; restart request body retention.

- ``video_jobs (session_id, status)``: the run end asks whether the session
  still has a video job in flight (``notifications.events.video_delivery_pending``).
- ``memory_index_state (user_id, workspace_id, index_generation)``: the index
  lag of one person's memory (``memory.retrieval.index_lag``).
- ``model_request_contents (created_at)``: the daily retention prune
  (``session.request_checkpoint.prune_model_request_contents``).

PostgreSQL builds them concurrently so writers are not blocked; the
statements before the first build commit on their own.

Builds before the retention prune (6173edc6) never refreshed a stored body's
``created_at`` when a request cited it again, so on a database they wrote the
time is a body's first citation, not its last. Every stored body restarts its
retention period at this upgrade, so the first prune keeps what recent requests
cite. A database without such rows (the table is new to v2) loses nothing.
"""
from alembic import op
import sqlalchemy as sa

revision = "ix791c1803e3"
down_revision = "mg09c4e7a2b1"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_video_jobs_session_status", "video_jobs", ["session_id", "status"]),
    ("ix_memory_index_state_scope", "memory_index_state", ["user_id", "workspace_id", "index_generation"]),
    ("ix_model_request_contents_created", "model_request_contents", ["created_at"]),
)


def upgrade():
    op.execute(sa.text("UPDATE model_request_contents SET created_at = CURRENT_TIMESTAMP"))
    if op.get_context().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            for name, table, columns in INDEXES:
                op.create_index(name, table, columns, postgresql_concurrently=True, if_not_exists=True)
    else:
        for name, table, columns in INDEXES:
            op.create_index(name, table, columns, if_not_exists=True)


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        with op.get_context().autocommit_block():
            for name, table, _ in INDEXES:
                op.drop_index(name, table_name=table, postgresql_concurrently=True, if_exists=True)
    else:
        for name, table, _ in INDEXES:
            op.drop_index(name, table_name=table, if_exists=True)
