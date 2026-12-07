"""What a session is still doing beyond its transcript rows.

The transcript alone under-reports two things the public contract cares
about: a paid video generation that outlives the model's run (the tool ends
the run and the job finishes minutes later), and a turn that was aborted
before the model wrote anything. Both live in other tables.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select

from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.video_job import VideoJob

#: Every non-terminal state of a paid generation or render, transfer included.
VIDEO_JOB_IN_FLIGHT = frozenset({
    "submitting", "dispatching", "transcribing", "queued", "in_progress",
    "generating", "finalizing", "transfer_failed",
})


@dataclass(frozen=True)
class SessionActivity:
    busy: bool = False
    #: User messages whose turn ended without a reply: the person aborted
    #: it, or the run was stopped before it wrote a step. Only meaningful
    #: once the session is no longer active (see ``_finish_of``).
    aborted_user_message_ids: frozenset[str] = field(default_factory=frozenset)


async def has_pending_work(db, session_id: str) -> bool:
    """Include accepted inputs before their driver starts.

    Transitional: rows parked by v2 builds from 5f3000c5 own no run. Removal
    condition: docs/plans/stop-returns-queued-input.md.
    """
    jobs = select(VideoJob.id).where(VideoJob.session_id == session_id, VideoJob.status.in_(VIDEO_JOB_IN_FLIGHT))
    inputs = select(AgentInboxItem.id).where(
        AgentInboxItem.session_id == session_id, AgentInboxItem.state == "accepted",
        AgentInboxItem.outcome.is_distinct_from("paused"),
    )
    return bool(await db.scalar(select(jobs.exists() | inputs.exists())))


async def session_activity(session_id: str) -> SessionActivity:
    async with get_db_session() as db:
        busy = await has_pending_work(db, session_id)
        aborted = (await db.scalars(
            select(AgentInboxItem.message_id).where(
                AgentInboxItem.session_id == session_id,
                AgentInboxItem.message_id.is_not(None),
                AgentInboxItem.result_message_id.is_(None),
                (AgentInboxItem.outcome.in_(("aborted", "canceled"))
                 | ((AgentInboxItem.state == "claimed") & AgentInboxItem.outcome.is_(None))),
            )
        )).all()
    return SessionActivity(
        busy=busy,
        aborted_user_message_ids=frozenset(aborted),
    )
