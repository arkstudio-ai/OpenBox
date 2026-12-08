"""Dismiss and regenerate keep a compacted Session readable (v2 review 缺陷 26, 27)."""
from __future__ import annotations

import pytest

from session.agent_event_log import load_canonical_model_surface
from session.event_range import finalize_compaction_replacement, freeze_compaction_event_range
from session.session import (
    create_assistant_message,
    create_user_message,
    delete_failed_turn,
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


async def _compact(session_id: str, user_id: str, *, tail_start_id: str) -> tuple[str, str]:
    boundary, summary, text = await _compaction_attempt(session_id, user_id)
    frozen = await freeze_compaction_event_range(
        session_id,
        user_id=user_id,
        compaction_user_id=boundary,
        requested_tail_start_id=tail_start_id,
        run_fence=None,
    )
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
    surface = await load_canonical_model_surface(session_id, user_id=user_id, repair_tail=False)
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
