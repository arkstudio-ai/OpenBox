"""Store expiring invitations to accept a reseller sales membership."""
from alembic import op
import sqlalchemy as sa

revision = "rf06a1b2c3d4"
down_revision = "rf02a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "reseller_sales_invitations",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("reseller_id", sa.String(64), sa.ForeignKey("resellers.id"), nullable=False),
        sa.Column("inviter_member_id", sa.String(64), nullable=False),
        sa.Column("target", sa.String(64), nullable=False),
        sa.Column("target_user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("max_discount_bps", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(("reseller_id", "inviter_member_id"), ("reseller_members.reseller_id", "reseller_members.id"),
                                name="fk_reseller_sales_invitation_issuer"),
        sa.CheckConstraint("max_discount_bps BETWEEN 0 AND 10000", name="ck_reseller_invitation_discount"),
    )
    op.create_index("ix_reseller_sales_invitation_expiry", "reseller_sales_invitations", ["reseller_id", "expires_at"])


def downgrade():
    op.drop_table("reseller_sales_invitations")
