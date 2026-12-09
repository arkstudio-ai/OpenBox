"""Session counts behind the per-user quotas (``auth.quota``)."""
from sqlalchemy import select, func

from db.base import get_db_session
from db.models.session import Session


class PgSessionRepo:
    async def count_by_user(self, user_id: str) -> int:
        async with get_db_session() as session:
            result = await session.execute(
                select(func.count()).select_from(Session).where(
                    Session.user_id == user_id,
                    Session.is_deleted == False,
                    # Cron run transcripts have their own retention and would
                    # otherwise eat the quota (a daily job = 365 sessions/yr).
                    Session.kind.not_in(("cron", "assistant")),
                )
            )
            return result.scalar_one()

    async def count_busy(self, user_id: str, *, db=None) -> int:
        query = select(func.count()).select_from(Session).where(
            Session.user_id == user_id, Session.status.in_(("busy", "compacting")), Session.is_deleted.is_(False),
        )
        if db is not None:
            return await db.scalar(query)
        async with get_db_session() as session:
            return await session.scalar(query)
