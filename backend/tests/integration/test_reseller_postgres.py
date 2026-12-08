"""Verify the reseller migration and its constraints in a real local PostgreSQL schema."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError

import db.base as base
from billing.payments import settle_payment
from billing.service import BillingError
from core.identifier import generate_id
from db.models.billing import PaymentOrder
from db.models.reseller import ResellerCommission, ResellerCouponRedemption, ResellerCustomer
from reseller.attribution import AttributionError, checkout_attribution
from tests.integration.test_billing_postgres import (
    COMMISSION_MIGRATION, INVITATION_MIGRATION, RESELLER_MIGRATION, STATEMENT_MIGRATION, postgres,
)  # noqa: F401
from tests.unit.test_admin_resellers import account, client_for, coupon, create_reseller
from tests.unit.test_reseller_attribution import attribution, issue_coupon, new_reseller, seed_customer
from tests.unit.test_reseller_checkout import checkout, offer, paid_receipt, payment_adapter  # noqa: F401


async def test_existing_order_survives_reseller_migration_round_trip(postgres):
    user = await account()
    workspace_id = user["default_workspace_id"]

    def round_trip(connection):
        migration = RESELLER_MIGRATION
        order_fields = {*migration.ORDER_AMOUNTS, *migration.ORDER_REFERENCES}
        with Operations.context(MigrationContext.configure(connection)):
            INVITATION_MIGRATION.downgrade()
            STATEMENT_MIGRATION.downgrade()
            COMMISSION_MIGRATION.downgrade()
            migration.downgrade()
            assert not order_fields.intersection(col["name"] for col in inspect(connection).get_columns("payment_orders"))
            connection.execute(text("""
                INSERT INTO payment_orders (id, workspace_id, user_id, request_key, provider, amount_fen, currency,
                                            kind, credits, credits_per_cny, status, created_at)
                VALUES ('pre-reseller', :wid, :uid, 'old-request', 'test', 49900, 'CNY',
                        'subscription', 3000, 300, 'paid', CURRENT_TIMESTAMP)
            """), {"wid": workspace_id, "uid": user["id"]})
            for _ in range(2):
                migration.upgrade()
                row = connection.execute(text("SELECT * FROM payment_orders WHERE id = 'pre-reseller'")).mappings().one()
                assert (row["amount_fen"], row["status"]) == (49900, "paid")
                assert all(row[column] is None for column in order_fields)
                if _ == 0:
                    migration.downgrade()
            COMMISSION_MIGRATION.upgrade()
            STATEMENT_MIGRATION.upgrade()
            INVITATION_MIGRATION.upgrade()

    async with base._engine.begin() as connection:
        await connection.run_sync(round_trip)
    async with base.get_db_session() as db:
        assert (await db.get(PaymentOrder, "pre-reseller")).amount_fen == 49900


async def test_concurrent_reseller_payment_is_redeemed_and_accrued_once(postgres, payment_adapter):
    platform, buyer = await account(), await account()
    reseller, _ = await new_reseller(platform, roles=())
    offered = await offer(platform, reseller, bps=2004)
    order = await checkout(buyer, offered["code"])
    receipt = paid_receipt(order)

    results = await asyncio.gather(*(settle_payment("test", receipt) for _ in range(10)))
    assert sum(not result["duplicate"] for result in results) == 1
    async with base.get_db_session() as db:
        assert await db.scalar(select(func.count()).select_from(ResellerCommission)) == 1
        assert await db.scalar(select(func.count()).select_from(ResellerCouponRedemption)) == 1
        commission = await db.get(ResellerCommission, order["id"])
        assert (commission.reseller_id, commission.amount_fen) == (reseller, 11_412)


async def test_platform_termination_rechecks_customer_count_in_postgres(postgres):
    platform = await account()
    reseller, [(seller, member)] = await new_reseller(platform)
    bound_at = datetime.now(timezone.utc)
    first = await seed_customer(reseller, member, bound_at)
    endpoint = f"/api/admin/resellers/{reseller}"
    async with client_for(seller, "user") as client:
        assert (await client.get("/api/admin/resellers")).status_code == 403
        assert (await client.get(f"{endpoint}/termination-preview")).status_code == 403
        assert (await client.post(f"{endpoint}/terminate", json={"expected_customers": 1})).status_code == 403

    async with client_for(platform["id"]) as client:
        listing = await client.get("/api/admin/resellers", params={"q": "example", "page_size": 1})
        assert listing.status_code == 200, listing.text
        item, = listing.json()["items"]
        assert (item["id"], item["status"], item["active_customers"]) == (reseller, "active", 1)
        preview = await client.get(f"{endpoint}/termination-preview")
        assert preview.json()["affected_customers"] == 1

        second = await seed_customer(reseller, member, bound_at)
        stale = await client.post(f"{endpoint}/terminate", json={"expected_customers": 1})
        assert stale.status_code == 409
        assert stale.json()["detail"] == {"code": "RESELLER_TERMINATION_CHANGED", "affected_customers": 2}
        for customer in (first, second):
            assert (await attribution(customer["default_workspace_id"])).reseller_id == reseller

        preview = await client.get(f"{endpoint}/termination-preview")
        assert preview.json()["status"] == "active"
        done = await client.post(f"{endpoint}/terminate", json={"expected_customers": preview.json()["affected_customers"]})
        assert done.status_code == 200, done.text
        assert done.json()["released_customers"] == 2
        after = await client.get(f"{endpoint}/termination-preview")
        assert (after.json()["status"], after.json()["affected_customers"]) == ("terminated", 0)
    for customer in (first, second):
        assert await attribution(customer["default_workspace_id"]) is None


async def test_postgres_rejects_concurrent_member_coupon_and_workspace_conflicts(postgres):
    platform, seller, customer = [await account() for _ in range(3)]
    at = datetime.now(timezone.utc)
    async with client_for(platform["id"]) as client:
        resellers = [await create_reseller(client, f"Reseller {index}") for index in (1, 2)]
        membership = {"user_id": seller["id"], "role": "sales"}
        members = await asyncio.gather(*(client.post(f"/api/admin/resellers/{rid}/members", json=membership)
                                         for rid in resellers))
        assert sorted(response.status_code for response in members) == [201, 409]
        coupons = await asyncio.gather(*(client.post(f"/api/admin/resellers/{rid}/coupons", json=coupon("one-code"))
                                         for rid in resellers))
        assert sorted(response.status_code for response in coupons) == [201, 409]

    workspace_id = customer["default_workspace_id"]

    async def bind(reseller_id):
        async with base.get_db_session() as db:
            db.add(ResellerCustomer(id=generate_id(), workspace_id=workspace_id, reseller_id=reseller_id,
                                    binding_source="manual", bound_at=at))

    binds = await asyncio.gather(*(bind(reseller_id) for reseller_id in resellers), return_exceptions=True)
    assert sum(result is None for result in binds) == 1
    assert sum(isinstance(result, IntegrityError) for result in binds) == 1
    async with base.get_db_session() as db:
        first = await db.scalar(select(ResellerCustomer).where(ResellerCustomer.workspace_id == workspace_id))
        first.released_at = at + timedelta(seconds=1)
        successor = next(reseller_id for reseller_id in resellers if reseller_id != first.reseller_id)
    await bind(successor)
    async with base.get_db_session() as db:
        links = (await db.scalars(select(ResellerCustomer).where(ResellerCustomer.workspace_id == workspace_id))).all()
        assert len(links) == 2 and [link.reseller_id for link in links if link.released_at is None] == [successor]

    def cannot_drop_live_configuration(connection):
        with Operations.context(MigrationContext.configure(connection)), pytest.raises(RuntimeError, match="reseller records exist"):
            RESELLER_MIGRATION.downgrade()

    async with base._engine.begin() as connection:
        await connection.run_sync(cannot_drop_live_configuration)


async def test_concurrent_first_coupon_checkouts_keep_the_first_attribution(postgres):
    platform, customer = await account(), await account()
    first, [(_, first_sales)] = await new_reseller(platform)
    second, [(_, second_sales)] = await new_reseller(platform)
    coupons = [await issue_coupon(platform, first, first_sales), await issue_coupon(platform, second, second_sales)]
    workspace_id = customer["default_workspace_id"]
    at = datetime.now(timezone.utc)

    async def checkout(coupon):
        async with base.get_db_session() as db:
            row = await checkout_attribution(db, workspace_id, at=at, coupon=coupon)
            return row.reseller_id

    results = await asyncio.gather(*(checkout(coupon) for coupon in coupons), return_exceptions=True)
    winner, = [result for result in results if isinstance(result, str)]
    refused, = [result for result in results if isinstance(result, AttributionError)]
    assert refused.code == "RESELLER_COUPON_WRONG_RESELLER"
    async with base.get_db_session() as db:
        rows = (await db.scalars(select(ResellerCustomer)
                                 .where(ResellerCustomer.workspace_id == workspace_id))).all()
        assert len(rows) == 1 and rows[0].reseller_id == winner


async def test_concurrent_coupon_orders_reserve_once_across_workspaces(postgres, payment_adapter):
    platform, *buyers = [await account() for _ in range(6)]
    reseller, [(_, salesperson)] = await new_reseller(platform)
    coupon = await issue_coupon(platform, reseller, salesperson)
    results = await asyncio.gather(*(checkout(buyer, coupon.code) for buyer in buyers), return_exceptions=True)
    winner, = [result for result in results if isinstance(result, dict)]
    failures = [result for result in results if isinstance(result, BillingError)]
    assert len(failures) == len(buyers) - 1 and {failure.code for failure in failures} == {"RESELLER_COUPON_RESERVED"}
    async with base.get_db_session() as db:
        order, = (await db.scalars(select(PaymentOrder).where(PaymentOrder.reseller_coupon_id == coupon.id))).all()
        binding, = (await db.scalars(select(ResellerCustomer).where(ResellerCustomer.reseller_id == reseller))).all()
        assert order.id == winner["id"] and order.workspace_id == binding.workspace_id
