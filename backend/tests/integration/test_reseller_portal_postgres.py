"""Run reseller ownership filters against the PostgreSQL-backed tables."""
from tests.integration.test_billing_postgres import postgres  # noqa: F401
from tests.unit.test_reseller_portal import portal_fixture  # noqa: F401


async def test_customer_and_order_scope_in_postgres(postgres, portal_fixture):
    fixture = portal_fixture
    client = fixture.client
    own, another, foreign = [item["default_workspace_id"] for item in fixture.buyers]
    result = await client.get("/api/reseller/customers")
    assert result.status_code == 200, result.text
    assert [row["workspace_id"] for row in result.json()["items"]] == [own]
    assert (await client.get(f"/api/reseller/customers/{own}/orders")).json()["total"] == 1
    assert (await client.get(f"/api/reseller/customers/{another}/orders")).status_code == 404
    fixture.auth["user_id"] = fixture.manager
    assert {row["workspace_id"] for row in (await client.get("/api/reseller/customers")).json()["items"]} == {own, another}
    assert (await client.get(f"/api/reseller/customers/{foreign}/orders")).status_code == 404
