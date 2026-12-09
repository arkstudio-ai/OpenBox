"""video_compose: own the assets, compile safely, submit once, settle durably."""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from pydantic import ValidationError

import video.tools.compose as vc
from tool.framework.tool import ToolContext
from video.tools.compose import VideoComposeArgs, execute_compose
from video.ims_client import ImsJobState

BUCKET = "bossip-media-sh"
HOST = f"{BUCKET}.oss-cn-shanghai.aliyuncs.com"


class FakeOss:
    bucket = BUCKET
    host = HOST

    def __init__(self):
        self.heads: dict[str, dict] = {}

    def _presign(self, method, key, expires_sec, *, subresource):
        return f"https://{HOST}/{key}"

    async def head(self, key):
        return self.heads.get(key)


class FakeIms:
    def __init__(self):
        self.submits: list[dict] = []
        self.states: dict[str, ImsJobState] = {}

    async def submit(self, **kw):
        self.submits.append(kw)
        job_id = f"ims-{kw['client_token']}"
        self.states[job_id] = ImsJobState(job_id, "in_progress", "Processing", None, None, None, None)
        return job_id

    @property
    def first_task_id(self):
        return next(iter(self.states))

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
    monkeypatch.setattr("video.jobs.attach_completed", _noop_false)
    monkeypatch.setattr("video.jobs.try_materialize", _noop_none)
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
    from dataclasses import replace
    from types import SimpleNamespace
    from light.workflow import ProductionTurn
    from models.message import TextPart

    session = SimpleNamespace(light_entry="video", light_production={"run": {
        "action": "render", "job_prefix": "clip", "target_duration": 15}})
    trigger = TextPart(text="Resume", origin="system_recovery", origin_ref={
        "entrypoint": "light_video_resume", "job_prefix": "clip"})
    ProductionTurn(session, SimpleNamespace(parts=[trigger])).bind_context(ctx)
    ctx = replace(ctx)  # The tool dispatcher copies the bound step context.
    timeline = _timeline(aid)
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=timeline), ctx)
    assert result.metadata["valid"] is False and "15 seconds" in result.output
    result = await execute_compose(VideoComposeArgs(action="submit", timeline=timeline, idempotency_key="clip:final"), ctx)
    assert result.title == "Composition refused" and not env[1].submits
    ProductionTurn(session, None).bind_context(ctx)  # A later free edit has its own duration.
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=timeline), ctx)
    assert result.metadata["valid"] is True


async def test_template_export_enforces_canvas_cuts_and_original_performance(env):
    ctx, aid = await _user_with_asset()
    ctx._plugin_state["video.target_duration"] = 25
    ctx._plugin_state["video.template_spec"] = {"mode": "replace", "duration_sec": 25, "aspect_ratio": "4:3",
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
    from tool.framework.tool import ToolContext
    from video.tools.compose import ComposeRefusal, _require_target_duration
    from video.timeline import Timeline

    spec = {"mode": "remake", "duration_sec": 4, "shot_spans": [[0, 2], [2, 4]]}
    ctx = ToolContext(_plugin_state={"video.template_spec": spec, "video.target_duration": 4})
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
    assert kv["status"] == "in_progress" and kv["provider_task_id"] == env[1].first_task_id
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

async def test_only_delivery_of_the_authorized_final_settles_guided_render(env, monkeypatch):
    from agent.extensions import set_plugin_state
    from types import SimpleNamespace
    from light.production_form import finished_guided_action

    oss, ims = env
    ctx, aid = await _user_with_asset()
    set_plugin_state(ctx, "video.guided_final_key", "confirmed-final")
    session = SimpleNamespace(light_entry="video", light_production={"agent_recipe": True})
    result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="confirmed-final",
                                                    timeline=_timeline(aid)), ctx)
    job_id = result.metadata["job_id"]
    assert "guided_action_finished" not in result.metadata
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        asset = await db.get(FileAsset, job.output_asset_id)
    oss.heads[asset.oss_key] = {"size": 12345}
    ims.finish(ims.first_task_id)
    wait = VideoComposeArgs(action="wait", job_id=job_id, wait_seconds=1)
    ready = await execute_compose(wait, ctx)
    assert ready.metadata["asset_id"] and "guided_action_finished" not in ready.metadata

    async def attached(*args):
        return True
    monkeypatch.setattr("video.jobs.attach_completed", attached)
    delivered = await execute_compose(wait, ctx)
    part = SimpleNamespace(canonical_tool_id="video_compose", status="completed", metadata=delivered.metadata)
    assert finished_guided_action("render", [part], session=session) is part
    set_plugin_state(ctx, "video.guided_final_key", "different-final")
    assert "guided_action_finished" not in (await execute_compose(wait, ctx)).metadata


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
    ims.finish(ims.first_task_id)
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
    ims.finish(ims.first_task_id, ok=False)
    result = await execute_compose(VideoComposeArgs(action="status", job_id=job_id), ctx)
    kv = _kv(result)
    assert kv["status"] == "failed" and "InvalidMaterial" in kv["error"]


async def test_polling_pauses_after_the_inline_budget(env):
    ctx, aid = await _user_with_asset()
    job_id = (await execute_compose(VideoComposeArgs(action="submit", idempotency_key="key-1", timeline=_timeline(aid)), ctx)).metadata["job_id"]
    result = await execute_compose(VideoComposeArgs(action="wait", job_id=job_id, wait_seconds=0, wait_iteration=13), ctx)
    assert result.metadata["polling_paused"] is True and result.metadata["do_not_resubmit"] is True
    assert "polling_paused=true" in result.output


@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancellation_during_ims_submit_preserves_receipt(env, monkeypatch, cancel_count):
    import asyncio
    started, acknowledge = asyncio.Event(), asyncio.Event()
    async def submit(**kwargs):
        started.set()
        await acknowledge.wait()
        return await env[1].submit(**kwargs)
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", submit)
    ctx, asset = await _user_with_asset()
    args = VideoComposeArgs(action="submit", timeline=_timeline(asset), idempotency_key="interrupt")
    turn = asyncio.create_task(execute_compose(args, ctx))
    try:
        await asyncio.wait_for(started.wait(), 5)
        for _ in range(cancel_count):
            turn.cancel()
            await asyncio.sleep(0)
    finally:
        acknowledge.set()
    with pytest.raises(asyncio.CancelledError):
        await turn
    result = await vc.video_compose_tool.interrupted_receipt(args.model_dump(), ctx, "part")
    job = await vc.video_jobs.owned_job(result.metadata["job_id"], ctx, "compose")
    assert job.provider_task_id == env[1].first_task_id and job.status == "in_progress"
    assert (await execute_compose(args, ctx)).metadata["job_id"] == job.id
    assert len(env[1].submits) == 1


async def test_cancellation_from_ims_is_not_swallowed_or_retried(env, monkeypatch):
    import asyncio
    calls = []
    async def cancel_inside(**kwargs):
        calls.append(kwargs["client_token"])
        raise asyncio.CancelledError
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", cancel_inside)
    ctx, asset = await _user_with_asset()
    args = VideoComposeArgs(action="submit", timeline=_timeline(asset), idempotency_key="upstream-interrupt")
    with pytest.raises(asyncio.CancelledError):
        await execute_compose(args, ctx)
    receipt = await vc.video_compose_tool.interrupted_receipt(args.model_dump(), ctx, "part")
    assert receipt.metadata["outcome_unknown"]
    assert (await execute_compose(args, ctx)).metadata["job_id"] == receipt.metadata["job_id"]
    assert len(calls) == 1


async def test_cancel_before_ims_dispatch_releases_the_unsent_edit(env, monkeypatch):
    import asyncio
    entered = asyncio.Event()
    async def before_dispatch(*args):
        entered.set()
        await asyncio.Event().wait()
    ctx, asset = await _user_with_asset()
    args = VideoComposeArgs(action="submit", timeline=_timeline(asset), idempotency_key="unsent")
    with monkeypatch.context() as patch:
        patch.setattr("trajectory.capture.register_owned_media_inputs", before_dispatch)
        turn = asyncio.create_task(execute_compose(args, ctx))
        await asyncio.wait_for(entered.wait(), 5)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
    assert not env[1].submits
    result = await execute_compose(args, ctx)
    assert result.metadata["status"] == "in_progress" and len(env[1].submits) == 1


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
    ims.finish(ims.first_task_id)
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
    preview = delayed.result_data["preview_transfer"]
    assert delayed.status == "in_progress" and preview["attempts"] == 1
    assert preview["next_retry_at"] and "claim" not in preview and "failure_code" not in delayed.result_data


# ── wiring ───────────────────────────────────────────────────────────────────

def test_tool_is_registered_exposed_and_build_only():
    from agent.agent import build_only_tools, get_agent
    from tool.framework.registry import register_builtin_tools
    register_builtin_tools()
    from agent.doom_loop import is_repeatable_poll
    from agent.tools.intent_packs import registered_intent_packs

    assert "video_compose" in build_only_tools()
    assert "video_compose" in get_agent("build").tools
    assert "video_compose" in registered_intent_packs().members("video")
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
    ims.finish(ims.first_task_id)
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
            assert not ((waiting.result_data or {}).get("preview_transfer") or {}).get("attempts")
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
        assert job.result_data["preview_transfer"]["next_retry_at"] == (clock[0] + timedelta(seconds=1)).isoformat()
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
                 "assistant.schedule_runs.dispatch_due_schedules",
                 "assistant.briefing.dispatch_due_briefings", "cron.internal_tasks.tick"):
        monkeypatch.setattr(name, _noop_none)
    monkeypatch.setattr(timer, "arm_timer", lambda _: None)
    monkeypatch.setattr(timer, "_schedule_tick", lambda *_: None)
    monkeypatch.setattr(timer, "_arm_watchdog", lambda _: None)
    # Jobs other tests left running in this database must not take the shared cap.
    from core.config import get_config
    monkeypatch.setattr(get_config(), "cron_max_concurrent_jobs", 100)
    async with get_db_session() as db:
        row = await db.get(VideoJob, job.id)
        # The fresh updated_at would have excluded this job from the old sweep.
        row.result_data = {"preview_transfer": {
            "next_retry_at": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}}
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
        await asyncio.gather(*state.jobs.values())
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
        row.result_data = {"protected_provider_completed": True, "ims_settlement_pending": True, "duration_sec": 9.5,
                           "preview_transfer": {"attempts": 1, "claim": "dead-worker",
                                                "next_retry_at": (clock[0] - timedelta(seconds=1)).isoformat()}}
    attempts = []

    async def encode(source, output):
        attempts.append(source)
        output.write_bytes(source.read_bytes())

    monkeypatch.setattr(watermark, "_encode_video", encode)
    polled, poll = asyncio.Event(), vc.poll_compose_job

    async def observed(current):
        try:
            return await poll(current)
        finally:
            polled.set()

    # Cancel the worker only after its poll has committed (the test database shares one connection).
    monkeypatch.setattr(vc, "poll_compose_job", observed)
    assert await compose_recovery.sweep() == 1
    first = compose_recovery._watching[job.id]
    await asyncio.wait_for(polled.wait(), 5)
    async with get_db_session() as db:
        row = await db.get(VideoJob, job.id)
    preview = row.result_data["preview_transfer"]
    assert preview["attempts"] == 1 and attempts == []
    assert preview["next_retry_at"] == (clock[0] + timedelta(seconds=15)).isoformat()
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
    assert failed.status == "failed" and failed.result_data["preview_transfer"]["attempts"] == 1
    assert failed.result_data["failure_code"] == "DELIVERY_WATERMARK_INVALID_MEDIA"
    assert failed.result_data["preview_transfer"]["next_retry_at"] is None
    assert (await vc.poll_compose_job(failed)).result_data["preview_transfer"]["attempts"] == 1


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
        preview = saved.result_data["preview_transfer"]
        assert preview["attempts"] == 1 and preview["claim"] and preview["next_retry_at"]
        assert (await db.get(FileAsset, asset.id)).status == "failed"
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    async with get_db_session() as db:
        saved = await db.get(VideoJob, job.id)
    assert "claim" not in saved.result_data["preview_transfer"]
    assert saved.result_data["preview_transfer"]["attempts"] == 0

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
        preview = current.result_data["preview_transfer"]
        assert current.status == "in_progress" and preview["attempts"] == 1
        assert preview["claim"] and preview["next_retry_at"]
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
    monkeypatch.setattr(vc, "_finish_preview", finish)
    running = asyncio.create_task(vc.poll_compose_job(job))
    await asyncio.wait_for(finalizing.wait(), 3)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    async with get_db_session() as db:
        current = await db.get(VideoJob, job.id)
    assert current.result_data["preview_transfer"]["attempts"] == 0
    assert "claim" not in current.result_data["preview_transfer"]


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

async def test_voiceover_over_a_spoken_take_is_refused_with_the_line_named(env):
    ctx, aid = await _user_with_asset()
    await _spoken_take(ctx, aid, "今天教你三招")
    timeline = _timeline(aid)
    timeline["audio"] = [{"voiceover": {"text": "另一套旁白"}, "from_sec": 0, "to_sec": 4}]
    result = await execute_compose(VideoComposeArgs(action="validate", timeline=timeline), ctx)
    assert result.metadata["valid"] is False
    assert result.metadata["error"] is True
    assert result.metadata["failure_code"] == "composition_validation_failed"
    assert "今天教你三招" in result.output and "no_speech=true" in result.output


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


@pytest.mark.parametrize("reuse_owned_take", [False, True])
async def test_guided_dialogue_cut_uses_owned_timing_and_preserves_total(env, reuse_owned_take):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    _oss, ims = env
    ctx, aid = await _user_with_asset()
    from agent.extensions import set_plugin_state
    set_plugin_state(ctx, "video.protect_template_dialogue", True)
    from dataclasses import replace
    from db.models.session import Session
    from sqlalchemy import func, select

    now = datetime.now(timezone.utc)
    source_session = "source-" + aid if reuse_owned_take else ctx.session_id
    other_workspace_session = "outside-" + aid
    async with get_db_session() as db:
        db.add(Session(id=other_workspace_session, user_id=ctx.user_id, project_id="p",
                       workspace_id="other-workspace", created_at=now, updated_at=now))
        if reuse_owned_take:
            db.add(Session(id=source_session, user_id=ctx.user_id, project_id="p",
                           workspace_id=ctx.workspace_id, created_at=now, updated_at=now))
    await _spoken_take(replace(ctx, session_id=source_session), aid, "就这副，奶油白。")
    raw = {"shots": [{"asset": aid, "duration_sec": 2.5}],
           "captions": [{"text": "就这副，奶油白。", "from_sec": 0.1, "to_sec": 2.1}]}
    opts = {"timeline": raw, "idempotency_key": "dialogue-final"}
    transcript = {"duration_ms": 5175, "sentences": [{"from_sec": 2.22, "to_sec": 4.0, "text": "就这副奶油白"}]}
    async with get_db_session() as db:
        for user, scope, source_id in ((ctx.user_id, other_workspace_session, aid),
                                       ("other-owner", source_session, aid),
                                       (ctx.user_id, source_session, "unrelated-" + aid)):
            db.add(VideoJob(id="stt_" + uuid.uuid4().hex, user_id=user, session_id=scope, kind="stt",
                            idempotency_key=uuid.uuid4().hex, status="completed", model="asr",
                            request_data={"source_asset_id": source_id}, result_data={"transcript": transcript},
                            created_at=now, updated_at=now))
    refused = await execute_compose(VideoComposeArgs(action="submit", **opts), ctx)
    assert f"idempotency_key=dialogue:{aid}" in refused.output
    assert not ims.submits
    async with get_db_session() as db:
        db.add(VideoJob(id="stt_"+uuid.uuid4().hex, user_id=ctx.user_id, session_id=source_session,
                        kind="stt", idempotency_key="dialogue:"+aid, status="completed", model="asr",
                        request_data={"source_asset_id": aid}, result_data={"transcript": transcript},
                        created_at=now, updated_at=now))
    valid = await execute_compose(VideoComposeArgs(action="validate", timeline=raw), ctx)
    assert valid.metadata["valid"] is True
    result = await execute_compose(VideoComposeArgs(action="submit", **opts), ctx)
    assert len(ims.submits) == 1, result.output
    async with get_db_session() as db:
        job = await db.get(VideoJob, result.metadata["job_id"])
        edit = job.request_data["timeline"]
    assert edit["shots"][0]["in_sec"] == pytest.approx(1.54)
    assert edit["shots"][0]["duration_sec"] == 2.5
    assert edit["captions"][0]["from_sec"] == pytest.approx(0.68)
    assert edit["captions"][0]["to_sec"] == pytest.approx(2.46)
    await execute_compose(VideoComposeArgs(action="submit", **opts), ctx)
    assert len(ims.submits) == 1
    async with get_db_session() as db:
        assert await db.scalar(select(func.count(VideoJob.id)).where(VideoJob.user_id == ctx.user_id,
                               VideoJob.kind == "segment")) == 1


@pytest.mark.parametrize("voiceover", [False, True])
async def test_guided_source_must_be_ready_in_owner_workspace_even_via_oss(env, voiceover):
    from dataclasses import replace
    from agent.extensions import set_plugin_state

    ctx, aid = await _user_with_asset()
    await _spoken_take(ctx, aid, "private-line-from-source-workspace")
    set_plugin_state(ctx, "video.protect_template_dialogue", True)
    key = f"assets/{ctx.user_id}/{aid}/shot1.mp4"
    audio = [{"voiceover": {"text": "narrator"}, "from_sec": 0, "to_sec": 2}] if voiceover else []
    other_workspace = replace(ctx, workspace_id="different")
    set_plugin_state(other_workspace, "video.protect_template_dialogue", True)
    for ref in (aid, f"https://{HOST}/{key}"):
        timeline = {"shots": [{"asset": ref, "duration_sec": 2}], "audio": audio}
        result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="outside", timeline=timeline),
                                       other_workspace)
        assert "this workspace" in result.output and "private-line" not in result.output
    stranger = replace(ctx, user_id="stranger")
    set_plugin_state(stranger, "video.protect_template_dialogue", True)
    result = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="outside",
                                  timeline={"shots": [{"asset": aid, "duration_sec": 2}]}), stranger)
    assert result.metadata.get("error") and "private-line" not in result.output
    assert not env[1].submits


def test_too_short_native_dialogue_requires_time_from_silent_take():
    from video.dialogue_cuts import DialogueCutError, Take, align
    from video.timeline import Timeline

    timeline = Timeline.model_validate({"shots": [{"asset": "https://media/one", "duration_sec": 3.5},
                                                  {"asset": "https://media/two", "duration_sec": 5}]})
    take = Take("bill2", "是脆。那这单……你买。", 5,
                {"words": [{"text": "是脆", "from_sec": 0, "to_sec": 1.06},
                           {"text": "你买", "from_sec": 3.54, "to_sec": 4.48}]})
    with pytest.raises(DialogueCutError, match=r"at least 4\.480s"):
        align(timeline, {"one": take})


async def test_numbered_trim_reuses_the_owned_cut_and_pins_its_base_on_retry(env):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    ctx, aid = await _user_with_asset()
    ims = env[1]
    master = await execute_compose(VideoComposeArgs(action="submit", timeline=_timeline(aid), idempotency_key="master"), ctx)
    source = master.metadata["job_id"]
    async with get_db_session() as db:
        (await db.get(VideoJob, source)).status = "completed"
    args = VideoComposeArgs(action="submit", idempotency_key="trim-first", timeline={
        "shot_trims": [{"shot": 1, "in_sec": 0.5}],
        "caption_times": [{"caption": 1, "from_sec": 0, "to_sec": 2.0}],
    })
    cut = await execute_compose(args, ctx)
    assert cut.metadata["status"] == "in_progress", cut.output
    async with get_db_session() as db:
        job = await db.get(VideoJob, cut.metadata["job_id"])
        job.status = "completed"
        timeline = job.request_data["timeline"]
        assert job.request_data["edit_parent_id"] == source
        assert [s["in_sec"] for s in timeline["shots"]] == [0.5, 0]
        assert timeline["captions"] == [{"text": "第一句", "from_sec": 0, "to_sec": 2}]
        assert timeline["texts"][0]["text"] == "钩子"
    retry = await execute_compose(args, ctx)
    assert retry.metadata["job_id"] == cut.metadata["job_id"] and len(ims.submits) == 2

    other, _ = await _user_with_asset()
    for invalid, caller in [
        (args.model_copy(update={"job_id": source, "idempotency_key": "foreign"}), other),
        (args.model_copy(update={"action": "validate", "timeline": {"shot_trims": [{"shot": 99, "in_sec": 1}]}}), ctx),
        (args.model_copy(update={"timeline": {"shot_trims": [{"shot": 1, "in_sec": 0.25}]}}), ctx),
        (args.model_copy(update={"timeline": {"shot_trims": [{"shot": 1, "in_sec": 0.25, "asset": aid}]}}), ctx),
    ]:
        refused = await execute_compose(invalid, caller)
        assert refused.metadata.get("error") is True, refused.output
    assert len(ims.submits) == 2


@pytest.mark.parametrize("change", [
    {"caption_times": [{"caption": 1, "from_sec": 0.25, "to_sec": 1.75}]},
    {"remove_music": True},
])
async def test_advanced_edit_requires_no_dummy_shot_for_caption_or_music(env, change):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    ctx, asset = await _user_with_asset()
    original = await execute_compose(VideoComposeArgs(
        action="submit", timeline=_timeline(asset), idempotency_key="original"), ctx)
    source = original.metadata["job_id"]
    async with get_db_session() as db:
        job = await db.get(VideoJob, source)
        original_shots = job.request_data["timeline"]["shots"]
    env[1].finish(env[1].first_task_id)
    await execute_compose(VideoComposeArgs(action="status", job_id=source), ctx)
    edited = await execute_compose(VideoComposeArgs(
        action="submit", job_id=source, timeline=change, idempotency_key="edit"), ctx)
    async with get_db_session() as db:
        result = (await db.get(VideoJob, edited.metadata["job_id"])).request_data
    assert result["timeline"]["shots"] == original_shots
    if "remove_music" in change:
        assert edited.metadata["job_id"] == source
    else:
        assert result["edit_parent_id"] == source
        assert result["timeline"]["captions"][0] == {"text": "第一句", "from_sec": 0.25, "to_sec": 1.75}
    refused = await execute_compose(VideoComposeArgs(
        action="submit", job_id=source, timeline={"shot_trims": []}, idempotency_key="empty"), ctx)
    assert refused.metadata.get("error") and len(env[1].submits) == (1 if "remove_music" in change else 2)


def test_mute_one_insert_keeps_its_picture_and_the_other_native_audio():
    from video.trim import SavedCutEdit
    from video.timeline import Timeline

    base = Timeline.model_validate({"shots": [{"asset": "voice", "duration_sec": 3},
                                             {"asset": "insert", "duration_sec": 2, "in_sec": 1}]})
    edit = SavedCutEdit(shot_trims=[{"shot": 2, "volume": 0}]).apply(base.model_dump())
    assert edit.shots == [base.shots[0], base.shots[1].model_copy(update={"volume": 0})]


def test_repeat_dialogue_captions_align_to_successive_spoken_words():
    from video.dialogue_cuts import Take, align
    from video.timeline import Timeline

    timeline = Timeline.model_validate({
        "shots": [{"asset": "https://media/one", "duration_sec": 3}],
        "captions": [{"text": "你买。", "from_sec": 0.1, "to_sec": 1},
                     {"text": "你买！", "from_sec": 1.3, "to_sec": 2.5}]})
    take = Take("exchange", "你买。\n你买！", 5, {"words": [
        {"text": "你", "from_sec": 2.05, "to_sec": 2.37}, {"text": "买", "from_sec": 2.4, "to_sec": 2.8},
        {"text": "你买", "from_sec": 3.66, "to_sec": 4.11}]})
    cut = align(timeline, {"one": take})
    begin = cut.shots[0].in_sec
    assert [(cue.from_sec, cue.to_sec) for cue in cut.captions] == [
        (round(2.05-begin, 4), round(2.8-begin, 4)), (round(3.66-begin, 4), round(4.11-begin, 4))]


def test_duration_edit_keeps_caption_with_its_shot_and_refuses_a_clipped_cue():
    from video.trim import SavedCutEdit

    saved = {"shots": [{"asset": "a", "duration_sec": 2}, {"asset": "b", "duration_sec": 4}],
             "captions": [{"from_sec": 2.2, "to_sec": 3.4, "text": "你好"}]}
    result = SavedCutEdit(shot_trims=[{"shot": 1, "duration_sec": 3}]).apply(saved)
    assert (result.captions[0].from_sec, result.captions[0].to_sec) == (3.2, 4.4)
    with pytest.raises(ValueError, match="caption_times for caption 1"):
        SavedCutEdit(shot_trims=[{"shot": 2, "duration_sec": 1}]).apply(saved)


def test_template_can_carry_the_same_native_line_on_a_separate_audio_track():
    from video.dialogue_cuts import Take, align
    from video.timeline import Timeline

    timeline = Timeline.model_validate({"shots": [{"asset": "https://media/one", "duration_sec": 2, "volume": 0},
                                                  {"asset": "https://media/two", "duration_sec": 2}],
        "audio": [{"asset": "https://media/one", "from_sec": 0.1, "to_sec": 3.9, "in_sec": 0.2}]})
    take = Take("one", "这单你买", 5, {"sentences": [{"text": "这单你买", "from_sec": 1.9, "to_sec": 3.8}]})
    assert align(timeline, {"one": take}) == timeline


def test_trim_only_the_approved_line_from_real_fun_asr_word_groups():
    from video.dialogue_cuts import DialogueCutError, Take, align
    from video.timeline import Timeline

    line = "最后一块，刚离炭火。"
    transcript = "这单你买，最后一块，刚离炭火。"
    timed = [("这", .16, .32), ("单", .32, .52), ("你", .52, .68), ("买", .68, 1.0),
             ("最后一", 1.92, 2.36), ("块", 2.36, 2.64), ("刚", 2.88, 3.08), ("离", 3.08, 3.32),
             ("炭", 3.32, 3.52), ("火", 3.52, 3.84)]
    timing = {"text": transcript,
              "words": [{"text": w, "from_sec": a, "to_sec": b} for w, a, b in timed],
              "sentences": [{"text": transcript, "from_sec": .16, "to_sec": 3.84}]}
    timeline = Timeline.model_validate({"shots": [{"asset": "https://media/bill3", "duration_sec": 4}],
        "captions": [{"text": line, "from_sec": .2, "to_sec": 3.8}]})
    take = Take("bill3", line, 5.184, timing)
    fixed = align(timeline, {"bill3": take})
    assert fixed.shots[0].in_sec == 1
    assert fixed.shots[0].duration_sec == 4
    assert [(cue.from_sec, cue.to_sec) for cue in fixed.captions] == [(.92, 2.84)]
    assert align(fixed, {"bill3": take}) == fixed

    # Words after the approved line also constrain the available clean footage.
    suffix = dict(timing, text=transcript+"不要。", sentences=[],
                  words=[*timing["words"], {"text": "不要", "from_sec": 4.12, "to_sec": 4.60}])
    with pytest.raises(DialogueCutError, match="at most 3.120s"):
        align(timeline, {"bill3": Take("bill3", line, 5.184, suffix)})


@pytest.mark.parametrize("heard,spoken,word_texts", [
    ("你买你买", "你买", ["你买", "你买"]),  # both occurrences are plausible
    ("最后一块刚离碳火", "最后一块刚离炭火", ["最后一块", "刚离碳火"]),  # homophone
    ("乱入最后一块", "最后一块", ["最后", "一块"]),  # missing word times for the prefix
    ("最后一块", "后一", ["最后", "一块"]),  # match would slice an ASR word
])
def test_uncertain_word_alignment_preserves_the_sentence_envelope(heard, spoken, word_texts):
    from video.dialogue_cuts import DialogueCutError, Take, align
    from video.timeline import Timeline

    take = Take("bill", spoken, 5, {"text": heard,
        "words": [{"text": text, "from_sec": i+1, "to_sec": i+1.5} for i, text in enumerate(word_texts)],
        "sentences": [{"text": heard, "from_sec": .1, "to_sec": 4.1}]})
    edit = Timeline.model_validate({"shots": [{"asset": "https://media/bill", "duration_sec": 2}]})
    with pytest.raises(DialogueCutError, match="at least 4.000s"):
        align(edit, {"bill": take})


def test_explicit_no_speech_uses_only_the_audible_source_window():
    from video.dialogue_cuts import DialogueCutError, Take, align
    from video.timeline import Timeline

    key = "https://media/food"
    def edit(start, volume=1):
        return Timeline.model_validate({"shots": [{"asset": key, "duration_sec": 2, "in_sec": start,
                                                   "volume": volume}]})
    unknown = Take("rack", None, 5, {})
    with pytest.raises(DialogueCutError, match="volume=0.*idempotency_key=dialogue:rack"):
        align(edit(0), {"food": unknown})
    assert align(edit(0, 0), {"food": unknown}) == edit(0, 0)
    silence = Take("rack", None, 5, {"speech_checked": True, "text": ""})
    assert align(edit(1), {"food": silence}) == edit(1)
    measured = Take("rack", None, 5, {"text": "不要配乐",
        "words": [{"text": "不要配乐", "from_sec": .4, "to_sec": 1.2}],
        "sentences": [{"text": "不要配乐", "from_sec": .3, "to_sec": 1.5}]})
    assert align(edit(1.2), {"food": measured}) == edit(1.2)
    with pytest.raises(DialogueCutError, match="shot 1.*recorded words"):
        align(edit(.8), {"food": measured})
    # A successful transcription can report text without timestamps.
    with pytest.raises(DialogueCutError, match="without full timings"):
        align(edit(3), {"food": Take("rack", None, 5, {"speech_checked": True, "text": "不要配乐"})})


async def test_separate_native_audio_cannot_restore_an_explicitly_unvoiced_shots_voice(env):
    from agent.extensions import set_plugin_state
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    ctx, aid = await _user_with_asset()
    async with get_db_session() as db:
        now = datetime.now(timezone.utc)
        job = VideoJob(id="quiet_"+uuid.uuid4().hex, user_id=ctx.user_id, session_id=ctx.session_id,
                       kind="segment", status="completed", model="m", idempotency_key="quiet:"+aid,
                       output_asset_id=aid, request_data={"no_speech": True}, created_at=now, updated_at=now)
        db.add(job)
        asset = await db.get(FileAsset, aid)
        asset.meta = {"duration_sec": 5, "reading": {"speech_checked": True, "transcript": "镜头拉近",
            "sentences": [{"text": "镜头拉近", "from_sec": .2, "to_sec": 1.4}]}}
    def validate(start, volume):
        return VideoComposeArgs(action="validate", timeline={
            "shots": [{"asset": aid, "volume": 0, "duration_sec": 3}],
            "audio": [{"asset": aid, "in_sec": start, "from_sec": 0, "to_sec": 2, "volume": volume}]})
    assert (await execute_compose(validate(0, 1), ctx)).metadata["valid"] is True
    set_plugin_state(ctx, "video.protect_template_dialogue", True)
    refused = await execute_compose(validate(0, 1), ctx)
    assert not refused.metadata["valid"] and "audio[0]" in refused.output
    for args in (validate(1.4, 1), validate(0, 0)):
        assert (await execute_compose(args, ctx)).metadata["valid"] is True
    async with get_db_session() as db:
        (await db.get(VideoJob, job.id)).request_data = {}  # legacy segment with no declared intent
    assert (await execute_compose(validate(0, 1), ctx)).metadata["valid"] is True


def test_zero_volume_and_ducked_intervals_do_not_leak_the_providers_voice():
    from video.dialogue_cuts import Take, align
    from video.ims_compiler import audible_audio_windows
    from video.timeline import Timeline

    timeline = Timeline.model_validate({"shots": [{"asset": "https://example.test/food", "duration_sec": 5, "volume": 0}],
        "captions": [{"from_sec": 1, "to_sec": 3, "text": "环境声"}],
        "audio": [{"asset": "https://example.test/food", "volume": 1, "duck_under_captions": True, "duck_volume": 0}]})
    take = Take("food", None, 5, {"text": "拉近", "words": [{"from_sec": 1.5, "to_sec": 2.5, "text": "拉近"}]})
    assert align(timeline, {"food": take}) == timeline
    muted = timeline.audio[0].model_copy(update={"volume": 0, "duck_volume": .2})
    assert list(audible_audio_windows(muted, timeline)) == []


async def test_existing_receipt_precedes_quota_and_balance(env, monkeypatch):
    from core.config import get_config
    from unittest.mock import AsyncMock

    ctx, aid = await _user_with_asset()
    monkeypatch.setattr(get_config().video_compose, "daily_job_limit", 1)
    args = VideoComposeArgs(action="submit", timeline=_timeline(aid), idempotency_key="same-edit")
    first = await execute_compose(args, ctx)
    balance_check = AsyncMock(side_effect=AssertionError("Existing job reached billing"))
    monkeypatch.setattr("billing.media.precheck_compose_in_tx", balance_check)
    replay = await execute_compose(args, ctx)
    assert replay.metadata["job_id"] == first.metadata["job_id"]
    conflict = await execute_compose(args.model_copy(update={"timeline": {"shots": [{"asset": aid}]}}), ctx)
    assert "conflict" in conflict.output and len(env[1].submits) == 1
    balance_check.assert_not_awaited()


async def test_ims_lost_ack_blocks_equivalent_keys_across_runs(env, monkeypatch):
    from dataclasses import replace
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    ctx, aid = await _user_with_asset()
    _, ims = env
    async def lose_ack(**kwargs):
        await ims.submit(**kwargs)
        raise TimeoutError("response lost")
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", lose_ack)
    args = VideoComposeArgs(action="submit", timeline=_timeline(aid), idempotency_key="original")
    first = await execute_compose(args, ctx)
    job_id = first.metadata["job_id"]
    resumed = replace(ctx, run_id="restarted")
    for action in ["status", "wait", "cancel", "await_ready"]:
        result = await execute_compose(VideoComposeArgs(action=action, job_id=job_id), resumed)
        assert result.metadata["outcome_unknown"] and result.metadata["do_not_resubmit"]
    for key in ["original", "new-edit-key"]:
        result = await execute_compose(args.model_copy(update={"idempotency_key": key}), resumed)
        assert result.metadata["job_id"] == job_id and result.metadata["outcome_unknown"]
    assert len(ims.submits) == 1
    async with get_db_session() as db:
        row = await db.get(VideoJob, job_id)
        assert row.request_data["client_token"] == ims.submits[0]["client_token"]
        assert row.result_data["submit_error"]["submission_outcome"] == "ambiguous"
    # A different edit in the same conversation is independent.
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", ims.submit)
    changed = await execute_compose(args.model_copy(update={
        "idempotency_key": "different-cut", "timeline": {"shots": [{"asset": aid, "duration_sec": 1}]},
    }), resumed)
    assert changed.metadata["job_id"] != job_id and len(ims.submits) == 2


@pytest.mark.parametrize("action", ["validate", "submit"])
async def test_known_source_duration_bounds_raw_and_saved_edits(env, action):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    ctx, aid = await _user_with_asset()
    async with get_db_session() as db:
        asset = await db.get(FileAsset, aid)
        asset.meta = {"duration_sec": 5}
    master = await execute_compose(VideoComposeArgs(action="submit", idempotency_key="master",
                                   timeline={"shots": [{"asset": aid, "duration_sec": 3}]}), ctx)
    master_id = master.metadata["job_id"]
    async with get_db_session() as db:
        (await db.get(VideoJob, master_id)).status = "completed"
    for opts in [
        {"timeline": {"shots": [{"asset": aid}, {"asset": aid, "in_sec": 4, "duration_sec": 3, "speed": 2}]}},
        {"job_id": master_id, "timeline": {"shot_trims": [{"shot": 1, "in_sec": 7}]}},
        {"timeline": {"shots": [{"asset": aid, "in_sec": 5}]}},
    ]:
        result = await execute_compose(VideoComposeArgs(action=action, idempotency_key="outside", **opts), ctx)
        assert result.metadata["error"] and "measured 5s" in result.output
    valid = await execute_compose(VideoComposeArgs(action="validate",
                                  timeline={"shots": [{"asset": aid, "in_sec": 4, "duration_sec": 1}]}), ctx)
    assert valid.metadata["valid"] and len(env[1].submits) == 1


@pytest.mark.parametrize(("gain", "passes"), [(0.0, False), (0.12, True)])
def test_split_dialogue_follows_compiled_duck_gain(gain, passes):
    from video.dialogue_cuts import DialogueCutError, Take, align
    from video.timeline import Timeline

    asset = f"https://{HOST}/assets/u/v.mp4"
    line = "今天戴哪副"
    cut = Timeline.model_validate({
        "shots": [{"asset": asset, "duration_sec": 4, "volume": 0}],
        "captions": [{"text": line, "from_sec": 1.5, "to_sec": 2.2}],
        "audio": [{"asset": asset, "from_sec": 0, "to_sec": 4, "volume": 1,
                   "duck_under_captions": True, "duck_volume": gain}],
    })
    takes = {"assets/u/v.mp4": Take("asset", line, 4, {"words": [{"text": line, "from_sec": 1, "to_sec": 3}]})}
    if passes:
        assert align(cut, takes).shots[0].volume == 0
    else:
        with pytest.raises(DialogueCutError, match="mutes required dialogue"):
            align(cut, takes)


@pytest.mark.parametrize("legacy_receipt", [False, True])
async def test_lost_shot_ack_restart_reuses_owned_take_for_official_cut(env, monkeypatch, legacy_receipt):
    from dataclasses import replace
    import httpx
    from agent.extensions import set_plugin_state
    from core.config import OpenBoxConfig
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.session import Session
    from db.models.video_job import VideoJob
    from light.production import get
    from light.production_form import initial_form
    from tests.unit import test_video_submit_regression as gateway
    from video.tools import set_guided_video_render

    calls = []
    def post(request):
        assert request.method == "POST"
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"message": "response unavailable"}})
        return httpx.Response(202, json={"task_id": f"next-shot-{ctx.user_id}"})

    gateway._gateway_env(monkeypatch, post)
    name = "JusuanHub-MiniMax-H3"
    config = OpenBoxConfig(provider={"jusuanhub": {"api_key": "test", "base_url": "https://jusuanhub.invalid"}},
                           video_generation={"model": name, "dedupe": False, "models": [
                               {"id": name, "channel": "jusuanhub", "provider": "jusuanhub",
                                "resolutions": ["768p"], "duration_range": [5, 15]}]})
    monkeypatch.setattr("core.config.get_config", lambda: config)
    ctx = await gateway.new_context()
    from db.models.billing import PaymentOrder
    async with get_db_session() as db:
        db.add(PaymentOrder(id=uuid.uuid4().hex, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                            request_key=uuid.uuid4().hex, provider="fixture", amount_fen=49_900,
                            credits=52_500, status="paid", created_at=datetime.now(timezone.utc)))
    prefix = f"light:{ctx.session_id}:4"
    now = datetime.now(timezone.utc)
    aid = "asset-" + uuid.uuid4().hex
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, workspace_id=ctx.workspace_id, user_id=ctx.user_id, project_id=ctx.project_id,
                       created_at=now, updated_at=now, light_entry="video", video_model=name, video_resolution="768p",
                       light_production={**initial_form("video", "", ""), "template": "ad",
                                         "template_ref": {"title": "Ad"}, "run": {
                           "id": "official-render",
                           "action": "render", "job_prefix": prefix, "perfect_film": False,
                           "video_model": name, "video_resolution": "768p"}}))
        db.add(FileAsset(id=aid, user_id=ctx.user_id, workspace_id=ctx.workspace_id, session_id=ctx.session_id,
                         name="previous-shot9.mp4", oss_key=f"assets/{ctx.user_id}/{aid}/previous-shot9.mp4",
                         mime="video/mp4", status="ready", meta={"duration_sec": 5}, created_at=now))
        db.add(VideoJob(id="previous-" + aid, user_id=ctx.user_id, session_id=ctx.session_id, kind="segment",
                        idempotency_key=f"light:{ctx.session_id}:3:shot9", output_asset_id=aid, status="completed",
                        request_data={"shot": 9}, model=name, created_at=now, updated_at=now))
    set_guided_video_render(ctx, True)
    set_plugin_state(ctx, "video.guided_cloud_route", (name, "768p"))
    async def shot(number, key, context):
        args = gateway.vp.VideoGenerateArgs(**{**gateway.SHOT, "model": name, "resolution": "768p",
                                                "shot": number, "idempotency_key": prefix + ":" + key})
        return await gateway.vp.execute_generate(args, context)
    missing = await shot(9, "shot9", ctx)
    assert missing.metadata["outcome_unknown"]
    async with get_db_session() as db:
        lost = await db.get(VideoJob, missing.metadata["job_id"])
        assert lost.result_data["submit_error"]["submission_outcome"] == "ambiguous"
        if legacy_receipt:
            lost.result_data = {}
    resumed = replace(ctx, run_id="new-run")
    retry = await shot(9, "shot9:retry:1", resumed)
    assert retry.metadata["job_id"] == missing.metadata["job_id"] and retry.metadata["outcome_unknown"]
    assert len(calls) == 1
    other = await shot(10, "shot10", ctx)
    assert not other.metadata.get("error"), other.output
    assert other.metadata["job_id"] != missing.metadata["job_id"] and len(calls) == 2

    final = prefix + ":final"
    set_plugin_state(resumed, "video.guided_final_key", final)
    args = VideoComposeArgs(action="submit", timeline={"shots": [{"asset": aid, "duration_sec": 5}]},
                            idempotency_key=final)
    result = await execute_compose(args, resumed)
    assert result.metadata.get("job_id"), result.output
    _, ims = env
    ims.finish(ims.first_task_id)
    ready = await execute_compose(VideoComposeArgs(action="status", job_id=result.metadata["job_id"]), resumed)
    assert ready.metadata["status"] == "completed"
    again = await execute_compose(args, replace(resumed, run_id="after-delivery"))
    assert again.metadata["job_id"] == result.metadata["job_id"] and len(ims.submits) == 1
    work = await get(ctx.user_id, ctx.workspace_id, ctx.session_id)
    assert work["output"]["id"] == ready.metadata["asset_id"]
    assert aid in ims.submits[0]["timeline"] and len(calls) == 2


async def test_concurrent_alternate_key_during_unknown_dispatch(env, monkeypatch):
    import asyncio
    ctx, aid = await _user_with_asset()
    entered, resume = asyncio.Event(), asyncio.Event()
    ims = env[1]
    async def dispatch(**kwargs):
        await ims.submit(**kwargs)
        entered.set()
        await resume.wait()
        raise TimeoutError("ack lost")
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", dispatch)
    args = VideoComposeArgs(action="submit", timeline=_timeline(aid), idempotency_key="parallel-a")
    first = asyncio.create_task(execute_compose(args, ctx))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        other = await asyncio.wait_for(execute_compose(args.model_copy(update={"idempotency_key": "parallel-b"}), ctx), 5)
    finally:
        resume.set()
        receipt = await first
    assert other.metadata["job_id"] == receipt.metadata["job_id"] and other.metadata["outcome_unknown"]
    assert len(ims.submits) == 1


async def test_alias_race_creates_one_ims_reservation(env, monkeypatch):
    import asyncio
    ctx, aid = await _user_with_asset()
    arrived = asyncio.Barrier(2)
    original = vc.video_jobs.create_pending_job
    async def simultaneous(**kwargs):
        await arrived.wait()
        return await original(**kwargs)
    monkeypatch.setattr(vc.video_jobs, "create_pending_job", simultaneous)
    async def timeout(**kwargs):
        await env[1].submit(**kwargs)
        raise TimeoutError("acknowledgement lost")
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", timeout)
    async def attempt(key):
        return await execute_compose(VideoComposeArgs(action="submit", timeline=_timeline(aid), idempotency_key=key), ctx)
    a, b = await asyncio.wait_for(asyncio.gather(attempt("key-a"), attempt("key-b")), 5)
    assert "job_id" in a.metadata and "job_id" in b.metadata, (a.output, b.output)
    assert a.metadata["job_id"] == b.metadata["job_id"] and len(env[1].submits) == 1


async def test_definite_ims_refusal_allows_new_attempt(env, monkeypatch):
    from video.ims_client import ImsError

    ctx, aid = await _user_with_asset()
    args = VideoComposeArgs(action="submit", timeline=_timeline(aid), idempotency_key="bad-config")
    async def rejected(**kwargs):
        raise ImsError("InvalidParameter", "invalid config", 400)
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", rejected)
    first = await execute_compose(args, ctx)
    assert first.metadata["error"] and not first.metadata.get("outcome_unknown")
    monkeypatch.setattr(vc.ims_client, "submit_media_producing_job", env[1].submit)
    fresh = await execute_compose(args.model_copy(update={"idempotency_key": "corrected-config"}), ctx)
    assert fresh.metadata["job_id"] != first.metadata["job_id"] and fresh.metadata["status"] == "in_progress"


@pytest.mark.parametrize("preexisting_alias", [False, True])
async def test_changed_final_revision_renders_its_own_timeline(env, preexisting_alias):
    from db.base import get_db_session
    from db.models.video_job import VideoComposeAlias, VideoJob
    from video import jobs

    ctx, aid = await _user_with_asset()
    ctx.run_id = "editor"
    key = f"light:{ctx.session_id}:cut:final"
    original = VideoComposeArgs(action="submit", timeline=_timeline(aid), idempotency_key=key)
    first = await execute_compose(original, ctx)
    revision = original.model_copy(update={"idempotency_key": key + ":revision",
                                           "timeline": {"shots": [{"asset": aid, "duration_sec": 1}]}})
    async with get_db_session() as db:
        job = await db.get(VideoJob, first.metadata["job_id"])
        job.status = "completed"
        if preexisting_alias:
            intent = revision.model_dump(mode="json", include={"action", "timeline", "music", "job_id"})
            db.add(VideoComposeAlias(user_id=ctx.user_id, key=revision.idempotency_key,
                                     job_id=job.id, intent_hash=jobs.content_hash(intent)))
    edited = await execute_compose(revision, ctx)
    assert edited.metadata["job_id"] != first.metadata["job_id"]
    assert (await execute_compose(revision, ctx)).metadata["job_id"] == edited.metadata["job_id"]
    assert len(env[1].submits) == 2


async def test_legacy_ims_timeout_and_conversation_isolation(env, monkeypatch):
    from dataclasses import replace
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    ctx, aid = await _user_with_asset()
    key = f"light:{ctx.session_id}:1:final"
    args = VideoComposeArgs(action="submit", timeline=_timeline(aid), idempotency_key=key)
    original = await execute_compose(args, ctx)
    async with get_db_session() as db:
        job = await db.get(VideoJob, original.metadata["job_id"])
        job.provider_task_id, job.status, job.error = None, "failed", "TimeoutError: operation failed"
        job.result_data = {}
        job.request_data = {k: v for k, v in job.request_data.items() if k != "intent_hash"}
    changed = args.model_copy(update={"idempotency_key": key + ":retry:1",
                                      "timeline": {"shots": [{"asset": aid, "duration_sec": 1}]}})
    retry = await execute_compose(changed, ctx)
    assert retry.metadata["job_id"] == original.metadata["job_id"] and retry.metadata["outcome_unknown"]
    foreign = await execute_compose(args, replace(ctx, session_id="another"))
    assert foreign.metadata.get("error") and "job_id" not in foreign.metadata
    assert len(env[1].submits) == 1


@pytest.mark.parametrize("action", ["validate", "submit"])
async def test_measured_silent_dialogue_and_independent_audio_bounds(env, action):
    from agent.extensions import set_plugin_state
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    ctx, asset = await _user_with_asset()
    await _spoken_take(ctx, asset, "请听我说")
    async with get_db_session() as db:
        (await db.get(FileAsset, asset)).meta = {"duration_sec": 5, "has_audio": False}
    set_plugin_state(ctx, "video.protect_template_dialogue", True)
    shot = {"asset": asset, "duration_sec": 5}
    silent = await execute_compose(VideoComposeArgs(action=action, idempotency_key="silent",
                                   timeline={"shots": [shot]}), ctx)
    assert silent.metadata["error"] and "no audio track" in silent.output

    set_plugin_state(ctx, "video.protect_template_dialogue", False)
    raw = {"shots": [shot], "audio": [{"asset": asset, "in_sec": 7, "from_sec": 0, "to_sec": 3}]}
    outside = await execute_compose(VideoComposeArgs(action=action, idempotency_key="outside", timeline=raw), ctx)
    assert outside.metadata["error"] and "audio[0]" in outside.output and "measured 5s" in outside.output
    raw["audio"][0]["in_sec"] = 2
    empty = await execute_compose(VideoComposeArgs(action=action, idempotency_key="empty", timeline=raw), ctx)
    assert empty.metadata["error"] and "audio[0]" in empty.output and "no audio track" in empty.output
    assert not env[1].submits
    async with get_db_session() as db:
        (await db.get(FileAsset, asset)).meta = {"duration_sec": 5, "has_audio": True}
    valid = await execute_compose(VideoComposeArgs(action="validate", timeline=raw), ctx)
    assert valid.metadata["valid"]


@pytest.mark.parametrize("start", [4, 5])
async def test_library_loop_validates_catalog_duration_before_compile(env, monkeypatch, start):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    ctx, asset = await _user_with_asset()
    monkeypatch.setattr("video.bgm_library.track", AsyncMock(return_value=SimpleNamespace(sec=4)))
    timeline = {"shots": [{"asset": asset, "duration_sec": 6}],
                "audio": [{"library_id": "icepublic-123", "in_sec": start, "from_sec": 0, "to_sec": 6}]}
    for action in ("validate", "submit"):
        result = await execute_compose(VideoComposeArgs(action=action, timeline=timeline, idempotency_key="song"), ctx)
        assert result.metadata["error"] and "inside the library recording" in result.output
    assert not env[1].submits
    timeline["audio"][0]["in_sec"] = 1
    assert (await execute_compose(VideoComposeArgs(action="validate", timeline=timeline), ctx)).metadata["valid"]


@pytest.mark.parametrize("balance", [100, 1500])
async def test_footage_uses_the_approved_tariff_for_admission_and_settlement(env, monkeypatch, balance):
    from decimal import Decimal
    from sqlalchemy import select

    from billing.service import lock_balance
    from db.base import get_db_session
    from db.models.billing import UsageEvent
    from db.models.session import Session
    from db.models.video_job import VideoJob

    monkeypatch.setenv("BILLING_MODE", "enforce")
    monkeypatch.setattr("video.compose_recovery.watch", lambda _: None)
    _, ims = env
    ctx, source = await _user_with_asset()
    ctx.session_id = uuid.uuid4().hex
    timestamp = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=ctx.session_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                       project_id="p", light_entry="footage_edit", created_at=timestamp, updated_at=timestamp))
        (await lock_balance(db, ctx.workspace_id)).balance = Decimal(balance)
    args = VideoComposeArgs(action="submit", idempotency_key="footage-price",
                            timeline={"shots": [{"asset": source, "duration_sec": 12}]})
    result = await execute_compose(args, ctx)
    if balance == 100:
        assert result.metadata["error"] and "1500" in result.output
        assert not ims.submits
        return
    job_id = result.metadata["job_id"]
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        quote = job.request_data["billing_quote"]
    assert quote["model_id"] == "footage-compose" and Decimal(quote["credits"]) == 1500
    # A provider can report a different duration. No later catalog change or
    # unexpected extension can produce a charge above the accepted quote.
    ims.states[ims.first_task_id] = ImsJobState(ims.first_task_id, "completed", "Success", None, 61, None, None)
    def changed_rates():
        raise AssertionError("settlement must use the durable quote")
    monkeypatch.setattr("billing.footage.catalogue", changed_rates)
    await execute_compose(VideoComposeArgs(action="status", job_id=job_id), ctx)
    async with get_db_session() as db:
        account = await lock_balance(db, ctx.workspace_id)
        event = await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == f"compose:{job_id}"))
        assert account.balance == 0 and event.credits == 1500
        assert event.tokens["duration_sec"] == 61


@pytest.mark.parametrize("stops", [False, True])
async def test_protected_preview_retries_without_repolling_or_resubmitting_the_paid_cut(env, monkeypatch, stops):
    from datetime import timedelta
    from unittest.mock import AsyncMock

    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.billing import UsageEvent
    from db.models.video_job import VideoJob

    monkeypatch.setenv("BILLING_MODE", "shadow")
    _, ims = env
    ctx, asset = await _user_with_asset(paid=False)
    args = VideoComposeArgs(action="submit", timeline=_timeline(asset), idempotency_key="preview-test")
    job_id = (await execute_compose(args, ctx)).metadata["job_id"]
    ims.finish(ims.first_task_id)
    provider = AsyncMock(side_effect=ims.get)
    monkeypatch.setattr(vc.ims_client, "get_media_producing_job", provider)
    outcomes = [RuntimeError("synthetic encode failure"), 1024]

    async def publish(_oss, _link, _limit, *, processing_seconds, begin):
        assert await begin()
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    preview = AsyncMock(side_effect=publish)
    monkeypatch.setattr("assets.watermark.publish_video", preview)
    if stops:
        monkeypatch.setattr(vc, "_WATERMARK_MAX_ATTEMPTS", 1)
    instant = datetime.now(timezone.utc)
    monkeypatch.setattr(vc, "_now", lambda: instant)
    action = VideoComposeArgs(action="status", job_id=job_id)
    first = await execute_compose(action, ctx)
    assert first.metadata["delivery_status"] == ("failed" if stops else "pending")
    assert first.metadata["do_not_resubmit"] and first.metadata["asset_id"] is None
    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id)
        charges = (await db.scalars(select(UsageEvent).where(
            UsageEvent.idempotency_key == f"compose:{job_id}"))).all()
    # Nothing is charged until the cut is delivered.
    assert not charges and job.result_data["ims_settlement_pending"]
    repeat = await execute_compose(action, ctx)
    assert repeat.metadata["status"] == first.metadata["status"] and preview.await_count == 1
    ctx.run_id = "new-run"
    retry = await execute_compose(args.model_copy(update={"idempotency_key": "replacement"}), ctx)
    assert retry.metadata["job_id"] == job_id
    assert retry.metadata["delivery_status"] == first.metadata["delivery_status"]
    instant += timedelta(minutes=3)
    if not stops:
        finished = await execute_compose(action, ctx)
        assert finished.metadata["status"] == "completed" and finished.metadata["asset_id"]
        assert preview.await_count == 2
        async with get_db_session() as db:
            charges = (await db.scalars(select(UsageEvent).where(
                UsageEvent.idempotency_key == f"compose:{job_id}"))).all()
        assert len(charges) == 1
    assert provider.await_count == 1 and len(ims.submits) == 1
