"""Store marketing-autopilot budgets in video credits.

Revision ID: rf07a1b2c3d4
Revises: mtac6f8b1d2e
"""
from decimal import Decimal

from alembic import op
import sqlalchemy as sa

from db.base import JSONType

revision = "rf07a1b2c3d4"
down_revision = "mtac6f8b1d2e"
branch_labels = None
depends_on = None

_RATIO = Decimal(300)


def _convert(connection, *, upgrade):
    jobs = sa.table("cron_jobs", sa.column("id"), sa.column("template", JSONType()))
    for job_id, template in connection.execute(sa.select(jobs).where(jobs.c.template.is_not(None))).all():
        if not isinstance(template, dict) or template.get("kind", "marketing_autopilot") != "marketing_autopilot":
            continue
        cap = template.get("credits_cap_per_run")
        if cap is None or template.get("version", 1) != (1 if upgrade else 2):
            continue
        amount = Decimal(str(cap))
        amount = amount * _RATIO if upgrade else amount / _RATIO
        converted = {**template, "version": 2 if upgrade else 1, "credits_cap_per_run": format(amount.normalize(), "f")}
        connection.execute(jobs.update().where(jobs.c.id == job_id).values(template=converted))


def upgrade():
    _convert(op.get_bind(), upgrade=True)


def downgrade():
    _convert(op.get_bind(), upgrade=False)
