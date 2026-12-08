"""Orders and paid receipts. Browser redirects never credit an account."""
import os
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from billing.checkout_reservations import (
    CLOSED_PAYMENT_REVIEW, holds_reservation, reservation_deadline, reservation_expired,
)
from billing.providers import PaidReceipt, CancelledReceipt, VerifiedReceipt, TradeNotCreated, get_provider
from billing.denomination import read_ratio, video_ratio
from billing.order_prices import OrderPrice, subscription_price, topup_price, upgrade_price
from billing.plans import plan_catalog
from billing.service import BillingError, lock_balance, now, post_ledger
from billing.subscriptions import CHINA, active_subscription, apply_subscription, require_topup_allowed, utc
from billing.upgrades import CONFIRMED_UPGRADE_CLOSE, find_open_upgrade, upgrade_offer
from core.identifier import ascending as generate_id
from db.base import get_db_session
from db.models.billing import PaymentOrder, PaymentOrderRequest
from db.models.reseller import ResellerCustomer
from reseller.attribution import AttributionError, checkout_attribution
from reseller.commissions import record_paid_sale
from reseller.coupons import CONFIRMED_COUPON_CLOSE, checkout_reservation, find_coupon


UPGRADE_PAYMENT_REVIEW = "upgrade_payment_review"


def _upgrade_expiration(order: PaymentOrder) -> datetime | None:
    expiration = (order.product or {}).get("upgrade_expires_at")
    return datetime.fromisoformat(expiration) if expiration else None


def _require_current_upgrade_quote(order: PaymentOrder, at: datetime) -> None:
    expiration = _upgrade_expiration(order)
    if (order.product or {}).get("upgrade_from_subscription_id") and (
        expiration is None or utc(at) >= expiration
    ):
        raise BillingError("PAYMENT_PRICE_CHANGED", "The upgrade quote has expired; request a new quote")


def order_view(order: PaymentOrder) -> dict:
    product = order.product or {}
    credits = order.credits * video_ratio() / order.credits_per_cny
    view = {"id": order.id, "provider": order.provider, "credits": str(credits),
            "status": order.status, "checkout_url": order.checkout_url if order.status == "pending" else None,
            "created_at": order.created_at, "paid_at": order.paid_at,
            "cancelled_at": order.cancelled_at, "cancellation_reason": order.cancellation_reason,
            "reconcile_required": order.status == "cancelled"
            and order.cancellation_reason in {"trade_not_created", UPGRADE_PAYMENT_REVIEW, CLOSED_PAYMENT_REVIEW},
            "kind": order.kind, "amount_fen": order.amount_fen, "currency": order.currency,
            "plan_id": product.get("plan", {}).get("id"), "cycle": product.get("cycle"),
            "starts_at": product.get("starts_at"), "ends_at": product.get("ends_at")}
    if "coupon_code" in product:
        view.update(coupon_code=product["coupon_code"], list_price_fen=order.list_price_fen)
    if product.get("upgrade_from_subscription_id"):
        view.update(upgrade=True, list_price_fen=order.list_price_fen)
    return view


def callback_url(provider_name: str) -> str | None:
    provider = get_provider(provider_name)
    if getattr(provider, "confirmation_mode", "callback") == "query":
        if not callable(getattr(provider, "query_payment", None)):
            raise BillingError("PAYMENT_UNAVAILABLE", "Query confirmation requires signed payment queries")
        return None
    public_url = os.environ.get("PAYMENT_PUBLIC_BASE_URL", "").rstrip("/")
    parsed = urlsplit(public_url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise BillingError("PAYMENT_UNAVAILABLE", "Configure an HTTPS payment callback base URL")
    return f"{public_url}/api/billing/webhooks/{provider_name}"


def _matches_request(order, *, kind, provider_name, user_id, amount_fen, plan_id, cycle, coupon_code, upgrade=False):
    product = order.product or {}
    list_price = order.list_price_fen if order.list_price_fen is not None else order.amount_fen
    same_product = (list_price == amount_fen if kind == "topup" else
                    (product.get("plan", {}).get("id"), product.get("cycle")) == (plan_id, cycle))
    return (order.kind, order.provider, order.user_id) == (kind, provider_name, user_id) and (
        same_product and product.get("coupon_code") == coupon_code
        and (not upgrade or product.get("upgrade_from_subscription_id") is not None)
    )


@dataclass(frozen=True)
class CheckoutDetails:
    price: OrderPrice
    credits: Decimal
    ratio: Decimal
    product: dict | None
    coupon_id: str | None
    attribution: ResellerCustomer | None
    reservation: PaymentOrder | None
    open_upgrade: PaymentOrder | None


async def _checkout_details(db: AsyncSession, *, workspace_id: str, kind: str,
                            amount_fen: int | None, plan_id: str | None, cycle: str | None,
                            coupon_code: str | None, at: datetime, preview: bool = False,
                            upgrade: bool = False) -> CheckoutDetails:
    catalog = plan_catalog()
    ratio = read_ratio(catalog.topup.credits_per_yuan)
    product = None
    plan = None
    upgrade_terms = None
    open_upgrade = None
    if kind == "subscription":
        if cycle == "yearly":
            raise BillingError("YEARLY_PLAN_UNAVAILABLE", "Only monthly subscriptions are available")
        if plan_id not in {"pro", "max"} or cycle != "monthly":
            raise BillingError("INVALID_PLAN", "请选择有效的套餐和账期")
        plan = catalog.plan(plan_id)
        credits = plan.video_allowance(ratio)
        product = {"plan": plan.model_dump(mode="json"), "cycle": cycle, "version": catalog.version,
                   "settlement_price_fen": plan.settlement_price_fen, "payment_fee_fen": plan.payment_fee_fen}
        upgrade_terms = await upgrade_offer(db, workspace_id, catalog.plan("pro"), plan, at, required=upgrade)
        if upgrade_terms is not None:
            product["upgrade_from_subscription_id"] = upgrade_terms.subscription_id
            product["upgrade_remaining_ratio"] = str(upgrade_terms.remaining)
            next_day = utc(at).astimezone(CHINA).date() + timedelta(days=1)
            product["upgrade_expires_at"] = datetime.combine(next_day, time.min, CHINA).isoformat()
            open_upgrade = await find_open_upgrade(db, workspace_id, upgrade_terms.subscription_id)
    elif kind == "topup":
        if type(amount_fen) is not int or not catalog.topup.min_amount_fen <= amount_fen <= catalog.topup.max_amount_fen:
            raise BillingError("INVALID_TOPUP_AMOUNT", "充值金额超出允许范围")
        await require_topup_allowed(db, workspace_id, at)
        credits = Decimal(amount_fen) * ratio / 100
    else:
        raise BillingError("INVALID_PLAN", "未知订购类型")
    coupon = await find_coupon(db, coupon_code) if coupon_code is not None else None
    try:
        attribution = await checkout_attribution(db, workspace_id, at=at, coupon=coupon, preview=preview)
    except AttributionError as exc:
        raise BillingError(exc.code, "Coupon is unavailable for this workspace") from exc
    reservation = None
    discount = 0
    if coupon is not None:
        reservation = await checkout_reservation(db, coupon, at=at, kind=kind, plan_id=plan_id, preview=preview)
        discount = coupon.discount_bps
        product = {**(product or {}), "coupon_code": coupon.code}
    if upgrade_terms is not None:
        price = upgrade_price(upgrade_terms.source, plan, upgrade_terms.paid_fen, upgrade_terms.remaining, discount)
        product.update(settlement_price_fen=price.settlement_price_fen, payment_fee_fen=price.payment_fee_fen)
    elif plan is not None:
        price = subscription_price(plan, cycle, discount)
    else:
        price = topup_price(amount_fen, discount)
    return CheckoutDetails(price, credits, ratio, product, coupon.id if coupon is not None else None,
                           attribution, reservation, open_upgrade)


async def quote_order(*, workspace_id: str, user_id: str, provider_name: str,
                      amount_fen: int | None = None, kind: str = "topup",
                      plan_id: str | None = None, cycle: str | None = None,
                      coupon_code: str | None = None, upgrade: bool = False) -> dict:
    """Preview checkout using the same catalogue and coupon rules, without binding or reserving."""
    code = coupon_code.strip().upper() if coupon_code is not None else None
    async with get_db_session() as db:
        at = now()
        details = await _checkout_details(db, workspace_id=workspace_id, kind=kind, amount_fen=amount_fen,
            plan_id=plan_id, cycle=cycle, coupon_code=code, at=at, preview=True, upgrade=upgrade)
        attribution = details.attribution
        for pending, error_code in (
            (details.reservation, "RESELLER_COUPON_RESERVED"),
            (details.open_upgrade, "UPGRADE_IN_PROGRESS"),
        ):
            if pending is not None and (
                reservation_expired(pending, at)
                or pending is details.reservation and pending.workspace_id == workspace_id
                and pending.user_id == user_id
            ):
                continue
            if pending is not None and not (
                pending.workspace_id == workspace_id and pending.status == "pending"
                and pending.amount_fen == details.price.amount_fen and pending.product == details.product
                and pending.reseller_id == (attribution.reseller_id if attribution else None)
                and pending.reseller_sales_member_id == (attribution.sales_member_id if attribution else None)
                and _matches_request(pending, kind=kind, provider_name=provider_name, user_id=user_id,
                                     amount_fen=amount_fen, plan_id=plan_id, cycle=cycle, coupon_code=code,
                                     upgrade=upgrade)
            ):
                raise BillingError(error_code, "A different checkout already holds this purchase")
        result = {"amount_fen": details.price.amount_fen, "list_price_fen": details.price.list_price_fen}
        if (details.product or {}).get("upgrade_from_subscription_id"):
            result["upgrade"] = True
        return result


def _check_expected_amount(expected: int | None, actual: int) -> None:
    if expected is not None and expected != actual:
        raise BillingError("PAYMENT_PRICE_CHANGED", "The price has changed; request a new quote")


async def create_order(*, workspace_id: str, user_id: str, provider_name: str,
                       request_key: str, amount_fen: int | None = None,
                       kind: str = "topup", plan_id: str | None = None, cycle: str | None = None,
                       coupon_code: str | None = None, expected_amount_fen: int | None = None,
                       upgrade: bool = False) -> dict:
    for _ in range(3):
        try:
            return await _create_order(workspace_id=workspace_id, user_id=user_id, provider_name=provider_name,
                request_key=request_key, amount_fen=amount_fen, kind=kind, plan_id=plan_id, cycle=cycle,
                coupon_code=coupon_code, expected_amount_fen=expected_amount_fen, upgrade=upgrade)
        except _ReplaceCheckout as replacement:
            await cancel_order(workspace_id=replacement.workspace_id,
                               user_id=replacement.user_id, order_id=replacement.order_id)
    raise BillingError("PAYMENT_ORDER_CHANGED", "Checkout changed concurrently; try again")


class _ReplaceCheckout(Exception):
    def __init__(self, order: PaymentOrder):
        self.workspace_id, self.user_id, self.order_id = order.workspace_id, order.user_id, order.id


async def _create_order(*, workspace_id: str, user_id: str, provider_name: str,
                        request_key: str, amount_fen: int | None, kind: str, plan_id: str | None,
                        cycle: str | None, coupon_code: str | None, expected_amount_fen: int | None,
                        upgrade: bool) -> dict:
    if kind == "subscription" and cycle == "yearly":
        raise BillingError("YEARLY_PLAN_UNAVAILABLE", "Only monthly subscriptions are available")
    get_provider(provider_name)
    callback_url(provider_name)
    if coupon_code is not None:
        coupon_code = coupon_code.strip().upper()
    async with get_db_session() as db:
        # Serializes checkout creation with settlement and other checkout tabs.
        await lock_balance(db, workspace_id)
        attempt = await db.get(PaymentOrderRequest, (workspace_id, request_key))
        order = (await db.get(PaymentOrder, attempt.order_id) if attempt else
                 (await db.scalars(select(PaymentOrder).where(
                     PaymentOrder.workspace_id == workspace_id,
                     PaymentOrder.request_key == request_key))).one_or_none())
        if order is not None:
            if not _matches_request(order, kind=kind, provider_name=provider_name, user_id=user_id,
                                    amount_fen=amount_fen, plan_id=plan_id, cycle=cycle, coupon_code=coupon_code,
                                    upgrade=upgrade):
                raise BillingError("PAYMENT_IDEMPOTENCY_CONFLICT", "This request key belongs to a different order")
            _check_expected_amount(expected_amount_fen, order.amount_fen)
        else:
            at = now()
            details = await _checkout_details(db, workspace_id=workspace_id, kind=kind, amount_fen=amount_fen,
                plan_id=plan_id, cycle=cycle, coupon_code=coupon_code, at=at, upgrade=upgrade)
            price, product = details.price, details.product
            _check_expected_amount(expected_amount_fen, price.amount_fen)
            attribution = details.attribution
            reseller_id = attribution.reseller_id if attribution is not None else None
            sales_member_id = attribution.sales_member_id if attribution is not None else None
            candidates = (await db.scalars(select(PaymentOrder).where(
                PaymentOrder.workspace_id == workspace_id, PaymentOrder.user_id == user_id,
                PaymentOrder.provider == provider_name, PaymentOrder.kind == kind,
                PaymentOrder.status == "pending", PaymentOrder.amount_fen == price.amount_fen,
                PaymentOrder.credits == details.credits,
                PaymentOrder.reseller_coupon_id == details.coupon_id,
                PaymentOrder.reseller_id == reseller_id,
                PaymentOrder.reseller_sales_member_id == sales_member_id,
            ).order_by(PaymentOrder.created_at.desc(), PaymentOrder.id.desc()))).all()
            # Keep snapshots immutable; a changed price/catalog is a new purchase.
            order = next((candidate for candidate in candidates
                          if candidate.product == product and not reservation_expired(candidate, at)), None)
            reservation = details.reservation
            if reservation is not None:
                if reservation_expired(reservation, at) or (
                    reservation.workspace_id == workspace_id and reservation.user_id == user_id
                ):
                    # Roll back the new attribution/reservation before contacting the old gateway.
                    raise _ReplaceCheckout(reservation)
                raise BillingError("RESELLER_COUPON_RESERVED", "Coupon is already held by another order")
            open_upgrade = details.open_upgrade
            if open_upgrade is not None and (order is None or order.id != open_upgrade.id):
                if reservation_expired(open_upgrade, at):
                    raise _ReplaceCheckout(open_upgrade)
                raise BillingError("UPGRADE_IN_PROGRESS", "A different checkout already holds this upgrade")
            if order is None:
                order = PaymentOrder(id=generate_id("pay"), workspace_id=workspace_id,
                    user_id=user_id, request_key=request_key, provider=provider_name,
                    amount_fen=price.amount_fen, list_price_fen=price.list_price_fen,
                    settlement_price_fen=price.settlement_price_fen, payment_fee_fen=price.payment_fee_fen,
                    invoicing_fee_fen=price.invoicing_fee_fen, reseller_coupon_id=details.coupon_id,
                    currency="CNY", credits=details.credits, credits_per_cny=details.ratio,
                    kind=kind, product=product,
                    status="pending", created_at=at, reseller_id=reseller_id,
                    reseller_sales_member_id=sales_member_id)
                db.add(order)
                await db.flush()
        if attempt is None:
            db.add(PaymentOrderRequest(workspace_id=workspace_id, request_key=request_key, order_id=order.id))
        if order.status != "pending":
            return order_view(order)
        order_id = order.id
    return await continue_order(workspace_id=workspace_id, user_id=user_id, order_id=order_id)


async def continue_order(*, workspace_id: str, user_id: str, order_id: str) -> dict:
    """Recover a checkout after navigation or an uncertain upstream response."""
    async with get_db_session() as db:
        order = await db.get(PaymentOrder, order_id)
        if order is None or order.workspace_id != workspace_id or order.user_id != user_id:
            raise BillingError("PAYMENT_ORDER_NOT_FOUND", "Order not found")
        if order.status == "paid":
            return order_view(order)
        if order.status == "cancelled":
            raise BillingError("PAYMENT_ORDER_CANCELLED", "This payment order is closed")
        provider_name, amount_fen = order.provider, order.amount_fen
        provider = get_provider(provider_name)
        existing_checkout = order.checkout_url
        deadline = reservation_deadline(order)
    if existing_checkout and callable(getattr(provider, "query_payment", None)):
        current = await refresh_order(workspace_id=workspace_id, user_id=user_id, order_id=order_id)
        if current["status"] != "pending":
            return current
    at = now()
    # An expired quote cannot issue a new link. Keep accepting an authentic
    # in-window callback until the separate replacement or close wins.
    _require_current_upgrade_quote(order, at)
    if reservation_expired(order, at):
        return await cancel_order(workspace_id=workspace_id, user_id=user_id, order_id=order_id)
    if existing_checkout and not getattr(provider, "refresh_checkout", False):
        async with get_db_session() as db:
            return order_view(await db.get(PaymentOrder, order_id))
    # Network outside the DB transaction. A timeout can be retried with the SAME
    # order id; the adapter contract requires the provider to deduplicate it.
    expiration = {"expires_at": deadline} if deadline and getattr(provider, "supports_checkout_expiration", False) else {}
    checkout = await provider.create_checkout(order_id=order_id, amount_fen=amount_fen,
        callback_url=callback_url(provider_name), **expiration)
    async with get_db_session() as db:
        await lock_balance(db, workspace_id)
        order = await db.get(PaymentOrder, order_id)
        # A callback or another checkout retry may have won the race.
        if order.status == "pending" and (not order.checkout_url or getattr(provider, "refresh_checkout", False)):
            at = now()
            _require_current_upgrade_quote(order, at)
            if reservation_expired(order, at):
                raise BillingError("PAYMENT_ORDER_CANCELLED", "This payment order has expired")
            order.checkout_url = checkout.url
            order.provider_order_id = checkout.provider_order_id
        return order_view(order)


async def create_app_checkout(*, workspace_id: str, user_id: str, order_id: str) -> dict:
    """Create an opaque native-SDK payload without trusting SDK callbacks.

    App payloads are intentionally ephemeral: persisting them in checkout_url
    would expose a non-URL value to web clients and unnecessarily retain a signed
    request. The merchant order id keeps repeated calls idempotent upstream.
    """
    async with get_db_session() as db:
        order = await db.get(PaymentOrder, order_id)
        if order is None or order.workspace_id != workspace_id or order.user_id != user_id:
            raise BillingError("PAYMENT_ORDER_NOT_FOUND", "Order not found")
        if order.status == "cancelled":
            raise BillingError("PAYMENT_ORDER_CANCELLED", "This payment order is closed")
        if order.status == "paid":
            return {"order": order_view(order), "provider": order.provider, "sdk_payload": None}
        at = now()
        _require_current_upgrade_quote(order, at)
        if reservation_expired(order, at):
            raise BillingError("PAYMENT_ORDER_CANCELLED", "This payment order has expired")
        provider_name, amount_fen = order.provider, order.amount_fen
        deadline = reservation_deadline(order)
    provider = get_provider(provider_name)
    creator = getattr(provider, "create_app_checkout", None)
    if not callable(creator):
        raise BillingError("PAYMENT_UNAVAILABLE", "This channel does not support native app checkout")
    expiration = {"expires_at": deadline} if deadline and getattr(provider, "supports_checkout_expiration", False) else {}
    checkout = await creator(order_id=order_id, amount_fen=amount_fen,
                             callback_url=callback_url(provider_name), **expiration)
    if checkout.provider_order_id != order_id:
        raise BillingError("PAYMENT_INVALID_CHECKOUT", "Payment channel returned a different order")
    async with get_db_session() as db:
        await lock_balance(db, workspace_id)
        order = await db.get(PaymentOrder, order_id)
        if order.status == "cancelled":
            raise BillingError("PAYMENT_ORDER_CANCELLED", "This payment order is closed")
        if order.status == "paid":
            return {"order": order_view(order), "provider": provider_name, "sdk_payload": None}
        at = now()
        _require_current_upgrade_quote(order, at)
        if reservation_expired(order, at):
            raise BillingError("PAYMENT_ORDER_CANCELLED", "This payment order has expired")
        order.provider_order_id = checkout.provider_order_id
        return {"order": order_view(order), "provider": provider_name, "sdk_payload": checkout.payload}


async def refresh_order(*, workspace_id: str, user_id: str, order_id: str) -> dict:
    """Explicit recovery if an asynchronous notification has not arrived."""
    async with get_db_session() as db:
        order = await db.get(PaymentOrder, order_id)
        if order is None or order.workspace_id != workspace_id or order.user_id != user_id:
            raise BillingError("PAYMENT_ORDER_NOT_FOUND", "Order not found")
        if order.status == "paid":
            return order_view(order)
        provider_name = order.provider
        cancellation_pending = order.status == "cancelled" and order.cancellation_reason == "trade_not_created"
        amount_fen = order.amount_fen
    query = getattr(get_provider(provider_name), "query_payment", None)
    if query is None:
        raise BillingError("PAYMENT_UNAVAILABLE", "This channel does not support payment queries")
    receipt = await query(order_id)
    if cancellation_pending and receipt is None:
        # The old cashier has now created a WAIT_BUYER_PAY trade. Finish the
        # user's existing cancellation intent before it can be paid there.
        close = getattr(get_provider(provider_name), "close_payment", None)
        if callable(close):
            try:
                receipt = await close(order_id, amount_fen)
            except Exception:
                receipt = await query(order_id)
                if receipt is None or isinstance(receipt, TradeNotCreated):
                    raise
    if receipt is not None:
        # Even custom adapters must not be able to settle an unrelated order
        # through this payer-authorized query endpoint.
        if receipt.order_id != order_id:
            raise BillingError("PAYMENT_INVALID_RECEIPT", "Query returned a different order")
        if not isinstance(receipt, TradeNotCreated):
            await apply_receipt(provider_name, receipt)
    async with get_db_session() as db:
        return order_view(await db.get(PaymentOrder, order_id))


async def cancel_order(*, workspace_id: str, user_id: str, order_id: str) -> dict:
    # Query first: closing a cashier is not proof of non-payment, and a payment
    # can complete while the merchant's notification is still in transit.
    async with get_db_session() as db:
        order = await db.get(PaymentOrder, order_id)
        if order is None or order.workspace_id != workspace_id or order.user_id != user_id:
            raise BillingError("PAYMENT_ORDER_NOT_FOUND", "Order not found")
        if order.status == "paid" or (order.status == "cancelled" and order.cancellation_reason != "trade_not_created"):
            return order_view(order)
        provider_name, amount_fen = order.provider, order.amount_fen
        reserved = holds_reservation(order)
    close = getattr(get_provider(provider_name), "close_payment", None)
    if not callable(close):
        if reserved:
            # Gateway adapters without a close operation cannot revoke an issued link.
            # The merchant checkout is closed; any authentic late funds go to reconciliation.
            await cancel_uncreated_order(provider_name, TradeNotCreated(order_id))
            async with get_db_session() as db:
                return order_view(await db.get(PaymentOrder, order_id))
        raise BillingError("PAYMENT_UNAVAILABLE", "This channel does not support cancelling payments")
    current = await refresh_order(workspace_id=workspace_id, user_id=user_id, order_id=order_id)
    if current["status"] != "pending":
        return current
    try:
        receipt = await close(order_id, amount_fen)
    except Exception:
        # The close may race a successful payment or time out after acceptance.
        current = await refresh_order(workspace_id=workspace_id, user_id=user_id, order_id=order_id)
        if current["status"] != "pending":
            return current
        raise
    if not isinstance(receipt, (CancelledReceipt, TradeNotCreated)) or receipt.order_id != order_id:
        raise BillingError("PAYMENT_INVALID_RECEIPT", "Close returned a different order")
    if isinstance(receipt, TradeNotCreated):
        await cancel_uncreated_order(provider_name, receipt)
    else:
        await apply_receipt(provider_name, receipt, closed_by_request=True)
    async with get_db_session() as db:
        return order_view(await db.get(PaymentOrder, order_id))


async def cancel_uncreated_order(provider_name: str, result: TradeNotCreated) -> None:
    """Cancel only the merchant order; an issued cashier can still report later."""
    async with get_db_session() as db:
        order = await db.get(PaymentOrder, result.order_id)
        if order is None or order.provider != provider_name:
            raise BillingError("PAYMENT_ORDER_NOT_FOUND", "Order not found for this payment channel")
        await lock_balance(db, order.workspace_id)
        await db.refresh(order)
        # An authenticated paid/closed notification can win this race.
        if order.status != "pending":
            return
        order.status = "cancelled"
        order.cancelled_at = now()
        order.cancellation_reason = "trade_not_created"
        order.checkout_url = None


async def close_expired_upgrade(workspace_id: str, subscription_id: str) -> None:
    async with get_db_session() as db:
        order = await find_open_upgrade(db, workspace_id, subscription_id)
        if order is None or not reservation_expired(order, now()):
            return
        order_id, user_id = order.id, order.user_id
    await cancel_order(workspace_id=workspace_id, user_id=user_id, order_id=order_id)


async def apply_receipt(provider_name: str, receipt: VerifiedReceipt, *, closed_by_request: bool = False) -> dict:
    if isinstance(receipt, PaidReceipt):
        return await settle_payment(provider_name, receipt)
    if not isinstance(receipt, CancelledReceipt):
        raise BillingError("PAYMENT_INVALID_RECEIPT", "Unknown payment receipt")
    async with get_db_session() as db:
        order = await db.get(PaymentOrder, receipt.order_id)
        if order is None or order.provider != provider_name:
            raise BillingError("PAYMENT_ORDER_NOT_FOUND", "Order not found for this payment channel")
        await lock_balance(db, order.workspace_id)
        await db.refresh(order)
        if (receipt.amount_fen, receipt.currency) != (order.amount_fen, order.currency):
            raise BillingError("PAYMENT_AMOUNT_MISMATCH", "Receipt amount or currency differs from the order")
        # TRADE_CLOSED may also follow a full refund. Never reinterpret a paid
        # order as unpaid or revoke its ledger through the cancellation path.
        if order.status == "paid" or order.provider_payment_id is not None:
            return {"accepted": True, "ignored": True}
        duplicate = order.status == "cancelled"
        order.status = "cancelled"
        order.cancelled_at = order.cancelled_at or now()
        if closed_by_request and order.reseller_coupon_id is not None:
            order.cancellation_reason = CONFIRMED_COUPON_CLOSE
        elif closed_by_request and (order.product or {}).get("upgrade_from_subscription_id"):
            order.cancellation_reason = CONFIRMED_UPGRADE_CLOSE
        elif order.cancellation_reason not in {CONFIRMED_COUPON_CLOSE, CONFIRMED_UPGRADE_CLOSE}:
            order.cancellation_reason = "gateway_closed"
        order.checkout_url = None
        return {"accepted": True, "duplicate": duplicate}


async def settle_payment(provider_name: str, receipt: PaidReceipt) -> dict:
    try:
        async with get_db_session() as db:
            order = await db.get(PaymentOrder, receipt.order_id)
            if order is None or order.provider != provider_name:
                raise BillingError("PAYMENT_ORDER_NOT_FOUND", "Order not found for this payment channel")
            account = await lock_balance(db, order.workspace_id)
            await db.refresh(order)  # another callback may have completed while waiting
            if (receipt.amount_fen, receipt.currency) != (order.amount_fen, order.currency):
                raise BillingError("PAYMENT_AMOUNT_MISMATCH", "Receipt amount or currency differs from the order")
            if order.status == "paid" or order.cancellation_reason in {UPGRADE_PAYMENT_REVIEW, CLOSED_PAYMENT_REVIEW}:
                if order.provider_payment_id != receipt.payment_id:
                    raise BillingError("PAYMENT_RECEIPT_CONFLICT", "Order already has a different payment")
                result = {"accepted": True, "duplicate": True}
                if order.cancellation_reason in {UPGRADE_PAYMENT_REVIEW, CLOSED_PAYMENT_REVIEW}:
                    result["reconcile_required"] = True
                return result
            if order.cancellation_reason in {CONFIRMED_COUPON_CLOSE, CONFIRMED_UPGRADE_CLOSE} or (
                order.cancellation_reason == "gateway_closed" and holds_reservation(order)
            ):
                # A confirmed close may have released the coupon or upgrade to a new order.
                raise BillingError("PAYMENT_RECEIPT_CONFLICT", "Payment conflicts with a confirmed close")
            if order.status == "cancelled" and holds_reservation(order):
                order.cancellation_reason = CLOSED_PAYMENT_REVIEW
                order.provider_payment_id = receipt.payment_id
                order.paid_at = utc(receipt.paid_at) if receipt.paid_at is not None else now()
                await db.flush()
                return {"accepted": True, "duplicate": False, "reconcile_required": True}
            source_id = (order.product or {}).get("upgrade_from_subscription_id")
            if source_id:
                paid_at, expiration = receipt.paid_at, _upgrade_expiration(order)
                deadline = reservation_deadline(order)
                timely = paid_at is not None and expiration is not None and (
                    utc(order.created_at).replace(microsecond=0) <= paid_at < min(expiration, deadline))
                source = await active_subscription(db, order.workspace_id, paid_at) if timely else None
                if source is None or source.id != source_id:
                    # Preserve authentic funds for reconciliation without granting a stale upgrade.
                    order.status = "cancelled"
                    order.cancelled_at = now()
                    order.cancellation_reason = UPGRADE_PAYMENT_REVIEW
                    order.checkout_url = None
                    order.provider_payment_id = receipt.payment_id
                    order.paid_at = utc(paid_at) if paid_at is not None else None
                    await db.flush()
                    return {"accepted": True, "duplicate": False, "reconcile_required": True}
            order.status = "paid"
            order.paid_at = utc(receipt.paid_at) if source_id else now()
            order.provider_payment_id = receipt.payment_id
            if order.kind == "subscription":
                await apply_subscription(db, account, order)
            else:
                ratio = video_ratio()
                post_ledger(db, account, amount=order.credits * ratio / order.credits_per_cny, kind="topup", ratio=ratio,
                            reference_id=order.id, key=f"payment:{order.id}")
            from sandbox.desktop_activation import enqueue_paid_activation
            await enqueue_paid_activation(db, order)
            await record_paid_sale(db, order)
            await db.flush()  # unique provider/payment-id checked before returning
            return {"accepted": True, "duplicate": False}
    except IntegrityError as exc:
        raise BillingError("PAYMENT_RECEIPT_CONFLICT", "Payment was already used by another order") from exc
