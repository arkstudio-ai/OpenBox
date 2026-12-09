"""Production regressions for concurrent paid images, terminal feedback and replay."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from agent.hooks import ToolHooks
from agent.tools.nested_runtime import NestedToolRuntime
from db.base import get_db_session
from db.models.external_effect import ExternalEffect
from db.models.file_asset import FileAsset
from db.models.message import Message
from db.models.notification import Notification
from db.models.part import Part
from tests.unit.test_image_gen import fenced_image_env, _seed_image_run, _effect_and_assets, _sdk_status_error
from image.tools.generate import ImageGenArgs, ProviderTarget, execute, image_gen_tool
from tool.framework.tool import tool_body_timeout


@pytest.fixture(autouse=True)
async def isolated_database(tmp_path, ensure_test_db):
    # Driver monitors and notification badge reads open concurrent sessions.
    # A file database keeps their transactions independent (unlike SQLite's
    # single shared in-memory connection), and isolates restart-scan fixtures.
    from db.base import Base, close_engine, init_engine
    await close_engine()
    engine = init_engine(f"sqlite+aiosqlite:///{tmp_path / 'image-qa.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield
    await close_engine()


@pytest.mark.parametrize("received,requested", [(2, 1), (1, 3)])
async def test_actual_outputs_are_saved_and_replay_never_resends_or_overcharges(
        fenced_image_env, monkeypatch, received, requested):
    user, lease, context = await _seed_image_run("image-count")
    calls, charges = [], []

    async def provider(*_args, **_kwargs):
        calls.append(1)
        return [b"\x89PNG\r\n\x1a\n" + bytes([i]) for i in range(received)]

    async def charge(**kw):
        charges.append(kw)

    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    monkeypatch.setattr("billing.media.settle_image", charge)
    try:
        args = ImageGenArgs(prompt="a dessert on white", n=requested, input_images=["source"])
        result = await execute(args, context("part-count"))
        assert len(result.metadata["asset_ids"]) == received
        assert result.metadata.get("error", False) == (received < requested)
        effects, states = await _effect_and_assets(user, result.metadata["asset_ids"])
        assert states == {"ready"}
        assert effects[0].state == ("failed" if received < requested else "succeeded")
        replay = await execute(args, context("part-count"))
        assert replay.metadata["asset_ids"] == result.metadata["asset_ids"]
        assert len(calls) == 1
        assert {c["key"] for c in charges} == {"image:part-count"}
        assert {c["count"] for c in charges} == {min(received, requested)}
        async with get_db_session() as db:
            assets = (await db.execute(select(FileAsset).where(FileAsset.user_id == user))).scalars().all()
        assert all(a.status in {"ready", "rejected"} for a in assets)
    finally:
        await lease.release(session_status="idle")


async def test_cancel_after_send_closes_assets_and_notifies_once_without_replay(fenced_image_env, monkeypatch):
    user, lease, context = await _seed_image_run("image-cancel")
    sent = asyncio.Event()
    calls = []

    async def provider(*_args, **_kwargs):
        calls.append(1)
        sent.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    ctx = context("part-cancel")
    from db.models.workspace import Workspace, WorkspaceMember
    from db.models.session import Session
    from db.models.project import Project
    async with get_db_session() as db:
        now = datetime.now(timezone.utc)
        workspace_id = f"ws-{user}"
        db.add(Workspace(id=workspace_id, name="Image QA", owner_user_id=user, created_at=now, updated_at=now))
        db.add(WorkspaceMember(workspace_id=workspace_id, user_id=user, role="owner", status="active", created_at=now, updated_at=now))
        await db.execute(update(Session).where(Session.id == ctx.session_id).values(workspace_id=workspace_id))
        await db.execute(update(Project).where(Project.id == ctx.project_id).values(workspace_id=workspace_id))
        await db.flush()
    ctx.workspace_id = workspace_id
    from notifications.store import can_receive
    async with get_db_session() as db:
        assert await can_receive(db, user, workspace_id, ctx.session_id)
    try:
        task = asyncio.create_task(execute(ImageGenArgs(prompt="a chair"), ctx))
        await asyncio.wait_for(sent.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with get_db_session() as db:
            assets = (await db.execute(select(FileAsset).where(FileAsset.user_id == user))).scalars().all()
        assert {a.status for a in assets} == {"outcome_unknown"}
        await execute(ImageGenArgs(prompt="a chair"), context("part-cancel"))
        effects, _ = await _effect_and_assets(user, [])
        assert effects[0].state == "outcome_unknown" and len(calls) == 1
        from agent.effect_ledger import recover_effect_once
        await lease.release(session_status="idle")
        assert await recover_effect_once(effects[0].id) == "manual_review"
        async with get_db_session() as db:
            notices = (await db.execute(select(Notification).where(Notification.user_id == user))).scalars().all()
            states = (await db.execute(select(FileAsset.status).where(FileAsset.user_id == user))).scalars().all()
        assert states == ["manual_review"]
        assert len(notices) == 1
    finally:
        if lease is not None:
            await lease.release(session_status="idle")


async def test_independent_images_overlap_and_replay_without_new_dispatch(fenced_image_env, monkeypatch):
    user, lease, context = await _seed_image_run("image-batch")
    ctx = context("part-batch")
    ctx._tool_execution_lookup = {"image_gen": image_gen_tool}
    ctx.available_tools = frozenset({"batch", "image_gen"})
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id=ctx.session_id, user_id=user,
                       role="assistant", created_at=datetime.now(timezone.utc)))
    hooks = ToolHooks(session_id=ctx.session_id, user_id=user)

    async def allow(*_args, **_kw):
        return None

    hooks.authorize_tool = allow
    progress, calls = [], []
    ctx._on_output = lambda text: _append(progress, text)
    active = peak = 0
    two_started = asyncio.Event()

    async def provider(_target, args, **kw):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active >= 2:
            two_started.set()
        try:
            calls.append(kw["ctx"].part_id)
            await asyncio.wait_for(two_started.wait(), 5)
            if args.prompt == "dessert 2":
                raise _sdk_status_error(403, "not available")
            return [b"\x89PNG\r\n\x1a\ndessert"]
        finally:
            active -= 1

    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    runtime = NestedToolRuntime(hooks, ctx)
    invocations = [("image_gen", {"prompt": f"dessert {i}"}) for i in range(7)]
    try:
        results = await runtime.execute_batch(invocations)
        assert len(results) == 7 and len(calls) == len(set(calls)) == 7
        assert 2 <= peak <= 10
        assert sum(bool(r.metadata.get("error")) for r in results) == 1
        assert "6 completed, 1 failed, 0 remaining" in progress[-1]
        async with get_db_session() as db:
            parts = (await db.execute(select(Part).where(Part.session_id == ctx.session_id))).scalars().all()
        assert len(parts) == 7 and all(p.data["status"] in {"completed", "error"} for p in parts)
        from agent.effect_ledger import EffectConflictError
        from tool.framework.batch import BatchArgs, execute as execute_batch

        monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", "1")
        replay = await runtime.execute_batch(invocations)
        assert [r.title for r in replay] == [r.title for r in results]
        assert [r.metadata.get("asset_ids") for r in replay] == [r.metadata.get("asset_ids") for r in results]
        ctx._nested_tool_runtime = runtime

        async def replay_with(*prompts):
            batch = [*invocations, *(("image_gen", {"prompt": prompt}) for prompt in prompts)]
            return await execute_batch(BatchArgs(invocations=[{"tool": name, "parameters": args}
                                                              for name, args in batch]), ctx)

        denied = await replay_with("extra A", "extra B")
        assert (denied.metadata["completed_count"], denied.metadata["failed_count"]) == (6, 3)
        assert len(calls) == 7
        allowed = await replay_with("extra A")
        assert (allowed.metadata["completed_count"], allowed.metadata["failed_count"]) == (7, 1)
        with pytest.raises(EffectConflictError):
            await runtime.execute_batch([("image_gen", {"prompt": "changed slot"}), *invocations[1:]])
        assert len(calls) == 8
    finally:
        await lease.release(session_status="idle")


async def _append(items, value):
    items.append(value)


async def test_process_caps_concurrent_image_calls_at_ten(monkeypatch):
    from light import example_gate
    from image.tools import generate as image_gen
    from image.batch_policy import image_batch_limit, image_batch_rejection
    from tool.framework.tool import ToolContext, ToolResult

    monkeypatch.delenv("IMAGE_BATCH_MAX_CALLS", raising=False)
    assert image_batch_limit() == 10 and image_batch_rejection(11) is not None
    all_slots, release = asyncio.Event(), asyncio.Event()
    active = peak = 0

    async def open_gate(*args, **kwargs):
        return None

    async def generate(args, ctx):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 10:
            all_slots.set()
        try:
            await release.wait()
            return ToolResult(title="Ready", output="", metadata={"asset_id": ctx.part_id})
        finally:
            active -= 1

    monkeypatch.setattr(example_gate, "before", open_gate)
    monkeypatch.setattr(image_gen, "_execute", generate)
    calls = [asyncio.create_task(execute(ImageGenArgs(prompt=f"frame {i}"),
             ToolContext(session_id=f"s{i % 2}", part_id=f"call{i}"))) for i in range(12)]
    try:
        await asyncio.wait_for(all_slots.wait(), 2)
        await asyncio.sleep(0)
        assert active == 10
    finally:
        release.set()
        results = await asyncio.gather(*calls)
    assert len(results) == 12 and peak == 10


def test_composite_deadline_covers_serial_image_budgets():
    from tool.framework.batch import batch_tool
    ctx = SimpleNamespace(_tool_execution_lookup={"image_gen": image_gen_tool})
    one = tool_body_timeout(image_gen_tool, {}, ctx)
    total = tool_body_timeout(batch_tool, {"invocations": [{"tool": "image_gen"}] * 7}, ctx)
    assert image_gen_tool.parallel_safe is True
    assert total > 7 * one > 600


async def test_generation_and_edits_share_batch_limit_before_any_provider_call(monkeypatch):
    from image.batch_policy import image_batch_limit
    from tool.framework.batch import BatchArgs, execute as batch
    from tool.framework.tool import ToolContext
    monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", "3")
    assert image_batch_limit() == 3
    class Dispatcher:
        async def execute_batch(self, _invocations):
            pytest.fail("An over-limit batch reached dispatch")
    ctx = ToolContext(_tool_execution_lookup={"image_gen": image_gen_tool}, _nested_tool_runtime=Dispatcher())
    result = await batch(BatchArgs(invocations=[
        {"tool": "image_gen", "parameters": {"prompt": "generate"}},
        *[{"tool": "image_gen", "parameters": {"prompt": "edit", "input_images": ["source"]}}] * 3,
    ]), ctx)
    assert result.metadata["failure_code"] == "image_batch_limit_exceeded"
    assert result.metadata["max_batch_calls"] == 3


@pytest.mark.parametrize("uninstalled", [False, True], ids=["empty-kernel", "uninstalled-kernel"])
@pytest.mark.parametrize("explicit", [False, True], ids=["registry-tool", "bound-tool"])
async def test_standalone_image_batch_cannot_bypass_the_bound_tool_limit(monkeypatch, uninstalled, explicit):
    from agent.extensions import _UNINSTALLED, use
    from tool.framework import registry
    from tool.framework.batch import BatchArgs, execute as batch
    from tool.framework.tool import ToolContext, ToolResult

    monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", "1")
    # A frozen binding has priority even if the global registry no longer contains its executor.
    monkeypatch.setattr(registry, "_tools", {} if explicit else {"image_gen": image_gen_tool})
    lookup = {"frozen_alias": image_gen_tool} if explicit else None
    name = "frozen_alias" if explicit else "image_gen"
    class Dispatcher:
        async def execute_batch(self, invocations):
            assert len(invocations) == 1
            return [ToolResult(title="accepted")]

    with use(_UNINSTALLED if uninstalled else None):
        ctx = ToolContext(_nested_tool_runtime=Dispatcher(), _tool_execution_lookup=lookup)
        pair = [{"tool": name, "parameters": {"prompt": "frame"}}] * 2
        rejected = await batch(BatchArgs(invocations=pair), ctx)
        assert rejected.metadata["requested_calls"] == 2
        assert rejected.metadata["failure_code"] == "image_batch_limit_exceeded"
        allowed = await batch(BatchArgs(invocations=pair[:1]), ctx)
        assert allowed.metadata["completed_count"] == 1


def test_native_calls_and_multiple_batches_share_the_same_limit(monkeypatch):
    from tool.framework.batch import batch_tool, check_response_batch
    lookup = {"image_gen": image_gen_tool, "batch": batch_tool}
    monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", "5")
    calls = [("image_gen", {}), ("batch", {"invocations": [{"tool": "image_gen"}] * 5})]
    assert check_response_batch(calls, lookup)[0].metadata["requested_calls"] == 6
    assert check_response_batch(calls[1:], lookup) == (None, {})


@pytest.mark.parametrize(("configured", "limit"), [("3", 3), ("25", 10)])
def test_advertised_image_limits_match_response_admission(monkeypatch, configured, limit):
    from agent.extensions import catalog_tools
    from agent.model.tool_payload import build_tool_definitions
    from light import production_form
    from tool.framework.batch import check_response_batch

    monkeypatch.setenv("IMAGE_BATCH_MAX_CALLS", configured)
    lookup = {tool.id: tool for tool in catalog_tools() if tool.id in {"image_gen", "batch"}}
    definitions = {item["name"]: item["description"] for item in build_tool_definitions(lookup, "responses")}
    assert f"up to {limit} calls)" in definitions["image_gen"]
    assert f"up to {limit} calls per response)" in definitions["batch"]
    form = production_form.initial_form("video", "", "")
    assert f"up to {limit} image_gen calls" in production_form.render_prompt("video", form, "test", [])
    form["template_recipe"] = {"title": "Frame test"}
    assert f"每批最多 {limit} 个 image_gen" in production_form.edition_instruction(form, "render")

    aliases = {"provider_batch": "batch", "provider_image": "image_gen"}
    calls = [("provider_image", {}), ("provider_image", {"action": "models"}),
             ("provider_batch", {"invocations": [{"tool": "provider_image"}] * (limit - 1)
                                + [{"tool": "provider_image", "parameters": {"action": "validate"}}]})]
    assert check_response_batch(calls, lookup, aliases) == (None, {})
    rejected, _ = check_response_batch([*calls, ("provider_image", {"input_images": ["edit"]})], lookup, aliases)
    assert rejected.metadata["max_batch_calls"] == limit
    assert rejected.metadata["requested_calls"] == limit + 1


async def test_provider_deadline_leaves_time_for_terminal_cleanup(fenced_image_env, monkeypatch):
    user, lease, context = await _seed_image_run("image-deadline")
    target, settings = fenced_image_env._configured_target()
    monkeypatch.setattr(fenced_image_env, "_configured_target", lambda: (
        ProviderTarget(target.provider, target.model, target.api_key, target.base_url, 0.02), settings))

    async def provider(*_args, **_kw):
        await asyncio.Event().wait()

    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    try:
        result = await asyncio.wait_for(execute(ImageGenArgs(prompt="a lamp"), context("part-deadline")), 2)
        assert result.metadata["do_not_retry"] and result.metadata["outcome_unknown"]
        _, states = await _effect_and_assets(user, result.metadata["asset_ids"])
        assert states == {"outcome_unknown"}
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("storage", ["ready", "partial", "tampered", "unavailable", "missing", "exhausted", "no_part", "legacy_no_part"])
async def test_recovery_uses_owned_uploaded_bytes_and_the_original_billing_key(
        fenced_image_env, monkeypatch, storage):
    from agent.effect_ledger import recover_effect_once
    import core.oss
    user, lease, context = await _seed_image_run("image-upload")
    data = b"\x89PNG\r\n\x1a\nretained"
    sent, uploaded, charged = [], {}, []

    reads = []

    class Oss:
        async def get_object(self, key, **_kw):
            reads.append(key)
            if storage == "exhausted" or (storage == "unavailable" and len(reads) == 1):
                raise core.oss.OssError(503, "ServiceUnavailable")
            if storage == "missing":
                raise FileNotFoundError(key)
            return b"wrong digest" if storage == "tampered" else uploaded[key]

    async def provider(*_args, **_kw):
        sent.append(1)
        return [data]

    async def interrupted(_ctx, _oss, _data, *_args, reserved_asset):
        uploaded[reserved_asset.oss_key] = _data
        raise asyncio.CancelledError()

    async def charge(**kw):
        charged.append(kw)

    monkeypatch.setattr(core.oss, "get_oss", Oss)
    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    monkeypatch.setattr(fenced_image_env, "_store_output", interrupted)
    monkeypatch.setattr("billing.media.settle_image", charge)
    try:
        with pytest.raises(asyncio.CancelledError):
            await execute(ImageGenArgs(prompt="a red mug", n=2 if storage == "partial" else 1), context("" if storage.endswith("no_part") else "part-upload"))
        effects, _ = await _effect_and_assets(user, [])
    finally:
        await lease.release(session_status="idle")
    effect_id = effects[0].id
    expected_key = "image:part-upload"
    if storage.endswith("no_part"):
        expected_key = "image:" + effects[0].safe_context["asset_ids"][0]
        assert effects[0].safe_context["billing_key"] == expected_key
    if storage == "legacy_no_part":
        async with get_db_session() as db:
            row = await db.get(ExternalEffect, effect_id)
            row.safe_context = {**row.safe_context, "billing_key": "image:"}
    if storage == "exhausted":
        from agent.effect_ledger import MAX_RECONCILE_ATTEMPTS
        async with get_db_session() as db:
            await db.execute(update(ExternalEffect).where(ExternalEffect.id == effect_id)
                             .values(reconcile_count=MAX_RECONCILE_ATTEMPTS - 1))
    if storage == "unavailable":
        assert await recover_effect_once(effect_id) == "deferred"
        assert not charged
        async with get_db_session() as db:
            assert await db.scalar(select(FileAsset.status).where(FileAsset.user_id == user)) != "manual_review"
            await db.execute(update(ExternalEffect).where(ExternalEffect.id == effect_id).values(reconcile_after=None))
    recovered = storage in {"ready", "partial", "unavailable", "no_part", "legacy_no_part"}
    assert await recover_effect_once(effect_id) == ("reconciled" if recovered else "manual_review")
    async with get_db_session() as db:
        states = (await db.execute(select(FileAsset.status).where(FileAsset.user_id == user))).scalars().all()
        if storage == "partial":
            effect = await db.get(ExternalEffect, effect_id)
            assert effect.state == "failed"
            assert effect.projection == {"asset_ids": effect.provider_receipt["asset_ids"], "output_count": 1}
    assert sorted(states) == (["ready", "rejected"] if storage == "partial"
                              else ["ready" if recovered else "manual_review"])
    assert len(sent) == 1
    assert [c["key"] for c in charged] == ([expected_key] if recovered else [])


@pytest.mark.parametrize("refused", [True, False], ids=["denied", "suspended"])
async def test_later_preflight_precedes_every_paid_dispatch(fenced_image_env, monkeypatch, refused):
    from assistant.scheduling import TaskHold, TaskSchedulingHeld
    from tool.framework.tool import ToolResult

    user, lease, context = await _seed_image_run("batch-preflight")
    ctx = context("parent")
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id=ctx.session_id, user_id=user,
                       role="assistant", created_at=datetime.now(timezone.utc)))
    ctx._tool_execution_lookup = {"image_gen": image_gen_tool}
    hooks = ToolHooks(ctx.session_id, user)
    called = []

    async def authorize(_name, args, **_kw):
        if args["prompt"] == "second":
            if refused:
                return ToolResult(title="Permission denied", output="denied", metadata={"blocked": True})
            raise TaskSchedulingHeld(TaskHold("task", "paused", 1))

    async def provider(*_args, **_kw):
        called.append(1)
        return [b"unreachable"]

    hooks.authorize_tool = authorize
    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    runtime = NestedToolRuntime(hooks, ctx)
    try:
        invocation = runtime.execute_batch([("image_gen", {"prompt": p}) for p in ("first", "second")])
        if refused:
            results = await invocation
            assert [r.title for r in results] == ["Batch not authorized", "Permission denied"]
        else:
            with pytest.raises(TaskSchedulingHeld):
                await invocation
        assert called == []
        effects, _ = await _effect_and_assets(user, [])
        assert effects == []
    finally:
        await lease.release(session_status="idle")


async def test_interrupted_batch_preserves_out_of_order_paid_receipt_and_new_slot_does_not_recharge(
        fenced_image_env, monkeypatch):
    from assistant.scheduling import TaskHold, TaskSchedulingHeld

    user, lease, context = await _seed_image_run("batch-side-effect")
    ctx = context("parent")
    async with get_db_session() as db:
        db.add(Message(id=ctx.message_id, session_id=ctx.session_id, user_id=user,
                       role="assistant", created_at=datetime.now(timezone.utc)))
    ctx._tool_execution_lookup = {"image_gen": image_gen_tool}
    hooks = ToolHooks(ctx.session_id, user)
    done = asyncio.Event()
    waiting = asyncio.Event()
    canceled = asyncio.Event()
    calls, charges = [], []

    async def allow(*_args, **_kw):
        return None

    async def provider(*_args, **kwargs):
        calls.append(kwargs["ctx"].part_id)
        return [b"\x89PNG\r\n\x1a\nasset"]

    async def charge(**kw):
        charges.append(kw["key"])

    hooks.authorize_tool = allow
    dispatch = hooks.dispatch_execute

    async def dispatch_child(prepared):
        prompt = prepared.args["prompt"]
        if prompt == "wait":
            async def wait_body(_args, _ctx):
                waiting.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    canceled.set()
            prepared.execute_fn = wait_body
        elif prompt == "hold":
            async def hold_body(_args, _ctx):
                await waiting.wait()
                await done.wait()
                raise TaskSchedulingHeld(TaskHold("task", "paused", 1))
            prepared.execute_fn = hold_body
        outcome = await dispatch(prepared)
        if prompt == "a red chair":
            done.set()
        return outcome

    monkeypatch.setattr(hooks, "dispatch_execute", dispatch_child)
    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    monkeypatch.setattr("billing.media.settle_image", charge)
    runtime = NestedToolRuntime(hooks, ctx)
    invocations = [("image_gen", {"prompt": p}) for p in ("wait", "a red chair", "hold")]
    try:
        with pytest.raises(TaskSchedulingHeld):
            await asyncio.wait_for(runtime.execute_batch(invocations), 8)
        assert canceled.is_set()
        async with get_db_session() as db:
            parts = {p.data["input"]["prompt"]: p.data for p in (await db.scalars(
                select(Part).where(Part.session_id == ctx.session_id))).all()}
        assert parts["wait"]["metadata"]["outcome_unknown"]
        assert parts["wait"]["metadata"]["do_not_retry"]
        saved = parts["a red chair"]
        assert saved["status"] == "completed" and saved["metadata"]["asset_ids"]
        replay = await runtime.execute_batch(invocations)
        assert replay[1].metadata["asset_ids"] == saved["metadata"]["asset_ids"]
        fresh_slot = await execute(ImageGenArgs(prompt="a red chair"), context("model-retry"))
        assert fresh_slot.metadata["asset_ids"] == saved["metadata"]["asset_ids"]
        assert len(calls) == 1
        assert charges == [f"image:{calls[0]}"]
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("count,legacy", [(1, False), (2, False), (2, True)])
async def test_same_input_survives_fence_loss_after_payment_but_new_human_input_can_pay(
        fenced_image_env, monkeypatch, count, legacy):
    from dataclasses import replace
    from agent.driver import reserve_run
    from agent.run_fence import LeaseLostError
    from session.session import create_assistant_message, create_user_message

    user, first, context = await _seed_image_run("batch-takeover")
    ctx = context("parent")
    trigger = await create_user_message(ctx.session_id, "make a chair", user_id=user, run_fence=ctx.run_fence, bind_trigger=True)
    followup = await create_user_message(ctx.session_id, "use a red chair", user_id=user, run_fence=ctx.run_fence,
                                         origin="human", origin_ref={"actor_user_id": user})
    answer = await create_assistant_message(ctx.session_id, followup.id, user_id=user, run_fence=ctx.run_fence)
    ctx.message_id = answer.id
    ctx._tool_execution_lookup = {"image_gen": image_gen_tool}
    hooks = ToolHooks(ctx.session_id, user)
    charges, sends = [], []

    async def allow(*_args, **_kw):
        return None

    async def charge(**kw):
        charges.append(kw["key"])

    async def provider(*_args, **kw):
        sends.append(kw["ctx"].part_id)
        return [b"\x89PNG\r\n\x1a\nchair"]

    args = ImageGenArgs(prompt="chair", n=count)
    second = None
    dispatch = hooks.dispatch_execute

    async def revoke(prepared):
        nonlocal second
        await dispatch(prepared)  # Provider and billing succeeded before ordered Part commit.
        await first.release(session_status="idle")
        second = await reserve_run(ctx.session_id, user, trigger_message_id=followup.id)
        await first.assert_current()

    hooks.authorize_tool = allow
    monkeypatch.setattr(hooks, "dispatch_execute", revoke)
    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    monkeypatch.setattr("billing.media.settle_image", charge)
    try:
        with pytest.raises(LeaseLostError):
            await NestedToolRuntime(hooks, ctx).execute_batch([("image_gen", {"prompt": "chair", "n": count})])
        async with get_db_session() as db:
            old = await db.get(Part, sends[0])
            assert old.data["status"] == "running" and not (old.data.get("metadata") or {}).get("interrupted_batch")
            if legacy:
                await db.execute(update(ExternalEffect).where(ExternalEffect.tenant_id == user).values(projection=None))
        resumed = replace(ctx, part_id="new-model-part", run_id=second.run_id, run_generation=second.generation,
                          _assert_current=second.assert_current)
        answer = await create_assistant_message(ctx.session_id, followup.id, user_id=user, run_fence=resumed.run_fence)
        resumed.message_id = answer.id
        retried = await execute(args, resumed)
        async with get_db_session() as db:
            ready = list(await db.scalars(select(FileAsset.id).where(
                FileAsset.user_id == user, FileAsset.status == "ready")))
        assert len(ready) == 1 and retried.metadata["asset_ids"] == ready
        if count == 2:
            assert retried.metadata["error"] and retried.metadata["do_not_retry"]
            assert "Delivered 1 of 2" in retried.output
        assert len(sends) == len(charges) == 1
        # Inbox guidance and an actual human follow-up can share the same logical turn.
        from session.session import _insert_user_message_locked
        for origin, expected_charges in [("system_recovery", 1), ("human", 2)]:
            async with get_db_session() as db:
                steer = await _insert_user_message_locked(db, session_id=ctx.session_id, user_id=user,
                    text="continue" if origin == "system_recovery" else "make another identical chair",
                    agent="build", model=None, synthetic=origin != "human", variant=None, client_message_id=None,
                    output_format=None, origin=origin, origin_ref={"actor_user_id": user} if origin == "human" else {},
                    run_fence=resumed.run_fence, logical_turn_id=trigger.id)
            step = await create_assistant_message(ctx.session_id, steer.id, user_id=user, run_fence=resumed.run_fence)
            reply = await execute(args, replace(resumed, part_id="steer-" + origin, message_id=step.id))
            assert len(sends) == len(charges) == expected_charges
            assert (reply.metadata["asset_ids"] == retried.metadata["asset_ids"]) == (origin == "system_recovery")
        await second.release(session_status="idle")
        third = await reserve_run(ctx.session_id, user)
        try:
            fresh = replace(ctx, part_id="explicit-new-take", run_id=third.run_id, run_generation=third.generation,
                            _assert_current=third.assert_current)
            new_input = await create_user_message(ctx.session_id, "one more chair", user_id=user, run_fence=fresh.run_fence, bind_trigger=True)
            answer = await create_assistant_message(ctx.session_id, new_input.id, user_id=user, run_fence=fresh.run_fence)
            fresh.message_id = answer.id
            result = await execute(args, fresh)
            assert result.metadata["asset_ids"] != retried.metadata["asset_ids"]
            assert len(sends) == len(charges) == 3
        finally:
            await third.release(session_status="idle")
    finally:
        if second is not None:
            await second.release(session_status="idle")
        await first.release(session_status="idle")


@pytest.mark.parametrize("limiting", ["balance", "session_cap"])
async def test_image_quote_admits_once_against_in_flight_spend(fenced_image_env, monkeypatch, limiting):
    from billing import credit_cap, media
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance
    from db.models.billing import ImageChargeReservation, UsageEvent
    from decimal import Decimal

    user, lease, context = await _seed_image_run("image-room")
    ctx = context("quoted")
    price = media.quote_image("gpt-image-2", 2).credits
    monkeypatch.setenv("BILLING_MODE", "enforce")
    async with get_db_session() as db:
        account = await lock_balance(db, ctx.workspace_id)
        await ensure_period_allowance(db, account)
        account.balance = price if limiting == "balance" else price * 4
    if limiting == "session_cap":
        from billing.denomination import video_ratio
        await credit_cap.set_cap(ctx.session_id, price / video_ratio())
    accepted, release = asyncio.Event(), asyncio.Event()
    sends = []
    async def provider(*args, **kwargs):
        sends.append(1)
        accepted.set()
        await release.wait()
        return [b"png 1", b"png 2"]
    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    first = asyncio.create_task(execute(ImageGenArgs(prompt="chair", n=2), ctx))
    try:
        await asyncio.wait_for(accepted.wait(), 5)
        refused = await asyncio.wait_for(execute(ImageGenArgs(prompt="another chair"), context("different-quote")), 5)
        assert refused.metadata["failure_code"] == ("INSUFFICIENT_CREDITS" if limiting == "balance" else credit_cap.CODE)
        async with get_db_session() as db:
            assert await media.workspace_in_flight(db, ctx.workspace_id) == price
        release.set()
        result = await first
        assert len(result.metadata["asset_ids"]) == 2 and len(sends) == 1
        async with get_db_session() as db:
            assert await db.get(ImageChargeReservation, "image:quoted") is None
            assert await media.workspace_in_flight(db, ctx.workspace_id) == Decimal(0)
            event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == "image:quoted"))
            assert event.credits == price and event.status == "charged"
    finally:
        release.set()
        await asyncio.gather(first, return_exceptions=True)
        await lease.release(session_status="idle")


async def test_image_charge_recovery_settles_only_delivered_outputs_once(fenced_image_env, monkeypatch):
    from billing import media
    from billing.image_charges import ImageChargeRecovery
    from db.models.billing import ImageChargeReservation, UsageEvent
    from datetime import timedelta
    from unittest.mock import AsyncMock
    user, lease, context = await _seed_image_run("image-settlement")
    ctx = context("settlement")
    real = media.settle_image
    send = AsyncMock(return_value=[b"one image"])
    monkeypatch.setattr(fenced_image_env, "_call_provider", send)
    monkeypatch.setattr(media, "settle_image", AsyncMock(side_effect=RuntimeError("temporary outage")))
    try:
        result = await execute(ImageGenArgs(prompt="chair", n=2), ctx)
        assert len(result.metadata["asset_ids"]) == 1
        async with get_db_session() as db:
            hold = await db.get(ImageChargeReservation, "image:settlement")
            assert len(hold.asset_ids) == 2
            hold.check_after = datetime.now(timezone.utc) - timedelta(seconds=1)
        monkeypatch.setattr(media, "settle_image", real)
        assert await ImageChargeRecovery().recover() == 1
        assert await ImageChargeRecovery().recover() == 0
        async with get_db_session() as db:
            event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == "image:settlement"))
            assert event.tokens["images"] == 1 and event.credits == media.quote_image("gpt-image-2", 1).credits
        assert send.await_count == 1
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("nested", [False, True], ids=["native", "completed-batch"])
async def test_retry_reuses_unknown_receipt_until_a_new_human_input(fenced_image_env, monkeypatch, nested):
    from models.message import ToolPartData
    from session.session import create_assistant_message, create_user_message, save_part
    from unittest.mock import AsyncMock
    import httpx
    user, lease, context = await _seed_image_run("native-image")
    ctx = context("initial")
    request = ImageGenArgs(prompt="a chair")
    provider = AsyncMock(side_effect=httpx.ReadTimeout("timeout after submit"))
    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    try:
        human = await create_user_message(ctx.session_id, "draw", user_id=user, run_fence=ctx.run_fence, bind_trigger=True)
        msg = await create_assistant_message(ctx.session_id, human.id, user_id=user, run_fence=ctx.run_fence)
        ctx.message_id = msg.id
        if nested:
            ctx._tool_execution_lookup = {"image_gen": image_gen_tool}
            ctx.available_tools = frozenset({"batch", "image_gen"})
            hooks = ToolHooks(ctx.session_id, user)
            hooks.authorize_tool = AsyncMock(return_value=None)
            first, = await NestedToolRuntime(hooks, ctx).execute_batch([("image_gen", {"prompt": request.prompt})])
            assert first.metadata["outcome_unknown"]
        else:
            await save_part(ToolPartData(tool="image_gen", id=ctx.part_id, canonical_tool_id="image_gen",
                wire_tool_name="image_gen", provider_binding_digest="a"*64, provider_dialect="responses",
                stream_seq=1, call_id="one", input={"prompt": request.prompt}, session_id=ctx.session_id, message_id=msg.id),
                is_new=True, user_id=user, run_fence=ctx.run_fence)
            assert (await execute(request, ctx)).metadata["outcome_unknown"]
        msg = await create_assistant_message(ctx.session_id, human.id, user_id=user, run_fence=ctx.run_fence)
        ctx.message_id, ctx.part_id = msg.id, "retry"
        receipt = await execute(request.model_copy(update={"filename": "retry-name.png"}), ctx)
        assert receipt.metadata["do_not_retry"] and provider.await_count == 1
        human = await create_user_message(ctx.session_id, "a fresh take", user_id=user, run_fence=ctx.run_fence,
                                         origin="human", origin_ref={"actor_user_id": user})
        msg = await create_assistant_message(ctx.session_id, human.id, user_id=user, run_fence=ctx.run_fence)
        ctx.message_id, ctx.part_id = msg.id, "new"
        await execute(request, ctx)
        assert provider.await_count == 2
    finally:
        await lease.release(session_status="idle")


async def test_seedream_unknown_outcome_settles_at_its_reserved_tier_on_reconcile(fenced_image_env, monkeypatch):
    """The effect records the price tier at submit, so reconcile settles the hold instead of conflicting."""
    from decimal import Decimal

    import core.oss
    from agent.effect_ledger import recover_effect_once
    from billing import media
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance
    from db.models.billing import ImageChargeReservation, UsageEvent

    model = "doubao-seedream-5-0-pro-260628"
    settings = SimpleNamespace(default_size="auto", default_quality="medium", output_format="png", dedupe=False)
    target = ProviderTarget("volcengine", model, "secret", "https://ark.test/api/v3", 60)
    monkeypatch.setattr(fenced_image_env, "_configured_target", lambda: (target, settings))
    monkeypatch.setenv("BILLING_MODE", "enforce")
    user, lease, context = await _seed_image_run("seedream-tier")
    ctx = context("part-seedream")
    async with get_db_session() as db:
        account = await lock_balance(db, ctx.workspace_id)
        await ensure_period_allowance(db, account)
        account.balance = Decimal(100000)
    data, uploaded = b"\x89PNG\r\n\x1a\nseedream", {}

    class Oss:
        async def get_object(self, key, **_kw):
            return uploaded[key]

    async def provider(*_args, **_kwargs):
        return [data]

    async def interrupted(_ctx, _oss, payload, *_args, reserved_asset):
        uploaded[reserved_asset.oss_key] = payload
        raise asyncio.CancelledError()

    monkeypatch.setattr(core.oss, "get_oss", Oss)
    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    monkeypatch.setattr(fenced_image_env, "_store_output", interrupted)
    try:
        with pytest.raises(asyncio.CancelledError):
            await execute(ImageGenArgs(prompt="a poster", size="1024x1536"), ctx)
        [effect], _ = await _effect_and_assets(user, [])
    finally:
        await lease.release(session_status="idle")
    async with get_db_session() as db:
        assert (await db.get(ImageChargeReservation, "image:part-seedream")).tier == "1k"

    assert await recover_effect_once(effect.id) == "reconciled"
    async with get_db_session() as db:
        event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == "image:part-seedream"))
        assert (event.status, event.credits) == ("charged", media.quote_image(model, 1, tier="1k").credits)
        assert await db.get(ImageChargeReservation, "image:part-seedream") is None


async def test_a_partly_delivered_call_charges_its_delivered_images_and_releases_the_rest(fenced_image_env, monkeypatch):
    """The second upload fails, reconcile hands it to manual review, recovery charges only the first."""
    from datetime import timedelta
    from decimal import Decimal

    from agent.effect_ledger import recover_effect_once
    from billing import media
    from billing.image_charges import ImageChargeRecovery
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance
    from db.models.billing import ImageChargeReservation, UsageEvent

    monkeypatch.setenv("BILLING_MODE", "enforce")
    user, lease, context = await _seed_image_run("image-partial")
    ctx = context("part-partial")
    async with get_db_session() as db:
        account = await lock_balance(db, ctx.workspace_id)
        await ensure_period_allowance(db, account)
        account.balance = Decimal(100000)
    stored = fenced_image_env._store_output

    async def second_upload_fails(*args, reserved_asset, **kwargs):
        if args[7] == 2:  # the output's index
            raise RuntimeError("OSS write failed")
        return await stored(*args, reserved_asset=reserved_asset, **kwargs)

    async def provider(*_args, **_kwargs):
        return [b"\x89PNG\r\n\x1a\none", b"\x89PNG\r\n\x1a\ntwo"]

    monkeypatch.setattr(fenced_image_env, "_call_provider", provider)
    monkeypatch.setattr(fenced_image_env, "_store_output", second_upload_fails)
    try:
        result = await execute(ImageGenArgs(prompt="two chairs", n=2), ctx)
        assert result.metadata["failure_code"] == "image_delivery_failed"
        [effect], _ = await _effect_and_assets(user, [])
    finally:
        await lease.release(session_status="idle")
    assert await recover_effect_once(effect.id) == "manual_review"
    async with get_db_session() as db:
        statuses = (await db.execute(select(FileAsset.status).where(FileAsset.user_id == user))).scalars().all()
        assert sorted(statuses) == ["manual_review", "ready"]
        hold = await db.get(ImageChargeReservation, "image:part-partial")
        hold.check_after = datetime.now(timezone.utc) - timedelta(seconds=1)

    assert await ImageChargeRecovery().recover() == 1
    assert await ImageChargeRecovery().recover() == 0
    async with get_db_session() as db:
        event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == "image:part-partial"))
        assert (event.status, event.tokens["images"]) == ("charged", 1)
        assert event.credits == media.quote_image("gpt-image-2", 1).credits
        assert await db.get(ImageChargeReservation, "image:part-partial") is None
        assert await media.workspace_in_flight(db, ctx.workspace_id) == 0


@pytest.mark.parametrize("unresolved", ["transfer_failed", "outcome_unknown"])
async def test_an_unresolved_output_holds_credits_only_until_the_hold_window(fenced_image_env, monkeypatch, unresolved):
    """No reconcile settles the second output: within HOLD_WINDOW the hold counts, after it the first is charged."""
    from datetime import timedelta
    from decimal import Decimal

    from billing import credit_cap, media
    from billing.denomination import video_ratio
    from billing.image_charges import ImageChargeRecovery
    from db.models.billing import ImageChargeReservation, UsageEvent

    monkeypatch.setenv("BILLING_MODE", "enforce")
    user, lease, context = await _seed_image_run(f"image-{unresolved}")
    await lease.release(session_status="idle")
    ctx = context("part-unresolved")
    price = media.quote_image("gpt-image-2", 2)
    await credit_cap.set_cap(ctx.session_id, Decimal(1000))
    now = datetime.now(timezone.utc)
    ids = [f"{unresolved}-1", f"{unresolved}-2"]
    async with get_db_session() as db:
        for asset_id, status in zip(ids, ("ready", unresolved)):
            db.add(FileAsset(id=asset_id, user_id=user, workspace_id=ctx.workspace_id, session_id=ctx.session_id,
                             name=f"{asset_id}.png", mime="image/png", size=100 if status == "ready" else 0,
                             oss_key=f"assets/{user}/{asset_id}/{asset_id}.png", status=status, created_at=now))
        db.add(ImageChargeReservation(
            key="image:part-unresolved", workspace_id=ctx.workspace_id, user_id=user, session_id=ctx.session_id,
            first_asset_id=ids[0], asset_ids=ids, model="gpt-image-2", tier=None, credits=price.credits,
            credits_per_cny=video_ratio(), price={"model_id": price.model_id, "tier": price.tier,
                                                  "snapshot": price.snapshot, "cost": None},
            created_at=now - timedelta(minutes=5), check_after=now - timedelta(minutes=1)))

    assert await ImageChargeRecovery().recover() == 0
    async with get_db_session() as db:
        assert await media.workspace_in_flight(db, ctx.workspace_id) == price.credits
        assert await db.get(ImageChargeReservation, "image:part-unresolved") is not None
    since = now - timedelta(hours=30)
    assert (await credit_cap.spent_breakdown(ctx.session_id, since))[1] == price.credits / video_ratio()

    async with get_db_session() as db:
        hold = await db.get(ImageChargeReservation, "image:part-unresolved")
        hold.created_at = now - media.HOLD_WINDOW - timedelta(hours=1)
        hold.check_after = now - timedelta(minutes=1)
    assert (await credit_cap.spent_breakdown(ctx.session_id, since))[1] == 0
    assert await ImageChargeRecovery().recover() == 1
    async with get_db_session() as db:
        event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == "image:part-unresolved"))
        assert (event.status, event.tokens["images"]) == ("charged", 1)
        assert event.credits == media.quote_image("gpt-image-2", 1).credits
        assert await db.get(ImageChargeReservation, "image:part-unresolved") is None
