"""Exercise the fixed chat route through the product entry points and the provider wire."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI
from openai import AsyncOpenAI

from agent.model import llm
from agent.inbox import accept_inbox_item, quiesce_inbox_tasks, wait_for_inbox_terminal, wake_inbox_session
from api import assistant, light, metadata, sessions
from auth import routes
from auth.middleware import get_current_user
from auth.workspace import get_workspace
from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.message import Message
from db.models.session import Session
from db.repository.preference_repo import PgPreferenceRepo
from session.session import create_user_message
from tests.unit.test_durable_questions import read, state  # noqa: F401
from tests.unit.test_run_fencing_api import loop_harness  # noqa: F401

IDENTITY = {"user_id": "u1", "workspace_id": "w1", "ui_language": "zh-CN"}
OLD_CHOICES = {"model": "openai/gemini-4-neon-xhigh", "variant": "xhigh"}
FIXED = (PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT)


@pytest.fixture
async def client(loop_harness, monkeypatch):
    app = FastAPI()
    for router in (assistant.router, light.router, metadata.router, routes.router, sessions.router):
        app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: IDENTITY
    app.dependency_overrides[get_workspace] = lambda: {"id": "w1", "role": "owner"}
    monkeypatch.setattr("agent.suggestions.generate_suggestions", AsyncMock(return_value=[]))
    monkeypatch.setattr(loop_harness.loop, "_ensure_title", AsyncMock())
    monkeypatch.setattr("api.assistant.schedule_inbox_wake", lambda *_: None)
    monkeypatch.setattr("light.production.schedule_inbox_wake", lambda *_: None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http
    await quiesce_inbox_tasks()


@pytest.fixture
async def wire(monkeypatch):
    import litellm

    captured = []

    def response(request):
        payload = json.loads(request.content)
        captured.append(payload)
        if not payload.get("stream"):
            return httpx.Response(200, json={
                "id": "fixture", "created": 1, "model": payload["model"], "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "The requested reply"},
                             "finish_reason": "stop"}],
            })
        chunk = {"id": "fixture", "created": 1, "model": payload["model"], "object": "chat.completion.chunk",
                 "choices": [{"index": 0, "delta": {"content": "The requested reply"}, "finish_reason": "stop"}]}
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    original = litellm.acompletion
    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as http:
        async with AsyncOpenAI(api_key="fixture", base_url="https://fixture.invalid/v1",
                               http_client=http, max_retries=0) as sdk:
            async def completion(**kwargs):
                return await original(**{**kwargs, "client": sdk})

            monkeypatch.setattr(litellm, "acompletion", completion)
            monkeypatch.setattr(llm, "provider_kwargs", lambda _model: {})
            yield captured


def assert_effort(wire, effort="medium"):
    assert wire
    assert {(request["model"], request["reasoning_effort"]) for request in wire} == {("gpt-6.2-sol", effort)}


async def run_accepted(session_id, receipt_id):
    await wake_inbox_session(session_id, "u1")
    receipt = await asyncio.wait_for(wait_for_inbox_terminal(receipt_id, user_id="u1"), 8)
    assert receipt.state == "settled"
    assert receipt.result_message_id


async def test_environment_and_config_cannot_select_chat_route(client, wire, monkeypatch):
    from core.config import load_config

    monkeypatch.setenv("OPENBOX_CONFIG_CONTENT", json.dumps({
        "model": "openai/MiniMax-M3.1-Flash",
        "models": [{"id": "openai/MiniMax-M3.1-Flash"}],
        "model_tiers": {"product_chat": False, "chat": [{"tier": "retired", "model": "openai/other"}]},
    }))
    monkeypatch.setenv("OPENBOX_MODEL", "openai/gemini-4-neon-xhigh")
    monkeypatch.setenv("OPENBOX_PRODUCT_CHAT_TIERS", "false")
    monkeypatch.setenv("OPENBOX_API_KEY", "fixture")
    cfg = load_config()
    assert cfg.model == PRODUCT_CHAT_MODEL
    assert cfg.provider["openai"].api_key == "fixture"
    monkeypatch.setattr("core.config.get_config", lambda: cfg)
    response = await client.get("/config")
    assert response.status_code == 200
    assert [row["id"] for row in response.json()["models"]] == [PRODUCT_CHAT_MODEL]
    assert response.json()["models"][0]["variants"] == ["medium"]
    assert [row["tier"] for row in response.json()["model_tiers"]["chat"]] == ["standard"]
    reply = await client.post("/session/s1/message", json={"text": "Continue the conversation."})
    assert reply.status_code == 200, reply.text
    assert_effort(wire)


@pytest.mark.parametrize("endpoint,delivery", [("message", None), ("message", "followup"),
                                               ("prompt_async", "followup")])
async def test_web_prompt_ignores_model_and_effort(client, wire, endpoint, delivery):
    body = {"text": "Continue the conversation.", **OLD_CHOICES, "model_selected": True}
    if delivery:
        body.update(delivery=delivery, client_message_id="prompt-choice")
    result = await client.post(f"/session/s1/{endpoint}", json=body)
    assert result.status_code == 200, result.text
    if endpoint == "prompt_async":
        await run_accepted("s1", result.json()["inboxId"])
    assert_effort(wire)


async def test_session_create_patch_and_settings_preference_keep_one_route(client, wire):
    created = await client.post("/session", json=OLD_CHOICES)
    assert created.status_code == 200, created.text
    session = created.json()
    assert (session["model"], session["variant"]) == FIXED
    stored = await PgPreferenceRepo().upsert("u1", default_model=OLD_CHOICES["model"], default_variant="xhigh",
                                             extra={"image_generation_provider": "runninghub", "keep": 1})
    settings = await client.put("/api/auth/me/preferences", json={
        "default_model": "unsupported/model", "default_variant": "unknown", "image_generation_provider": "old",
        "extra": {"image_generation_provider": "runninghub", "new": 2}})
    assert settings.status_code == 200, settings.text
    assert (settings.json()["default_model"], settings.json()["default_variant"]) == FIXED
    assert settings.json()["image_generation_provider"] == "default"
    after = await PgPreferenceRepo().get("u1")
    assert after["default_model"] == stored["default_model"]
    assert after["extra"] == {**stored["extra"], "new": 2}
    patched = await client.patch(f"/session/{session['id']}", json=OLD_CHOICES)
    assert patched.status_code == 200, patched.text
    assert (patched.json()["model"], patched.json()["variant"]) == FIXED
    reply = await client.post(f"/session/{session['id']}/message", json={"text": "Continue."})
    assert reply.status_code == 200, reply.text
    assert_effort(wire)


@pytest.mark.parametrize("source", ["session", "message", "inbox", "agent"])
async def test_stored_choices_continue_on_fixed_route(client, wire, loop_harness, monkeypatch, source):
    async with get_db_session() as db:
        session = await db.get(Session, "s1")
        session.model, session.variant = OLD_CHOICES["model"], "xhigh"
    if source == "agent":
        from agent.agent import AgentDef
        monkeypatch.setattr(loop_harness.loop, "get_agent",
                            lambda _: AgentDef(name="build", description="test", model=OLD_CHOICES["model"]))
    if source == "inbox":
        item = await accept_inbox_item(session_id="s1", user_id="u1", delivery="followup",
                                       prompt="Queued before launch", client_id="old", **OLD_CHOICES)
        await run_accepted("s1", item.id)
        saved = await read(AgentInboxItem, item.id)
        assert (saved.model, saved.variant) == (OLD_CHOICES["model"], "xhigh")
    else:
        choices = OLD_CHOICES if source == "message" else {}
        message = await create_user_message("s1", "Saved before launch", user_id="u1", **choices)
        answer = await asyncio.wait_for(loop_harness.loop.run_loop("s1", user_id="u1"), 8)
        assert (await read(Message, answer.id)).finish == "stop"
        if choices:
            saved = await read(Message, message.id)
            assert (saved.model, saved.variant) == (OLD_CHOICES["model"], "xhigh")
    saved = await read(Session, "s1")
    assert (saved.model, saved.variant) == (OLD_CHOICES["model"], "xhigh")
    assert_effort(wire)


@pytest.mark.parametrize("authenticated", [False, True])
async def test_retry_of_already_queued_legacy_input_uses_original_receipt(client, wire, authenticated):
    origin = ({"origin": "human", "origin_ref": {"actor_user_id": "u1", "entrypoint": "session_prompt"}}
              if authenticated else {})
    item = await accept_inbox_item(session_id="s1", user_id="u1", delivery="followup",
                                  prompt="Queued before launch", client_id="old", agent="build",
                                  options={"video_model": ""}, **OLD_CHOICES, **origin)
    body = {"text": "Queued before launch", "delivery": "followup", "client_message_id": "old", **OLD_CHOICES}
    reply = await client.post("/session/s1/prompt_async", json=body)
    assert reply.status_code == 200, reply.text
    assert reply.json()["inboxId"] == item.id
    refused = await client.post("/session/s1/prompt_async", json={**body, "text": "Changed prompt"})
    assert refused.status_code == 409, refused.text
    await run_accepted("s1", item.id)
    assert_effort(wire)


async def test_assistant_turn_ignores_model_and_effort(client, wire):
    ensured = await client.post("/api/assistant/ensure", json=OLD_CHOICES)
    assert ensured.status_code == 200, ensured.text
    session_id = ensured.json()["session_id"]
    turn = await client.post("/api/assistant/turns", json={
        "client_id": "assistant-choice", "text": "Reply.", "delivery": "followup", **OLD_CHOICES,
    })
    assert turn.status_code == 202, turn.text
    await run_accepted(session_id, turn.json()["inbox_id"])
    assert_effort(wire)


async def test_regeneration_ignores_legacy_model(client, wire):
    reply = await client.post("/session/s1/message", json={"text": "Say hello."})
    assert reply.status_code == 200, reply.text
    first = reply.json()
    retry = await client.post(f"/session/s1/regenerate/{first['id']}", json={"model": OLD_CHOICES["model"]})
    assert retry.status_code == 200, retry.text
    await asyncio.wait_for(asyncio.gather(*list(sessions._background_tasks)), 8)
    assert len(wire) == 2
    assert_effort(wire)


async def test_pending_compaction_ignores_its_stored_model(client, wire, loop_harness):
    from agent.context.compaction import create_compaction

    reply = await client.post("/session/s1/message", json={"text": "Summarize this conversation later."})
    assert reply.status_code == 200, reply.text
    request = await create_compaction("s1", auto=False, user_id="u1", model_id=OLD_CHOICES["model"])
    assert request
    wire.clear()
    await asyncio.wait_for(loop_harness.loop.run_loop("s1", user_id="u1"), 8)
    assert (await read(Message, request.id)).model == OLD_CHOICES["model"]
    assert_effort(wire)


async def test_light_form_ignores_model_and_tier_on_render(client, wire, monkeypatch):
    monkeypatch.setattr("light.mode._workspace_facts", AsyncMock(return_value={
        "plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}))
    root = "/api/light/productions"
    created = await client.post(root, json={"entry_id": "menu"})
    assert created.status_code == 201, created.text
    item = created.json()
    path = f"{root}/{item['session_id']}"
    edited = await client.patch(path, json={
        "revision": item["revision"], "chat_model": OLD_CHOICES["model"], "chat_tier": "unknown",
        "dishes": [{"name": "Lunch"}], "page": "review",
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["chat_tier"] == "standard"
    queued = await client.post(f"{path}/actions", json={"revision": edited.json()["revision"],
                                                      "request_id": "q" * 32, "action": "render"})
    assert queued.status_code == 200, queued.text
    saved = await read(Session, item["session_id"])
    await run_accepted(item["session_id"], saved.light_production["run"]["id"])
    assert_effort(wire)


async def test_assistant_task_model_question_is_ignored(client, wire, monkeypatch):
    from assistant.service import get_main_session
    from tests.unit.test_assistant_sessions_v2 import finish_turn, main_turn, tool_call

    ensured = await client.post("/api/assistant/ensure", json=OLD_CHOICES)
    assert ensured.status_code == 200
    main = await get_main_session(user_id="u1", workspace_id="w1")
    # run_accepted owns the child wake; defer the tool's background wake until that boundary.
    monkeypatch.setattr("agent.inbox.schedule_inbox_wake", lambda *_args, **_kwargs: None)
    ctx, lease, human = await main_turn("u1", "w1", main, "Start writing a menu in this project.")
    try:
        task, _ = await tool_call(ctx, "tasks.submit", {
            "project_id": main.project_id, "destination_confirmed": True, "let_user_choose": True,
            "title": "Write a menu", "instructions": "Draft the menu.", "source_message_ids": [human],
            "model": OLD_CHOICES["model"], "model_question": "Choose the chat model",
        })
        assert task.get("state") == "accepted", task
        await finish_turn(ctx, lease)
    finally:
        await lease.release(session_status="idle")
    await run_accepted(task["execution_session_id"], task["inbox_id"])
    assert_effort(wire)


async def test_direct_image_inspection_keeps_low_effort(client, wire, monkeypatch):
    from types import SimpleNamespace
    from assistant.asset_vision import describe
    from db.models.file_asset import FileAsset
    from question import runtime
    from tool.framework.tool import ToolContext

    response = await client.post("/api/assistant/ensure", json=OLD_CHOICES)
    session_id = response.json()["session_id"]
    async with get_db_session() as db:
        (await db.get(Session, session_id)).model = OLD_CHOICES["model"]
        db.add(FileAsset(
            id="image", user_id="u1", workspace_id="w1", session_id=session_id, name="sample.png",
            oss_key="images/sample.png", mime="image/png", size=10, source="user", status="ready",
            created_at=runtime.now(),
        ))

    async def chunks(*args, **kwargs):
        yield b"test image"

    monkeypatch.setattr("core.oss.get_oss", lambda: SimpleNamespace(get_object_chunks=chunks))
    ctx = ToolContext(user_id="u1", workspace_id="w1", session_id=session_id)
    result = await describe(ctx, asset_id="image", question="Describe what is visible.")
    assert result["description"] == "The requested reply"
    assert_effort(wire, "low")


async def test_video_analysis_keeps_low_effort(state, wire):
    from video.tools.analyze import _complete
    from tool.framework.tool import ToolContext

    ctx = ToolContext(user_id="u1", workspace_id="w1", session_id="s1")
    text, _, _ = await _complete(ctx, model=PRODUCT_CHAT_MODEL,
        frames=["https://fixture.invalid/frame.jpg"], duration=1.5, transcript="", timeout=5)
    assert text == "The requested reply"
    assert_effort(wire, "low")


async def test_image_channel_uses_server_route_with_stored_runninghub_preference(state, monkeypatch):
    from image.tools import generate as image_gen
    from tool.framework.tool import ToolContext

    await PgPreferenceRepo().upsert("u1", extra={"image_generation_provider": "runninghub"})
    target = Mock(side_effect=RuntimeError("test stopped at route selection"))
    monkeypatch.setattr(image_gen, "_configured_target", target)
    ctx = ToolContext(user_id="u1", workspace_id="w1", session_id="s1")
    await image_gen._execute(image_gen.ImageGenArgs(prompt="Draw a cup"), ctx)
    target.assert_called_once_with()


@pytest.mark.parametrize("stored_variant", [None, "low", "fixed_route"])
async def test_v1_uses_deployment_model_and_tariff(client, wire, monkeypatch, stored_variant):
    from api.v1.ids import internal_id
    from core.config import load_config
    from sqlalchemy import select
    from tests.unit.test_v1_routes import client as partner_client, key_identity

    monkeypatch.setenv("OPENBOX_MODEL", "openai/qwen3.8-max")
    monkeypatch.setenv("OPENBOX_PRODUCT_CHAT_TIERS", "false")
    monkeypatch.setenv("BILLING_MODE", "shadow")
    cfg = load_config()
    cfg.tool_exposure.mode = "legacy_eager"
    monkeypatch.setattr("core.config.get_config", lambda: cfg)

    async with partner_client(key_identity("u1", "w1")) as partner:
        created = await partner.post("/sessions", json={"title": "Partner regression"})
        assert created.status_code == 201, created.text
        external_id = created.json()["id"]
        session_id = internal_id(external_id, "session")
        async with get_db_session() as db:
            row = await db.get(Session, session_id)
            assert (row.model, row.variant) == ("openai/qwen3.8-max", None)
            if stored_variant == "fixed_route":
                row.model, row.variant = FIXED
            else:
                row.variant = stored_variant
        sent = await partner.post(f"/sessions/{external_id}/messages",
                                  json={"text": "Reply.", "client_message_id": "v1-choice"})
        assert sent.status_code == 202, sent.text
        async with get_db_session() as db:
            item_id = await db.scalar(select(AgentInboxItem.id).where(AgentInboxItem.session_id == session_id))
        await run_accepted(session_id, item_id)
        usage = await partner.get("/usage", params={"session_id": external_id, "kind": "chat"})
        assert usage.status_code == 200, usage.text
        assert {(event["model"], event["model_tier"]) for event in usage.json()["items"]} == {
            ("openai/qwen3.8-max", "high"),
        }
    assert {(request["model"], request["reasoning_effort"]) for request in wire} == {
        ("qwen3.8-max", "low" if stored_variant == "low" else "xhigh"),
    }


async def test_scheduled_summary_ignores_job_model(state, wire):
    from cron.executor import _generate_summary
    job = {"session_id": "s1", "user_id": "u1", "model": OLD_CHOICES["model"]}
    assert await _generate_summary([], job) == "The requested reply"
    assert_effort(wire)


async def test_title_uses_medium(state, wire):
    from agent.loop import _generate_title_with_llm
    title = await _generate_title_with_llm("A user prompt.", model_id=PRODUCT_CHAT_MODEL, session_id="s1", user_id="u1")
    assert title == "The requested reply"
    assert_effort(wire)


async def test_subagent_spawn_and_followup_ignore_model_and_reasoning(client, wire, monkeypatch):
    from agent import driver
    from agent.agent import AgentDef
    from agent.subagent_authority import compose_subagent_authority
    from core import config
    from db.models.subagent import SubagentDescriptor
    from models.message import ToolPartData, ToolStatus
    from permission.permission import Rule
    from session.session import create_assistant_message, save_part
    from sqlalchemy import select
    from tool.builtin.task import TaskArgs, execute
    from tool.framework.tool import ToolContext

    cfg = config.get_config()
    cfg.models = [config.ModelConfig(id=PRODUCT_CHAT_MODEL)]
    cfg.provider["openai"] = config.ProviderConfig(api_key="fixture", base_url="https://fixture.invalid/v1")
    monkeypatch.setattr("agent.agent.get_agent", lambda _: AgentDef(
        name="explore", mode="subagent", description="test", model=OLD_CHOICES["model"]))
    human = await create_user_message("s1", "Delegate this question.", user_id="u1")
    lease = await driver.reserve_run("s1", "u1", trigger_message_id=human.id)
    token = driver.bind_current_lease(lease)
    try:
        fence = ("s1", lease.run_id, lease.generation)
        reply = await create_assistant_message("s1", human.id, user_id="u1", run_fence=fence)
        part = ToolPartData(session_id="s1", message_id=reply.id, tool="task", status=ToolStatus.RUNNING,
                            call_id="tool-test", input={})
        await save_part(part, is_new=True, user_id="u1", run_fence=fence)
        ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1", project_id="p1", message_id=reply.id,
                          part_id=part.id, run_id=lease.run_id, run_generation=lease.generation)
        ctx._subagent_authority_snapshot = compose_subagent_authority(
            tool_ids=("task",), permission_rules=[Rule(permission="*", pattern="*", action="allow")],
            guard_rules=(),
        ).to_json()
        result = await asyncio.wait_for(execute(TaskArgs(
            description="Delegated question", prompt="Reply to the user.",
            lifecycle="continuable", model=OLD_CHOICES["model"], reasoning="xhigh",
        ), ctx), 8)
        assert "The requested reply" in result.output
        assert_effort(wire)
        async with get_db_session() as db:
            descriptor_id = await db.scalar(select(SubagentDescriptor.id)
                                            .where(SubagentDescriptor.parent_session_id == "s1"))
        followup = ToolPartData(session_id="s1", message_id=reply.id, tool="task", status=ToolStatus.RUNNING,
                                call_id="tool-followup", input={})
        await save_part(followup, is_new=True, user_id="u1", run_fence=fence)
        ctx.part_id = followup.id
        wire.clear()
        result = await asyncio.wait_for(execute(TaskArgs(
            action="follow_up", task_id=descriptor_id, prompt="Continue the task.",
            model="unspecified/old-model", reasoning="low",
        ), ctx), 8)
        assert "The requested reply" in result.output
        assert_effort(wire)
    finally:
        driver.reset_current_lease(token)
        await lease.release()


async def test_linked_production_rolls_back_command_form_and_wake_together(state, monkeypatch):
    from sqlalchemy import func, select
    from db.models.assistant import TaskSubmission
    from light import mode, production
    from tests.unit.test_light_production import _client, _link_production, _user

    owner = await _user()
    monkeypatch.setattr(mode, "_workspace_facts", AsyncMock(return_value={
        "plan_id": "free", "paid_plan": False, "desktop": False, "bound": set(),
    }))
    wake = Mock()
    monkeypatch.setattr(production, "schedule_inbox_wake", wake)
    async with _client(owner) as client:
        created = (await client.post("/api/light/productions", json={"entry_id": "menu"})).json()
        sid = created["session_id"]
        url = f"/api/light/productions/{sid}"
        ready = (await client.patch(url, json={"revision": created["revision"], "page": "review",
                                               "dishes": [{"name": "Lunch"}]})).json()
        task = await _link_production(owner, sid)
        accept = production.accept_task_command

        async def fail_after_command(**kwargs):
            await accept(**kwargs)
            raise RuntimeError("rollback after task admission")

        action = {"revision": ready["revision"], "action": "render", "request_id": "z" * 32}
        with monkeypatch.context() as failure:
            failure.setattr(production, "accept_task_command", fail_after_command)
            with pytest.raises(RuntimeError, match="rollback after task admission"):
                await client.post(f"{url}/actions", json=action)
        wake.assert_not_called()
        async with get_db_session() as db:
            assert not (await db.get(Session, sid)).light_production.get("run")
            assert await db.scalar(select(func.count()).select_from(TaskSubmission).where(
                TaskSubmission.task_id == task["task_id"])) == 0
            assert await db.scalar(select(func.count()).select_from(AgentInboxItem).where(
                AgentInboxItem.session_id == sid)) == 0
        for _ in range(2):
            response = await client.post(f"{url}/actions", json=action)
            assert response.status_code == 200, response.text
        async with get_db_session() as db:
            ids = (await db.scalars(select(TaskSubmission.inbox_id).where(
                TaskSubmission.task_id == task["task_id"]))).all()
            assert ids == [(await db.get(Session, sid)).light_production["run"]["id"]]


async def test_quota_exhaustion_is_persisted_without_provider_dispatch(client, wire, monkeypatch):
    from datetime import datetime, timezone
    from sqlalchemy import select
    from billing.gpt_quota import GPTQuotaExceeded

    reset = datetime(2027, 1, 3, 16, tzinfo=timezone.utc)
    monkeypatch.setattr(llm, "_start_meter", AsyncMock(side_effect=GPTQuotaExceeded(reset, "en-US")))
    response = await client.post("/session/s1/message", json={"text": "Draft a menu"})
    assert response.status_code == 200, response.text
    assert not wire
    async with get_db_session() as db:
        answer = await db.scalar(select(Message).where(Message.session_id == "s1", Message.role == "assistant"))
        assert answer.finish == "error"
        assert answer.error["code"] == "GPT_QUOTA_EXHAUSTED"
        assert answer.error["reset_at"] == reset.isoformat()
