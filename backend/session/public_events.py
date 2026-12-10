"""Reauthorize queued realtime payloads at egress, after any queueing delay."""
from sqlalchemy import and_, select

from db.base import get_db_session
from db.models.session import Session
from session.policy import active_membership, readable_session, session_audience


async def public_event(user_id: str, event: dict) -> dict | None:
    """Drop events for sessions the reader can no longer open.

    Assistant sessions stream like ordinary chats (PERSONAL_ASSISTANT_DESIGN_V2.md
    11.2); readable_session already limits them to their owner.

    ``session.deleted`` names a session nobody can open any more and carries
    only ids. It reaches whoever could open the session before it was deleted
    and is still an active member of its workspace, so their other tabs and
    devices drop it from the sidebar.
    """
    data = event.get("data") or {}
    session_id = data.get("sessionId") or data.get("session_id")
    if not session_id:
        return event
    if event.get("type") == "session.deleted":
        audience = and_(active_membership(user_id, Session.workspace_id), session_audience(user_id))
    else:
        audience = readable_session(user_id, Session.workspace_id)
    async with get_db_session() as db:
        session = await db.scalar(select(Session.id).where(Session.id == session_id, audience))
    return event if session is not None else None
