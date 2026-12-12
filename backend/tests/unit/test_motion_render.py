"""The pinned motion contract at the ordinary validate and submit entry points."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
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
from light import media_templates, motion_render
from question.question import QuestionSuspended
from session.session import create_assistant_message, create_session, create_user_message
from tests.unit.test_v1_routes import seed_scope
from tool import motion_adapt, video_production as video, video_providers
from tool.tool import ToolContext
from tool.video_jusuanhub import METASO_MODEL


class Objects:
    def __init__(self):
        self.objects = {"media-templates/motion/test/whitebox.mp4": {"size": 500}}
        self.blobs = {}
        self.copies = []

    async def head(self, key):
        return self.objects.get(key)

    async def head_object_info(self, key, **_kwargs):
        if key in self.blobs:
            data = self.blobs[key]
            return {"size": len(data), "etag": sha256(data).hexdigest()}
        return await self.head(key)

    async def get_object_chunks(self, key, *, if_match=None, **_kwargs):
        from core.oss import OssError

        data = self.blobs[key]
        if if_match is not None and sha256(data).hexdigest() != if_match:
            raise OssError(412, "PreconditionFailed", "", "")
        yield data

    async def put_object(self, key, data, *, forbid_overwrite, **_kwargs):
        assert forbid_overwrite
        if key in self.blobs:
            return ""
        self.blobs[key] = data
        return sha256(data).hexdigest()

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
        "provider": {
            "metaso": {"api_key": "offline-test-only", "base_url": "https://metaso.cn/api/minimax"},
            "test": {"api_key": "offline-test-only", "base_url": "https://video.invalid"},
        },
        "video_generation": {"model": "ordinary-model", "dedupe": False, "models": [
            {"id": METASO_MODEL, "provider": "metaso", "channel": "jusuanhub", "resolutions": ["768p", "1080p"]},
            {"id": "ordinary-model", "provider": "test", "channel": "ark", "resolutions": ["720p"]},
        ]},
    })
    monkeypatch.setattr("core.config.get_config", lambda: config)
    provider = AsyncMock(return_value={"task_id": "offline-generation", "status": "processing"})
    monkeypatch.setattr(video_providers, "submit", provider)
    objects = Objects()
    monkeypatch.setattr("core.oss.get_oss", lambda: objects)
    monkeypatch.setattr("light.motion_voice.get_oss", lambda: objects)
    monkeypatch.setattr(motion_render, "get_oss", lambda: objects)
    user_id, workspace_id = await seed_scope()
    other_user, other_workspace = await seed_scope()
    session = await create_session(model="test/chat", agent="build", title="motion test",
                                   user_id=user_id, workspace_id=workspace_id)
    ctx = ToolContext(session_id=session.id, user_id=user_id, workspace_id=workspace_id, guided_video_render=True)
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
    form = {"media_template": pinned, "revision": 2, "run": {"action": "render", "job_prefix": prefix, "revision": 2}}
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
        row.light_entry = "video"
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


async def test_pause_freezes_merchant_form_confirmation_and_uploads(motion, monkeypatch):
    from api import assets
    from light import production, production_form as forms
    from light.mode import LightError

    current = {"user_id": motion.ctx.user_id, "workspace_id": motion.ctx.workspace_id}
    receipt = {**motion.form, "run": {**motion.form["run"], "id": "previous-run"}}
    untouched = {**receipt, "motion_adaptation": {"revision": receipt["revision"],
                 "edition_id": motion.pinned["id"], "idea": "original", "idea_id": "1"}}
    put = AsyncMock(side_effect=AssertionError("paused upload issued a ticket"))
    monkeypatch.setattr(motion.objects, "presign_put", put, raising=False)
    monkeypatch.setattr(assets, "get_oss", lambda: motion.objects)
    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id)
        row.light_production = untouched
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
    with pytest.raises(LightError) as edit:
        await production.edit(*current.values(), motion.ctx.session_id,
                              forms.EditForm(revision=receipt["revision"], asset_ids=[motion.assets["hero"]]))
    assert edit.value.code == "MOTION_ADMISSIONS_PAUSED"
    refused = await motion_adapt.execute(motion_adapt.Args(action="reprice"), motion.ctx)
    assert refused.metadata["failure_code"] == "MOTION_ADMISSIONS_PAUSED"
    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id)
        result = await motion_adapt._answer(db, row, SimpleNamespace(id="new-receipt"),
                                           {**motion_adapt._offer(receipt, motion.pinned), "choice": "1",
                                            "ideas": {"2": "another"}}, {"id": "2"})
        assert "暂停" in result["title"] and row.light_production == untouched
    with pytest.raises(HTTPException) as upload:
        await assets.create_asset(assets.CreateAssetBody(name="voice.wav", mime="audio/wav", size=1,
                                  session_id=motion.ctx.session_id), current, {})
    assert upload.value.detail["code"] == "MOTION_ADMISSIONS_PAUSED"
    with pytest.raises(HTTPException) as finish:
        await assets.complete_asset(motion.assets["hero"], current, {})
    assert finish.value.detail["code"] == "MOTION_ADMISSIONS_PAUSED"
    put.assert_not_called()

    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id)
        row.light_production = plain = forms.initial_form("video", "店", "")
        baseline = await db.get(MediaTemplateEdition, motion.pinned["id"])
        listed_id = media_templates.PREFIX + uuid4().hex
        db.add(MediaTemplateEdition(id=listed_id, template_id=baseline.template_id, version=2, status="listed",
                                    source_session_id=baseline.source_session_id, source_asset_id=baseline.source_asset_id,
                                    title=baseline.title, recipe=baseline.recipe, motion_spec=baseline.motion_spec,
                                    video_spec=baseline.video_spec, preview_key=motion.key, created_at=baseline.created_at))
    with pytest.raises(LightError) as select_motion:
        await production.edit(*current.values(), motion.ctx.session_id,
                              forms.EditForm(revision=plain["revision"], reference_example_id=listed_id))
    assert select_motion.value.code == "MOTION_ADMISSIONS_PAUSED"
    edited = await production.edit(*current.values(), motion.ctx.session_id,
                                   forms.EditForm(revision=plain["revision"], script="ordinary edit"))
    assert edited["script"] == "ordinary edit"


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
    ("prompt", "The pursuer says <d>[Chinese] 停下</d>", "内容和顺序一致"),
    ("prompt", "The hero speaks naturally.", "内容和顺序一致"),
    ("prompt", "original_key <d>[Chinese] 别追了！</d>", "制作资料"),
    ("prompt", "media-templates/motion/test/private-original.mp4 <d>[Chinese] 别追了！</d>", "制作资料"),
    ("prompt", "Retarget the original scene to gray mannequins. <d>[Chinese] 别追了！</d>", "制作资料"),
    ("motion_image_roles", {}, "需要 hero_image"),
])
@pytest.mark.parametrize("action", ["validate", "submit"])
async def test_motion_rejects_invalid_fields(motion, action, field, value, reason):
    args = video.MotionTake(**{**motion.request, field: value})
    if action == "submit":
        await confirm(motion, args)
        if field == "spoken_line":
            # The normal card serializes only the structured dialogue. Exercise
            # revalidation even if an older receipt contains a legacy field.
            async with get_db_session() as db:
                row = await db.get(Session, motion.ctx.session_id)
                state = row.light_production["motion_adaptation"]
                row.light_production = {**row.light_production, "motion_adaptation": {**state,
                    "approved_request": {**state["approved_request"], "spoken_line": value}}}
        result = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    else:
        result = await video.validate_motion(args, motion.ctx)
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
    args = video.MotionTake(**request)
    result = await video.validate_motion(args, motion.ctx)
    assert result.metadata["validation_failed"] and reason in result.output
    motion.provider.assert_not_awaited()


async def test_motion_speaker_and_length_rules(motion):
    with pytest.raises(ValueError, match="hero"):
        video.MotionTake(**{**motion.request,
            "spoken_lines": [{"speaker": "bystander", "text": "别追了！"}]})
    long = "今天这是最后一份啦"
    args = video.MotionTake(**{**motion.request,
        "prompt": f"(S1) says <d>[Chinese] {long}</d>", "spoken_lines": [{"speaker": "hero", "text": long}]})
    result = await video.validate_motion(args, motion.ctx)
    assert result.metadata["validation_failed"] and "最多 6 字" in result.output

    args = video.MotionTake(**{**motion.request, "prompt": "Nobody speaks.", "spoken_lines": [], "no_speech": True})
    assert (await video.validate_motion(args, motion.ctx)).metadata["valid"] is True

    args = video.MotionTake(**{**motion.request,
        "prompt": "(S1) says <d>[English] Hi!</d>", "spoken_lines": [{"speaker": "hero", "text": "hi"}]})
    result = await video.validate_motion(args, motion.ctx)
    assert result.metadata["validation_failed"] and "内容和顺序一致" in result.output


@pytest.mark.parametrize(("guided", "archived"), [(True, False), (False, False), (True, True)])
async def test_confirmation_quote_matches_stubbed_h3_submit_and_reuses_original_take(
    motion, monkeypatch, guided, archived,
):
    motion.ctx.guided_video_render = guided
    if archived:
        async with get_db_session() as db:
            (await db.get(MediaTemplateEdition, motion.pinned["id"])).status = "withdrawn"
        await media_templates.delete_edition(motion.pinned["id"])
    take = video.MotionTake(**{**motion.request, "prompt": "(S1) says <d>[Chinese] 别 追了。</d>"})
    validated = await video.validate_motion(take, motion.ctx)
    assert validated.metadata["valid"], validated.output
    estimate = validated.metadata["quote"]
    assert estimate["reference_seconds"] == estimate["output_seconds"] == 15
    assert Decimal(estimate["credits"]) > 0
    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id)
        row.light_production = {**motion.form, "run": {**motion.form["run"], "id": "confirmation-render"},
                                "motion_adaptation": {
            "revision": motion.form["revision"], "edition_id": motion.pinned["id"],
            "idea_id": "1", "idea": "保住最后一个面包",
        }}
    ask = AsyncMock(side_effect=QuestionSuspended("capture-confirmation"))
    monkeypatch.setattr(motion_adapt, "ask_card", ask)
    monkeypatch.setattr("core.ui_language.ui_language_for", AsyncMock(return_value="zh-CN"))
    with pytest.raises(QuestionSuspended):
        await motion_adapt.execute(motion_adapt.Args(
            action="confirm", prompt=take.prompt, mapping=take.motion_mapping, spoken_lines=take.spoken_lines,
            hero_image_id=motion.assets["hero"], product_image_id=motion.assets["product"],
        ), motion.ctx)
    card = ask.await_args.kwargs
    assert card["payload"]["credits"] == estimate["credits"]
    assert card["payload"]["request"] == motion_render.request_payload(take)
    expected_credits = format(Decimal(estimate["credits"]).normalize(), "f")
    assert f"**预估积分 {expected_credits}**" in card["question"]
    for detail in ("保住最后一个面包", "主角图 · hero", "商品图 · product", "别追了！", "Kneel and reveal. → Show bun"):
        assert detail in card["question"]
    args = video.VideoGenerateArgs(action="submit_motion")
    refused = await video.execute_generate(args, motion.ctx)
    assert refused.metadata["failure_code"] == "motion_approval_required"
    await confirm(motion, take, str(Decimal(estimate["credits"]) + 1))
    changed_price = await video.execute_generate(args, motion.ctx)
    assert changed_price.metadata["failure_code"] == "motion_quote_changed"
    motion.provider.assert_not_awaited()
    same_price_different_scale = str(Decimal(estimate["credits"]) + Decimal("0.000000000"))
    await confirm(motion, take, same_price_different_scale)
    modified = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion", prompt="Generate differently."), motion.ctx)
    assert modified.metadata["failure_code"] == "motion_use_approved_request"
    motion.provider.assert_not_awaited()
    with monkeypatch.context() as settings:
        settings.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
        paused = await video.execute_generate(args, motion.ctx)
        assert paused.metadata["failure_code"] == "MOTION_ADMISSIONS_PAUSED"
        assert paused.metadata["submission_outcome"] == "not_sent"
        motion.provider.assert_not_awaited()
    result = await video.execute_generate(args, motion.ctx)
    assert "job_id" in result.metadata, result.output
    motion.provider.assert_awaited_once()
    route, path, payload = motion.provider.await_args.args
    assert (route.model, path, payload["duration"], payload["ratio"], payload["resolution"]) == (
        METASO_MODEL, "/v2/video_generation", 15, "16:9", "768P")
    assert [part.get("role") for part in payload["content"]] == [None, "reference_video", "reference_image", "reference_image"]
    assert "<d>[Chinese] 别 追了。</d>" in payload["content"][0]["text"]
    assert motion.whitebox in payload["content"][1]["video_url"]["url"]
    assert motion.key not in str(payload) and motion.original not in str(payload) and motion.conversion not in str(payload)

    async with get_db_session() as db:
        job = await db.scalar(select(VideoJob).where(VideoJob.id == result.metadata["job_id"]))
        quote = job.request_data["billing_quote"]
        assert job.request_data["motion_dialogue_check"] is True
        assert job.idempotency_key == f"{motion.prefix}:shot1"
        assert quote["credits"] == estimate["credits"]
        assert quote["snapshot"]["inputs"]["video_seconds"] == 15
        assert Decimal(quote["snapshot"]["inputs"]["fee"]) == Decimal(quote["snapshot"]["per_second"]) * 15

    unavailable_price = AsyncMock(side_effect=AssertionError("existing motion takes must bypass repricing"))
    monkeypatch.setattr(motion_render, "quote", unavailable_price)
    repeat = await video.execute_generate(args, motion.ctx)
    assert repeat.metadata["idempotent_reuse"] and repeat.metadata["job_id"] == result.metadata["job_id"]
    motion.provider.assert_awaited_once()
    unavailable_price.assert_not_awaited()


async def test_generic_video_remains_available_in_an_ordinary_turn_with_a_pinned_template(motion, monkeypatch):
    public_schema = video.VideoGenerateArgs.model_json_schema()["properties"]
    assert {"spoken_lines", "motion_mapping", "motion_image_roles"}.isdisjoint(public_schema)
    submit = video.VideoGenerateArgs(action="submit", prompt="A quiet blue sky.", no_speech=True,
                                     duration=6, idempotency_key=uuid4().hex)
    refusal = await video.execute_generate(submit, motion.ctx)
    assert refusal.metadata["failure_code"] == "motion_approval_required"

    motion.ctx.guided_video_render = False
    valid = await video.execute_generate(submit.model_copy(update={"action": "validate"}), motion.ctx)
    assert valid.metadata["valid"] and valid.metadata["model"] == "ordinary-model"
    assert "quote" not in valid.metadata
    reserved = submit.model_copy(update={"idempotency_key": f"{motion.prefix}:shot1"})
    assert (await video.execute_generate(reserved, motion.ctx)).metadata["failure_code"] == "motion_approval_required"
    borrowing = submit.model_copy(update={"input_assets": [video.VideoInputRef(asset_id=motion.whitebox, role="reference_video")]})
    assert (await video.execute_generate(borrowing, motion.ctx)).metadata["failure_code"] == "motion_approval_required"

    ordinary_provider = AsyncMock(return_value={"id": "offline-ordinary", "status": "queued"})
    monkeypatch.setattr(video, "_provider_submit", ordinary_provider)
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
    ordinary = await video.execute_generate(submit, motion.ctx)
    assert ordinary.metadata.get("status") == "queued", ordinary.output
    ordinary_provider.assert_awaited_once()
    motion.provider.assert_not_awaited()


async def test_stale_guided_motion_turn_cannot_submit_as_ordinary_video(motion):
    take = video.MotionTake(**motion.request)
    await confirm(motion, take, "0.00")
    motion.ctx.production_video_spec = motion.pinned["video_spec"]
    async with get_db_session() as db:
        session = await db.get(Session, motion.ctx.session_id)
        session.light_production = {"revision": 3}

    ordinary = video.VideoGenerateArgs(action="submit", prompt="A quiet blue sky.", no_speech=True,
                                       duration=6, idempotency_key=uuid4().hex)
    for args in (ordinary, video.VideoGenerateArgs(action="submit_motion")):
        refused = await video.execute_generate(args, motion.ctx)
        assert refused.metadata["failure_code"] == "motion_approval_required"
    motion.provider.assert_not_awaited()


@pytest.mark.parametrize("http_status,provider_code,reason", [
    (429, "rate_limit_exceeded", "rate_limit"),
    (503, "content_safety_unavailable", "safety_service"),
    (422, "content_safety_blocked", "moderation"),
    (400, "invalid_parameter", "parameters"),
    (400, 2013, "parameters"),
    (403, "insufficient_quota", "workspace"),
    (502, "unknown_gateway_error", "submission_unknown"),
])
async def test_motion_http_refusal_keeps_one_receipt_and_does_not_retry(motion, http_status, provider_code, reason):
    private = "PRIVATE upstream message with a signed reference https://private.invalid/secret"
    request = httpx.Request("POST", "https://metaso.cn/api/minimax/v2/video_generation")
    response = httpx.Response(http_status, request=request, headers={"retry-after": "1"},
                              json={"error": {"code": provider_code, "message": private, "retryable": True}})
    motion.provider.side_effect = httpx.HTTPStatusError(private, request=request, response=response)
    take = video.MotionTake(**motion.request)
    estimate = await video.validate_motion(take, motion.ctx)
    await confirm(motion, take, estimate.metadata["quote"]["credits"])
    submit = video.VideoGenerateArgs(action="submit_motion")
    first = await video.execute_generate(submit, motion.ctx)
    assert first.metadata["motion_failure"] == reason and first.metadata["do_not_resubmit"], first.output
    assert private not in first.output and first.metadata["status"] == "failed"
    motion.provider.assert_awaited_once()
    second = await video.execute_generate(submit, motion.ctx)
    assert second.metadata["idempotent_reuse"] and second.metadata["job_id"] == first.metadata["job_id"]
    motion.provider.assert_awaited_once()
    async with get_db_session() as db:
        job = await db.get(VideoJob, first.metadata["job_id"])
        assert motion_render.failure_reason(job) == reason
        assert motion_render.failure_feedback(job) == motion_render.FAILURE_MESSAGES[reason]
        outcome = "ambiguous" if reason == "submission_unknown" else "rejected"
        assert job.result_data["submit_error"]["submission_outcome"] == outcome
        assert private not in str(job.result_data) and private not in job.error


@pytest.mark.parametrize("early", [True, False])
async def test_motion_provider_terminal_refusal_is_safe_and_never_resubmitted(motion, monkeypatch, early):
    private = "PRIVATE terminal response contains a signed OSS URL (1026)"
    terminal = {"task_id": "offline-generation", "status": "failed",
                "error": {"type": "unprocessable_entity_error", "message": private}}
    if early:
        motion.provider.return_value = terminal
    poll = AsyncMock(return_value=terminal)
    monkeypatch.setattr(video_providers, "status", poll)
    take = video.MotionTake(**motion.request)
    estimate = await video.validate_motion(take, motion.ctx)
    await confirm(motion, take, estimate.metadata["quote"]["credits"])
    submit = video.VideoGenerateArgs(action="submit_motion")
    first = await video.execute_generate(submit, motion.ctx)
    if not early:
        status = video.VideoGenerateArgs(action="status", job_id=first.metadata["job_id"])
        first = await video.execute_generate(status, motion.ctx)
        poll.assert_awaited_once()
    assert first.metadata["motion_failure"] == "moderation" and first.metadata["do_not_resubmit"], first.output
    assert "内容检查" in first.output and private not in first.output
    repeat = await video.execute_generate(submit, motion.ctx)
    assert repeat.metadata["idempotent_reuse"] and repeat.metadata["motion_failure"] == "moderation"
    motion.provider.assert_awaited_once()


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


@pytest.mark.parametrize("soundtrack", ["mixed", "missing", "timeout"])
async def test_merchant_uses_only_the_sealed_soundtrack_before_output_becomes_ready(motion, monkeypatch, soundtrack):
    from light import motion_soundtrack, motion_voice, production

    fallback = soundtrack != "mixed"
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, motion.pinned["id"])
        edition.motion_spec = {**edition.motion_spec, "use_original_soundtrack": True,
                               "source": {**edition.motion_spec["source"], "soundtrack_start_sec": 4}}
        motion.pinned["motion_spec"]["use_original_soundtrack"] = True
        motion.pinned["title"] = edition.title
        motion.form["run"]["id"] = "soundtrack-render"
        session = await db.get(Session, motion.ctx.session_id)
        session.light_production = {**production.forms.initial_form("video", "", ""), **motion.form}
        [view] = await production._views(db, [session], include_shots=True)
        assert view["template_uses_original_soundtrack"] is True
    own = await _merchant_recording(motion)
    async with get_db_session() as db:
        session = await db.get(Session, motion.ctx.session_id)
        session.light_production = {**session.light_production, "asset_ids": [own]}
    with monkeypatch.context() as scoped:
        ensure = AsyncMock(side_effect=AssertionError("original soundtrack must reject before opening audio"))
        scoped.setattr(motion_voice, "ensure", ensure)
        conflict = await motion_adapt.execute(motion_adapt.Args(
            action="confirm", prompt="Silent take", mapping=motion.request["motion_mapping"],
            no_speech=True,
        ), motion.ctx)
        assert "只能选一项" in conflict.output
        ensure.assert_not_awaited()
    async with get_db_session() as db:
        session = await db.get(Session, motion.ctx.session_id)
        session.light_production = {**session.light_production, "asset_ids": []}
    refused = await video.validate_motion(video.MotionTake(**motion.request), motion.ctx)
    assert refused.metadata["valid"] is False and "无对白" in refused.output
    motion.provider.assert_not_awaited()

    args = video.MotionTake(**{**motion.request, "prompt": "A silent scene.", "spoken_lines": [], "no_speech": True})
    validated = await video.validate_motion(args, motion.ctx)
    assert validated.metadata["valid"], validated.output
    await confirm(motion, args, validated.metadata["quote"]["credits"])
    submit = video.VideoGenerateArgs(action="submit_motion")
    receipt = await video.execute_generate(submit, motion.ctx)
    assert receipt.metadata.get("status") in {"queued", "in_progress"}, receipt.output
    _, _, payload = motion.provider.await_args.args
    assert motion_soundtrack.SILENT_PERFORMANCE in payload["content"][0]["text"]
    assert motion.original not in str(payload)
    job_id = receipt.metadata["job_id"]
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        asset = await db.get(FileAsset, job.output_asset_id)
        assert job.request_data["motion_soundtrack"] == {"edition_id": motion.pinned["id"]}
        assert job.request_data["motion_dialogue_check"] is False
    assert asset.status == "pending"

    async def copy(*_args, **kwargs):
        if fallback:
            error = (motion_soundtrack.UnavailableSoundtrack("missing") if soundtrack == "missing"
                     else motion_soundtrack.SoundtrackError("soundtrack processing timeout"))
            if not await kwargs["on_soundtrack_failure"](error):
                raise error
            async with get_db_session() as db:
                persisted = await db.get(VideoJob, job_id)
                assert persisted.result_data["soundtrack_fallback"] is True
        return 144

    transfer = AsyncMock(side_effect=copy)
    watermark = AsyncMock(return_value=144)
    monkeypatch.setattr("assets.watermark.publish_video", watermark)
    monkeypatch.setattr(video, "_copy_provider_video_to_oss", transfer)
    monkeypatch.setattr(video, "_provider_video_url", lambda data, route: "https://video.invalid/finished.mp4")
    settings = video._configured_target(METASO_MODEL)[1]
    if soundtrack == "timeout":
        for failure in range(1, motion_soundtrack.MAX_MIX_FAILURES):
            retry = await video._finalize_segment(job, {"status": "completed"}, motion.ctx, settings)
            assert retry.status == "transfer_failed" and not retry.result_data.get("soundtrack_fallback")
            async with get_db_session() as db:
                job = await db.get(VideoJob, job_id)
                assert job.result_data["soundtrack_failures"] == failure
                retry_at = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
                job.result_data = {**job.result_data, "transfer": {**job.result_data["transfer"], "next_retry_at": retry_at}}
    completed = await video._finalize_segment(job, {"status": "completed"}, motion.ctx, settings)
    assert completed.status == "completed", completed.error
    assert bool(completed.result_data.get("soundtrack_fallback")) is fallback
    assert transfer.await_count == (motion_soundtrack.MAX_MIX_FAILURES if soundtrack == "timeout" else 1)
    assert transfer.await_args.kwargs["soundtrack"] == motion_soundtrack.Soundtrack(motion.original, 4)
    assert transfer.await_args.kwargs["soundtrack_window"] == args.duration
    if asset.watermark:
        assert transfer.await_args.args[2] == asset.watermark["original_key"]
        assert watermark.await_args.args[1] == asset.watermark
    else:
        assert transfer.await_args.args[2] == asset.oss_key
    async with get_db_session() as db:
        asset = await db.get(FileAsset, job.output_asset_id)
        assert asset.status == "ready" and asset.size == 144
    replay = await video.execute_generate(submit, motion.ctx)
    assert replay.metadata["idempotent_reuse"]
    motion.provider.assert_awaited_once()

    user = await create_user_message(session_id=motion.ctx.session_id, text="生成", user_id=motion.ctx.user_id)
    assistant = await create_assistant_message(motion.ctx.session_id, user.id, model_id=None, agent="build",
                                               user_id=motion.ctx.user_id)
    motion.ctx.message_id = assistant.id
    delivered = await video.execute_generate(video.VideoGenerateArgs(action="await_ready", job_id=job.id), motion.ctx)
    [result] = delivered.metadata["jobs"]
    assert result["asset_id"] == asset.id and result["delivered_as"] == "final"
    assert bool(result.get("delivery_notice")) is fallback
    if fallback:
        async with get_db_session() as db:
            parts = await db.scalars(select(Part).where(Part.message_id == assistant.id))
            [card] = [part.data for part in parts if part.data.get("asset_id") == asset.id]
        assert card["relation"]["caption"] in motion_soundtrack._FALLBACK_NOTICES.values()
        assert "模型生成" in card["relation"]["caption"] and motion.original not in delivered.output

    from video import motion_dialogue

    read_lyrics = AsyncMock(return_value=("有歌词", "offline-asr", "offline-asr"))
    monkeypatch.setattr(motion_dialogue, "_read", read_lyrics)
    await motion_dialogue._process(job_id, datetime.now(timezone.utc))
    if fallback:
        await motion_dialogue._process(job_id, datetime.now(timezone.utc))
        read_lyrics.assert_awaited_once()
        async with get_db_session() as db:
            report = (await db.get(VideoJob, job_id)).result_data[motion_dialogue.KEY]
            assert report["state"] == "mismatch" and report["expected_lines"] == 0
    else:
        read_lyrics.assert_not_awaited()


async def _template_voice(motion, monkeypatch):
    from light import motion_voice

    key = "media-templates/motion/test/character.wav"
    motion.objects.objects[key] = {"size": 50}
    monkeypatch.setattr(motion_voice, "get_oss", lambda: motion.objects)
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, motion.pinned["id"])
        edition.motion_spec = {**edition.motion_spec, "voice_reference": {"key": key, "mime": "audio/wav", "duration_sec": 5}}
    return key


async def _merchant_recording(motion):
    asset_id = f"own-recording-{uuid4().hex}"
    async with get_db_session() as db:
        db.add(FileAsset(id=asset_id, user_id=motion.ctx.user_id, workspace_id=motion.ctx.workspace_id,
                         name="recording.wav", oss_key="assets/" + asset_id, mime="audio/wav", status="ready",
                         size=500, source="user", created_at=datetime.now(timezone.utc)))
    motion.objects.blobs["assets/" + asset_id] = b"a" * 500
    return asset_id


async def test_managed_cache_cannot_deliver_private_voice_by_name_or_id(motion, monkeypatch):
    from agent.driver import _current_lease
    from light import motion_voice
    from sandbox import assets, managed_cache

    await _template_voice(motion, monkeypatch)
    private_id = await motion_voice.ensure(motion.ctx, motion.pinned)
    ordinary_id = await _merchant_recording(motion)
    async with get_db_session() as db:
        private = await db.get(FileAsset, private_id)
        # An existing copy created before this fix still has the old fixed name.
        private.name = "motion-voice.wav"

    ordinary_path = f"/workspace/.openbox/cache/assets/{ordinary_id}/recording.wav"
    deliver = AsyncMock(return_value=[ordinary_path])
    monkeypatch.setattr("core.oss.get_oss", lambda: motion.objects)
    monkeypatch.setattr(assets, "deliver", deliver)
    monkeypatch.setenv("OPENBOX_MANAGED_CACHE", "true")
    token = _current_lease.set(SimpleNamespace(session_id=motion.ctx.session_id, user_id=motion.ctx.user_id))
    try:
        client = SimpleNamespace(base_url="http://fixture.invalid")
        private_refs = f"/workspace/uploads/motion-voice.wav /workspace/.openbox/cache/assets/{private_id}/motion-voice.wav"
        assert await managed_cache.rehydrate_command(client, private_refs) == private_refs
        deliver.assert_not_awaited()
        command = f"{private_refs} /workspace/uploads/recording.wav"
        assert await managed_cache.rehydrate_command(client, command) == f"{private_refs} {ordinary_path}"
        assert [row.id for row in deliver.await_args.args[3]] == [ordinary_id]
    finally:
        _current_lease.reset(token)


async def test_voice_defaults_to_sealed_session_copy_and_merchant_can_override(motion, monkeypatch):
    from light import motion_voice, production
    from light.mode import LightError
    from tool.asset_delivery import find_owned_ready_asset
    from tool import image_gen

    voice_key = await _template_voice(motion, monkeypatch)
    own = await _merchant_recording(motion)
    probe = AsyncMock(return_value={"duration_sec": 5, "mime": "audio/wav", "extension": "wav"})
    monkeypatch.setattr(motion_voice, "_probe_bytes", probe)

    private_id = await motion_voice.ensure(motion.ctx, motion.pinned)
    assert private_id == await motion_voice.ensure(motion.ctx, motion.pinned)
    assert [source for source, _ in motion.objects.copies].count(voice_key) == 1
    assert await find_owned_ready_asset(private_id, motion.ctx) is None
    assert await video._find_owned_asset(private_id, motion.ctx) is None
    async with get_db_session() as db:
        private = await db.get(FileAsset, private_id)
        assert private.name != "motion-voice.wav"
        with pytest.raises(HTTPException) as failure:
            await _owned_asset(db, private_id, motion.ctx.user_id, motion.ctx.workspace_id)
        assert failure.value.status_code == 404
    assert await image_gen._find_owned_asset(private.name, motion.ctx) is None

    probe.assert_not_awaited()
    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id)
        checked = await motion_voice.check_merchant_upload(await db.get(FileAsset, own))
        await production._validate_fields(db, row, {"asset_ids": [own]}, checked_recording=checked)
        with pytest.raises(LightError, match="material"):
            await production._validate_fields(db, row, {"asset_ids": [private_id]})
        row.light_production = {**row.light_production, "asset_ids": [own]}
    probe.assert_awaited_once()
    assert await motion_voice.ensure(motion.ctx, motion.pinned) == own
    async with get_db_session() as db:
        row = await db.get(Session, motion.ctx.session_id)
        row.light_production = {**row.light_production, "asset_ids": []}

    request = {**motion.request, "prompt": motion_voice.with_voice_prompt(motion.request["prompt"]),
               "input_assets": [*motion.request["input_assets"], {"asset_id": private_id, "role": "reference_audio"}]}
    validation = await video.validate_motion(video.MotionTake(action="validate", **request), motion.ctx)
    assert validation.metadata["valid"], validation.output
    assert private_id not in str(validation.metadata)
    no_voice_pin = {**motion.pinned, "motion_spec": {**motion.pinned["motion_spec"]}}
    standard_quote = await motion_render.quote(motion.ctx.session_id, no_voice_pin, "768p", 2)
    assert Decimal(validation.metadata["quote"]["credits"]) == standard_quote.credits
    take = video.MotionTake(action="submit", idempotency_key=motion.prefix + ":shot1", **request)
    await confirm(motion, take, credits=validation.metadata["quote"]["credits"])
    result = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    assert result.metadata["job_id"]
    body = motion.provider.await_args.args[2]
    assert body["content"][-1]["role"] == "reference_audio"
    assert voice_key not in str(body)
    assert "vocal timbre only" in body["content"][0]["text"]


@pytest.mark.parametrize("voice_case", [
    "none", "template", "merchant", "legacy_retry", "legacy_missing_receipt",
    "same_size_replaced", "overwrite_after_head", "head_outage",
])
async def test_h3_queue_restores_the_approved_motion_materials(motion, monkeypatch, voice_case):
    from core.oss import OssError
    from light import motion_voice, motion_render
    from light.mode import LightError
    from video import h3_queue

    task_id = str(uuid4())
    monkeypatch.setenv("OPENBOX_H3_QUEUE_ENABLED", "1")

    async def enqueue(db, job, ctx, **kwargs):
        job.status = h3_queue.WAITING
        job.request_data = {**job.request_data, h3_queue.TASK_ID: task_id}

    monkeypatch.setattr(h3_queue, "enqueue", enqueue)
    monkeypatch.setattr(h3_queue, "_legacy_in_flight", AsyncMock(return_value=False))
    request = motion.request
    voice_id = None
    probe = AsyncMock(return_value={"duration_sec": 5, "mime": "audio/wav", "extension": "wav"})
    monkeypatch.setattr(motion_voice, "_probe_bytes", probe)
    if voice_case == "template":
        await _template_voice(motion, monkeypatch)
        voice_id = await motion_voice.ensure(motion.ctx, motion.pinned)
    elif voice_case in {"merchant", "legacy_retry", "same_size_replaced", "overwrite_after_head", "head_outage"}:
        voice_id = await _merchant_recording(motion)
        async with get_db_session() as db:
            session = await db.get(Session, motion.ctx.session_id)
            session.light_production = {**session.light_production, "asset_ids": [voice_id]}
    if voice_id:
        request = {**request, "input_assets": [*request["input_assets"],
                                              {"asset_id": voice_id, "role": "reference_audio"}]}
    take = video.MotionTake(**request)
    estimate = await video.validate_motion(take, motion.ctx)
    assert estimate.metadata["valid"], estimate.output
    await confirm(motion, take, credits=estimate.metadata["quote"]["credits"])
    queued = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    assert queued.metadata["status"] == h3_queue.WAITING
    motion.provider.assert_not_awaited()
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
    job_id = queued.metadata["job_id"]
    replay = await video.execute_generate(video.VideoGenerateArgs(action="submit_motion"), motion.ctx)
    assert replay.metadata["job_id"] == job_id
    motion.provider.assert_not_awaited()
    if voice_case == "legacy_missing_receipt":
        async with get_db_session() as db:
            job = await db.get(VideoJob, job_id)
            job.request_data = {k: v for k, v in job.request_data.items() if k != "motion_queue_approval"}
        assert await h3_queue._dispatch(task_id, motion.ctx.workspace_id, job_id, 1) == "failed"
        motion.provider.assert_not_awaited()
        async with get_db_session() as db:
            job = await db.get(VideoJob, job_id)
            assert "没有发送" in motion_render.failure_feedback(job)
        return
    if voice_case == "legacy_retry":
        async with get_db_session() as db:
            (await db.get(FileAsset, voice_id)).meta = None
        probe.side_effect = LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", "offline fixture", 503)
        assert await h3_queue._dispatch(task_id, motion.ctx.workspace_id, job_id, 1) == 5.0
        motion.provider.assert_not_awaited()
        probe.side_effect = None
    source_key = "assets/" + voice_id if voice_id else None
    if voice_case == "same_size_replaced":
        motion.objects.blobs[source_key] = b"b" * 500
        assert await h3_queue._dispatch(task_id, motion.ctx.workspace_id, job_id, 1) == "failed"
        motion.provider.assert_not_awaited()
        probe.assert_awaited_once()
        async with get_db_session() as db:
            job = await db.get(VideoJob, job_id)
        assert motion_render.failure_reason(job) == "recording_changed"
        return
    if voice_case in {"overwrite_after_head", "head_outage"}:
        original_head = motion.objects.head_object_info

        async def replaced(key, **kwargs):
            info = await original_head(key, **kwargs)
            if key == source_key:
                if voice_case == "head_outage":
                    raise OssError(503, "ServiceUnavailable", "", "")
                motion.objects.blobs[key] = b"b" * 500
            return info

        monkeypatch.setattr(motion.objects, "head_object_info", replaced)
        if voice_case == "head_outage":
            assert await h3_queue._dispatch(task_id, motion.ctx.workspace_id, job_id, 1) == 5.0
            motion.provider.assert_not_awaited()
            monkeypatch.setattr(motion.objects, "head_object_info", original_head)

    assert await h3_queue._dispatch(task_id, motion.ctx.workspace_id, job_id, 2) == "accepted"
    motion.provider.assert_awaited_once()
    content = motion.provider.await_args.args[2]["content"]
    assert sum(item.get("role") == "reference_audio" for item in content) == bool(voice_id)
    assert sum(item.get("role") == "reference_video" for item in content) == 1
    if voice_case in {"merchant", "overwrite_after_head", "head_outage"}:
        probe.assert_awaited_once()
        [ref] = [item for item in content if item.get("role") == "reference_audio"]
        relative = ref["audio_url"]["url"].removeprefix("https://objects.invalid/")
        assert relative.startswith(f"motion-recordings/{motion.ctx.workspace_id}/{motion.ctx.user_id}/{voice_id}/")
        assert motion.objects.blobs[relative] == b"a" * 500


@pytest.mark.parametrize("uploaded", [False, True])
async def test_voice_confirmation_uses_saved_material_and_keeps_private_id_off_card(motion, monkeypatch, uploaded):
    from light import motion_voice

    await _template_voice(motion, monkeypatch)
    private_id = await motion_voice.ensure(motion.ctx, motion.pinned)
    own = await _merchant_recording(motion)
    await _merchant_recording(motion)
    probe = AsyncMock(return_value={"duration_sec": 5, "mime": "audio/wav", "extension": "wav"})
    monkeypatch.setattr(motion_voice, "_probe_bytes", probe)
    async with get_db_session() as db:
        session = await db.get(Session, motion.ctx.session_id)
        form = session.light_production
        session.light_production = {
            **form, "asset_ids": [own] if uploaded else [], "run": {**form["run"], "id": "run"},
            "motion_adaptation": {"revision": form["revision"], "edition_id": motion.pinned["id"], "idea": "面包"},
        }
    ask = AsyncMock(side_effect=QuestionSuspended("confirmation"))
    monkeypatch.setattr(motion_adapt, "ask_card", ask)
    assert "voice_audio_id" not in motion_adapt.Args.model_fields
    with pytest.raises(QuestionSuspended):
        await motion_adapt.execute(motion_adapt.Args(
            action="confirm", prompt=motion.request["prompt"], mapping=motion.request["motion_mapping"],
            spoken_lines=motion.request["spoken_lines"], hero_image_id=motion.assets["hero"],
            product_image_id=motion.assets["product"],
        ), motion.ctx)
    offer = ask.await_args.kwargs
    assert ("你上传的录音" if uploaded else "模板音色") in offer["question"]
    assert private_id not in str(offer["payload"])
    assert offer["payload"]["request"]["input_assets"][-1]["asset_id"] == (own if uploaded else motion_voice.TEMPLATE_VOICE)
    async with get_db_session() as db:
        session = await db.get(Session, motion.ctx.session_id)
        await motion_adapt._answer(db, session, SimpleNamespace(id="card"), offer["payload"], {"id": "generate"})
        approved = session.light_production["motion_adaptation"]["approved_request"]
        assert approved["input_assets"][-1]["asset_id"] == (own if uploaded else private_id)


@pytest.mark.parametrize("failure", [None, "DURATION", "UNAVAILABLE", "stale"])
async def test_merchant_recording_edit_probes_before_write_lock_once(motion, monkeypatch, failure):
    from light import motion_voice, production
    from light.mode import LightError

    own = await _merchant_recording(motion)
    events = []
    original_lock = production._lock

    async def lock(*args, **kwargs):
        events.append("lock")
        return await original_lock(*args, **kwargs)

    async def probe(recording, kind):
        events.append("probe")
        if failure in {"DURATION", "UNAVAILABLE"}:
            raise LightError(f"MOTION_WORKSHOP_VOICE_{failure}", "fixture only", 503 if failure == "UNAVAILABLE" else 422)
        if failure == "stale":
            async with get_db_session() as db:
                session = await db.get(Session, motion.ctx.session_id)
                session.light_production = {**session.light_production, "revision": revision + 1}
        return {"duration_sec": 5, "mime": "audio/wav", "extension": "wav"}

    monkeypatch.setattr(production, "_lock", lock)
    monkeypatch.setattr(motion_voice, "_probe_bytes", probe)
    monkeypatch.setattr(production, "_views", AsyncMock(return_value=[{"status": "draft"}]))
    monkeypatch.setattr(production, "get", AsyncMock(return_value={}))
    async with get_db_session() as db:
        session = await db.get(Session, motion.ctx.session_id)
        session.light_production = {**production.forms.initial_form("video", "", ""), **session.light_production}
        revision = session.light_production["revision"]

    async def edit(revision):
        return await production.edit(motion.ctx.user_id, motion.ctx.workspace_id, motion.ctx.session_id,
                                     production.forms.EditForm(revision=revision, asset_ids=[own]))

    if failure:
        with pytest.raises(LightError) as exc:
            await edit(revision)
        expected = "LIGHT_PRODUCTION_CHANGED" if failure == "stale" else f"LIGHT_PRODUCTION_VOICE_{failure}"
        assert exc.value.code == expected
        assert events == (["probe", "lock"] if failure == "stale" else ["probe"])
        return
    await edit(revision)
    assert events == ["probe", "lock"]
    async with get_db_session() as db:
        session = await db.get(Session, motion.ctx.session_id)
        revision = session.light_production["revision"]
        assert session.light_production["asset_ids"] == [own]
        cache = motion_voice.merchant_facts(await db.get(FileAsset, own))
        assert cache["etag"] and cache["sha256"] == sha256(b"a" * 500).hexdigest()
    await edit(revision)
    assert events == ["probe", "lock", "lock"]


async def test_verified_merchant_recording_scope_and_deletion(motion, monkeypatch):
    from api import assets
    from light import motion_voice

    own = await _merchant_recording(motion)
    monkeypatch.setattr(motion_voice, "_probe_bytes", AsyncMock(
        return_value={"duration_sec": 5, "mime": "audio/wav", "extension": "wav"},
    ))
    async with get_db_session() as db:
        row = await db.get(FileAsset, own)
    key = await motion_voice.validate_input(motion.ctx, {}, motion.pinned["id"], row)
    assert key in motion.objects.blobs
    other = SimpleNamespace(user_id=motion.ctx.user_id, workspace_id="another-workspace")
    with pytest.raises(video_providers.VideoRequestError, match="工作区"):
        await motion_voice.validate_input(other, {}, motion.pinned["id"], row)
    delete = AsyncMock()
    monkeypatch.setattr(motion.objects, "delete", delete, raising=False)
    monkeypatch.setattr(assets, "get_oss", lambda: motion.objects)
    await assets.delete_asset(own, current_user={"user_id": motion.ctx.user_id,
                                                "workspace_id": motion.ctx.workspace_id}, _workspace={})
    assert {call.args[0] for call in delete.await_args_list} == {row.oss_key, key}


async def test_no_dialogue_skips_an_available_template_voice(motion, monkeypatch):
    from light import motion_voice

    await _template_voice(motion, monkeypatch)
    assert await motion_voice.ensure(motion.ctx, motion.pinned, no_speech=True) is None
    request = {**motion.request, "prompt": "The baker runs silently.", "spoken_lines": [], "no_speech": True}
    result = await video.validate_motion(video.MotionTake(**request), motion.ctx)
    assert result.metadata["valid"], result.output
    request["input_assets"] = [*request["input_assets"], {"asset_id": await motion_voice.ensure(motion.ctx, motion.pinned),
                                                         "role": "reference_audio"}]
    result = await video.validate_motion(video.MotionTake(**request), motion.ctx)
    assert result.metadata["valid"] is False and "无对白" in result.output


async def test_private_template_voice_cannot_be_downloaded_attached_or_captured(motion, monkeypatch):
    from agent.inbox import InboxAttachmentError, _validate_owned_attachments_locked
    from agent.trajectory import _asset_media, _service_body
    from api.sessions import _deliver_attachments
    from api.v1.errors import ApiError
    from api.v1.files import file_content
    from api.v1.ids import public_id
    from light import motion_voice
    from sandbox.manager import sandbox_manager
    from trajectory.jobs import _public_job_input

    await _template_voice(motion, monkeypatch)
    private_id = await motion_voice.ensure(motion.ctx, motion.pinned)
    with pytest.raises(ApiError, match="File not found"):
        await file_content(public_id(private_id), {"workspace_id": motion.ctx.workspace_id})
    async with get_db_session() as db:
        with pytest.raises(InboxAttachmentError):
            await _validate_owned_attachments_locked(
                db, user_id=motion.ctx.user_id, workspace_id=motion.ctx.workspace_id, attachment_ids=[private_id],
            )
    sandbox = AsyncMock()
    monkeypatch.setattr(sandbox_manager, "get_client", sandbox)
    await _deliver_attachments(motion.ctx.session_id, motion.ctx.user_id, [private_id], motion.ctx.workspace_id)
    sandbox.assert_not_awaited()
    address = f"https://objects.invalid/{private_id}/motion-voice.wav"
    media = await _asset_media(None, {address: private_id})
    assert _service_body({"url": address}, media) == {"url": "trajectory-media:private-motion-voice"}
    assert private_id not in repr(list(media.values()))
    visible = _public_job_input({"input_asset_ids": ["merchant-asset", private_id],
                                 "motion_queue_approval": {"private": private_id}})
    assert visible == {"input_asset_ids": ["merchant-asset", "[private template voice]"]}
    async with get_db_session() as db:
        (await db.get(FileAsset, private_id)).status = "failed"
    request = {**motion.request, "input_assets": [*motion.request["input_assets"],
                                                      {"asset_id": private_id, "role": "reference_audio"}]}
    rejected = await video.validate_motion(video.MotionTake(**request), motion.ctx)
    assert rejected.metadata["valid"] is False and private_id not in rejected.output


async def test_template_voice_oss_error_is_a_readable_refusal(motion, monkeypatch):
    from core.oss import OssError
    from light import motion_voice
    from light.mode import LightError

    await _template_voice(motion, monkeypatch)
    monkeypatch.setattr(motion.objects, "head_object_info",
                        AsyncMock(side_effect=OssError(503, "Busy", "", "private-key")))
    with pytest.raises(LightError) as exc:
        await motion_voice.ensure(motion.ctx, motion.pinned)
    assert exc.value.code == "MOTION_WORKSHOP_VOICE_UNAVAILABLE" and "private-key" not in str(exc.value)
