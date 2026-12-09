"""Concurrent wrong passwords each count toward the lockout.

The counter was read, incremented in Python and written back: ten failures
arriving together stored about five, so a burst of guesses never reached
the five-failure lockout the login route applies.
"""
import asyncio

from db.repository.user_repo import PgUserRepo
from tests.unit.test_assistant_foundation import accounts, assistant_database  # noqa: F401


async def test_concurrent_failures_are_all_counted():
    owner, _peer, _workspace = await accounts()
    repo = PgUserRepo()
    results = await asyncio.gather(*(repo.increment_failed_login(owner) for _ in range(10)))
    assert sorted(results) == list(range(1, 11))
    assert (await repo.get(owner))["failed_login_count"] == 10
    await repo.reset_failed_login(owner)
    assert await repo.increment_failed_login(owner) == 1
    assert await repo.increment_failed_login("no-such-user") == 0
