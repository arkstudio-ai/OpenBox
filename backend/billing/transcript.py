"""Project settled usage onto the messages in an authorized conversation page."""
from collections.abc import Sequence
from typing import Any

from sqlalchemy import JSON, func, or_, select, type_coerce

from billing.credit_cap import MEDIA_KINDS, SETTLE_KEY_PREFIX
from db.base import get_db_session
from db.models.billing import UsageEvent
from db.models.video_job import VideoJob
from session.policy import usage_audience
from session.session import Session


async def add_message_credit_usage(session: Session, page: Sequence[dict[str, Any]], actor_user_id: str) -> None:
    messages = {message["id"]: message for message in page if message["role"] == "assistant"}
    if not messages:
        return
    keys: dict[str, str] = {}
    has_media = False
    for mid, message in messages.items():
        for part in message["parts"]:
            if part["type"] == "tool":
                # The part id is durable even when the tool was exposed under an alias.
                keys[f"image:{part['id']}"] = mid
                has_media = True
            elif part["type"] == "file" and (part.get("mime_type") or "").startswith("video/"):
                has_media = True

    async with get_db_session() as db:
        if has_media:
            # Historical receipts have the submission context when recording was
            # enabled, or the first delivery's message. Redelivery never moves it.
            request = type_coerce(VideoJob.request_data, JSON)
            owner = func.coalesce(request["submit_message_id"].as_string(),
                                  request["_trajectory_context"]["message_id"].as_string(),
                                  VideoJob.attached_message_id)
            jobs = await db.execute(select(VideoJob.id, VideoJob.kind, owner).where(
                VideoJob.session_id == session.id, VideoJob.user_id == session.user_id, owner.in_(messages)))
            for job_id, kind, mid in jobs:
                prefix = "transcribe:" if kind == "stt" else SETTLE_KEY_PREFIX.get(kind)
                if prefix:
                    keys[prefix + job_id] = mid
        predicate = UsageEvent.message_id.in_(messages)
        if keys:
            predicate = or_(predicate, UsageEvent.idempotency_key.in_(keys))
        rows = await db.execute(select(UsageEvent.message_id, UsageEvent.idempotency_key, UsageEvent.kind,
                                       UsageEvent.status, UsageEvent.credits).where(
            UsageEvent.workspace_id == session.workspace_id, UsageEvent.session_id == session.id,
            UsageEvent.user_id == session.user_id, usage_audience(actor_user_id, UsageEvent),
            UsageEvent.kind.in_(("chat", *MEDIA_KINDS)), UsageEvent.status != "pending", predicate).order_by(UsageEvent.id))
        for mid, key, kind, status, credits in rows:
            message = messages.get(mid or keys.get(key))
            if message is not None:
                message.setdefault("credit_usage", []).append({
                    "category": "chat" if kind == "chat" else "media",
                    "status": status, "credits": str(credits) if credits is not None else None,
                })
