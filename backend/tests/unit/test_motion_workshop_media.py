"""Workshop media uses private owned assets and ordinary durable video jobs."""
from datetime import datetime, timezone
from pathlib import Path
from shutil import which
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from core.config import OpenBoxConfig
from db.base import get_db_session
from db.models.billing import CreativeTeamWorkspace
from db.models.file_asset import FileAsset
from db.models.video_job import VideoJob
from light import motion_workshop_media as media
from light.media_motion_spec import MotionSpec, WHITEBOX_AUDIO_GUIDANCE
from light.mode import LightError
from light.motion_workshop_media import _probe as probe_video, _run as run_media
from session.session import create_session
from tests.unit.test_v1_routes import seed_scope
from tool import video_production as video, video_providers
from tool.tool import ToolContext, ToolResult
from tool.video_jusuanhub import METASO_MODEL


class Objects:
    def __init__(self):
        self.uploads = []

    def presign_get(self, key, *_args, **_kwargs):
        return f"https://objects.invalid/{key}"

    async def put_object_file(self, key, file, **kwargs):
        self.uploads.append((key, file.read_bytes(), kwargs))


def facts(*, seconds=15, audio=False, subtitles=False, ratio="16:9"):
    return {"duration_sec": seconds, "width": 960, "height": 540, "aspect_ratio": ratio,
            "has_audio": audio, "has_subtitles": subtitles}


@pytest.fixture
async def workshop(monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "off")
    config = OpenBoxConfig.model_validate({
        "provider": {
            "dashscope": {"api_key": "test", "base_url": "https://dashscope.aliyuncs.com"},
            "metaso": {"api_key": "test", "base_url": "https://metaso.cn/api/minimax"},
        },
        "video_generation": {"model": "ordinary-chat-model", "dedupe": False, "daily_job_limit": 1, "models": [
            {"id": media.WAN_MODEL, "channel": "dashscope", "provider": "dashscope", "resolutions": ["480p"]},
            {"id": METASO_MODEL, "channel": "jusuanhub", "provider": "metaso", "resolutions": ["768p"]},
        ]},
        "model_tiers": {"product_video": True, "video": [{"tier": "fast", "model": "ordinary-chat-model"}]},
    })
    monkeypatch.setattr("core.config.get_config", lambda: config)
    oss = Objects()
    monkeypatch.setattr("core.oss.get_oss", lambda: oss)
    monkeypatch.setattr(media, "get_oss", lambda: oss)
    sent = AsyncMock(side_effect=lambda route, *_args, **_kwargs: (
        {"output": {"task_id": "stub-wan", "task_status": "PENDING"}} if route.model == media.WAN_MODEL
        else {"task_id": "stub-h3", "status": "queued"}
    ))
    monkeypatch.setattr(video_providers, "submit", sent)
    monkeypatch.setattr(video_providers, "status", AsyncMock(side_effect=AssertionError("Unexpected provider status")))
    user, ws = await seed_scope()
    other_user, other_ws = await seed_scope()
    session = await create_session(user_id=user, workspace_id=ws, title="工坊", visibility="private",
                                   light_entry=media.SESSION_ENTRY)
    ordinary = await create_session(user_id=user, workspace_id=ws, title="普通聊天", visibility="private")
    ctx = ToolContext(session_id=session.id, user_id=user, workspace_id=ws)
    now = datetime.now(timezone.utc)
    ids = {name: f"{name}-{uuid4().hex[:12]}" for name in ("source", "hero", "product", "foreign")}
    async with get_db_session() as db:
        db.add(CreativeTeamWorkspace(workspace_id=ws, granted_by=user, created_at=now))
        for name, asset_id in ids.items():
            db.add(FileAsset(id=asset_id, user_id=other_user if name == "foreign" else user,
                             workspace_id=other_ws if name == "foreign" else ws, session_id=session.id,
                             name=name, mime="video/mp4" if name in {"source", "foreign"} else "image/png",
                             oss_key=f"test/{name}.{asset_id}", status="ready", size=1234, created_at=now))
    monkeypatch.setattr(media, "_probe", AsyncMock(side_effect=lambda source: (
        facts(seconds=22, audio=True, subtitles=True) if f"test/source.{ids['source']}" in source else facts()
    )))

    async def encode(*argv, **_kwargs):
        assert argv[0] == "ffmpeg"
        Path(argv[-1]).write_bytes(b"synthetic silent video bytes")
        return b""

    encoder = AsyncMock(side_effect=encode)
    monkeypatch.setattr(media, "_run", encoder)
    return SimpleNamespace(ctx=ctx, other_ctx=ToolContext(session_id=ordinary.id, user_id=user, workspace_id=ws),
                           ids=ids, oss=oss, sent=sent, encoder=encoder)


async def _start(workshop):
    return await media.start_whitebox(workshop.ctx, workshop.ids["source"], "长街尽头停下。", 15, "16:9", "whitebox-1", start_sec=2)


async def test_workshop_video_pause_after_preparation_stops_provider_submission(workshop, monkeypatch):
    from light import motion_admissions

    prepare = media._prepare

    async def pause_after_prepare(*args, **kwargs):
        prepared = await prepare(*args, **kwargs)
        monkeypatch.setenv(motion_admissions.ENV, "1")
        return prepared

    monkeypatch.setattr(media, "_prepare", pause_after_prepare)
    with pytest.raises(LightError) as refused:
        await _start(workshop)
    assert refused.value.code == motion_admissions.CODE
    workshop.encoder.assert_awaited_once()
    workshop.sent.assert_not_awaited()


async def _complete(job_id):
    async with get_db_session() as db:
        row = await db.get(VideoJob, job_id)
        row.status = "completed"
        asset = await db.get(FileAsset, row.output_asset_id)
        asset.status, asset.size, asset.meta = "ready", 1536, facts()
        return asset.id


async def test_whitebox_trims_and_mutes_before_issuing_one_wan_task(workshop, monkeypatch):
    submitted = await _start(workshop)
    assert submitted["status"] == "queued" and submitted["asset_id"] is None
    assert (await media.existing(workshop.ctx, "whitebox-1"))["job_id"] == submitted["job_id"]
    assert (await _start(workshop))["job_id"] == submitted["job_id"]
    workshop.encoder.assert_awaited_once()
    args = workshop.encoder.await_args.args
    assert args[args.index("-ss") + 1] == "2" and args[args.index("-t") + 1] == "15"
    assert "-an" in args and "-sn" in args
    [(key, payload, options)] = workshop.oss.uploads
    assert key.endswith("/silent-source.mp4") and options["forbid_overwrite"]
    assert payload == b"synthetic silent video bytes"
    workshop.sent.assert_awaited_once()
    model, path, body = workshop.sent.await_args.args
    assert model.model == media.WAN_MODEL and path.endswith("/video-synthesis")
    assert body["input"]["media"] == [{"type": "reference_video", "url": f"https://objects.invalid/{key}"}]
    assert "无声" in body["input"]["prompt"] and "长街尽头停下" in body["input"]["prompt"]
    assert body["parameters"] == {"resolution": "480P", "ratio": "16:9", "duration": 15,
                                  "audio": False, "watermark": False, "prompt_extend": False}
    poll = AsyncMock(return_value={"output": {"task_id": "stub-wan", "task_status": "RUNNING"}})
    monkeypatch.setattr(video_providers, "status", poll)
    polled = await media.status(workshop.ctx, submitted["job_id"])
    assert polled["job_id"] == submitted["job_id"] and polled["status"] == "in_progress"
    assert poll.await_args.args[1] == "stub-wan"
    cancelled = await media.cancel(workshop.ctx, submitted["job_id"])
    assert cancelled["status"] == "cancelled" and "视频服务仍可能完成原任务" in cancelled["error"]
    workshop.sent.assert_awaited_once()
    assert await video._daily_submit_count(workshop.ctx) == 0


@pytest.mark.skipif(not which("ffmpeg") or not which("ffprobe"), reason="The audio round trip requires FFmpeg and FFprobe")
async def test_whitebox_choice_changes_real_source_tracks_and_wan_request(workshop, monkeypatch, tmp_path):
    # Restore the real encoder and probe hidden by the workshop's ordinary test stubs.
    monkeypatch.setattr(media, "_run", run_media)
    monkeypatch.setattr(media, "_probe", probe_video)
    source = tmp_path / "source.mp4"
    await run_media(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=320x180:rate=24:duration=7",
        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=7",
        "-c:v", "libx264", "-c:a", "aac", str(source), timeout=30,
    )
    monkeypatch.setattr(media, "_url", lambda _asset: str(source))

    for retain in (False, True):
        request = f"whitebox-real-{retain}"
        submitted = await media.start_whitebox(workshop.ctx, workshop.ids["source"], "走三步。", 5, "16:9",
                                               request, start_sec=1, retain_source_audio=retain)
        assert submitted["status"] == "queued"
        assert (await media.start_whitebox(workshop.ctx, workshop.ids["source"], "走三步。", 5, "16:9",
                                           request, start_sec=1, retain_source_audio=retain))["job_id"] == submitted["job_id"]
        key, clip, _ = workshop.oss.uploads[-1]
        clipped = tmp_path / Path(key).name
        clipped.write_bytes(clip)
        measured = await probe_video(str(clipped))
        assert measured["has_audio"] is retain
        assert measured["duration_sec"] == pytest.approx(5, abs=0.15)
        assert measured["aspect_ratio"] == "16:9" and not measured["has_subtitles"]
        body = workshop.sent.await_args.args[2]
        assert body["parameters"]["audio"] is retain
        assert body["input"]["media"] == [{"type": "reference_video", "url": f"https://objects.invalid/{key}"}]

    assert workshop.sent.await_count == len(workshop.oss.uploads) == 2
    assert workshop.oss.uploads[0][0] != workshop.oss.uploads[1][0]


async def test_retaining_audio_requires_an_audio_track_before_submit(workshop, monkeypatch):
    monkeypatch.setattr(media, "_probe", AsyncMock(return_value=facts(seconds=22)))
    with pytest.raises(LightError) as refused:
        await media.start_whitebox(workshop.ctx, workshop.ids["source"], "走三步。", 5, "16:9",
                                   "source-has-no-audio", retain_source_audio=True)
    assert refused.value.code == "MOTION_WORKSHOP_SOURCE_AUDIO_REQUIRED"
    workshop.encoder.assert_not_awaited()
    workshop.sent.assert_not_awaited()


async def test_workshop_rejects_other_session_and_foreign_asset_and_public_tool(workshop):
    with pytest.raises(LightError, match="所属创意团队"):
        await media.start_whitebox(workshop.other_ctx, workshop.ids["source"], "固定动作", 15, "16:9", "foreign-session")
    with pytest.raises(LightError, match="素材不存在"):
        await media.start_whitebox(workshop.ctx, workshop.ids["foreign"], "固定动作", 15, "16:9", "foreign-asset")
    with pytest.raises(LightError, match="裁剪区间"):
        await media.start_whitebox(workshop.ctx, workshop.ids["source"], "固定动作", 15, "16:9", "bad-time", start_sec=8)
    with pytest.raises(LightError, match="原片一致"):
        await media.start_whitebox(workshop.ctx, workshop.ids["source"], "固定动作", 15, "9:16", "bad-shape")
    generic = video.VideoGenerateArgs(action="submit", model=media.WAN_MODEL, prompt="Do another thing.",
                                      idempotency_key=media._key(workshop.ctx, "whitebox", "generic-brute"))
    refused = await video.execute_generate(generic, workshop.ctx)
    assert refused.metadata["validation_failed"] and "草稿操作" in refused.output
    workshop.sent.assert_not_awaited()
    workshop.encoder.assert_not_awaited()


def _spec(*, has_audio=False):
    return MotionSpec.model_validate({
        "segments": [{"whitebox_key": "media-templates/motion/test/whitebox.mp4", "duration_sec": 15,
                      "aspect_ratio": "16:9", "action": "奔跑并展示商品", "has_audio": has_audio}],
        "skeleton": [{"key": "ending", "fact": "停下并展示手上的物品"}],
        "core": "引出一件出人意料的宝贝", "needs": {"hero_image": "required", "product_image": "required"},
        "samples": [{"model": METASO_MODEL, "output_key": "media-templates/motion/test/sample.mp4", "prompt": "演示",
                     "mapping": {"ending": "展示包裹"}}],
    })


@pytest.mark.parametrize("has_audio", [False, True])
@pytest.mark.parametrize("native_tags", [False, True])
async def test_workshop_sample_validates_without_images_and_dispatches_ready_references(workshop, native_tags, has_audio):
    whitebox = await _complete((await _start(workshop))["job_id"])
    spec = _spec(has_audio=has_audio)
    if native_tags:
        prompt = "(S1) says <d>[English] HELLO, WORLD!</d> then <d>[Vietnamese] Xin chào bạn.</d>"
        expected_lines = ["<d>[English] HELLO, WORLD!</d>", "<d>[Vietnamese] Xin chào bạn.</d>"]
    else:
        prompt = 'The main figure raises a parcel.\nSpoken line: old line.\noverall_soundscape: market sounds.'
        expected_lines = ["<d>[English] hello world</d>", "<d>[Vietnamese] Xin chào bạn.</d>"]
    lines = [media.MotionSpokenLine(speaker="hero", text=line) for line in ("hello world", "Xin chào bạn.")]
    pending = {"hero_image": {"source": "generated"}, "product_image": {"source": "generated"}}
    with pytest.raises(LightError, match="对应表"):
        await media.validate_sample(workshop.ctx, whitebox, spec, prompt, {}, lines, pending, "sample-1",
                                    no_speech=False, resolution="768p")
    ready_prompt = await media.validate_sample(workshop.ctx, whitebox, spec, prompt, {"ending": "展示包裹"},
                                               lines, pending, "sample-1", no_speech=False, resolution="768p")
    assert "<Picture 1>" in ready_prompt and "<Picture 2>" in ready_prompt
    assert (WHITEBOX_AUDIO_GUIDANCE in ready_prompt) is has_audio
    workshop.sent.assert_awaited_once()
    ready = {"hero_image": {"source": "generated", "asset_id": workshop.ids["hero"]},
             "product_image": {"source": "uploaded", "asset_id": workshop.ids["product"]}}
    sample = await media.start_sample(workshop.ctx, whitebox, spec, prompt, {"ending": "展示包裹"}, lines,
                                      ready, "sample-1")
    assert sample["hero_image_id"] == workshop.ids["hero"] and sample["product_image_id"] == workshop.ids["product"]
    assert "<Picture 1>" in sample["prompt"] and "<Picture 2>" not in sample["prompt"]
    route, _, body = workshop.sent.await_args.args
    assert route.model == METASO_MODEL
    provider_prompt = body["content"][0]["text"]
    assert (WHITEBOX_AUDIO_GUIDANCE in provider_prompt) is has_audio
    assert provider_prompt.count("<d>") == 2
    assert provider_prompt.index(expected_lines[0]) < provider_prompt.index(expected_lines[1])
    if not native_tags:
        assert provider_prompt.index(expected_lines[1]) < provider_prompt.index("overall_soundscape:")
        assert "The main figure raises a parcel." in provider_prompt
        assert "old line" not in provider_prompt
    assert [item["role"] for item in body["content"][1:]] == ["reference_video", "reference_image", "reference_image"]
    output = await _complete(sample["job_id"])
    resumed = await media.existing(workshop.ctx, "sample-1")
    assert resumed["asset_id"] == output and resumed["hero_image_id"] == sample["hero_image_id"]
    assert resumed["prompt"] == sample["prompt"]
    assert workshop.sent.await_count == 2


async def test_sample_leaves_a_role_to_the_video_model(workshop):
    whitebox = await _complete((await _start(workshop))["job_id"])
    images = {"hero_image": {"source": "none"},
              "product_image": {"source": "generated", "asset_id": workshop.ids["product"]}}
    sample = await media.start_sample(workshop.ctx, whitebox, _spec(), "Nobody speaks.", {"ending": "展示包裹"},
                                      [], images, "sample-no-hero", no_speech=True)
    assert sample["hero_image_id"] is None and sample["product_image_id"] == workshop.ids["product"]
    assert sample["image_sources"] == {"product_image": "generated"}
    assert "<Picture 1>" in sample["prompt"] and "<Picture 2>" not in sample["prompt"]
    body = workshop.sent.await_args.args[2]
    assert [item["role"] for item in body["content"][1:]] == ["reference_video", "reference_image"]

    nothing = {"hero_image": {"source": "none"}, "product_image": {"source": "none"}}
    bare = await media.start_sample(workshop.ctx, whitebox, _spec(), "Nobody speaks.", {"ending": "展示包裹"},
                                    [], nothing, "sample-no-images", no_speech=True)
    assert bare["image_sources"] == {} and "<Picture" not in bare["prompt"]
    body = workshop.sent.await_args.args[2]
    assert [item["role"] for item in body["content"][1:]] == ["reference_video"]


async def test_sample_sends_the_templates_own_pictures_in_order(workshop):
    whitebox = await _complete((await _start(workshop))["job_id"])
    images = {"chaser": {"source": "uploaded", "asset_id": workshop.ids["hero"], "name": "追的人"},
              "drink_b": {"source": "none", "name": "第二款饮品"},
              "drink_a": {"source": "generated", "asset_id": workshop.ids["product"], "name": "第一款饮品"}}
    sample = await media.start_sample(workshop.ctx, whitebox, _spec(), "Nobody speaks.", {"ending": "展示包裹"},
                                      [], images, "sample-own-slots", no_speech=True)
    assert "<Picture 1> 是「追的人」的参考" in sample["prompt"] and "<Picture 2> 是「第一款饮品」的参考" in sample["prompt"]
    assert "第二款饮品" not in sample["prompt"] and sample["hero_image_id"] is None
    body = workshop.sent.await_args.args[2]
    assert [item["role"] for item in body["content"][1:]] == ["reference_video", "reference_image", "reference_image"]


async def test_pending_image_does_not_start_h3(workshop):
    whitebox = await _complete((await _start(workshop))["job_id"])
    images = {"hero_image": {"source": "generated"},
              "product_image": {"source": "uploaded", "asset_id": workshop.ids["product"]}}
    with pytest.raises(LightError, match="等待样片参考图") as held:
        await media.start_sample(workshop.ctx, whitebox, _spec(), "Nobody speaks.", {"ending": "展示包裹"},
                                 [], images, "sample-pending-hero", no_speech=True)
    assert held.value.code == "MOTION_WORKSHOP_ASSET"
    assert await media.existing(workshop.ctx, "sample-pending-hero") is None
    workshop.sent.assert_awaited_once()


@pytest.mark.parametrize("case,signals,report,passed", [
    ("volume", {"audio": True}, None, False),
    ("soft subtitle", {"subtitles": True}, None, False),
    ("bad duration", {"seconds": 14.5}, None, False),
    ("wrong ratio", {"ratio": "1:1"}, None, False),
    ("burned text", {}, {"has_text": True, "items": [{"text": "烧入字幕"}]}, False),
    ("vision absent", {}, None, False),
    ("clean", {}, {"has_text": False, "items": []}, True),
])
async def test_whitebox_report_has_real_physical_facts_and_text_evidence(workshop, monkeypatch, case, signals, report, passed):
    whitebox = await _complete((await _start(workshop))["job_id"])
    monkeypatch.setattr(media, "_probe", AsyncMock(return_value=facts(**signals)))
    vision = AsyncMock(return_value=ToolResult(metadata={"status": "completed", "job_id": "text-proof", "screen_text": report}))
    monkeypatch.setattr(media, "_analyze", vision)
    checked = await media.inspect_whitebox(workshop.ctx, whitebox, 15, "16:9")
    assert checked["passed"] is passed
    if signals:
        vision.assert_not_awaited()
    else:
        vision.assert_awaited_once_with(workshop.ctx, whitebox, text_only=True)
        assert checked["has_text"] == (report or {}).get("has_text"), case


@pytest.mark.parametrize("has_audio", [False, True])
async def test_whitebox_review_requires_the_requested_track(workshop, monkeypatch, has_audio):
    whitebox = await _complete((await _start(workshop))["job_id"])
    monkeypatch.setattr(media, "_probe", AsyncMock(return_value=facts(audio=has_audio)))
    vision = AsyncMock(return_value=ToolResult(metadata={"status": "completed", "screen_text": {"has_text": False}}))
    monkeypatch.setattr(media, "_analyze", vision)
    checked = await media.inspect_whitebox(workshop.ctx, whitebox, 15, "16:9", retain_source_audio=True)
    assert checked["passed"] is has_audio
    assert checked["has_audio"] is has_audio
    if has_audio:
        vision.assert_awaited_once_with(workshop.ctx, whitebox, text_only=True)
    else:
        assert "白模缺少音轨" in checked["findings"]
        vision.assert_not_awaited()


async def test_original_transcription_and_visual_rule_draft_use_timed_evidence_once(workshop, monkeypatch):
    whitebox = await _complete((await _start(workshop))["job_id"])
    transcript = {"text": "跑快点。停一下。", "duration_ms": 22_000,
                  "sentences": [{"from_sec": 0.1, "to_sec": 1, "text": "跑快点。"},
                                {"from_sec": 3, "to_sec": 4.7, "text": "停一下。"}]}
    transcribe = AsyncMock(return_value=transcript)
    target = video.VideoTranscriptionTarget("dashscope", "fun-asr", "test", "https://asr.invalid", 30, 1, .8)
    monkeypatch.setattr(video, "_configured_transcription_target", lambda: target)
    monkeypatch.setattr(video, "_provider_transcribe", transcribe)
    observe = AsyncMock(return_value=ToolResult(metadata={"status": "completed", "analysis": {
        "visual_style": "手持跟拍，末尾俯视。", "hook": "主角展示藏起来的物品", "structure": [
            {"from_sec": 0, "to_sec": 5, "what": "沿街追逐。"}, {"from_sec": 5, "to_sec": 15, "what": "停下并亮出物品。"},
        ],
    }}))
    monkeypatch.setattr(media, "_analyze", observe)
    first = await media.transcribe(workshop.ctx, workshop.ids["source"])
    assert first["text"] == transcript["text"] and first["sentences"] == transcript["sentences"]
    assert (await media.transcribe(workshop.ctx, workshop.ids["source"]))["job_id"] == first["job_id"]
    draft = await media.draft_rules(workshop.ctx, workshop.ids["source"], whitebox, duration_sec=15, source_start_sec=2)
    assert draft["core"] == "主角展示藏起来的物品"
    assert [item["key"] for item in draft["skeleton"]] == ["camera", "action_1", "action_2"]
    assert draft["speech"] == [{"from_sec": 1, "to_sec": pytest.approx(2.7), "speaker": "待校对说话人"}]
    observe.assert_awaited_once_with(workshop.ctx, whitebox, text_only=False)
    transcribe.assert_awaited_once()


async def test_ambiguous_workshop_dispatch_recovers_exact_job_without_replay(workshop):
    request = httpx.Request("POST", "https://dashscope.aliyuncs.com/videos")
    workshop.sent.side_effect = httpx.ReadTimeout("unconfirmed provider admission", request=request)
    result = await _start(workshop)
    assert result["status"] == "outcome_unknown"
    assert (await media.existing(workshop.ctx, "whitebox-1"))["job_id"] == result["job_id"]
    assert (await media.status(workshop.ctx, result["job_id"]))["status"] == "outcome_unknown"
    assert (await media.cancel(workshop.ctx, result["job_id"]))["status"] == "outcome_unknown"
    direct = video.VideoGenerateArgs(action="cancel", job_id=result["job_id"])
    assert (await video.execute_generate(direct, workshop.ctx)).metadata["failure_code"] == "MOTION_WORKSHOP_UNKNOWN_OUTCOME"
    assert (await video.execute_generate(direct, workshop.other_ctx)).metadata["failure_code"] == "MOTION_WORKSHOP_JOB"
    with pytest.raises(LightError, match="原任务是否受理仍未确认"):
        await media.start_whitebox(workshop.ctx, workshop.ids["source"], "换个开头", 15, "16:9", "replacement")
    workshop.sent.assert_awaited_once()
    workshop.encoder.assert_awaited_once()


@pytest.mark.parametrize("accepted", [False, True])
async def test_resolving_unknown_video_checks_original_receipt_under_lock(workshop, monkeypatch, accepted):
    request = httpx.Request("POST", "https://dashscope.aliyuncs.com/videos")
    workshop.sent.side_effect = httpx.ReadTimeout("unconfirmed provider admission", request=request)
    submitted = await _start(workshop)
    job_id = submitted["job_id"]
    assert submitted["status"] == "outcome_unknown"
    operation = {"job_id": job_id, "key": "whitebox-1"}
    resolution = {"reason": "Provider console confirmed no admission.", "operator_id": workshop.ctx.user_id,
                  "created_at": datetime.now(timezone.utc).isoformat()}
    if accepted:
        async with get_db_session() as db:
            current = await db.get(VideoJob, job_id)
            current.provider_task_id = "recovered-wan"
        with pytest.raises(LightError, match="已找到原任务"):
            async with get_db_session() as db:
                await media.abandon_unknown(db, workshop.ctx, operation, resolution)
        provider_status = AsyncMock(return_value={"output": {"task_id": "recovered-wan", "task_status": "RUNNING"}})
        monkeypatch.setattr(video_providers, "status", provider_status)
        assert (await media.status(workshop.ctx, job_id))["status"] == "in_progress"
        provider_status.assert_awaited_once()
        assert provider_status.await_args.args[1] == "recovered-wan"
    else:
        async with get_db_session() as db:
            await media.abandon_unknown(db, workshop.ctx, operation, resolution)
        async with get_db_session() as db:
            current = await db.get(VideoJob, job_id)
            assert current.provider_task_id is None and current.status == "cancelled"
            assert current.result_data["outcome_resolution"] == resolution
        await media._require_no_unresolved_take(workshop.ctx, "future-explicit-user-request")
    workshop.sent.assert_awaited_once()


async def test_soundtrack_job_keeps_source_server_side_and_sends_no_speaking_direction(workshop):
    from light.motion_soundtrack import SILENT_PERFORMANCE, for_job

    whitebox = await _complete((await _start(workshop))["job_id"])
    soundtrack = {"asset_id": workshop.ids["source"], "start_sec": 2.5}
    sample = await media.start_sample(workshop.ctx, whitebox, _spec(), "Silent scene.", {"ending": "展示包裹"},
                                      [], {}, "soundtrack-sample", no_speech=True, soundtrack=soundtrack)
    _, _, body = workshop.sent.await_args.args
    assert SILENT_PERFORMANCE in body["content"][0]["text"]
    assert [item["role"] for item in body["content"][1:]] == ["reference_video"]
    assert workshop.ids["source"] not in str(body) and workshop.ids["source"] not in str(sample)
    async with get_db_session() as db:
        job = await db.get(VideoJob, sample["job_id"])
    assert job.request_data["motion_soundtrack"] == soundtrack
    original = await for_job(job, workshop.ctx)
    assert original.original_key == f"test/source.{workshop.ids['source']}" and original.start_sec == 2.5


async def test_sample_sends_one_voice_reference_as_timbre(workshop, monkeypatch):
    import wave
    from hashlib import sha256
    from io import BytesIO

    from light import motion_voice

    whitebox = await _complete((await _start(workshop))["job_id"])
    audio = "voice-" + uuid4().hex
    source_key = "test/character.wav"
    recording = BytesIO()
    with wave.open(recording, "wb") as output:
        output.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        output.writeframes(b"\x00" * (4 * 8000 * 2))
    wav = recording.getvalue()
    etag = sha256(wav).hexdigest()

    async with get_db_session() as db:
        db.add(FileAsset(id=audio, user_id=workshop.ctx.user_id, workspace_id=workshop.ctx.workspace_id,
                         name="character.wav", mime="audio/wav", size=len(wav), status="ready",
                         oss_key=source_key, created_at=datetime.now(timezone.utc), source="user"))
    head = AsyncMock(return_value={"size": len(wav), "etag": etag})

    async def read(key, *, if_match, **_kwargs):
        assert key == source_key and if_match == etag
        yield wav

    monkeypatch.setattr(workshop.oss, "head_object_info", head, raising=False)
    monkeypatch.setattr(workshop.oss, "get_object_chunks", read, raising=False)
    monkeypatch.setattr(motion_voice, "get_oss", lambda: workshop.oss)
    probe = AsyncMock(return_value={"duration_sec": 4, "mime": "audio/wav", "extension": "wav"})
    monkeypatch.setattr(motion_voice, "_probe_bytes", probe)
    lines = [media.MotionSpokenLine(speaker="hero", text="等一下")]
    await media.start_sample(workshop.ctx, whitebox, _spec(), "(S1) says <d>[Chinese] 等一下</d>",
                             {"ending": "展示包裹"}, lines, {}, "voice", voice_asset_id=audio)
    probe.assert_awaited_once_with(wav, "wav")
    assert head.await_count == 2
    body = workshop.sent.await_args.args[2]
    assert "<Audio 1>" in body["content"][0]["text"]
    assert "vocal timbre only" in body["content"][0]["text"]
    assert "Speak only the supplied dialogue" in body["content"][0]["text"]
    assert [item["role"] for item in body["content"][1:]] == ["reference_video", "reference_audio"]


async def test_voice_source_window_uses_owned_source_and_reuses_the_private_clip(workshop, monkeypatch):
    import hashlib
    import json

    from light import motion_voice

    async def work(*argv, **kwargs):
        if argv[0] == "ffprobe":
            return json.dumps({"streams": [{"codec_type": "audio"}],
                               "format": {"format_name": "wav", "duration": "3.5"}}).encode()
        Path(argv[-1]).write_bytes(b"test-wav")
        return b""

    encoder = AsyncMock(side_effect=work)
    monkeypatch.setattr(media, "_run", encoder)
    monkeypatch.setattr(workshop.oss, "head_object_info", AsyncMock(return_value=None), raising=False)
    monkeypatch.setattr(motion_voice, "get_oss", lambda: workshop.oss)
    asset_id, facts = await motion_voice.extract(workshop.ctx, workshop.ids["source"], 6.25, 3.5)
    assert facts == {"mime": "audio/wav", "extension": "wav", "duration_sec": 3.5,
                     "sha256": hashlib.sha256(b"test-wav").hexdigest()}
    args = encoder.await_args_list[0].args
    assert args[args.index("-ss") + 1] == "6.25"
    assert args[args.index("-t") + 1] == "3.5"
    assert args[args.index("-map") + 1] == "0:a:0"
    assert "-vn" in args
    assert (await motion_voice.extract(workshop.ctx, workshop.ids["source"], 6.25, 3.5))[0] == asset_id
    assert len(workshop.oss.uploads) == 1
    assert encoder.await_count == 2
    with pytest.raises(LightError, match="有效区间"):
        await motion_voice.extract(workshop.ctx, workshop.ids["source"], 20, 3.5)
    with pytest.raises(LightError, match="素材不存在"):
        await motion_voice.extract(workshop.ctx, workshop.ids["foreign"], 0, 3.5)
