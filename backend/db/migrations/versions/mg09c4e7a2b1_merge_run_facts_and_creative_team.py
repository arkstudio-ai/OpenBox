"""Merge v2's run-facts branch with main's creative team workspaces.

``ct01a1b2c3d4`` was released from main on ``rf06a1b2c3d4``, so it keeps that
parent: a database that already applied it upgrades through v2's branch here.
The two branches touch different tables, so either order upgrades cleanly.
"""

revision = "mg09c4e7a2b1"
down_revision = ("rl7c4e1a9d35", "ct01a1b2c3d4")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
