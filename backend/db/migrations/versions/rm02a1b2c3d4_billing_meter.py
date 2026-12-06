"""Add billing meters while retaining the existing video balance and history.

Revision ID: rm02a1b2c3d4
Revises: mw1a2b3c4d5e
"""

from alembic import op
import sqlalchemy as sa

revision = "rm02a1b2c3d4"
down_revision = "mw1a2b3c4d5e"
branch_labels = None
depends_on = None

_TABLES = ("credit_balances", "credit_ledger", "usage_events")
_BALANCES = "credit_balances"
_BALANCE_PK = "pk_credit_balances"
_NAMING = {"pk": "pk_%(table_name)s"}


def upgrade():
    key = sa.inspect(op.get_bind()).get_pk_constraint(_BALANCES)["name"] or _BALANCE_PK
    for table in _TABLES:
        # A constant default backfills existing rows through PostgreSQL metadata.
        op.add_column(table, sa.Column("meter", sa.String(5), nullable=False, server_default="video"))
        with op.batch_alter_table(table, naming_convention=_NAMING) as batch:
            batch.create_check_constraint(f"ck_{table}_meter", "meter IN ('video', 'gpt')")
            if table == _BALANCES:
                batch.drop_constraint(key, type_="primary")
                batch.create_primary_key(_BALANCE_PK, ["workspace_id", "meter"])


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        # Keep the check and PK change atomic with respect to concurrent inserts.
        op.execute("LOCK TABLE credit_balances IN ACCESS EXCLUSIVE MODE")
    if connection.scalar(sa.text("SELECT 1 FROM credit_balances WHERE meter <> 'video' LIMIT 1")):
        raise RuntimeError("Billing meter downgrade refused: separate GPT balances exist")
    for table in reversed(_TABLES):
        with op.batch_alter_table(table, naming_convention=_NAMING) as batch:
            if table == _BALANCES:
                batch.drop_constraint(_BALANCE_PK, type_="primary")
                batch.create_primary_key(_BALANCE_PK, ["workspace_id"])
            batch.drop_constraint(f"ck_{table}_meter", type_="check")
            batch.drop_column("meter")
