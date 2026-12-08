"""Preserve the old ledger and convert video balances to 300 credits per CNY.

Revision ID: rm04a1b2c3d4
Revises: rm03a1b2c3d4
"""

from alembic import op
import sqlalchemy as sa

revision = "rm04a1b2c3d4"
down_revision = "rm03a1b2c3d4"
branch_labels = None
depends_on = None

_RATIO = 300
_HISTORY_TABLES = ("credit_ledger", "usage_events", "payment_orders")


def _active_run(connection):
    return connection.scalar(sa.text("SELECT MAX(id) FROM video_credit_conversion_runs WHERE active"))


def upgrade():
    from billing.denomination import check_deployment_denomination

    check_deployment_denomination(expected_ratio=_RATIO)
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        op.execute("LOCK TABLE credit_balances IN ACCESS EXCLUSIVE MODE")
    op.create_table("video_credit_conversion_runs",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        if_not_exists=True,
    )
    op.create_table("video_credit_balance_snapshots",
        sa.Column("run_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("workspace_id", sa.String(64), primary_key=True),
        sa.Column("balance", sa.Numeric(28, 12), nullable=False),
        if_not_exists=True,
    )
    for table in _HISTORY_TABLES:
        if "credits_per_cny" not in {col["name"] for col in sa.inspect(connection).get_columns(table)}:
            op.add_column(table, sa.Column("credits_per_cny", sa.Numeric(16, 0), nullable=False, server_default="1"))
    if _active_run(connection) is not None:
        return  # A completed Desktop run can be opened repeatedly.

    run = connection.scalar(sa.text("SELECT COALESCE(MAX(id), 0) + 1 FROM video_credit_conversion_runs"))
    params = {"run": run, "ratio": _RATIO}
    connection.execute(sa.text("INSERT INTO video_credit_conversion_runs (id, active) VALUES (:run, true)"), params)
    connection.execute(sa.text("""
        INSERT INTO video_credit_balance_snapshots (run_id, workspace_id, balance)
        SELECT :run, workspace_id, balance FROM credit_balances WHERE meter = 'video'
    """), params)
    connection.execute(sa.text("""
        UPDATE credit_balances
        SET balance = snapshot.balance * :ratio
        FROM video_credit_balance_snapshots AS snapshot
        WHERE meter = 'video' AND snapshot.run_id = :run
          AND snapshot.workspace_id = credit_balances.workspace_id
    """), params)


def downgrade():
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        # Keep verification and restoration atomic with respect to all writers.
        op.execute("LOCK TABLE credit_balances, credit_ledger, usage_events, payment_orders IN ACCESS EXCLUSIVE MODE")
    run = _active_run(connection)
    if run is None:
        raise RuntimeError("Cannot restore video balances without an active conversion snapshot")
    params = {"run": run, "ratio": _RATIO}
    drift = connection.scalar(sa.text("""
        SELECT 1
        FROM (SELECT workspace_id, balance FROM credit_balances WHERE meter = 'video') AS current
        FULL OUTER JOIN
            (SELECT workspace_id, balance FROM video_credit_balance_snapshots WHERE run_id = :run) AS snapshot
        ON current.workspace_id = snapshot.workspace_id
        WHERE current.workspace_id IS NULL OR snapshot.workspace_id IS NULL
           OR current.balance <> snapshot.balance * :ratio
        LIMIT 1
    """), params)
    if drift or any(connection.scalar(sa.text(f"SELECT 1 FROM {table} WHERE credits_per_cny <> 1 LIMIT 1"))
                    for table in _HISTORY_TABLES):
        raise RuntimeError("Video balance downgrade refused because billing activity followed conversion")
    connection.execute(sa.text("""
        UPDATE credit_balances
        SET balance = snapshot.balance
        FROM video_credit_balance_snapshots AS snapshot
        WHERE meter = 'video' AND snapshot.run_id = :run
          AND snapshot.workspace_id = credit_balances.workspace_id
    """), params)
    connection.execute(sa.text("UPDATE video_credit_conversion_runs SET active = false WHERE id = :run"), params)
    for table in reversed(_HISTORY_TABLES):
        op.drop_column(table, "credits_per_cny")
