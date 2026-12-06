"""Exercise reseller attribution from verified sign-up through checkout."""
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import func, select

from api.admin_resellers import router as admin_router
from api.resellers import router as reseller_router
from auth.middleware import get_current_user
from auth.routes import router as auth_router
from billing.payments import create_order
from core.identifier import generate_id
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.billing import PaymentOrder
from db.models.reseller import ResellerCoupon, ResellerCustomer, ResellerCustomerReport, ResellerMember
from db.repository.user_repo import PgUserRepo
from reseller.attribution import AttributionError, checkout_attribution
from tests.unit.test_admin_resellers import account, coupon, create_reseller
from tests.unit.test_billing import payment_adapter  # noqa: F401


@pytest.fixture(autouse=True)
def fake_auth_side_effects(monkeypatch):
    monkeypatch.setattr("auth.jwt._secret", "reseller-attribution-test-secret")
    monkeypatch.setattr("auth.mobile.login_claims", AsyncMock(return_value={"client": "web"}))
    monkeypatch.setattr("billing.signup_gift.grant_signup_gift_safely", AsyncMock())
    monkeypatch.setattr("light.first_video.offer", AsyncMock())


def client_for(user_id="", role="user"):
    app = FastAPI()
    for router in (admin_router, reseller_router, auth_router):
        app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": user_id, "role": role}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid")


async def new_reseller(platform, roles=("sales",)):
    members = []
    async with client_for(platform["id"], "admin") as client:
        reseller_id = await create_reseller(client)
        for role in roles:
            user = await account()
            response = await client.post(f"/api/admin/resellers/{reseller_id}/members",
                                         json={"user_id": user["id"], "role": role, "max_discount_bps": 1000})
            assert response.status_code == 201, response.text
            members.append((user["id"], response.json()["id"]))
    return reseller_id, members


async def issue_coupon(platform, reseller_id, issuer):
    code = uuid4().hex
    async with client_for(platform["id"], "admin") as client:
        response = await client.post(f"/api/admin/resellers/{reseller_id}/coupons",
                                     json={**coupon(code), "issuer_member_id": issuer})
        assert response.status_code == 201, response.text
        async with get_db_session() as db:
            return await db.get(ResellerCoupon, response.json()["id"])


async def attribution(workspace_id):
    async with get_db_session() as db:
        return await db.scalar(select(ResellerCustomer).where(
            ResellerCustomer.workspace_id == workspace_id, ResellerCustomer.released_at.is_(None)))


async def register(**claims):
    async with client_for() as client:
        response = await client.post("/api/auth/register", json={
            "username": f"signup-{uuid4().hex}", "password": "Fixture-only-pw3", **claims,
        })
    assert response.status_code == 200, response.text
    return response.json()["user"]


async def seed_customer(reseller, sales, at):
    customer = await account()
    async with get_db_session() as db:
        db.add(ResellerCustomer(
            id=generate_id(), workspace_id=customer["default_workspace_id"], reseller_id=reseller,
            sales_member_id=sales, binding_source="manual", bound_at=at,
        ))
    return customer


async def test_password_signup_binds_from_coupon_or_sales_link_before_payment():
    platform = await account()
    reseller, [(seller, sales)] = await new_reseller(platform)
    offered = await issue_coupon(platform, reseller, sales)
    async with client_for(seller) as client:
        referral = await client.post("/api/reseller/referral")
        assert referral.status_code == 200, referral.text
        link = urlsplit(referral.json()["path"])
        assert link.path == "/register"
        token = parse_qs(link.query)["reseller_referral"][0]
    for claims, origin in (({"coupon_code": offered.code.lower()}, "signup_coupon"),
                           ({"reseller_referral": token}, "referral")):
        user = await register(**claims)
        workspace_id = user["default_workspace_id"]
        saved = await attribution(workspace_id)
        assert (saved.reseller_id, saved.sales_member_id, saved.binding_source) == (reseller, sales, origin)
        async with get_db_session() as db:
            assert not await db.scalar(select(func.count()).select_from(PaymentOrder)
                                       .where(PaymentOrder.workspace_id == workspace_id))
    bad = await register(reseller_referral=token[:-3] + "tampered")
    assert await attribution(bad["default_workspace_id"]) is None


@pytest.mark.parametrize("age,verified,should_bind,suffix", [
    (timedelta(days=29, hours=23), True, True, "0123"),
    (timedelta(days=30, hours=1), True, False, "0124"),
    (timedelta(days=1), False, False, "0125"),
])
async def test_report_on_verified_logto_signup_at_thirty_day_boundary(monkeypatch, age, verified, should_bind, suffix):
    platform = await account()
    reseller, [(seller, sales)] = await new_reseller(platform)
    phone = f"+1202555{suffix}"
    at = datetime.now(timezone.utc)
    async with client_for(seller) as client:
        reported = await client.post("/api/reseller/customer-reports", json={"phone_number": f"001 (202) 555-{suffix}"})
        assert reported.status_code == 201, reported.text
        async with get_db_session() as db:
            row = await db.get(ResellerCustomerReport, reported.json()["id"])
            assert row.phone_number == phone
            assert row.expires_at - row.reported_at == timedelta(days=30)
            row.reported_at, row.expires_at = at - age, at - age + timedelta(days=30)
    subject = uuid4().hex
    monkeypatch.setattr("auth.logto.is_enabled", lambda: True)
    monkeypatch.setattr("auth.logto.verify_id_token", lambda _: {
        "sub": subject, "username": f"oidc-{subject}", "phone_number": phone, "phone_number_verified": verified,
    })
    async with client_for() as client:
        result = await client.post("/api/auth/logto/id-token", json={"id_token": "test-id-token"})
        assert result.status_code == 200, result.text
    saved = await attribution(result.json()["user"]["default_workspace_id"])
    if should_bind:
        assert (saved.reseller_id, saved.sales_member_id, saved.binding_source) == (reseller, sales, "report")
    else:
        assert saved is None


async def test_paid_direct_customer_cannot_be_reported():
    platform = await account()
    _, [(seller, _)] = await new_reseller(platform)
    identity = uuid4().hex
    phone = "+12025550144"
    paid = await PgUserRepo().create(id=identity, username=f"paid-{identity}", password_hash=None, phone_number=phone)
    async with get_db_session() as db:
        db.add(PaymentOrder(id=generate_id(), workspace_id=paid["default_workspace_id"], user_id=identity,
                            request_key="historic", provider="test", amount_fen=49900, credits=1500,
                            status="paid", created_at=datetime.now(timezone.utc)))
    async with client_for(seller) as client:
        rejected = await client.post("/api/reseller/customer-reports", json={"phone_number": phone})
        assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "RESELLER_REPORT_INELIGIBLE"


async def test_first_coupon_attribution_is_sticky_and_cross_reseller_coupon_is_refused():
    platform, customer = await account(), await account()
    reseller, [(_, first), (_, second)] = await new_reseller(platform, ("sales", "sales"))
    other, [(_, outsider)] = await new_reseller(platform)
    initial, same_reseller, other_reseller = (
        await issue_coupon(platform, reseller, first), await issue_coupon(platform, reseller, second),
        await issue_coupon(platform, other, outsider),
    )
    workspace_id = customer["default_workspace_id"]
    at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        saved = await checkout_attribution(db, workspace_id, at=at, coupon=initial)
        assert (saved.reseller_id, saved.sales_member_id) == (reseller, first)
    async with get_db_session() as db:
        saved = await checkout_attribution(db, workspace_id, at=at, coupon=same_reseller)
        assert saved.sales_member_id == first
        with pytest.raises(AttributionError, match="RESELLER_COUPON_WRONG_RESELLER"):
            await checkout_attribution(db, workspace_id, at=at, coupon=other_reseller)
    assert (await attribution(workspace_id)).sales_member_id == first


async def test_only_reseller_admin_can_bulk_transfer_and_audit_departure():
    platform = await account()
    reseller, [(manager, _), (seller, first), (_, second)] = await new_reseller(platform, ("admin", "sales", "sales"))
    _, [(_, outside)] = await new_reseller(platform)
    at = datetime.now(timezone.utc)
    customers = [await seed_customer(reseller, first, at) for _ in range(2)]
    path = "/api/reseller/customers/transfer"
    body = {"from_sales_member_id": first, "to_sales_member_id": second}
    async with client_for(seller) as client:
        assert (await client.post(path, json=body)).status_code == 403
    async with get_db_session() as db:
        (await db.get(ResellerMember, first)).status = "disabled"
    async with client_for(manager) as client:
        assert (await client.post(path, json={**body, "to_sales_member_id": outside})).status_code == 404
        transferred = await client.post(path, json=body)
        assert transferred.status_code == 200 and transferred.json()["transferred"] == 2
    for customer in customers:
        assert (await attribution(customer["default_workspace_id"])).sales_member_id == second
    async with get_db_session() as db:
        entries = (await db.scalars(select(AuditLog).where(
            AuditLog.user_id == manager, AuditLog.action == "reseller.customer.transfer"))).all()
        assert len(entries) == 2 and all(
            item.details == {"reseller_id": reseller, "from_sales_member_id": first, "to_sales_member_id": second}
            and item.created_at >= at.replace(tzinfo=None) for item in entries
        )


async def test_platform_termination_releases_customers_and_new_checkout_is_direct(payment_adapter):
    platform = await account()
    reseller, [(seller, sales)] = await new_reseller(platform)
    customer = await seed_customer(reseller, sales, datetime.now(timezone.utc))
    workspace_id = customer["default_workspace_id"]
    args = dict(workspace_id=workspace_id, user_id=customer["id"], provider_name="test",
                kind="subscription", plan_id="pro", cycle="monthly")
    previous = await create_order(request_key="before", **args)
    async with client_for(platform["id"], "admin") as client:
        result = await client.post(f"/api/admin/resellers/{reseller}/terminate")
        assert result.status_code == 200, result.text
        assert result.json()["released_customers"] == 1
        assert (await client.post(f"/api/admin/resellers/{reseller}/terminate")).json()["released_customers"] == 0
    after = await create_order(request_key="after", **args)
    assert after["id"] != previous["id"]
    async with get_db_session() as db:
        before_order, after_order = await db.get(PaymentOrder, previous["id"]), await db.get(PaymentOrder, after["id"])
        assert (before_order.reseller_id, before_order.reseller_sales_member_id) == (reseller, sales)
        assert (after_order.reseller_id, after_order.reseller_sales_member_id) == (None, None)
    async with client_for(seller) as client:
        assert (await client.post("/api/reseller/referral")).status_code == 403
