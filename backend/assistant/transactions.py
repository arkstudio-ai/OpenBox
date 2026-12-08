"""Read transactions for assistant views and tools."""
from contextlib import asynccontextmanager

from sqlalchemy import String, cast, func

from db.base import begin_snapshot, get_db_session


def json_text(db, column, key):
    """The text of ``column``'s top-level ``key``, on PostgreSQL and SQLite."""
    return (func.jsonb_extract_path_text(column, key) if db.get_bind().dialect.name == "postgresql"
            else cast(func.json_extract(column, f"$.{key}"), String))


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
