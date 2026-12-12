"""Exercise the merchant confirmation, provider fan-out, retry and final card."""
import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import select

from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.media_template import MediaTemplateEdition
from db.models.part import Part
from db.models.session import Session
from db.models.video_job import VideoJob
from light import motion_assembly, motion_batch, motion_render, motion_soundtrack, motion_voice
from light.media_motion_spec import MotionSpec
from light.mode import LightError
from light.motion_soundtrack import SILENT_PERFORMANCE, Soundtrack
from question.question import QuestionSuspended
from session.session import create_assistant_message, create_user_message
from tests.unit.test_motion_render import _merchant_recording, motion  # noqa: F401
from tool import motion_adapt, video_production as video


async def _extend(motion, *, voice=False, soundtrack=False):
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, motion.pinned["id"])
        raw = edition.motion_spec
        second_key = "media-templates/motion/test/second-box.mp4"
        motion.objects.objects[second_key] = {"size": 500}
        prompt = raw["samples"][0]["prompt"]
        mapping = raw["samples"][0]["mapping"]
        sample = {**raw["samples"][0], "continuity": "Same person, apron and street.",
                  "segments": [{"prompt": prompt, "mapping": mapping},
                               {"prompt": prompt, "mapping": {"speech": mapping["speech"]}}]}
        if soundtrack:
            raw = {**raw, "use_original_soundtrack": True, "source": {**raw["source"], "soundtrack_start_sec": 3}}
        if voice:
            voice_key = "media-templates/motion/test/voice.wav"
            raw = {**raw, "voice_reference": {"key": voice_key, "mime": "audio/wav", "duration_sec": 5}}
            motion.objects.objects[voice_key] = {"size": 500}
        spec = MotionSpec.model_validate({
            **raw, "segments": [raw["segments"][0], {**raw["segments"][0], "whitebox_key": second_key, "has_audio": True}],
            "skeleton": [raw["skeleton"][0], {**raw["skeleton"][1], "segment": 1}], "samples": [sample],
        })
        edition.motion_spec, edition.video_spec = spec.model_dump(mode="json"), spec.video_spec()
        storefront = {**motion.pinned, "motion_spec": spec.public_spec(), "video_spec": spec.video_spec()}
        row = await db.get(Session, motion.ctx.session_id)
        row.light_production = {**motion.form, "media_template": storefront,
                                "run": {**motion.form["run"], "id": "batch-run"},
                                "motion_adaptation": {"revision": motion.form["revision"],
                                                      "edition_id": edition.id, "idea": "主题", "idea_id": "idea-id"}}
    return storefront


async def _offer(args, motion, monkeypatch, *, action="confirm"):
    ask = AsyncMock(side_effect=QuestionSuspended("confirmation"))
    monkeypatch.setattr(motion_adapt, "ask_card", ask)
    monkeypatch.setattr("core.ui_language.ui_language_for", AsyncMock(return_value="zh-CN"))
    with pytest.raises(QuestionSuspended):
        await motion_adapt.execute(motion_adapt.Args(action=action, **args), motion.ctx)
    return ask.await_args.kwargs


async def _answer(motion, offer):
    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id, with_for_update=True)
        answer = await motion_adapt._answer(db, row, SimpleNamespace(), offer["payload"], {"id": "generate"})
        assert answer["title"] == "已确认改编"


async def _children(motion):
    async with get_db_session() as db:
        return (await db.scalars(select(VideoJob).where(
            VideoJob.session_id == motion.ctx.session_id, VideoJob.kind == "segment",
        ).order_by(VideoJob.idempotency_key))).all()


async def _settle(job, state):
    async with get_db_session() as db:
        row = await db.get(VideoJob, job.id)
        row.status, row.completed_at = state, datetime.now(timezone.utc)
        row.result_data = {"completion_delivery_pending": True,
                           **({"motion_failure": "parameters"} if state == "failed" else {})}
        asset = await db.get(FileAsset, job.output_asset_id)
        asset.status, asset.size = ("ready", 500) if state == "completed" else ("failed", 0)


@pytest.mark.parametrize("soundtrack_mode", ["off", "mixed", "recovered", "timeout"])
async def test_batch_one_card_per_approval_retries_only_failed_segment(motion, monkeypatch, soundtrack_mode):
    soundtrack = soundtrack_mode != "off"
    fallback = soundtrack_mode == "timeout"
    retries = motion_soundtrack.MAX_MIX_FAILURES - 1 if fallback else 1 if soundtrack_mode == "recovered" else 0
    monkeypatch.setattr(motion.objects, "head_object_info", motion.objects.head, raising=False)
    monkeypatch.setattr(motion_voice, "get_oss", lambda: motion.objects)
    pin = await _extend(motion, voice=not soundtrack, soundtrack=soundtrack)
    draft = {
        "continuity": "Same baker wearing a green apron in the same street.",
        "hero_image_id": motion.assets["hero"], "product_image_id": motion.assets["product"],
        "segments": [
            {"shot": 1, "prompt": "The baker runs around a corner. (S1) says <d>[Chinese] 来了</d>",
             "mapping": {"speech": "baker", "ending": "corner"}, "spoken_lines": [{"speaker": "hero", "text": "来了"}]},
            {"shot": 2, "prompt": "The baker turns toward the camera.", "mapping": {"speech": "baker"}, "no_speech": True},
        ],
    }
    if soundtrack:
        draft["segments"][0].update(prompt="The baker runs around a corner.", no_speech=True, spoken_lines=[])
        own = await _merchant_recording(motion)
        async with get_db_session() as db:
            session = await db.get(Session, motion.ctx.session_id)
            session.light_production = {**session.light_production, "asset_ids": [own]}
        with monkeypatch.context() as scoped:
            ensure = AsyncMock(side_effect=AssertionError("original soundtrack must reject before opening audio"))
            scoped.setattr(motion_voice, "ensure", ensure)
            conflict = await motion_adapt.execute(
                motion_adapt.Args(action="confirm", **draft), motion.ctx,
            )
            assert "只能选一项" in conflict.output
            ensure.assert_not_awaited()
        async with get_db_session() as db:
            session = await db.get(Session, motion.ctx.session_id)
            session.light_production = {**session.light_production, "asset_ids": []}
    offer = await _offer(draft, motion, monkeypatch)
    quote = await motion_render.quote(motion.ctx.session_id, pin, "768p", 2)
    total = quote.credits * 2
    assert total == Decimal(offer["payload"]["credits"]) > 0
    assert motion_adapt._display_credits(str(total)) in offer["question"]
    assert ("本次无对白" if soundtrack else "模板音色") in offer["question"]
    assert "asset_motion_voice_" not in repr(offer["payload"])
    first_request = offer["payload"]["request"]["takes"][0]["request"]
    if soundtrack:
        assert not any(asset["role"] == "reference_audio" for asset in first_request["input_assets"])
    else:
        assert first_request["input_assets"][-1]["asset_id"] == motion_voice.TEMPLATE_VOICE
    assert motion.provider.await_count == 0
    await _answer(motion, offer)

    command = video.VideoGenerateArgs(action="submit_motion")
    async with get_db_session() as db:
        concurrent = db.bind.dialect.name == "postgresql"
    if concurrent:
        first, repeated = await asyncio.gather(
            video.execute_generate(command, motion.ctx), video.execute_generate(command, motion.ctx),
        )
    else:
        first = await video.execute_generate(command, motion.ctx)
        repeated = await video.execute_generate(command, motion.ctx)
    assert first.metadata.get("job_id"), first.output
    assert repeated.metadata["job_id"] == first.metadata["job_id"]
    assert motion.provider.await_count == 2
    children = await _children(motion)
    assert len(children) == 2
    assert sum(Decimal(job.request_data["billing_quote"]["credits"]) for job in children) == total
    assert all(job.request_data["billing_quote"]["snapshot"]["inputs"]["video_seconds"] == 15 for job in children)
    request_prompts = [call.args[2]["content"][0]["text"] for call in motion.provider.await_args_list]
    assert all(draft["continuity"] in prompt for prompt in request_prompts)
    assert all((SILENT_PERFORMANCE in prompt) is soundtrack for prompt in request_prompts)
    assert all("motion_soundtrack" not in child.request_data for child in children)
    assert ["<Audio 1>" in prompt for prompt in request_prompts if "runs around" in prompt] == [not soundtrack]
    assert ["<Audio 1>" in prompt for prompt in request_prompts if "turns toward" in prompt] == [False]
    assert all(motion.original not in prompt and motion.conversion not in prompt for prompt in request_prompts)
    from light.media_motion_spec import WHITEBOX_AUDIO_GUIDANCE
    asserts = [WHITEBOX_AUDIO_GUIDANCE in prompt for prompt in request_prompts]
    assert asserts.count(True) == 1
    if not soundtrack:
        voice_id = children[0].request_data["input_asset_ids"][-1]
        assert voice_id.startswith("asset_motion_voice_") and "reference_audio" not in children[1].request_data["roles"]
        assert [key for key, _ in motion.objects.copies].count("media-templates/motion/test/voice.wav") == 1

    await _settle(children[0], "completed")
    assert await motion_batch.recovery_child(children[0]) is None
    from api.assets import _owned_asset
    from fastapi import HTTPException
    async with get_db_session() as db:
        with pytest.raises(HTTPException) as blocked:
            await _owned_asset(db, children[0].output_asset_id, motion.ctx.user_id, motion.ctx.workspace_id)
        assert blocked.value.status_code == 404
    invisible = await video.execute_generate(video.VideoGenerateArgs(action="status"), motion.ctx)
    assert children[0].output_asset_id not in invisible.output and children[0].id not in invisible.output
    attach = await video.execute_generate(video.VideoGenerateArgs(action="attach", job_id=children[0].id), motion.ctx)
    assert attach.metadata.get("error")
    parent_status = await video.execute_generate(video.VideoGenerateArgs(action="status", job_id=first.metadata["job_id"]), motion.ctx)
    assert parent_status.metadata["status"] == "in_progress"
    await _settle(children[1], "failed")
    wake = await motion_batch.recovery_child(children[0])
    assert wake.id == children[1].id
    await_command = video.VideoGenerateArgs(action="await_ready", job_id=first.metadata["job_id"])
    failed = await video.execute_generate(await_command, motion.ctx)
    assert failed.metadata["segments"][0]["shot"] == 2
    assert "服务拒绝" in failed.output
    same = await motion_adapt.execute(motion_adapt.Args(action="confirm", segments=[draft["segments"][1]]), motion.ctx)
    assert "先根据退回原因调整第 2 段" in same.output
    adjusted = {**draft["segments"][1], "prompt": "The baker steadies the tray."}
    if not soundtrack:
        adjusted.update(no_speech=False, prompt="The baker steadies the tray. (S1) says <d>[Chinese] 请坐</d>",
                        spoken_lines=[{"speaker": "hero", "text": "请坐"}])
    ready = await _offer({"segments": [adjusted]}, motion, monkeypatch)
    assert ("本次无对白" if soundtrack else "模板音色") in ready["question"]
    assert "asset_motion_voice_" not in repr(ready["payload"])
    assert Decimal(ready["payload"]["credits"]) == quote.credits
    await _answer(motion, ready)
    assert (await video.execute_generate(command, motion.ctx)).metadata["job_id"] == first.metadata["job_id"]
    assert motion.provider.await_count == 3
    old_first, old_second, retry = await _children(motion)
    assert (old_first.id, old_second.id) == (children[0].id, children[1].id)
    assert retry.idempotency_key.endswith(":motion:2:2")
    assert draft["continuity"] in motion.provider.await_args.args[2]["content"][0]["text"]
    if soundtrack:
        assert "reference_audio" not in retry.request_data["roles"]
    else:
        assert retry.request_data["input_asset_ids"][-1] == voice_id
    await _settle(retry, "completed")

    now = datetime.now(timezone.utc)
    asset = FileAsset(id=f"batch-final-{motion.ctx.session_id}", user_id=motion.ctx.user_id, workspace_id=motion.ctx.workspace_id,
                      session_id=motion.ctx.session_id, name="assembled.mp4", mime="video/mp4", oss_key="test/assembled.mp4",
                      size=500, status="ready", created_at=now)
    async with get_db_session() as db:
        db.add(asset)

    mix_started, finish_mix = asyncio.Event(), asyncio.Event()

    async def assemble_result(_ctx, _assets, **options):
        if retries:
            if assemble.await_count == 2:
                mix_started.set()
                await asyncio.wait_for(finish_mix.wait(), timeout=5)
            if fallback or assemble.await_count == 1:
                error = motion_soundtrack.SoundtrackError("soundtrack processing timed out")
                if not await options["on_soundtrack_failure"](error):
                    raise LightError("MOTION_ASSEMBLY_SOUNDTRACK", str(error), 503)
                asset.meta = {"soundtrack_fallback": True}
        return asset

    assemble = AsyncMock(side_effect=assemble_result)
    monkeypatch.setattr(motion_assembly, "assemble", assemble)
    human = await create_user_message(session_id=motion.ctx.session_id, text="生成", user_id=motion.ctx.user_id)
    assistant = await create_assistant_message(motion.ctx.session_id, human.id, model_id=None, agent="build",
                                               user_id=motion.ctx.user_id)
    motion.ctx.message_id = assistant.id
    if retries:
        interim = await video.execute_generate(await_command, motion.ctx)
        assert interim.metadata["still_running"]
        for failures in range(1, retries + 1):
            assert (await video.execute_generate(await_command, motion.ctx)).metadata["still_running"]
            await motion_batch.recover_soundtracks()
            assert not motion_batch._soundtrack_recoveries and assemble.await_count == failures
            async with get_db_session() as db:
                parent = await db.get(VideoJob, first.metadata["job_id"])
                processing = parent.result_data["soundtrack_processing"]
                assert processing["soundtrack_failures"] == failures and not processing["use_native"]
                assert not parent.output_asset_id and parent.status == "in_progress"
                now = datetime.now(timezone.utc)
                scheduled = datetime.fromisoformat(processing["next_retry_at"])
                assert scheduled - now > timedelta(seconds=motion_soundtrack.MIX_RETRY_DELAYS[failures - 1] - 10)
                parent.result_data = {**parent.result_data, "soundtrack_processing": {
                    **processing, "next_retry_at": (now - timedelta(seconds=1)).isoformat(),
                }}
            await motion_batch.recover_soundtracks()
            [background] = motion_batch._soundtrack_recoveries.values()
            if failures == 1:
                await asyncio.wait_for(mix_started.wait(), timeout=5)
                # A separate direct request uses the same database lease,
                # rather than the recovery task's in-process registry.
                assert (await video.execute_generate(await_command, motion.ctx)).metadata["still_running"]
                assert assemble.await_count == 2
                finish_mix.set()
            await background
    else:
        with monkeypatch.context() as patch:
            patch.setattr(video, "_attach_completed", AsyncMock(side_effect=RuntimeError("lost after assembly")))
            with pytest.raises(RuntimeError, match="lost after assembly"):
                await video.execute_generate(await_command, motion.ctx)
    async with get_db_session() as db:
        parent = await db.get(VideoJob, first.metadata["job_id"])
        assert parent.status == "completed" and parent.result_data["completion_delivery_pending"]
        assert parent.attached_message_id is None
    result = await video.execute_generate(await_command, motion.ctx)
    assert result.metadata["delivered_as"] == "final"
    assert bool(result.metadata.get("soundtrack_fallback")) is fallback
    assert assemble.await_args.args[1] == [old_first.output_asset_id, retry.output_asset_id]
    assert assemble.await_args.kwargs["duration"] == 30
    assert assemble.await_args.kwargs.get("soundtrack") == (Soundtrack(motion.original, 3) if soundtrack else None)
    assert (await video.execute_generate(await_command, motion.ctx)).metadata["asset_id"] == asset.id
    assert assemble.await_count == retries + 1
    assert motion.provider.await_count == 3
    async with get_db_session() as db:
        all_parts = await db.scalars(select(Part).where(Part.message_id == assistant.id))
        [card] = [part.data for part in all_parts if part.data.get("asset_id")]
        assert card["asset_id"] == asset.id and card["relation"]["role"] == "final"
        if fallback:
            assert "模型生成" in card["relation"]["caption"]

    from video import motion_dialogue

    read = AsyncMock(return_value=("音乐里的歌词" if soundtrack else "", "stub-asr", "stub-asr"))
    monkeypatch.setattr(motion_dialogue, "_read", read)
    assert await motion_dialogue.sweep() == (0 if soundtrack and not fallback else 1)
    assert await motion_dialogue.sweep() == 0
    if soundtrack and not fallback:
        read.assert_not_awaited()
    else:
        assert read.await_args.args[0].id == first.metadata["job_id"]
        assert read.await_args.args[1].id == asset.id
        if fallback:
            async with get_db_session() as db:
                parent = await db.get(VideoJob, first.metadata["job_id"])
                report = parent.result_data[motion_dialogue.KEY]
                assert report["state"] == "mismatch" and report["expected_lines"] == 0


async def test_only_pending_segments_can_use_current_approval(motion, monkeypatch):
    await _extend(motion)
    offer = await _offer({
        "continuity": "Baker, green apron, street.",
        "hero_image_id": motion.assets["hero"], "product_image_id": motion.assets["product"],
        "segments": [
            {"shot": 1, "prompt": "Baker stops.", "mapping": {"speech": "baker", "ending": "door"}, "no_speech": True},
            {"shot": 2, "prompt": "Baker waves.", "mapping": {"speech": "baker"}, "no_speech": True},
        ],
    }, motion, monkeypatch)
    # The current card approves only segment 2; segment 1 has an earlier
    # saved request but has no provider receipt.
    offer["payload"]["request"]["pending"] = [2]
    offer["payload"]["credits"] = offer["payload"]["request"]["takes"][1]["credits"]
    await _answer(motion, offer)
    async with get_db_session() as db:
        form = (await db.get(Session, motion.ctx.session_id)).light_production
    assert motion_batch.approved_take(form, motion.prefix + ":motion:1:1") is None
    result = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    assert result.metadata.get("job_id")
    [job] = await _children(motion)
    assert job.idempotency_key.endswith(":motion:2:1")
    assert motion.provider.await_count == 1


async def test_cancelled_parent_will_not_submit_its_saved_approval_again(motion, monkeypatch):
    await _extend(motion)
    offer = await _offer({
        "continuity": "Baker, green apron, street.",
        "hero_image_id": motion.assets["hero"], "product_image_id": motion.assets["product"],
        "segments": [
            {"shot": 1, "prompt": "Baker stops.", "mapping": {"speech": "baker", "ending": "door"}, "no_speech": True},
            {"shot": 2, "prompt": "Baker waves.", "mapping": {"speech": "baker"}, "no_speech": True},
        ],
    }, motion, monkeypatch)
    await _answer(motion, offer)
    submit = video.VideoGenerateArgs(action="submit_motion")
    submitted = await video.execute_generate(submit, motion.ctx)
    parent_id = submitted.metadata["job_id"]
    cancel = AsyncMock()
    monkeypatch.setattr(video, "_provider_cancel", cancel)
    result = await video.execute_generate(video.VideoGenerateArgs(action="cancel", job_id=parent_id), motion.ctx)
    assert result.metadata["status"] == "cancelled"
    assert (await video.execute_generate(submit, motion.ctx)).metadata["status"] == "cancelled"
    waiting = await video.execute_generate(video.VideoGenerateArgs(action="await_ready", job_id=parent_id), motion.ctx)
    assert waiting.metadata["status"] == "cancelled"
    children = await _children(motion)
    assert len(children) == motion.provider.await_count == cancel.await_count == 2
    assert all(job.status == "cancelled" for job in children)


async def _confirmed_two(motion, monkeypatch, *, soundtrack=False):
    await _extend(motion, soundtrack=soundtrack)
    draft = {
        "continuity": "Baker, green apron, street.",
        "hero_image_id": motion.assets["hero"], "product_image_id": motion.assets["product"],
        "segments": [
            {"shot": 1, "prompt": "Baker stops.", "mapping": {"speech": "baker", "ending": "door"}, "no_speech": True},
            {"shot": 2, "prompt": "Baker waves.", "mapping": {"speech": "baker"}, "no_speech": True},
        ],
    }
    offer = await _offer(draft, motion, monkeypatch)
    await _answer(motion, offer)
    return draft, offer["payload"]


@pytest.mark.parametrize("case,stages", [
    ("storage", ["storage", "deliver"]),
    ("timeout", ["timeout", "deliver"]),
    ("missing_asset", ["asset", "deliver"]),
    ("assembly_conflict", ["conflict", "deliver"]),
    ("assembly_plan", ["plan", "deliver"]),
    ("exhausted_after_fallback", ["soundtrack", "soundtrack", "fallback_watermark", "watermark", "watermark", "watermark"]),
    ("bad_after_retry", ["storage", "bad"]),
    ("ordinary_recovered", ["ordinary", "deliver"]),
    ("ordinary_exhausted", ["ordinary", "ordinary", "ordinary", "ordinary"]),
])
async def test_batch_delivery_recovers_paid_assets_and_reports_the_limit(motion, monkeypatch, case, stages):
    from db.models.agent_inbox import AgentInboxItem
    from video import job_recovery

    native = case == "exhausted_after_fallback"
    exhausted = native or case == "ordinary_exhausted"
    await _confirmed_two(motion, monkeypatch, soundtrack=case in {"storage", "exhausted_after_fallback"})
    submitted = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = submitted.metadata["job_id"]
    first, second = await _children(motion)
    for child in (first, second):
        await _settle(child, "completed")
    async with get_db_session() as db:
        initial = await db.get(VideoJob, parent_id)
        old_wake_key = job_recovery._wake_key_base(initial)
        delivered_asset = await db.get(FileAsset, first.output_asset_id)

    async def assemble(_ctx, parts, **options):
        assert parts == [first.output_asset_id, second.output_asset_id]
        stage = stages[work.await_count - 1]
        if stage in {"soundtrack", "fallback_watermark"}:
            error = motion_soundtrack.SoundtrackError("fixture audio tool load")
            assert await options["on_soundtrack_failure"](error) is (stage == "fallback_watermark")
            if stage == "soundtrack":
                raise LightError("MOTION_ASSEMBLY_SOUNDTRACK", str(error), 503)
            stage = "watermark"
        elif stage == "watermark":
            assert options["soundtrack_fallback"] is True
        if stage == "bad":
            raise motion_assembly.BadSegment(2)
        if stage == "ordinary":
            raise ConnectionError("private database connection failure")
        if stage != "deliver":
            status = {"timeout": 504, "asset": 404, "conflict": 409, "plan": 422}.get(stage, 503)
            raise LightError(f"MOTION_ASSEMBLY_{stage.upper()}", "本地处理暂未完成。", status)
        return delivered_asset

    work = AsyncMock(side_effect=assemble)
    monkeypatch.setattr(motion_assembly, "assemble", work)
    monkeypatch.setattr(motion_batch, "_soundtrack_scan_after", None)
    wait = video.VideoGenerateArgs(action="await_ready", job_id=parent_id)
    assert (await video.execute_generate(wait, motion.ctx)).metadata["still_running"]
    assembly_failures = 0
    for index, stage in enumerate(stages[:-1], 1):
        assert (await video.execute_generate(wait, motion.ctx)).metadata["still_running"]
        await motion_batch.recover_soundtracks()
        assert not motion_batch._soundtrack_recoveries and work.await_count == index
        async with get_db_session() as db:
            stored = await db.get(VideoJob, parent_id)
            state = stored.result_data["soundtrack_processing"]
            now = datetime.now(timezone.utc)
            if stage == "soundtrack":
                delay = motion_soundtrack.MIX_RETRY_DELAYS[index - 1]
            else:
                assembly_failures += 1
                delay = [120, 300, 3600][assembly_failures - 1]
                assert state["delivery_failures"] == assembly_failures
            assert datetime.fromisoformat(state["next_retry_at"]) > now + timedelta(seconds=delay - 10)
            assert not stored.result_data.get("completion_delivery_pending") and stored.status == "in_progress"
            state = {**state, "next_retry_at": (now - timedelta(seconds=1)).isoformat()}
            if assembly_failures == 3:
                assert datetime.fromisoformat(state["delivery_retry_deadline"]) > now + timedelta(hours=23, minutes=59)
                state["delivery_retry_deadline"] = (now - timedelta(seconds=1)).isoformat()
            stored.result_data = {**stored.result_data, "soundtrack_processing": state}
        await motion_batch.recover_soundtracks()
        [recovery] = motion_batch._soundtrack_recoveries.values()
        await recovery
    async with get_db_session() as db:
        stored = await db.get(VideoJob, parent_id)
        state = stored.result_data["soundtrack_processing"]
        assert not state.get("next_retry_at") and stored.result_data["completion_delivery_pending"]
        assert state.get("soundtrack_failures", 0) == (motion_soundtrack.MAX_MIX_FAILURES if native else 0)
        if exhausted:
            error_code = "MOTION_ASSEMBLY_WATERMARK" if native else "MOTION_ASSEMBLY_UNAVAILABLE"
            assert stored.status == "failed" and state.get("use_native", False) is native and state["delivery_failures"] == 4
            assert stored.result_data["assembly_delivery_failure"]["code"] == error_code
            assert "private database connection failure" not in stored.error
            assert job_recovery._wake_key_base(stored) != old_wake_key
            stored.completed_at -= timedelta(seconds=job_recovery.STALE_AFTER_SECONDS + 1)
        elif case == "bad_after_retry":
            assert stored.status == "failed" and stored.result_data["bad_clip_ids"] == [second.id]
            assert "assembly_delivery_failure" not in stored.result_data
        else:
            assert stored.status == "completed" and stored.output_asset_id == delivered_asset.id

    if exhausted:
        wake = AsyncMock()
        monkeypatch.setattr("agent.inbox.wake_inbox_session", wake)
        original_resume = job_recovery.resume_conversation

        async def resume_our_job(job, prompt=job_recovery.RESUME_PROMPT):
            if job.id == parent_id:
                return await original_resume(job, prompt)
            return False

        monkeypatch.setattr(job_recovery, "resume_conversation", resume_our_job)
        monkeypatch.setattr(job_recovery, "_completion_scan_after", None)
        monkeypatch.setattr(job_recovery, "MAX_JOBS_PER_SWEEP", 500)
        await job_recovery.resume_unattached_completions()
        await job_recovery.resume_unattached_completions()
        wake.assert_awaited_once()
        async with get_db_session() as db:
            inbox = await db.scalar(select(AgentInboxItem).where(AgentInboxItem.client_id == job_recovery._wake_key_base(stored)))
            assert 'action="status"' in inbox.prompt and 'action="retry_assembly"' in inbox.prompt
            assert "原片段" in inbox.prompt
        assert (await video.execute_generate(wait, motion.ctx)).metadata["status"] == "failed"
        status = await video.execute_generate(video.VideoGenerateArgs(action="status", job_id=parent_id), motion.ctx)
        assert status.metadata["failure_code"] == error_code and "已保留" in status.output
        async with get_db_session() as db:
            assert not (await db.get(VideoJob, parent_id)).result_data["completion_delivery_pending"]
    assert work.await_count == len(stages) and motion.provider.await_count == 2


@pytest.mark.parametrize("previous_fast_budget", [False, True])
async def test_slow_assembly_survives_restart_and_uses_a_full_day(motion, monkeypatch, previous_fast_budget):
    await _confirmed_two(motion, monkeypatch)
    receipt = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = receipt.metadata["job_id"]
    first, second = await _children(motion)
    for child in (first, second):
        await _settle(child, "completed")

    clock = datetime.now(timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz) if tz else clock.replace(tzinfo=None)

    monkeypatch.setattr(motion_batch, "datetime", Clock)
    work = AsyncMock(side_effect=ConnectionError("database unavailable in fixture"))
    monkeypatch.setattr(motion_assembly, "assemble", work)
    if previous_fast_budget:
        async with get_db_session() as db:
            stored = await db.get(VideoJob, parent_id)
            old_lease = clock - timedelta(seconds=1)
            stored.result_data = {**stored.result_data, "soundtrack_processing": {
                "asset_ids": [first.output_asset_id, second.output_asset_id], "delivery_failures": 3,
                "lease": uuid4().hex, "lease_until": old_lease.isoformat(), "next_retry_at": old_lease.isoformat(),
            }}
    wait = video.VideoGenerateArgs(action="await_ready", job_id=parent_id)
    assert (await video.execute_generate(wait, motion.ctx)).metadata["still_running"]
    if not previous_fast_budget:
        for seconds in (120, 300):
            clock += timedelta(seconds=seconds)
            assert (await video.execute_generate(wait, motion.ctx)).metadata["still_running"]
    else:
        work.assert_not_awaited()
    start = clock
    for hour in range(1, 25):
        due = start + timedelta(hours=hour)
        async with get_db_session() as db:
            stored = await db.get(VideoJob, parent_id)
            attempts = stored.result_data["soundtrack_processing"]
            assert attempts["delivery_retry_deadline"] == (start + timedelta(hours=24)).isoformat()
            assert attempts["next_retry_at"] == due.isoformat()
            assert stored.status == "in_progress" and "assembly_delivery_failure" not in stored.result_data
        clock = due - timedelta(seconds=1)
        previous_count = work.await_count
        assert (await video.execute_generate(wait, motion.ctx)).metadata["still_running"]
        assert work.await_count == previous_count
        # Recreate the recovery worker from its persisted job at each hour.
        clock = due
        await motion_batch._resume_soundtrack(stored, motion.ctx.workspace_id)
        assert work.await_count == previous_count + 1
    async with get_db_session() as db:
        stored = await db.get(VideoJob, parent_id)
        assert stored.status == "failed" and stored.result_data["completion_delivery_pending"]
        assert stored.result_data["soundtrack_processing"]["delivery_exhausted_at"] == clock.isoformat()
    assert motion.provider.await_count == 2


async def _reset_assembly_for_test(motion, parent_id, now):
    from session.internal_parts import begin_session_write

    async with get_db_session() as db:
        await begin_session_write(db)
        owner = await db.get(Session, motion.ctx.session_id, with_for_update=True)
        parent = await db.get(VideoJob, parent_id, with_for_update=True)
        return await motion_batch.reset_delivery_retry(db, owner, parent, now=now)


async def test_reopen_paid_assembly_clears_its_failure_wake_and_delivers_once(motion, monkeypatch):
    from agent.inbox import accept_inbox_item
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance
    from db.models.agent_inbox import AgentInboxItem
    from db.models.billing import CreditBalance, UsageEvent
    from video.job_recovery import _wake_key_base

    await _confirmed_two(motion, monkeypatch)
    monkeypatch.setenv("BILLING_MODE", "enforce")
    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "0")
    workspace_id = motion.ctx.workspace_id
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        account = await lock_balance(db, workspace_id)
        await ensure_period_allowance(db, account, now)
        account.balance = Decimal(100_000)
    receipt = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = receipt.metadata["job_id"]
    first, second = await _children(motion)
    monkeypatch.setattr(video, "_copy_provider_video_to_oss", AsyncMock(return_value=500))
    monkeypatch.setattr(motion_assembly, "probe_clip", AsyncMock())
    for child in (first, second):
        stored = await video._finalize_segment(child, {"video_url": "https://fixture.invalid/clip.mp4"}, motion.ctx,
                                               SimpleNamespace(max_provider_output_bytes=10_000))
        assert stored.status == "completed"

    async with get_db_session() as db:
        paid = (await db.scalars(select(UsageEvent).where(UsageEvent.workspace_id == workspace_id))).all()
        assert len(paid) == 2 and all(row.status == "charged" and row.credits > 0 for row in paid)
        charges = {row.id: row.credits for row in paid}
        before = (await db.get(CreditBalance, (workspace_id, "video"))).balance
        parent = await db.get(VideoJob, parent_id)
        saved_quote = parent.request_data["billing_quote"]
        parent.status, parent.error, parent.completed_at = "failed", "assembly failed", now
        failed_wake = motion_batch._wake_key(parent_id, uuid4().hex)
        parent.result_data = {**parent.result_data, "dispatching": False, "completion_delivery_pending": True,
                              "delivery_wake_key": failed_wake, "assembly_delivery_failure": {"code": "failed"},
                              "soundtrack_processing": {
                                  "asset_ids": [first.output_asset_id, second.output_asset_id], "delivery_failures": 27,
                                  "delivery_retry_deadline": now.isoformat(), "delivery_exhausted_at": now.isoformat(),
                              }}
        final = FileAsset(id=uuid4().hex, user_id=motion.ctx.user_id, workspace_id=workspace_id,
                          session_id=motion.ctx.session_id, name="assembled.mp4", mime="video/mp4", size=500,
                          oss_key="test/assembled-final", status="ready", created_at=now)
        db.add(final)
        concurrent = db.get_bind().dialect.name == "postgresql"
    stale, unrelated = [await accept_inbox_item(session_id=motion.ctx.session_id, user_id=motion.ctx.user_id,
                                                delivery="followup", prompt="fixture completion", client_id=key, system=True)
                        for key in (failed_wake + ":1", "vjob:still-relevant")]

    now = datetime.now(timezone.utc)
    if concurrent:
        outcomes = await asyncio.gather(*(_reset_assembly_for_test(motion, parent_id, now) for _ in range(2)))
        assert sorted(outcomes) == [False, True]
    else:
        assert await _reset_assembly_for_test(motion, parent_id, now) is True
        assert await _reset_assembly_for_test(motion, parent_id, now) is False
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert parent.status == "in_progress" and parent.completed_at is None and parent.error is None
        assert not parent.result_data["completion_delivery_pending"]
        assert "assembly_delivery_failure" not in parent.result_data and "delivery_wake_key" not in parent.result_data
        assert parent.result_data["soundtrack_processing"] == {
            "asset_ids": [first.output_asset_id, second.output_asset_id], "next_retry_at": now.isoformat(),
        }
        assert (await db.get(AgentInboxItem, stale.id)).state == "canceled"
        assert (await db.get(AgentInboxItem, unrelated.id)).state == "accepted"
    work = AsyncMock(return_value=final)
    monkeypatch.setattr(motion_assembly, "assemble", work)
    await motion_batch._resume_soundtrack(parent, workspace_id)
    assert await _reset_assembly_for_test(motion, parent_id, datetime.now(timezone.utc)) is False
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert parent.status == "completed" and parent.output_asset_id == final.id
        assert parent.result_data["completion_delivery_pending"] and _wake_key_base(parent) != failed_wake
        assert parent.request_data["billing_quote"] == saved_quote
        paid = (await db.scalars(select(UsageEvent).where(UsageEvent.workspace_id == workspace_id))).all()
        assert {row.id: row.credits for row in paid if row.status == "charged"} == charges
        assert (await db.get(CreditBalance, (workspace_id, "video"))).balance == before
    work.assert_awaited_once()
    assert work.await_args.args[1] == [first.output_asset_id, second.output_asset_id]
    assert motion.provider.await_count == 2


@pytest.mark.parametrize("active_lease", [False, True])
async def test_continue_assembly_can_only_advance_idle_backoff(motion, monkeypatch, active_lease):
    await _confirmed_two(motion, monkeypatch)
    receipt = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = receipt.metadata["job_id"]
    first, second = await _children(motion)
    for child in (first, second):
        await _settle(child, "completed")
    now = datetime.now(timezone.utc)
    expected = {"asset_ids": [first.output_asset_id, second.output_asset_id], "delivery_failures": 5,
                "delivery_retry_deadline": (now + timedelta(hours=22)).isoformat(),
                "next_retry_at": (now + timedelta(hours=1)).isoformat()}
    if active_lease:
        expected.update(lease=uuid4().hex, lease_until=(now + timedelta(minutes=5)).isoformat())
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        parent.result_data = {**parent.result_data, "soundtrack_processing": expected}
        delivered = await db.get(FileAsset, first.output_asset_id)

    assert await _reset_assembly_for_test(motion, parent_id, now) is (not active_lease)
    assert await _reset_assembly_for_test(motion, parent_id, now) is False
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        if not active_lease:
            expected = {**expected, "next_retry_at": now.isoformat()}
        assert parent.result_data["soundtrack_processing"] == expected
    if active_lease:
        await motion_batch._release_assembly(parent_id, expected["lease"], pending=True)
        assert await _reset_assembly_for_test(motion, parent_id, now) is True
    work = AsyncMock(return_value=delivered)
    monkeypatch.setattr(motion_assembly, "assemble", work)
    wait = video.VideoGenerateArgs(action="await_ready", job_id=parent_id)
    assert (await video.execute_generate(wait, motion.ctx)).metadata["asset_id"] == delivered.id
    work.assert_awaited_once()
    assert motion.provider.await_count == 2


@pytest.mark.parametrize("write_failure", ["retry_state", "ambiguous_commit", "terminal_receipt"])
async def test_assembly_recovers_after_retry_state_cannot_be_written(motion, monkeypatch, write_failure):
    await _confirmed_two(motion, monkeypatch)
    receipt = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = receipt.metadata["job_id"]
    first, second = await _children(motion)
    for child in (first, second):
        await _settle(child, "completed")

    db_error = ConnectionError("database unavailable in fixture")
    media_work = AsyncMock(side_effect=db_error)
    monkeypatch.setattr(motion_assembly, "assemble", media_work)
    monkeypatch.setattr(motion_batch, "_soundtrack_scan_after", None)
    monkeypatch.setattr(motion_batch, "_pending_delivery_writes", {})
    command = video.VideoGenerateArgs(action="await_ready", job_id=parent_id)
    terminal = write_failure == "terminal_receipt"

    if terminal:
        for index in range(3):
            assert (await video.execute_generate(command, motion.ctx)).metadata["still_running"]
            async with get_db_session() as db:
                parent = await db.get(VideoJob, parent_id)
                processing = parent.result_data["soundtrack_processing"]
                assert processing["delivery_failures"] == index + 1
                past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
                if index == 2:
                    processing = {**processing, "delivery_retry_deadline": past}
                parent.result_data = {**parent.result_data, "soundtrack_processing": {
                    **processing, "next_retry_at": past,
                }}
    real_retry = motion_batch._retry_assembly_delivery

    async def lost_commit_response(*args):
        await real_retry(*args)
        raise db_error

    with monkeypatch.context() as outage:
        writer = "_finish" if terminal else "_retry_assembly_delivery"
        outage.setattr(motion_batch, writer, AsyncMock(
            side_effect=lost_commit_response if write_failure == "ambiguous_commit" else db_error,
        ))
        assert (await video.execute_generate(command, motion.ctx)).metadata["still_running"]
    previous_calls = 4 if terminal else 1
    assert (await video.execute_generate(command, motion.ctx)).metadata["still_running"]

    with monkeypatch.context() as outage:
        outage.setattr(motion_batch, "_write_delivery_failure", AsyncMock(side_effect=db_error))
        await motion_batch.recover_soundtracks()
        assert not motion_batch._soundtrack_recoveries and media_work.await_count == previous_calls

    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        processing = parent.result_data["soundtrack_processing"]
        assert processing["lease"] and datetime.fromisoformat(processing["lease_until"]) > datetime.now(timezone.utc)
        initial_count = {"retry_state": 0, "ambiguous_commit": 1, "terminal_receipt": 4}[write_failure]
        assert processing.get("delivery_failures", 0) == initial_count
        if terminal:
            past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            parent.result_data = {**parent.result_data, "soundtrack_processing": {
                **processing, "lease_until": past, "next_retry_at": past,
            }}
    await motion_batch.recover_soundtracks()
    if terminal:
        [recovery] = motion_batch._soundtrack_recoveries.values()
        await recovery
    assert not motion_batch._soundtrack_recoveries and not motion_batch._pending_delivery_writes
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        processing = parent.result_data["soundtrack_processing"]
        assert not processing.get("lease")
        if terminal:
            assert parent.status == "failed" and parent.result_data["completion_delivery_pending"]
            assert processing["delivery_failures"] == 4 and "next_retry_at" not in processing
        else:
            assert parent.status == "in_progress" and processing["delivery_failures"] == 1
            assert datetime.fromisoformat(processing["next_retry_at"]) > datetime.now(timezone.utc)
            parent.result_data = {**parent.result_data, "soundtrack_processing": {
                **processing, "next_retry_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
            }}
            delivered = await db.get(FileAsset, first.output_asset_id)
    assert media_work.await_count == previous_calls
    if not terminal:
        media_work.side_effect, media_work.return_value = None, delivered
        await motion_batch.recover_soundtracks()
        [recovery] = motion_batch._soundtrack_recoveries.values()
        await recovery
        async with get_db_session() as db:
            assert (await db.get(VideoJob, parent_id)).status == "completed"
        assert media_work.await_count == 2
    assert motion.provider.await_count == 2


@pytest.mark.parametrize("mode", ["front", "background"])
@pytest.mark.parametrize("signal", ["revoked", "lease_lost", "cancelled"])
@pytest.mark.parametrize("repeat_stop", [False, True])
async def test_cancelled_motion_assembly_releases_its_own_lease_without_using_budget(
    motion, monkeypatch, mode, signal, repeat_stop,
):
    from agent.driver import LeaseLostError
    from question.runtime import RunRevoked, RunTicket

    await _confirmed_two(motion, monkeypatch)
    receipt = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = receipt.metadata["job_id"]
    first, second = await _children(motion)
    for child in (first, second):
        await _settle(child, "completed")
    monkeypatch.setattr(motion_batch, "_soundtrack_scan_after", None)
    monkeypatch.setattr(motion_batch, "_pending_delivery_writes", {})
    failure_write = AsyncMock()
    monkeypatch.setattr(motion_batch, "_retry_assembly_delivery", failure_write)

    release_started = asyncio.Event()
    continue_release = asyncio.Event()
    release_done = asyncio.Event()
    real_release = motion_batch._release_assembly

    async def delay_release(*args, **kwargs):
        release_started.set()
        await asyncio.wait_for(continue_release.wait(), timeout=5)
        await real_release(*args, **kwargs)
        release_done.set()

    if repeat_stop:
        monkeypatch.setattr(motion_batch, "_release_assembly", delay_release)

    entry = asyncio.Event()
    failure = (RunRevoked(RunTicket(motion.ctx.session_id, motion.ctx.user_id, 1, uuid4().hex), "revoked", "fixture")
               if signal == "revoked" else LeaseLostError("fixture lease lost"))

    async def interrupt(*_args, **_kwargs):
        if signal == "cancelled":
            entry.set()
            await asyncio.Future()
        raise failure

    media_work = AsyncMock(side_effect=interrupt)
    monkeypatch.setattr(motion_assembly, "assemble", media_work)
    if mode == "background":
        async with get_db_session() as db:
            parent = await db.get(VideoJob, parent_id)
            parent.result_data = {**parent.result_data, "soundtrack_processing": {
                "asset_ids": [first.output_asset_id, second.output_asset_id],
                "next_retry_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
            }}
        await motion_batch.recover_soundtracks()
        [run] = motion_batch._soundtrack_recoveries.values()
    else:
        command = video.VideoGenerateArgs(action="await_ready", job_id=parent_id)
        run = asyncio.create_task(video.execute_generate(command, motion.ctx))
    if signal == "cancelled":
        await asyncio.wait_for(entry.wait(), timeout=5)
        run.cancel("fixture cancellation")
    if repeat_stop:
        await asyncio.wait_for(release_started.wait(), timeout=5)
        run.cancel("second stop")
    try:
        if signal == "cancelled":
            with pytest.raises(asyncio.CancelledError, match="fixture cancellation"):
                await run
        else:
            with pytest.raises(type(failure)) as stopped:
                await run
            assert stopped.value is failure
    finally:
        if repeat_stop:
            continue_release.set()
            await asyncio.wait_for(release_done.wait(), timeout=5)
    failure_write.assert_not_awaited()
    assert not motion_batch._pending_delivery_writes and not motion_batch._soundtrack_recoveries
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        processing = parent.result_data["soundtrack_processing"]
        assert "lease" not in processing and "delivery_failures" not in processing
        assert datetime.fromisoformat(processing["next_retry_at"]) <= datetime.now(timezone.utc)
        delivered = await db.get(FileAsset, first.output_asset_id)

    media_work.side_effect, media_work.return_value = None, delivered
    await motion_batch.recover_soundtracks()
    [recovery] = motion_batch._soundtrack_recoveries.values()
    await recovery
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert parent.status == "completed" and parent.output_asset_id == delivered.id
        assert "delivery_failures" not in parent.result_data["soundtrack_processing"]
    assert media_work.await_count == motion.provider.await_count == 2


@pytest.mark.parametrize("committed", [False, True])
async def test_stop_before_assembly_claim_returns_only_releases_its_own_token(motion, monkeypatch, committed):
    await _confirmed_two(motion, monkeypatch)
    receipt = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = receipt.metadata["job_id"]
    first, second = await _children(motion)
    for child in (first, second):
        await _settle(child, "completed")
    prior_lease = uuid4().hex
    if not committed:
        async with get_db_session() as db:
            parent = await db.get(VideoJob, parent_id)
            parent.result_data = {**parent.result_data, "soundtrack_processing": {
                "asset_ids": [first.output_asset_id, second.output_asset_id], "lease": prior_lease,
                "lease_until": (datetime.now(timezone.utc) + motion_soundtrack.MIX_LEASE).isoformat(),
            }}
    claiming = asyncio.Event()
    real_claim = motion_batch._claim_assembly

    async def stop_before_return(ctx, job_id, approved, asset_ids, token):
        assert token != prior_lease
        if committed:
            attempts, _ = await real_claim(ctx, job_id, approved, asset_ids, token)
            assert attempts["lease"] == token
            async with get_db_session() as db:
                stored = await db.get(VideoJob, job_id)
                assert stored.result_data["soundtrack_processing"]["lease"] == token
        claiming.set()
        await asyncio.Future()

    media_work = AsyncMock()
    monkeypatch.setattr(motion_assembly, "assemble", media_work)
    monkeypatch.setattr(motion_batch, "_claim_assembly", stop_before_return)
    command = video.VideoGenerateArgs(action="await_ready", job_id=parent_id)
    run = asyncio.create_task(video.execute_generate(command, motion.ctx))
    await asyncio.wait_for(claiming.wait(), timeout=5)
    run.cancel("stop before claim returns")
    with pytest.raises(asyncio.CancelledError, match="stop before claim returns"):
        await run
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        processing = parent.result_data["soundtrack_processing"]
        assert processing.get("lease") == (None if committed else prior_lease)
        assert "delivery_failures" not in processing
        delivered = await db.get(FileAsset, first.output_asset_id)
    media_work.assert_not_awaited()
    if not committed:
        await motion_batch._release_assembly(parent_id, prior_lease, pending=True)
    monkeypatch.setattr(motion_batch, "_claim_assembly", real_claim)
    media_work.return_value = delivered
    assert (await video.execute_generate(command, motion.ctx)).metadata["asset_id"] == delivered.id
    assert motion.provider.await_count == 2


async def test_stop_during_normal_assembly_cleanup_preserves_the_recorded_backoff(motion, monkeypatch):
    await _confirmed_two(motion, monkeypatch)
    receipt = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = receipt.metadata["job_id"]
    for child in await _children(motion):
        await _settle(child, "completed")
    media_work = AsyncMock(side_effect=ConnectionError("database unavailable in fixture"))
    monkeypatch.setattr(motion_assembly, "assemble", media_work)
    release_started = asyncio.Event()
    continue_release = asyncio.Event()
    release_done = asyncio.Event()
    real_release = motion_batch._release_assembly

    async def delay_release(*args, **kwargs):
        release_started.set()
        await asyncio.wait_for(continue_release.wait(), timeout=5)
        await real_release(*args, **kwargs)
        release_done.set()

    monkeypatch.setattr(motion_batch, "_release_assembly", delay_release)
    command = video.VideoGenerateArgs(action="await_ready", job_id=parent_id)
    run = asyncio.create_task(video.execute_generate(command, motion.ctx))
    await asyncio.wait_for(release_started.wait(), timeout=5)
    run.cancel("stop during cleanup")
    try:
        with pytest.raises(asyncio.CancelledError, match="stop during cleanup"):
            await run
    finally:
        continue_release.set()
        await asyncio.wait_for(release_done.wait(), timeout=5)
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        processing = parent.result_data["soundtrack_processing"]
        assert "lease" not in processing and processing["delivery_failures"] == 1
        assert datetime.fromisoformat(processing["next_retry_at"]) > datetime.now(timezone.utc) + timedelta(seconds=110)
    assert (await video.execute_generate(command, motion.ctx)).metadata["still_running"]
    media_work.assert_awaited_once()
    assert motion.provider.await_count == 2


async def test_restarted_assembly_reclaims_an_expired_lease_without_inventing_a_failure(motion, monkeypatch):
    await _confirmed_two(motion, monkeypatch)
    receipt = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = receipt.metadata["job_id"]
    first, second = await _children(motion)
    for child in (first, second):
        await _settle(child, "completed")
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        parent.result_data = {**parent.result_data, "soundtrack_processing": {
            "asset_ids": [first.output_asset_id, second.output_asset_id], "delivery_failures": 2,
            "lease": uuid4().hex, "lease_until": past, "next_retry_at": past,
        }}
        delivered = await db.get(FileAsset, first.output_asset_id)
    media_work = AsyncMock(return_value=delivered)
    monkeypatch.setattr(motion_assembly, "assemble", media_work)
    monkeypatch.setattr(motion_batch, "_soundtrack_scan_after", None)
    monkeypatch.setattr(motion_batch, "_pending_delivery_writes", {})
    await motion_batch.recover_soundtracks()
    [recovery] = motion_batch._soundtrack_recoveries.values()
    await recovery
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert parent.status == "completed" and parent.output_asset_id == delivered.id
        assert parent.result_data["soundtrack_processing"]["delivery_failures"] == 2
        assert "assembly_delivery_failure" not in parent.result_data
    media_work.assert_awaited_once()
    assert motion.provider.await_count == 2


@pytest.mark.parametrize("existing", ["none", "admitted", "complete", "partial", "redo"])
async def test_pause_distinguishes_an_existing_receipt_from_new_takes(motion, monkeypatch, existing):
    from tool.tool import ToolResult

    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "0")
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "0")
    draft, _ = await _confirmed_two(motion, monkeypatch)
    command = video.VideoGenerateArgs(action="submit_motion")
    admitted = None
    status = "in_progress"
    if existing != "none":
        execute = video.execute_generate

        async def omit_unsubmitted_take(args, ctx, **kwargs):
            if isinstance(args, video.MotionTake) and args.action == "submit" and args.shot == 2:
                return ToolResult()
            return await execute(args, ctx, **kwargs)

        with monkeypatch.context() as patch:
            if existing == "partial":
                patch.setattr(video, "execute_generate", omit_unsubmitted_take)
            admitted = await video.execute_generate(command, motion.ctx)

    if existing in {"complete", "redo"}:
        first, second = await _children(motion)
        await _settle(first, "completed")
        await _settle(second, "completed" if existing == "complete" else "failed")
        async with get_db_session() as db:
            asset = await db.get(FileAsset, first.output_asset_id)
        monkeypatch.setattr(motion_assembly, "assemble", AsyncMock(return_value=asset))
        monkeypatch.setattr(video, "_attach_completed", AsyncMock())
        await video.execute_generate(video.VideoGenerateArgs(action="await_ready", job_id=admitted.metadata["job_id"]), motion.ctx)
        status = "completed" if existing == "complete" else "failed"
        if existing == "redo":
            redo = {**draft["segments"][1], "prompt": "Baker places the tray down."}
            await _answer(motion, await _offer({"segments": [redo]}, motion, monkeypatch))

    submitted = {"none": 0, "admitted": 2, "complete": 2, "partial": 1, "redo": 2}[existing]
    assert motion.provider.await_count == len(await _children(motion)) == submitted
    validate = AsyncMock(side_effect=AssertionError("paused requests must not revalidate a take"))
    with monkeypatch.context() as paused:
        paused.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
        paused.setattr(video, "validate_motion", validate)
        for _ in range(2):
            receipt = await video.execute_generate(command, motion.ctx)
            if existing in {"admitted", "complete"}:
                assert receipt.metadata == {"job_id": admitted.metadata["job_id"], "status": status}
                continue
            assert receipt.metadata["failure_code"] == "MOTION_ADMISSIONS_PAUSED"
            assert receipt.metadata["submission_outcome"] == "not_sent" and receipt.metadata["do_not_resubmit"]
            assert receipt.metadata["paused_shots"] == ([1, 2] if admitted is None else [2])
            assert "本次未发送片段" in receipt.output
            if admitted:
                assert receipt.metadata["job_id"] == admitted.metadata["job_id"]
                assert receipt.metadata["status"] == status
                assert f"job_id={admitted.metadata['job_id']} status={status}" in receipt.output
            else:
                assert "job_id" not in receipt.metadata
    assert motion.provider.await_count == len(await _children(motion)) == submitted
    validate.assert_not_awaited()
    original_jobs = {job.id for job in await _children(motion)}
    continued = await video.execute_generate(command, motion.ctx)
    assert "failure_code" not in continued.metadata
    if admitted:
        assert continued.metadata["job_id"] == admitted.metadata["job_id"]
    children = await _children(motion)
    assert original_jobs.issubset({job.id for job in children})
    assert motion.provider.await_count == len(children) == (3 if existing == "redo" else 2)


async def test_pause_after_validation_takes_precedence_over_insufficient_balance(motion, monkeypatch):
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance

    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "0")
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "0")
    await _confirmed_two(motion, monkeypatch)
    monkeypatch.setenv("BILLING_MODE", "enforce")
    async with get_db_session() as db:
        account = await lock_balance(db, motion.ctx.workspace_id)
        await ensure_period_allowance(db, account)
        account.balance = Decimal(0)
    validate = video.validate_motion

    async def pause_after_quote(args, ctx):
        result = await validate(args, ctx)
        if args.shot == 2:
            monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
        return result

    monkeypatch.setattr(video, "validate_motion", pause_after_quote)
    result = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    assert result.metadata["failure_code"] == "MOTION_ADMISSIONS_PAUSED"
    assert result.metadata["paused_shots"] == [1, 2] and not await _children(motion)
    motion.provider.assert_not_awaited()


async def test_pause_during_fanout_does_not_consume_the_unsent_take(motion, monkeypatch):
    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "0")
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "0")
    await _confirmed_two(motion, monkeypatch)
    command = video.VideoGenerateArgs(action="submit_motion")
    execute = video.execute_generate
    first_sent = asyncio.Event()

    async def pause_before_second(args, ctx, **kwargs):
        if isinstance(args, video.MotionTake) and args.action == "submit":
            if args.shot == 2:
                await asyncio.wait_for(first_sent.wait(), timeout=5)
                monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
            result = await execute(args, ctx, **kwargs)
            if args.shot == 1:
                first_sent.set()
            return result
        return await execute(args, ctx, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(video, "execute_generate", pause_before_second)
        interrupted = await execute(command, motion.ctx)

    assert interrupted.metadata["failure_code"] == "MOTION_ADMISSIONS_PAUSED"
    assert interrupted.metadata["submission_outcome"] == "partial" and interrupted.metadata["paused_shots"] == [2]
    parent_id = interrupted.metadata["job_id"]
    [first] = await _children(motion)
    assert motion.provider.await_count == 1
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert not parent.result_data["admission_errors"]
        assert not parent.result_data["dispatching"] and not parent.request_data["motion_balance_holds"]
    still_paused = await execute(command, motion.ctx)
    assert still_paused.metadata["job_id"] == parent_id
    assert still_paused.metadata["failure_code"] == "MOTION_ADMISSIONS_PAUSED"
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "0")
    assert (await execute(command, motion.ctx)).metadata["job_id"] == parent_id
    children = await _children(motion)
    assert len(children) == motion.provider.await_count == 2 and children[0].id == first.id


async def _queue_two(motion, monkeypatch):
    from sqlalchemy.schema import CreateSchema
    from task_queue.store import SCHEMA, TaskBase, TaskRequest
    from video import h3_queue

    await _confirmed_two(motion, monkeypatch)
    async with get_db_session() as db:
        conn = await db.connection()
        if conn.dialect.name == "sqlite":
            attached = await conn.exec_driver_sql("PRAGMA database_list")
            if SCHEMA not in {row[1] for row in attached}:
                await conn.exec_driver_sql("ATTACH DATABASE ':memory:' AS openbox_tasks")
        else:
            await conn.execute(CreateSchema(SCHEMA, if_not_exists=True))
        await conn.run_sync(TaskBase.metadata.create_all)

    tickets = {}

    async def enqueue(db, job, ctx):
        task_id = tickets[job.id] = uuid4()
        db.add(TaskRequest(id=task_id, workspace_id=ctx.workspace_id, task_type="video",
                           queue="offline-video", business_id=job.id,
                           request_hash=job.id, idempotency_key_hash=job.id))
        job.status = h3_queue.WAITING
        job.request_data = {**job.request_data, h3_queue.TASK_ID: str(task_id)}

    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "1")
    monkeypatch.setattr(h3_queue, "enqueue", enqueue)
    monkeypatch.setattr(h3_queue, "_legacy_in_flight", AsyncMock(return_value=False))
    result = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    children = await _children(motion)
    assert len(children) == len(tickets) == 2
    assert all(child.status == h3_queue.WAITING for child in children)
    motion.provider.assert_not_awaited()
    return result.metadata["job_id"], tickets, children


async def test_batch_cancel_fences_queue_worker_already_preparing(motion, monkeypatch):
    from billing.media import workspace_in_flight
    from task_queue.store import TaskRequest
    from video import h3_queue

    parent_id, tickets, (first, second) = await _queue_two(motion, monkeypatch)
    preparing, continue_preparation = asyncio.Event(), asyncio.Event()

    async def prepare(*_args):
        preparing.set()
        await asyncio.wait_for(continue_preparation.wait(), 5)
        return "/videos", {}, {}

    monkeypatch.setattr(h3_queue, "_payload", prepare)
    dispatch = asyncio.create_task(h3_queue._dispatch(str(tickets[first.id]), motion.ctx.workspace_id, first.id, 1))
    try:
        await asyncio.wait_for(preparing.wait(), 5)
        async with get_db_session() as db:
            assert await workspace_in_flight(db, motion.ctx.workspace_id) > 0
        result = await video.execute_generate(video.VideoGenerateArgs(action="cancel", job_id=parent_id), motion.ctx)
        assert result.metadata["status"] == "cancelled"
    finally:
        continue_preparation.set()
        assert await dispatch == "cancelled"
    assert await h3_queue._dispatch(str(tickets[second.id]), motion.ctx.workspace_id, second.id, 1) == "cancelled"
    assert [child.status for child in await _children(motion)] == ["cancelled", "cancelled"]
    async with get_db_session() as db:
        for child in (first, second):
            assert (await db.get(TaskRequest, tickets[child.id])).cancelled_at
            assert (await db.get(FileAsset, child.output_asset_id)).status == "failed"
        assert (await db.get(VideoJob, parent_id)).request_data["motion_balance_holds"] == {}
        assert await workspace_in_flight(db, motion.ctx.workspace_id) == 0
    motion.provider.assert_not_awaited()


async def test_batch_cancel_after_queue_claim_only_stops_waiting_shots(motion, monkeypatch):
    from task_queue.store import TaskRequest
    from video import h3_queue

    parent_id, tickets, (first, second) = await _queue_two(motion, monkeypatch)
    posting, reply = asyncio.Event(), asyncio.Event()

    async def send(*_args, **_kwargs):
        posting.set()
        await asyncio.wait_for(reply.wait(), 5)
        return {"task_id": "one-paid-task"}

    motion.provider.side_effect = send
    monkeypatch.setattr(h3_queue, "_payload", AsyncMock(return_value=("/videos", {}, {})))
    dispatch = asyncio.create_task(h3_queue._dispatch(str(tickets[first.id]), motion.ctx.workspace_id, first.id, 1))
    cancel = video.VideoGenerateArgs(action="cancel", job_id=parent_id)
    try:
        await asyncio.wait_for(posting.wait(), 5)
        result = await video.execute_generate(cancel, motion.ctx)
        assert result.metadata["failure_code"] == "motion_cancel_pending"
    finally:
        reply.set()
        assert await dispatch == "accepted"
    assert (await video.execute_generate(cancel, motion.ctx)).metadata["status"] == "cancelled"
    assert await h3_queue._dispatch(str(tickets[second.id]), motion.ctx.workspace_id, second.id, 1) == "cancelled"
    first, second = await _children(motion)
    assert first.provider_task_id == "one-paid-task" and first.status == "in_progress"
    assert second.status == "cancelled"
    async with get_db_session() as db:
        assert (await db.get(TaskRequest, tickets[first.id])).cancelled_at is None
        assert (await db.get(TaskRequest, tickets[second.id])).cancelled_at
    motion.provider.assert_awaited_once()


@pytest.mark.parametrize("changed", ["parent", "approval", "price"])
async def test_queue_dispatch_rejects_stale_batch_or_approval(motion, monkeypatch, changed):
    from task_queue.store import TaskRequest
    from video import h3_queue

    parent_id, tickets, (first, _) = await _queue_two(motion, monkeypatch)
    async with get_db_session() as db:
        if changed == "parent":
            (await db.get(VideoJob, parent_id)).status = "cancelled"
        else:
            row = await db.get(Session, motion.ctx.session_id)
            state = row.light_production["motion_adaptation"]
            approval = state["approved_request"]
            if changed == "approval":
                approval = {**approval, "pending": [2]}
            else:
                shot, *rest = approval["takes"]
                approval = {**approval, "takes": [{**shot, "credits": "99999"}, *rest]}
            row.light_production = {**row.light_production,
                                    "motion_adaptation": {**state, "approved_request": approval}}
    monkeypatch.setattr(h3_queue, "_payload", AsyncMock(return_value=("/videos", {}, {})))
    assert await h3_queue._dispatch(str(tickets[first.id]), motion.ctx.workspace_id, first.id, 1) == "cancelled"
    async with get_db_session() as db:
        assert (await db.get(VideoJob, first.id)).status == "cancelled"
        assert (await db.get(TaskRequest, tickets[first.id])).cancelled_at
    motion.provider.assert_not_awaited()


async def test_unusably_short_provider_segment_is_failed_before_payment(motion, monkeypatch):
    from billing import media

    await _confirmed_two(motion, monkeypatch)
    await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    first, second = await _children(motion)
    settle = AsyncMock()
    monkeypatch.setattr(media, "settle_generation", settle)
    monkeypatch.setattr(video, "_copy_provider_video_to_oss", AsyncMock(return_value=500))
    probe = AsyncMock(side_effect=motion_assembly.BadSegment(2))
    monkeypatch.setattr(motion_assembly, "probe_clip", probe)
    stored = await video._finalize_segment(second, {"video_url": "https://fixture.invalid/clip.mp4"}, motion.ctx,
                                           SimpleNamespace(max_provider_output_bytes=10_000))
    assert stored.status == "failed" and motion_render.failure_reason(stored) == "bad_segment"
    assert stored.result_data["completion_delivery_pending"] and probe.await_args.kwargs["number"] == 2
    settle.assert_not_awaited()
    assert (await _children(motion))[0].id == first.id


@pytest.mark.parametrize("case", ["retry", "last_attempt", "already_exhausted"])
async def test_unavailable_clip_check_never_opens_another_paid_take(motion, monkeypatch, case):
    from billing import media
    from video import transfer

    await _confirmed_two(motion, monkeypatch)
    submitted = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    first, second = await _children(motion)
    parent_id = submitted.metadata["job_id"]
    await _settle(first, "completed")
    settle = AsyncMock(return_value=None)
    monkeypatch.setattr(media, "settle_generation", settle)
    monkeypatch.setattr(video, "_copy_provider_video_to_oss", AsyncMock(return_value=500))
    probe = AsyncMock(side_effect=[motion_assembly._media_unavailable(), None])
    monkeypatch.setattr(motion_assembly, "probe_clip", probe)
    if case != "retry":
        monkeypatch.setattr(transfer, "MAX_ATTEMPTS", 1)
    if case == "already_exhausted":
        async with get_db_session() as db:
            row = await db.get(VideoJob, second.id)
            row.status = "transfer_failed"
            row.result_data = {**(row.result_data or {}), "transfer": {"attempts": 1}}
    response = {"video_url": "https://fixture.invalid/clip.mp4"}
    settings = SimpleNamespace(max_provider_output_bytes=10_000)
    stored = await video._finalize_segment(second, response, motion.ctx, settings)
    assert stored.id == second.id and stored.provider_task_id == second.provider_task_id
    assert stored.result_data["motion_failure"] == "clip_check_unavailable"
    settle.assert_not_awaited()
    if case == "retry":
        assert stored.status == "transfer_failed"
        async with get_db_session() as db:
            row = await db.get(VideoJob, second.id)
            row.result_data = {**row.result_data, "transfer": {**row.result_data["transfer"], "next_retry_at": None}}
        stored = await video._finalize_segment(stored, response, motion.ctx, settings)
        assert stored.status == "completed" and "motion_failure" not in stored.result_data
        settle.assert_awaited_once()
    else:
        assert stored.status == "failed"
        assert stored.result_data["clip_review"]["status"] == "pending"
        result = await video.execute_generate(video.VideoGenerateArgs(action="await_ready", job_id=parent_id), motion.ctx)
        assert result.metadata["segments"] == [{
            "shot": 2, "reason": motion_render.FAILURE_MESSAGES["clip_check_unavailable"],
            "submission_unknown": False, "retry_blocked": True,
        }]
        async with get_db_session() as db:
            parent = await db.get(VideoJob, parent_id)
            assert not motion_batch._can_retry(stored, parent)
    assert motion.provider.await_count == 2


@pytest.mark.parametrize("case", ["bad_paid", "bad_unpaid", "retry", "retry_paid", "retry_bad", "retry_unavailable"])
async def test_admin_clip_review_fences_decisions_and_reuses_the_original_task(motion, monkeypatch, case):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from api.media_templates import router
    from auth.middleware import get_current_user
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance
    from db.models.audit_log import AuditLog
    from db.models.billing import CreditBalance, CreditLedger, UsageEvent
    from db.models.user import User
    from tests.unit.test_v1_routes import seed_scope
    from video import job_recovery, transfer

    draft, _ = await _confirmed_two(motion, monkeypatch)
    monkeypatch.setenv("BILLING_MODE", "enforce")
    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "0")
    monkeypatch.setattr(transfer, "MAX_ATTEMPTS", 1)
    account_key = (motion.ctx.workspace_id, "video")
    async with get_db_session() as db:
        postgres = db.bind.dialect.name == "postgresql"
        account = await lock_balance(db, motion.ctx.workspace_id)
        await ensure_period_allowance(db, account)
        account.balance = Decimal(100_000)

    submitted = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    first, target = await _children(motion)
    assemble_command = video.VideoGenerateArgs(action="await_ready", job_id=submitted.metadata["job_id"])
    response = {"status": "completed", "video_url": "https://fixture.invalid/clip.mp4",
                "content": {"url": "https://metaso.cn/offline-fixture.mp4"}}
    settings = SimpleNamespace(max_provider_output_bytes=10_000)
    monkeypatch.setattr(video, "_copy_provider_video_to_oss", AsyncMock(return_value=500))
    probe = AsyncMock()
    monkeypatch.setattr(motion_assembly, "probe_clip", probe)
    assert (await video._finalize_segment(first, response, motion.ctx, settings)).status == "completed"
    was_paid = case in {"bad_paid", "retry_paid", "retry_bad"}
    if not was_paid:
        probe.side_effect = motion_assembly._media_unavailable()
    target = await video._finalize_segment(target, response, motion.ctx, settings)
    async with get_db_session() as db:
        target_row = await db.get(VideoJob, target.id)
        if was_paid:
            # Previously charged legacy clip after automatic check exhaustion.
            assert target.status == "completed"
            target_row.status = "failed"
            target_row.result_data = {**target_row.result_data, "motion_failure": "clip_check_unavailable"}
        else:
            assert target.status == "failed" and target.result_data["clip_review"]["status"] == "pending"
        asset = await db.get(FileAsset, target.output_asset_id)
        motion.objects.objects[asset.oss_key] = {"size": 500}
        starting_balance = (await db.get(CreditBalance, account_key)).balance
        prior = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"generate:{target.id}"))
        assert (prior is not None) == was_paid
    pending = await video.execute_generate(assemble_command, motion.ctx)
    assert "已转后台人工处理" in pending.output

    actor, _ = await seed_scope()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": actor, "role": "admin"}
    base = "/api/media-templates/admin/motion/clip-reviews"
    address = f"{base}/{target.id}/decision"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        assert (await client.get(base)).status_code == 403  # The live DB role still wins over token claims.
        async with get_db_session() as db:
            (await db.get(User, actor)).role = "admin"
        listing = await client.get(base)
        assert listing.status_code == 200, listing.text
        review = next(item for item in listing.json()["items"] if item["job_id"] == target.id)
        assert review["shot"] == 2 and review["batch_id"] == submitted.metadata["job_id"]
        if was_paid:
            assert review["review_id"] == f"legacy:{target.id}"
        preview = await client.get(f"{base}/{target.id}/preview")
        assert preview.status_code == 200 and preview.json()["media_url"].startswith("https://objects.invalid/")
        assert preview.headers["cache-control"] == "no-store"
        decision = "bad" if case.startswith("bad") else "retry"
        body = {"review_id": review["review_id"], "decision": decision, "reason": " "}
        assert (await client.post(address, json=body)).status_code == 422
        body["reason"] = "Checked the original generated clip."
        if postgres:
            attempts = await asyncio.gather(*(client.post(address, json=body) for _ in range(2)))
            assert sorted(result.status_code for result in attempts) == [200, 409]
            decided = next(result for result in attempts if result.status_code == 200)
        else:
            decided = await client.post(address, json=body)
        assert decided.status_code == 200, decided.text
        status = "bad" if decision == "bad" else "retry_requested"
        assert decided.json()["status"] == status and decided.json()["decided_by"] == actor
        assert decided.json()["decision_reason"] == body["reason"] and decided.json()["decided_at"]
        assert (await client.post(address, json=body)).status_code == 409
        assert target.id in {item["job_id"] for item in (await client.get(base, params={"status": status})).json()["items"]}

        target = next(job for job in await _children(motion) if job.id == target.id)
        async with get_db_session() as db:
            balance = (await db.get(CreditBalance, account_key)).balance
            audits = (await db.scalars(select(AuditLog).where(AuditLog.resource_id == target.id))).all()
            assert len(audits) == 1 and audits[0].user_id == actor
            reversals = (await db.scalars(select(CreditLedger).where(
                CreditLedger.workspace_id == motion.ctx.workspace_id, CreditLedger.kind == "usage_reversal",
            ))).all()
            refund = was_paid and decision == "bad"
            assert len(reversals) == int(refund)
            assert balance == starting_balance + (prior.credits if refund else 0)
            if refund:
                assert (await db.get(UsageEvent, prior.id)).status == "reversed"
                assert reversals[0].amount == prior.credits
        if decision == "bad":
            assert target.status == "failed" and motion_render.failure_reason(target) == "bad_segment"
            await video.execute_generate(assemble_command, motion.ctx)
            offer = await _offer({"segments": [draft["segments"][1]]}, motion, monkeypatch)
            approved = offer["payload"]["request"]
            assert approved["pending"] == [2] and approved["takes"][0]["attempt"] == 1
            assert approved["takes"][1]["attempt"] == 2
        else:
            assert target.status == "transfer_failed" and target.provider_task_id == review["provider_task_id"]
            assert target.result_data["transfer"]["attempts"] == 0 and probe.await_count == 2
            provider = AsyncMock(return_value={"status": "failed"} if case == "retry_unavailable" else response)
            monkeypatch.setattr(video, "_job_provider_status", provider)
            wake = AsyncMock()
            monkeypatch.setattr(job_recovery, "resume_conversation", wake)
            probe.side_effect = motion_assembly.BadSegment(2) if case == "retry_bad" else None
            assert await job_recovery._recover_job(target)
            assert provider.await_args.args[1].provider_task_id == review["provider_task_id"]
            if case == "retry_bad":
                async with get_db_session() as db:
                    bad = await db.get(VideoJob, target.id)
                    assert motion_render.failure_reason(bad) == "bad_segment"
                    assert (await db.get(UsageEvent, prior.id)).status == "reversed"
                    assert (await db.get(CreditBalance, account_key)).balance == starting_balance + prior.credits
            elif case != "retry_unavailable":
                wake.assert_awaited_once()
                probe.assert_awaited()
                assert probe.await_count == 3
                async with get_db_session() as db:
                    joined = await db.get(FileAsset, first.output_asset_id)
                    recovered_event = await db.scalar(select(UsageEvent).where(
                        UsageEvent.idempotency_key == f"generate:{target.id}",
                    ))
                    balance = (await db.get(CreditBalance, account_key)).balance
                    assert balance == starting_balance - (0 if was_paid else recovered_event.credits)
                    if was_paid:
                        assert recovered_event.id == prior.id
                monkeypatch.setattr(motion_assembly, "assemble", AsyncMock(return_value=joined))
                monkeypatch.setattr(video, "_attach_completed", AsyncMock())
                assert (await video.execute_generate(assemble_command, motion.ctx)).metadata["delivered_as"] == "final"
            else:
                fresh = next(item for item in (await client.get(base)).json()["items"] if item["job_id"] == target.id)
                assert fresh["reason"] == "provider_output_unavailable" and fresh["review_id"] != review["review_id"]
                assert (await client.post(address, json=body)).status_code == 409
    assert motion.provider.await_count == 2


@pytest.mark.parametrize("historical_debit", [False, True])
async def test_bad_completed_clip_reverses_only_its_debit(motion, monkeypatch, historical_debit, request):
    from api import billing as billing_api
    from billing import denomination, pricing_admin, refunds
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance
    from db.models.billing import CreditBalance, CreditLedger, UsageEvent

    if historical_debit:
        request.getfixturevalue("legacy_credit_denomination")
    await _confirmed_two(motion, monkeypatch)
    monkeypatch.setenv("BILLING_MODE", "enforce")
    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "0")
    workspace_id = motion.ctx.workspace_id
    initial = Decimal(100_000)
    started_at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        account = await lock_balance(db, workspace_id)
        await ensure_period_allowance(db, account, started_at)
        account.balance = initial
    submitted = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    first, second = await _children(motion)
    monkeypatch.setattr(video, "_copy_provider_video_to_oss", AsyncMock(return_value=500))
    monkeypatch.setattr(motion_assembly, "probe_clip", AsyncMock())
    for child in (first, second):
        stored = await video._finalize_segment(child, {"video_url": "https://fixture.invalid/clip.mp4"}, motion.ctx,
                                               SimpleNamespace(max_provider_output_bytes=10_000))
        assert stored.status == "completed"

    async with get_db_session() as db:
        charges = {}
        costs = {}
        for child in (first, second):
            event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"generate:{child.id}"))
            debit = await db.scalar(select(CreditLedger).where(CreditLedger.idempotency_key == f"usage:{event.id}"))
            assert event.status == "charged" and debit.amount == -event.credits < 0
            charges[child.id] = -debit.amount
            costs[child.id] = event.cost_credits
            if historical_debit and child.id == second.id:
                debit.created_at = started_at - timedelta(days=32)
        account = await db.get(CreditBalance, (workspace_id, "video"))
        assert account.balance == initial - sum(charges.values())
        multiplier = Decimal(300) if historical_debit else Decimal(1)
        account.balance *= multiplier
        original_ratio = denomination.video_ratio()
    current_ratio = original_ratio * multiplier
    for module in (denomination, billing_api, refunds):
        monkeypatch.setattr(module, "video_ratio", lambda: current_ratio)

    assemble = AsyncMock(side_effect=[motion_assembly._media_unavailable(), motion_assembly.BadSegment(2)])
    monkeypatch.setattr(motion_assembly, "assemble", assemble)
    parent_id = submitted.metadata["job_id"]
    command = video.VideoGenerateArgs(action="await_ready", job_id=parent_id)
    transient = await video.execute_generate(command, motion.ctx)
    assert transient.metadata["still_running"] is True
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert not parent.result_data.get("bad_clip_ids")
        processing = parent.result_data["soundtrack_processing"]
        parent.result_data = {**parent.result_data, "soundtrack_processing": {
            **processing, "next_retry_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
        }}
        account = await db.get(CreditBalance, (workspace_id, "video"))
        assert account.balance == (initial - sum(charges.values())) * multiplier
    result = await video.execute_generate(command, motion.ctx)
    first_assembly, second_assembly = assemble.await_args_list
    assert first_assembly.args == second_assembly.args
    assert (first_assembly.kwargs | {"assert_current": None}) == (second_assembly.kwargs | {"assert_current": None})
    assert motion.provider.await_count == 2
    assert result.metadata["segments"][0]["shot"] == 2
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        row = await db.get(Session, motion.ctx.session_id)
        approved = row.light_production["motion_adaptation"]["approved_request"]
    assert parent.result_data["bad_clip_ids"] == [second.id]
    # Another waiter might reach the same decision before it reads the first caller's result.
    jobs = {job.idempotency_key: job for job in (first, second)}
    await motion_batch._finish(motion.ctx, parent, approved, jobs, failures=result.metadata["segments"],
                               rejected_clip=second.id)

    async with get_db_session() as db:
        account = await db.get(CreditBalance, (workspace_id, "video"))
        assert account.balance == (initial - charges[first.id]) * multiplier
        events = {child.id: await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"generate:{child.id}"))
                  for child in (first, second)}
        good, bad = events[first.id], events[second.id]
        assert good.status == "charged" and good.credits == charges[first.id]
        assert bad.status == "reversed" and bad.credits == 0 and bad.cost_credits == costs[second.id]
        assert (await db.get(VideoJob, second.id)).result_data["credits"] == "0"
        [reversal] = (await db.scalars(select(CreditLedger).where(CreditLedger.workspace_id == workspace_id,
                                                                CreditLedger.kind == "usage_reversal"))).all()
        assert reversal.reference_id == bad.id and reversal.amount == charges[second.id] * multiplier
        assert reversal.credits_per_cny == current_ratio
        assert (await db.scalar(select(CreditLedger.amount).where(
            CreditLedger.idempotency_key == f"usage:{bad.id}",
        ))) == -charges[second.id]
        term = SimpleNamespace(id="current", workspace_id=workspace_id, starts_at=started_at,
                               ends_at=started_at + timedelta(days=30), cancelled_at=None)
        at = datetime.now(timezone.utc)
        _, used = await refunds._video_grant_and_spend(db, term, at)
        assert used == charges[first.id] * multiplier
        if historical_debit:
            previous = SimpleNamespace(id="previous", workspace_id=workspace_id, cancelled_at=None,
                                       starts_at=started_at - timedelta(days=40), ends_at=started_at)
            assert (await refunds._video_grant_and_spend(db, previous, at))[1] == 0
        price_key = pricing_admin.ItemKey.for_usage(good.kind, good.model_id).key
        totals = (await pricing_admin._usage_by_key(db, started_at))[price_key]
        assert totals["cost_credits"] == sum((cost or Decimal(0) for cost in costs.values()))
        assert totals["charged_events"] == 1
    summary = await billing_api.summary({"id": workspace_id}, billing_api.UsageDateRange(None, None),
                                        kind="video_generate", user={"user_id": motion.ctx.user_id})
    assert Decimal(summary["total_credits"]) == Decimal(summary["charged_credits"]) == charges[first.id] * multiplier


async def test_legacy_bad_completed_clip_allows_explicit_retry_without_redispatching_good_clip(motion, monkeypatch):
    draft, _ = await _confirmed_two(motion, monkeypatch)
    command = video.VideoGenerateArgs(action="submit_motion")
    submitted = await video.execute_generate(command, motion.ctx)
    first, second = await _children(motion)
    await _settle(first, "completed")
    await _settle(second, "completed")
    monkeypatch.setattr(motion_assembly, "assemble", AsyncMock(side_effect=motion_assembly.BadSegment(2)))
    waited = await video.execute_generate(video.VideoGenerateArgs(action="await_ready", job_id=submitted.metadata["job_id"]), motion.ctx)
    assert waited.metadata["segments"][0]["shot"] == 2
    retry = await _offer({"segments": [draft["segments"][1]]}, motion, monkeypatch)
    assert retry["payload"]["request"]["pending"] == [2]
    await _answer(motion, retry)
    await video.execute_generate(command, motion.ctx)
    assert motion.provider.await_count == 3 and len(await _children(motion)) == 3


@pytest.mark.parametrize("cancelled_by_old_release", [False, True])
async def test_complete_clips_still_assemble_after_cancel(motion, monkeypatch, cancelled_by_old_release):
    await _confirmed_two(motion, monkeypatch)
    submitted = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    parent_id = submitted.metadata["job_id"]
    jobs = await _children(motion)
    for job in jobs:
        await _settle(job, "completed")
    async with get_db_session() as db:
        asset = FileAsset(id=uuid4().hex, user_id=motion.ctx.user_id, workspace_id=motion.ctx.workspace_id,
                          session_id=motion.ctx.session_id, name="final.mp4", mime="video/mp4", oss_key="test/final",
                          size=500, status="ready", created_at=datetime.now(timezone.utc))
        db.add(asset)
        if cancelled_by_old_release:
            (await db.get(VideoJob, parent_id)).status = "cancelled"
    monkeypatch.setattr(motion_assembly, "assemble", AsyncMock(return_value=asset))
    action = "await_ready" if cancelled_by_old_release else "cancel"
    returned = await video.execute_generate(video.VideoGenerateArgs(action=action, job_id=parent_id), motion.ctx)
    assert returned.metadata["asset_id"] == asset.id and returned.metadata["delivered_as"] == "final"
    assert motion.provider.await_count == 2


async def test_failed_local_payload_is_retryable_but_cancel_waits_for_unknown_provider_receipt(motion, monkeypatch):
    from tool import video_providers

    draft, _ = await _confirmed_two(motion, monkeypatch)
    build = video_providers.build_payload

    def fail_one(*args, **kwargs):
        if "Baker waves." in kwargs["prompt"]:
            raise ValueError("simulated local payload failure")
        return build(*args, **kwargs)

    monkeypatch.setattr(video_providers, "build_payload", fail_one)
    command = video.VideoGenerateArgs(action="submit_motion")
    submitted = await video.execute_generate(command, motion.ctx)
    first, second = await _children(motion)
    assert motion.provider.await_count == 1 and motion_render.failure_reason(second) == "not_sent"
    assert second.result_data.get("provider_send_started") is None
    # Model a durable before-POST marker without a provider receipt.
    async with get_db_session() as db:
        running = await db.get(VideoJob, first.id)
        running.status, running.provider_task_id = "submitting", None
    cancelled = await video.execute_generate(video.VideoGenerateArgs(action="cancel", job_id=submitted.metadata["job_id"]), motion.ctx)
    assert cancelled.metadata["failure_code"] == "motion_cancel_pending"
    await _settle(first, "completed")
    await video.execute_generate(video.VideoGenerateArgs(action="await_ready", job_id=submitted.metadata["job_id"]), motion.ctx)
    retry = await _offer({"segments": [draft["segments"][1]]}, motion, monkeypatch)
    assert retry["payload"]["request"]["pending"] == [2]


async def test_whole_batch_balance_accounts_for_existing_holds_and_never_partially_sends(motion, monkeypatch):
    from billing import media
    from billing.service import lock_balance
    from billing.subscriptions import ensure_period_allowance

    _, payload = await _confirmed_two(motion, monkeypatch)
    total = Decimal(payload["credits"])
    held = total / 2
    key = uuid4().hex
    now = datetime.now(timezone.utc)
    monkeypatch.setenv("BILLING_MODE", "enforce")
    async with get_db_session() as db:
        account = await lock_balance(db, motion.ctx.workspace_id)
        await ensure_period_allowance(db, account, now)
        account.balance = total
        db.add(VideoJob(id=key, user_id=motion.ctx.user_id, session_id=motion.ctx.session_id,
                        kind="segment", model="m", idempotency_key=key, status="queued", result_data={},
                        request_data={"balance_hold": str(held), "billing_quote": {"snapshot": {
                            "credits_per_cny": str(media.video_ratio()),
                        }}}, created_at=now, updated_at=now))
    command = video.VideoGenerateArgs(action="submit_motion")
    refused = await video.execute_generate(command, motion.ctx)
    assert refused.metadata["failure_code"] == "INSUFFICIENT_CREDITS"
    motion.provider.assert_not_awaited()
    async with get_db_session() as db:
        assert await motion_batch.parent_for(db, motion.ctx.session_id, motion.ctx.user_id, motion.prefix) is None
        (await lock_balance(db, motion.ctx.workspace_id)).balance = total + held

    prices_at_send = []

    async def provider(*_, **__):
        async with get_db_session() as db:
            prices_at_send.append(await media.workspace_in_flight(db, motion.ctx.workspace_id))
        return {"task_id": "stub", "status": "processing"}

    motion.provider.side_effect = provider
    accepted = await video.execute_generate(command, motion.ctx)
    assert accepted.metadata["job_id"] and motion.provider.await_count == 2
    assert prices_at_send == [total + held, total + held]


async def test_recent_hold_counts_for_reused_motion_batch(motion):
    from billing import media
    from billing.denomination import video_ratio

    now = datetime.now(timezone.utc)
    old = now - timedelta(days=2)
    async with get_db_session() as db:
        for kind, stamp, request in [
            ("render", now, {"motion_batch": motion.prefix, "balance_hold": "100"}),
            ("render", old, {"motion_batch": motion.prefix, "balance_hold": "50"}),
            ("segment", now, {"balance_hold": "20"}),
        ]:
            job_id = f"review-motion-hold-{uuid4().hex[:16]}"
            db.add(VideoJob(id=job_id, user_id=motion.ctx.user_id, session_id=motion.ctx.session_id,
                            kind=kind, idempotency_key=job_id, model="test-video", status="in_progress",
                            request_data={**request, "billing_quote": {"snapshot": {"credits_per_cny": str(video_ratio())}}},
                            created_at=old, updated_at=stamp))
        await db.flush()
        assert await media.workspace_in_flight(db, motion.ctx.workspace_id) == Decimal("100")


@pytest.mark.parametrize("reprice", [False, True])
async def test_recovery_records_missing_part_after_restart_without_sending_anything(motion, monkeypatch, reprice):
    from video import job_recovery

    draft, _ = await _confirmed_two(motion, monkeypatch)
    execute = video.execute_generate
    first_sent = asyncio.Event()

    async def interrupted(args, ctx, **options):
        if isinstance(args, video.MotionTake) and args.action == "submit":
            if args.shot == 2:
                await first_sent.wait()
                raise asyncio.CancelledError
            try:
                return await execute(args, ctx, **options)
            finally:
                first_sent.set()
        return await execute(args, ctx, **options)

    command = video.VideoGenerateArgs(action="submit_motion")
    with monkeypatch.context() as patch:
        patch.setattr(video, "execute_generate", interrupted)
        # The interruption targets only the second send. The first receipt
        # remains durable and stands in for a successful take before restart.
        with pytest.raises(asyncio.CancelledError):
            await execute(command, motion.ctx)
    [child] = await _children(motion)
    await _settle(child, "completed")
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        parent = await motion_batch.parent_for(db, motion.ctx.session_id, motion.ctx.user_id, motion.prefix)
        parent.updated_at = now - timedelta(minutes=4)
        parent_id = parent.id
        first_wake_key = job_recovery._wake_key_base(parent)
    wake = AsyncMock()
    monkeypatch.setattr(job_recovery, "resume_conversation", wake)
    await job_recovery.sweep()
    assert any(call.args[0].id == parent_id for call in wake.await_args_list)
    assert motion.provider.await_count == 1
    assert (await execute(command, motion.ctx)).metadata["status"] == "failed"
    waited = await execute(video.VideoGenerateArgs(action="await_ready", job_id=parent_id), motion.ctx)
    assert waited.metadata["segments"] == [{"shot": 2, "reason": motion_batch._NOT_DISPATCHED, "submission_unknown": False}]
    offer = (await _offer({}, motion, monkeypatch, action="reprice") if reprice else
             await _offer({"segments": [draft["segments"][1]]}, motion, monkeypatch))
    await _answer(motion, offer)
    await execute(command, motion.ctx)
    assert motion.provider.await_count == 2
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id)
        assert job_recovery._wake_key_base(parent) != first_wake_key


async def test_admission_recovery_pages_past_failed_candidates(motion, monkeypatch):
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        ids = [f"stale-motion-{uuid4().hex[:16]}" for _ in range(3)]
        for i, job_id in enumerate(ids):
            updated = now - timedelta(minutes=10 - i)
            db.add(VideoJob(id=job_id, user_id=motion.ctx.user_id, session_id=motion.ctx.session_id,
                            kind="render", idempotency_key=job_id, model="test-video", status="in_progress",
                            request_data={"motion_batch": motion.prefix}, result_data={},
                            created_at=updated, updated_at=updated))

    async def recover(candidate, _now):
        if candidate.id == ids[0]:
            raise RuntimeError("this batch is malformed")
        return SimpleNamespace(id=candidate.id, status="failed", result_data={"completion_delivery_pending": True})

    monkeypatch.setattr(motion_batch, "_ADMISSIONS_PER_SWEEP", 2)
    monkeypatch.setattr(motion_batch, "_admissions_scan_after", None)
    monkeypatch.setattr(motion_batch, "_recover_admission", recover)
    assert [job.id for job in await motion_batch.recover_stale_admissions()] == [ids[1]]
    assert [job.id for job in await motion_batch.recover_stale_admissions()] == [ids[2]]
    async with get_db_session() as db:
        for job_id in ids:
            await db.delete(await db.get(VideoJob, job_id))


async def test_soundtrack_recovery_pages_by_due_and_job_past_errors_and_early_returns(motion, monkeypatch):
    now = datetime.now(timezone.utc)
    due = now - timedelta(minutes=2)
    ids = [f"due-motion-{index}-{uuid4().hex[:10]}" for index in range(3)]
    async with get_db_session() as db:
        for job_id in ids:
            db.add(VideoJob(id=job_id, user_id=motion.ctx.user_id, session_id=motion.ctx.session_id,
                            kind="render", idempotency_key=job_id, model="test-video", status="in_progress",
                            request_data={"motion_batch": motion.prefix}, result_data={"soundtrack_processing": {
                                "next_retry_at": due.isoformat(),
                            }}, created_at=due, updated_at=due))

    resumed = []

    async def recover(ctx, candidate, *, background):
        assert background and ctx.workspace_id == motion.ctx.workspace_id
        resumed.append(candidate.id)
        if candidate.id == ids[0]:
            raise RuntimeError("this batch cannot be loaded")
        # Deliberately leave the second job due, as an active child would do.

    monkeypatch.setattr(motion_batch, "_soundtrack_recoveries", {})
    monkeypatch.setattr(motion_batch, "_soundtrack_scan_after", None)
    monkeypatch.setattr(motion_batch, "await_result", recover)
    try:
        for expected in (ids[:2], ids[2:], ids[1:]):
            resumed.clear()
            await motion_batch.recover_soundtracks()
            await asyncio.gather(*list(motion_batch._soundtrack_recoveries.values()))
            assert resumed == expected and not motion_batch._soundtrack_recoveries
        async with get_db_session() as db:
            attempts = (await db.get(VideoJob, ids[0])).result_data["soundtrack_processing"]
            assert attempts["delivery_failures"] == 1 and attempts["next_retry_at"] > now.isoformat()
    finally:
        async with get_db_session() as db:
            for job_id in ids:
                await db.delete(await db.get(VideoJob, job_id))


@pytest.mark.parametrize("failure", ["query", "wake", "soundtrack", "workshop"])
async def test_batch_recovery_error_does_not_stop_other_delivery(motion, monkeypatch, failure):
    from light import motion_workshop
    from video import job_recovery

    parents = [SimpleNamespace(id="broken"), SimpleNamespace(id="next")]
    scan = AsyncMock(return_value=parents)
    wake = AsyncMock(side_effect=[RuntimeError("wake unavailable"), True])
    soundtrack = AsyncMock(side_effect=RuntimeError("soundtrack scan unavailable") if failure == "soundtrack" else None)
    workshop = AsyncMock(side_effect=RuntimeError("workshop scan unavailable") if failure == "workshop" else None)
    if failure == "query":
        scan.side_effect = RuntimeError("batch scan unavailable")
    retry_delivery = AsyncMock()
    first = AsyncMock()
    monkeypatch.setattr(motion_batch, "recover_stale_admissions", scan)
    monkeypatch.setattr(motion_batch, "recover_soundtracks", soundtrack)
    monkeypatch.setattr(motion_workshop, "sweep_soundtrack_samples", workshop, raising=False)
    monkeypatch.setattr(job_recovery, "resume_conversation", wake)
    monkeypatch.setattr(job_recovery, "resume_unattached_completions", retry_delivery)
    monkeypatch.setattr(job_recovery.first_video, "sweep_unfinished", first)
    await job_recovery.sweep()
    if failure == "query":
        wake.assert_not_awaited()
    else:
        assert [call.args[0].id for call in wake.await_args_list] == ["broken", "next"]
    retry_delivery.assert_awaited_once()
    first.assert_awaited_once()
    soundtrack.assert_awaited_once()
    workshop.assert_awaited_once()


@pytest.mark.parametrize("late_status", ["processing", "completed"])
async def test_late_batch_post_does_not_revive_a_recovered_shot(motion, monkeypatch, late_status):
    from billing.media import workspace_in_flight

    await _confirmed_two(motion, monkeypatch)
    posting, reply = asyncio.Event(), asyncio.Event()
    execute = video.execute_generate

    async def hold_second(args, ctx, **options):
        if isinstance(args, video.MotionTake) and args.action == "submit" and args.shot == 2:
            await asyncio.wait_for(reply.wait(), 5)
        return await execute(args, ctx, **options)

    async def send(*_args, **_kwargs):
        posting.set()
        await asyncio.wait_for(reply.wait(), 5)
        return {"task_id": "accepted-too-late", "status": late_status}

    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "0")
    monkeypatch.setattr(video, "execute_generate", hold_second)
    monkeypatch.setattr(video, "_finalize_segment", AsyncMock())
    motion.provider.side_effect = send
    submit = asyncio.create_task(execute(video.VideoGenerateArgs(action="submit_motion"), motion.ctx))
    try:
        await asyncio.wait_for(posting.wait(), 5)
        [child] = await _children(motion)
        assert child.result_data["provider_send_started"] is True
        now = datetime.now(timezone.utc)
        async with get_db_session() as db:
            parent = await motion_batch.parent_for(db, motion.ctx.session_id, motion.ctx.user_id, motion.prefix)
            parent.updated_at = (await db.get(VideoJob, child.id)).updated_at = now - timedelta(minutes=4)
            assert await workspace_in_flight(db, motion.ctx.workspace_id) > 0
        recovered = await motion_batch._recover_admission(parent, now)
        assert recovered.status == "failed"
        assert recovered.request_data["motion_balance_holds"] == {}
    finally:
        reply.set()
        await submit
    [child] = await _children(motion)
    assert child.status == "failed" and child.provider_task_id is None
    assert child.result_data["motion_failure"] == "submission_unknown"
    async with get_db_session() as db:
        assert await workspace_in_flight(db, motion.ctx.workspace_id) == 0
    video._finalize_segment.assert_not_awaited()
    motion.provider.assert_awaited_once()
