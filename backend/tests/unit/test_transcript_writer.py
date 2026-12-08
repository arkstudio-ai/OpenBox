"""The transcript writer keeps the rows equal to what their events fold to."""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.message import Message
from db.models.part import Part
from db.models.project import Project
from db.models.session import Session as SessionORM
from db.models.user import User
from session import transcript_writer
from session.event_append import prepare_agent_event_write
from tests.unit.event_log_parity import verify_agent_event_parity


async def _new_session() -> tuple[str, str]:
    suffix = uuid4().hex[:12]
    user_id, project_id, session_id = f"usr_tw_{suffix}", f"prj_tw_{suffix}", f"ses_tw_{suffix}"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(User(id=user_id, username=user_id, created_at=now, updated_at=now))
        db.add(Project(id=project_id, user_id=user_id, name=project_id, slug=project_id,
                       created_at=now, updated_at=now))
        db.add(SessionORM(id=session_id, user_id=user_id, project_id=project_id, title="writer",
                          agent="build", model="test-model", status="idle", token_usage={},
                          tool_exposure_state={}, created_at=now, updated_at=now))
    return user_id, session_id


def _text(session_id: str, message_id: str, part_id: str, text: str) -> dict:
    return {"type": "text", "id": part_id, "session_id": session_id, "message_id": message_id, "text": text}


async def _exchange(user_id: str, session_id: str) -> tuple[str, str, str]:
    prompt, reply, part_id = f"msg_a_{uuid4().hex[:8]}", f"msg_b_{uuid4().hex[:8]}", f"prt_{uuid4().hex[:8]}"
    async with get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id=session_id, user_id=user_id, run_fence=None)
        await transcript_writer.append(db, owner, transcript_writer.MessageCreated(
            id=prompt, role="user", agent="build",
            parts=(transcript_writer.PartCreated(_text(session_id, prompt, f"prt_{uuid4().hex[:8]}", "hi\x00")),),
        ))
        await transcript_writer.append(db, owner, transcript_writer.MessageCreated(
            id=reply, role="assistant", parent_id=prompt, agent="build",
            parts=(transcript_writer.PartCreated(_text(session_id, reply, part_id, "draft")),),
        ))
    return prompt, reply, part_id


@pytest.mark.asyncio
async def test_rows_keep_exactly_the_state_their_events_fold_to():
    user_id, session_id = await _new_session()
    prompt, reply, part_id = await _exchange(user_id, session_id)
    async with get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id=session_id, user_id=user_id, run_fence=None)
        part = await db.get(Part, part_id)
        await transcript_writer.append(db, owner, transcript_writer.PartUpdated(
            part, {**_text(session_id, reply, part_id, "final"), "canonical_tool_id": "leak"},
        ))
        message = await db.get(Message, reply)
        await transcript_writer.append(db, owner, transcript_writer.MessageUpdated(message, {"finish": "stop"}))

    async with get_db_session() as db:
        kinds = list((await db.execute(select(AgentEvent.kind).where(
            AgentEvent.session_id == session_id).order_by(AgentEvent.sequence))).scalars())
        prompt_text = (await db.execute(select(Part.data).where(Part.message_id == prompt))).scalar_one()
        final = (await db.get(Part, part_id)).data
    # The seed comes first, then each change's events in order.
    assert kinds[0] == "surface.seed" and kinds[1:] == [
        "turn.started", "message.created", "part.created", "message.created", "part.created",
        "part.updated", "message.updated", "turn.finished"]
    # The row holds the event's body: NUL stripped, replay identity kept out of the public JSON.
    assert prompt_text["text"] == "hi"
    assert final["text"] == "final" and "canonical_tool_id" not in final
    assert (await verify_agent_event_parity(session_id, user_id=user_id)).ok is True


@pytest.mark.asyncio
async def test_a_repeated_create_must_match_what_was_stored():
    user_id, session_id = await _new_session()
    _, reply, part_id = await _exchange(user_id, session_id)
    async with get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id=session_id, user_id=user_id, run_fence=None)
        stored = await db.get(Part, part_id)
        before = await db.scalar(select(AgentEvent.sequence).where(
            AgentEvent.session_id == session_id).order_by(AgentEvent.sequence.desc()).limit(1))
        await transcript_writer.append(db, owner, transcript_writer.PartCreated(
            _text(session_id, reply, part_id, "draft"), stored=stored))
        with pytest.raises(ValueError, match="idempotency conflict"):
            await transcript_writer.append(db, owner, transcript_writer.PartCreated(
                _text(session_id, reply, part_id, "other"), stored=stored))
        after = await db.scalar(select(AgentEvent.sequence).where(
            AgentEvent.session_id == session_id).order_by(AgentEvent.sequence.desc()).limit(1))
    # The matching retry appended nothing.
    assert after == before


@pytest.mark.asyncio
async def test_a_removal_deletes_the_rows_its_event_names():
    user_id, session_id = await _new_session()
    prompt, reply, _ = await _exchange(user_id, session_id)
    async with get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id=session_id, user_id=user_id, run_fence=None)
        await transcript_writer.append(db, owner, transcript_writer.MessagesRemoved((reply,)))
    async with get_db_session() as db:
        messages = list((await db.execute(select(Message.id).where(Message.session_id == session_id))).scalars())
        parts = list((await db.execute(select(Part.message_id).where(Part.session_id == session_id))).scalars())
    assert messages == [prompt] and parts == [prompt]
    assert (await verify_agent_event_parity(session_id, user_id=user_id, require_closed=False)).ok is True
