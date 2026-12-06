"""One active upgrade reservation per source term under PostgreSQL concurrency."""
import asyncio
from datetime import timedelta
from uuid import uuid4

from billing.payments import create_order
from billing.service import BillingError
from tests.integration.test_billing_postgres import postgres  # noqa: F401
from tests.unit.test_billing_upgrades import paid_pro, upgrade_terms
from tests.unit.test_reseller_checkout import offer, payment_adapter  # noqa: F401


async def test_racing_different_coupons_cannot_reserve_the_same_upgrade(postgres, payment_adapter, monkeypatch):
    platform, reseller, buyer, _, clock = await paid_pro(monkeypatch)
    clock[0] += timedelta(days=2)
    coupons = [await offer(platform, reseller, plan_id="max", bps=bps) for bps in (500, 800, 900)]
    reservations = await asyncio.gather(*(create_order(
        **upgrade_terms(buyer), coupon_code=coupon["code"], request_key=uuid4().hex,
    ) for coupon in coupons), return_exceptions=True)
    allowed = [order for order in reservations if isinstance(order, dict)]
    conflicts = [order.code for order in reservations if isinstance(order, BillingError)]
    assert len(allowed) == 1 and allowed[0]["upgrade"]
    assert conflicts == ["UPGRADE_IN_PROGRESS", "UPGRADE_IN_PROGRESS"]
