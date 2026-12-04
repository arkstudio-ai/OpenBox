"""A finished clip made for a goal its task has left is still shown, once, and only into a conversation at
rest (docs/plans/VOICE_DISPATCH_PLAN_20261112.md §4.4; light-test 2026-11-09: two paid clips stayed invisible)."""
import pytest
from sqlalchemy import select, update

from assistant.commands import accept_task_command
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.message import Message
from db.models.file_asset import FileAsset
from tests.unit.test_assistant_commands import setup_task
from tests.unit.test_video_job_recovery import NOW, _fetch, _insert_job
from video import job_recovery


SETTLED = dict(state="settled", run_id="run-1", generation=1, turn_id="turn-1", step_id="step-1",
               claim_token="token-1", claim_owner="test", claimed_at=NOW(), settled_at=NOW())


async def _task_with_finished_clip():
    owner, _, _, _, kwargs = await setup_task()
    created = await accept_task_command(**kwargs)
    session_id = created["execution_session_id"]
    job_id = await _insert_job(age_seconds=600, user_id=owner, session_id=session_id, status="completed",
                               completed_at=NOW(), result_data={"completion_delivery_pending": True})
    job = await _fetch(job_id)
    async with get_db_session() as db:
        (await db.get(FileAsset, job.output_asset_id)).status = "ready"
    return owner, session_id, job_id


async def _messages(session_id):
    async with get_db_session() as db:
        return list((await db.scalars(select(Message).where(Message.session_id == session_id)
                                      .order_by(Message.created_at, Message.id))).all())


async def test_nothing_is_written_while_the_conversation_has_work_queued():
    owner, session_id, job_id = await _task_with_finished_clip()
    assert await job_recovery.deliver_superseded(await _fetch(job_id)) is False  # the opening input is queued
    assert (await _fetch(job_id)).attached_message_id is None and not await _messages(session_id)


async def test_a_conversation_at_rest_gets_the_clip_in_its_own_exchange_once():
    owner, session_id, job_id = await _task_with_finished_clip()
    async with get_db_session() as db:
        await db.execute(update(AgentInboxItem).where(AgentInboxItem.session_id == session_id)
                         .values(**SETTLED, outcome="completed"))
    assert await job_recovery.deliver_superseded(await _fetch(job_id)) is True
    rows = await _messages(session_id)
    assert [row.role for row in rows] == ["user", "assistant"]
    assert (await _fetch(job_id)).attached_message_id == rows[1].id
    assert await job_recovery.deliver_superseded(await _fetch(job_id)) is False  # never a second time
    assert len(await _messages(session_id)) == 2


async def test_rolls_back_both_messages_if_the_card_write_fails(monkeypatch):
    import pytest
    from unittest.mock import AsyncMock
    _, session_id, job_id = await _task_with_finished_clip()
    async with get_db_session() as db:
        await db.execute(update(AgentInboxItem).where(AgentInboxItem.session_id == session_id)
                         .values(**SETTLED, outcome="completed"))
    with monkeypatch.context() as patch:
        patch.setattr("video.jobs.attach_completed_locked", AsyncMock(side_effect=RuntimeError("interrupted")))
        with pytest.raises(RuntimeError, match="interrupted"):
            await job_recovery.deliver_superseded(await _fetch(job_id))
    assert not await _messages(session_id) and (await _fetch(job_id)).attached_message_id is None
    assert await job_recovery.deliver_superseded(await _fetch(job_id))
    assert len(await _messages(session_id)) == 2


async def test_repeated_sweeps_skip_a_soft_deleted_asset_without_messages():
    _, session_id, job_id = await _task_with_finished_clip()
    job = await _fetch(job_id)
    async with get_db_session() as db:
        await db.execute(update(AgentInboxItem).where(AgentInboxItem.session_id == session_id)
                         .values(**SETTLED, outcome="completed"))
        (await db.get(FileAsset, job.output_asset_id)).is_deleted = True
    for _ in range(2):
        assert not await job_recovery.deliver_superseded(job)
    assert not await _messages(session_id)


async def test_a_wake_a_card_closed_unrun_gets_a_fresh_key():
    owner, session_id, job_id = await _task_with_finished_clip()
    job = await _fetch(job_id)
    assert await job_recovery._wake_key(job) == f"vjob:{job_id}"
    async with get_db_session() as db:
        first = await db.scalar(select(AgentInboxItem).where(AgentInboxItem.session_id == session_id))
        first.client_id, first.outcome = f"vjob:{job_id}", "not_run"
        for key, value in SETTLED.items():
            setattr(first, key, value)
    assert await job_recovery._wake_key(job) == f"vjob:{job_id}:1"


@pytest.mark.parametrize("history", ["claim", "user", "open_reply", "failed_reply", "card", "conflicting_card", "conflict"])
async def test_interrupted_legacy_delivery_reuses_proven_exchange_only_after_drain(history):
    from datetime import timedelta
    from db.models.part import Part
    from db.models.video_job import VideoJob
    from light import chat
    from session import session as session_mod
    from video.jobs import DIRECT_CLAIM
    from video.reconcile_submission import reconcile_legacy_deliveries

    owner, sid, jid = await _task_with_finished_clip()
    async with get_db_session() as db:
        await db.execute(update(AgentInboxItem).where(AgentInboxItem.session_id == sid)
                         .values(**SETTLED, outcome="completed"))
    job = await _fetch(jid)
    old_user = old_assistant = None
    async def make_old_user():
        return await session_mod.create_user_message(sid, job_recovery.SUPERSEDED_PROMPT, synthetic=True,
            user_id=owner, origin="human", origin_ref={"actor_user_id": owner, "entrypoint": "superseded_delivery", "job_id": jid})

    if history in {"card", "conflicting_card"}:
        assert await job_recovery.deliver_superseded(job)
        old_user, old_assistant = await _messages(sid)
        if history == "conflicting_card":
            async with get_db_session() as db:
                file = await db.scalar(select(Part).where(Part.session_id == sid, Part.type == "file"))
                relation = file.data["relation"]
                file.data = {**file.data, "relation": {**relation, "metadata": {**relation["metadata"], "job_id": "another"}}}
    elif history != "claim":
        old_user = await make_old_user()
        if history in {"open_reply", "failed_reply"}:
            old_assistant = await session_mod.create_assistant_message(sid, old_user.id, user_id=owner)
            if history == "failed_reply":
                await chat.say(sid, old_assistant.id, owner, job_recovery.SUPERSEDED_PROMPT)
                await chat.finish(sid, old_assistant.id, owner)
        if history == "conflict":
            await make_old_user()

    async with get_db_session() as db:
        row = await db.get(VideoJob, jid)
        row.attached_message_id = DIRECT_CLAIM
        row.completed_at = NOW() - timedelta(days=30)

    before = [r.id for r in await _messages(sid)]
    assert not await job_recovery.deliver_superseded(await _fetch(jid))
    inspection = await reconcile_legacy_deliveries(owner=owner, job_id=jid)
    assert inspection["pending"] == [jid] and inspection["recovered"] == 0
    assert [r.id for r in await _messages(sid)] == before
    assert not (await reconcile_legacy_deliveries(owner="another", job_id=jid, workers_stopped=True))["inspected"]

    result = await reconcile_legacy_deliveries(owner=owner, job_id=jid, workers_stopped=True)
    if history in {"conflict", "conflicting_card"}:
        assert jid in result["conflicts"] and result["recovered"] == 0
        assert (await _fetch(jid)).attached_message_id == DIRECT_CLAIM and [r.id for r in await _messages(sid)] == before
        return
    assert result == {"inspected": 1, "recovered": 1, "pending": [], "conflicts": {}}
    pair = await _messages(sid)
    assert [m.role for m in pair] == ["user", "assistant"] and pair[1].finish == "stop"
    assert (not old_user or pair[0].id == old_user.id) and (not old_assistant or pair[1].id == old_assistant.id)
    assert (await _fetch(jid)).attached_message_id == pair[1].id
    async with get_db_session() as db:
        assert [p.message_id for p in await db.scalars(select(Part).where(Part.session_id == sid, Part.type == "file"))] == [pair[1].id]
    assert not (await reconcile_legacy_deliveries(owner=owner, job_id=jid, workers_stopped=True))["inspected"]
