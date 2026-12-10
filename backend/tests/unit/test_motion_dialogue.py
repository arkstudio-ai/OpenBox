"""Only a delivered motion artifact can start its one automatic dialogue check."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from core import config
from core.ui_language import set_ui_language
from db.base import get_db_session
from db.models.billing import UsageEvent
from db.models.file_asset import FileAsset
from db.models.part import Part
from db.models.video_job import VideoJob
from light import chat
from session.session import create_assistant_message, create_session, create_user_message
from tests.unit.test_v1_routes import seed_scope
from tool import video_production as video
from tool.tool import ToolContext
from video import motion_dialogue


@pytest.fixture
async def dialogue_db(monkeypatch, tmp_path):
    from db import base

    # Give concurrent claimers separate SQLite connections like a desktop DB.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dialogue.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(base.Base.metadata.create_all)
    monkeypatch.setattr(base, "_session_factory", async_sessionmaker(engine, expire_on_commit=False))
    try:
        yield
    finally:
        await engine.dispose()


@pytest.fixture
async def delivered(monkeypatch, dialogue_db):
    user, workspace = await seed_scope()
    await set_ui_language(user, "en-US")
    config_stub = config.OpenBoxConfig()
    monkeypatch.setattr(config, "get_config", lambda: config_stub)
    target = video.VideoTranscriptionTarget("dashscope", "fun-asr", "offline", "https://asr.invalid", 30, 1, .8)
    monkeypatch.setattr(video, "_configured_transcription_target", lambda: target)
    monkeypatch.setattr("core.oss.get_oss", lambda: SimpleNamespace(
        presign_get=lambda key, **_: f"https://oss.invalid/{key}",
    ))
    asr = AsyncMock(return_value={"text": "第一句！第二句。"})
    monkeypatch.setattr(video, "_provider_transcribe", asr)
    session = await create_session(user_id=user, workspace_id=workspace, title="售卖视频", light_entry="video")
    user_message = await create_user_message(session.id, "生成", user_id=user)
    assistant = await create_assistant_message(session.id, user_message.id, agent="build", user_id=user)
    ctx = ToolContext(session_id=session.id, user_id=user, workspace_id=workspace, message_id=assistant.id)
    now = datetime.now(timezone.utc)
    asset_id, job_id = "motion-" + uuid4().hex, "video-" + uuid4().hex
    async with get_db_session() as db:
        db.add(FileAsset(id=asset_id, user_id=user, workspace_id=workspace, session_id=session.id,
                         name="motion.mp4", oss_key="outputs/approved.mp4", mime="video/mp4", size=123,
                         status="ready", created_at=now))
        await db.flush()
        db.add(VideoJob(id=job_id, user_id=user, session_id=session.id, kind="segment", status="completed",
                        model="Metaso-MiniMax-H3", idempotency_key=f"light:{session.id}:1:shot1",
                        output_asset_id=asset_id, prompt="Hero. <d>[Chinese] 第一句。</d> <d>[Chinese] 第二句。</d>",
                        request_data={"motion_approval_hash": "confirmed", "motion_dialogue_check": True,
                                      "spoken_line": "第一句。 第二句。",
                                      "output_language": "Chinese"}, result_data={},
                        created_at=now, updated_at=now, completed_at=now))
    return SimpleNamespace(ctx=ctx, asr=asr, job_id=job_id, asset_id=asset_id)


async def _attach(case, *, finish=True):
    async with get_db_session() as db:
        job = await db.get(VideoJob, case.job_id)
    assert await video._attach_completed(job, case.ctx)
    if finish:
        await chat.finish(case.ctx.session_id, case.ctx.message_id, case.ctx.user_id)


async def _result(case):
    async with get_db_session() as db:
        row = await db.get(VideoJob, case.job_id)
        return (row.result_data or {}).get(motion_dialogue.KEY)


async def _parts(case):
    async with get_db_session() as db:
        return (await db.scalars(select(Part).where(Part.message_id == case.ctx.message_id))).all()


async def test_deliveries_before_dialogue_check_was_enabled_are_not_backfilled(delivered):
    async with get_db_session() as db:
        row = await db.get(VideoJob, delivered.job_id)
        row.request_data = {key: value for key, value in row.request_data.items() if key != "motion_dialogue_check"}
    await _attach(delivered)
    assert await motion_dialogue.sweep() == 0
    delivered.asr.assert_not_awaited()


async def test_requires_delivered_final_part_and_checks_multiline_dialogue_once(delivered):
    async with get_db_session() as db:
        row = await db.get(VideoJob, delivered.job_id)
        row.attached_message_id = delivered.ctx.message_id  # reservation, no actual attachment
    assert await motion_dialogue.sweep() == 0
    delivered.asr.assert_not_awaited()
    async with get_db_session() as db:
        (await db.get(VideoJob, delivered.job_id)).attached_message_id = None

    await _attach(delivered)
    await asyncio.gather(motion_dialogue.sweep(), motion_dialogue.sweep())
    delivered.asr.assert_awaited_once()
    assert delivered.asr.await_args.args[1:] == ("https://oss.invalid/outputs/approved.mp4", "zh")
    report = await _result(delivered)
    assert report["state"] == "matched" and report["expected_lines"] == report["matched_lines"] == 2
    assert report["asr_model"] == "fun-asr" and report["asset_id"] == delivered.asset_id
    assert report.get("transcript") is None and await motion_dialogue.sweep() == 0
    assert [part.type for part in await _parts(delivered)] == ["file"]
    async with get_db_session() as db:
        assert not (await db.scalars(select(UsageEvent).where(UsageEvent.session_id == delivered.ctx.session_id))).all()


async def test_mismatch_posts_one_localized_note_after_assistant_message_finishes(delivered):
    delivered.asr.return_value = {"text": "第一句！别的台词。"}
    await _attach(delivered, finish=False)
    assert await motion_dialogue.sweep() == 1
    report = await _result(delivered)
    assert report["state"] == "mismatch" and report["matched_lines"] == 1
    assert [part.type for part in await _parts(delivered)] == ["file"]
    await chat.finish(delivered.ctx.session_id, delivered.ctx.message_id, delivered.ctx.user_id)
    assert await motion_dialogue.sweep() == 1
    assert await motion_dialogue.sweep() == 0
    [note] = [part for part in await _parts(delivered) if part.type == "text"]
    assert "dialogue in this video may differ" in note.data["text"]
    assert "start a new video with the same template" in note.data["text"]
    assert "confirm it again" in note.data["text"]
    assert (await _result(delivered))["notice_sent"] is True
    delivered.asr.assert_awaited_once()

    # The part can commit just before its notice acknowledgement is interrupted.
    async with get_db_session() as db:
        row = await db.get(VideoJob, delivered.job_id)
        row.result_data = {**row.result_data, motion_dialogue.KEY: {**row.result_data[motion_dialogue.KEY], "notice_sent": False}}
    await set_ui_language(delivered.ctx.user_id, "zh-CN")
    assert await motion_dialogue.sweep() == 1
    assert [part.id for part in await _parts(delivered) if part.type == "text"] == [note.id]
    assert (await _result(delivered))["notice_sent"] is True
    delivered.asr.assert_awaited_once()


@pytest.mark.parametrize("interrupted", [True, False])
async def test_unavailable_check_never_retries_asr_or_replaces_the_clip(delivered, interrupted):
    await _attach(delivered)
    if interrupted:
        async with get_db_session() as db:
            row = await db.get(VideoJob, delivered.job_id)
            row.result_data = {motion_dialogue.KEY: {
                "state": "checking", "claim": "lost-worker", "asset_id": delivered.asset_id,
                "started_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat(),
            }}
    else:
        delivered.asr.side_effect = RuntimeError("PRIVATE provider response")
    assert await motion_dialogue.sweep() == 1
    report = await _result(delivered)
    assert report["state"] == "unavailable" and "PRIVATE" not in str(report)
    [note] = [part for part in await _parts(delivered) if part.type == "text"]
    assert "did not finish" in note.data["text"] and "PRIVATE" not in note.data["text"]
    assert await motion_dialogue.sweep() == 0
    assert delivered.asr.await_count == (0 if interrupted else 1)
    async with get_db_session() as db:
        row = await db.get(VideoJob, delivered.job_id)
        assert row.status == "completed" and row.output_asset_id == delivered.asset_id


async def test_ordinary_delivered_video_does_not_enter_dialogue_queue(delivered):
    async with get_db_session() as db:
        row = await db.get(VideoJob, delivered.job_id)
        row.request_data = {}
    await _attach(delivered)
    assert await motion_dialogue.sweep() == 0
    delivered.asr.assert_not_awaited()


@pytest.mark.parametrize("heard,state", [("", "matched"), ("加一句原稿没有的台词。", "mismatch")])
async def test_silent_take_checked_for_unexpected_speech(delivered, heard, state):
    async with get_db_session() as db:
        row = await db.get(VideoJob, delivered.job_id)
        row.prompt = "The character gestures silently."
        row.request_data = {"motion_approval_hash": "confirmed", "motion_dialogue_check": True}
    delivered.asr.return_value = {"text": heard}
    await _attach(delivered)
    assert await motion_dialogue.sweep() == 1
    assert (await _result(delivered))["state"] == state
    delivered.asr.assert_awaited_once()
