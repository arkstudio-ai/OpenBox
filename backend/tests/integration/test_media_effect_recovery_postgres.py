"""Paid image replay and provider lease renewal against a transactional database."""
import pytest

from tests.integration.test_billing_postgres import postgres
from tests.unit.test_effect_ledger import test_transient_heartbeat_revalidates_before_publishing_result
from tests.unit.test_image_batch_recovery import test_retry_reuses_unknown_receipt_until_a_new_human_input
from tests.unit.test_image_gen import fenced_image_env


@pytest.fixture(autouse=True)
def shadow_billing(postgres, monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "shadow")


async def test_upgrade_restores_image_admission_from_owned_effect_without_moving_the_charge(
        monkeypatch, fenced_image_env):
    from importlib import import_module
    from unittest.mock import AsyncMock
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.billing import UsageEvent
    from db.models.external_effect import ExternalEffect
    from tests.unit.test_image_gen import _seed_image_run
    from image.tools.generate import ImageGenArgs, execute

    migration = import_module("db.migrations.versions.cb24e8a7d319_media_admission_time")
    user, lease, context = await _seed_image_run("upgrade")
    ctx = context("upgrade-image")
    monkeypatch.setattr(fenced_image_env, "_call_provider", AsyncMock(return_value=[b"ready image"]))
    try:
        result = await execute(ImageGenArgs(prompt="draw a chair"), ctx)
        assert result.metadata["asset_ids"]
    finally:
        await lease.release(session_status="idle")

    def reapply(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            migration.upgrade()

    usage = select(UsageEvent).where(UsageEvent.idempotency_key == "image:upgrade-image")
    async with get_db_session() as db:
        event = await db.scalar(usage)
        charged = event.created_at, event.credits
        submitted = await db.scalar(select(ExternalEffect.submitting_at).where(ExternalEffect.tenant_id == user))
        await (await db.connection()).run_sync(reapply)
    async with get_db_session() as db:
        event = await db.scalar(usage)
        assert event.media_admitted_at == submitted and submitted is not None
        assert (event.created_at, event.credits) == charged
