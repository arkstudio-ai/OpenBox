"""Exercise tenant and salesperson scope with the actual reseller routes."""
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select, update

from api.resellers import invitation_router, router
from auth.middleware import get_current_user
from billing.service import now
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.billing import PaymentOrder
from db.models.reseller import Reseller, ResellerMember, ResellerSalesInvitation
from db.models.user import User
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
    app.include_router(invitation_router)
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
        _assert_public_reseller_data(result)


def _assert_public_reseller_data(result):
    assert not _data_keys(result) & {"messages", "content", "asset_url", "material_url", "checkout_url",
                                     "asset_id", "session_id", "resource_url", "gpt_limit"}
    assert "secret.invalid" not in str(result) and "private test" not in str(result)


async def test_read_only_customer_list_batches_quota_without_locking_rows(portal_fixture):
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import Session

    statements = []

    def observe(execution):
        statements.append(str(execution.statement.compile(dialect=postgresql.dialect())))

    portal_fixture.auth["user_id"] = portal_fixture.manager
    event.listen(Session, "do_orm_execute", observe)
    try:
        result = await portal_fixture.client.get("/api/reseller/customers")
    finally:
        event.remove(Session, "do_orm_execute", observe)
    assert result.status_code == 200
    assert len(result.json()["items"]) == 2
    assert all("FOR UPDATE" not in statement for statement in statements)
    assert sum("FROM usage_events" in statement for statement in statements) == 1


async def test_reseller_spend_nets_reversals_in_the_original_window(portal_fixture, monkeypatch):
    from db.models.billing import CreditLedger
    from reseller import portal

    monkeypatch.setattr(portal, "video_ratio", lambda: Decimal(300))
    at = now()
    workspace = portal_fixture.buyers[0]["default_workspace_id"]
    key = uuid4().hex
    async with get_db_session() as db:
        member = await db.get(ResellerMember, portal_fixture.first_id)
        for name, age, debit, ratio, reversal_age in [
            ("old-returned", 31, "7", 1, 1),
            ("recent-returned", 29, "2.73", 1, 1),
            ("good-old-units", 2, "1.25", 1, None),
            ("good-new-units", 2, "100.50", 300, None),
            ("future-return", 1, "3", 300, -1),
        ]:
            event = f"{key}:{name}"
            db.add(CreditLedger(id=uuid4().hex, idempotency_key=f"usage:{event}", kind="usage", reference_id=event,
                                workspace_id=workspace, meter="video", amount=-Decimal(debit), credits_per_cny=ratio,
                                balance_after=Decimal(0), created_at=at - timedelta(days=age)))
            if reversal_age is not None:
                db.add(CreditLedger(id=uuid4().hex, idempotency_key=f"usage-reversal:{event}", kind="usage_reversal",
                                    reference_id=event, workspace_id=workspace, meter="video",
                                    amount=Decimal(debit) * 300 / ratio, credits_per_cny=300,
                                    balance_after=Decimal(0), created_at=at - timedelta(days=reversal_age)))
        await db.flush()
        result = await portal.customer_rows(db, member, at, page=1, page_size=10)
        assert Decimal(result["items"][0]["video_credits_used_30d"]) == Decimal("478.50")
        after = await portal.customer_rows(db, member, at + timedelta(days=1), page=1, page_size=10)
        assert Decimal(after["items"][0]["video_credits_used_30d"]) == Decimal("475.50")


async def test_every_reseller_route_preserves_the_private_data_boundary(portal_fixture):
    import csv
    import io
    from fastapi.routing import APIRoute
    from sqlalchemy import select
    from db.models.reseller import ResellerCommission, ResellerStatement, ResellerStatementLine

    fixture = portal_fixture
    at = now()
    month = at.date().replace(day=1)
    async with get_db_session() as db:
        order = await db.scalar(select(ResellerCommission).where(
            ResellerCommission.reseller_id == fixture.reseller,
            ResellerCommission.sales_member_id == fixture.first_id,
        ))
        statement = ResellerStatement(id="privacy-statement", reseller_id=fixture.reseller, month=month,
                                      total_fen=order.amount_fen, generated_at=at)
        db.add(statement)
        await db.flush()
        db.add(ResellerStatementLine(order_id=order.order_id, kind="commission", statement_id=statement.id,
                                    amount_fen=order.amount_fen, occurred_at=at))
    candidate = await account()
    outsider = await account()
    recipient = await account()
    fixture.auth["user_id"] = fixture.manager
    invited = await fixture.client.post("/api/reseller/members", json={"user": recipient["id"], "max_discount_bps": 500})
    revocable = await fixture.client.post("/api/reseller/members", json={"user": "revocable-fixture", "max_discount_bps": 500})
    assert invited.status_code == revocable.status_code == 201
    parameters = dict(workspace_id=fixture.buyers[0]["default_workspace_id"], coupon_id=fixture.coupons[0]["id"],
                      member_id=fixture.first_id, month=month.strftime("%Y-%m"),
                      invitation_id=revocable.json()["invitation_id"])
    bodies = {
        ("POST", "/members"): {"user": candidate["id"], "max_discount_bps": 500},
        ("POST", "/invitations/{invitation_id}/revoke"): {},
        ("PATCH", "/members/{member_id}"): {"max_discount_bps": 900},
        ("POST", "/referral"): {},
        ("POST", "/customer-reports"): {"phone_number": "+12025550123"},
        ("POST", "/customers/transfer"): {"from_sales_member_id": fixture.first_id, "to_sales_member_id": fixture.second_id},
        ("POST", "/coupons"): {"scope": "subscription", "discount_bps": 500,
                               "expires_at": (at + timedelta(days=2)).isoformat()},
    }
    routes = [route for route in (*router.routes, *invitation_router.routes) if isinstance(route, APIRoute)]
    for route in routes:
        for method in route.methods:
            if route.path.startswith("/api/reseller-invitations/"):
                buyer_path = route.path.format(invitation_id=invited.json()["invitation_id"])
                args = {}
                fixture.auth["user_id"] = recipient["id"]
            else:
                suffix = route.path.removeprefix("/api/reseller")
                buyer_path = route.path.format(**parameters)
                args = {"json": bodies[method, suffix]} if method in ("POST", "PATCH") else {}
                fixture.auth["user_id"] = fixture.first if suffix in ("/referral", "/customer-reports") else fixture.manager
            response = await fixture.client.request(method, buyer_path, **args)
            assert response.is_success, (method, buyer_path, response.text)
            if response.headers["content-type"].startswith("text/csv"):
                rows = list(csv.DictReader(io.StringIO(response.text.lstrip("\ufeff"))))
                assert rows
                _assert_public_reseller_data(rows)
            else:
                _assert_public_reseller_data(response.json())
            fixture.auth["user_id"] = outsider["id"]
            denied = await fixture.client.request(method, buyer_path, **args)
            assert denied.status_code in {403, 404}, (method, buyer_path, denied.status_code)
            _assert_public_reseller_data(denied.json())


async def test_member_caps_and_inactive_reseller_deny_every_entry(portal_fixture):
    fixture = portal_fixture
    client = fixture.client
    base = "/api/reseller"
    new_sales = await account()
    fixture.auth["user_id"] = fixture.manager
    added = await client.post(base + "/members", json={"user": new_sales["username"], "max_discount_bps": 800})
    assert added.status_code == 201, added.text
    invite = f"/api/reseller-invitations/{added.json()['invitation_id']}"
    assert (await client.get(invite)).status_code == 404
    assert (await client.post(invite + "/accept")).status_code == 404
    assert len((await client.get(base + "/members")).json()["items"]) == 2
    fixture.auth["user_id"] = new_sales["id"]
    for path in ("/me", "/customers", "/members", "/commissions", "/statements/2026-11/export"):
        assert (await client.get(base + path)).status_code == 403
    assert (await client.post(base + "/referral")).status_code == 403
    assert (await client.get(invite)).json()["accepted"] is False
    assert (await client.post(invite + "/accept")).json() == {"status": "accepted"}
    assert (await client.post(invite + "/accept")).status_code == 404
    accepted = (await client.get(base + "/me")).json()
    assert accepted["role"] == "sales" and accepted["max_discount_bps"] == 800
    fixture.auth["user_id"] = fixture.manager
    response = await client.patch(base + f"/members/{accepted['member_id']}", json={"max_discount_bps": 600})
    assert response.status_code == 200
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


async def test_invite_response_does_not_disclose_nonexistent_or_other_reseller_accounts(portal_fixture):
    fixture = portal_fixture
    fixture.auth["user_id"] = fixture.manager
    replies = [await fixture.client.post("/api/reseller/members", json={"user": target, "max_discount_bps": 600})
               for target in ("unregistered-fixture-account", fixture.foreign_sales)]
    assert [reply.status_code for reply in replies] == [201, 201]
    probes = []
    for reply in replies:
        result = reply.json()
        assert set(result) == {"status", "invitation_id"} and result["status"] == "pending"
        assert len(result["invitation_id"]) == 48
        probes.append(await fixture.client.get(f"/api/reseller-invitations/{result['invitation_id']}"))
    assert [reply.status_code for reply in probes] == [404, 404]
    assert probes[0].json() == probes[1].json() == {"detail": {"code": "RESELLER_INVITATION_UNAVAILABLE"}}
    listing = (await fixture.client.get("/api/reseller/invitations")).json()["items"]
    assert {item["target"] for item in listing} == {"unregistered-fixture-account", fixture.foreign_sales}
    assert all(set(item) == {"id", "target", "max_discount_bps", "expires_at"} for item in listing)


async def test_sales_invitations_can_be_recovered_replaced_and_revoked(portal_fixture, monkeypatch):
    fixture = portal_fixture
    fixture.auth["user_id"] = fixture.manager
    client = fixture.client
    monkeypatch.setattr("api.resellers.MAX_PENDING_SALES_INVITATIONS", 2)
    target = await account()
    body = {"user": target["username"], "max_discount_bps": 800}
    first = (await client.post("/api/reseller/members", json=body)).json()["invitation_id"]
    neutral = (await client.post("/api/reseller/members", json={**body, "user": "unmatched-fixture"})).json()["invitation_id"]
    blocked = await client.post("/api/reseller/members", json={**body, "user": "over-limit-fixture"})
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "RESELLER_INVITATION_LIMIT"
    second = (await client.post("/api/reseller/members", json=body)).json()["invitation_id"]
    recovered = (await client.get("/api/reseller/invitations")).json()["items"]
    assert {row["id"] for row in recovered} == {neutral, second}
    fixture.auth["user_id"] = target["id"]
    assert (await client.post(f"/api/reseller-invitations/{first}/accept")).status_code == 404
    assert (await client.get(f"/api/reseller-invitations/{second}")).status_code == 200
    fixture.auth["user_id"] = fixture.foreign_admin
    revoke = f"/api/reseller/invitations/{second}/revoke"
    assert (await client.post(revoke)).status_code == 404
    fixture.auth["user_id"] = fixture.manager
    assert (await client.post(revoke)).json() == {"status": "revoked"}
    assert [row["id"] for row in (await client.get("/api/reseller/invitations")).json()["items"]] == [neutral]
    fixture.auth["user_id"] = target["id"]
    assert (await client.post(f"/api/reseller-invitations/{second}/accept")).status_code == 404
    async with get_db_session() as db:
        audit = await db.scalar(select(AuditLog).where(AuditLog.action == "reseller.member.invite", AuditLog.resource_id == second))
        assert audit.details["target"] == target["username"]


async def test_disabled_sales_cannot_accept_another_invitation(portal_fixture):
    fixture = portal_fixture
    client = fixture.client
    target = await account()
    fixture.auth["user_id"] = fixture.manager
    first = (await client.post("/api/reseller/members", json={"user": target["username"], "max_discount_bps": 900})).json()["invitation_id"]
    second = (await client.post("/api/reseller/members", json={"user": target["id"], "max_discount_bps": 600})).json()["invitation_id"]
    fixture.auth["user_id"] = target["id"]
    assert (await client.post(f"/api/reseller-invitations/{first}/accept")).status_code == 404
    assert (await client.post(f"/api/reseller-invitations/{second}/accept")).json() == {"status": "accepted"}
    member_id = (await client.get("/api/reseller/me")).json()["member_id"]
    fixture.auth["user_id"] = fixture.manager
    assert (await client.patch(f"/api/reseller/members/{member_id}", json={"status": "disabled"})).status_code == 200
    assert (await client.get("/api/reseller/invitations")).json() == {"items": []}
    async with get_db_session() as db:
        stale = await db.get(ResellerSalesInvitation, first)
        assert stale.revoked_at is not None
        # A legacy invitation that escaped revocation must still be refused.
        stale.revoked_at, stale.target_user_id = None, target["id"]
    fixture.auth["user_id"] = target["id"]
    assert (await client.post(f"/api/reseller-invitations/{first}/accept")).status_code == 404
    assert (await client.get("/api/reseller/me")).status_code == 403
    async with get_db_session() as db:
        row = await db.get(ResellerMember, member_id)
        assert (row.status, row.max_discount_bps) == ("disabled", 600)


async def test_sales_invitation_reaches_account_by_phone_number(portal_fixture):
    fixture = portal_fixture
    fixture.auth["user_id"] = fixture.manager
    target, twin = await account(), await account()
    digits = f"{uuid4().int % 10**8:08d}"
    async with get_db_session() as db:
        await db.execute(update(User).where(User.id == target["id"]).values(phone_number=f"+86138{digits}"))
    body = {"user": f"138-{digits[:4]}-{digits[4:]}", "max_discount_bps": 500}
    invite = (await fixture.client.post("/api/reseller/members", json=body)).json()["invitation_id"]
    fixture.auth["user_id"] = target["id"]
    assert (await fixture.client.get(f"/api/reseller-invitations/{invite}")).status_code == 200
    # Once two accounts share the number, a fresh invitation names neither.
    async with get_db_session() as db:
        await db.execute(update(User).where(User.id == twin["id"]).values(phone_number=f"+86138{digits}"))
    fixture.auth["user_id"] = fixture.manager
    again = await fixture.client.post("/api/reseller/members", json=body)
    assert again.status_code == 201
    fixture.auth["user_id"] = target["id"]
    assert (await fixture.client.get(f"/api/reseller-invitations/{again.json()['invitation_id']}")).status_code == 404
