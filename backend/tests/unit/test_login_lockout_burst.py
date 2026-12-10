"""A burst of sign-ins cannot outrun the five-failure lockout.

The login route reads the account and checks the password before it records
the attempt. Every request in a burst can therefore read the account while
it is still unlocked; the fifth recorded failure must still turn away the
requests in flight behind it, the right password included.
"""
import asyncio

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from auth import routes
from auth.password import hash_password
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.repository.user_repo import PgUserRepo
from tests.unit.test_assistant_foundation import assistant_database  # noqa: F401


async def test_requests_in_flight_cannot_outrun_the_lockout(monkeypatch):
    user = await PgUserRepo().create(id="burst-user", username="burstuser",
                                     password_hash=hash_password("Right-pw-123"))
    monkeypatch.setattr(routes, "_cache", None)
    real_lookup = routes._user_repo.get_by_username
    readers: list[dict] = []
    first_read, all_read, wrong_done = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def lookup(username):
        # Every request reads the account before any attempt is recorded. The
        # first reader, the right password, also waits for the wrong ones.
        found = await real_lookup(username)
        readers.append(found)
        first = len(readers) == 1
        first_read.set()
        if len(readers) == 11:
            all_read.set()
        await all_read.wait()
        if first:
            await wrong_done.wait()
        return found

    monkeypatch.setattr(routes._user_repo, "get_by_username", lookup)
    app = FastAPI()
    app.include_router(routes.router)
    transport = ASGITransport(app=app, raise_app_exceptions=False)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        async def attempt(address: str, password: str):
            response = await client.post("/api/auth/login", json={"username": "burstuser", "password": password},
                                         headers={"X-Forwarded-For": address})
            return response.status_code, response.headers.get("X-Error-Code")

        right = asyncio.create_task(attempt("8.8.8.8", "Right-pw-123"))
        await first_read.wait()
        wrong = await asyncio.gather(*(attempt(f"8.8.4.{i}", "wrong-pw") for i in range(10)))
        wrong_done.set()
        right_result = await right

    assert all(reader["locked_until"] is None for reader in readers)
    assert sorted(wrong) == [(401, "AUTH_INVALID_CREDENTIALS")] * 4 + [(423, "AUTH_ACCOUNT_LOCKED")] * 6
    assert right_result == (423, "AUTH_ACCOUNT_LOCKED")
    row = await PgUserRepo().get(user["id"])
    assert row["failed_login_count"] == 5 and row["locked_until"] is not None
    async with get_db_session() as db:
        lockouts = await db.scalar(select(func.count()).select_from(AuditLog).where(
            AuditLog.user_id == user["id"], AuditLog.action == "auth.lockout"))
    assert lockouts == 1
