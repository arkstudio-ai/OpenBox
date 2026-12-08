"""Merge v2's media-billing branch with main's autopilot, turn-quota and reseller branch.

The two branches touch different tables, so either order upgrades cleanly.
"""

revision = "mx08d1a4c7e9"
down_revision = ("fx07a3b562cd", "rf06a1b2c3d4")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
