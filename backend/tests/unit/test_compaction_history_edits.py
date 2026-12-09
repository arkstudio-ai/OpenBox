"""Dismiss and regenerate keep a compacted Session readable (v2 review 缺陷 26, 27)."""
from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agent.driver import get_driver_state, reserve_run
from api import sessions as routes
from db.base import get_db_session
from db.models.message import Message
from db.models.part import Part
from models.message import MessageInfo
from session.event_append import prepare_agent_event_write
from session.transcript_writer import _append_removal
from session.request_checkpoint import load_canonical_model_surface
from session.event_range import finalize_compaction_replacement, freeze_compaction_event_range
from session.session import (
    create_assistant_message,
    create_user_message,
    delete_failed_turn,
    delete_messages_from,
    get_messages,
    get_session,
    update_message_info,
)
from tests.unit.test_event_range_compaction_fork import (
    _closed_turn,
    _compaction_attempt,
    _seed_session,
)


async def _failed_turn(session_id: str, user_id: str) -> tuple[str, str]:
    user = await create_user_message(session_id, "this request fails", user_id=user_id)
    reply = await create_assistant_message(
        session_id, user.id, model_id="openai/test", user_id=user_id,
    )
    reply.error = {"name": "ProviderError", "message": "No response"}
    await update_message_info(reply, user_id=user_id)
    return user.id, reply.id


async def _compact(
    session_id: str, user_id: str, *, tail_start_id: str | None, exact: bool = True,
) -> tuple[str, str]:
    boundary, summary, text = await _compaction_attempt(session_id, user_id)
    frozen = await freeze_compaction_event_range(
        session_id,
        user_id=user_id,
        compaction_user_id=boundary,
        requested_tail_start_id=tail_start_id,
        run_fence=None,
    )
    if exact:
        assert frozen.tail_start_id == tail_start_id
    await finalize_compaction_replacement(
        frozen=frozen.source,
        user_id=user_id,
        compaction_user_id=boundary,
        assistant_message_id=summary,
        text_part_id=text,
        summary_text="checkpoint",
        tail_start_id=frozen.tail_start_id,
        source_token_count=100,
        summary_token_count=2,
        model_id="openai/test",
        usage=None,
        run_fence=None,
    )
    return boundary, summary


async def _model_ids(session_id: str, user_id: str) -> list[str]:
    surface = await load_canonical_model_surface(session_id, user_id=user_id)
    return [message.id for message in surface.messages]


@pytest.mark.asyncio
async def test_dismissing_the_failed_turn_that_starts_a_compaction_tail_keeps_the_session_usable():
    user_id, session_id = await _seed_session()
    await _closed_turn(session_id, user_id, prompt="old context" * 80)
    failed_user, failed_reply = await _failed_turn(session_id, user_id)
    moved_on = await _closed_turn(session_id, user_id, prompt="moved on")
    boundary, summary = await _compact(session_id, user_id, tail_start_id=failed_user)
    assert await _model_ids(session_id, user_id) == [
        boundary, summary, failed_user, failed_reply, *moved_on,
    ]

    # The error card still offers "dismiss" for the turn the tail starts with.
    # The fix only changes how stored events are read, so a Session that was
    # dismissed this way before it is read again exactly like this one.
    assert await delete_failed_turn(session_id, failed_reply, user_id=user_id) == 2
    assert await _model_ids(session_id, user_id) == [boundary, summary, *moved_on]

    after = await _closed_turn(session_id, user_id, prompt="next question")
    assert await _model_ids(session_id, user_id) == [boundary, summary, *moved_on, *after]

    second_boundary, second_summary = await _compact(session_id, user_id, tail_start_id=after[0])
    assert await _model_ids(session_id, user_id) == [second_boundary, second_summary, *after]


async def _remove_like_old_regenerate(session_id: str, user_id: str, message_ids: list[str]) -> None:
    """What regenerate stored for a summary id before it refused one."""
    async with get_db_session() as db:
        row = await prepare_agent_event_write(db, session_id=session_id, user_id=user_id, run_fence=None)
        await _append_removal(db, row, message_ids=message_ids)
        await db.execute(Part.__table__.delete().where(Part.message_id.in_(message_ids)))
        await db.execute(Message.__table__.delete().where(Message.id.in_(message_ids)))


@pytest.mark.asyncio
async def test_regenerate_refuses_a_compaction_summary_and_changes_nothing(monkeypatch):
    user_id, session_id = await _seed_session()
    await _closed_turn(session_id, user_id, prompt="old context" * 80)
    boundary, summary = await _compact(session_id, user_id, tail_start_id=None)
    later = await _closed_turn(session_id, user_id, prompt="after the summary")
    before = [message.id for message in await get_messages(session_id, user_id=user_id)]
    session = await get_session(session_id, user_id=user_id)
    monkeypatch.setattr(routes, "_require_session_owned", AsyncMock(return_value=session))
    monkeypatch.setattr(routes, "check_concurrent_agents", AsyncMock())
    run_loop = AsyncMock()
    monkeypatch.setattr(routes, "_run_loop_with_log", run_loop)

    with pytest.raises(HTTPException) as refused:
        await routes.regenerate_message(session_id, summary, None, {"user_id": user_id})

    assert refused.value.status_code == 409
    assert refused.value.detail == {
        "code": "TRANSCRIPT_CONFLICT",
        "message": "A compaction summary cannot be regenerated; regenerate a reply instead",
    }
    run_loop.assert_not_called()
    assert [message.id for message in await get_messages(session_id, user_id=user_id)] == before
    assert (await get_driver_state(session_id)).phase == "idle"
    assert await _model_ids(session_id, user_id) == [boundary, summary, *later]


@pytest.mark.asyncio
async def test_dismiss_refuses_a_compaction_summary_in_its_own_words(monkeypatch):
    user_id, session_id = await _seed_session()
    await _closed_turn(session_id, user_id, prompt="old context" * 80)
    boundary, summary = await _compact(session_id, user_id, tail_start_id=None)
    # A failed summary whose boundary has another reply: dismissing it alone
    # would keep the boundary of a compaction whose summary is gone.
    await create_assistant_message(session_id, boundary, model_id="openai/test", agent="compaction",
                                   user_id=user_id)
    await update_message_info(MessageInfo(
        id=summary, session_id=session_id, role="assistant", parent_id=boundary,
        error={"name": "ProviderError", "message": "No response"},
    ), user_id=user_id)
    before = [message.id for message in await get_messages(session_id, user_id=user_id)]
    session = await get_session(session_id, user_id=user_id)
    monkeypatch.setattr(routes, "_require_session_owned", AsyncMock(return_value=session))

    with pytest.raises(HTTPException) as refused:
        await routes.dismiss_failed_turn(session_id, summary, {"user_id": user_id})

    assert refused.value.status_code == 409
    assert refused.value.detail == {
        "code": "TRANSCRIPT_CONFLICT",
        "message": "A compaction summary cannot be dismissed; the conversation's earlier context depends on it",
    }
    assert [message.id for message in await get_messages(session_id, user_id=user_id)] == before


@pytest.mark.asyncio
async def test_a_session_whose_summary_was_regenerated_away_reads_and_compacts_again():
    user_id, session_id = await _seed_session()
    first = await _closed_turn(session_id, user_id, prompt="old context" * 80)
    kept = await _closed_turn(session_id, user_id, prompt="kept verbatim")
    boundary, summary = await _compact(session_id, user_id, tail_start_id=kept[0])
    later = await _closed_turn(session_id, user_id, prompt="after the summary")
    await _remove_like_old_regenerate(session_id, user_id, [summary, *later])

    # The summary is gone, so its replacement no longer applies: the model
    # reads the full history again, with the boundary where it was.
    assert await _model_ids(session_id, user_id) == [*first, *kept, boundary]
    after = await _closed_turn(session_id, user_id, prompt="next question")
    assert await _model_ids(session_id, user_id) == [*first, *kept, boundary, *after]

    second_boundary, second_summary = await _compact(
        session_id, user_id, tail_start_id=after[0], exact=False,
    )
    ids = await _model_ids(session_id, user_id)
    assert ids[:2] == [second_boundary, second_summary]
    assert ids[-2:] == list(after) and first[0] not in ids


@pytest.mark.asyncio
async def test_regenerate_after_compaction_binds_the_last_real_prompt():
    user_id, session_id = await _seed_session()
    first = await _closed_turn(session_id, user_id, prompt="old context" * 80)
    await _compact(session_id, user_id, tail_start_id=None)
    later = await _closed_turn(session_id, user_id, prompt="after the summary")
    lease = await reserve_run(session_id, user_id)
    try:
        survivor = await delete_messages_from(
            session_id,
            later[0],
            user_id=user_id,
            replacement_run_id=lease.run_id,
            replacement_generation=lease.generation,
        )
        assert survivor == first[0]
        assert (await get_driver_state(session_id)).trigger_message_id == first[0]
    finally:
        await lease.release(session_status="idle")
