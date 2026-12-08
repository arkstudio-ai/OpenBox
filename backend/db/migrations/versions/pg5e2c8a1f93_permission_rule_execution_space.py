"""Remember an "always" grant for the kind of execution space it was given in.

Existing rows keep a NULL kind and are still honoured in every kind.
"""
from alembic import op
import sqlalchemy as sa

revision = "pg5e2c8a1f93"
down_revision = "mx08d1a4c7e9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("permission_rules", sa.Column("execution_space_kind", sa.String(32), nullable=True))


def downgrade():
    # Without the column a kind-scoped grant would answer every kind of its
    # project. Forget those grants instead; their users are asked again.
    op.execute("DELETE FROM permission_rules WHERE execution_space_kind IS NOT NULL")
    with op.batch_alter_table("permission_rules") as batch:
        batch.drop_column("execution_space_kind")
