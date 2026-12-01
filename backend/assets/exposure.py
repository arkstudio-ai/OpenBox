"""Owned file outputs eligible for delivery in the current session."""
from sqlalchemy import JSON, select, type_coerce

from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.message import Message
from db.models.part import Part

_MAX_DELIVERABLE_ASSETS = 32


async def deliverable_asset_ids(user_id: str, session_id: str) -> tuple[str, ...]:
    """Return bounded agent outputs with an exact user/session ownership link."""

    # A final video card delivered this output for the whole session. A later
    # request to share it is routed by intent, independently of pending files.
    data = type_coerce(Part.data, JSON)
    asset_id = data["asset_id"].as_string()
    delivered = (
        select(asset_id)
        .join_from(Part, Message, Part.message_id == Message.id)
        .where(
            Message.role == "assistant",
            Message.session_id == session_id, Message.user_id == user_id,
            Part.session_id == session_id, Part.user_id == user_id, Part.type == "file",
            data["relation"]["kind"].as_string() == "video_final",
            data["relation"]["role"].as_string() == "final",
            asset_id.is_not(None),
        )
    )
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
                FileAsset.id.not_in(delivered),
            )
            .order_by(FileAsset.created_at.desc(), FileAsset.id)
            .limit(_MAX_DELIVERABLE_ASSETS)
        )
        # IDs, not database row order, are the stable planner input.
        return tuple(sorted(str(asset_id) for (asset_id,) in rows))
