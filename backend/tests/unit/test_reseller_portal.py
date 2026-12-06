"""Exercise tenant and salesperson scope with the actual reseller routes."""
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from api.resellers import router
from auth.middleware import get_current_user
from billing.service import now
from db.base import get_db_session
from db.models.billing import PaymentOrder
from db.models.reseller import Reseller, ResellerMember
from tests.unit.test_admin_resellers import account
from tests.unit.test_reseller_attribution import new_reseller, seed_customer
from tests.unit.test_reseller_checkout import offer
from tests.unit.test_reseller_statements import seed_commission


@pytest.fixture
async def portal_fixture():
    platform = await account()
    reseller, [(manager, manager_id), (first, first_id), (second, second_id)] = await new_reseller(
        platform, roles=("admin", "sales", "sales"),
    )
    other, [(foreign_admin, _), (foreign_sales, foreign_id)] = await new_reseller(platform, roles=("admin", "sales"))
    buyers = [await seed_customer(reseller_id, member_id, now()) for reseller_id, member_id in (
        (reseller, first_id), (reseller, second_id), (other, foreign_id),
    )]
    coupons = [await offer(platform, reseller_id, issuer=member_id) for reseller_id, member_id in (
        (reseller, first_id), (reseller, second_id), (other, foreign_id),
    )]
    for buyer, (reseller_id, member_id) in zip(buyers, (
        (reseller, first_id), (reseller, second_id), (other, foreign_id),
    ), strict=True):
        order_id = await seed_commission(reseller_id, buyer, 20612, "available", now() - timedelta(days=1))
        async with get_db_session() as db:
            from db.models.reseller import ResellerCommission
            order = await db.get(PaymentOrder, order_id)
            order.reseller_id, order.reseller_sales_member_id = reseller_id, member_id
            order.product = {"plan": {"id": "pro"}, "asset_url": "https://secret.invalid", "messages": ["private test"]}
            order.checkout_url = "https://secret.invalid"
            commission = await db.get(ResellerCommission, order_id)
            commission.sales_member_id = member_id
    app = FastAPI()
    app.include_router(router)
    auth = {"user_id": first, "role": "user"}
    app.dependency_overrides[get_current_user] = lambda: auth
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        yield SimpleNamespace(client=client, auth=auth, first=first, second=second, first_id=first_id,
            second_id=second_id, manager=manager, manager_id=manager_id, other=other, reseller=reseller,
            foreign_admin=foreign_admin, foreign_sales=foreign_sales, foreign_id=foreign_id,
            buyers=buyers, coupons=coupons)


def _data_keys(value) -> set:
    if isinstance(value, dict):
        return set(value).union(*(_data_keys(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_data_keys(item) for item in value))
    return set()


async def test_reseller_routes_do_not_expose_other_members_or_private_data(portal_fixture):
    fixture = portal_fixture
    path = "/api/reseller"
    client = fixture.client
    buyers = [record["default_workspace_id"] for record in fixture.buyers]
    coupon_ids = [record["id"] for record in fixture.coupons]

    permitted = []
    async def get(url):
        response = await client.get(path + url)
        assert response.status_code == 200, response.text
        result = response.json()
        permitted.append(result)
        return result

    assert (await get("/me"))["member_id"] == fixture.first_id
    assert [row["workspace_id"] for row in (await get("/customers"))["items"]] == buyers[:1]
    assert (await get(f"/customers/{buyers[0]}"))["workspace_id"] == buyers[0]
    assert (await get(f"/customers/{buyers[0]}/orders"))["items"][0]["plan_id"] == "pro"
    assert [row["id"] for row in (await get("/coupons"))["items"]] == coupon_ids[:1]
    assert (await get(f"/coupons/{coupon_ids[0]}"))["issuer_member_id"] == fixture.first_id
    assert [row["sales_member_id"] for row in (await get("/commissions"))["items"]] == [fixture.first_id]
    assert (await client.get(path + "/commissions", params={"sales_member_id": fixture.second_id})).status_code == 403
    for workspace_id, coupon_id in zip(buyers[1:], coupon_ids[1:], strict=True):
        for url in (f"/customers/{workspace_id}", f"/customers/{workspace_id}/orders", f"/coupons/{coupon_id}"):
            assert (await client.get(path + url)).status_code == 404
    for url in ("/members", "/statements", "/statements/2026-11/export"):
        assert (await client.get(path + url)).status_code == 403

    fixture.auth["user_id"] = fixture.manager
    assert {row["workspace_id"] for row in (await get("/customers"))["items"]} == set(buyers[:2])
    assert len((await get("/members"))["items"]) == 2
    assert len((await get("/coupons"))["items"]) == 2
    assert len((await get("/commissions"))["items"]) == 2
    assert (await client.get(path + f"/customers/{buyers[2]}")).status_code == 404
    assert (await client.get(path + f"/coupons/{coupon_ids[2]}")).status_code == 404
    assert (await client.get(path + "/commissions", params={"sales_member_id": fixture.foreign_id})).status_code == 404
    await get("/statements")
    for result in permitted:
        assert not _data_keys(result) & {"messages", "content", "asset_url", "material_url", "checkout_url",
                                         "asset_id", "session_id", "resource_url", "gpt_limit"}
        assert "secret.invalid" not in str(result)


async def test_member_caps_and_inactive_reseller_deny_every_entry(portal_fixture):
    fixture = portal_fixture
    client = fixture.client
    base = "/api/reseller"
    new_sales = await account()
    fixture.auth["user_id"] = fixture.manager
    added = await client.post(base + "/members", json={"user": new_sales["username"], "max_discount_bps": 800})
    assert added.status_code == 201, added.text
    await client.patch(base + f"/members/{added.json()['id']}", json={"max_discount_bps": 600})
    fixture.auth["user_id"] = new_sales["id"]
    assert (await client.get(base + "/me")).json()["max_discount_bps"] == 600
    body = {"scope": "subscription", "plan_id": "pro", "discount_bps": 601,
            "expires_at": (now() + timedelta(days=7)).isoformat()}
    blocked = await client.post(base + "/coupons", json=body)
    assert blocked.json()["detail"]["code"] == "RESELLER_COUPON_SALES_LIMIT"
    issued = await client.post(base + "/coupons", json={**body, "discount_bps": 600})
    assert issued.status_code == 201, issued.text
    assert issued.json()["checkout_path"].startswith("/app/billing/purchase?coupon=")
    assert (await client.post(base + "/members", json={"user": "none", "max_discount_bps": 600})).status_code == 403

    async with get_db_session() as db:
        (await db.get(ResellerMember, fixture.first_id)).status = "disabled"
        (await db.get(Reseller, fixture.other)).status = "terminated"
    workspace_id = fixture.buyers[0]["default_workspace_id"]
    for inactive in (fixture.first, fixture.foreign_admin, fixture.foreign_sales, (await account())["id"]):
        fixture.auth["user_id"] = inactive
        for method, url, kwargs in (
            ("GET", "/me", {}),
            ("GET", "/customers", {}),
            ("GET", f"/customers/{workspace_id}", {}),
            ("GET", f"/customers/{workspace_id}/orders", {}),
            ("GET", "/members", {}),
            ("POST", "/members", {"json": {"user": "fixture", "max_discount_bps": 500}}),
            ("PATCH", f"/members/{fixture.first_id}", {"json": {"max_discount_bps": 500}}),
            ("GET", "/coupons", {}),
            ("GET", f"/coupons/{issued.json()['id']}", {}),
            ("POST", "/coupons", {"json": body}),
            ("GET", "/commissions", {}),
            ("GET", "/statements", {}),
            ("GET", "/statements/2026-11/export", {}),
            ("POST", "/referral", {}),
            ("POST", "/customer-reports", {"json": {"phone_number": "test"}}),
            ("POST", "/customers/transfer", {"json": {
                "from_sales_member_id": fixture.first_id, "to_sales_member_id": fixture.second_id,
            }}),
        ):
            denied = await client.request(method, base + url, **kwargs)
            assert denied.status_code == 403, (url, denied.text)
