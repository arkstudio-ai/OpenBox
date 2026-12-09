"""A rotated refresh token stops working, and HTTPS deployments mark the cookie Secure.

Each refresh issued a new cookie but left the old token valid for its whole
week, so a copied token outlived every rotation. Replays inside a short grace
period still succeed: restored tabs refresh together, and a phone retries
when the first response was lost.
"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from auth import routes
from auth.jwt import create_refresh_token, init_auth
from cache.memory_cache import MemoryCache
from db.repository.user_repo import PgUserRepo


@pytest.fixture
async def auth_app(monkeypatch):
    from uuid import uuid4

    init_auth("rotation-test-secret-" + "x" * 24)
    cache = MemoryCache()
    monkeypatch.setattr(routes, "_cache", cache)
    from auth import ticket
    monkeypatch.setattr(ticket, "_cache", cache)
    user = await PgUserRepo().create(id=f"rot-{uuid4().hex[:10]}", username=f"rot-{uuid4().hex[:10]}",
                                     password_hash="unused")
    app = FastAPI()
    app.include_router(routes.router)
    return SimpleNamespace(app=app, cache=cache, user=user)


def _client(app, base_url="http://localhost"):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url)


async def _refresh(client, token, **headers):
    return await client.post("/api/auth/refresh", cookies={"refresh_token": token}, headers=headers)


async def test_rotation_revokes_the_old_token_after_the_grace_period(auth_app, monkeypatch):
    old = create_refresh_token(auth_app.user["id"])
    async with _client(auth_app.app) as client:
        first = await _refresh(client, old)
        assert first.status_code == 200, first.text
        new = first.cookies["refresh_token"]
        assert new and new != old
        # Two tabs (or a retried phone request) present the same cookie at once.
        assert (await _refresh(client, old)).status_code == 200

        # The grace period has passed since the first exchange.
        monkeypatch.setattr(routes, "ROTATION_GRACE_SECONDS", 0, raising=False)
        await asyncio.sleep(0.01)
        replay = await _refresh(client, old)
        assert replay.status_code == 401 and replay.json()["detail"] == "Token has been revoked"
        extension = await client.post("/api/auth/extension-auth", json={"refresh_token": old})
        assert extension.status_code == 401

        # The token the rotation issued keeps the user signed in.
        assert (await _refresh(client, new)).status_code == 200


async def test_logout_still_revokes_at_once(auth_app):
    token = create_refresh_token(auth_app.user["id"])
    async with _client(auth_app.app) as client:
        await auth_app.cache.set(routes._blacklist_key(token), "1", ttl=60)
        assert (await _refresh(client, token)).status_code == 401


@pytest.mark.parametrize("base_url,headers,public,secure", [
    ("http://localhost", {}, "", False),
    ("https://app.example", {}, "", True),
    ("http://backend:8080", {"X-Forwarded-Proto": "https"}, "", True),
    ("http://backend:8080", {}, "https://app.example", True),
])
async def test_refresh_cookie_is_secure_whenever_the_site_is_https(auth_app, monkeypatch, base_url, headers,
                                                                   public, secure):
    from core.config import get_config
    monkeypatch.setattr(get_config(), "public_base_url", public)
    token = create_refresh_token(auth_app.user["id"])
    async with _client(auth_app.app, base_url) as client:
        response = await _refresh(client, token, **headers)
    assert response.status_code == 200, response.text
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Path=/api/auth" in cookie
    assert ("Secure" in cookie) is secure
