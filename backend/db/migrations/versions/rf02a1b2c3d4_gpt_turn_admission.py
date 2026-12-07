"""Persist GPT quota admission for a conversational turn.

Revision ID: rf02a1b2c3d4
Revises: rf07a1b2c3d4
"""
from alembic import op
import sqlalchemy as sa

revision = "rf02a1b2c3d4"
down_revision = "rf07a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    if "gpt_quota_admitted_at" not in {column["name"] for column in sa.inspect(op.get_bind()).get_columns("messages")}:
        op.add_column("messages", sa.Column("gpt_quota_admitted_at", sa.DateTime(), nullable=True))


def downgrade():
    op.drop_column("messages", "gpt_quota_admitted_at")
