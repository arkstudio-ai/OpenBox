"""Real PostgreSQL concurrency checks in a disposable, isolated local schema.

Enable with BILLING_TEST_POSTGRES_URL. This never writes application tables.
"""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from importlib import import_module
from decimal import Decimal
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import delete, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import db.base as base
from billing.gpt_quota import GPTQuotaExceeded, quota_for_workspace
from billing.payments import settle_payment
from billing.plans import plan_catalog
from billing.providers import PaidReceipt
from billing.service import BillingError, UsageMeter, lock_balance, now, post_ledger, precheck_balance
from billing.subscriptions import ensure_period_allowance
from core.identifier import ascending
from db.models.billing import BillingSubscription, CreditBalance, CreditLedger, PaymentOrder, UsageEvent
from db.repository.user_repo import PgUserRepo
from session.session import create_session


METER_MIGRATION = import_module("db.migrations.versions.rm02a1b2c3d4_billing_meter")
QUOTA_MIGRATION = import_module("db.migrations.versions.rm03a1b2c3d4_gpt_quota_index")
SCALE_MIGRATION = import_module("db.migrations.versions.rm04a1b2c3d4_video_credit_denomination")
REWARD_MIGRATION = import_module("db.migrations.versions.rm05a1b2c3d4_completion_reward")
RESELLER_MIGRATION = import_module("db.migrations.versions.rm11a1b2c3d4_reseller_schema")
WATERMARK_MIGRATION = import_module("db.migrations.versions.rm07a1b2c3d4_delivery_watermark")
COMMISSION_MIGRATION = import_module("db.migrations.versions.rm21a1b2c3d4_reseller_commissions")
REFUND_MIGRATION = import_module("db.migrations.versions.rm22a1b2c3d4_billing_refunds")
STATEMENT_MIGRATION = import_module("db.migrations.versions.rm24a1b2c3d4_reseller_statements")
AUTOPILOT_MIGRATION = import_module("db.migrations.versions.rf07a1b2c3d4_autopilot_budget_units")
TURN_QUOTA_MIGRATION = import_module("db.migrations.versions.rf02a1b2c3d4_gpt_turn_admission")
INVITATION_MIGRATION = import_module("db.migrations.versions.rf06a1b2c3d4_reseller_sales_invitations")


def create_migrated_schema(connection):
    billing_tables = {"image_charge_reservations", "credit_balances", "credit_ledger", "payment_orders", "usage_events", "billing_subscriptions", "payment_order_requests", "desktop_activations", "pricing_rules"}
    billing_tables.add("billing_completion_deliveries")
    billing_tables.update(RESELLER_MIGRATION.RESELLER_TABLES)
    billing_tables.add("reseller_commissions")
    billing_tables.add("billing_refunds")
    billing_tables.update(("reseller_statements", "reseller_statement_lines"))
    billing_tables.add("reseller_sales_invitations")
    base.Base.metadata.create_all(connection, tables=[
        table for table in base.Base.metadata.sorted_tables if table.name not in billing_tables
    ])
    # Exercise the shipped migration, not ORM create_all for the billing tables.
    migration = import_module("db.migrations.versions.a8c0e2f4b6d9_credit_billing")
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        import_module("db.migrations.versions.im24a7c9e31f_image_charge_reservations").upgrade()
        import_module("db.migrations.versions.cb24e8a7d319_media_admission_time").upgrade()
        import_module("db.migrations.versions.b9d1f3a5c7e9_subscription_plans").upgrade()
        import_module("db.migrations.versions.c0e2f4a6b8d0_payment_request_aliases").upgrade()
        import_module("db.migrations.versions.d1f3a5b7c9e1_cancel_uncreated_orders").upgrade()
        import_module("db.migrations.versions.a4b6c8d0e2f5_desktop_activation_outbox").upgrade()
        import_module("db.migrations.versions.f8b3d6a1c092_admin_subscription_management").upgrade()
        import_module("db.migrations.versions.pd17c8d9e0f1_pricing_rules").upgrade()
        METER_MIGRATION.upgrade()
        QUOTA_MIGRATION.upgrade()
        SCALE_MIGRATION.upgrade()
        RESELLER_MIGRATION.upgrade()
        REWARD_MIGRATION.upgrade()
        # The fixture builds file_assets from metadata before billing migrations.
        WATERMARK_MIGRATION.downgrade()
        WATERMARK_MIGRATION.upgrade()
        COMMISSION_MIGRATION.upgrade()
        REFUND_MIGRATION.upgrade()
        STATEMENT_MIGRATION.upgrade()
        import_module("db.migrations.versions.fx07a3b562cd_merge_media_billing").upgrade()
        AUTOPILOT_MIGRATION.upgrade()
        TURN_QUOTA_MIGRATION.downgrade()
        TURN_QUOTA_MIGRATION.upgrade()
        TURN_QUOTA_MIGRATION.downgrade()
        TURN_QUOTA_MIGRATION.upgrade()
        INVITATION_MIGRATION.upgrade()
        INVITATION_MIGRATION.downgrade()
        INVITATION_MIGRATION.upgrade()


@pytest.fixture
async def postgres(monkeypatch):
    url = os.environ.get("BILLING_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Local PostgreSQL URL is not configured")
    assert make_url(url).host in {"localhost", "127.0.0.1"}
    schema = "billing_test_" + uuid4().hex
    admin = create_async_engine(url)
    previous_engine, previous_factory = base._engine, base._session_factory
    async with admin.begin() as conn:
        await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.run_sync(create_migrated_schema)
        base._engine = engine
        base._session_factory = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setenv("BILLING_MODE", "enforce")
        yield
    finally:
        base._engine, base._session_factory = previous_engine, previous_factory
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin.dispose()


async def new_account():
    user = await PgUserRepo().create(id=ascending("u"), username=uuid4().hex, password_hash="unused")
    session = await create_session(user_id=user["id"], title="Concurrency", model="gpt-5.6-luna")
    return user, session


async def test_coupon_concurrent_checkout_has_one_active_reservation(postgres, monkeypatch):
    from billing import providers
    from billing.providers import Checkout
    from tests.unit.test_reseller_attribution import new_reseller, seed_customer
    from tests.unit.test_reseller_checkout import checkout, offer

    class Gateway:
        confirmation_mode = "query"

        async def create_checkout(self, *, order_id, **kwargs):
            return Checkout("https://fixture.invalid/" + order_id, order_id)

        async def query_payment(self, order_id):
            return None

    monkeypatch.setattr(providers, "_registered", {"test": Gateway()})
    platform, _ = await new_account()
    reseller, _ = await new_reseller(platform, roles=())
    coupon = await offer(platform, reseller)
    buyers = [await seed_customer(reseller, None, now()) for _ in range(2)]
    results = await asyncio.gather(*(checkout(buyer, coupon["code"]) for buyer in buyers), return_exceptions=True)
    assert sum(isinstance(result, dict) for result in results) == 1, results
    [error] = [result for result in results if isinstance(result, BillingError)]
    assert error.code == "RESELLER_COUPON_RESERVED"
    async with base.get_db_session() as db:
        orders = (await db.scalars(select(PaymentOrder).where(
            PaymentOrder.reseller_coupon_id == coupon["id"],
        ))).all()
        assert len(orders) == 1 and orders[0].status == "pending"


async def order_for(user):
    async with base.get_db_session() as db:
        order = PaymentOrder(id=ascending("pay"), workspace_id=user["default_workspace_id"], user_id=user["id"],
            request_key=uuid4().hex, provider="test", amount_fen=1000, currency="CNY", credits=Decimal(10),
            status="pending", created_at=now())
        db.add(order)
    return order


async def test_autopilot_budget_migration_round_trip(postgres):
    from db.models.cron import CronJob

    user, _ = await new_account()
    job_id = ascending("cron")
    light_job_id = ascending("cron")
    original = {"credits_cap_per_run": "4.88", "account_profile": "demo"}
    light = {"kind": "light_autopilot", "credits_cap_per_run": "10"}

    def run_migration(connection, operation):
        with Operations.context(MigrationContext.configure(connection)):
            operation()

    async with base._engine.begin() as connection:
        await connection.run_sync(run_migration, AUTOPILOT_MIGRATION.downgrade)
        for ident, template in ((job_id, original), (light_job_id, light)):
            await connection.execute(CronJob.__table__.insert().values(id=ident, user_id=user["id"],
                workspace_id=user["default_workspace_id"], name="Demo", task_prompt="Run",
                schedule={"kind": "every", "every_ms": 300000}, template=template,
                created_at=now().replace(tzinfo=None), updated_at=now().replace(tzinfo=None)))
    for operation, expected in (
        (AUTOPILOT_MIGRATION.upgrade, {**original, "version": 2, "credits_cap_per_run": "1464"}),
        (AUTOPILOT_MIGRATION.upgrade, {**original, "version": 2, "credits_cap_per_run": "1464"}),
        (AUTOPILOT_MIGRATION.downgrade, {**original, "version": 1}),
        (AUTOPILOT_MIGRATION.upgrade, {**original, "version": 2, "credits_cap_per_run": "1464"}),
    ):
        async with base._engine.begin() as connection:
            await connection.run_sync(run_migration, operation)
            rows = dict((await connection.execute(select(CronJob.id, CronJob.template))).all())
            assert rows == {job_id: expected, light_job_id: light}


async def test_concurrent_receipts_and_usage_have_no_lost_or_duplicate_credits(postgres):
    user, session = await new_account()
    order = await order_for(user)
    receipt = PaidReceipt(order_id=order.id, payment_id="one-payment", amount_fen=1000, currency="CNY", status="paid")
    receipts = await asyncio.gather(*(settle_payment("test", receipt) for _ in range(12)))
    assert sum(not result["duplicate"] for result in receipts) == 1
    meters = await asyncio.gather(*(UsageMeter.start(model_id=session.model, session_id=session.id, kind="asset_description") for _ in range(12)))
    await asyncio.gather(*(meter.finish({"input": 1000, "output": 100}) for meter in meters))
    # Concurrent re-delivery of the same usage must also be idempotent.
    await asyncio.gather(*(meters[0].finish({"input": 1000, "output": 100}) for _ in range(12)))
    async with base.get_db_session() as db:
        account = await db.get(CreditBalance, (user["default_workspace_id"], "video"))
        assert account.balance == Decimal("9.99616") * 300  # old top-up receipt minus native video usage
        assert await db.scalar(select(func.count()).select_from(CreditLedger)) == 13
        assert await db.scalar(select(func.sum(CreditLedger.amount))) == account.balance


async def test_legacy_api_weekly_grant_uses_the_existing_key_and_never_grants_to_ordinary_calls(postgres, monkeypatch):
    user, _session = await new_account()
    wid = user["default_workspace_id"]
    clock = [datetime(2027, 1, 3, 15, tzinfo=timezone.utc)]
    monkeypatch.setattr("billing.service.now", lambda: clock[0])
    with pytest.raises(BillingError) as refused:
        await precheck_balance(wid)
    assert refused.value.code == "INSUFFICIENT_CREDITS"
    await asyncio.gather(*(precheck_balance(wid, legacy_partner_weekly=True) for _ in range(12)))

    # Consume the previous week's balance. An ordinary product check on
    # Monday Beijing time still must not pay out before an API request.
    async with base.get_db_session() as db:
        account = await lock_balance(db, wid)
        assert account.balance == 3000
        post_ledger(db, account, amount=-account.balance, kind="usage", reference_id="previous-week", key=uuid4().hex)
    clock[0] += timedelta(hours=1)
    with pytest.raises(BillingError) as refused:
        await precheck_balance(wid)
    assert refused.value.code == "INSUFFICIENT_CREDITS"
    await asyncio.gather(*(precheck_balance(wid, legacy_partner_weekly=True) for _ in range(12)))
    async with base.get_db_session() as db:
        entries = (await db.scalars(select(CreditLedger).where(CreditLedger.workspace_id == wid,
                                                               CreditLedger.kind == "allowance"))).all()
        assert {entry.idempotency_key for entry in entries} == {
            f"allowance:{wid}:free:2026-12-28", f"allowance:{wid}:free:2027-01-04",
        }
        assert len(entries) == 2 and all(entry.amount == 3000 for entry in entries)
        assert (await db.get(CreditBalance, (wid, "video"))).balance == 3000


async def test_meter_migration_preserves_existing_rows_through_round_trip(postgres):
    user, session = await new_account()
    order = await order_for(user)
    await settle_payment("test", PaidReceipt(order_id=order.id, payment_id="meter-payment",
        amount_fen=1000, currency="CNY", status="paid"))
    meter = await UsageMeter.start(model_id=session.model, session_id=session.id, kind="asset_description")
    await meter.finish({"input": 1000, "output": 100})

    def check_cycle(connection):
        with Operations.context(MigrationContext.configure(connection)):
            QUOTA_MIGRATION.downgrade()
            METER_MIGRATION.downgrade()

            def snapshot():
                amounts = {
                    "credit_balances": "balance",
                    "credit_ledger": "amount, balance_after",
                    "usage_events": "credits, cost_credits, tokens, pricing",
                }
                key = {"credit_balances": "workspace_id", "credit_ledger": "id", "usage_events": "id"}
                return {table: connection.execute(text(
                    f"SELECT {key[table]}, {fields} FROM {table} ORDER BY {key[table]}"
                )).all() for table, fields in amounts.items()}

            old = snapshot()
            assert all(old.values())
            assert inspect(connection).get_pk_constraint("credit_balances")["constrained_columns"] == ["workspace_id"]
            for _ in range(2):
                METER_MIGRATION.upgrade()
                assert inspect(connection).get_pk_constraint("credit_balances")["constrained_columns"] == ["workspace_id", "meter"]
                assert snapshot() == old
                for table in old:
                    assert connection.scalars(text(f"SELECT DISTINCT meter FROM {table}")).all() == ["video"]
                METER_MIGRATION.downgrade()
                assert snapshot() == old
            METER_MIGRATION.upgrade()
            QUOTA_MIGRATION.upgrade()

    async with base._engine.begin() as connection:
        await connection.run_sync(check_cycle)


async def test_weekly_gpt_quota_blocks_new_work_but_settles_in_flight_and_keeps_video(postgres, monkeypatch):
    _, session = await new_account()
    boundary = datetime(2027, 1, 3, 16, tzinfo=timezone.utc)  # Monday, Beijing
    clock = [boundary - timedelta(seconds=1)]
    monkeypatch.setattr("billing.service.now", lambda: clock[0])
    plan = plan_catalog().plan("pro").model_copy(update={"gpt_weekly_allowance": Decimal("0.00032")})
    async with base.get_db_session() as db:
        db.add(BillingSubscription(workspace_id=session.workspace_id, plan_id=plan.id, cycle="monthly",
            plan=plan.model_dump(mode="json"), starts_at=boundary - timedelta(days=20),
            ends_at=boundary + timedelta(days=10)))
        video = await lock_balance(db, session.workspace_id)
        await ensure_period_allowance(db, video, clock[0])

    args = {"model_id": session.model, "session_id": session.id}
    video_meter = await UsageMeter.start(**args, kind="asset_description")
    charged_video = await video_meter.finish({"input": 1000, "output": 100})
    first, in_flight = await asyncio.gather(UsageMeter.start(**args), UsageMeter.start(**args))
    charged_gpt = await first.finish({"input": 1000, "output": 100})
    with pytest.raises(GPTQuotaExceeded) as failure:
        await UsageMeter.start(**args)
    assert failure.value.code == "GPT_QUOTA_EXHAUSTED"
    assert failure.value.reset_at == boundary.isoformat()
    results = await asyncio.gather(*(in_flight.finish({"input": 1000, "output": 100}) for _ in range(12)))
    assert results == [charged_gpt] * 12

    async with base.get_db_session() as db:
        video = await db.get(CreditBalance, (session.workspace_id, "video"))
        assert video.balance == plan.monthly_video_credits - charged_video
        assert await db.get(CreditBalance, (session.workspace_id, "gpt")) is None
        assert await db.scalar(select(func.count()).select_from(CreditLedger).where(
            CreditLedger.reference_id.in_((first.event_id, in_flight.event_id)))) == 0
        quota = await quota_for_workspace(db, session.workspace_id, clock[0])
        assert quota.limit == charged_gpt and quota.used == charged_gpt * 2
        assert quota.public() == {"used_percent": 100, "reset_at": boundary}
    clock[0] = boundary
    assert await UsageMeter.start(**args) is not None
    async with base.get_db_session() as db:
        quota = await quota_for_workspace(db, session.workspace_id, clock[0])
        assert quota.public()["used_percent"] == 0


async def test_separate_meter_balances_still_prevent_loss_on_downgrade(postgres):
    _, session = await new_account()
    async with base.get_db_session() as db:
        video = await lock_balance(db, session.workspace_id)
        gpt = await lock_balance(db, session.workspace_id, meter="gpt")
        await ensure_period_allowance(db, gpt, meter="gpt")
        assert gpt.balance == 0
        with pytest.raises(ValueError, match="must match"):
            post_ledger(db, gpt, amount=Decimal("1"), kind="test", reference_id="test", key="test")
        post_ledger(db, gpt, amount=Decimal("1"), kind="test", reference_id="test", key="test", meter="gpt")
        assert video.balance == 0
        assert gpt.balance == 1

    def refuse_data_loss(connection):
        with Operations.context(MigrationContext.configure(connection)):
            with pytest.raises(RuntimeError, match="separate GPT balances"):
                METER_MIGRATION.downgrade()

    async with base._engine.begin() as connection:
        await connection.run_sync(refuse_data_loss)


@pytest.mark.parametrize("source", ["rates", "plans"])
async def test_rm04_checks_mounted_denominations_before_touching_balances(postgres, monkeypatch, tmp_path, source):
    import json
    from billing.pricing import bundled_catalogue

    if source == "rates":
        config = dict(bundled_catalogue(), credits_per_cny=1)
        key = "BILLING_RATES_FILE"
    else:
        config = plan_catalog().model_dump(mode="json")
        config["topup"]["credits_per_yuan"] = "1"
        key = "BILLING_PLANS_FILE"
    path = tmp_path / f"{source}.json"
    path.write_text(json.dumps(config))
    monkeypatch.setenv(key, str(path))
    _, session = await new_account()
    workspace = {"workspace": session.workspace_id}

    def migration_fails_without_converting(connection):
        with Operations.context(MigrationContext.configure(connection)):
            SCALE_MIGRATION.downgrade()
            connection.execute(text("INSERT INTO credit_balances (workspace_id, meter, balance, updated_at) "
                                    "VALUES (:workspace, 'video', 12.375, now())"), workspace)
            with pytest.raises(RuntimeError, match="Video balances use 300"):
                SCALE_MIGRATION.upgrade()
            assert connection.scalar(text("SELECT balance FROM credit_balances WHERE workspace_id = :workspace"),
                                     workspace) == Decimal("12.375")
            assert connection.scalar(text("SELECT COUNT(*) FROM video_credit_conversion_runs WHERE active")) == 0

    async with base._engine.begin() as connection:
        await connection.run_sync(migration_fails_without_converting)


async def test_video_credit_scale_snapshots_old_money_and_runs_once(postgres):
    _, session = await new_account()
    params = {"workspace": session.workspace_id, "user": session.user_id, "session": session.id}

    def check_cycle(connection):
        with Operations.context(MigrationContext.configure(connection)):
            SCALE_MIGRATION.downgrade()
            connection.execute(text("INSERT INTO credit_balances (workspace_id, meter, balance, updated_at) "
                                    "VALUES (:workspace, 'video', 12.375, now()), (:workspace, 'gpt', 4, now())"), params)
            connection.execute(text("INSERT INTO credit_ledger (id, workspace_id, idempotency_key, kind, amount, "
                                    "balance_after, reference_id, created_at) "
                                    "VALUES ('old-ledger', :workspace, 'old-ledger', 'topup', 12.375, 12.375, 'old', now())"), params)
            connection.execute(text("INSERT INTO usage_events (id, idempotency_key, workspace_id, user_id, session_id, "
                                    "session_title, model_id, kind, tokens, total_tokens, credits, cost_credits, status, "
                                    "pricing, created_at) VALUES ('old-usage', 'old-usage', :workspace, :user, :session, "
                                    "'test', 'ims', 'video_compose', '{}', 0, 0.375, 0.25, 'charged', '{}', now())"), params)

            for _ in range(2):
                SCALE_MIGRATION.upgrade()
                SCALE_MIGRATION.upgrade()
                assert connection.execute(text("SELECT meter, balance FROM credit_balances ORDER BY meter")).all() == [
                    ("gpt", Decimal("4")), ("video", Decimal("3712.5")),
                ]
                assert connection.execute(text(
                    "SELECT snapshot.balance FROM video_credit_balance_snapshots AS snapshot "
                    "JOIN video_credit_conversion_runs AS run ON run.id = snapshot.run_id WHERE run.active"
                )).all() == [(Decimal("12.375"),)]
                assert connection.execute(text("SELECT amount, balance_after, credits_per_cny FROM credit_ledger")).one() == (
                    Decimal("12.375"), Decimal("12.375"), 1,
                )
                assert connection.execute(text("SELECT credits, cost_credits, credits_per_cny FROM usage_events")).one() == (
                    Decimal("0.375"), Decimal("0.25"), 1,
                )
                SCALE_MIGRATION.downgrade()
                assert connection.scalar(text("SELECT balance FROM credit_balances WHERE meter = 'video'")) == Decimal("12.375")

            assert connection.scalar(text("SELECT COUNT(*) FROM video_credit_balance_snapshots")) == 2
            SCALE_MIGRATION.upgrade()

    async with base._engine.begin() as connection:
        await connection.run_sync(check_cycle)


async def test_completion_reward_counts_only_delivered_outputs_and_pays_once(postgres):
    from billing.signup_gift import grant_signup_gift
    from db.models.billing import BillingCompletionDelivery
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from models.message import FilePart, FileRelation
    from session.session import create_assistant_message, create_user_message, save_part

    user, _ = await new_account()
    workspace = user["default_workspace_id"]
    assert await grant_signup_gift(workspace, user["id"]) == 6600
    assert await grant_signup_gift(workspace, user["id"]) is None

    async def output(entry, media_type, role, relation_kind):
        session = await create_session(user_id=user["id"], title=entry, light_entry=entry)
        prompt = await create_user_message(session_id=session.id, user_id=user["id"], text="test delivery", agent="build")
        message = await create_assistant_message(session.id, prompt.id, user_id=user["id"], model_id=None)
        asset_id = ascending("asset")
        metadata = {}
        async with base.get_db_session() as db:
            db.add(FileAsset(id=asset_id, user_id=user["id"], workspace_id=workspace, session_id=session.id,
                name="output", oss_key=f"test/{asset_id}", mime=media_type, size=10,
                status="ready", source="agent", transient=False, created_at=now()))
            if entry == "footage_edit":
                await db.flush()
                job_id = ascending("job")
                db.add(VideoJob(id=job_id, user_id=user["id"], session_id=session.id, kind="compose",
                    idempotency_key=job_id, status="completed", output_asset_id=asset_id,
                    created_at=now(), updated_at=now()))
                metadata["job_id"] = job_id
        return FilePart(asset_id=asset_id, mime_type=media_type, session_id=session.id,
                        message_id=message.id, relation=FileRelation(role=role, kind=relation_kind, metadata=metadata))

    poster = await output("poster", "image/png", "result", "generated_image")
    preview = await output("menu", "image/png", "result", "generated_image")
    menu = await output("menu", "application/pdf", "result", "exported_pdf")
    cut = await output("footage_edit", "video/mp4", "final", "video_final")
    await save_part(poster, is_new=True, user_id=user["id"])
    await save_part(preview, is_new=True, user_id=user["id"])
    await save_part(menu, is_new=True, user_id=user["id"])
    async with base.get_db_session() as db:
        account = await db.get(CreditBalance, (workspace, "video"))
        assert account.balance == 6600
        quota = await quota_for_workspace(db, workspace, now())
        assert quota.limit == 15 and quota.reset_at is None

    await asyncio.gather(*(save_part(cut, is_new=True, user_id=user["id"]) for _ in range(12)))
    def round_trip(connection):
        with Operations.context(MigrationContext.configure(connection)):
            REWARD_MIGRATION.downgrade()
            REWARD_MIGRATION.upgrade()

    async with base._engine.begin() as connection:
        await connection.run_sync(round_trip)
    async with base.get_db_session() as db:
        account = await db.get(CreditBalance, (workspace, "video"))
        assert account.balance == 11_400
        rows = (await db.scalars(select(CreditLedger).where(
            CreditLedger.workspace_id == workspace, CreditLedger.kind == "completion_reward",
        ))).all()
        assert [row.amount for row in rows] == [Decimal(4800)]
        facts = set((await db.scalars(select(BillingCompletionDelivery.kind).where(
            BillingCompletionDelivery.workspace_id == workspace,
        ))).all())
        assert facts == {"poster", "menu", "footage_edit"}
        assert (await quota_for_workspace(db, workspace, now())).limit == 20


async def test_same_payment_cannot_fund_two_workspaces_even_when_callbacks_race(postgres):
    one, _ = await new_account()
    two, _ = await new_account()
    orders = [await order_for(user) for user in (one, two)]
    receipts = [PaidReceipt(order_id=order.id, payment_id="shared-payment", amount_fen=1000, currency="CNY", status="paid") for order in orders]
    results = await asyncio.gather(*(settle_payment("test", receipt) for receipt in receipts), return_exceptions=True)
    assert sum(isinstance(result, BillingError) for result in results) == 1
    async with base.get_db_session() as db:
        assert await db.scalar(select(func.sum(CreditBalance.balance))) == 3_000
        assert await db.scalar(select(func.count()).select_from(CreditLedger)) == 1


async def test_subscription_callbacks_grant_once_and_preserve_queued_terms(postgres, monkeypatch):
    import sandbox.desktop_activation as activation
    monkeypatch.setattr(activation, "subscription_sandbox_enabled", lambda: True)
    user, _ = await new_account()

    async def plan_order(plan_id):
        plan = plan_catalog().plan(plan_id)
        async with base.get_db_session() as db:
            order = PaymentOrder(id=ascending("pay"), workspace_id=user["default_workspace_id"], user_id=user["id"],
                request_key=uuid4().hex, provider="test", amount_fen=plan.prices_fen["monthly"],
                currency="CNY", credits=plan.monthly_video_credits, credits_per_cny=300, kind="subscription", status="pending", created_at=now(),
                product={"plan": plan.model_dump(mode="json"), "cycle": "monthly", "version": "test"})
            db.add(order)
        return order

    one = await plan_order("pro")
    receipt = PaidReceipt(order_id=one.id, payment_id="subscription-one", amount_fen=one.amount_fen, currency="CNY", status="paid")
    results = await asyncio.gather(*(settle_payment("test", receipt) for _ in range(12)))
    assert sum(not result["duplicate"] for result in results) == 1
    next_orders = [await plan_order("max") for _ in range(2)]
    await asyncio.gather(*(settle_payment("test", PaidReceipt(order_id=order.id, payment_id=order.id,
        amount_fen=order.amount_fen, currency="CNY", status="paid")) for order in next_orders))
    async with base.get_db_session() as db:
        terms = (await db.scalars(select(BillingSubscription).order_by(BillingSubscription.starts_at))).all()
        assert len(terms) == 3
        assert terms[0].ends_at == terms[1].starts_at
        assert terms[1].ends_at == terms[2].starts_at
        assert (await db.get(CreditBalance, (user["default_workspace_id"], "video"))).balance == 52_500
        assert await db.scalar(select(func.count()).select_from(CreditLedger)) == 1
        from db.models.desktop_activation import DesktopActivation
        assert await db.scalar(select(func.count()).select_from(DesktopActivation)) == 1
        job = await db.get(DesktopActivation, user["default_workspace_id"])
        assert job.state == "queued" and job.lease_until is None

    async with base.get_db_session() as db:
        await db.execute(delete(DesktopActivation))  # This test owns its isolated schema.
    await asyncio.gather(*(activation.DesktopActivationService().backfill() for _ in range(3)))
    async with base.get_db_session() as db:
        assert await db.scalar(select(func.count()).select_from(DesktopActivation)) == 1

    # Multiple worker processes contend on a real PostgreSQL UPDATE, not an
    # in-process lock. Only one may perform the cloud workflow.
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []
    async def advance(self, workspace_id, token):
        calls.append(token)
        entered.set()
        await release.wait()
        await self._save(workspace_id, token, state="ready", step="ready")
    monkeypatch.setattr(activation.DesktopActivationService, "_advance", advance)
    worker = activation.DesktopActivationService()
    task = asyncio.create_task(worker.process(user["default_workspace_id"]))
    await entered.wait()
    try:
        assert not any(await asyncio.gather(*(
            activation.DesktopActivationService().process(user["default_workspace_id"]) for _ in range(8)
        )))
    finally:
        release.set()
        await task
    assert len(calls) == 1

async def test_different_request_keys_race_to_one_pending_order_and_stay_idempotent(postgres, monkeypatch):
    from billing import providers
    from billing.payments import create_order
    from billing.providers import Checkout
    from db.models.billing import PaymentOrderRequest
    monkeypatch.setenv("PAYMENT_PUBLIC_BASE_URL", "https://app.example.test")
    monkeypatch.setenv("PAYMENT_PROVIDERS_JSON", "{}")
    monkeypatch.delenv("BILLING_PLANS_FILE", raising=False)
    class Provider:
        display_name = "Test"
        async def create_checkout(self, **kwargs):
            return Checkout("https://checkout.example.test/" + kwargs["order_id"], kwargs["order_id"])
    monkeypatch.setattr(providers, "_registered", {"test": Provider()})
    user, _ = await new_account()
    keys = [uuid4().hex for _ in range(12)]
    async def checkout(key):
        return await create_order(workspace_id=user["default_workspace_id"], user_id=user["id"],
            provider_name="test", request_key=key, kind="subscription", plan_id="pro", cycle="monthly")
    orders = await asyncio.gather(*(checkout(key) for key in keys))
    assert len({order["id"] for order in orders}) == 1
    order = orders[0]
    await settle_payment("test", PaidReceipt(order_id=order["id"], payment_id="concurrent-checkout",
        amount_fen=order["amount_fen"], currency="CNY", status="paid"))
    replayed = await asyncio.gather(*(checkout(key) for key in keys))
    assert all(item["id"] == order["id"] and item["status"] == "paid" for item in replayed)
    async with base.get_db_session() as db:
        assert await db.scalar(select(func.count()).select_from(PaymentOrderRequest).where(
            PaymentOrderRequest.order_id == order["id"])) == len(keys)
        assert (await db.get(CreditBalance, (user["default_workspace_id"], "video"))).balance == 52_500


async def test_uncreated_cancellation_keeps_timezone_and_cannot_overwrite_a_racing_payment(postgres):
    from datetime import timedelta
    from billing.payments import cancel_uncreated_order, order_view
    from billing.providers import TradeNotCreated
    user, _ = await new_account()
    order = await order_for(user)
    await cancel_uncreated_order("test", TradeNotCreated(order.id))
    async with base.get_db_session() as db:
        saved = await db.get(PaymentOrder, order.id)
        assert saved.cancelled_at.utcoffset() == timedelta(0)
        assert order_view(saved)["reconcile_required"] is True
    receipt = PaidReceipt(order_id=order.id, payment_id="late-" + order.id, amount_fen=1000, currency="CNY", status="paid")
    await asyncio.gather(settle_payment("test", receipt), cancel_uncreated_order("test", TradeNotCreated(order.id)))
    async with base.get_db_session() as db:
        saved = await db.get(PaymentOrder, order.id)
        assert saved.status == "paid" and order_view(saved)["reconcile_required"] is False
        assert (await db.get(CreditBalance, (user["default_workspace_id"], "video"))).balance == 3_000


@pytest.mark.parametrize("limiting", ["balance", "session_cap"])
async def test_image_reservations_across_workers_and_idempotent_partial_settlement(postgres, monkeypatch, limiting):
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    from billing import credit_cap, image_charges, media
    from billing.subscriptions import ensure_period_allowance
    from db.models.billing import ImageChargeReservation, UsageEvent
    from db.models.file_asset import FileAsset
    from image.assets import set_reserved_image_status

    @asynccontextmanager
    async def worker_local_lock(_key):
        # Independent processes share only PostgreSQL's balance and session locks.
        yield

    monkeypatch.setattr(media, "_workspace_lock", worker_local_lock)
    monkeypatch.setattr(credit_cap, "_session_lock", worker_local_lock)
    user, session = await new_account()
    ctx = SimpleNamespace(user_id=user["id"], workspace_id=user["default_workspace_id"], session_id=session.id)
    if limiting == "balance":
        # Different sessions compete for one wallet on separate DB connections.
        sessions = [session, *(await asyncio.gather(*(create_session(user_id=user["id"], title="Parallel")
                                                     for _ in range(2))))]
    else:
        # Only the session cap serializes these shadow-mode requests.
        monkeypatch.setenv("BILLING_MODE", "shadow")
        sessions = [session] * 3
    price = media.quote_image("gpt-image-2", 2).credits
    async with base.get_db_session() as db:
        from billing.service import lock_balance
        account = await lock_balance(db, ctx.workspace_id)
        await ensure_period_allowance(db, account)
        account.balance = price if limiting == "balance" else price * 4
        for i in range(6):
            db.add(FileAsset(id=f"img{i}", user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                session_id=sessions[i // 2].id, name=f"{i}.png", oss_key=f"images/{i}.png", mime="image/png",
                size=0, status="generating", source="agent", created_at=datetime.now(timezone.utc)))
    if limiting == "session_cap":
        await credit_cap.set_cap(session.id, price / 300)
    pairs = [[f"img{i}", f"img{i+1}"] for i in (0, 2, 4)]
    result = await asyncio.gather(*(image_charges.reserve(SimpleNamespace(**{**vars(ctx), "session_id": sess.id}),
                                   "image:"+assets[0], assets, "gpt-image-2", None)
                                  for sess, assets in zip(sessions, pairs)), return_exceptions=True)
    assert sum(r is None for r in result) == 1
    refused = BillingError if limiting == "balance" else credit_cap.CreditCapExceeded
    assert all(isinstance(r, refused) for r in result if r is not None)
    winner = result.index(None)
    first, second = pairs[winner]
    ctx.session_id = sessions[winner].id
    async with base.get_db_session() as db:
        rejected = await db.get(FileAsset, first)
    await set_reserved_image_status([rejected], "rejected", ctx=None, expected={"generating"})
    async with base.get_db_session() as db:
        assert await media.workspace_in_flight(db, ctx.workspace_id) == price
        ready = await db.get(FileAsset, second)
        ready.status, ready.size = "ready", 40
        hold = await db.get(ImageChargeReservation, "image:"+first)
        hold.check_after = datetime.now(timezone.utc) - timedelta(seconds=1)
    kwargs = dict(key="image:"+first, workspace_id=ctx.workspace_id, user_id=ctx.user_id, session_id=ctx.session_id,
                  model_id="gpt-image-2", count=1)
    await asyncio.gather(image_charges.ImageChargeRecovery().recover(), media.settle_image(**kwargs),
                         media.settle_image(**kwargs))
    async with base.get_db_session() as db:
        events = list(await db.scalars(select(UsageEvent).where(UsageEvent.idempotency_key == kwargs["key"])))
        assert len(events) == 1 and events[0].credits == price / 2
        debits = await db.scalar(select(func.count(CreditLedger.id)).where(CreditLedger.reference_id == events[0].id))
        assert debits == (1 if limiting == "balance" else 0)
        assert await media.workspace_in_flight(db, ctx.workspace_id) == 0


async def test_image_cannot_consume_cap_while_video_is_committing_its_quote(postgres, monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from billing import credit_cap, image_charges, media
    from db.models.video_job import VideoJob

    @asynccontextmanager
    async def independent_worker(_key):
        yield

    monkeypatch.setattr(credit_cap, "_session_lock", independent_worker)
    monkeypatch.setenv("BILLING_MODE", "shadow")
    user, session = await new_account()
    ctx = SimpleNamespace(user_id=user["id"], workspace_id=user["default_workspace_id"], session_id=session.id)
    price = media.quote_image("gpt-image-2", 1).credits
    await credit_cap.set_cap(ctx.session_id, price / 300)
    entered, commit = asyncio.Event(), asyncio.Event()

    async def video_writer():
        async with credit_cap.reserve(ctx.session_id, step="generation", credits=price):
            entered.set()
            await commit.wait()
            now = datetime.now(timezone.utc)
            async with base.get_db_session() as db:
                db.add(VideoJob(id=ascending("video"), user_id=ctx.user_id, session_id=ctx.session_id,
                    kind="segment", idempotency_key="quoted-shot", request_hash="h", status="submitting",
                    request_data={"billing_quote": {"credits": str(price), "snapshot": {"credits_per_cny": "300"}}}, result_data={},
                    attempt=0, created_at=now, updated_at=now))

    writer = asyncio.create_task(video_writer())
    await asyncio.wait_for(entered.wait(), 5)
    image = asyncio.create_task(image_charges.reserve(ctx, "image:other", ["other"], "gpt-image-2", None))
    try:
        # Wait until the independent image connection is actually queued on
        # the same advisory lock, so this cannot pass on scheduler ordering.
        await wait_for_media_advisory_lock()
        assert not image.done()
    finally:
        commit.set()
        await writer
        result, = await asyncio.gather(image, return_exceptions=True)
    assert isinstance(result, credit_cap.CreditCapExceeded)


async def wait_for_media_advisory_lock():
    for _ in range(100):
        async with base.get_db_session() as db:
            waiting = await db.scalar(text("""
                SELECT count(*) FROM pg_locks l
                JOIN pg_stat_activity a ON a.pid = l.pid
                WHERE NOT l.granted AND l.locktype = 'advisory'
                  AND a.datname = current_database()
                  AND a.query LIKE '%pg_advisory_xact_lock%'"""))
        if waiting:
            return
        await asyncio.sleep(.01)
    pytest.fail("Independent PostgreSQL connection did not wait on the reservation lock")


async def test_settlement_cannot_disappear_between_cap_reads(postgres, monkeypatch):
    from types import SimpleNamespace
    from billing import credit_cap, image_charges, media
    monkeypatch.setenv("BILLING_MODE", "shadow")
    user, session = await new_account()
    ctx = SimpleNamespace(user_id=user["id"], workspace_id=user["default_workspace_id"], session_id=session.id)
    amount = media.quote_image("gpt-image-2", 1).credits
    await credit_cap.set_cap(session.id, amount / 300)
    await image_charges.reserve(ctx, "image:paid", ["ready-output"], "gpt-image-2", None)
    summing_holds, finish_read = asyncio.Event(), asyncio.Event()
    real = image_charges.in_flight
    async def between_reads(*args, **kwargs):
        summing_holds.set()  # The settled total has already been read.
        await finish_read.wait()
        return await real(*args, **kwargs)
    monkeypatch.setattr(image_charges, "in_flight", between_reads)
    admission = asyncio.create_task(credit_cap.guard(session.id, step="another", credits=amount))
    await asyncio.wait_for(summing_holds.wait(), 5)
    settlement = asyncio.create_task(media.settle_image(key="image:paid", model_id="gpt-image-2", count=1, **vars(ctx)))
    try:
        await wait_for_media_advisory_lock()
        assert not settlement.done()
    finally:
        finish_read.set()
        result, _ = await asyncio.gather(admission, settlement, return_exceptions=True)
    assert isinstance(result, credit_cap.CreditCapExceeded)
    assert await settlement == amount


async def test_both_published_migration_heads_upgrade_to_the_same_schema():
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    url = os.environ.get("BILLING_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Local PostgreSQL URL is not configured")
    assert make_url(url).host in {"localhost", "127.0.0.1"}
    revisions = (None, "rm24a1b2c3d4", "cb24e8a7d319")
    config = Config()
    config.set_main_option("script_location", "db/migrations")
    head, = ScriptDirectory.from_config(config).get_heads()
    engine = create_async_engine(url)
    structures = []
    try:
        for revision in revisions:
            schema = "migration_test_" + uuid4().hex
            async with engine.begin() as conn:
                await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
            isolated = create_async_engine(url, connect_args={"server_settings": {"search_path": schema}})
            try:

                def upgrade(sync):
                    config.attributes["connection"] = sync
                    if revision:
                        command.upgrade(config, revision)
                    command.upgrade(config, "head")
                    assert sync.scalar(text("SELECT version_num FROM alembic_version")) == head
                    inspector = inspect(sync)
                    return {table: {column["name"] for column in inspector.get_columns(table)}
                            for table in inspector.get_table_names()}

                async with isolated.connect() as conn:
                    structures.append(await conn.run_sync(upgrade))
            finally:
                await isolated.dispose()
                async with engine.begin() as conn:
                    await conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    finally:
        await engine.dispose()
    assert structures[0] == structures[1] == structures[2]
    assert "credits_per_cny" in structures[0]["image_charge_reservations"]
    assert "media_admitted_at" in structures[0]["usage_events"]


async def test_legacy_image_hold_preserves_admission_and_converts_once_on_partial_delivery(postgres):
    from billing import credit_cap, media
    from db.models.billing import ImageChargeReservation

    user, session = await new_account()
    workspace = user["default_workspace_id"]
    start = now() - timedelta(hours=1)
    # A v2 reservation before the new denomination. Its historical quote
    # and default exchange rate survive the merge migration untouched.
    async with base.get_db_session() as db:
        account = await lock_balance(db, workspace)
        account.balance = Decimal("300")
        db.add(ImageChargeReservation(
            key="image:old", workspace_id=workspace, user_id=user["id"], session_id=session.id,
            first_asset_id="a", asset_ids=["a", "b"], model="gpt-image-2", tier=None,
            credits=Decimal("0.6"), price={"model_id": "gpt-image-2", "tier": "image",
                "snapshot": {"per_image": "0.3", "images": 2}},
            created_at=start, check_after=start))
    async with base.get_db_session() as db:
        assert await media.workspace_in_flight(db, workspace) == 180
    assert await credit_cap.spent_breakdown(session.id, start) == (0, Decimal("0.6"))
    kwargs = dict(key="image:old", workspace_id=workspace, user_id=user["id"], session_id=session.id,
                  model_id="gpt-image-2", count=1)
    assert await asyncio.gather(media.settle_image(**kwargs), media.settle_image(**kwargs)) == [90, 90]
    async with base.get_db_session() as db:
        account = await db.get(CreditBalance, (workspace, "video"))
        event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == "image:old"))
        assert account.balance == 210
        assert event.credits_per_cny == 300 and event.media_admitted_at == start
        assert await media.workspace_in_flight(db, workspace) == 0
    assert await credit_cap.spent_breakdown(session.id, start) == (Decimal("0.3"), 0)
    assert await credit_cap.spent_breakdown(session.id, start + timedelta(seconds=1)) == (0, 0)
