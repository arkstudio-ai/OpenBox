"""Production-shaped /v1 configuration through ASGI, scheduling, and the provider wire."""
import asyncio
from collections import deque
from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
from openai import AsyncOpenAI
import pytest
from sqlalchemy import select

from api.v1.ids import internal_id
from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT, load_config
from cron.service import CronService
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.billing import PaymentOrder, UsageEvent
from db.models.cron import CronJob, CronRun
from db.models.file_asset import FileAsset
from db.models.session import Session
from db.models.subagent import SubagentDescriptor
from db.models.video_job import VideoJob
from db.models.workspace import Workspace
from tests.unit.test_delivery_watermark import Oss
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_reasoning_contract import client, run_accepted  # noqa: F401
from tests.unit.test_run_fencing_api import loop_harness  # noqa: F401
from tests.unit.test_v1_routes import client as partner_client, key_identity
from tests.unit.test_video_compose import FakeIms, _timeline
from tool.builtin import cron_tool
from tool.builtin import task
from video.tools import compose as video_compose
from tool.framework.tool import ToolContext

PARTNER_MODEL = "openai/qwen3.8-max"
PARTNER_WIRE = ("qwen3.8-max", "xhigh")
PRODUCT_WIRE = (PRODUCT_CHAT_MODEL.split("/", 1)[-1], PRODUCT_CHAT_VARIANT)


@pytest.fixture
def production_route(loop_harness, monkeypatch):
    monkeypatch.setenv("OPENBOX_CONFIG_CONTENT", json.dumps({
        "model": PARTNER_MODEL,
        "models": [{"id": PARTNER_MODEL}, {"id": PRODUCT_CHAT_MODEL}],
        "model_tiers": {"product_chat": False},
        "provider": {"openai": {"api_key": "test-key", "base_url": "https://fixture.invalid/v1"}},
        "permission": {"*": "allow"},
    }))
    monkeypatch.setenv("OPENBOX_MODEL", PARTNER_MODEL)
    monkeypatch.setenv("OPENBOX_PRODUCT_CHAT_TIERS", "false")
    monkeypatch.setenv("BILLING_MODE", "shadow")
    config = load_config()
    config.tool_exposure.mode = "legacy_eager"
    monkeypatch.setattr("core.config.get_config", lambda: config)
    loop_harness.tools.update(task=task.task_tool, cron=cron_tool.cron_tool)
    assert config.model == PRODUCT_CHAT_MODEL
    assert config.partner_chat is not None and config.partner_chat.model == PARTNER_MODEL
    return config


@pytest.fixture
async def scripted_wire(monkeypatch):
    import litellm

    captured = []
    scripts = deque()

    def response(request):
        payload = json.loads(request.content)
        captured.append(payload)
        delta, finish = scripts.popleft()
        chunk = {"id": "fixture", "created": 1, "model": payload["model"], "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    original = litellm.acompletion
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as transport:
        async with AsyncOpenAI(api_key="test-key", base_url="https://fixture.invalid/v1",
                               http_client=transport, max_retries=0) as sdk:
            async def completion(**kwargs):
                return await original(**{**kwargs, "client": sdk})

            monkeypatch.setattr(litellm, "acompletion", completion)
            yield scripts, captured
    assert not scripts


def provider_tool(name, arguments):
    return ({"tool_calls": [{"index": 0, "id": f"call_{name}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)}}]}, "tool_calls")


def provider_reply(text):
    return {"role": "assistant", "content": text}, "stop"


def wire_routes(requests):
    return [(request["model"], request.get("reasoning_effort")) for request in requests]


async def create_v1_session(http):
    result = await http.post("/sessions", json={"title": "Partner delegation"})
    assert result.status_code == 201, result.text
    return result.json()["id"]


async def send_v1_message(http, public_id, message):
    result = await http.post(f"/sessions/{public_id}/messages", json={"text": message, "client_message_id": "fixture"})
    assert result.status_code == 202, result.text
    session_id = internal_id(public_id, "session")
    async with get_db_session() as db:
        receipt_id = await db.scalar(select(AgentInboxItem.id).where(AgentInboxItem.session_id == session_id))
    await run_accepted(session_id, receipt_id)
    return session_id


@pytest.fixture
async def partner_child(client, production_route, scripted_wire):
    scripts, requests = scripted_wire
    # Do not send either model or reasoning in the Task arguments. The old
    # partner route selected qwen3.8-max with its default xhigh effort.
    scripts.extend((provider_tool("task", {"description": "A child", "prompt": "Child work"}),
                    provider_reply("Child finished."), provider_reply("Parent finished.")))
    async with partner_client(key_identity("u1", "w1")) as http:
        public_id = await create_v1_session(http)
        parent_id = await send_v1_message(http, public_id, "Delegate one item.")
    async with get_db_session() as db:
        descriptor = await db.scalar(select(SubagentDescriptor).where(SubagentDescriptor.parent_session_id == parent_id))
    assert descriptor is not None
    return descriptor, requests


async def test_v1_task_inherits_default_provider_route(partner_child):
    descriptor, requests = partner_child
    # Verify the middle provider request belongs to the persisted child, and
    # that no explicit Task reasoning override was supplied.
    assert descriptor.authority_snapshot["composition"]["reasoning"] is None
    assert len(requests) == 3
    assert any(message["role"] == "user" and message["content"] == "Child work" for message in requests[1]["messages"])
    assert wire_routes(requests) == [PARTNER_WIRE, PARTNER_WIRE, PARTNER_WIRE]


async def test_v1_task_child_composes_without_watermark_or_transcode(partner_child, monkeypatch):
    descriptor, _ = partner_child
    oss = Oss()
    oss.host = "fixture.oss-cn-hangzhou.aliyuncs.com"
    ims = FakeIms()
    monkeypatch.setattr("core.oss.get_oss", lambda: oss)
    monkeypatch.setattr(video_compose.ims_client, "submit_media_producing_job", ims.submit)
    monkeypatch.setattr(video_compose.ims_client, "get_media_producing_job", ims.get)
    monkeypatch.setattr("video.compose_recovery.watch", lambda _: None)
    monkeypatch.setattr("video.tools.production._attach_completed", AsyncMock(return_value=False))
    monkeypatch.setattr("video.tools.production._try_materialize", AsyncMock(return_value=None))
    publish = AsyncMock(side_effect=AssertionError("Partner composition must publish original bytes"))
    monkeypatch.setattr("assets.watermark.publish_video", publish)

    source = FileAsset(id=uuid4().hex, user_id="u1", workspace_id="w1", session_id=descriptor.child_session_id,
                       name="source.mp4", oss_key="media/source.mp4", mime="video/mp4", size=4, source="user",
                       status="ready", created_at=datetime.now(timezone.utc))
    async with get_db_session() as db:
        assert await db.scalar(select(PaymentOrder.id).where(PaymentOrder.workspace_id == "w1")) is None
        db.add(source)
    context = ToolContext(user_id="u1", workspace_id="w1", session_id=descriptor.child_session_id)
    submit = await video_compose.execute_compose(video_compose.VideoComposeArgs(
        action="submit", idempotency_key=uuid4().hex, timeline=_timeline(source.id)), context)
    assert submit.metadata.get("job_id"), submit.output
    async with get_db_session() as db:
        job = await db.get(VideoJob, submit.metadata["job_id"])
        reserved = await db.get(FileAsset, job.output_asset_id)
        assert reserved.watermark is None
        assert json.loads(ims.submits[0]["output_media_config"])["MediaURL"].endswith(reserved.oss_key)
    await oss.upload(reserved.oss_key, "video/mp4", b"original composed bytes")
    ims.finish(job.provider_task_id)
    result = await video_compose.execute_compose(video_compose.VideoComposeArgs(action="wait", job_id=job.id), context)
    assert result.metadata["status"] == "completed"
    async with get_db_session() as db:
        delivered = await db.get(FileAsset, reserved.id)
        assert delivered.status == "ready" and delivered.watermark is None
        assert oss.objects[delivered.oss_key] == b"original composed bytes"
    publish.assert_not_awaited()


async def run_scheduled_conversation(client, monkeypatch, scripted_wire, *, partner, stored_model=None):
    from cron import service
    from cron.executor import execute_cron_job

    scheduler = CronService()
    scheduler.set_executor(execute_cron_job)
    monkeypatch.setattr(service, "cron_service", scheduler)
    monkeypatch.setattr(service, "arm_timer", lambda *_: None)
    monkeypatch.setattr("cron.runlog.append_run_log", AsyncMock())
    from cron.types import CronJobCreate
    from session.session import project_id_for
    from tool.builtin.cron_tool import _parse_schedule

    scripts, requests = scripted_wire
    scripts.append(provider_reply("Scheduled."))
    if partner:
        async with partner_client(key_identity("u1", "w1")) as http:
            source_id = await send_v1_message(http, await create_v1_session(http), "Schedule a daily report.")
    else:
        result = await client.post("/session/s1/message", json={"text": "Schedule a daily report."})
        assert result.status_code == 200, result.text
        source_id = "s1"
    # A chat-created schedule exists once its confirmation card is approved
    # (cron.confirmation.ScheduleCreation); this adds the approved proposal.
    await scheduler.add("u1", CronJobCreate(
        project_id=await project_id_for(source_id) or "", session_id=source_id, name="Daily report",
        schedule=_parse_schedule("every 30m", "Asia/Shanghai"), task_prompt="Do a scheduled check."), "w1")
    async with get_db_session() as db:
        job = await db.scalar(select(CronJob).where(CronJob.session_id == source_id))
        assert job is not None
        job.model = stored_model
    boundary = len(requests)
    scripts.extend((provider_reply("Context from the notify session."), provider_reply("NO_REPLY")))
    assert await scheduler.run(job.id, "u1", "w1") == {"ok": True, "status": "triggered"}
    await asyncio.wait_for(wait_for_cron_completion(job.id), timeout=10)
    async with get_db_session() as db:
        run = await db.scalar(select(CronRun).where(CronRun.job_id == job.id))
        assert run.status == "ok", run.error_message
        assert run.context_summary == "Context from the notify session."
        temporary = await db.get(Session, run.temp_session_id)
        assert temporary.kind == "cron" and temporary.parent_id == source_id and temporary.api_key_id is None
    return temporary, requests[boundary:]


async def wait_for_cron_completion(job_id):
    while True:
        async with get_db_session() as db:
            job = await db.get(CronJob, job_id)
            if job.total_runs == 1:
                return
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("partner", [True, False])
async def test_scheduled_conversation_and_summary_follow_source_route(client, production_route, scripted_wire, monkeypatch, partner):
    temporary, scheduled_requests = await run_scheduled_conversation(client, monkeypatch, scripted_wire, partner=partner)
    expected_model = PARTNER_MODEL if partner else PRODUCT_CHAT_MODEL
    expected_wire = PARTNER_WIRE if partner else PRODUCT_WIRE
    assert (temporary.model, temporary.variant) == (expected_model, None)
    assert wire_routes(scheduled_requests) == [expected_wire, expected_wire]


async def test_v1_scheduled_job_recovers_a_stored_fixed_model(client, production_route, scripted_wire, monkeypatch):
    temporary, scheduled_requests = await run_scheduled_conversation(
        client, monkeypatch, scripted_wire, partner=True, stored_model=PRODUCT_CHAT_MODEL)
    assert temporary.model == PARTNER_MODEL
    assert wire_routes(scheduled_requests) == [PARTNER_WIRE, PARTNER_WIRE]


async def _partner_without_gpt_allowance(monkeypatch):
    from decimal import Decimal

    from billing.gpt_quota import quota_for_workspace
    from billing.service import lock_balance, now

    monkeypatch.setenv("BILLING_MODE", "enforce")
    async with get_db_session() as db:
        (await db.get(Workspace, "w1")).kind = "team"
        (await lock_balance(db, "w1")).balance = Decimal("100000")
        assert (await quota_for_workspace(db, "w1", now())).limit == 0


async def _charged_meters(session_id):
    async with get_db_session() as db:
        events = (await db.scalars(select(UsageEvent).where(UsageEvent.session_id == session_id))).all()
    assert events and all(event.status == "charged" and event.credits > 0 for event in events)
    return {event.meter for event in events}


async def test_v1_task_child_spends_credits_without_gpt_allowance(client, production_route, scripted_wire, monkeypatch):
    """A partner workspace holds no GPT allowance; its Task children billed credits before the allowance existed."""
    await _partner_without_gpt_allowance(monkeypatch)
    scripts, requests = scripted_wire
    scripts.extend((provider_tool("task", {"description": "A child", "prompt": "Child work"}),
                    provider_reply("Child finished."), provider_reply("Parent finished.")))
    async with partner_client(key_identity("u1", "w1")) as http:
        parent_id = await send_v1_message(http, await create_v1_session(http), "Delegate one item.")
    async with get_db_session() as db:
        descriptor = await db.scalar(select(SubagentDescriptor).where(SubagentDescriptor.parent_session_id == parent_id))
    assert len(requests) == 3
    assert await _charged_meters(descriptor.child_session_id) == {"video"}
    assert await _charged_meters(parent_id) == {"video"}


async def test_v1_scheduled_conversation_spends_credits_without_gpt_allowance(client, production_route, scripted_wire, monkeypatch):
    await _partner_without_gpt_allowance(monkeypatch)
    temporary, scheduled_requests = await run_scheduled_conversation(client, monkeypatch, scripted_wire, partner=True)
    assert wire_routes(scheduled_requests) == [PARTNER_WIRE, PARTNER_WIRE]
    assert await _charged_meters(temporary.id) == {"video"}


async def test_consumer_task_child_still_draws_on_the_gpt_allowance(client, production_route, scripted_wire, monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "enforce")
    scripts, _ = scripted_wire
    scripts.extend((provider_tool("task", {"description": "A child", "prompt": "Child work"}),
                    provider_reply("Child finished."), provider_reply("Parent finished.")))
    result = await client.post("/session/s1/message", json={"text": "Delegate one item."})
    assert result.status_code == 200, result.text
    async with get_db_session() as db:
        descriptor = await db.scalar(select(SubagentDescriptor).where(SubagentDescriptor.parent_session_id == "s1"))
    assert await _charged_meters(descriptor.child_session_id) == {"gpt"}
