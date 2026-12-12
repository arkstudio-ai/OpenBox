"""The administrator can reopen delivery of the same settled motion batch."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from api.media_templates import router
from auth.middleware import get_current_user
from db.base import get_db_session
from db.models.audit_log import AuditLog
from db.models.file_asset import FileAsset
from db.models.session import Session
from db.models.user import User
from db.models.video_job import VideoJob
from light.motion_assembly_admin import AUDIT_ACTION
from light.motion_batch import final_key
from session.session import create_session
from tests.unit.test_media_template_library import isolated_media_db  # noqa: F401
from tests.unit.test_motion_batch import _children, _confirmed_two, _settle
from tests.unit.test_motion_render import motion  # noqa: F401
from tests.unit.test_v1_routes import seed_scope
from tool import video_production as video

LIST = "/api/media-templates/admin/motion/assembly-retries"
CODE = "MOTION_ASSEMBLY_UNAVAILABLE"
pytestmark = pytest.mark.usefixtures("isolated_media_db")


@pytest.fixture
async def moderator():
    actor, _ = await seed_scope()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": actor, "role": "admin"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        yield client, actor


async def _grant_admin(actor):
    async with get_db_session() as db:
        (await db.get(User, actor)).role = "admin"


async def _fail_delivery(job_id, when):
    async with get_db_session() as db:
        parent = await db.get(VideoJob, job_id)
        parent.status, parent.completed_at, parent.updated_at = "failed", when, when
        parent.result_data = {**(parent.result_data or {}), "assembly_delivery_failure": {"code": CODE}}


async def _failed_batch(motion, monkeypatch):
    await _confirmed_two(motion, monkeypatch)
    submitted = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    job_id = submitted.metadata["job_id"]
    children = await _children(motion)
    assert len(children) == 2 and motion.provider.await_count == 2
    for child in children:
        await _settle(child, "completed")
    failed_at = datetime.now(timezone.utc)
    await _fail_delivery(job_id, failed_at)
    return job_id, failed_at, children


async def _audits(job_id):
    async with get_db_session() as db:
        return (await db.scalars(select(AuditLog).where(AuditLog.resource_id == job_id,
                                                       AuditLog.action == AUDIT_ACTION))).all()


async def test_admin_assembly_retry_authorizes_audits_and_fences_replays(motion, moderator, monkeypatch):
    client, actor = moderator
    job_id, failed_at, children = await _failed_batch(motion, monkeypatch)
    address = f"{LIST}/{job_id}/retry"
    body = {"failed_at": failed_at.isoformat(), "reason": "  Confirmed the storage incident is resolved.  "}
    assert (await client.get(LIST)).status_code == 403
    assert (await client.post(address, json=body)).status_code == 403
    await _grant_admin(actor)

    page = await client.get(LIST, params={"limit": 1})
    assert page.status_code == 200, page.text
    assert page.json() == {"items": [{"job_id": job_id, "workspace_id": motion.ctx.workspace_id,
                                    "session_id": motion.ctx.session_id, "status": "failed",
                                    "failed_at": body["failed_at"], "failure_code": CODE}],
                           "total": 1, "limit": 1, "offset": 0}
    assert (await client.get(LIST, params={"limit": 1, "offset": 1})).json() == {
        "items": [], "total": 1, "limit": 1, "offset": 1,
    }
    assert (await client.post(address, json={**body, "reason": "  "})).status_code == 422
    assert (await client.post(address, json={**body, "reason": "x" * 1001})).status_code == 422
    naive_stamp = failed_at.replace(tzinfo=None).isoformat()
    assert (await client.post(address, json={**body, "failed_at": naive_stamp})).status_code == 422
    assert (await client.post(f"{LIST}/{children[0].id}/retry", json=body)).status_code == 404
    stale_stamp = (failed_at - timedelta(seconds=1)).isoformat()
    stale = await client.post(address, json={**body, "failed_at": stale_stamp})
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "MOTION_BATCH_RETRY_STALE"
    assert await _audits(job_id) == []

    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
    async with get_db_session() as db:
        postgres = db.get_bind().dialect.name == "postgresql"
    if postgres:
        replies = await asyncio.gather(*(client.post(address, json=body) for _ in range(2)))
    else:
        replies = [await client.post(address, json=body), await client.post(address, json=body)]
    assert all(reply.status_code == 200 for reply in replies), [reply.text for reply in replies]
    assert sorted(reply.json()["reopened"] for reply in replies) == [False, True]
    assert all(reply.json()["job_id"] == job_id and reply.json()["status"] == "in_progress" for reply in replies)
    assert (await client.get(LIST)).json()["items"] == []
    async with get_db_session() as db:
        parent = await db.get(VideoJob, job_id)
        assert parent.completed_at is None and "assembly_delivery_failure" not in parent.result_data
    audits = await _audits(job_id)
    assert len(audits) == 1 and audits[0].user_id == actor and audits[0].workspace_id == motion.ctx.workspace_id
    assert audits[0].details == {
        "reason": body["reason"].strip(), "failed_at": body["failed_at"], "failure_code": CODE,
    }

    await _fail_delivery(job_id, failed_at + timedelta(seconds=10))
    stale = await client.post(address, json=body)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "MOTION_BATCH_RETRY_STALE"
    new_failure = await client.get(LIST)
    assert new_failure.json()["items"][0]["job_id"] == job_id
    assert len(await _audits(job_id)) == 1
    assert [(job.id, job.output_asset_id, job.provider_task_id) for job in await _children(motion)] == [
        (job.id, job.output_asset_id, job.provider_task_id) for job in children
    ]
    assert motion.provider.await_count == 2


@pytest.mark.parametrize("ineligible", ["missing_clip", "changed_session"])
async def test_admin_assembly_retry_rechecks_eligibility(motion, moderator, monkeypatch, ineligible):
    client, actor = moderator
    job_id, failed_at, children = await _failed_batch(motion, monkeypatch)
    await _grant_admin(actor)
    async with get_db_session() as db:
        if ineligible == "missing_clip":
            (await db.get(FileAsset, children[0].output_asset_id)).status = "failed"
        else:
            session = await db.get(Session, motion.ctx.session_id)
            session.light_production = {**session.light_production,
                                        "run": {**session.light_production["run"], "job_prefix": "different-run"}}

    items = (await client.get(LIST)).json()["items"]
    assert len(items) == (1 if ineligible == "missing_clip" else 0)
    response = await client.post(f"{LIST}/{job_id}/retry",
                                 json={"failed_at": failed_at.isoformat(), "reason": "Inspect after data repair."})
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "MOTION_BATCH_RETRY_UNAVAILABLE"
    assert await _audits(job_id) == []
    async with get_db_session() as db:
        assert (await db.get(VideoJob, job_id)).status == "failed"
    assert motion.provider.await_count == 2


async def test_admin_assembly_list_excludes_slow_retries_and_non_motion_jobs(motion, moderator, monkeypatch):
    client, actor = moderator
    job_id, when, _ = await _failed_batch(motion, monkeypatch)
    await _grant_admin(actor)
    other, workspace = await seed_scope()
    session = await create_session(model="test/chat", agent="build", title="Ordinary video",
                                   user_id=other, workspace_id=workspace)
    ordinary = uuid4().hex
    async with get_db_session() as db:
        parent = await db.get(VideoJob, job_id)
        parent.status = "in_progress"
        parent.result_data = {"soundtrack_processing": {"delivery_failures": 3,
                                                        "next_retry_at": (when + timedelta(hours=2)).isoformat()}}
        db.add(VideoJob(id=ordinary, user_id=other, session_id=session.id, kind="render", status="failed",
                        idempotency_key=final_key(ordinary), created_at=when, updated_at=when,
                        completed_at=when, result_data={"assembly_delivery_failure": {"code": CODE}}))
    listing = await client.get(LIST)
    assert listing.status_code == 200 and listing.json()["total"] == 0
    body = {"failed_at": when.isoformat(), "reason": "Attempt without a terminal failure."}
    response = await client.post(f"{LIST}/{job_id}/retry", json=body)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "MOTION_BATCH_RETRY_STALE"
    assert (await client.post(f"{LIST}/{ordinary}/retry", json=body)).status_code == 404
    assert await _audits(job_id) == []
