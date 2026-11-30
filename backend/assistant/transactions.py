"""Read transactions for assistant views and tools."""
from contextlib import asynccontextmanager

from db.base import begin_snapshot, get_db_session


@asynccontextmanager
async def read_session(db=None):
    if db is not None:
        yield db
    else:
        async with get_db_session() as connection:
            yield connection


@asynccontextmanager
async def source_snapshot():
    """A new consistent read-only snapshot, as ``(db, None)``."""
    async with get_db_session() as db:
        await begin_snapshot(db)
        yield db, None
