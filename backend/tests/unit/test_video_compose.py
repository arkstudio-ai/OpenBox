"""video_compose: own the assets, compile safely, submit once, settle durably."""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

import tool.video_compose as vc
from tool.tool import ToolContext
from tool.video_compose import VideoComposeArgs, execute_compose
from video.ims_client import ImsJobState

BUCKET = "bossip-media-sh"
HOST = f"{BUCKET}.oss-cn-shanghai.aliyuncs.com"


class FakeOss:
    bucket = BUCKET
    host = HOST

    def __init__(self):
        self.heads: dict[str, dict] = {}

    async def head(self, key):
        return self.heads.get(key)


class FakeIms:
    def __init__(self):
        self.submits: list[dict] = []
        self.states: dict[str, ImsJobState] = {}

    async def submit(self, **kw):
        self.submits.append(kw)
        job_id = f"ims-{len(self.submits)}"
        self.states[job_id] = ImsJobState(job_id, "in_progress", "Processing", None, None, None, None)
        return job_id

    async def get(self, job_id):
        return self.states[job_id]

    def finish(self, job_id, *, ok=True):
        self.states[job_id] = (
            ImsJobState(job_id, "completed", "Success", f"https://{HOST}/x.mp4", 9.5, "", "")
            if ok else ImsJobState(job_id, "failed", "Failed", None, None, "InvalidMaterial", "media not found")
        )


@pytest.fixture
def env(monkeypatch):
    oss, ims = FakeOss(), FakeIms()
    monkeypatch.setattr("core.oss.get_oss", lambda: oss)
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", ims.submit)
    monkeypatch.setattr(vc.ims_client, "get_media_producing_job", ims.get)
    # No chat attachment or sandbox delivery in unit tests.
    monkeypatch.setattr("tool.video_production._attach_completed", _noop_false)
    monkeypatch.setattr("tool.video_production._try_materialize", _noop_none)
    monkeypatch.setattr("video.compose_recovery.wake_for", _noop_false)
    return oss, ims


async def _noop_false(*_a, **_k):
    return False


async def _noop_none(*_a, **_k):
    return None


async def _user_with_asset(*, mime="video/mp4", status="ready", paid=True):
    # The unit DB is sqlite without FK enforcement (see test_video_job_recovery),
    # so users/workspaces need no rows of their own.
    from db.base import get_db_session
    from db.models.billing import PaymentOrder
    from db.models.file_asset import FileAsset

    uid = "u_" + uuid.uuid4().hex[:8]
    wid = "w_" + uuid.uuid4().hex[:8]
    aid = "asset_" + uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        if paid:
            db.add(PaymentOrder(id=uuid.uuid4().hex, user_id=uid, workspace_id=wid, request_key=uuid.uuid4().hex,
                                provider="fixture", amount_fen=49_900, credits=52_500, status="paid", created_at=now))
        db.add(FileAsset(id=aid, user_id=uid, workspace_id=wid, session_id=None, project_id=None, name="shot1.mp4",
                         oss_key=f"assets/{uid}/{aid}/shot1.mp4", mime=mime, size=10, status=status, source="agent",
                         transient=False, created_at=now))
    return ToolContext(user_id=uid, workspace_id=wid, session_id="s1", message_id="m1"), aid


async def test_compose_keeps_original_inputs_and_output_on_the_provider_side(env, monkeypatch):
    from assets.watermark import delivery_link
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    _, ims = env
    ctx, asset_id = await _user_with_asset(paid=False)
    async with get_db_session() as db:
        source = await db.get(FileAsset, asset_id)
        source.watermark = delivery_link(ctx.workspace_id, asset_id, source.oss_key)
    sent = await execute_compose(VideoComposeArgs(action="submit", timeline=_timeline(asset_id),
                                                  idempotency_key="watermarked-clip"), ctx)
    job_id = sent.metadata["job_id"]
    upstream = ims.submits[0]
    assert source.watermark["original_key"] in upstream["timeline"]
    assert "delivery-originals/" in upstream["output_media_config"]
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        row = await db.get(FileAsset, job.output_asset_id)
        assert row.watermark["original_key"] in upstream["output_media_config"]
        assert "delivery-originals/" not in json.dumps(job.request_data)

    calls = []

    async def watermark(_oss, link, _limit, *, processing_seconds, begin):
        assert processing_seconds >= 360 and await begin()
        calls.append(link)
        return 12_345

    monkeypatch.setattr("assets.watermark.publish_video", watermark)
    ims.finish(job.provider_task_id)
    finished = await execute_compose(VideoComposeArgs(action="wait", job_id=job_id), ctx)
    assert calls == [row.watermark]
    assert _kv(finished)["status"] == "completed"
    async with get_db_session() as db:
        updated = await db.get(FileAsset, row.id)
        job = await db.get(VideoJob, job_id)
        assert (updated.status, updated.oss_key, updated.size) == ("ready", row.oss_key, 12_345)
        assert job.result_data["media_url"] is None


def _timeline(asset_ref, second_ref=None):
    shots = [{"asset": asset_ref, "duration_sec": 5, "transition_out": {"type": "fade", "seconds": 0.5}}]
    shots.append({"asset": second_ref or asset_ref, "duration_sec": 5})
    return {
        "shots": shots,
        "captions": [{"from_sec": 0.2, "to_sec": 2.4, "text": "第一句"}],
        "texts": [{"text": "钩子", "from_sec": 0, "to_sec": 3, "y": 0.125,
                   "style": {"size": 56, "color": "#FFD700"},
                   "motion": {"in_effect": "slide_down_in", "in_sec": 0.5, "out_effect": "fade_out", "out_sec": 0.6}}],
    }


def _kv(result):
    return dict(line.split("=", 1) for line in result.output.splitlines() if "=" in line)


async def _spoken_take(ctx, aid, line):
    """The asset was generated by video_generate with this spoken_line."""
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(VideoJob(id="vj_" + uuid.uuid4().hex[:8], user_id=ctx.user_id, session_id=ctx.session_id, kind="segment",
                        idempotency_key="k_" + uuid.uuid4().hex[:8], status="completed", model="m",
                        prompt=f"主播对镜头说话\n口播台词：{line}", request_data={"spoken_line": line, "generate_audio": True},
                        output_asset_id=aid, created_at=now, updated_at=now))


# ── args ─────────────────────────────────────────────────────────────────────

def test_submit_requires_key_and_timeline_and_job_actions_require_job_id():
    with pytest.raises(ValidationError, match="idempotency_key"):
        VideoComposeArgs(action="submit", timeline={"shots": []})
    with pytest.raises(ValidationError, match="requires timeline"):
        VideoComposeArgs(action="validate")
    with pytest.raises(ValidationError, match="requires job_id"):
        VideoComposeArgs(action="wait")
    VideoComposeArgs(action="schema")


# ── schema / validate ────────────────────────────────────────────────────────

async def test_schema_action_returns_json_schema_and_verified_names(env):
    result = await execute_compose(VideoComposeArgs(action="schema"), ToolContext(user_id="u"))
    assert "shots" in result.metadata["schema"]["properties"]
    assert "fade" in result.output and "slide_down_in" in result.output


async def test_validate_resolves_owned_asset_and_reports_duration(env):
    ctx, aid = await _user_with_asset()
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=_timeline(aid)), ctx)
    assert result.metadata["valid"] is True
    assert _kv(result)["duration_sec"] == "9.5"


async def test_guided_duration_rejects_timeline_before_submission(env):
    ctx, aid = await _user_with_asset()
    ctx.production_target_duration = 15
    timeline = _timeline(aid)
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=timeline), ctx)
    assert result.metadata["valid"] is False and "15 seconds" in result.output
    result = await execute_compose(VideoComposeArgs(action="submit", timeline=timeline, idempotency_key="guided-length"), ctx)
    assert result.title == "Composition refused" and not env[1].submits
    ctx.production_target_duration = 9.5
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=timeline), ctx)
    assert result.metadata["valid"] is True


async def test_template_export_enforces_canvas_cuts_and_original_performance(env):
    ctx, aid = await _user_with_asset()
    ctx.production_target_duration = 25
    ctx.production_video_spec = {"mode": "replace", "duration_sec": 25, "aspect_ratio": "4:3",
                                 "shot_spans": [[0, 11], [11, 22], [22, 25]], "replacement_shots": [2],
                                 "original_key": f"assets/{ctx.user_id}/{aid}/shot1.mp4"}
    base = {"canvas": {"width": 1280, "height": 960}, "shots": [
        {"asset": aid, "in_sec": 0, "duration_sec": 11},
        {"asset": aid, "in_sec": 11, "duration_sec": 11},
        {"asset": aid, "in_sec": 22, "duration_sec": 3},
    ]}
    for bad in ({**base, "canvas": {"width": 720, "height": 1280}},
                {**base, "shots": [{"asset": aid, "duration_sec": 25}]},
                {**base, "shots": [*base["shots"][:2], {**base["shots"][2], "in_sec": 0}]}):
        result = await execute_compose(VideoComposeArgs(action="submit", timeline=bad, idempotency_key="reject"), ctx)
        assert result.title == "Composition refused" and not env[1].submits
    valid = await execute_compose(VideoComposeArgs(action="validate", timeline=base), ctx)
    assert valid.metadata["valid"] and valid.metadata["duration_sec"] == 25


def test_template_export_accepts_continuous_retimes_inside_a_shot():
    from tool.tool import ToolContext
    from tool.video_compose import ComposeRefusal, _require_target_duration
    from video.timeline import Timeline

    spec = {"mode": "remake", "duration_sec": 4, "shot_spans": [[0, 2], [2, 4]]}
    ctx = ToolContext(production_video_spec=spec, production_target_duration=4)
    shots = [{"asset": "actor", "in_sec": 1, "duration_sec": 1},
             {"asset": "actor", "in_sec": 2, "duration_sec": 2, "speed": 2},
             {"asset": "ending", "duration_sec": 2}]
    _require_target_duration(Timeline.model_validate({"shots": shots}), ctx)
    for change in ({"in_sec": 2.3}, {"asset": "different"}, {"fit": "contain"}):
        changed = [shots[0], {**shots[1], **change}, shots[2]]
        with pytest.raises(ComposeRefusal):
            _require_target_duration(Timeline.model_validate({"shots": changed}), ctx)


async def test_validate_rejects_bad_timeline_with_field_path(env):
    ctx, aid = await _user_with_asset()
    bad = _timeline(aid)
    bad["texts"][0]["motion"]["in_effect"] = "explode_in"
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=bad), ctx)
    assert result.metadata["valid"] is False
    assert "explode_in" in result.output
    result = await execute_compose(VideoComposeArgs(action="validate", timeline={"shots": [{"asset": aid, "AdaptMode": "Cover"}]}), ctx)
    assert "not valid" in result.output and "AdaptMode" in result.output


# ── ownership ────────────────────────────────────────────────────────────────

async def test_foreign_asset_id_and_foreign_oss_keys_are_refused(env):
    ctx, _aid = await _user_with_asset()
    _other_ctx, other_aid = await _user_with_asset()
    for ref in (other_aid,
                f"https://{HOST}/assets/{_other_ctx.user_id}/{other_aid}/shot1.mp4",
                f"oss://{BUCKET}/assets/{_other_ctx.user_id}/x.mp4",
                f"https://other-bucket.oss-cn-shanghai.aliyuncs.com/assets/{ctx.user_id}/x.mp4",
                "https://imgur.com/x.mp4"):
        result = await execute_compose(VideoComposeArgs(action="validate", timeline=_timeline(ref)), ctx)
        assert result.metadata["valid"] is False, ref


async def test_own_oss_url_and_own_asset_id_both_resolve_to_https(env):
    oss, ims = env
    ctx, aid = await _user_with_asset()
    own_url = f"oss://{BUCKET}/assets/{ctx.user_id}/{aid}/shot1.mp4"
    result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid, own_url)), ctx)
    assert result.metadata["status"] == "in_progress"
    sent = json.loads(ims.submits[0]["timeline"])
    urls = [c["MediaURL"] for c in sent["VideoTracks"][0]["VideoTrackClips"]]
    assert urls == [f"https://{HOST}/assets/{ctx.user_id}/{aid}/shot1.mp4"] * 2


async def test_compose_only_accepts_registered_ready_public_oss_keys(env):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset, MOTION_VOICE_REFERENCE_ID_PREFIX

    _oss, ims = env
    ctx, asset_id = await _user_with_asset()
    public_key = f"assets/{ctx.user_id}/voice/录音 A.wav"
    private_key = f"assets/{ctx.user_id}/private/motion-voice.wav"
    references = {"public": public_key, MOTION_VOICE_REFERENCE_ID_PREFIX + "private": private_key,
                  "pending": f"assets/{ctx.user_id}/other/pending.wav",
                  "foreign-workspace": f"assets/{ctx.user_id}/other/other-workspace.wav"}
    async with get_db_session() as db:
        for ref, key in references.items():
            db.add(FileAsset(id=f"{ref}-{uuid.uuid4().hex[:8]}", user_id=ctx.user_id, oss_key=key,
                             workspace_id="w_other" if ref == "foreign-workspace" else ctx.workspace_id,
                             name="voice.wav", mime="audio/wav", size=500,
                             status="pending" if ref == "pending" else "ready", source="agent",
                             created_at=datetime.now(timezone.utc)))

    async def submit(ref, request_id):
        timeline = _timeline(asset_id)
        timeline["audio"] = [{"asset": ref, "from_sec": 0, "to_sec": 3, "volume": 1}]
        return await execute_compose(VideoComposeArgs(action="submit", timeline=timeline, idempotency_key=request_id), ctx)

    for index, ref in enumerate([
        private_key, f"oss://{BUCKET}/{private_key}", f"https://{HOST}/{private_key.replace('private', '%70rivate')}",
        f"https://{HOST}/{references['pending']}", f"https://{HOST}/{references['foreign-workspace']}",
        f"https://{HOST}/assets/{ctx.user_id}/unregistered.wav",
    ]):
        result = await submit(ref, f"unsafe-reference-{index}")
        assert result.metadata.get("job_id") is None, result.output
        assert not ims.submits

    public_url = f"https://{HOST}/{public_key.replace('录音 A', '%E5%BD%95%E9%9F%B3%20A')}"
    result = await submit(public_url, "registered-public-audio")
    assert result.metadata["status"] == "in_progress", result.output
    assert public_url in ims.submits[-1]["timeline"]


async def test_non_ready_or_non_media_assets_are_refused(env):
    ctx, aid = await _user_with_asset(status="pending")
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=_timeline(aid)), ctx)
    assert "not a ready asset" in result.output
    ctx, aid = await _user_with_asset(mime="audio/mpeg")
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=_timeline(aid)), ctx)
    assert "must be video or image" in result.output


# ── submit ───────────────────────────────────────────────────────────────────

async def test_submit_reserves_job_and_asset_then_sends_compiled_request(env):
    oss, ims = env
    ctx, aid = await _user_with_asset()
    result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid), filename="成片 v1.mp4"), ctx)
    kv = _kv(result)
    assert kv["status"] == "in_progress" and kv["provider_task_id"] == "ims-1"
    sent = ims.submits[0]
    output = json.loads(sent["output_media_config"])
    assert output["MediaURL"].startswith(f"https://{HOST}/assets/{ctx.user_id}/") and output["MediaURL"].endswith("/成片_v1.mp4")
    assert (output["Width"], output["Height"]) == (720, 1280)
    clip = json.loads(sent["timeline"])["VideoTracks"][0]["VideoTrackClips"][0]
    assert (clip["X"], clip["Y"], clip["Width"], clip["Height"], clip["AdaptMode"]) == (0, 0, 720, 1280, "Cover")
    assert sent["client_token"].startswith("obx-") and len(sent["client_token"]) <= 64
    assert json.loads(sent["user_data"])["openbox_job"] == kv["job_id"]

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    async with get_db_session() as db:
        job = await db.get(VideoJob, kv["job_id"])
    assert job.kind == "compose" and job.model == "ims" and job.output_asset_id
    assert job.request_data["ims_timeline"]["VideoTracks"] and job.request_data["duration_sec"] == 9.5


async def test_partial_recut_keeps_the_master_audio_without_adding_a_second_score(env):
    from db.base import get_db_session
    from db.models.session import Session
    from db.models.video_job import VideoJob
    from light.production_music import for_composition
    from video.timeline import Timeline

    ctx, source = await _user_with_asset()
    ctx.session_id = uuid.uuid4().hex
    scope = f"light:{ctx.session_id}:2"
    final = scope + ":final"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                       project_id="project", light_entry="video", created_at=now, updated_at=now,
                       light_production={"run": {"action": "render", "job_prefix": scope,
                                                 "music_style": "off", "music_template": ""}}))
    result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key=final,
                                                   timeline=_timeline(source)), ctx)
    async with get_db_session() as db:
        job = await db.get(VideoJob, result.metadata["job_id"])
        job.status = "completed"
        master_id = job.output_asset_id
        session = await db.get(Session, ctx.session_id)
        run = session.light_production["run"]
        session.light_production = {"run": {**run, "music_style": "auto"}}
    patch = Timeline.model_validate(_timeline(master_id))
    assert await for_composition(ctx, final + ":edit", preserve_mixed_audio=patch) is None
    for shot in patch.shots:
        shot.volume = 0
    assert await for_composition(ctx, final + ":edit", preserve_mixed_audio=patch) == ("auto", "")


async def test_same_idempotency_key_submits_once_and_conflicting_content_is_refused(env):
    oss, ims = env
    ctx, aid = await _user_with_asset()
    first = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)
    again = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)
    assert again.metadata["job_id"] == first.metadata["job_id"]
    assert len(ims.submits) == 1
    changed = _timeline(aid)
    changed["captions"][0]["text"] = "改了"
    conflict = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=changed), ctx)
    assert "conflict" in conflict.output and len(ims.submits) == 1


@pytest.mark.parametrize("style", ["calm", "off"])
async def test_guided_video_uses_saved_music_and_preserves_native_audio(env, monkeypatch, style):
    from db.base import get_db_session
    from db.models.session import Session
    from db.models.video_job import VideoJob
    from video import bgm_library, netease_music
    from video.music_catalog import MusicTrack

    _, ims = env
    ctx, aid = await _user_with_asset()
    ctx.session_id = uuid.uuid4().hex
    prefix = f"light:{ctx.session_id}:3"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                       project_id="project", light_entry="video", created_at=now, updated_at=now,
                       light_production={"run": {"action": "render", "job_prefix": prefix,
                                                 "music_style": style, "music_template": ""}}))
    original = bgm_library.snapshot()[0]
    async def library_track(_):
        return original

    monkeypatch.setattr(bgm_library, "track", library_track)
    monkeypatch.setattr(netease_music, "api_base", lambda: "http://local")
    calls = []

    async def search(query, duration, excluded, session):
        calls.append(query)
        assert duration == 9.5 and session == ctx
        return [{"track_id": "netease:1"}]

    async def prepare(track_id, duration, session):
        assert track_id == "netease:1"
        return MusicTrack(id=track_id, title="Quiet", artist="Test", moods=[], sec=30, bpm=120,
                          beats=[0.16, 4.66, 5.16], oss_key=f"music/catalog/1/{'f' * 64}.mp3",
                          source_url="", license_url="", attribution="Quiet — Test")

    monkeypatch.setattr(netease_music, "search", search)
    monkeypatch.setattr(netease_music, "prepare", prepare)
    timeline = _timeline(aid)
    timeline["audio"] = [{"library_id": original.id, "to_sec": 9.5}]
    args = VideoComposeArgs(action="submit", timeline=timeline, idempotency_key=f"{prefix}:final")
    result = await execute_compose(args, ctx)
    assert result.metadata.get("job_id"), result.output
    async with get_db_session() as db:
        job = await db.get(VideoJob, result.metadata["job_id"])
    data = job.request_data
    assert data["timeline"]["shots"][0]["volume"] == 1
    assert data["timeline"]["captions"][0]["text"] == "第一句"
    if style == "off":
        assert not calls and not data["timeline"]["audio"]
    else:
        assert len(calls) == 1 and "舒缓" in calls[0]
        assert data["music_source"] == "netease"
        assert data["soundtrack"]["in_sec"] == 0.16
        bed, = data["timeline"]["audio"]
        assert bed["volume"] == 0.12 and bed["duck_volume"] < bed["volume"]
        assert f"/music/catalog/1/" in bed["asset"]
        regenerated = await execute_compose(
            args.model_copy(update={"idempotency_key": "shot-edit:compose", "timeline": data["timeline"]}),
            ctx, inherited_music=(vc._parse_timeline(data["timeline"]).audio[-1], data["soundtrack"]),
        )
        assert regenerated.metadata.get("job_id"), regenerated.output
        assert json.loads(ims.submits[0]["timeline"])["AudioTracks"] == json.loads(ims.submits[1]["timeline"])["AudioTracks"]
        assert len(calls) == 1


async def test_ims_submit_failure_fails_job_and_asset(env, monkeypatch):
    oss, ims = env
    ctx, aid = await _user_with_asset()
    from video.ims_client import ImsNotActivated

    async def boom(**_kw):
        raise ImsNotActivated("Forbidden", "IMS is not activated")
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", boom)
    result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)
    assert "not activated" in result.output
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    async with get_db_session() as db:
        job = await db.get(VideoJob, result.metadata["job_id"])
        asset = await db.get(FileAsset, job.output_asset_id)
    assert job.status == "failed" and asset.status == "failed"


async def test_daily_limit_is_back_pressure(env, monkeypatch):
    from core.config import get_config
    monkeypatch.setattr(get_config().video_compose, "daily_job_limit", 1)
    ctx, aid = await _user_with_asset()
    await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)
    result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-2", timeline=_timeline(aid)), ctx)
    assert "daily composition limit" in result.output


# ── status / wait / cancel ───────────────────────────────────────────────────

async def test_wait_completes_marks_asset_ready_with_size(env):
    oss, ims = env
    ctx, aid = await _user_with_asset()
    submitted = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)
    job_id = submitted.metadata["job_id"]
    running = await execute_compose(VideoComposeArgs(action="status", job_id=job_id), ctx)
    assert running.metadata["still_running"] is True and _kv(running)["status"] == "in_progress"

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        from db.models.file_asset import FileAsset
        asset = await db.get(FileAsset, job.output_asset_id)
    oss.heads[asset.oss_key] = {"size": 1234567}
    ims.finish("ims-1")
    done = await execute_compose(VideoComposeArgs(action="wait", job_id=job_id, wait_seconds=1), ctx)
    kv = _kv(done)
    assert kv["status"] == "completed" and kv["asset_id"] == asset.id and kv["bytes"] == "1234567"
    assert "download_url" not in kv and "delivery_instruction" in kv and kv["duration_sec"] == "9.5"
    # A completed OSS asset need not exist in the sandbox. A guessed absolute
    # path made callers pass a nonexistent file to share_file.
    assert "path" not in kv and "workspace_path" not in kv
    assert done.metadata["still_running"] is False


async def test_ims_failure_surfaces_code_and_fails_asset(env):
    oss, ims = env
    ctx, aid = await _user_with_asset()
    job_id = (await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)).metadata["job_id"]
    ims.finish("ims-1", ok=False)
    result = await execute_compose(VideoComposeArgs(action="status", job_id=job_id), ctx)
    kv = _kv(result)
    assert kv["status"] == "failed" and "InvalidMaterial" in kv["error"]


async def test_polling_pauses_after_the_inline_budget(env):
    ctx, aid = await _user_with_asset()
    job_id = (await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)).metadata["job_id"]
    result = await execute_compose(VideoComposeArgs(action="wait", job_id=job_id, wait_seconds=0, wait_iteration=13), ctx)
    assert result.metadata["polling_paused"] is True and result.metadata["do_not_resubmit"] is True
    assert "polling_paused=true" in result.output


async def test_cancel_closes_job_locally_and_hides_asset(env):
    ctx, aid = await _user_with_asset()
    job_id = (await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)).metadata["job_id"]
    result = await execute_compose(VideoComposeArgs(action="cancel", job_id=job_id), ctx)
    assert _kv(result)["status"] == "cancelled" and "IMS cannot cancel" in result.output


async def test_jobs_are_scoped_to_their_owner(env):
    ctx, aid = await _user_with_asset()
    job_id = (await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)).metadata["job_id"]
    other, _ = await _user_with_asset()
    result = await execute_compose(VideoComposeArgs(action="status", job_id=job_id), other)
    assert "not found" in result.title.lower()


# ── recovery ─────────────────────────────────────────────────────────────────

async def test_recovery_sweep_settles_stale_in_flight_compositions(env):
    from datetime import timedelta

    oss, ims = env
    ctx, aid = await _user_with_asset()
    job_id = (await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)).metadata["job_id"]
    from sqlalchemy import update

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    async with get_db_session() as db:
        await db.execute(update(VideoJob).where(VideoJob.id == job_id).values(
            updated_at=datetime.now(timezone.utc) - timedelta(minutes=10)))
    ims.finish("ims-1")
    from video import compose_recovery
    assert await compose_recovery.sweep() == 1
    await asyncio.wait_for(compose_recovery._watching[job_id], 5)
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
    assert job.status == "completed"


async def test_recovery_asks_a_stuck_render_once_per_sweep_and_caps_its_workers(env, monkeypatch):
    from datetime import timedelta

    from sqlalchemy import update

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video import compose_recovery

    _, ims = env
    ctx, aid = await _user_with_asset()
    job_ids = [(await execute_compose(VideoComposeArgs(action="submit", idempotency_key=f"stuck-{n}",
                                                      timeline=_timeline(aid)), ctx)).metadata["job_id"] for n in range(3)]
    for task in list(compose_recovery._watching.values()):
        task.cancel()
    await asyncio.sleep(0)

    async def age():
        async with get_db_session() as db:
            await db.execute(update(VideoJob).where(VideoJob.id.in_(job_ids)).values(
                updated_at=datetime.now(timezone.utc) - timedelta(minutes=10)))

    asked = []
    status = ims.get

    async def counting(provider_job_id):
        asked.append(provider_job_id)
        return await status(provider_job_id)

    monkeypatch.setattr(vc.ims_client, "get_media_producing_job", counting)
    monkeypatch.setattr(compose_recovery, "WATCH_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(compose_recovery, "MAX_RECOVERY_WATCHERS", 2)
    await age()
    assert await compose_recovery.sweep() == 2
    workers = [compose_recovery._watching[job_id] for job_id in job_ids if job_id in compose_recovery._watching]
    await asyncio.wait_for(asyncio.gather(*workers), 5)
    # The renders are still running: each worker asked once and left.
    assert len(asked) == 2 and not compose_recovery._watching and not compose_recovery._recovering
    async with get_db_session() as db:
        assert {(await db.get(VideoJob, job_id)).status for job_id in job_ids} == {"in_progress"}

    blocked = asyncio.Event()

    async def held(provider_job_id):
        await blocked.wait()
        return await status(provider_job_id)

    monkeypatch.setattr(vc.ims_client, "get_media_producing_job", held)
    await age()
    assert await compose_recovery.sweep() == 2
    assert await compose_recovery.sweep() == 0
    blocked.set()
    await asyncio.wait_for(asyncio.gather(*compose_recovery._watching.values()), 5)
    # Later tests share this database and count what their own sweep finds.
    async with get_db_session() as db:
        await db.execute(update(VideoJob).where(VideoJob.id.in_(job_ids)).values(status="cancelled"))


async def test_missing_watermark_font_stays_retryable(env, monkeypatch, tmp_path):
    from assets import watermark

    _, _, job, _, _, _ = await _rendered_trial_compose(env, monkeypatch)
    monkeypatch.setattr(watermark, "_WATERMARK_FONT", tmp_path / "absent.ttf")
    delayed = await vc.poll_compose_job(job)
    assert delayed.status == "in_progress" and delayed.result_data["watermark_attempts"] == 1
    assert delayed.result_data["watermark_retry_at"] and "failure_code" not in delayed.result_data


# ── wiring ───────────────────────────────────────────────────────────────────

def test_tool_is_registered_exposed_and_build_only():
    from agent.agent import AGENTS, BUILD_ONLY_WORKFLOW_TOOLS
    from agent.doom_loop import is_repeatable_poll
    from agent.tool_exposure import INTENT_PACKS

    assert "video_compose" in BUILD_ONLY_WORKFLOW_TOOLS
    assert "video_compose" in AGENTS["build"].tools
    assert "video_compose" in INTENT_PACKS["video"]
    assert is_repeatable_poll("video_compose", {"action": "wait", "job_id": "x"})
    assert not is_repeatable_poll("video_compose", {"action": "submit"})


async def test_missing_oss_configuration_is_named_not_swallowed(monkeypatch):
    from core.oss import OssNotConfigured

    def boom():
        raise OssNotConfigured("OSS_BUCKET is not set")
    monkeypatch.setattr("core.oss.get_oss", boom)
    ctx = ToolContext(user_id="u", workspace_id="w")
    result = await execute_compose(VideoComposeArgs(action="validate", timeline={"shots": [{"asset": "a"}]}), ctx)
    assert "OSS_BUCKET" in result.output and "OSS_REGION" in result.output
    result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline={"shots": [{"asset": "a"}]}), ctx)
    assert "OSS_BUCKET" in result.output


async def test_validate_omits_quote_but_completion_still_records_shadow_usage(env, monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "shadow")
    oss, ims = env
    ctx, aid = await _user_with_asset()
    quoted = await execute_compose(VideoComposeArgs(action="validate", timeline=_timeline(aid)), ctx)
    kv = _kv(quoted)
    assert kv["valid"] == "true"
    assert "estimated_credits" not in kv and "seconds_billed" not in kv
    job_id = (await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)).metadata["job_id"]
    ims.finish("ims-1")
    done = await execute_compose(VideoComposeArgs(action="wait", job_id=job_id, wait_seconds=1), ctx)
    assert _kv(done)["credits"] == "13.5"
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.billing import UsageEvent
    async with get_db_session() as db:
        event = (await db.execute(select(UsageEvent).where(UsageEvent.idempotency_key == f"compose:{job_id}"))).scalar_one()
    assert event.status == "shadow" and event.workspace_id == ctx.workspace_id and event.kind == "video_compose"
    assert event.credits == Decimal("13.5") and event.credits_per_cny == 300


async def _rendered_trial_compose(env, monkeypatch):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from tests.unit.test_delivery_watermark import Oss, account, context

    _, ims = env
    oss = Oss()
    oss.bucket, oss.host = BUCKET, HOST
    monkeypatch.setattr("core.oss.get_oss", lambda: oss)
    monkeypatch.setattr("api.assets._oss_or_503", lambda: oss)
    monkeypatch.setenv("BILLING_MODE", "shadow")
    user = await account()
    ctx = await context(user)
    source = f"asset_{uuid.uuid4().hex}"
    async with get_db_session() as db:
        db.add(FileAsset(id=source, user_id=ctx.user_id, workspace_id=ctx.workspace_id, session_id=ctx.session_id,
                         name="source.mp4", oss_key=f"assets/{source}.mp4", mime="video/mp4", size=9, status="ready",
                         source="agent", transient=False, created_at=datetime.now(timezone.utc)))
    submitted = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="mark-fail",
                                                       timeline=_timeline(source)), ctx)
    assert "job_id" in submitted.metadata, submitted.output
    async with get_db_session() as db:
        job = await db.get(VideoJob, submitted.metadata["job_id"])
        asset = await db.get(FileAsset, job.output_asset_id)
    await oss.upload(asset.watermark["original_key"], "video/mp4", b"rendered bytes")
    ims.finish(job.provider_task_id)
    return ctx, user, job, asset, ims, oss


async def test_waiting_for_an_encoder_does_not_count_as_an_attempt(env, monkeypatch):
    from assets import watermark
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    _, _, job, _, _, _ = await _rendered_trial_compose(env, monkeypatch)
    queued, released = asyncio.Event(), asyncio.Event()

    class OccupiedEncoders:
        async def __aenter__(self):
            queued.set()
            await released.wait()

        async def __aexit__(self, *_):
            pass

    async def encode(source, output):
        output.write_bytes(source.read_bytes() + b" with watermark")

    monkeypatch.setattr(watermark, "_video_encoders", OccupiedEncoders())
    monkeypatch.setattr(watermark, "_encode_video", encode)
    poll = asyncio.create_task(vc.poll_compose_job(job))
    try:
        await asyncio.wait_for(queued.wait(), 3)
        async with get_db_session() as db:
            waiting = await db.get(VideoJob, job.id)
            assert waiting.status == "in_progress"
            assert not (waiting.result_data or {}).get("watermark_attempts")
    finally:
        released.set()
        outcome = await asyncio.wait_for(poll, 5)
    assert outcome.status == "completed"


async def _fail_delivery_with_backoff(job, monkeypatch):
    from assets import watermark

    clock = [datetime.now(timezone.utc)]
    starts = []
    monkeypatch.setattr(vc, "_now", lambda: clock[0])

    async def unavailable(*_):
        starts.append(clock[0])
        raise RuntimeError("Fixture transcode failure")

    monkeypatch.setattr(watermark, "_encode_video", unavailable)
    for interval in (15, 30, 60, 120):
        job = await vc.poll_compose_job(job)
        assert job.status == "in_progress"
        count = len(starts)
        clock[0] += timedelta(seconds=interval - 1)
        job = await vc.poll_compose_job(job)
        assert len(starts) == count
        assert job.result_data["watermark_retry_at"] == (clock[0] + timedelta(seconds=1)).isoformat()
        clock[0] += timedelta(seconds=1)
    job = await vc.poll_compose_job(job)
    assert len(starts) == 5 and job.status == "failed"
    assert job.result_data["failure_code"] == "DELIVERY_WATERMARK_FAILED"
    assert (await vc.poll_compose_job(job)).status == "failed" and len(starts) == 5
    return job


async def test_delivery_watermark_failure_closes_compose_after_five_attempts(env, monkeypatch):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    _, _, job, asset, _, oss = await _rendered_trial_compose(env, monkeypatch)
    await _fail_delivery_with_backoff(job, monkeypatch)
    async with get_db_session() as db:
        assert (await db.get(FileAsset, asset.id)).status == "failed"
    assert asset.watermark["original_key"] in oss.objects


@pytest.mark.parametrize("paid", [True, False])
async def test_failed_watermark_can_recover_the_rendered_composition(env, monkeypatch, paid):
    from assets import watermark
    from db.base import get_db_session
    from db.models.billing import UsageEvent
    from db.models.file_asset import FileAsset
    from sqlalchemy import func, select
    from tests.unit.test_delivery_watermark import client_for, record_payment

    ctx, user, job, asset, ims, oss = await _rendered_trial_compose(env, monkeypatch)
    await _fail_delivery_with_backoff(job, monkeypatch)
    orig = asset.watermark["original_key"]
    charge = select(func.count()).select_from(UsageEvent).where(UsageEvent.idempotency_key == f"compose:{job.id}")
    async with get_db_session() as db:
        assert await db.scalar(charge) == 0
    if paid:
        async with client_for(user) as client:
            path = f"/api/assets/{asset.id}/remove-watermark"
            assert (await client.post(path)).status_code == 403
            await record_payment(user)
            listing = (await client.get("/api/assets")).json()["items"]
            pending = next(item for item in listing if item["id"] == asset.id)
            assert pending["canRemoveWatermark"] is True and pending["url"] == ""
            result = await client.post(path)
            assert result.status_code == 200, result.text
            assert "delivery-originals" not in result.json()["url"]
            assert (await client.post(path)).status_code == 200
        assert orig not in oss.objects
    else:
        async def encode(source, output):
            output.write_bytes(source.read_bytes() + b" with watermark")

        monkeypatch.setattr(watermark, "_encode_video", encode)
        monkeypatch.setattr(vc, "_now", lambda: datetime.now(timezone.utc))
        result = await execute_compose(VideoComposeArgs(action="retry_delivery", job_id=job.id), ctx)
        assert result.metadata["status"] == "in_progress", result.output
        from video import compose_recovery
        await asyncio.wait_for(compose_recovery._watching[job.id], 5)
        assert orig in oss.objects
    assert len(ims.submits) == 1
    async with get_db_session() as db:
        ready = await db.get(FileAsset, asset.id)
        assert ready.status == "ready" and (ready.watermark is None) is paid
        assert await db.scalar(charge) == 1
    assert oss.objects[ready.oss_key] == (b"rendered bytes" if paid else b"rendered bytes with watermark")


async def test_due_watermark_does_not_hold_the_cron_timer(env, monkeypatch):
    from assets import watermark
    from cron import timer
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from tests.unit.test_cron_timer import _insert_job
    from video import compose_recovery, job_recovery

    _, _, job, _, _, _ = await _rendered_trial_compose(env, monkeypatch)
    started, finish = asyncio.Event(), asyncio.Event()

    async def encode(source, output):
        started.set()
        await finish.wait()
        output.write_bytes(source.read_bytes())

    monkeypatch.setattr(watermark, "_encode_video", encode)
    monkeypatch.setattr(job_recovery, "_last_sweep_at_ms", 0)
    for name in ("video.job_recovery.sweep", "cron.reaper.sweep_if_due", "cron.warmup.check_warmup",
                 "cron.warmup.update_keepalive_users", "assistant.schedule_runs.dispatch_due_schedules",
                 "assistant.briefing.dispatch_due_briefings", "cron.internal_tasks.tick"):
        monkeypatch.setattr(name, _noop_none)
    monkeypatch.setattr(timer, "arm_timer", lambda _: None)
    monkeypatch.setattr(timer, "_arm_watchdog", lambda _: None)
    async with get_db_session() as db:
        row = await db.get(VideoJob, job.id)
        # The fresh updated_at would have excluded this job from the old sweep.
        row.result_data = {"watermark_retry_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}
    state = timer.TimerState()
    await asyncio.wait_for(timer.on_timer(state), compose_recovery.SWEEP_TIMEOUT_SECONDS + 0.5)
    await asyncio.wait_for(started.wait(), 3)
    worker = compose_recovery._watching[job.id]
    try:
        assert not state.running and not worker.done()
        ran = []
        due = await _insert_job()

        async def execute(row):
            ran.append(row["id"])
            return {"status": "ok"}

        state.execute_job = execute
        await asyncio.wait_for(timer.on_timer(state), compose_recovery.SWEEP_TIMEOUT_SECONDS + 0.5)
        assert due in ran and not state.running and not worker.done()
    finally:
        finish.set()
        await asyncio.wait_for(worker, 5)


async def test_expired_watermark_claim_counts_once_and_then_resumes(env, monkeypatch):
    from assets import watermark
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video import compose_recovery

    _, _, job, _, _, _ = await _rendered_trial_compose(env, monkeypatch)
    clock = [datetime.now(timezone.utc) - timedelta(seconds=20)]
    monkeypatch.setattr(vc, "_now", lambda: clock[0])
    async with get_db_session() as db:
        row = await db.get(VideoJob, job.id)
        row.result_data = {"watermark_rendered": True, "watermark_attempts": 1, "watermark_attempt": "dead-worker",
                           "watermark_lease_until": (clock[0] - timedelta(seconds=1)).isoformat(), "duration_sec": 9.5}
    attempts = []

    async def encode(source, output):
        attempts.append(source)
        output.write_bytes(source.read_bytes())

    monkeypatch.setattr(watermark, "_encode_video", encode)
    assert await compose_recovery.sweep() == 1
    first = compose_recovery._watching[job.id]
    async with asyncio.timeout(5):
        while True:
            async with get_db_session() as db:
                row = await db.get(VideoJob, job.id)
            if "watermark_retry_at" in row.result_data:
                break
            await asyncio.sleep(0.01)
    assert row.result_data["watermark_attempts"] == 1 and attempts == []
    assert row.result_data["watermark_retry_at"] == (clock[0] + timedelta(seconds=15)).isoformat()
    assert "watermark_lease_until" not in row.result_data
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    clock[0] += timedelta(seconds=15)
    assert await compose_recovery.sweep() == 1
    await asyncio.wait_for(compose_recovery._watching[job.id], 5)
    async with get_db_session() as db:
        assert (await db.get(VideoJob, job.id)).status == "completed"
    assert len(attempts) == 1


@pytest.mark.parametrize("media", ["large-original", "empty-original", "large-output"])
async def test_invalid_watermark_media_fails_once(env, monkeypatch, media):
    from assets import watermark
    from core.config import get_config

    _, _, job, asset, _, oss = await _rendered_trial_compose(env, monkeypatch)
    maximum = 32
    monkeypatch.setattr(get_config().video_generation, "max_provider_output_bytes", maximum)
    if media != "large-output":
        oss.objects[asset.watermark["original_key"]] = b"a" * (maximum + 1) if media == "large-original" else b""

    async def encode(source, output):
        assert media == "large-output"
        output.write_bytes(b"b" * (maximum + 1))

    monkeypatch.setattr(watermark, "_encode_video", encode)
    failed = await vc.poll_compose_job(job)
    assert failed.status == "failed" and failed.result_data["watermark_attempts"] == 1
    assert failed.result_data["failure_code"] == "DELIVERY_WATERMARK_INVALID_MEDIA"
    assert "watermark_retry_at" not in failed.result_data
    assert (await vc.poll_compose_job(failed)).result_data["watermark_attempts"] == 1


async def test_long_watermark_retry_queues_and_cancelled_encoding_refunds_attempt(env, monkeypatch):
    from assets import watermark
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from video import compose_recovery

    ctx, _, job, asset, _, _ = await _rendered_trial_compose(env, monkeypatch)
    await _fail_delivery_with_backoff(job, monkeypatch)
    monkeypatch.setattr(vc, "_now", lambda: datetime.now(timezone.utc))
    async with get_db_session() as db:
        saved = await db.get(VideoJob, job.id)
        saved.result_data = {**saved.result_data, "duration_sec": 250}
    started = asyncio.Event()
    publication = watermark.publish_video

    async def verify_timeout(oss, link, max_bytes, *, processing_seconds, begin):
        assert processing_seconds == 680
        return await publication(oss, link, max_bytes, processing_seconds=processing_seconds, begin=begin)

    async def blocked(*_):
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(watermark, "_encode_video", blocked)
    monkeypatch.setattr(watermark, "publish_video", verify_timeout)
    result = await asyncio.wait_for(execute_compose(VideoComposeArgs(action="retry_delivery", job_id=job.id), ctx), 2)
    assert result.metadata["status"] == "in_progress" and "notified" in result.output
    await asyncio.wait_for(started.wait(), 3)
    worker = compose_recovery._watching[job.id]
    async with get_db_session() as db:
        saved = await db.get(VideoJob, job.id)
        assert saved.result_data["watermark_attempts"] == 1 and saved.result_data["watermark_lease_until"]
        assert (await db.get(FileAsset, asset.id)).status == "failed"
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    async with get_db_session() as db:
        saved = await db.get(VideoJob, job.id)
    assert "watermark_lease_until" not in saved.result_data
    assert "watermark_attempt" not in saved.result_data and saved.result_data["watermark_attempts"] == 0

    async def encode(source, output):
        output.write_bytes(source.read_bytes())

    monkeypatch.setattr(watermark, "_encode_video", encode)
    assert await compose_recovery.sweep() == 1
    await asyncio.wait_for(compose_recovery._watching[job.id], 5)
    async with get_db_session() as db:
        saved = await db.get(VideoJob, job.id)
        assert saved.status == "completed" and saved.result_data["watermark_manual_retries"] == 1
        assert (await db.get(FileAsset, asset.id)).status == "ready"


async def test_exhausted_manual_retries_offer_support_or_paid_takeback(env, monkeypatch):
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video import compose_recovery

    ctx, _, job, _, _, _ = await _rendered_trial_compose(env, monkeypatch)
    failed = await _fail_delivery_with_backoff(job, monkeypatch)
    queued = []
    monkeypatch.setattr(compose_recovery, "watch", lambda job_id, **_: queued.append(job_id))
    action = VideoComposeArgs(action="retry_delivery", job_id=job.id)
    for count in range(1, vc._WATERMARK_MANUAL_RETRIES + 1):
        assert (await execute_compose(action, ctx)).metadata["status"] == "in_progress"
        async with get_db_session() as db:
            saved = await db.get(VideoJob, job.id)
            assert saved.result_data["watermark_manual_retries"] == count
            saved.status = "failed"
            saved.result_data = {**saved.result_data, "failure_code": failed.result_data["failure_code"]}
    status = await execute_compose(VideoComposeArgs(action="status", job_id=job.id), ctx)
    assert "retry_delivery" not in status.output and "Contact support" in status.output
    assert (await execute_compose(action, ctx)).title == "Delivery retry unavailable"
    assert queued == [job.id] * vc._WATERMARK_MANUAL_RETRIES


async def test_failed_paid_copy_keeps_asset_visible_and_retryable(env, monkeypatch):
    from tests.unit.test_delivery_watermark import client_for, record_payment

    _, user, job, asset, _, oss = await _rendered_trial_compose(env, monkeypatch)
    await _fail_delivery_with_backoff(job, monkeypatch)
    await record_payment(user)
    copy = oss.copy
    attempts = []

    async def fail_once(source, target):
        attempts.append(target)
        return await copy(source, target) if len(attempts) > 1 else None

    monkeypatch.setattr(oss, "copy", fail_once)
    async with client_for(user) as client:
        path = f"/api/assets/{asset.id}/remove-watermark"
        assert (await client.post(path)).status_code == 502
        items = (await client.get("/api/assets")).json()["items"]
        visible = next(item for item in items if item["id"] == asset.id)
        assert visible["status"] == "failed" and visible["url"] == "" and visible["canRemoveWatermark"]
        recovered = await client.post(path)
        assert recovered.status_code == 200 and recovered.json()["status"] == "ready"
        assert recovered.json()["url"] and "delivery-originals" not in recovered.json()["url"]
    assert len(attempts) == 2 and attempts[0] == attempts[1]


@pytest.mark.parametrize("status", ["in_progress", "failed"])
async def test_delayed_ims_status_preserves_a_newer_watermark_claim(env, monkeypatch, status):
    from assets import watermark
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    _, _, job, _, ims, _ = await _rendered_trial_compose(env, monkeypatch)
    fetching, fetch_done, encoding, encode_done = (asyncio.Event() for _ in range(4))
    stale_status = ImsJobState(job.provider_task_id, status, "Stale", None, None, "Fixture", "delayed status")

    async def delayed_status(provider_job_id):
        fetching.set()
        await fetch_done.wait()
        return stale_status

    async def encode(source, output):
        encoding.set()
        await encode_done.wait()
        output.write_bytes(source.read_bytes())

    monkeypatch.setattr(vc.ims_client, "get_media_producing_job", delayed_status)
    stale_poll = asyncio.create_task(vc.poll_compose_job(job))
    await asyncio.wait_for(fetching.wait(), 3)
    monkeypatch.setattr(vc.ims_client, "get_media_producing_job", ims.get)
    monkeypatch.setattr(watermark, "_encode_video", encode)
    owner = asyncio.create_task(vc.poll_compose_job(job))
    try:
        await asyncio.wait_for(encoding.wait(), 3)
        fetch_done.set()
        await asyncio.wait_for(stale_poll, 3)
        async with get_db_session() as db:
            current = await db.get(VideoJob, job.id)
        assert current.status == "in_progress" and current.result_data["watermark_attempts"] == 1
        assert current.result_data["watermark_attempt"] and current.result_data["watermark_lease_until"]
    finally:
        fetch_done.set()
        encode_done.set()
        result = await asyncio.wait_for(owner, 5)
    assert result.status == "completed"


async def test_cancelled_watermark_settlement_also_releases_the_claim(env, monkeypatch):
    from assets import watermark
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    _, _, job, _, _, _ = await _rendered_trial_compose(env, monkeypatch)
    finalizing = asyncio.Event()

    async def encode(source, output):
        output.write_bytes(source.read_bytes())

    async def finish(*args, **kwargs):
        finalizing.set()
        await asyncio.Future()

    monkeypatch.setattr(watermark, "_encode_video", encode)
    monkeypatch.setattr(vc, "_finish_watermark", finish)
    running = asyncio.create_task(vc.poll_compose_job(job))
    await asyncio.wait_for(finalizing.wait(), 3)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    async with get_db_session() as db:
        current = await db.get(VideoJob, job.id)
    assert current.result_data["watermark_attempts"] == 0
    assert "watermark_lease_until" not in current.result_data


async def test_paid_copy_can_win_after_a_retry_publishes_the_watermark(env, monkeypatch):
    from assets import watermark
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from tests.unit.test_delivery_watermark import record_payment

    ctx, user, job, asset, _, oss = await _rendered_trial_compose(env, monkeypatch)

    async def encode(source, output):
        output.write_bytes(source.read_bytes() + b" marked")

    monkeypatch.setattr(watermark, "_encode_video", encode)
    assert (await vc.poll_compose_job(job)).status == "completed"
    await record_payment(user)
    # The API selected the recovery path from the previous failed resource;
    # the worker then made it ready before the paid copy took its row locks.
    await vc.recover_paid_delivery(job.id, user_id=ctx.user_id, workspace_id=ctx.workspace_id, oss=oss)
    async with get_db_session() as db:
        ready = await db.get(FileAsset, asset.id)
    assert ready.status == "ready" and not watermark.is_watermarked(ready)
    assert oss.objects[ready.oss_key] == b"rendered bytes"


async def test_a_composition_that_settles_after_its_turn_wakes_the_conversation(monkeypatch):
    """F5: nobody shows a cut that finished after the turn stopped waiting, unless the sweep wakes the chat."""
    from types import SimpleNamespace
    from video import compose_recovery, job_recovery

    woken: list[tuple[str, str]] = []

    async def fake_resume(job, prompt=job_recovery.RESUME_PROMPT):
        woken.append((job.id, prompt))
        return True

    monkeypatch.setattr(job_recovery, "resume_conversation", fake_resume)

    def job(**kw):
        base = {"id": "video_c1", "status": "completed", "attached_message_id": None,
                "idempotency_key": "light_video_compose:x"}
        return SimpleNamespace(**{**base, **kw})

    assert await compose_recovery.wake_for(job()) is True
    assert woken[-1] == ("video_c1", job_recovery.COMPOSE_RESUME_PROMPT)
    assert await compose_recovery.wake_for(job(id="video_c2", status="failed")) is True
    assert woken[-1] == ("video_c2", job_recovery.COMPOSE_FAILED_PROMPT)
    assert await compose_recovery.wake_for(job(id="video_c3", attached_message_id="msg_1")) is False
    assert await compose_recovery.wake_for(job(id="video_c4", idempotency_key="first_video_text:video_x")) is False
    assert await compose_recovery.wake_for(job(id="video_c5", status="in_progress")) is False
    assert len(woken) == 2
    assert "{job_id}" not in job_recovery.COMPOSE_RESUME_PROMPT.format(job_id="video_c1")


# ── a presenter who speaks is never dubbed over ──────────────────────────────

@pytest.mark.parametrize("reference", ["id", "bare-key", "oss-uri", "https-encoded", "https-decoded"])
async def test_voiceover_over_a_spoken_take_is_refused_with_the_line_named(env, reference):
    from urllib.parse import quote

    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    ctx, aid = await _user_with_asset()
    await _spoken_take(ctx, aid, "今天教你三招")
    key = f"assets/{ctx.user_id}/{aid}/口播 03.mp4"
    async with get_db_session() as db:
        (await db.get(FileAsset, aid)).oss_key = key
    ref = {"id": aid, "bare-key": key, "oss-uri": f"oss://{BUCKET}/{quote(key)}",
           "https-encoded": f"https://{HOST}/{quote(key)}", "https-decoded": f"https://{HOST}/{key}"}[reference]
    timeline = _timeline(ref)
    timeline["audio"] = [{"voiceover": {"text": "另一套旁白"}, "from_sec": 0, "to_sec": 4}]
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=timeline), ctx)
    assert result.metadata["valid"] is False
    assert result.metadata["error"] is True
    assert result.metadata["failure_code"] == "composition_validation_failed"
    assert "今天教你三招" in result.output and "no_speech=true" in result.output
    assert not env[1].submits


async def test_voiceover_only_over_silent_shots_passes_beside_a_spoken_take(env):
    ctx, aid = await _user_with_asset()
    await _spoken_take(ctx, aid, "今天教你三招")
    ctx2_unused, silent = await _user_with_asset()
    # The silent shot belongs to the same owner.
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    async with get_db_session() as db:
        row = await db.get(FileAsset, silent)
        row.user_id, row.oss_key = ctx.user_id, f"assets/{ctx.user_id}/{silent}/b.mp4"
    timeline = _timeline(aid, silent)  # shot 1 spoken 0–5s (fade 0.5), shot 2 silent 5–10s
    timeline["audio"] = [{"voiceover": {"text": "旁白只在第二段"}, "from_sec": 5.2, "to_sec": 9.5}]
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=timeline), ctx)
    assert result.metadata.get("valid") is True, result.output
    # No voiceover at all: the spoken take composes as before.
    plain = await execute_compose(VideoComposeArgs(action="validate", timeline=_timeline(aid)), ctx)
    assert plain.metadata.get("valid") is True, plain.output
