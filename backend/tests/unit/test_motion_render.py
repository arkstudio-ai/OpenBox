"""The pinned motion contract at the ordinary validate and submit entry points."""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from api.assets import _owned_asset
from core.config import OpenBoxConfig
from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.media_template import MediaTemplate, MediaTemplateEdition
from db.models.part import Part
from db.models.session import Session
from db.models.video_job import VideoJob
from light.media_motion_spec import MotionSpec
from light import motion_render
from session.session import create_assistant_message, create_session, create_user_message
from tests.unit.test_v1_routes import seed_scope
from tool import video_production as video, video_providers
from tool.tool import ToolContext
from tool.video_jusuanhub import METASO_MODEL


class Objects:
    def __init__(self):
        self.objects = {"media-templates/motion/test/whitebox.mp4": {"size": 500}}
        self.copies = []

    async def head(self, key):
        return self.objects.get(key)

    async def copy(self, source, dest):
        self.copies.append((source, dest))
        self.objects[dest] = self.objects[source]
        return self.objects[dest]

    def presign_get(self, key, **_kwargs):
        return f"https://objects.invalid/{key}"


@pytest.fixture
async def motion(monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "off")
    config = OpenBoxConfig.model_validate({
        "provider": {"metaso": {"api_key": "offline-test-only", "base_url": "https://metaso.cn/api/minimax"}},
        "video_generation": {"model": "ordinary-model", "dedupe": False, "models": [{
            "id": METASO_MODEL, "provider": "metaso", "channel": "jusuanhub", "resolutions": ["768p", "1080p"],
        }]},
    })
    monkeypatch.setattr("core.config.get_config", lambda: config)
    provider = AsyncMock(return_value={"task_id": "offline-generation", "status": "processing"})
    monkeypatch.setattr(video_providers, "submit", provider)
    objects = Objects()
    monkeypatch.setattr("core.oss.get_oss", lambda: objects)
    monkeypatch.setattr(motion_render, "get_oss", lambda: objects)
    user_id, workspace_id = await seed_scope()
    other_user, other_workspace = await seed_scope()
    session = await create_session(model="test/chat", agent="build", title="motion test",
                                   user_id=user_id, workspace_id=workspace_id)
    ctx = ToolContext(session_id=session.id, user_id=user_id, workspace_id=workspace_id)
    now = datetime.now(timezone.utc)
    template_id = uuid4().hex
    edition_id = uuid4().hex
    key = "media-templates/motion/test/whitebox.mp4"
    original = "media-templates/motion/test/private-original.mp4"
    conversion = "Retarget the original scene to gray mannequins."
    spec = MotionSpec.model_validate({
        "segments": [{"whitebox_key": key, "duration_sec": 15, "aspect_ratio": "16:9", "action": "Chase"}],
        "skeleton": [{"key": "speech", "fact": "Only the hero speaks.", "max_chars": 6},
                     {"key": "ending", "fact": "Kneel and reveal."}],
        "core": "Reveal the prized item.",
        "needs": {"hero_image": "required", "product_image": "required"},
        "samples": [{"output_key": "media-templates/motion/test/output.mp4", "prompt": "Chase and reveal the prize.",
                     "mapping": {"speech": "The baker", "ending": "the dessert"}, "model": METASO_MODEL}],
        "source": {"original_key": original, "whitebox_prompt": conversion},
    })
    pinned = {"id": edition_id, "video_spec": spec.video_spec(), "motion_spec": spec.public_spec()}
    prefix = f"light:{session.id}:2"
    form = {"media_template": pinned, "revision": 2, "run": {"action": "render", "job_prefix": prefix}}
    assets = {name: f"{name}-{uuid4().hex[:16]}" for name in ("hero", "product", "outside", "other_video", "source")}
    async with get_db_session() as db:
        for name, asset_id in assets.items():
            db.add(FileAsset(id=asset_id, user_id=other_user if name == "source" else user_id,
                             workspace_id=other_workspace if name in {"outside", "source"} else workspace_id,
                             session_id=session.id, name=name, oss_key=f"test/{asset_id}", size=400, status="ready",
                             mime="video/mp4" if name in {"other_video", "source"} else "image/jpeg", created_at=now))
        db.add(MediaTemplate(id=template_id, owner_id=other_user, workspace_id=other_workspace, entry_id="video"))
        await db.flush()
        db.add(MediaTemplateEdition(id=edition_id, template_id=template_id, version=1, source_session_id=session.id,
                                    source_asset_id=assets["source"], title="Motion", recipe="{}", video_spec=spec.video_spec(),
                                    motion_spec=spec.model_dump(mode="json"), status="listed", created_at=now))
        row = await db.get(Session, session.id)
        row.light_production = form
        # The merchant's former selection conflicts with the template lock.
        row.video_model, row.video_resolution = "ordinary-model", "720p"
    whitebox = await motion_render.ensure_whitebox(ctx, pinned)
    request = {
        "prompt": "(S1) says <d>[Chinese] 别追了！</d>", "model": METASO_MODEL, "resolution": "768p", "ratio": "16:9",
        "duration": 15, "generate_audio": True, "shot": 1, "motion_mapping": {"speech": "Baker", "ending": "Show bun"},
        "spoken_lines": [{"speaker": "hero", "text": "别追了！"}],
        "motion_image_roles": {"hero_image": assets["hero"], "product_image": assets["product"]},
        "input_assets": [{"asset_id": whitebox, "role": "reference_video"},
                         {"asset_id": assets["hero"], "role": "reference_image"},
                         {"asset_id": assets["product"], "role": "reference_image"}],
    }
    return SimpleNamespace(ctx=ctx, pinned=pinned, form=form, prefix=prefix, key=key, original=original, conversion=conversion,
                           objects=objects, provider=provider, whitebox=whitebox, assets=assets, request=request)


async def confirm(motion, args, credits="0"):
    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id)
        row.light_production = {**motion.form, "motion_adaptation": {
            "revision": motion.form["revision"], "edition_id": motion.pinned["id"],
            "approved_request": motion_render.request_payload(args), "approved_credits": credits,
        }}


async def test_whitebox_copy_is_idempotent_and_read_only(motion):
    assert await motion_render.ensure_whitebox(motion.ctx, motion.pinned) == motion.whitebox
    [(source, destination)] = motion.objects.copies
    assert source == motion.key and destination.split("/")[:3] == ["assets", motion.ctx.user_id, motion.whitebox]
    async with get_db_session() as db:
        row = await _owned_asset(db, motion.whitebox, motion.ctx.user_id, motion.ctx.workspace_id)
        assert row.transient and row.session_id == motion.ctx.session_id and row.meta["has_audio"] is False
        with pytest.raises(HTTPException, match="read-only"):
            await _owned_asset(db, motion.whitebox, motion.ctx.user_id, motion.ctx.workspace_id, for_update=True)


@pytest.mark.parametrize("field,value,reason", [
    ("duration", 14, "固定 15 秒"),
    ("ratio", "9:16", "16:9"),
    ("model", "ordinary-model", "固定使用"),
    ("resolution", "720p", "画质"),
    ("motion_mapping", {"speech": "Baker"}, "骨架项"),
    ("motion_mapping", {"speech": "Baker", "ending": "Bun", "extra": "item"}, "骨架项"),
    ("motion_mapping", {"speech": "Baker", "ending": " "}, "骨架项"),
    ("spoken_lines", [], "逐句"),
    ("no_speech", True, "只能选一个"),
    ("spoken_line", "别追了！", "逐句"),
    ("prompt", "The pursuer says <d>[Chinese] 停下</d>", "完全一致"),
    ("prompt", "original_key <d>[Chinese] 别追了！</d>", "制作资料"),
    ("prompt", "media-templates/motion/test/private-original.mp4 <d>[Chinese] 别追了！</d>", "制作资料"),
    ("prompt", "Retarget the original scene to gray mannequins. <d>[Chinese] 别追了！</d>", "制作资料"),
    ("motion_image_roles", {}, "需要 hero_image"),
])
@pytest.mark.parametrize("action", ["validate", "submit"])
async def test_motion_rejects_invalid_fields(motion, action, field, value, reason):
    args = video.VideoGenerateArgs(action=action, idempotency_key=f"{motion.prefix}:shot1",
                                  **{**motion.request, field: value})
    if action == "submit":
        await confirm(motion, args)
    result = await video.execute_generate(args, motion.ctx)
    assert result.metadata["validation_failed"] and reason in result.output
    motion.provider.assert_not_awaited()


@pytest.mark.parametrize("invalid,reason", [
    ("no_video", "恰好一个"), ("double_video", "恰好一个"), ("different_video", "下发的白模"),
    ("first_frame", "首帧或尾帧"), ("last_frame", "首帧或尾帧"), ("outside", "当前商家"),
    ("no_product", "需要 product_image"),
])
async def test_motion_rejects_incorrect_reference_roles(motion, invalid, reason):
    request = motion.request
    refs = request["input_assets"]
    if invalid == "no_video":
        request["input_assets"] = refs[1:]
    elif invalid == "double_video":
        refs.append(refs[0].copy())
    elif invalid == "outside":
        refs[1]["asset_id"] = request["motion_image_roles"]["hero_image"] = motion.assets["outside"]
    elif invalid == "different_video":
        refs[0]["asset_id"] = motion.assets["other_video"]
    elif invalid == "no_product":
        refs.pop()
        request["motion_image_roles"].pop("product_image")
    else:
        refs[1]["role"] = invalid
    args = video.VideoGenerateArgs(action="validate", **request)
    result = await video.execute_generate(args, motion.ctx)
    assert result.metadata["validation_failed"] and reason in result.output
    motion.provider.assert_not_awaited()


async def test_motion_speaker_and_length_rules(motion):
    with pytest.raises(ValueError, match="hero"):
        video.VideoGenerateArgs(action="validate", **{**motion.request,
            "spoken_lines": [{"speaker": "bystander", "text": "别追了！"}]})
    long = "今天这是最后一份啦"
    args = video.VideoGenerateArgs(action="validate", **{**motion.request,
        "prompt": f"(S1) says <d>[Chinese] {long}</d>", "spoken_lines": [{"speaker": "hero", "text": long}]})
    result = await video.execute_generate(args, motion.ctx)
    assert result.metadata["validation_failed"] and "最多 6 字" in result.output

    args = video.VideoGenerateArgs(action="validate", **{**motion.request, "prompt": "Nobody speaks.",
                                                        "spoken_lines": [], "no_speech": True})
    assert (await video.execute_generate(args, motion.ctx)).metadata["valid"] is True


async def test_confirmation_quote_matches_stubbed_h3_submit_and_reuses_original_take(motion, monkeypatch):
    validated = await video.execute_generate(video.VideoGenerateArgs(action="validate", **motion.request), motion.ctx)
    assert validated.metadata["valid"], validated.output
    estimate = validated.metadata["quote"]
    assert estimate["reference_seconds"] == estimate["output_seconds"] == 15
    assert Decimal(estimate["credits"]) > 0
    args = video.VideoGenerateArgs(action="submit", idempotency_key=f"{motion.prefix}:shot1", **motion.request)
    refused = await video.execute_generate(args, motion.ctx)
    assert refused.metadata["validation_failed"] and "已确认" in refused.output
    await confirm(motion, args, str(Decimal(estimate["credits"]) + 1))
    changed_price = await video.execute_generate(args, motion.ctx)
    assert changed_price.metadata["validation_failed"] and "报价已变更" in changed_price.output
    motion.provider.assert_not_awaited()
    await confirm(motion, args, estimate["credits"])
    result = await video.execute_generate(args, motion.ctx)
    assert "job_id" in result.metadata, result.output
    motion.provider.assert_awaited_once()
    route, path, payload = motion.provider.await_args.args
    assert (route.model, path, payload["duration"], payload["ratio"], payload["resolution"]) == (
        METASO_MODEL, "/v2/video_generation", 15, "16:9", "768P")
    assert [part.get("role") for part in payload["content"]] == [None, "reference_video", "reference_image", "reference_image"]
    assert motion.whitebox in payload["content"][1]["video_url"]["url"]
    assert motion.key not in str(payload) and motion.original not in str(payload) and motion.conversion not in str(payload)

    async with get_db_session() as db:
        job = await db.scalar(select(VideoJob).where(VideoJob.id == result.metadata["job_id"]))
        quote = job.request_data["billing_quote"]
        assert quote["credits"] == estimate["credits"]
        assert quote["snapshot"]["inputs"]["video_seconds"] == 15
        assert Decimal(quote["snapshot"]["inputs"]["fee"]) == Decimal(quote["snapshot"]["per_second"]) * 15

    unavailable_price = AsyncMock(side_effect=AssertionError("existing motion takes must bypass repricing"))
    monkeypatch.setattr(motion_render, "quote", unavailable_price)
    repeat = await video.execute_generate(args, motion.ctx)
    assert repeat.metadata["idempotent_reuse"] and repeat.metadata["job_id"] == result.metadata["job_id"]
    motion.provider.assert_awaited_once()
    unavailable_price.assert_not_awaited()


async def test_motion_completion_attaches_once_as_a_final_video(motion, monkeypatch):
    from video import job_recovery

    ctx = motion.ctx
    now = datetime.now(timezone.utc)
    output_id = f"result-{uuid4().hex}"
    job_id = f"video-{uuid4().hex}"
    async with get_db_session() as db:
        db.add(FileAsset(id=output_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                         session_id=ctx.session_id, name="motion-result.mp4", oss_key=f"test/{output_id}",
                         size=500, mime="video/mp4", status="ready", created_at=now))
        await db.flush()
        job = VideoJob(id=job_id, user_id=ctx.user_id, session_id=ctx.session_id, kind="segment",
                       idempotency_key=f"{motion.prefix}:shot1", model=METASO_MODEL, output_asset_id=output_id,
                       status="completed", provider_task_id="offline-completion", attempt=1,
                       request_data={"shot": 1, "motion_approval_hash": "stored-on-submit", "submit_run_id": "test-run"},
                       result_data={"completion_delivery_pending": True}, created_at=now, updated_at=now, completed_at=now)
        db.add(job)

    inbox = AsyncMock(return_value=SimpleNamespace(created=True, state="accepted"))
    monkeypatch.setattr(job_recovery, "_accept_idle_completion", inbox)
    assert await job_recovery.resume_conversation(job, wake_inbox=False)
    assert f'video_generate(action="status", job_id="{job_id}")' in inbox.await_args.args[1]["prompt"]

    user = await create_user_message(session_id=ctx.session_id, text="生成", user_id=ctx.user_id)
    assistant = await create_assistant_message(ctx.session_id, user.id, model_id=None, agent="build", user_id=ctx.user_id)
    ctx.message_id = assistant.id
    action = video.VideoGenerateArgs(action="await_ready", job_ids=[job_id])
    first = await video.execute_generate(action, ctx)
    assert first.title == "Final motion video ready"
    assert first.metadata["jobs"] == [{"job_id": job_id, "shot": 1, "status": "completed",
                                     "asset_id": output_id, "delivered_as": "final"}]
    second = await video.execute_generate(video.VideoGenerateArgs(action="status", job_id=job_id), ctx)
    assert second.metadata["status"] == "completed"

    async with get_db_session() as db:
        parts = (await db.scalars(select(Part).where(Part.message_id == assistant.id))).all()
        [card] = [p.data for p in parts if p.data.get("asset_id") == output_id]
        assert card["relation"]["role"] == "final" and card["relation"]["kind"] == "video_final"
        assert (await db.get(VideoJob, job_id)).attached_message_id == assistant.id
