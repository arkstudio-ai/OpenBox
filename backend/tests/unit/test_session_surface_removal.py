"""Regenerate and dismiss remove a Surface branch as one event in the delete transaction."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from agent.driver import reserve_run
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.message import Message
from db.models.part import Part
from db.models.project import Project
from db.models.session import Session as SessionORM
from db.models.session_surface_event import SessionSurfaceEvent
from db.models.user import User
from session.session import delete_failed_turn, delete_messages_from, get_messages
from tests.unit.event_log_parity import verify_agent_event_parity


async def _seed_surface() -> tuple[str, str, list[str]]:
    suffix = uuid4().hex[:12]
    user_id = f"usr_surface_{suffix}"
    project_id = f"prj_surface_{suffix}"
    session_id = f"ses_surface_{suffix}"
    message_ids = [f"msg_surface_{suffix}_{index}" for index in range(4)]
    now = datetime.now(timezone.utc)

    async with get_db_session() as db:
        db.add(User(
            id=user_id,
            username=user_id,
            created_at=now,
            updated_at=now,
        ))
        db.add(Project(
            id=project_id,
            user_id=user_id,
            name=project_id,
            slug=project_id,
            created_at=now,
            updated_at=now,
        ))
        db.add(SessionORM(
            id=session_id,
            user_id=user_id,
            project_id=project_id,
            title="surface-log-test",
            agent="build",
            model="test-model",
            status="idle",
            token_usage={},
            tool_exposure_state={},
            created_at=now,
            updated_at=now,
        ))
        for index, message_id in enumerate(message_ids):
            created_at = now + timedelta(microseconds=index)
            is_user = index % 2 == 0
            parent_id = None if is_user else message_ids[index - 1]
            db.add(Message(
                id=message_id,
                session_id=session_id,
                user_id=user_id,
                role="user" if is_user else "assistant",
                parent_id=parent_id,
                error=None if is_user else {"name": "ProviderError", "message": "failed"},
                model="test-model",
                created_at=created_at,
            ))
            db.add(Part(
                id=f"part_surface_{suffix}_{index}",
                message_id=message_id,
                session_id=session_id,
                user_id=user_id,
                type="text",
                data={
                    "type": "text",
                    "id": f"part_surface_{suffix}_{index}",
                    "session_id": session_id,
                    "message_id": message_id,
                    "text": f"public-{index}",
                },
                created_at=created_at,
            ))
    return user_id, session_id, message_ids


async def _removals(session_id: str) -> list[AgentEvent]:
    async with get_db_session() as db:
        return list((await db.execute(
            select(AgentEvent).where(
                AgentEvent.session_id == session_id,
                AgentEvent.kind == "surface.messages_removed",
            ).order_by(AgentEvent.sequence)
        )).scalars().all())


async def _legacy_rows(session_id: str) -> int:
    """The retired session_surface_events table receives nothing."""
    async with get_db_session() as db:
        return (await db.execute(
            select(func.count()).select_from(SessionSurfaceEvent).where(
                SessionSurfaceEvent.session_id == session_id
            )
        )).scalar_one()


@pytest.mark.asyncio
async def test_regenerate_removes_the_branch_as_one_event_of_the_replacement_run():
    user_id, session_id, message_ids = await _seed_surface()
    lease = await reserve_run(
        session_id,
        user_id,
        run_id="run-replacement-1",
    )
    survivor = await delete_messages_from(
        session_id,
        message_ids[1],
        user_id=user_id,
        replacement_run_id="run-replacement-1",
        replacement_generation=lease.generation,
    )

    assert survivor == message_ids[0]
    live = await get_messages(session_id, user_id=user_id)
    assert [message.id for message in live] == [message_ids[0]]
    removal, = await _removals(session_id)
    assert removal.payload["message_ids"] == message_ids[1:]
    assert (removal.run_id, removal.generation) == ("run-replacement-1", lease.generation)
    assert await _legacy_rows(session_id) == 0
    assert await lease.release(session_status="idle") is True


@pytest.mark.asyncio
async def test_each_dismiss_is_its_own_removal_event():
    user_id, session_id, message_ids = await _seed_surface()

    assert await delete_failed_turn(
        session_id,
        message_ids[1],
        user_id=user_id,
    ) == 2
    assert await delete_failed_turn(
        session_id,
        message_ids[3],
        user_id=user_id,
    ) == 2

    removals = await _removals(session_id)
    # The failed reply first, then the prompt nothing else answered.
    assert [event.payload["message_ids"] for event in removals] == [
        [message_ids[1], message_ids[0]], [message_ids[3], message_ids[2]]]
    assert all(event.run_id is None for event in removals)
    assert await _legacy_rows(session_id) == 0
    assert await get_messages(session_id, user_id=user_id) == []
    assert (await verify_agent_event_parity(
        session_id,
        user_id=user_id,
        require_closed=True,
    )).ok is True


@pytest.mark.asyncio
async def test_removal_event_and_live_delete_roll_back_as_one_transaction(monkeypatch):
    import session.internal_parts as internal_parts

    user_id, session_id, message_ids = await _seed_surface()

    async def fail_after_event(*_args, **_kwargs):
        raise RuntimeError("injected delete failure")

    monkeypatch.setattr(
        internal_parts,
        "delete_internal_parts_for_messages_locked",
        fail_after_event,
    )
    lease = await reserve_run(
        session_id,
        user_id,
        run_id="run-rollback",
    )
    with pytest.raises(RuntimeError, match="injected delete failure"):
        await delete_messages_from(
            session_id,
            message_ids[1],
            user_id=user_id,
            replacement_run_id="run-rollback",
            replacement_generation=lease.generation,
        )

    async with get_db_session() as db:
        live_ids = list((await db.execute(
            select(Message.id).where(
                Message.session_id == session_id
            ).order_by(Message.created_at, Message.id)
        )).scalars().all())
    assert await _removals(session_id) == []
    assert live_ids == message_ids
    assert await lease.release(session_status="idle") is True
