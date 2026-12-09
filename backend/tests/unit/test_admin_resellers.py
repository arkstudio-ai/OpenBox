"""Platform admin routes and desktop schema compatibility."""
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from api.admin_resellers import router
from auth.middleware import get_current_user
from db.base import _upgrade_desktop_billing_columns, get_db_session
from db.models.audit_log import AuditLog
from db.models.reseller import (
    Reseller, ResellerCoupon, ResellerCouponRedemption, ResellerCustomer, ResellerCustomerReport, ResellerMember,
)
from db.models.user import User
from db.repository.user_repo import PgUserRepo


async def account():
    value = uuid4().hex
    return await PgUserRepo().create(id=value, username=f"reseller-{value}", password_hash=None)


def client_for(user_id, role="admin"):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": user_id, "role": role}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid")


def contract(name="Example reseller"):
    at = datetime.now(timezone.utc)
    return {
        "name": name, "contract_starts_at": at.isoformat(), "contract_ends_at": (at + timedelta(days=90)).isoformat(),
        "settlement_info": {"payee": "Synthetic payee"},
    }


def coupon(code="launch-2026"):
    return {"code": code, "scope": "subscription", "plan_id": "pro", "discount_bps": 500,
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()}


async def create_reseller(client, name="Example reseller"):
    accepted = await client.post("/api/admin/resellers", json=contract(name))
    assert accepted.status_code == 201, accepted.text
    return accepted.json()["id"]


async def test_platform_admin_creates_reseller_roles_and_coupon():
    platform, manager, seller = [await account() for _ in range(3)]
    async with client_for(platform["id"]) as client:
        reseller_id = await create_reseller(client)
        url = f"/api/admin/resellers/{reseller_id}"
        manager_response = await client.post(f"{url}/members", json={"user_id": manager["id"], "role": "admin"})
        sales_response = await client.post(f"{url}/members", json={
            "user_id": seller["id"], "role": "sales", "max_discount_bps": 1000,
        })
        assert manager_response.status_code == sales_response.status_code == 201
        member_id = sales_response.json()["id"]
        issued = await client.post(f"{url}/coupons", json={**coupon(), "issuer_member_id": member_id})
        assert issued.status_code == 201, issued.text
        assert issued.json()["code"] == "LAUNCH-2026"
        coupon_id = issued.json()["id"]
    async with get_db_session() as db:
        reseller = await db.get(Reseller, reseller_id)
        assert reseller.settlement_info == {"payee": "Synthetic payee"}
        assert (await db.get(ResellerMember, manager_response.json()["id"])).role == "admin"
        assert (await db.get(ResellerMember, member_id)).max_discount_bps == 1000
        issued_row = await db.get(ResellerCoupon, coupon_id)
        assert (issued_row.issuer_member_id, issued_row.created_by_user_id) == (member_id, platform["id"])
        events = await db.scalars(sa.select(AuditLog).where(AuditLog.user_id == platform["id"]))
        assert sorted(event.action for event in events) == [
            "admin.reseller.create", "admin.reseller_coupon.create",
            "admin.reseller_member.create", "admin.reseller_member.create",
        ]

    # A reseller admin has a separate membership role, not platform authority.
    async with client_for(manager["id"], "user") as client:
        attempts = (
            ("/api/admin/resellers", contract("Unauthorized")),
            (f"{url}/members", {"user_id": seller["id"], "role": "admin"}),
            (f"{url}/coupons", coupon("unauthorized")),
        )
        for endpoint, body in attempts:
            assert (await client.post(endpoint, json=body)).status_code == 403


async def test_member_and_coupon_uniqueness_is_enforced_across_resellers():
    platform, seller = [await account() for _ in range(2)]
    code = f"launch-{uuid4().hex}"
    async with client_for(platform["id"]) as client:
        first = f"/api/admin/resellers/{await create_reseller(client, 'First')}"
        second = f"/api/admin/resellers/{await create_reseller(client, 'Second')}"
        membership = {"user_id": seller["id"], "role": "sales"}
        made = await client.post(f"{first}/members", json=membership)
        assert made.status_code == 201
        for endpoint in first, second:
            duplicate = await client.post(f"{endpoint}/members", json=membership)
            assert duplicate.status_code == 409, duplicate.text
            assert duplicate.json()["detail"]["code"] == "RESELLER_MEMBER_EXISTS"
        wrong_issuer = await client.post(f"{second}/coupons", json={
            **coupon(), "issuer_member_id": made.json()["id"],
        })
        assert wrong_issuer.status_code == 422
        assert (await client.post(f"{first}/coupons", json=coupon(code))).status_code == 201
        duplicate = await client.post(f"{second}/coupons", json=coupon(code.upper()))
        assert duplicate.status_code == 409, duplicate.text
        assert duplicate.json()["detail"]["code"] == "RESELLER_COUPON_CODE_EXISTS"


def test_desktop_upgrade_adds_nullable_columns_to_existing_orders():
    from importlib import import_module
    migration = import_module("db.migrations.versions.rm11a1b2c3d4_reseller_schema")

    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE payment_orders (id VARCHAR(64) PRIMARY KEY, amount_fen BIGINT)")
            connection.exec_driver_sql("INSERT INTO payment_orders (id, amount_fen) VALUES ('legacy-payment', 49900)")
            for model in (Reseller, ResellerMember, ResellerCustomer, ResellerCustomerReport,
                          ResellerCoupon, ResellerCouponRedemption):
                model.__table__.create(connection)
            _upgrade_desktop_billing_columns(connection)
            _upgrade_desktop_billing_columns(connection)
            saved = connection.execute(sa.text("SELECT * FROM payment_orders")).mappings().one()
            assert saved["amount_fen"] == 49900
            assert all(saved[column] is None for column in (*migration.ORDER_AMOUNTS, *migration.ORDER_REFERENCES))
    finally:
        engine.dispose()


async def test_platform_admin_adds_members_by_username_or_phone():
    platform, by_name, by_phone, twin_a, twin_b = [await account() for _ in range(5)]
    suffix = f"{uuid4().int % 10**8:08d}"
    shared = f"139{(int(suffix) + 1) % 10**8:08d}"
    async with get_db_session() as db:
        await db.execute(sa.update(User).where(User.id == by_phone["id"]).values(phone_number=f"+86138{suffix}"))
        await db.execute(sa.update(User).where(User.id.in_((twin_a["id"], twin_b["id"])))
                         .values(phone_number=f"+86{shared}"))
    async with client_for(platform["id"]) as client:
        url = f"/api/admin/resellers/{await create_reseller(client)}/members"
        named = await client.post(url, json={"user": by_name["username"], "role": "admin"})
        phoned = await client.post(url, json={"user": f"138 {suffix[:4]} {suffix[4:]}", "role": "sales"})
        assert named.status_code == phoned.status_code == 201, (named.text, phoned.text)
        assert (named.json()["user_id"], named.json()["username"]) == (by_name["id"], by_name["username"])
        assert phoned.json()["user_id"] == by_phone["id"]
        full = await client.post(url, json={"user": f"+86138{suffix}", "role": "sales"})
        assert full.status_code == 409 and full.json()["detail"]["code"] == "RESELLER_MEMBER_EXISTS"
        ambiguous = await client.post(url, json={"user": shared, "role": "sales"})
        assert ambiguous.status_code == 409
        assert ambiguous.json()["detail"]["code"] == "RESELLER_MEMBER_USER_AMBIGUOUS"
        missing = await client.post(url, json={"user": "13700000000", "role": "sales"})
        assert missing.status_code == 404
        for body in ({"role": "sales"}, {"user": by_name["id"], "user_id": by_name["id"], "role": "sales"}):
            assert (await client.post(url, json=body)).status_code == 422
