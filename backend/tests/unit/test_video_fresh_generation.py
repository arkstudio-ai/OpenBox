"""Fresh takes reach the provider; retries reconcile the original paid job."""
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from core.config import OpenBoxConfig, VideoGenerationConfig, VideoModelConfig
from db.base import get_db_session
from db.models.billing import PaymentOrder
from db.models.file_asset import FileAsset
from db.models.project import Project
from db.models.user import User
from db.models.video_job import VideoJob
from db.models.workspace import Workspace
from video.tools import production as vp
from video.providers import router as providers
from tool.framework.tool import ToolContext


async def _context():
    suffix = uuid4().hex
    now = datetime.now(timezone.utc)
    ctx = ToolContext(user_id="u-" + suffix, workspace_id="w-" + suffix,
                      project_id="p-" + suffix, session_id="s-" + suffix)
    async with get_db_session() as db:
        db.add(User(id=ctx.user_id, username=suffix, created_at=now, updated_at=now))
        await db.flush()
        db.add(Workspace(id=ctx.workspace_id, name="Fresh takes", owner_user_id=ctx.user_id,
                         created_at=now, updated_at=now))
        await db.flush()
        db.add(Project(id=ctx.project_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id,
                       name="Fresh takes", created_at=now, updated_at=now))
    return ctx


@pytest.fixture
def generation(monkeypatch):
    entry = VideoModelConfig(id="MiniMax-H3", channel="sd2", resolutions=["720p"])
    config = OpenBoxConfig(video_generation=VideoGenerationConfig(
        model=entry.id, models=[entry], dedupe=True, daily_job_limit=0))
    target = providers.VideoRoute(provider="test", model=entry.id, api_key="test-only",
        base_url="https://video.invalid", channel="sd2",
        submit_timeout_seconds=5, status_timeout_seconds=5)
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr("video.providers.generation.configured_target", lambda _model: (target, config.video_generation))
    monkeypatch.setattr(vp, "_session_video_model_id", AsyncMock(return_value=None))
    monkeypatch.setattr(vp, "_session_video_resolution", AsyncMock(return_value=None))
    monkeypatch.setattr("video.jobs.attach_completed", AsyncMock(return_value=True))
    # Before the fix, a completed row hits the cache and copies this object
    # instead of reaching the HTTP provider below.
    copies = AsyncMock(return_value={"size": 1234, "etag": "old-video"})
    monkeypatch.setattr("core.oss.get_oss", lambda: SimpleNamespace(copy=copies))
    calls = []
    # A provider task id binds to one job per route, and the database outlives
    # this test, so every fixture issues its own ids.
    run = uuid4().hex

    def task_id(take):
        return f"provider-{run}-take-{take}"

    def handler(request):
        assert request.method == "POST" and request.url.path == "/v1/videos"
        calls.append(request)
        return httpx.Response(202, json={"id": task_id(len(calls)), "status": "queued"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handler), **kw))
    return SimpleNamespace(calls=calls, copies=copies, task_id=task_id, args=vp.VideoGenerateArgs(
        action="submit", model=entry.id, prompt=f"A couple walking through a park after the rain. Case {uuid4().hex}",
        resolution="720p", ratio="9:16", duration=4, idempotency_key="park:take1:shot1"))


async def _complete(result, ctx, *, legacy_reuse=False):
    job = await vp._owned_job(result.metadata["job_id"], ctx, "segment")
    data = {"reuse": True, "reused_from_job": "another-users-private-job"} if legacy_reuse else {}
    await vp._update_job(job.id, status="completed", completed_at=datetime.now(timezone.utc),
                         provider_task_id=None if legacy_reuse else job.provider_task_id, result_data=data)
    await vp._mark_asset(job.output_asset_id, status="ready", size=1234)
    return await vp._owned_job(job.id, ctx, "segment")


async def test_original_job_recovers_after_switching_new_submissions_to_another_platform(monkeypatch):
    from pathlib import Path
    from unittest.mock import Mock, call

    from core.config import ProviderConfig
    from tool.framework import registry
    from video import job_recovery, jobs

    old = VideoModelConfig(id="MiniMax-H3", provider="first", channel="sd2", resolutions=["720p"])
    new = VideoModelConfig(id="doubao-seedance-2-0-260128", provider="second", channel="ark",
                           resolutions=["720p"])
    config = OpenBoxConfig(
        provider={
            "first": ProviderConfig(base_url="https://old-video.invalid", api_key="test-old"),
            "second": ProviderConfig(base_url="https://new-video.invalid", api_key="test-new"),
        },
        video_generation=VideoGenerationConfig(model=old.id, models=[old, new], dedupe=True, daily_job_limit=0),
    )
    monkeypatch.setattr("core.config.get_config", lambda: config)
    resolve = Mock(wraps=providers.resolve_route)
    monkeypatch.setattr(providers, "resolve_route", resolve)

    # Exercise the installed production catalogue and the checked-in Skill through its public tool.
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    monkeypatch.setattr(registry, "_tools", {})
    registry.register_builtin_tools(load_custom=False)
    generate = registry.get_tool("video_generate")
    ctx = await _context()
    # The Agent always loads a Skill through its step's scoped catalogue; the
    # host registry here is the one production builds without a desktop.
    from skill.provider import ScopeKey, create_default_skill_registry
    from skill.skill_tool import build_skill_tools_with_listing
    skill, _ = await build_skill_tools_with_listing(
        None, [], scope_key=ScopeKey(user_id=ctx.user_id, project_id=ctx.project_id),
        registry=create_default_skill_registry(),
    )
    # A paid workspace's final video carries no delivery watermark (video/jobs.py),
    # so finalizing only needs the copy mocked below, not the bare OSS stand-in.
    async with get_db_session() as db:
        now = datetime.now(timezone.utc)
        db.add(PaymentOrder(id="paid-" + ctx.workspace_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id,
                            request_key="paid-" + ctx.workspace_id, provider="fixture", amount_fen=100, credits=1,
                            status="paid", created_at=now, paid_at=now))
    guide = await skill.execute(skill.parameters(skill="video-production"), ctx)
    assert guide.metadata["skill_sha256"]
    assert 'video_generate(action="models")' in guide.output
    assert generate is vp.video_generate_tool

    old_post = ("POST", "old-video.invalid", "/v1/videos")
    new_post = ("POST", "new-video.invalid", "/api/v3/contents/generations/tasks")
    old_poll = ("GET", "old-video.invalid", "/v1/videos/old-task")
    replies = {
        old_post: [{"id": "old-task", "status": "queued"}],
        new_post: [{"id": "new-task", "status": "queued"}],
        old_poll: [{"status": "in_progress"}, {"status": "completed", "url": "https://cdn.invalid/v.mp4"}],
    }
    wire_calls = []

    def handle(request):
        key = (request.method, request.url.host, request.url.path)
        wire_calls.append(key)
        return httpx.Response(200, json=replies[key].pop(0))

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr("core.oss.get_oss", lambda: object())
    monkeypatch.setattr(jobs, "copy_provider_video_to_oss", AsyncMock(return_value=4321))
    deliver = AsyncMock(return_value="/workspace/videos/v.mp4")
    monkeypatch.setattr(jobs, "materialize_asset", deliver)

    # Same shot, same Skill and tool schema. Each intentional new take has its own paid key.
    shot = dict(action="submit", prompt="A couple walking through a park after the rain.",
                resolution="720p", ratio="9:16", duration=4)
    first = await generate.execute(generate.parameters(**shot, idempotency_key="take-1"), ctx)
    assert first.metadata["status"] == "queued", first.output
    job = await jobs.owned_job(first.metadata["job_id"], ctx, "segment")
    config.video_generation.model = new.id
    second = await generate.execute(generate.parameters(**shot, idempotency_key="take-2"), ctx)
    assert second.metadata["status"] == "queued", second.output
    next_job = await jobs.owned_job(second.metadata["job_id"], ctx, "segment")
    for row, entry, task in [(job, old, "old-task"), (next_job, new, "new-task")]:
        assert (row.model, row.provider_task_id) == (entry.id, task)
        route = resolve(entry.id, config)
        assert (route.provider, route.channel) == (entry.provider, entry.channel)
        assert row.request_data["provider_route_fingerprint"] == providers.provider_route_fingerprint(route)
    assert job.request_data["provider_route_fingerprint"] != next_job.request_data["provider_route_fingerprint"]

    resolve.reset_mock()
    status = await generate.execute(generate.parameters(action="status", job_id=job.id), ctx)
    assert status.metadata["status"] == "in_progress", status.output
    assert await job_recovery._recover_job(await jobs.owned_job(job.id, ctx, "segment")) is True
    fetched = await generate.execute(generate.parameters(action="fetch", job_id=job.id), replace(ctx, sandbox=object()))
    assert fetched.metadata["asset_id"] == job.output_asset_id
    assert fetched.metadata["path"] == "/workspace/videos/v.mp4"
    assert resolve.call_args_list == [call(old.id, config), call(old.id, config)]
    assert wire_calls == [old_post, new_post, old_poll, old_poll]
    deliver.assert_awaited_once()
    assert (await jobs.owned_job(job.id, ctx, "segment")).attempt == 1


@pytest.mark.parametrize("scope", ["same_conversation", "new_conversation", "another_user"])
async def test_new_take_with_identical_content_reaches_provider(generation, scope):
    ctx = await _context()
    first = await vp.execute_generate(generation.args, ctx)
    assert first.metadata["status"] == "queued", first.output
    original = await _complete(first, ctx)
    next_ctx = (await _context() if scope == "another_user" else
                replace(ctx, session_id="new-" + ctx.session_id) if scope == "new_conversation" else ctx)
    second = await vp.execute_generate(generation.args.model_copy(update={
        "idempotency_key": "park:take2:shot1"}), next_ctx)
    assert second.metadata["status"] == "queued", second.output
    fresh = await vp._owned_job(second.metadata["job_id"], next_ctx, "segment")
    assert fresh.prompt_hash == original.prompt_hash
    assert fresh.request_hash == original.request_hash
    assert fresh.provider_task_id == generation.task_id(2)
    assert fresh.output_asset_id != original.output_asset_id
    assert fresh.id != original.id and not fresh.result_data.get("reuse")
    assert len(generation.calls) == 2
    generation.copies.assert_not_awaited()


@pytest.mark.parametrize("completed", [False, True])
async def test_retry_same_key_never_submits_or_copies_again(generation, completed):
    ctx = replace(await _context(), message_id="original-assistant-step")
    first = await vp.execute_generate(generation.args, ctx)
    if completed:
        await _complete(first, ctx)
    reader = vp.video_generate_tool.interrupted_receipt
    receipt = await reader(generation.args.model_dump(), ctx, "original")
    assert receipt.metadata["job_id"] == first.metadata["job_id"] and receipt.metadata["do_not_retry"]
    assert bool(receipt.metadata.get("pending")) is not completed
    assert receipt.metadata["status"] == ("completed" if completed else "queued")
    assert await reader(generation.args.model_dump(), replace(ctx, session_id="unrelated"), "original") is None
    # Even an explicit second-take flag cannot defeat same-key idempotency.
    retry = await vp.execute_generate(generation.args.model_copy(update={"allow_duplicate": True}),
                                      replace(ctx, session_id="new-" + ctx.session_id, message_id="retry-step"))
    async with get_db_session() as db:
        job = await db.get(VideoJob, first.metadata["job_id"])
        assert job.request_data["submit_message_id"] == ctx.message_id
    assert retry.metadata["idempotent_reuse"] is True
    assert retry.metadata["job_id"] == first.metadata["job_id"]
    assert len(generation.calls) == 1
    generation.copies.assert_not_awaited()


async def test_identical_running_take_is_guarded_until_explicitly_requested(generation):
    ctx = await _context()
    first = await vp.execute_generate(generation.args, ctx)
    args = generation.args.model_copy(update={"idempotency_key": "park:take2:shot1"})
    blocked = await vp.execute_generate(args, ctx)
    assert blocked.metadata["duplicate_in_flight"] is True
    assert blocked.metadata["job_id"] == first.metadata["job_id"]
    assert len(generation.calls) == 1
    second = await vp.execute_generate(args.model_copy(update={"allow_duplicate": True}), ctx)
    assert second.metadata["status"] == "queued"
    assert second.metadata["job_id"] != first.metadata["job_id"]
    assert len(generation.calls) == 2


async def test_retry_of_original_take_wins_over_an_identical_new_take_in_flight(generation):
    ctx = await _context()
    original = await vp.execute_generate(generation.args, ctx)
    await _complete(original, ctx)
    second = await vp.execute_generate(generation.args.model_copy(update={
        "idempotency_key": "park:take2:shot1"}), ctx)
    assert second.metadata["status"] == "queued"
    retry = await vp.execute_generate(generation.args, ctx)
    assert retry.metadata["idempotent_reuse"] is True
    assert retry.metadata["job_id"] == original.metadata["job_id"]
    assert len(generation.calls) == 2


@pytest.mark.parametrize("action", ["submit", "status", "list"])
async def test_legacy_copied_output_is_reported_as_reused_not_regenerated(generation, action):
    ctx = await _context()
    first = await vp.execute_generate(generation.args, ctx)
    old = await _complete(first, ctx, legacy_reuse=True)
    args = (generation.args if action == "submit" else
            vp.VideoGenerateArgs(action="status", job_id=old.id if action == "status" else None))
    result = await vp.execute_generate(args, ctx)
    assert "generation_origin=reused_existing" in result.output
    assert "new_generation=false" in result.output
    assert "another-users-private-job" not in result.output
    assert "another-users-private-job" not in str(result.metadata)
    assert len(generation.calls) == 1


async def test_attach_returns_owned_existing_asset_without_generating(generation, monkeypatch):
    from tool.framework.tool import ToolResult
    ctx = await _context()
    first = await vp.execute_generate(generation.args, ctx)
    old = await _complete(first, ctx)
    attached = AsyncMock(return_value=ToolResult(title="Video attached", output="asset_id=" + old.output_asset_id))
    monkeypatch.setattr("assets.agent_tools.delivery.attach_owned_asset", attached)
    result = await vp.execute_generate(vp.VideoGenerateArgs(action="attach", job_id=old.id), ctx)
    assert "new_generation=false" in result.output
    assert attached.await_args.args[0].id == old.output_asset_id
    assert len(generation.calls) == 1
    async with get_db_session() as db:
        assert (await db.get(FileAsset, old.output_asset_id)).status == "ready"


async def test_new_key_after_interrupted_batch_returns_completed_shot_without_submitting(generation):
    from db.models.message import Message
    from db.models.part import Part
    from db.models.session import Session

    ctx = await _context()
    ctx.run_id = "interrupted"
    first = await vp.execute_generate(generation.args, ctx)
    await _complete(first, ctx)
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, workspace_id=ctx.workspace_id, project_id=ctx.project_id,
                       user_id=ctx.user_id, created_at=now, updated_at=now))
        await db.flush()
        db.add(Message(id="shot-step", session_id=ctx.session_id, user_id=ctx.user_id, role="assistant", created_at=now))
        await db.flush()
        db.add(Part(id="shot-part", message_id="shot-step", session_id=ctx.session_id, user_id=ctx.user_id,
                    type="tool", canonical_tool_id="video_generate", data={"input": generation.args.model_dump(),
                    "metadata": {"interrupted_batch": True}}, created_at=now))
    revised = generation.args.model_copy(update={"idempotency_key": "new-model-retry-key", "allow_duplicate": True})
    same_turn = await vp.execute_generate(revised, ctx)
    assert same_turn.metadata["job_id"] == first.metadata["job_id"] and same_turn.metadata["do_not_retry"]
    assert len(generation.calls) == 1
    fresh_turn = await vp.execute_generate(revised, replace(ctx, run_id="new-user-turn"))
    assert fresh_turn.metadata["job_id"] != first.metadata["job_id"] and len(generation.calls) == 2


async def test_same_input_under_new_lease_recovers_paid_shot_with_new_key(generation, monkeypatch):
    from agent.driver import reserve_run
    from agent.run_fence import LeaseLostError
    from agent.hooks import ToolHooks
    from agent.tools.nested_runtime import NestedToolRuntime
    from db.models.session import Session
    from session.session import create_assistant_message, create_user_message

    ctx = await _context()
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, workspace_id=ctx.workspace_id, project_id=ctx.project_id,
                       user_id=ctx.user_id, created_at=now, updated_at=now))
    first = await reserve_run(ctx.session_id, ctx.user_id)
    owner = replace(ctx, part_id="batch", run_id=first.run_id, run_generation=first.generation,
                    _assert_current=first.assert_current, _tool_execution_lookup={"video_generate": vp.video_generate_tool})
    trigger = await create_user_message(ctx.session_id, "Film a park", user_id=ctx.user_id,
                                        run_fence=owner.run_fence, bind_trigger=True)
    answer = await create_assistant_message(ctx.session_id, trigger.id, user_id=ctx.user_id, run_fence=owner.run_fence)
    owner.message_id = answer.id
    hooks = ToolHooks(ctx.session_id, ctx.user_id)
    hooks.authorize_tool = AsyncMock(return_value=None)
    dispatch = hooks.dispatch_execute
    second = None
    job_id = None

    async def revoke(prepared):
        nonlocal second, job_id
        outcome = await dispatch(prepared)
        assert outcome.result.metadata["pending"]
        job = await _complete(outcome.result, owner)
        job_id = job.id
        await first.release(session_status="idle")
        second = await reserve_run(ctx.session_id, ctx.user_id, trigger_message_id=trigger.id)
        await first.assert_current()

    monkeypatch.setattr(hooks, "dispatch_execute", revoke)
    try:
        with pytest.raises(LeaseLostError):
            await NestedToolRuntime(hooks, owner).execute_batch([("video_generate", generation.args.model_dump())])
        resumed = replace(owner, part_id="retry", run_id=second.run_id, run_generation=second.generation,
                          _assert_current=second.assert_current)
        resumed.message_id = (await create_assistant_message(ctx.session_id, trigger.id, user_id=ctx.user_id,
                                                              run_fence=resumed.run_fence)).id
        revised = generation.args.model_copy(update={"idempotency_key": "after-takeover", "allow_duplicate": True})
        result = await vp.execute_generate(revised, resumed)
        assert result.metadata["job_id"] == job_id and not result.metadata.get("pending")
        assert len(generation.calls) == 1
    finally:
        if second is not None:
            await second.release(session_status="idle")
        await first.release(session_status="idle")


async def test_final_clip_is_a_durable_delivery_choice_outside_the_paid_request(generation):
    ctx = await _context()
    final_args = generation.args.model_copy(update={"final_clip": True})
    first = await vp.execute_generate(final_args, ctx)
    assert first.metadata["status"] == "queued", first.output
    job = await vp._owned_job(first.metadata["job_id"], ctx, "segment")
    assert job.request_data["final_clip"] is True
    retry = await vp.execute_generate(generation.args, ctx)
    assert retry.metadata["job_id"] == job.id and retry.metadata["idempotent_reuse"]
    assert len(generation.calls) == 1 and b"final_clip" not in generation.calls[0].content


async def test_explicit_ambience_is_local_edit_metadata_with_the_legacy_request_identity(generation):
    from video import jobs

    ctx = await _context()
    silent = generation.args.model_copy(update={"no_speech": True})
    first = await vp.execute_generate(silent, ctx)
    job = await jobs.owned_job(first.metadata["job_id"], ctx, "segment")
    assert job.request_data["no_speech"] is True
    await _complete(first, ctx)
    plain = generation.args.model_copy(update={"idempotency_key": "second:take1:shot1"})
    second = await vp.execute_generate(plain, ctx)
    ordinary = await jobs.owned_job(second.metadata["job_id"], ctx, "segment")
    assert "no_speech" not in ordinary.request_data
    assert job.request_hash == ordinary.request_hash and job.prompt_hash == ordinary.prompt_hash
    assert generation.calls[0].content == generation.calls[1].content

    # A deployed caller retrying an older key cannot retroactively invent an editorial policy.
    reused = await vp.execute_generate(plain.model_copy(update={"no_speech": True}), ctx)
    assert reused.metadata["job_id"] == ordinary.id
    assert len(generation.calls) == 2
    assert "no_speech" not in (await jobs.owned_job(ordinary.id, ctx, "segment")).request_data
