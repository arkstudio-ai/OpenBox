"""Join the media admission and reseller revisions and retain image quote units."""

from alembic import op
import sqlalchemy as sa

revision = "fx07a3b562cd"
down_revision = ("cb24e8a7d319", "rm24a1b2c3d4")
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("billing_refunds", sa.Column("provider_confirmed_at", sa.DateTime(timezone=True)))
    # Pre-merge v2 holds were quoted at one credit per CNY. Keep their original
    # amount and admission timestamp, and convert exactly once at settlement.
    op.add_column("image_charge_reservations", sa.Column(
        "credits_per_cny", sa.Numeric(16, 0), nullable=False, server_default="1"))


def downgrade():
    conn = op.get_bind()
    if conn.scalar(sa.text("SELECT 1 FROM image_charge_reservations WHERE credits_per_cny <> 1 LIMIT 1")):
        raise RuntimeError("Settle image reservations in the new denomination before downgrade")
    if conn.scalar(sa.text("SELECT 1 FROM billing_refunds WHERE provider_confirmed_at IS NOT NULL AND completed_at IS NULL LIMIT 1")):
        raise RuntimeError("Reconcile confirmed refunds before downgrade")
    op.drop_column("billing_refunds", "provider_confirmed_at")
    op.drop_column("image_charge_reservations", "credits_per_cny")
