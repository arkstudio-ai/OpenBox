"""video_analyze: sandbox sampling, frame floor, staging, metering, caching."""
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

import tool.video_analyze as va
from tool.tool import ToolContext
from tool.video_analyze import VideoAnalyzeArgs, execute
from video.analysis import parse_analysis, AnalysisParseError

GOOD_JSON = '{"form":"口播","topic":"留白","audience":"装修人群","hook":"别把家塞满","structure":[{"from_sec":0,"to_sec":5,"what":"抛观点"}],' \
            '"visual_style":"书房中景","script_text":"装修真正高级的地方是留白","on_screen_text":["留白"],"topics":["装修"],' \
            '"recreate_elements":{"presenter":"女","scene":"书房","pace":"稳","caption_style":"底部白字","music":"无"},"risk_notes":""}'


def test_structured_vision_reads_function_arguments_when_content_is_empty():
    """MiniMax may put the report in a tool call and leave content empty."""
    function = SimpleNamespace(name="report_video_analysis", arguments=GOOD_JSON)
    response = SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="tool_calls",
        message=SimpleNamespace(content=None, tool_calls=[SimpleNamespace(function=function)]),
    )])
    text = va._vision_output(response, "report_video_analysis")
    assert parse_analysis(text).topic == "留白"
    assert "structure" in va._vision_contract("video_analyze")["parameters"]["properties"]
    assert "has_text" in va._vision_contract("video_screen_text")["parameters"]["properties"]


def test_structured_vision_rejects_truncated_report_even_if_json_parses():
    response = SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="length", message=SimpleNamespace(content=GOOD_JSON, tool_calls=[]),
    )])
    with pytest.raises(AnalysisParseError, match="truncated"):
        va._vision_output(response, "report_video_analysis")


def test_structured_vision_does_not_accept_unrelated_function_as_analysis():
    response = SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="tool_calls", message=SimpleNamespace(content=None, tool_calls=[
            SimpleNamespace(function=SimpleNamespace(name="unrelated", arguments=GOOD_JSON)),
        ]),
    )])
    with pytest.raises(AnalysisParseError):
        parse_analysis(va._vision_output(response, "report_video_analysis"))


class FakeSandbox:
    base_url = "http://sandbox.test"

    def __init__(self, *, frames=8, audio=True, duration=25.3, ffmpeg=True):
        self.frames, self.audio, self.duration, self.ffmpeg = frames, audio, duration, ffmpeg
        self.commands: list[str] = []

    async def execute(self, command, timeout=120, workdir="/workspace"):
        self.commands.append(command)
        if "ffprobe" in command:
            if not self.ffmpeg:
                return SimpleNamespace(exit_code=9, stdout="NO_FFMPEG", stderr="")
            return SimpleNamespace(exit_code=0, stdout=f"{self.duration}\n", stderr="")
        if "ffmpeg -y" in command:
            names = [f"frame_{i:02d}.jpg" for i in range(1, self.frames + 1)] + (["audio.mp3"] if self.audio else [])
            return SimpleNamespace(exit_code=0, stdout="\n".join(names), stderr="")
        if "obx-file put" in command:
            oks = [f"OK:{seg.split('OK:')[1].split(' ')[0]}" for seg in command.split("echo ")[1::2] if seg.startswith("OK:")]
            return SimpleNamespace(exit_code=0, stdout="\n".join(oks), stderr="")
        return SimpleNamespace(exit_code=0, stdout="", stderr="")


class FakeOss:
    bucket = "b"; host = "b.oss-cn-shanghai.aliyuncs.com"; endpoint = "oss-cn-shanghai.aliyuncs.com"; region = "cn-shanghai"
    internal_host = "b.oss-cn-shanghai-internal.aliyuncs.com"

    def presign_put(self, key, mime, expires_sec=600, internal=False):
        return f"https://{self.host}/{key}?put"

    def presign_get(self, key, expires_sec=3600, **_):
        return f"https://{self.host}/{key}?get"


@pytest.fixture
def env(monkeypatch):
    oss = FakeOss()
    monkeypatch.setattr("core.oss.get_oss", lambda: oss)

    async def ensure_cli(*_a, **_k):
        return None
    monkeypatch.setattr("sandbox.assets.ensure_cli", ensure_cli)
    monkeypatch.setattr("sandbox.assets._use_internal_oss", lambda _o: False)

    async def transcribe(url):
        return {"text": "装修真正高级的地方是留白", "duration_ms": 25300, "model": "fun-asr", "provider": "dashscope"}
    monkeypatch.setattr(va, "_transcribe", transcribe)

    calls = {}

    async def complete(ctx, *, model, frames, duration, transcript, timeout):
        calls.update({"model": model, "frames": frames, "duration": duration, "transcript": transcript})
        return GOOD_JSON, {"input": 9000, "output": 1600, "total": 10600}, Decimal("0.09")
    monkeypatch.setattr(va, "_complete", complete)
    monkeypatch.setenv("BILLING_MODE", "shadow")
    return oss, calls


async def _ctx(sandbox):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    uid, wid = "u_" + uuid.uuid4().hex[:8], "w_" + uuid.uuid4().hex[:8]
    aid = "asset_" + uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(FileAsset(id=aid, user_id=uid, workspace_id=wid, session_id="s1", project_id=None, name="hot.mp4",
                         oss_key=f"assets/{uid}/{aid}/hot.mp4", mime="video/mp4", size=10, status="ready", source="agent",
                         transient=False, created_at=now))
    return ToolContext(user_id=uid, workspace_id=wid, session_id="s1", message_id="m1", sandbox=sandbox), aid


def _kv(result):
    return dict(line.split("=", 1) for line in result.output.splitlines() if "=" in line)


def test_args_and_schema_parsing():
    with pytest.raises(ValidationError, match="requires source"):
        VideoAnalyzeArgs(action="analyze")
    with pytest.raises(ValidationError, match="requires job_id"):
        VideoAnalyzeArgs(action="status")
    parsed = parse_analysis("```json\n" + GOOD_JSON + "\n```")
    assert parsed.form == "口播" and parsed.structure[0].to_sec == 5
    with pytest.raises(AnalysisParseError):
        parse_analysis("sorry, no")
    with pytest.raises(AnalysisParseError):
        parse_analysis('{"form": "舞蹈"}')  # not in the vocabulary


async def test_direct_media_url_is_sampled_transcribed_analysed_and_cached(env):
    oss, calls = env
    sb = FakeSandbox()
    ctx, _ = await _ctx(sb)
    url = "https://v11-weba.douyinvod.com/abc/video.mp4?x=1"
    result = await execute(VideoAnalyzeArgs(source=url), ctx)
    kv = _kv(result)
    assert kv["status"] == "completed" and kv["frames_used"] == "8" and kv["duration_sec"] == "25.3"
    assert result.metadata["analysis"]["form"] == "口播"
    assert len(calls["frames"]) == 8 and calls["frames"][0].endswith("frame_01.jpg?get")
    assert "留白" in calls["transcript"]
    # Referer + UA headers for douyin CDN, frames spread across the duration
    assert any("Referer: https://www.douyin.com/" in c for c in sb.commands)
    assert any("fps=0.316" in c for c in sb.commands)  # 8 / 25.3
    # STT (0.05) + vision (0.09) reported
    assert kv["credits"] == "0.14"
    # second call: cached, no sandbox work
    n = len(sb.commands)
    again = await execute(VideoAnalyzeArgs(source=url), ctx)
    assert again.metadata["cached"] is True and _kv(again)["job_id"] == kv["job_id"] and len(sb.commands) == n
    # force re-runs
    forced = await execute(VideoAnalyzeArgs(source=url, force=True), ctx)
    assert forced.metadata.get("cached") is None and _kv(forced)["job_id"] != kv["job_id"]


async def test_autopilot_reserves_transcription_and_blocks_another_analysis(env, monkeypatch):
    from autopilot import ledger
    from autopilot.tiers import minimum_credits_per_video
    from billing.media import quote_transcription
    from core.config import get_config

    from unittest.mock import AsyncMock
    transcribe = AsyncMock(wraps=va._transcribe)
    monkeypatch.setattr(va, "_transcribe", transcribe)
    ctx, _ = await _ctx(FakeSandbox())
    ctx.session_id = uuid.uuid4().hex
    cap = minimum_credits_per_video("medium")
    price = quote_transcription(get_config().video_transcription.model, 25.3).credits
    run = ledger.start(session_id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                       template={"credits_cap_per_run": str(cap)})
    ledger.guard_paid_step(ctx.session_id, kind="generation", credits=cap - price)

    first = await execute(VideoAnalyzeArgs(source="https://v11-weba.douyinvod.com/abc/video.mp4"), ctx)
    assert first.metadata["status"] == "completed"
    assert run.reserved == cap and run.reservations[-1].kind == "transcription"
    assert run.reservations[-1].credits == price
    next_result = await execute(VideoAnalyzeArgs(source="https://v11-weba.douyinvod.com/def/video.mp4"), ctx)
    assert next_result.metadata["budget_stop"] and next_result.metadata["status"] == "failed"
    transcribe.assert_awaited_once()


async def test_own_bucket_url_is_signed_for_ffmpeg_and_cached_by_unsigned_key(env):
    """A bare URL into the private asset bucket 403s in ffprobe; it must be presigned,
    and the cache key must be the stable unsigned object so a re-run hits the cache."""
    from urllib.parse import quote

    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    oss, _ = env
    sb = FakeSandbox()
    ctx, aid = await _ctx(sb)
    key = f"assets/{ctx.user_id}/{aid}/留白装修口播 15 秒.mp4"
    async with get_db_session() as db:
        (await db.get(FileAsset, aid)).oss_key = key
    url = f"https://{oss.host}/{quote(key)}"
    result = await execute(VideoAnalyzeArgs(source=url), ctx)
    kv = _kv(result)
    assert kv["status"] == "completed"
    assert any(f"{key}?get" in c and "ffprobe" in c for c in sb.commands), sb.commands[:2]
    # no douyin Referer for our own bucket
    assert not any("Referer:" in c for c in sb.commands)
    # oss:// spelling and the percent-encoded https spelling resolve to the same cached job
    again = await execute(VideoAnalyzeArgs(source=f"oss://{oss.bucket}/{key}"), ctx)
    assert again.metadata["cached"] is True and _kv(again)["job_id"] == kv["job_id"]
    explicit_https_port = await execute(VideoAnalyzeArgs(source=f"https://{oss.host}:443/{quote(key)}"), ctx)
    assert explicit_https_port.metadata["cached"] is True
    bare = await execute(VideoAnalyzeArgs(source=key), ctx)
    assert bare.metadata["cached"] is True and _kv(bare)["job_id"] == kv["job_id"]
    # someone else's object in our bucket is refused, not signed
    other = await execute(VideoAnalyzeArgs(source=f"https://{oss.host}/assets/u_other/x/hot.mp4"), ctx)
    assert other.title == "Analysis refused" and "not your asset" in other.output
    assert not any("u_other" in c for c in sb.commands)


async def test_bucket_references_never_sign_a_private_or_unavailable_asset(env, monkeypatch):
    from unittest.mock import Mock
    from urllib.parse import quote

    from db.base import get_db_session
    from db.models.file_asset import FileAsset, MOTION_VOICE_REFERENCE_ID_PREFIX

    oss, _ = env
    sandbox = FakeSandbox()
    ctx, _ = await _ctx(sandbox)
    private = f"assets/{ctx.user_id}/voice/private.wav"
    references = {
        MOTION_VOICE_REFERENCE_ID_PREFIX + "private": (private, "audio/wav", ctx.workspace_id, "ready"),
        "ambiguous-alias": (private, "video/mp4", ctx.workspace_id, "ready"),
        "other-workspace": (f"assets/{ctx.user_id}/elsewhere.mp4", "video/mp4", "w_elsewhere", "ready"),
        "pending": (f"assets/{ctx.user_id}/pending.mp4", "video/mp4", ctx.workspace_id, "pending"),
        "own-audio": (f"assets/{ctx.user_id}/ordinary.wav", "audio/wav", ctx.workspace_id, "ready"),
    }
    async with get_db_session() as db:
        for ref, (key, mime, workspace, status) in references.items():
            db.add(FileAsset(id=f"{ref}-{uuid.uuid4().hex[:8]}", user_id=ctx.user_id, workspace_id=workspace,
                             session_id=ctx.session_id, name=key.rsplit("/", 1)[1], oss_key=key, mime=mime,
                             status=status, size=100, created_at=datetime.now(timezone.utc)))
    sign = Mock(wraps=oss.presign_get)
    monkeypatch.setattr(oss, "presign_get", sign)
    for ref in (
        f"https://{oss.host}/{quote(private)}?previous-signature",
        f"https://{oss.internal_host}/{private}", f"https://{oss.host}:443/{private}",
        f"oss://{oss.bucket}/{private}", private,
        *(f"https://{oss.host}/{entry[0]}" for label, entry in references.items() if label in {
            "other-workspace", "pending", "own-audio",
        }),
        f"https://{oss.host}/assets/{ctx.user_id}/unregistered.mp4",
    ):
        result = await execute(VideoAnalyzeArgs(source=ref), ctx)
        assert result.title == "Analysis refused", result.output
    sign.assert_not_called()
    assert not sandbox.commands


async def test_legacy_asset_url_requires_a_source_session_in_the_current_workspace(env):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.session import Session

    oss, _ = env
    ctx, asset_id = await _ctx(FakeSandbox())
    session_id = "legacy-" + uuid.uuid4().hex
    async with get_db_session() as db:
        row = await db.get(FileAsset, asset_id)
        row.workspace_id = ""
        row.session_id = session_id
        key, now = row.oss_key, row.created_at
        db.add(Session(id=session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id, project_id="legacy",
                       created_at=now, updated_at=now))
    source = f"https://{oss.host}/{key}"
    kind, signed, _seed = await va._resolve_source(source, ctx)
    assert kind == "url" and signed == f"{source}?get"
    ctx.workspace_id = "another-workspace"
    with pytest.raises(va.AnalyzeRefusal, match="not your asset"):
        await va._resolve_source(source, ctx)


async def test_owned_asset_is_materialised_and_foreign_or_non_video_refused(env, monkeypatch):
    sb = FakeSandbox()
    ctx, aid = await _ctx(sb)

    async def materialize(asset, ctx):
        return f"/workspace/generated_videos/{asset.name}"
    monkeypatch.setattr("tool.video_production._materialize_asset", materialize)
    result = await execute(VideoAnalyzeArgs(source=aid), ctx)
    assert _kv(result)["status"] == "completed"
    assert any("/workspace/generated_videos/hot.mp4" in c for c in sb.commands)

    other, _ = await _ctx(sb)
    refused = await execute(VideoAnalyzeArgs(source=aid), other)
    assert "not a ready asset owned by you" in refused.output
    refused = await execute(VideoAnalyzeArgs(source="https://example.com/page.html"), ctx)
    assert "not a known media host" in refused.output


async def test_too_few_frames_is_a_failure_not_a_text_fallback(env):
    oss, calls = env
    ctx, _ = await _ctx(FakeSandbox(frames=2))
    result = await execute(VideoAnalyzeArgs(source="https://v1.douyinvod.com/x.mp4"), ctx)
    assert result.metadata["status"] == "failed" and "need ≥4" in result.output and "NOT run" in result.output
    assert calls == {}  # the model was never called
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    async with get_db_session() as db:
        job = await db.get(VideoJob, result.metadata["job_id"])
    assert job.status == "failed" and "frame" in job.error


async def test_retry_after_failure_reuses_the_job_and_clears_the_stale_error(env):
    """Same source after a failed attempt: the failed row is retried, and the
    completed output must not still show the previous attempt's error."""
    sb = FakeSandbox(ffmpeg=False)
    ctx, _ = await _ctx(sb)
    url = "https://v11-weba.douyinvod.com/retry/video.mp4"
    failed = await execute(VideoAnalyzeArgs(source=url), ctx)
    assert failed.metadata["status"] == "failed" and "no ffmpeg" in failed.output
    sb.ffmpeg = True
    ok = await execute(VideoAnalyzeArgs(source=url), ctx)
    kv = _kv(ok)
    assert kv["status"] == "completed" and kv["job_id"] == failed.metadata["job_id"]
    assert "error=" not in ok.output
    again = await execute(VideoAnalyzeArgs(source=url), ctx)
    assert again.metadata["cached"] is True and "error=" not in again.output


async def test_missing_ffmpeg_and_overlong_video_are_refused(env):
    ctx, _ = await _ctx(FakeSandbox(ffmpeg=False))
    result = await execute(VideoAnalyzeArgs(source="https://v1.douyinvod.com/x.mp4"), ctx)
    assert "no ffmpeg" in result.output
    ctx, _ = await _ctx(FakeSandbox(duration=1200))
    result = await execute(VideoAnalyzeArgs(source="https://v1.douyinvod.com/x.mp4"), ctx)
    assert "limit is 600s" in result.output


async def test_no_audio_skips_transcription_and_unparseable_model_output_fails_cleanly(env, monkeypatch):
    oss, calls = env
    ctx, _ = await _ctx(FakeSandbox(audio=False))
    result = await execute(VideoAnalyzeArgs(source="https://v1.douyinvod.com/silent.mp4"), ctx)
    assert _kv(result)["status"] == "completed" and calls["transcript"] == "" and _kv(result)["credits"] == "0.09"

    async def garbage(ctx, **_k):
        return "I cannot help with that", {}, Decimal("0.01")
    monkeypatch.setattr(va, "_complete", garbage)
    ctx2, _ = await _ctx(FakeSandbox())
    result = await execute(VideoAnalyzeArgs(source="https://v1.douyinvod.com/other.mp4"), ctx2)
    assert result.metadata["status"] == "failed" and "no JSON object" in result.output


def test_tool_is_registered_exposed_and_build_only():
    from agent.agent import AGENTS, BUILD_ONLY_WORKFLOW_TOOLS
    from agent.tool_exposure import INTENT_PACKS

    assert "video_analyze" in BUILD_ONLY_WORKFLOW_TOOLS and "video_analyze" in AGENTS["build"].tools
    assert "video_analyze" in INTENT_PACKS["video"]
    from agent.processor import _needs_runtime_preparation
    tool = va.video_analyze_tool
    for args, expected in [
        ({"action": "status", "job_id": "j"}, False),
        ({"action": "screen_text", "source": "asset:asset_owned"}, False),
        ({"action": "screen_text", "source": "/workspace/clip.mp4"}, True),
        ({"action": "analyze", "source": "asset_owned"}, True),
        ({"action": "analyze", "source": "asset_owned", "transcribe": False}, False),
    ]:
        assert _needs_runtime_preparation(tool, args, {}) is expected
        assert _needs_runtime_preparation(SimpleNamespace(id="batch", sandbox_required=False),
            {"invocations": [{"tool": tool.id, "parameters": args}]}, {tool.id: tool}) is expected


# ── screen_text: the picture-text check behind the video skill's card 3 ─────
#
# 2026-10-15 (Gaode production, slug crab-voucher): Seedance 2.0 drew the
# presenter's lines into shots 4 and 5 as captions — with 限时 rendered as 随时 —
# although every prompt said 无字幕 twice. STT compared the audio (97.8% / 100%)
# and the cut was delivered as "clean, no captions". Only the frames show it.

from video.analysis import parse_screen_text  # noqa: E402


pytestmark = pytest.mark.usefixtures("legacy_credit_denomination")

TEXT_JSON = '{"has_text": true, "items": [{"text": "随时领券更划算", "kind": "subtitle", "frames": [10, 11, 12]},' \
            '{"text": "bossip", "kind": "watermark", "frames": [1, 99]}], "notes": "底部白字随语音出现"}'
CLEAN_JSON = '{"has_text": false, "items": [], "notes": ""}'


class FrameCountingSandbox(FakeSandbox):
    """Produces exactly the frames ffmpeg was asked for, and answers md5sum."""

    def __init__(self, *, duration=12.4, md5="a" * 32):
        super().__init__(duration=duration)
        self.md5 = md5

    async def execute(self, command, timeout=120, workdir="/workspace"):
        if command.startswith("md5sum "):
            self.commands.append(command)
            return SimpleNamespace(exit_code=0, stdout=f"{self.md5}\n", stderr="")
        if "ffmpeg -y" in command:
            import re
            self.frames = int(re.search(r"-frames:v (\d+)", command).group(1))
            self.audio = "-vn" in command
        return await super().execute(command, timeout, workdir)


@pytest.fixture
def text_env(env, monkeypatch):
    oss, calls = env
    answers = {"text": TEXT_JSON}

    async def complete(ctx, *, model, frames, duration, transcript, timeout, **kw):
        calls.update({"model": model, "frames": frames, "duration": duration, "transcript": transcript, **kw})
        return answers["text"], {"input": 4000, "output": 200, "total": 4200}, Decimal("0.03")
    monkeypatch.setattr(va, "_complete", complete)
    return oss, calls, answers


def test_screen_text_parsing_turns_frames_into_seconds_and_drops_invented_frames():
    report = parse_screen_text(TEXT_JSON, frame_count=13, interval_sec=0.95)
    assert report.has_text is True
    caption, mark = report.items
    assert caption.kind == "subtitle" and caption.frames == [10, 11, 12]
    assert caption.seconds == [8.5, 9.5, 10.4]
    assert mark.frames == [1] and mark.seconds == [0.0]  # frame 99 of 13 does not exist
    # items are evidence: a report with text in it is never "no text"
    flipped = parse_screen_text(TEXT_JSON.replace('"has_text": true', '"has_text": false'), frame_count=13, interval_sec=1)
    assert flipped.has_text is True
    assert parse_screen_text(CLEAN_JSON, frame_count=6, interval_sec=1).has_text is False
    with pytest.raises(AnalysisParseError):
        parse_screen_text("no captions, promise", frame_count=6, interval_sec=1)
    with pytest.raises(ValidationError, match="screen_text requires source"):
        VideoAnalyzeArgs(action="screen_text")


async def test_screen_text_owned_asset_needs_no_desktop_and_reuses_frames(text_env, monkeypatch):
    from dataclasses import replace
    from video import media_probe
    from tool import footage_analyze

    ctx, aid = await _ctx(None)
    samples = []

    async def meta(asset_id, *, user_id):
        assert asset_id == aid and user_id == ctx.user_id
        return {"duration_sec": 7.25}

    def snapshot(_oss, key, at, *, width, exact):
        assert key.endswith("/hot.mp4") and exact and width > 0
        samples.append(at)
        return f"https://example.org/frame-{len(samples)}.jpg"

    monkeypatch.setattr(media_probe, "ensure_meta", meta)
    monkeypatch.setattr(footage_analyze, "snapshot_url", snapshot)
    query = VideoAnalyzeArgs(action="screen_text", source=f"asset:{aid}")
    refused = await execute(query, replace(ctx, workspace_id="other"))
    assert refused.title.endswith("refused") and not samples
    result = await execute(query, ctx)
    assert result.metadata["status"] == "completed"
    assert len(samples) == 8 and samples[0] == 0 and samples[-1] == pytest.approx(7.2)
    again = await execute(query, ctx)
    assert again.metadata["cached"] and len(samples) == 8


async def test_visual_only_review_of_owned_take_skips_desktop_and_second_transcription(env, monkeypatch):
    from video import media_probe
    from tool import footage_analyze
    ctx, aid = await _ctx(None)
    async def meta(asset_id, *, user_id):
        assert asset_id == aid and user_id == ctx.user_id
        return {"duration_sec": 6.8}
    monkeypatch.setattr(media_probe, "ensure_meta", meta)
    monkeypatch.setattr(footage_analyze, "snapshot_url", lambda _o, _k, t, **kw: f"https://example.org/{t}.jpg")
    result = await execute(VideoAnalyzeArgs(source=aid, frames=12, transcribe=False), ctx)
    assert _kv(result)["status"] == "completed" and _kv(result)["frames_used"] == "12"
    assert _kv(result)["credits"] == "0.09" and env[1]["transcript"] == ""


@pytest.mark.parametrize("action", ["analyze", "screen_text"])
async def test_owned_visual_analysis_uses_selected_model_and_retries_original_selection(text_env, monkeypatch, action):
    from video import media_probe
    from tool import footage_analyze
    from tool.tool import ToolContext

    ctx, asset = await _ctx(None)
    ctx.model_id = "openai/first-user-model"
    complete = va._complete
    calls = []

    async def meta(*_args, **_kwargs):
        return {"duration_sec": 7.1}

    async def transient(target: ToolContext, **kwargs):
        calls.append(kwargs["model"])
        if len(calls) == 1:
            raise TimeoutError
        if action == "analyze":
            return GOOD_JSON, {}, Decimal("0.09")
        return await complete(target, **kwargs)

    monkeypatch.setattr(media_probe, "ensure_meta", meta)
    monkeypatch.setattr(footage_analyze, "snapshot_url", lambda _oss, _key, t, **kw: f"https://example.org/{t}.jpg")
    monkeypatch.setattr(va, "_complete", transient)
    failed = await execute(VideoAnalyzeArgs(action=action, source=f"asset:{asset}", transcribe=False), ctx)
    assert failed.metadata["status"] == "failed" and failed.metadata["retryable"]
    ctx.model_id = "openai/second-user-model"
    retried = await execute(VideoAnalyzeArgs(action="retry", job_id=failed.metadata["job_id"]), ctx)
    assert retried.metadata["status"] == "completed" and retried.metadata["job_id"] == failed.metadata["job_id"]
    assert calls == ["openai/first-user-model", "openai/first-user-model"]


async def test_screen_text_samples_about_one_frame_per_second_without_audio(text_env):
    oss, calls, _ = text_env
    sb = FrameCountingSandbox(duration=12.4)
    ctx, _ = await _ctx(sb)
    result = await execute(VideoAnalyzeArgs(action="screen_text", source="/workspace/generated_videos/shot4.mp4"), ctx)
    kv = _kv(result)
    assert kv["status"] == "completed" and kv["frames_used"] == "13" and kv["has_text"] == "true"
    assert result.title.endswith("有文字")
    assert any("-frames:v 13" in c and "fps=1.048" in c for c in sb.commands)  # 13 / 12.4
    assert not sb.audio and calls["transcript"] == ""
    # the prompt asks about text and nothing else, and knows the sampling interval
    assert "找出画面里出现的一切文字" in calls["prompt_text"] and "0.95 秒" in calls["prompt_text"]
    assert calls["purpose"] == "video_screen_text"
    report = result.metadata["screen_text"]
    assert report["items"][0]["text"] == "随时领券更划算" and report["items"][0]["seconds"] == [8.5, 9.5, 10.4]
    assert kv["credits"] == "0.03"
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    async with get_db_session() as db:
        job = await db.get(VideoJob, kv["job_id"])
    assert job.kind == "screen_text" and job.result_data["screen_text"]["has_text"] is True
    # status finds the screen_text job too
    status = await execute(VideoAnalyzeArgs(action="status", job_id=kv["job_id"]), ctx)
    assert _kv(status)["has_text"] == "true"


async def test_screen_text_frame_count_is_clamped_to_six_and_sixteen(text_env):
    for duration, expected in ((3.0, 6), (15.0, 15), (30.0, 16)):
        sb = FrameCountingSandbox(duration=duration, md5=uuid.uuid4().hex)
        ctx, _ = await _ctx(sb)
        result = await execute(VideoAnalyzeArgs(action="screen_text", source="/workspace/shot.mp4"), ctx)
        assert _kv(result)["frames_used"] == str(expected), duration
    # an explicit frame count is honoured
    sb = FrameCountingSandbox(duration=15.0)
    ctx, _ = await _ctx(sb)
    result = await execute(VideoAnalyzeArgs(action="screen_text", source="/workspace/shot.mp4", frames=8), ctx)
    assert _kv(result)["frames_used"] == "8"


async def test_screen_text_retake_at_the_same_path_is_checked_afresh(text_env):
    """shot4.mp4 :v2 overwrites :v1; the cached verdict for :v1 must not answer for it."""
    oss, calls, answers = text_env
    sb = FrameCountingSandbox(md5="1" * 32)
    ctx, _ = await _ctx(sb)
    first = await execute(VideoAnalyzeArgs(action="screen_text", source="/workspace/shot4.mp4"), ctx)
    assert _kv(first)["has_text"] == "true"
    n = len(sb.commands)
    same = await execute(VideoAnalyzeArgs(action="screen_text", source="/workspace/shot4.mp4"), ctx)
    assert same.metadata["cached"] is True and _kv(same)["job_id"] == _kv(first)["job_id"]
    assert len(sb.commands) == n + 1  # only the md5sum ran
    sb.md5 = "2" * 32
    answers["text"] = CLEAN_JSON
    retake = await execute(VideoAnalyzeArgs(action="screen_text", source="/workspace/shot4.mp4"), ctx)
    assert retake.metadata.get("cached") is None and _kv(retake)["job_id"] != _kv(first)["job_id"]
    assert _kv(retake)["has_text"] == "false" and retake.title.endswith("无文字")


async def test_screen_text_too_few_frames_is_a_failure_not_a_pass(text_env):
    oss, calls, _ = text_env
    sb = FrameCountingSandbox(duration=12.0)
    original = sb.execute

    async def starve(command, timeout=120, workdir="/workspace"):
        res = await original(command, timeout, workdir)
        if "ffmpeg -y" in command:
            return SimpleNamespace(exit_code=0, stdout="frame_01.jpg\nframe_02.jpg", stderr="")
        return res
    sb.execute = starve
    ctx, _ = await _ctx(sb)
    result = await execute(VideoAnalyzeArgs(action="screen_text", source="/workspace/shot.mp4"), ctx)
    assert result.metadata["status"] == "failed" and "NOT checked" in result.output
    assert "prompt_text" not in calls
