"""Concurrent public API sends on the existing disposable PostgreSQL fixture."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from api.v1.ids import internal_id
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.session import Session
from tests.integration.test_billing_postgres import postgres  # noqa: F401
from tests.unit.test_v1_routes import _session, client, default_config, key_identity, seed_scope  # noqa: F401


@pytest.mark.parametrize("replay", [False, True], ids=["different-requests", "same-request"])
async def test_concurrent_public_sends_keep_one_input_and_its_original_cap(postgres, default_config, monkeypatch, replay):
    from api.v1 import messages
    from billing import credit_cap

    monkeypatch.setenv("BILLING_MODE", "off")
    monkeypatch.setattr("agent.inbox.wake_inbox_session", AsyncMock(return_value=None))
    monkeypatch.setattr(messages, "_wait_for_user_message", AsyncMock(return_value=None))
    # Both clients complete the fast lookup before either can enter admission.
    barrier = asyncio.Barrier(2)
    lookup = messages._accepted_item

    async def both_lookup(*args, **kwargs):
        receipt = await lookup(*args, **kwargs)
        if kwargs.get("db") is None:
            await barrier.wait()
        return receipt

    monkeypatch.setattr(messages, "_accepted_item", both_lookup)
    bound = []
    setter = credit_cap.set_cap_locked

    def bind(row, limit):
        bound.append(str(limit))
        setter(row, limit)

    monkeypatch.setattr(credit_cap, "set_cap_locked", bind)

    uid, wid = await seed_scope()
    async with client(key_identity(uid, wid)) as http:
        public = await _session(http)
        route = f"/sessions/{public}/messages"

        async def send(key, limit):
            return await http.post(route, json={"text": key, "client_message_id": key, "max_credits": limit})
        first, second = await asyncio.gather(send("A", "2"), send("A" if replay else "B", "8"))
    assert sorted((first.status_code, second.status_code)) == ([202, 202] if replay else [202, 409])
    sid = internal_id(public, "session")
    async with get_db_session() as db:
        only, = (await db.scalars(select(AgentInboxItem).where(AgentInboxItem.session_id == sid))).all()
        cap = (await db.get(Session, sid)).credit_cap["max"]
    assert bound == [cap]
    if replay:
        assert only.prompt == "A" and cap in {"2", "8"}
        assert first.json() == second.json()
    else:
        assert (only.prompt, cap) == (("A", "2") if first.status_code == 202 else ("B", "8"))

@pytest.fixture(params=["UTC", "Asia/Singapore"])
def cap_timezone(request, monkeypatch):
    import time
    try:
        with monkeypatch.context() as patch:
            patch.setenv("TZ", request.param)
            time.tzset()
            yield
    finally:
        time.tzset()


async def test_new_request_excludes_previous_image_before_and_after_settlement(
        postgres, default_config, monkeypatch, cap_timezone):
    from datetime import datetime, timezone
    from decimal import Decimal
    from types import SimpleNamespace
    from api.v1 import messages
    from billing import credit_cap, image_charges, media
    from billing.denomination import video_ratio
    from db.models.billing import UsageEvent

    monkeypatch.setenv("BILLING_MODE", "shadow")
    monkeypatch.setattr("agent.inbox.wake_inbox_session", AsyncMock())
    monkeypatch.setattr(messages, "_wait_for_user_message", AsyncMock(return_value=None))
    uid, wid = await seed_scope()
    async with client(key_identity(uid, wid)) as http:
        public = await _session(http)
        sid = internal_id(public, "session")
        ctx = SimpleNamespace(workspace_id=wid, user_id=uid, session_id=sid)
        price = media.quote_image("gpt-image-2", 1).credits / video_ratio()
        await credit_cap.set_cap(sid, price * 2)

        async def charge(key):
            await media.settle_image(key=key, workspace_id=wid, user_id=uid, session_id=sid,
                                     model_id="gpt-image-2", count=1)

        for key in ("image:finished", "image:late"):
            await image_charges.reserve(ctx, key, [key + "-asset"], "gpt-image-2", None)
        await charge("image:finished")
        receipt = await http.post(f"/sessions/{public}/messages", json={
            "text": "a new image", "client_message_id": "new", "max_credits": format(price.normalize(), "f")})
        assert receipt.status_code == 202
        async with get_db_session() as db:
            row = await db.get(Session, sid)
            since = datetime.fromisoformat(row.credit_cap["since"])
            assert since.utcoffset().total_seconds() == 0
            # Exercise requests already stored by the pre-upgrade API.
            row.credit_cap = {**row.credit_cap, "since": since.replace(tzinfo=None).isoformat()}
        assert (await credit_cap.status(row))["spent"] == "0"
        await charge("image:late")
        async with get_db_session() as db:
            event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == "image:late"))
            assert event.media_admitted_at < since <= event.created_at
        assert (await credit_cap.status(row))["spent"] == "0"
        await image_charges.reserve(ctx, "image:current", ["current-asset"], "gpt-image-2", None)
        assert Decimal((await credit_cap.status(row))["in_flight"]) == price
        await charge("image:current")
        view = await credit_cap.status(row)
        assert Decimal(view["settled"]) == price and view["in_flight"] == "0"
        assert datetime.fromisoformat(view["since"]) == since.astimezone(timezone.utc)
