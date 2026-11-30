"""Owned file outputs eligible for delivery in the current session."""
from sqlalchemy import select

from db.base import get_db_session
from db.models.file_asset import FileAsset

_MAX_DELIVERABLE_ASSETS = 32


async def deliverable_asset_ids(user_id: str, session_id: str) -> tuple[str, ...]:
    """Return bounded agent outputs with an exact user/session ownership link."""

    async with get_db_session() as db:
        rows = await db.execute(
            select(FileAsset.id)
            .where(
                FileAsset.user_id == user_id,
                FileAsset.session_id == session_id,
                FileAsset.source == "agent",
                FileAsset.status == "ready",
                FileAsset.transient.is_(False),
                FileAsset.is_deleted.is_(False),
            )
            .order_by(FileAsset.created_at.desc(), FileAsset.id)
            .limit(_MAX_DELIVERABLE_ASSETS)
        )
        # IDs, not database row order, are the stable planner input.
        return tuple(sorted(str(asset_id) for (asset_id,) in rows))
