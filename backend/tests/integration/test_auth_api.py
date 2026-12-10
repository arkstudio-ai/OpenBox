"""Integration test for auth API — register, login, refresh, token validation."""
import asyncio
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient, ASGITransport

# Set env vars before any imports
os.environ["JWT_SECRET"] = "test-integration-secret-32bytes!!"
DATABASE_URL = os.environ.get("AUTH_TEST_DATABASE_URL") or "sqlite+aiosqlite:///:memory:"
os.environ["DATABASE_URL"] = DATABASE_URL
os.environ["REDIS_URL"] = "redis://localhost:6379/0"

# The module-scoped app shares asyncpg connections with its tests.
pytestmark = pytest.mark.asyncio(loop_scope="module")


@pytest.fixture(scope="module")
def anyio_backend():
    return "asyncio"


_test_cache = None


@pytest.fixture(scope="module")
async def app():
    """Use in-memory SQLite by default or a disposable PostgreSQL test database."""
    global _test_cache
    from cache.memory_cache import MemoryCache
    _test_cache = MemoryCache()

    # Force reload config to pick up env vars
    from core.config import reload_config
    config = reload_config()

    from db.base import init_engine, Base, close_engine
    engine = init_engine(DATABASE_URL)
    import db.models  # noqa
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    from auth import setup_auth
    setup_auth(config, _test_cache)

    from main import create_app
    application = create_app()
    yield application

    await close_engine()


@pytest.fixture
async def client(app):
    # Clear rate limit cache before each test
    if _test_cache:
        await _test_cache.close()
        _test_cache._store.clear()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_register(client):
    resp = await client.post("/api/auth/register", json={
        "username": "testuser1",
        "password": "password123",
        "email": "test@example.com",
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "access_token" in data
    assert data["user"]["username"] == "testuser1"
    assert "password_hash" not in data["user"]
    assert data["ui_mode"] == "light"
    headers = {"Authorization": f"Bearer {data['access_token']}"}
    prefs = await client.get("/api/auth/me/preferences", headers=headers)
    assert prefs.json()["extra"]["ui_mode"] == "light"


async def test_register_weak_password(client):
    resp = await client.post("/api/auth/register", json={
        "username": "weakuser",
        "password": "short",
    })
    assert resp.status_code == 400


async def test_register_duplicate_username(client):
    await client.post("/api/auth/register", json={
        "username": "dupuser1",
        "password": "password123",
    })
    resp = await client.post("/api/auth/register", json={
        "username": "dupuser1",
        "password": "password456",
    })
    assert resp.status_code == 409


async def test_register_can_be_switched_off(client, monkeypatch):
    """A single-tenant host closes sign-up: 403 with a code, and the public config says so."""
    from core.config import get_config
    monkeypatch.setattr(get_config(), "registration_enabled", False)
    resp = await client.post("/api/auth/register", json={
        "username": "closeduser", "password": "StrongPass123",
    })
    assert resp.status_code == 403
    assert resp.headers["X-Error-Code"] == "AUTH_REGISTRATION_DISABLED"
    config = await client.get("/api/auth/logto/config")
    assert config.json()["registration_enabled"] is False
    monkeypatch.setattr(get_config(), "registration_enabled", True)
    config = await client.get("/api/auth/logto/config")
    assert config.json()["registration_enabled"] is True


async def test_login_success(client):
    # Register
    reg = await client.post("/api/auth/register", json={
        "username": "loginuser1",
        "password": "mypassword1",
    })
    assert reg.status_code == 200, reg.text

    # Login
    resp = await client.post("/api/auth/login", json={
        "username": "loginuser1",
        "password": "mypassword1",
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "access_token" in data


async def test_login_wrong_password(client):
    await client.post("/api/auth/register", json={
        "username": "wrongpw1",
        "password": "correct123",
    })
    resp = await client.post("/api/auth/login", json={
        "username": "wrongpw1",
        "password": "wrong123",
    })
    assert resp.status_code == 401


async def test_password_lockout_and_expiry(app, client):
    from db.repository.user_repo import PgUserRepo

    username, password = "lockout_user", "correct123"
    registered = await client.post("/api/auth/register", json={"username": username, "password": password})
    assert registered.status_code == 200, registered.text
    user_id = registered.json()["user"]["id"]

    wrong_credentials = {"username": username, "password": "wrong123"}
    for _ in range(4):
        response = await client.post("/api/auth/login", json=wrong_credentials)
        assert (response.status_code, response.headers["X-Error-Code"]) == (401, "AUTH_INVALID_CREDENTIALS")
    response = await client.post("/api/auth/login", json=wrong_credentials)
    assert (response.status_code, response.json()["detail"]["code"]) == (423, "AUTH_ACCOUNT_LOCKED")

    repo = PgUserRepo()
    locked_user = await repo.get(user_id)
    assert locked_user["failed_login_count"] == 5
    deadline = datetime.fromisoformat(locked_user["locked_until"])
    now = datetime.now(timezone.utc)
    assert now + timedelta(minutes=14) < deadline <= now + timedelta(minutes=15)

    # A different client IP isolates account lockout from the five-request IP rate limit.
    transport = ASGITransport(app=app, client=("192.0.2.1", 1234))
    async with AsyncClient(transport=transport, base_url="http://test") as another_client:
        correct_credentials = {"username": username, "password": password}
        response = await another_client.post("/api/auth/login", json=correct_credentials)
        assert (response.status_code, response.headers["X-Error-Code"]) == (423, "AUTH_ACCOUNT_LOCKED")
        assert (await repo.get(user_id))["locked_until"] == locked_user["locked_until"]

        await repo.lock_until(user_id, now - timedelta(seconds=1))
        response = await another_client.post("/api/auth/login", json=wrong_credentials)
        assert response.status_code == 401, response.text
        assert (await repo.get(user_id))["failed_login_count"] == 1
        response = await another_client.post("/api/auth/login", json=correct_credentials)
        assert response.status_code == 200, response.text

    user = await repo.get(user_id)
    assert (user["failed_login_count"], user["locked_until"]) == (0, None)


async def test_concurrent_password_failures_lock_once(app):
    from db.base import get_db_session
    from db.repository.user_repo import PgUserRepo

    async with get_db_session() as db:
        if db.get_bind().dialect.name != "postgresql":
            pytest.skip("Concurrent row locking is tested on PostgreSQL")

    repo = PgUserRepo()
    user_id = "concurrent_password_lockout"
    await repo.create(id=user_id, username=user_id, password_hash=None)
    policy = {"max_failures": 5, "lock_duration": timedelta(minutes=15)}
    attempts = await asyncio.gather(*(repo.record_password_attempt(
        user_id, password_matches=False, **policy,
    ) for _ in range(8)))

    deadlines = [deadline for deadline, _ in attempts if deadline is not None]
    assert len(deadlines) == 4 and len(set(deadlines)) == 1
    assert sum(newly_locked for _, newly_locked in attempts) == 1
    assert (await repo.get(user_id))["failed_login_count"] == 5
    assert await repo.record_password_attempt(user_id, password_matches=True, **policy) == (deadlines[0], False)


async def test_me_with_token(client):
    resp = await client.post("/api/auth/register", json={
        "username": "meuser1",
        "password": "password123",
    })
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    resp = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["username"] == "meuser1"


async def test_me_without_token(client):
    resp = await client.get("/api/auth/me")
    assert resp.status_code in (401, 403)


async def test_ticket(client):
    resp = await client.post("/api/auth/register", json={
        "username": "ticketuser1",
        "password": "password123",
    })
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    resp = await client.post("/api/auth/ticket", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    ticket = resp.json()["ticket"]
    assert len(ticket) > 20
    # An optional body asks for the voice socket's audience; nothing else is accepted.
    from auth.ticket import consume_ticket
    voice = await client.post("/api/auth/ticket", json={"audience": "voice"}, headers={"Authorization": f"Bearer {token}"})
    assert voice.status_code == 200 and (await consume_ticket(voice.json()["ticket"], audience="voice"))["audience"] == "voice"
    assert (await client.post("/api/auth/ticket", json={"audience": "admin_trajectories"},
                              headers={"Authorization": f"Bearer {token}"})).status_code == 422
    assert "audience" not in await consume_ticket(ticket)  # no body: the plain ticket as before


async def test_logto_logout_revokes_cookie_and_redirects_to_end_session(client, monkeypatch):
    """The browser leaves the SPA once; OpenBox and Logto end in one response."""
    from core import config as config_module

    fake_config = SimpleNamespace(
        logto_endpoint="https://auth.example.test",
        logto_issuer="https://auth.example.test/oidc",
        logto_jwks_uri="",
        logto_app_id="web-app-id",
        logto_native_app_id="native-app-id",
        logto_app_secret="",
        logto_post_logout_redirect_uri="https://app.example.test",
    )
    monkeypatch.setattr(config_module, "get_config", lambda: fake_config)

    registered = await client.post("/api/auth/register", json={
        "username": "logoutuser1",
        "password": "password123",
    })
    assert registered.status_code == 200, registered.text
    assert client.cookies.get("refresh_token")

    response = await client.get("/api/auth/logto/logout", follow_redirects=False)

    assert response.status_code == 302
    target = urlsplit(response.headers["location"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == (
        "https://auth.example.test/oidc/session/end"
    )
    assert parse_qs(target.query) == {
        "client_id": ["web-app-id"],
        "post_logout_redirect_uri": ["https://app.example.test"],
    }
    assert "refresh_token=" in response.headers["set-cookie"]
    assert "Max-Age=0" in response.headers["set-cookie"]
    assert client.cookies.get("refresh_token") is None


async def test_native_logto_first_login_is_light_and_verified_phone_is_private(client, monkeypatch):
    from auth import logto
    from db.base import get_db_session
    from db.models.user import User
    from light.mode import set_ui_mode

    claims = {"sub": "bossip-native-first-login", "username": "bossip-native-first-login",
              "phone_number": "6581234567", "phone_number_verified": True}
    monkeypatch.setattr(logto, "is_enabled", lambda: True)
    monkeypatch.setattr(logto, "verify_id_token", lambda _token: claims)
    first = await client.post("/api/auth/logto/id-token", json={"id_token": "fixture"})
    assert first.status_code == 200, first.text
    actor = first.json()["user"]
    assert first.json()["ui_mode"] == "light"
    assert "phone_number" not in actor
    async with get_db_session() as db:
        assert (await db.get(User, actor["id"])).phone_number == "+6581234567"

    await set_ui_mode(actor["id"], "pro")
    claims["phone_number"] = None
    claims["phone_number_verified"] = False
    again = await client.post("/api/auth/logto/id-token", json={"id_token": "fixture"})
    assert again.status_code == 200, again.text
    assert again.json()["user"]["id"] == actor["id"]
    assert again.json()["ui_mode"] == "pro"
    async with get_db_session() as db:
        assert (await db.get(User, actor["id"])).phone_number is None
