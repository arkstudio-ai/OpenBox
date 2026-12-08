"""Reply events retain `id` while exposing the clients' `request_id` alias; approval cards notify."""

import pytest

from bus.events import QUESTION_REJECTED, QUESTION_REPLIED
from question import question as question_mod
from tests.unit.test_durable_questions import state  # noqa: F401


def _assert_reply_event(events, event_type: str, request_id: str) -> None:
    assert events[-1][0] == event_type
    assert events[-1][1]["id"] == request_id
    assert events[-1][1]["request_id"] == request_id


@pytest.mark.parametrize("decision", ["reply", "reject"])
async def test_durable_question_reply_publishes_both_identifiers(state, decision):
    from tests.unit.test_durable_questions import checkpoint
    request_id = await checkpoint()
    if decision == "reply":
        await question_mod.reply(request_id, [["Yes"]], user_id="u1")
        kind = QUESTION_REPLIED
    else:
        await question_mod.reject(request_id, user_id="u1")
        kind = QUESTION_REJECTED
    _assert_reply_event([event for event in state if event[0] == kind], kind, request_id)


@pytest.mark.parametrize("decision", ["once", "reject"])
async def test_an_approval_card_notifies_approval_required_until_it_is_answered(state, monkeypatch, decision):
    import asyncio
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.notification import Notification
    from question import approvals, runtime
    from tests.support import runs
    from tests.unit.test_durable_approvals import answer, authorize, call, card
    monkeypatch.setattr(approvals, "POLL_SECONDS", 0.02)
    runtime.current_run.set(await runs.start_run("s1", "u1"))
    await call("c1")
    waiting = authorize("c1")
    row = await card(waiting)

    async def notices():
        async with get_db_session() as db:
            return [(item.kind, item.resolved_at is None) for item in await db.scalars(
                select(Notification).where(Notification.source_key == f"question:{row.id}"))]

    assert await notices() == [("approval_required", True)]
    await answer(row, decision)
    await asyncio.wait_for(waiting, timeout=5)
    assert await notices() == [("approval_required", False)]
    _assert_reply_event([event for event in state if event[0] in (QUESTION_REPLIED, QUESTION_REJECTED)],
                        QUESTION_REPLIED if decision == "once" else QUESTION_REJECTED, row.id)
