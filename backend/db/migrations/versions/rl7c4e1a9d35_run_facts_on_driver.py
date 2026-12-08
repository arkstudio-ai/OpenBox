"""Give the Driver row the facts of the run it leases (migration A).

``agent_driver_states`` gains ``turn_epoch`` (the ``session_executions``
generation the run serves; NULL for a maintenance generation),
``run_origin`` and ``run_progress``. A run that is active while this runs
gets them from its execution row, where they are kept today. The
continuation candidates get the index they use once ``lease_until`` is gone.

Additive: a release without it never reads the columns, and this release
still writes the execution row's copies (docs/plans/run-single-lease.md,
实施步骤 1).
"""
from alembic import op
import sqlalchemy as sa

revision = "rl7c4e1a9d35"
down_revision = "mr6d2b9e4a17"
branch_labels = None
depends_on = None

#: The execution row of the run that holds the Driver row: same session,
#: owner and run. Correlated subqueries keep the statement portable
#: (PostgreSQL, and SQLite for the tests).
_SAME_RUN = (
    "FROM session_executions e WHERE e.session_id = agent_driver_states.session_id "
    "AND e.user_id = agent_driver_states.user_id AND e.run_id = agent_driver_states.run_id"
)

BACKFILL = (
    "UPDATE agent_driver_states SET "
    f"turn_epoch = (SELECT e.run_generation {_SAME_RUN}), "
    f"run_origin = (SELECT e.run_origin {_SAME_RUN}), "
    f"run_progress = (SELECT e.run_progress {_SAME_RUN}) "
    f"WHERE phase <> 'idle' AND EXISTS (SELECT 1 {_SAME_RUN})"
)


def upgrade():
    op.add_column("agent_driver_states", sa.Column("turn_epoch", sa.Integer(), nullable=True))
    op.add_column("agent_driver_states", sa.Column("run_origin", sa.String(16), nullable=True))
    op.add_column("agent_driver_states", sa.Column(
        "run_progress", sa.Boolean(), nullable=False, server_default=sa.false()))
    # A run reserved but not yet started has no execution row of its own: it
    # keeps NULL, which is what start_run will overwrite. A maintenance
    # generation never shares its run_id with an execution row.
    op.execute(BACKFILL)
    op.create_index("ix_session_executions_resume_due", "session_executions",
                    ["resume_pending", "next_attempt_at"])


def downgrade():
    # The execution row still holds every value; nothing is lost.
    op.drop_index("ix_session_executions_resume_due", table_name="session_executions")
    with op.batch_alter_table("agent_driver_states") as batch:
        batch.drop_column("run_progress")
        batch.drop_column("run_origin")
        batch.drop_column("turn_epoch")
