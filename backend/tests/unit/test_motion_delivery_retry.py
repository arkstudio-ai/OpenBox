"""Merchant and chat retries continue an approved batch without a new paid take."""
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy import select

from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.file_asset import FileAsset
from db.models.session import Session
from db.models.video_job import VideoJob
from light import motion_assembly, motion_batch, motion_admissions, production
from light.mode import LightError
from session.session import create_session
from tests.unit.test_motion_batch import _children, _confirmed_two, _settle, motion  # noqa: F401
from tool import video_production as video


@pytest.fixture
async def failed_delivery(motion, monkeypatch):
    await _confirmed_two(motion, monkeypatch, soundtrack=True)
    submitted = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = submitted.metadata["job_id"]
    children = await _children(motion)
    for child in children:
        await _settle(child, "completed")
    async with get_db_session() as db:
        session = await db.get(Session, motion.ctx.session_id)
        form = {**production.forms.initial_form("video", "", ""), **session.light_production}
        form["run"] = {**form["run"], "id": "initial-run", "client_id": uuid4().hex}
        session.light_production = form
        parent = await db.get(VideoJob, parent_id)
        parent.status, parent.completed_at = "failed", datetime.now(timezone.utc)
        parent.error = "offline assembly failure"
        parent.result_data = {
            **parent.result_data,
            "assembly_delivery_failure": {"code": "MOTION_ASSEMBLY_UNAVAILABLE"},
            "soundtrack_processing": {"asset_ids": [item.output_asset_id for item in children], "delivery_failures": 3},
            "completion_delivery_pending": True,
        }
    return parent_id, form, children


async def test_app_retry_preserves_paid_batch_and_does_not_start_an_agent_turn(motion, failed_delivery, monkeypatch):
    parent_id, form, children = failed_delivery
    wake = Mock()
    monkeypatch.setattr(production, "schedule_inbox_wake", wake)
    monkeypatch.setattr(motion.objects, "_presign", lambda _method, key, *_args, **_kwargs:
                        motion.objects.presign_get(key), raising=False)
    monkeypatch.setenv(motion_admissions.ENV, "1")
    request = production.forms.FormAction(action="render", revision=form["revision"], request_id=uuid4().hex)

    async def submit(body):
        return await production.action(motion.ctx.user_id, motion.ctx.workspace_id, motion.ctx.session_id, body, "zh-CN")

    async def show():
        return await production.get(motion.ctx.user_id, motion.ctx.workspace_id, motion.ctx.session_id)

    failed = await show()
    assert failed["status"] == "failed" and failed["assembly_retry_available"] is True
    with pytest.raises(LightError) as stale:
        await submit(request.model_copy(update={"revision": form["revision"] - 1}))
    assert stale.value.code == "LIGHT_PRODUCTION_CHANGED"
    view = await submit(request)
    assert view["status"] == "working" and view["phase"] == "compose" and view["revision"] == form["revision"]
    assert view["assembly_retry_available"] is False
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        scheduled = parent.result_data["soundtrack_processing"]["next_retry_at"]

    assert (await submit(request))["status"] == "working"
    wake.assert_not_called()
    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id)
        parent = await db.get(VideoJob, parent_id)
        assert row.light_production == form
        assert parent.status == "in_progress" and "assembly_delivery_failure" not in parent.result_data
        assert parent.result_data["soundtrack_processing"]["next_retry_at"] == scheduled
        assert await db.scalar(select(AgentInboxItem.id).where(AgentInboxItem.session_id == row.id)) is None
        jobs = set(await db.scalars(select(VideoJob.id).where(VideoJob.session_id == row.id)))
        assert jobs == {parent_id, *(child.id for child in children)}
        result = FileAsset(id="asset_final_motion_fixture", user_id=row.user_id, workspace_id=row.workspace_id,
                           session_id=row.id, name="final.mp4", oss_key="test/final.mp4", mime="video/mp4",
                           size=100, source="agent", status="ready", created_at=datetime.now(timezone.utc))
        db.add(result)
    assemble = AsyncMock(return_value=result)
    monkeypatch.setattr(motion_assembly, "assemble", assemble)
    await motion_batch.await_result(motion.ctx, parent, background=True)
    assemble.assert_awaited_once()
    assert assemble.await_args.args[1] == [child.output_asset_id for child in children]
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert parent.status == "completed" and parent.output_asset_id == result.id
    finished = await show()
    assert finished["status"] == "completed" and finished["output"]["id"] == result.id
    assert finished["assembly_retry_available"] is False
    assert motion.provider.await_count == 2


async def test_only_explicit_assembly_retry_reschedules_the_existing_receipt(motion, failed_delivery):
    parent_id, form, children = failed_delivery
    for action in ("status", "await_ready", "submit_motion"):
        reading = video.VideoGenerateArgs(action=action, job_id=parent_id if action != "submit_motion" else None)
        result = await video.execute_generate(reading, motion.ctx)
        assert result.metadata["status"] == "failed"
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert parent.result_data["assembly_delivery_failure"]["code"] == "MOTION_ASSEMBLY_UNAVAILABLE"
        assert parent.result_data["soundtrack_processing"]["delivery_failures"] == 3

    retry = video.VideoGenerateArgs(action="retry_assembly", job_id=parent_id)
    misleading = retry.model_copy(update={"prompt": "Generate another take."})
    assert (await video.execute_generate(misleading, motion.ctx)).metadata["failure_code"] == "motion_batch_retry_inputs"
    started = await video.execute_generate(retry, motion.ctx)
    assert started.metadata["job_id"] == parent_id and started.metadata["assembly_retry_scheduled"] is True
    repeated = await video.execute_generate(retry, motion.ctx)
    assert repeated.metadata["job_id"] == parent_id and repeated.metadata["assembly_retry_scheduled"] is False
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert parent.result_data["soundtrack_processing"]["asset_ids"] == [item.output_asset_id for item in children]
        assert (await db.get(Session, motion.ctx.session_id)).light_production == form
    assert motion.provider.await_count == 2


@pytest.mark.parametrize("invalid", ["workspace", "owner", "session", "child", "revision", "incomplete", "approval"])
async def test_assembly_retry_refuses_other_or_no_longer_approved_work(motion, failed_delivery, invalid):
    parent_id, _form, children = failed_delivery
    ctx, job_id = motion.ctx, parent_id
    if invalid == "workspace":
        ctx = replace(ctx, workspace_id="different-workspace")
    elif invalid == "owner":
        ctx = replace(ctx, user_id="different-owner")
    elif invalid == "session":
        other = await create_session(user_id=ctx.user_id, workspace_id=ctx.workspace_id, title="Another conversation")
        ctx = replace(ctx, session_id=other.id)
    elif invalid == "child":
        job_id = children[0].id
    else:
        async with get_db_session() as db:
            if invalid == "revision":
                row = await db.get(Session, ctx.session_id)
                row.light_production = {**row.light_production, "revision": row.light_production["revision"] + 1}
            else:
                child = await db.get(VideoJob, children[0].id)
                if invalid == "approval":
                    child.request_data = {**child.request_data, "motion_approval_hash": "another-approval"}
                else:
                    child.status = "in_progress"

    refused = await video.execute_generate(video.VideoGenerateArgs(action="retry_assembly", job_id=job_id), ctx)
    assert refused.metadata["error"]
    assert refused.metadata["failure_code"] in {"MOTION_BATCH_RETRY_UNAVAILABLE", "LIGHT_PRODUCTION_NOT_FOUND"}
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert parent.status == "failed" and parent.result_data["assembly_delivery_failure"]
    assert motion.provider.await_count == 2
