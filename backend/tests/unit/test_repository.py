"""Test Repository basic CRUD with SQLite in-memory."""
import pytest
from core.identifier import generate_id
from db.repository.user_repo import PgUserRepo


@pytest.fixture
def user_repo():
    return PgUserRepo()


async def test_create_and_get_user(user_repo):
    uid = generate_id()
    result = await user_repo.create(
        id=uid, username="testuser", password_hash="hashed", email="test@example.com"
    )
    assert result["username"] == "testuser"

    user = await user_repo.get(uid)
    assert user is not None
    assert user["username"] == "testuser"
    assert user["email"] == "test@example.com"
    assert user["role"] == "user"


async def test_get_by_username(user_repo):
    uid = generate_id()
    await user_repo.create(id=uid, username="findme", password_hash="hashed")
    user = await user_repo.get_by_username("findme")
    assert user is not None
    assert user["id"] == uid


async def test_get_nonexistent(user_repo):
    user = await user_repo.get("nonexistent_id_12345678")
    assert user is None


async def test_soft_delete(user_repo):
    uid = generate_id()
    await user_repo.create(id=uid, username="deleteme", password_hash="hashed")
    await user_repo.soft_delete(uid)
    user = await user_repo.get(uid)
    assert user is None  # Soft-deleted users should not be returned


async def test_record_password_failures(user_repo):
    from datetime import timedelta

    uid = generate_id()
    await user_repo.create(id=uid, username="locktest", password_hash="hashed")
    for count in (1, 2):
        result = await user_repo.record_password_attempt(
            uid, password_matches=False, max_failures=5, lock_duration=timedelta(minutes=15),
        )
        assert result == (None, False)
        assert (await user_repo.get(uid))["failed_login_count"] == count


@pytest.mark.asyncio
async def test_lock_until_accepts_datetime_and_iso_string(user_repo):
    from datetime import datetime, timedelta, timezone

    uid = generate_id()
    await user_repo.create(id=uid, username=f"lock_{uid[-6:]}", password_hash=None)
    until = datetime.now(timezone.utc) + timedelta(minutes=15)
    await user_repo.lock_until(uid, until)
    got = datetime.fromisoformat((await user_repo.get(uid))["locked_until"])
    assert abs((got.replace(tzinfo=got.tzinfo or timezone.utc) - until).total_seconds()) < 1
    await user_repo.lock_until(uid, until.isoformat())
    assert (await user_repo.get(uid))["locked_until"]
