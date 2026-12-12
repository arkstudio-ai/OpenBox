"""Cross-entry publication using the real guided form and review API."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from sqlalchemy import select

from api import admin_examples, light, media_templates
from auth.middleware import get_current_user
from auth.workspace import get_workspace
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.file_asset import FileAsset
from db.models.light_example import LightExample
from db.models.media_template import MediaTemplateEdition, MediaTemplateImport, MediaTemplateReview
from db.models.message import Message
from db.models.notification import Notification
from db.models.part import Part
from db.models.session import Session
from db.models.user import User
from db.models.video_job import VideoJob
from db.models.workspace import Workspace
from light import production, taxonomy
from light.production_outputs import current_result_context
from notifications.testing import live_admin
from question import question
from question.continuation import apply_answers
from session.session import create_session
from tool.media_template import REMAKE_LABEL, REPLACE_LABEL, REVIEW_LABEL, SAVE_LABEL, execute
from tool.tool import ToolContext


class FixtureObjects:
    def __init__(self):
        self.keys = {}

    def presign_get(self, key, *_):
        return f"https://media.invalid/{key}"

    def _presign(self, _method, key, *_args, **_kw):
        return self.presign_get(key)

    async def copy(self, source, destination):
        if source not in self.keys:
            return None
        self.keys[destination] = self.keys[source]
        return {"size": self.keys[source]}


@pytest.fixture
async def isolated_media_db():
    from db import base

    previous = base._engine, base._session_factory
    engine = base.init_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(base.Base.metadata.create_all)
        yield
    finally:
        taxonomy.forget()
        await base.close_engine()
        base._engine, base._session_factory = previous


@pytest.fixture
async def scenario(monkeypatch, isolated_media_db):
    from core import oss
    from fastapi import HTTPException

    await get_test_config(monkeypatch)
    objects = FixtureObjects()
    monkeypatch.setattr(oss, "get_oss", lambda: objects)
    # In-memory fixture objects are single-shot videos, without a decodable object-store URL.
    async def no_internal_cuts(_asset):
        return []
    monkeypatch.setattr("light.media_source_cuts.detect", no_internal_cuts)
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_args, **_kw: None)
    prefix = uuid4().hex[:10]
    author, other, admin, other_admin = (f"{prefix}_{label}" for label in ("owner", "buyer", "admin", "reviewer"))
    scopes = {key: {"user_id": key, "workspace_id": f"ws_{key}", "ui_language": "zh-CN"}
              for key in (author, other, admin, other_admin)}
    stamp = datetime.now(timezone.utc)
    async with get_db_session() as db:
        for key in scopes:
            db.add(User(id=key, username=key, role="admin" if key in {admin, other_admin} else "user",
                        created_at=stamp, updated_at=stamp))
        await db.flush()
        for key in scopes:
            db.add(Workspace(id=scopes[key]["workspace_id"], name="Test", owner_user_id=key,
                             created_at=stamp, updated_at=stamp))
        await db.flush()
        for key in scopes:
            user = await db.get(User, key)
            user.default_workspace_id = scopes[key]["workspace_id"]

    def authenticate(request: Request):
        identity = scopes.get(request.headers.get("x-test-user"))
        if not identity:
            raise HTTPException(401)
        return identity

    def admin_only(request: Request):
        identity = authenticate(request)
        if identity["user_id"] not in {admin, other_admin}:
            raise HTTPException(403)
        return identity

    app = FastAPI()
    app.include_router(media_templates.router)
    app.include_router(light.router)
    app.include_router(admin_examples.router)
    app.dependency_overrides.update({get_current_user: authenticate, get_workspace: authenticate, live_admin: admin_only})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://openbox.test") as client:
        client.headers["X-Test-User"] = author
        yield SimpleNamespace(client=client, scopes=scopes, author=author, other=other,
                              admin=admin, other_admin=other_admin, objects=objects)


async def get_test_config(monkeypatch):
    from core.config import OpenBoxConfig
    from light import mode

    async def workspace_facts(*_):
        return {}
    monkeypatch.setattr(mode, "_workspace_facts", workspace_facts)
    monkeypatch.setattr(mode, "availability", lambda *_: "ok")
    monkeypatch.setattr("core.config.get_config", lambda: OpenBoxConfig())
    taxonomy.forget()


async def asset(scenario, session, mime, *, source="agent"):
    key = "asset_" + uuid4().hex
    stamp = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(FileAsset(id=key, user_id=session.user_id, workspace_id=session.workspace_id, session_id=session.id,
                         name="result.mp4" if mime.startswith("video") else "result.png", oss_key=key,
                         mime=mime, status="ready", source=source, size=40, created_at=stamp,
                         meta={"duration_sec": 25, "width": 1280, "height": 960} if mime.startswith("video/") else None))
    scenario.objects.keys[key] = 40
    return key


async def deliver(scenario, session, asset_id, mime, *, guided):
    stamp = datetime.now(timezone.utc)
    async with get_db_session() as db:
        row = await db.get(Session, session.id)
        run = row.light_production["run"] if guided else {}
        receipt = await db.get(AgentInboxItem, run["id"]) if guided else None
        user_msg = Message(id="message_" + uuid4().hex, session_id=row.id, user_id=row.user_id,
                           role="user", created_at=stamp)
        answer = Message(id="message_" + uuid4().hex, session_id=row.id, user_id=row.user_id,
                         role="assistant", parent_id=user_msg.id, created_at=stamp)
        db.add_all([user_msg, answer])
        await db.flush()
        db.add(Part(id="part_" + uuid4().hex, session_id=row.id, user_id=row.user_id, message_id=answer.id, type="file",
                    data={"asset_id": asset_id, "mime_type": mime, "relation": {"role": "final"}}, created_at=stamp))
        if not guided:
            db.add(Part(id="part_" + uuid4().hex, session_id=row.id, user_id=row.user_id, message_id=user_msg.id,
                        type="text", data={"origin": "human"}, created_at=stamp))
        if receipt:
            receipt.message_id, receipt.result_message_id, receipt.state = user_msg.id, answer.id, "settled"
            receipt.run_id, receipt.generation = "run_" + uuid4().hex, 1
            receipt.turn_id, receipt.step_id = "turn_" + uuid4().hex, "step"
            receipt.claim_token, receipt.claim_owner = "test-claim", "test-worker"
            receipt.claimed_at, receipt.settled_at = stamp, stamp
            row.status = "idle"
        if guided and mime.startswith("video/"):
            db.add(VideoJob(id="job_" + uuid4().hex, session_id=row.id, user_id=row.user_id, kind="compose",
                            status="completed", idempotency_key=run["job_prefix"] + ":final", output_asset_id=asset_id,
                            created_at=stamp, updated_at=stamp, completed_at=stamp))


@pytest.mark.parametrize(("client_action", "archive_before_render"), [
    ("prepare", False), ("render", False), ("render", True),
])
async def test_motion_catalog_and_guided_render_keep_source_private(
    scenario, monkeypatch, client_action, archive_before_render,
):
    from core.config import OpenBoxConfig
    from db.models.media_template import MediaTemplate
    from light.media_motion_spec import MOTION_OWNER_ID, MOTION_WORKSPACE_ID, MotionSpec

    provider_model = "Metaso-MiniMax-H3"
    config = OpenBoxConfig(
        provider={"motion_fixture": {"base_url": "https://provider.invalid", "api_key": "test-fixture"}},
        video_generation={"default_resolution": "768p", "models": [
            {"id": provider_model, "channel": "jusuanhub", "provider": "motion_fixture",
             "resolutions": ["768p", "1080p"]},
        ]},
    )
    monkeypatch.setattr("core.config.get_config", lambda: config)
    preview_key = "media-templates/motion/seed/sample.mp4"
    model = MotionSpec.model_validate({
        "segments": [{"whitebox_key": "media-templates/motion/seed/whitebox.mp4", "duration_sec": 15,
                      "aspect_ratio": "16:9", "action": "主角扛着物品逃跑"}],
        "skeleton": [{"key": "carried", "fact": "左肩扛物"}], "core": "带着宝贝被人追",
        "needs": {"hero_image": "required", "product_image": "optional"},
        "samples": [{"output_key": preview_key, "model": provider_model, "prompt": "主角扛着托盘逃跑",
                     "mapping": {"carried": "托盘"}}],
        "source": {"original_key": "media-templates/motion/seed/source.mp4", "whitebox_prompt": "仅供内部的转白模提示词"},
    })
    stamp = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(User(id=MOTION_OWNER_ID, username=MOTION_OWNER_ID, is_active=False, created_at=stamp, updated_at=stamp))
        await db.flush()
        db.add(Workspace(id=MOTION_WORKSPACE_ID, name="Platform", owner_user_id=MOTION_OWNER_ID,
                         created_at=stamp, updated_at=stamp))
    source = await create_session(user_id=MOTION_OWNER_ID, workspace_id=MOTION_WORKSPACE_ID, visibility="private")
    source_asset = await asset(scenario, source, "video/mp4")
    edition_id = "mt_demo_motion"
    async with get_db_session() as db:
        db.add(MediaTemplate(id="mf_demo_motion", owner_id=MOTION_OWNER_ID, workspace_id=MOTION_WORKSPACE_ID,
                             entry_id="video"))
        await db.flush()
        db.add(MediaTemplateEdition(id=edition_id, template_id="mf_demo_motion", version=1,
                                    source_session_id=source.id, source_asset_id=source_asset,
                                    title="追着宝贝跑", recipe="固定动作运镜，按商家经营内容改编人物和台词。",
                                    status="listed", scene="story", created_at=stamp,
                                    preview_key=preview_key, preview_mime="video/mp4", video_spec=model.video_spec(),
                                    motion_spec=model.model_dump(mode="json"), tags=["追逐"]))
    client = scenario.client
    headers = {"x-test-user": scenario.other}
    catalog = await client.get("/api/media-templates?entry_id=video", headers=headers)
    detail = await client.get(f"/api/media-templates/catalog/{edition_id}?entry_id=video", headers=headers)
    assert catalog.status_code == detail.status_code == 200
    card = next(item for item in catalog.json()["items"] if item["id"] == edition_id)
    assert card == detail.json()
    assert card["mode"] == "motion" and card["scope"] == "general" and card["duration_sec"] == 15
    assert card["needs"] == {"hero_image": "required", "product_image": "optional"}
    assert card["media_url"] == f"https://media.invalid/{preview_key}"
    assert (card["aspect_ratio"], card["has_dialogue"], card["handheld_shape"], card["tags"]) == ("16:9", False, None, ["追逐"])
    catalog_url = "/api/media-templates?entry_id=video"
    filtered = await client.get(catalog_url + "&mode=motion&has_dialogue=false&hero_image=required&tags=追逐", headers=headers)
    assert filtered.status_code == 200 and filtered.json()["items"] == [card]
    mismatch = await client.get(catalog_url + "&has_dialogue=true", headers=headers)
    assert mismatch.status_code == 200 and mismatch.json()["items"] == []
    assert (await client.get(catalog_url + "&aspect_ratio=8:1", headers=headers)).status_code == 422
    response = await client.post("/api/light/productions", headers=headers, json={"entry_id": "video"})
    form = response.json()
    url = f"/api/light/productions/{form['session_id']}"
    selected = await client.patch(url, headers=headers,
                                  json={"revision": form["revision"], "reference_example_id": edition_id})
    assert selected.status_code == 200, selected.text
    view = selected.json()
    assert view["template_mode"] == "motion" and view["template_duration_locked"] is True
    assert view["template_duration"] == 15 and view["template_aspect_ratio"] == "16:9"
    options, = view["video_tier_options"]
    assert options["model"] == provider_model and options["resolutions"] == ["768p", "1080p"]
    assert view["video_resolution"] == "768p" and view["script"] == ""
    refused = await client.patch(url, headers=headers, json={"revision": view["revision"], "video_duration": 8})
    assert refused.status_code == 409
    refused = await client.patch(url, headers=headers, json={"revision": view["revision"], "video_resolution": "720p"})
    assert refused.status_code == 409
    changed = await client.patch(url, headers=headers, json={"revision": view["revision"], "video_resolution": "1080p"})
    assert changed.status_code == 200, changed.text
    assert changed.json()["video_resolution"] == "1080p"
    async with get_db_session() as db:
        row = await db.get(Session, form["session_id"])
        pin = row.light_production["media_template"]
        assert pin["id"] == edition_id and pin["motion_spec"] == model.public_spec()
        row.light_production = {**row.light_production, "video_duration": 8,
                                "media_template": {**pin, "motion_spec": model.model_dump()},
                                "motion_adaptation": {"internal_state": "private-adaptation-check"}}
    restored = await client.get(url, headers=headers)
    assert restored.status_code == 200 and restored.json()["template_duration"] == 15
    if archive_before_render:
        admin = {"X-Test-User": scenario.admin}
        admin_url = f"/api/media-templates/admin/{edition_id}"
        assert (await client.delete(admin_url, headers=headers)).status_code == 403
        listed = await client.delete(admin_url, headers=admin)
        assert listed.status_code == 409 and listed.json()["detail"]["code"] == "MEDIA_TEMPLATE_DELETE_LISTED"
        unlisted = await client.post(f"{admin_url}/decision", headers=admin,
                                     json={"decision": "withdrawn", "reason": "fixture review"})
        assert unlisted.status_code == 200, unlisted.text
        snapshot = scenario.objects.keys.copy()
        assert (await client.delete(admin_url, headers=admin)).status_code == 204
        assert (await client.get(admin_url, headers=admin)).status_code == 404
        assert (await client.get(f"/api/media-templates/catalog/{edition_id}?entry_id=video",
                                 headers=headers)).status_code == 404
        assert scenario.objects.keys == snapshot
        listed_ids = {item["id"] for item in (await client.get(
            "/api/media-templates/admin?status=withdrawn", headers=admin,
        )).json()["items"]}
        assert edition_id not in listed_ids
    request = {"revision": changed.json()["revision"], "action": client_action, "request_id": uuid4().hex}
    started = await client.post(f"{url}/actions", headers=headers, json=request)
    assert started.status_code == 200, started.text
    repeated = await client.post(f"{url}/actions", headers=headers, json=request)
    assert repeated.status_code == 200, repeated.text
    async with get_db_session() as db:
        row = await db.get(Session, form["session_id"])
        queued, = (await db.scalars(select(AgentInboxItem).where(AgentInboxItem.session_id == row.id))).all()
        execution = row.light_production["run"]
        assert execution["action"] == queued.origin_ref["action"] == "render" and execution["id"] == queued.id
        assert execution.get("client_action", execution["action"]) == client_action
        assert row.video_model == queued.video_model == provider_model
        assert row.video_resolution == queued.video_resolution == "1080p"
        assert execution["target_duration"] == 15 and row.light_production["video_duration"] == 0
        assert row.light_production["media_template"] == pin
        assert "source.mp4" not in queued.prompt and "仅供内部的转白模提示词" not in queued.prompt
    for result in (catalog.text, detail.text, filtered.text, selected.text, restored.text, started.text, repeated.text, str(pin)):
        assert "source.mp4" not in result and "whitebox.mp4" not in result and "仅供内部的转白模提示词" not in result
        assert "private-adaptation-check" not in result
    # Apply the persisted state of this edition after a downgrade and re-upgrade.
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, edition_id)
        edition.status = "withdrawn"
        edition.motion_spec = None
        edition.tags = None
    archived = await client.get("/api/media-templates/admin?status=withdrawn", headers={"x-test-user": scenario.admin})
    assert archived.status_code == 200, archived.text
    assert any(row["id"] == edition_id and row["status"] == "withdrawn"
               for row in archived.json()["items"]) is not archive_before_render
    assert (await client.get(f"/api/media-templates/catalog/{edition_id}?entry_id=video", headers=headers)).status_code == 404


@pytest.mark.parametrize(("answer", "source_available", "expected_title", "entry"), (
    (SAVE_LABEL, True, "模板草稿已保存", "poster"),
    (SAVE_LABEL, True, "模板草稿已保存", "video"),
    (REMAKE_LABEL, True, "模板草稿已保存", "video"),
    (REPLACE_LABEL, True, "模板草稿已保存", "video"),
    (REVIEW_LABEL, True, "制作说明已确认", "poster"),
    (None, True, "模板待调整", "poster"),
    (SAVE_LABEL, False, "模板未保存", "poster"),
))
async def test_template_card_applies_the_exact_user_choice(scenario, answer, source_available, expected_title, entry):
    owner = scenario.author
    workspace = scenario.scopes[owner]["workspace_id"]
    pro = await create_session(user_id=owner, workspace_id=workspace, title="Professional")
    mime = "video/mp4" if entry == "video" else "image/png"
    original = await asset(scenario, pro, mime)
    await deliver(scenario, pro, original, mime, guided=False)
    draft = media_templates.library.Draft(entry_id=entry, asset_id=original, title="Approved template",
                                         recipe="Keep the composition and visual hierarchy; adapt to the new subject.")
    if answer in (REMAKE_LABEL, REPLACE_LABEL):
        from light.media_video_spec import VideoSpec
        draft = draft.model_copy(update={"video_spec": VideoSpec(mode="replace", shot_spans=[(0, 25)],
                                        replacement_shots=[1], requires_original_audio=True)})
    stamp = datetime.now(timezone.utc)
    mid, pid = ("message_" + uuid4().hex, "part_" + uuid4().hex)
    async with get_db_session() as db:
        db.add(Message(id=mid, session_id=pro.id, user_id=owner, role="assistant",
                       finish="waiting_input", created_at=stamp))
        await db.flush()
        db.add(Part(id=pid, message_id=mid, session_id=pro.id, user_id=owner, type="tool",
                    data={"id": pid, "tool": "media_template", "status": "running", "input": draft.model_dump()},
                    created_at=stamp))
    ctx = ToolContext(user_id=owner, workspace_id=workspace, session_id=pro.id, message_id=mid, part_id=pid)
    with pytest.raises(question.QuestionSuspended) as suspended:
        await execute(draft, ctx)
    assert (await scenario.client.get("/api/media-templates/mine")).json()["items"] == []
    pending, = await question.list_pending(owner)
    assert pending.id == suspended.value.request_id
    assert draft.recipe in pending.questions[0].question
    if entry == "video":
        assert "25 秒 · 4:3" in pending.questions[0].question
    assert pending.questions[0].requires_confirmation is True
    if not source_available:
        async with get_db_session() as db:
            (await db.get(FileAsset, original)).status = "pending"
    if answer is None:
        await question.reject(pending.id, owner)
    else:
        await question.reply(pending.id, [[answer]], owner)
        await question.reply(pending.id, [[answer]], owner)
    await apply_answers(pro.id, owner)
    await apply_answers(pro.id, owner)
    async with get_db_session() as db:
        result = (await db.get(Part, pid)).data
    assert result["title"] == expected_title
    items = (await scenario.client.get("/api/media-templates/mine")).json()["items"]
    if answer in (SAVE_LABEL, REMAKE_LABEL, REPLACE_LABEL) and source_available:
        saved, = items
        assert saved["id"] == result["metadata"]["edition_id"]
        assert saved["version"] == 1
        assert saved["status"] == "draft"
        assert saved["recipe"] == draft.recipe
        async with get_db_session() as db:
            edition = await db.get(MediaTemplateEdition, saved["id"])
            assert edition.source_asset_id == original
            if entry == "video":
                assert edition.video_spec["duration_sec"] == 25 and edition.video_spec["aspect_ratio"] == "4:3"
                assert edition.video_spec["mode"] == ("replace" if answer == REPLACE_LABEL else "remake")
                assert edition.video_spec["requires_original_audio"] == (answer == REPLACE_LABEL)
                assert edition.video_spec["replacement_shots"] == ([1] if answer == REPLACE_LABEL else None)
    else:
        assert items == []
        assert result["metadata"]["saved"] is False


async def test_save_reads_cuts_inside_a_flattened_export(scenario, monkeypatch, tmp_path):
    import shutil
    import subprocess

    from light import media_source_cuts

    if not shutil.which("ffmpeg"):
        pytest.skip("export cut detection requires ffmpeg")
    source_file = tmp_path / "source.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i",
                    "color=black:s=64x64:r=24:d=1[a];color=white:s=64x64:r=24:d=1[b];"
                    "color=gray:s=64x64:r=24:d=1[c];[a][b][c]concat=n=3:v=1:a=0",
                    "-c:v", "ffv1", str(source_file)], check=True)
    owner = scenario.author
    workspace = scenario.scopes[owner]["workspace_id"]
    pro = await create_session(user_id=owner, workspace_id=workspace, title="Approved cut")
    original = await asset(scenario, pro, "video/mp4")
    await deliver(scenario, pro, original, "video/mp4", guided=False)
    async def detect(selected):
        assert selected.id == original
        return await media_source_cuts.scan(str(source_file))
    monkeypatch.setattr(media_source_cuts, "detect", detect)
    stamp = datetime.now(timezone.utc)
    async with get_db_session() as db:
        selected = await db.get(FileAsset, original)
        selected.meta = {"duration_sec": 3, "width": 64, "height": 64}
        db.add(VideoJob(id=uuid4().hex, user_id=owner, session_id=pro.id, kind="compose",
                        idempotency_key="wrapper", status="completed", output_asset_id=original,
                        request_data={"timeline": {"shots": [{"asset": "oss://bucket/p1", "duration_sec": 2},
                                                              {"asset": "oss://bucket/p2", "duration_sec": 1}]}},
                        created_at=stamp, updated_at=stamp, completed_at=stamp))
    library = media_templates.library
    draft = library.Draft(entry_id="video", asset_id=original, title="Three shots",
                          recipe="Keep the two story sections and all three camera shots.",
                          video_spec={"duration_sec": 3, "shot_spans": [[0, 2], [2, 3]], "section_ends": [1, 2]})
    saved = await library.save(owner, workspace, pro.id, draft)
    assert (await library.save(owner, workspace, pro.id, draft))["id"] == saved["id"]
    trial = await library.start_trial(owner, workspace, saved["id"], "zh-CN")
    async with get_db_session() as db:
        row = await db.get(MediaTemplateEdition, saved["id"])
        assert row.video_spec["shot_spans"] == [[0, 1], [1, 2], [2, 3]]
        assert row.video_spec["section_ends"] == [2, 3]
        assert (await db.get(Session, trial["session_id"])).light_production["media_template"]["video_spec"] == row.video_spec


def test_cut_detection_preserves_transition_overlap():
    from light.media_source_cuts import split_spans

    assert split_spans([[0, 4], [3, 6]], [2, 3.01, 3.5, 4.01, 5]) == [
        [0, 2], [2, 4], [3, 5], [5, 6],
    ]


async def test_nested_composite_keeps_only_visible_cuts_at_the_parent_speed(scenario, monkeypatch):
    from light import media_source_cuts
    from video.timeline import Timeline

    owner = scenario.author
    pro = await create_session(user_id=owner, workspace_id=scenario.scopes[owner]["workspace_id"], title="Nested edit")
    inner_id = await asset(scenario, pro, "video/mp4")
    outer_id = await asset(scenario, pro, "video/mp4")
    monkeypatch.setattr(media_source_cuts, "get_oss", lambda: SimpleNamespace(bucket="clips"))
    stamp = datetime.now(timezone.utc)
    async with get_db_session() as db:
        inner = await db.get(FileAsset, inner_id)
        outer = await db.get(FileAsset, outer_id)
        db.add(VideoJob(id=uuid4().hex, user_id=owner, session_id=pro.id, kind="compose",
                        idempotency_key="inner", status="completed", output_asset_id=inner_id,
                        request_data={"timeline": {"shots": [
                            {"asset": "a", "duration_sec": 4, "transition_out": {"type": "fade", "seconds": 1}},
                            {"asset": "b", "duration_sec": 5}, {"asset": "trimmed-away", "duration_sec": 3}]}},
                        created_at=stamp, updated_at=stamp, completed_at=stamp))
        await db.flush()
        timeline = Timeline.model_validate({"shots": [
            {"asset": "oss://clips/" + inner.oss_key, "in_sec": 2, "duration_sec": 4, "speed": 2},
            {"asset": "ending", "duration_sec": 1}]})
        assert await media_source_cuts.edit_spans(db, outer, timeline) == [[0, 1], [0.5, 2], [2, 3]]


async def test_unreadable_final_does_not_save_an_empty_shot_list(scenario, monkeypatch):
    owner = scenario.author
    workspace = scenario.scopes[owner]["workspace_id"]
    pro = await create_session(user_id=owner, workspace_id=workspace, title="Unavailable export")
    original = await asset(scenario, pro, "video/mp4")
    await deliver(scenario, pro, original, "video/mp4", guided=False)
    async def unavailable(_asset):
        raise ValueError("decoder could not read the frames")
    monkeypatch.setattr("light.media_source_cuts.detect", unavailable)
    library = media_templates.library
    draft = library.Draft(entry_id="video", asset_id=original, title="Unreadable final",
                          recipe="Follow the sequence in the selected finished video.")
    with pytest.raises(production.LightError) as refused:
        await library.save(owner, workspace, pro.id, draft)
    assert refused.value.code == "MEDIA_TEMPLATE_SOURCE_CUTS"
    assert (await scenario.client.get("/api/media-templates/mine")).json()["items"] == []


async def test_legacy_shot_list_and_conflicting_delivery_specs(scenario):
    from light import media_video_spec

    owner = scenario.author
    pro = await create_session(user_id=owner, workspace_id=scenario.scopes[owner]["workspace_id"], title="Banquet")
    original = await asset(scenario, pro, "video/mp4")
    times = [0, 4, 7, 15, 18, 20, 22, 25, 27, 30, 33, 36, 39, 43]
    shots = [f"第 {i} 镜 {start}–{end} 秒｜按原切点。" for i, (start, end) in enumerate(zip(times, times[1:]), 1)]
    recipe = "复用时交付 43 秒横屏（16:9），8 段 13 镜。\n" + "\n".join(shots)
    async with get_db_session() as db:
        source = await db.get(FileAsset, original)
        spec = await media_video_spec.resolve(db, source, recipe, None)
        media_video_spec.check_inputs(spec, [], None)
        assert spec["duration_sec"] == 25 and spec["aspect_ratio"] == "4:3"
        assert spec["shot_spans"] == []
        source.meta = None
        spec = await media_video_spec.resolve(db, source, recipe, None)
        assert spec["duration_sec"] == 43 and spec["aspect_ratio"] == "16:9"
        assert spec["shot_spans"] == [list(pair) for pair in zip(times, times[1:])]
        unknown = await media_video_spec.resolve(db, source, "镜头 1 拍 15 秒，最后交给剪辑。", None)
        assert unknown["duration_sec"] is None
        with pytest.raises(production.LightError) as missing:
            media_video_spec.check_inputs(unknown, [], None)
        assert missing.value.code == "MEDIA_TEMPLATE_DURATION_MISSING"


@pytest.mark.parametrize("keep", [False, True])
async def test_old_trial_restores_spec_and_preserves_script_until_owner_decides(scenario, keep):
    owner = scenario.author
    workspace = scenario.scopes[owner]["workspace_id"]
    pro = await create_session(user_id=owner, workspace_id=workspace, title="Hotel")
    original = await asset(scenario, pro, "video/mp4")
    await deliver(scenario, pro, original, "video/mp4", guided=False)
    library = media_templates.library
    draft = library.Draft(entry_id="video", asset_id=original, title="Hotel scene",
                          recipe="只交付 25 秒、4:3 横屏。先做两段对戏，保留递房卡的反转。")
    edition = await library.save(owner, workspace, pro.id, draft)
    trial = await library.start_trial(owner, workspace, edition["id"], "zh-CN")
    assert trial["template_duration"] == 25 and trial["template_duration_locked"]
    url = "/api/light/productions/" + trial["session_id"]
    async with get_db_session() as db:
        record = await db.get(MediaTemplateEdition, edition["id"])
        record.video_spec = None
        row = await db.get(Session, trial["session_id"])
        form = row.light_production.copy()
        form["media_template"] = {k: v for k, v in form["media_template"].items() if k != "video_spec"}
        form.update(script="Keep my revised ending", run={"action": "prepare", "id": "old", "target_duration": 15,
                                                        "revision": form["revision"]})
        row.light_production = form
    if keep:
        from scripts.repair_media_template_specs import repair

        async with get_db_session() as db:
            planned = await repair(db)
            assert planned["editions_to_update"] == planned["sessions_to_update"] == 1
            assert (await db.get(MediaTemplateEdition, edition["id"])).video_spec is None
            assert await repair(db, apply=True) == planned
        async with get_db_session() as db:
            assert (await repair(db, apply=True))["users_to_update"] == 0
            stored = (await db.get(Session, trial["session_id"])).light_production
            assert stored["run"]["target_duration"] == 15 and stored["script"] == "Keep my revised ending"
            import hashlib

            edition_row = await db.get(MediaTemplateEdition, edition["id"])
            before = edition_row.video_spec
            reviewed = [{"id": edition_row.id, "recipe_sha256": hashlib.sha256(edition_row.recipe.encode()).hexdigest(),
                         "before": before, "after": {**before, "shot_spans": [[0, 11], [11, 22], [22, 25]]}}]
            assert (await repair(db, apply=True, reviewed=reviewed))["sessions_to_update"] == 1
            assert (await repair(db, apply=True, reviewed=reviewed))["users_to_update"] == 0
            with pytest.raises(ValueError, match="Recipe changed"):
                await repair(db, apply=True, reviewed=[{**reviewed[0], "recipe_sha256": "invalid"}])
    client = scenario.client
    view = (await client.get(url)).json()
    assert (view["duration_source"], view["template_aspect_ratio"], view["template_script_review"]) == ("template", "4:3", True)
    action = {"action": "render", "request_id": uuid4().hex, "revision": view["revision"]}
    rejected = await client.post(url + "/actions", json=action)
    assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "MEDIA_TEMPLATE_REVIEW_SCRIPT"
    assert (await client.get(url)).json()["script"] == "Keep my revised ending"
    action.update(action="render" if keep else "prepare", keep_template_script=keep)
    accepted = await client.post(url + "/actions", json=action)
    assert accepted.status_code == 200, accepted.text
    assert (await client.post(url + "/actions", json=action)).status_code == 200
    async with get_db_session() as db:
        row = await db.get(Session, trial["session_id"])
        assert row.light_production["run"]["target_duration"] == 25
        assert bool((await db.get(MediaTemplateEdition, edition["id"])).video_spec) == keep
        prompt = production.forms.turn_instruction(row, action["action"])
        assert "自由生成" not in prompt and "one vertical MP4" not in prompt
        assert "Keep my revised ending" in prompt and "4:3" in prompt


@pytest.mark.parametrize("action_name", ["prepare", "render"])
async def test_repaired_legacy_product_trial_accepts_own_photo(scenario, action_name):
    import hashlib
    from light.media_video_spec import as_remake
    from scripts.repair_media_template_specs import repair

    owner = scenario.author
    workspace = scenario.scopes[owner]["workspace_id"]
    pro = await create_session(user_id=owner, workspace_id=workspace, title="Product")
    sample = await asset(scenario, pro, "video/mp4")
    await deliver(scenario, pro, sample, "video/mp4", guided=False)
    library = media_templates.library
    recipe = "原片换品：保留原片人物画面和剧情，只替换手中的商品和名称。"
    edition = await library.save(owner, workspace, pro.id, library.Draft(
        entry_id="video", asset_id=sample, title="Product remake", recipe=recipe))
    async with get_db_session() as db:
        row = await db.get(MediaTemplateEdition, edition["id"])
        fixed = row.video_spec
        assert fixed["mode"] == "remake"
        old = {**fixed, "mode": "replace", "requires_original_audio": True}
        row.video_spec = old
    trial = await library.start_trial(owner, workspace, edition["id"], "zh-CN")
    url = "/api/light/productions/" + trial["session_id"]
    photo = await asset(scenario, pro, "image/jpeg", source="user")
    changed = await scenario.client.patch(url, json={"revision": trial["revision"], "asset_ids": [photo],
                                                     "shop": "Test shop", "script": "保留剧情和对白，只换商品。"})
    assert changed.status_code == 200, changed.text
    review = [{"id": edition["id"], "recipe_sha256": hashlib.sha256(recipe.encode()).hexdigest(),
               "correction": "remake_mode", "before": old, "after": as_remake(old)}]
    async with get_db_session() as db:
        with pytest.raises(ValueError, match="Mode review"):
            await repair(db, reviewed=[{**review[0], "after": {**fixed, "duration_sec": 15}}])
        planned = await repair(db, reviewed=review)
        assert planned["editions_to_update"] == planned["sessions_to_update"] == 1
        assert await repair(db, reviewed=review, apply=True) == planned
        assert (await repair(db, reviewed=review, apply=True))["users_to_update"] == 0
    view = (await scenario.client.get(url)).json()
    assert not view["template_requires_original"] and view["materials"][0]["id"] == photo
    accepted = await scenario.client.post(url + "/actions", json={"revision": view["revision"], "action": action_name,
                                                                  "request_id": uuid4().hex})
    assert accepted.status_code == 200, accepted.text
    async with get_db_session() as db:
        row = await db.get(Session, trial["session_id"])
        assert row.light_production["run"]["template_video_spec"] == fixed
        if action_name == "render":
            assert "action=check_copy" in production.forms.turn_instruction(row, action_name)
            row.light_production["run"]["copy_fit"] = "ready"
        assert "Recreate the shots with this user's materials" in production.forms.turn_instruction(row, action_name)


async def test_replace_product_checks_original_before_admitting_a_turn(scenario):
    owner = scenario.author
    workspace = scenario.scopes[owner]["workspace_id"]
    pro = await create_session(user_id=owner, workspace_id=workspace, title="Counter scene")
    original = await asset(scenario, pro, "video/mp4")
    await deliver(scenario, pro, original, "video/mp4", guided=False)
    library = media_templates.library
    async with get_db_session() as db:
        source = await db.get(FileAsset, original)
        source.meta = {"duration_sec": 28.928, "width": 524, "height": 862}
    draft = library.Draft(entry_id="video", asset_id=original, title="Replace product",
                          recipe="Keep the two speakers and replace the product only.",
                          video_spec={"mode": "replace", "duration_sec": 28.928, "aspect_ratio": "262:431",
                                      "shot_spans": [[0, 12], [12, 28.928]], "replacement_shots": [2],
                                      "requires_original_audio": True})
    edition = await library.save(owner, workspace, pro.id, draft)
    trial = await library.start_trial(owner, workspace, edition["id"], "zh-CN")
    assert trial["template_duration"] == 28.928 and trial["template_requires_original"]
    url = "/api/light/productions/" + trial["session_id"]
    async with get_db_session() as db:
        row = await db.get(Session, trial["session_id"])
    image = await asset(scenario, row, "image/png", source="user")
    client = scenario.client
    saved = (await client.patch(url, json={"revision": trial["revision"], "asset_ids": [image],
                                           "script": "Replace the drink"})).json()
    for step in ("prepare", "render"):
        refusal = await client.post(url + "/actions", json={"revision": saved["revision"], "action": step,
                                                            "request_id": uuid4().hex})
        assert refusal.status_code == 409 and refusal.json()["detail"]["code"] == "MEDIA_TEMPLATE_SOURCE_REQUIRED"
    async with get_db_session() as db:
        assert not await db.scalar(select(AgentInboxItem.id).where(AgentInboxItem.session_id == row.id))
    saved = (await client.patch(url, json={"revision": saved["revision"], "asset_ids": [image, original]})).json()
    async with get_db_session() as db:
        source = await db.get(FileAsset, original)
        source.meta = {**source.meta, "has_audio": False}
    action = {"revision": saved["revision"], "action": "render", "request_id": uuid4().hex}
    silent = await client.post(url + "/actions", json=action)
    assert silent.status_code == 409 and silent.json()["detail"]["code"] == "MEDIA_TEMPLATE_AUDIO_REQUIRED"
    async with get_db_session() as db:
        source = await db.get(FileAsset, original)
        source.meta = {**source.meta, "has_audio": True}
    accepted = await client.post(url + "/actions", json=action)
    assert accepted.status_code == 200, accepted.text
    async with get_db_session() as db:
        row = await db.get(Session, trial["session_id"])
        spec = row.light_production["run"]["template_video_spec"]
        assert spec["original_asset_id"] == original and spec["replacement_shots"] == [2]
        assert "directly from that original" in production.forms.turn_instruction(row, "render")
        assert original not in str((await db.get(MediaTemplateEdition, edition["id"])).video_spec)


async def render_admin_trial(scenario, review, task, entry, mime):
    client = scenario.client
    admin = {"X-Test-User": scenario.admin}
    session_id = task["session_id"]
    url = f"/api/light/productions/{session_id}"
    async with get_db_session() as db:
        row = await db.get(Session, session_id)
    assert row.user_id == scenario.admin
    assert row.workspace_id == scenario.scopes[scenario.admin]["workspace_id"]
    material = await asset(scenario, row, "video/mp4" if entry == "footage_edit" else "image/png", source="user")
    fields = {"revision": task["revision"], "shop": "Reviewer shop", "asset_ids": [material]}
    fields.update({"video": {"script": "Test a different product"}, "footage_edit": {},
                   "menu": {"dishes": [{"name": "Reviewer noodles", "price": "7"}]},
                   "poster": {"poster_title": "Reviewer poster"}}[entry])
    edited = await client.patch(url, json=fields, headers=admin)
    assert edited.status_code == 200, edited.text
    render = await client.post(url + "/actions", headers=admin, json={
        "revision": edited.json()["revision"], "action": "render", "request_id": uuid4().hex,
    })
    assert render.status_code == 200, render.text
    assert (await client.post(review + "/decision", headers=admin, json={
        "decision": "listed", "admin_trial_session_id": session_id,
    })).status_code == 409
    output = await asset(scenario, row, mime)
    await deliver(scenario, row, output, mime, guided=True)
    return {"session_id": session_id, "output_asset_id": output}


async def test_retired_soda_template_is_hidden_but_saved_production_can_continue(scenario):
    client = scenario.client
    retired_id = "mtb_soda_story"
    other_id = "mtb_product_story"
    for url, headers in (
        ("/api/media-templates?entry_id=video&scene=story", None),
        ("/api/media-templates/admin?entry_id=video&scene=story", {"X-Test-User": scenario.admin}),
    ):
        response = await client.get(url, headers=headers)
        assert response.status_code == 200
        ids = {card["id"] for card in response.json()["items"]}
        assert retired_id not in ids and other_id in ids
    for kind in ("cover", "video"):
        assert (await client.get(f"/api/media-templates/sample/soda_story/{kind}")).status_code == 404

    form = (await client.post("/api/light/productions", json={"entry_id": "video"})).json()
    url = f"/api/light/productions/{form['session_id']}"
    choice = {"revision": form["revision"], "reference_example_id": retired_id}
    rejected = await client.patch(url, json=choice)
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "LIGHT_PRODUCTION_TEMPLATE_RETIRED"
    assert (await client.patch(url, json={"revision": form["revision"], "template": "soda_story"})).status_code == 409

    async with get_db_session() as db:
        session = await db.get(Session, form["session_id"])
        session.light_example_id = retired_id
        session.light_production = {**session.light_production, "template": "soda_story"}
    saved = await client.get(url)
    assert saved.status_code == 200
    assert saved.json()["reference_example_title"] == "苏打水广告"
    edited = await client.patch(url, json={**choice, "shop": "Continue the saved draft"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["reference_example_id"] == retired_id


@pytest.mark.parametrize(("entry", "scene", "mime"), (
    ("video", "story", "video/mp4"), ("footage_edit", "daily", "video/mp4"),
    ("menu", "menu_red", "image/png"), ("poster", "opening", "image/png"),
))
async def test_create_trial_review_and_reuse(scenario, entry, scene, mime):
    client = scenario.client
    scope = scenario.scopes[scenario.author]
    pro = await create_session(user_id=scenario.author, workspace_id=scope["workspace_id"], title="Professional")
    original = await asset(scenario, pro, mime)
    await deliver(scenario, pro, original, mime, guided=False)
    draft = media_templates.library.Draft(entry_id=entry, asset_id=original, title="Reusable structure",
                                         recipe="Keep the composition and visual hierarchy; adapt to current assets.")
    result = await media_templates.library.save(pro.user_id, pro.workspace_id, pro.id, draft)
    edition_id = result["id"]
    edition = f"/api/media-templates/{edition_id}"
    catalog = f"/api/media-templates?entry_id={entry}&scene={scene}"
    admin = {"X-Test-User": scenario.admin}
    other = {"X-Test-User": scenario.other}
    assert edition_id not in (await client.get(catalog, headers=other)).text
    assert (await client.get("/api/media-templates/admin")).status_code == 403
    assert (await client.post(edition + "/trial", headers=other)).status_code == 404
    response = await client.post(edition + "/trial")
    assert response.status_code == 201, response.text
    form = response.json()
    session_id = form["session_id"]
    url = f"/api/light/productions/{session_id}"
    assert form["reference_example_id"] == edition_id
    assert "recipe" not in form
    response = await client.patch(url, json={"revision": form["revision"], "reference_example_id": ""})
    assert response.status_code == 409
    confirmation = {"session_id": session_id, "output_asset_id": original}
    assert (await client.post(edition + "/confirm", json=confirmation)).status_code == 409
    trial = await production.get(pro.user_id, pro.workspace_id, session_id)
    async with get_db_session() as db:
        row = await db.get(Session, session_id)
    material = await asset(scenario, row, "image/png" if entry != "footage_edit" else "video/mp4", source="user")
    fields = {"revision": trial["revision"], "shop": "New shop", "asset_ids": [material]}
    fields.update({"video": {"script": "Sell a different product"}, "footage_edit": {},
                   "menu": {"dishes": [{"name": "Fresh noodles", "price": "5"}]},
                   "poster": {"poster_title": "New poster headline"}}[entry])
    response = await client.patch(url, json=fields)
    assert response.status_code == 200, response.text
    revision = response.json()["revision"]
    response = await client.post(url + "/actions", json={"revision": revision, "action": "render", "request_id": uuid4().hex})
    assert response.status_code == 200, response.text
    async with get_db_session() as db:
        row = await db.get(Session, session_id)
    assert draft.recipe in production.forms.turn_instruction(row, "render")
    output = await asset(scenario, row, mime)
    await deliver(scenario, row, output, mime, guided=True)
    if entry == "video":
        recut = await asset(scenario, row, mime)
        await deliver(scenario, row, recut, mime, guided=False)
        stamp = datetime.now(timezone.utc)
        async with get_db_session() as db:
            db.add(VideoJob(id=f"job_{uuid4().hex}", session_id=session_id, user_id=row.user_id,
                            kind="compose", status="completed", idempotency_key=f"edit:{output}:recut",
                            output_asset_id=recut, created_at=stamp, updated_at=stamp, completed_at=stamp,
                            request_data={"timeline": {"shots": [{"asset": output}]}}))
        assert recut in await current_result_context(row)
        stale = await client.post(edition + "/confirm", json={"session_id": session_id, "output_asset_id": recut})
        assert stale.status_code == 409
    displayed = await client.get(url)
    assert displayed.status_code == 200 and displayed.json()["status"] == "completed", displayed.text
    assert displayed.json()["output"]["id"] == output
    confirmation["output_asset_id"] = displayed.json()["output"]["id"]
    submission = {"session_id": session_id, "scene": scene, "share_finished_preview": True}
    assert (await client.post(edition + "/submit", json=submission)).status_code == 409
    confirmed = await client.post(edition + "/confirm", json=confirmation)
    assert confirmed.status_code == 200, confirmed.text
    wrong = await client.post(edition + "/submit", json={**submission, "scene": "does_not_exist"})
    assert wrong.status_code == 422, wrong.text
    wrong = await client.post(edition + "/submit", json={**submission, "industries": ["does_not_exist"]})
    assert wrong.status_code == 422, wrong.text
    pending = await client.post(edition + "/submit", json=submission)
    assert pending.status_code == 200 and pending.json()["status"] == "pending", pending.text
    assert pending.json()["industries"] == [] and pending.json()["industry_labels"] == []
    assert (await client.post(edition + "/submit", json=submission)).json()["status"] == "pending"
    assert edition_id not in (await client.get(catalog, headers=other)).text
    queue = await client.get("/api/media-templates/admin?status=pending", headers=admin)
    assert queue.status_code == 200 and edition_id in queue.text, queue.text
    review = f"/api/media-templates/admin/{edition_id}"
    evidence = await client.get(review, headers=admin)
    assert evidence.status_code == 200, evidence.text
    assert evidence.json()["input"]["shop"] == "New shop"
    assert material in evidence.json()["materials"][0]["media_url"]
    assert output in evidence.json()["trial_result"]["media_url"]
    assert "/preview." in evidence.json()["original"]["media_url"]
    assert (await client.post(review + "/decision", json={"decision": "rejected", "reason": ""}, headers=admin)).status_code == 422
    assert (await client.post(review + "/decision", headers=admin, json={
        "decision": "listed", "admin_trial_session_id": session_id,
    })).status_code == 409
    started = await client.post(review + "/trial", headers=admin)
    assert started.status_code == 201, started.text
    assert started.json()["reference_example_id"] == edition_id
    admin_proof = await render_admin_trial(scenario, review, started.json(), entry, mime)
    assert (await client.post(review + "/confirm", json=admin_proof, headers=admin)).status_code == 200
    assert (await client.get(review, headers=admin)).json()["status"] == "pending"
    approved = await client.post(review + "/decision", headers=admin, json={
        "decision": "listed", "admin_trial_session_id": admin_proof["session_id"],
    })
    assert approved.status_code == 200, approved.text
    shelf = await client.get(catalog, headers=other)
    published = next(item for item in shelf.json()["items"] if item["id"] == edition_id)
    assert "recipe" not in published and "owner_id" not in published
    assert output not in shelf.text
    buyer = await client.post("/api/light/productions", json={"entry_id": entry}, headers=other)
    assert buyer.status_code == 201, buyer.text
    form = buyer.json()
    selected = await client.patch(f"/api/light/productions/{form['session_id']}", headers=other,
                                  json={"revision": form["revision"], "reference_example_id": edition_id})
    assert selected.status_code == 200 and selected.json()["reference_example_id"] == edition_id, selected.text
    revision = await media_templates.library.save(pro.user_id, pro.workspace_id, pro.id,
        draft.model_copy(update={"recipe": "Different reusable structure for the new revision.",
                                 "revises_edition_id": edition_id}),
    )
    new_id = revision["id"]
    assert new_id != edition_id
    assert (await client.post(f"/api/media-templates/{new_id}/confirm", json=confirmation)).status_code == 404
    assert edition_id in (await client.get(catalog, headers=other)).text
    async with get_db_session() as db:
        kinds = (await db.scalars(select(Notification.kind).where(
            Notification.source_key.endswith(edition_id),
        ))).all()
        assert set(kinds) == {"media_template_pending", "media_template_review"}


async def test_direct_submission_requires_the_current_reviewers_confirmed_trial(scenario):
    client = scenario.client
    admin = {"X-Test-User": scenario.admin}
    second_admin = {"X-Test-User": scenario.other_admin}
    scope = scenario.scopes[scenario.author]
    pro = await create_session(user_id=scenario.author, workspace_id=scope["workspace_id"], title="Professional")
    original = await asset(scenario, pro, "image/png")
    await deliver(scenario, pro, original, "image/png", guided=False)
    draft = media_templates.library.Draft(entry_id="poster", asset_id=original, title="Direct poster",
                                         recipe="Keep the composition hierarchy while adapting the main content.")
    edition = await media_templates.library.save(pro.user_id, pro.workspace_id, pro.id, draft)
    edition_id = edition["id"]
    author_url = f"/api/media-templates/{edition_id}"
    review = f"/api/media-templates/admin/{edition_id}"
    assert (await client.post(review + "/trial", headers=admin)).status_code == 404
    assert (await client.post(review + "/trial")).status_code == 403
    assert (await client.post(author_url + "/trial")).status_code == 201
    assert (await client.post(author_url + "/submit", json={"scene": "opening"})).status_code == 422
    submission = {"scene": "opening", "share_finished_preview": True}
    assert (await client.post(author_url + "/submit", json={**submission, "scene": "invalid"})).status_code == 422
    sent = await client.post(author_url + "/submit", json=submission)
    assert sent.status_code == 200 and sent.json()["status"] == "pending", sent.text
    assert (await client.post(author_url + "/submit", json=submission)).status_code == 200
    detail = (await client.get(review, headers=admin)).json()
    assert detail["original"]["media_url"] and detail["trial_session_id"] is None
    assert detail["input"] is None and detail["materials"] == [] and detail["trial_result"] is None
    assert detail["admin_trial"] is None

    trial = await client.post(review + "/trial", headers=admin)
    assert trial.status_code == 201, trial.text
    proof = await render_admin_trial(scenario, review, trial.json(), "poster", "image/png")
    decision = {"decision": "listed", "admin_trial_session_id": proof["session_id"]}
    assert (await client.post(review + "/decision", headers=admin, json=decision)).status_code == 409
    assert (await client.post(review + "/confirm", headers=second_admin, json=proof)).status_code == 409
    assert (await client.post(review + "/confirm", headers=admin, json={**proof, "output_asset_id": original})).status_code == 409
    confirmed = await client.post(review + "/confirm", headers=admin, json=proof)
    assert confirmed.status_code == 200, confirmed.text
    assert (await client.get(review, headers=second_admin)).json()["admin_trial"] is None
    assert (await client.post(review + "/decision", headers=second_admin, json=decision)).status_code == 409
    detail = (await client.get(review, headers=admin)).json()
    assert detail["status"] == "pending" and detail["admin_trial"]["confirmed"] is True
    assert (await client.get("/api/media-templates?entry_id=poster")).json()["items"] == []

    second = await media_templates.library.save(pro.user_id, pro.workspace_id, pro.id,
                                                draft.model_copy(update={"title": "Another poster"}))
    second_url = f"/api/media-templates/{second['id']}"
    assert (await client.post(second_url + "/submit", json=submission)).status_code == 200
    second_review = f"/api/media-templates/admin/{second['id']}"
    assert (await client.post(second_review + "/decision", headers=admin, json=decision)).status_code == 409
    assert (await client.post(second_review + "/decision", headers=admin, json={
        "decision": "rejected", "reason": "Needs changes",
    })).status_code == 200

    listed = await client.post(review + "/decision", headers=admin, json=decision)
    assert listed.status_code == 200 and listed.json()["status"] == "listed", listed.text
    async with get_db_session() as db:
        record = await db.scalar(select(MediaTemplateReview).where(MediaTemplateReview.edition_id == edition_id))
        assert record.trial_session_id is None and record.admin_trial_session_id == proof["session_id"]


async def test_rejected_version_reopens_as_a_draft_that_can_be_tried_and_submitted(scenario):
    client = scenario.client
    admin = {"X-Test-User": scenario.admin}
    other = {"X-Test-User": scenario.other}
    scope = scenario.scopes[scenario.author]
    pro = await create_session(user_id=scenario.author, workspace_id=scope["workspace_id"], title="Professional")
    original = await asset(scenario, pro, "image/png")
    await deliver(scenario, pro, original, "image/png", guided=False)
    draft = media_templates.library.Draft(entry_id="poster", asset_id=original, title="Returned poster",
                                         recipe="Keep the composition hierarchy while adapting the main content.")
    first = await media_templates.library.save(pro.user_id, pro.workspace_id, pro.id, draft)
    url = f"/api/media-templates/{first['id']}"
    submission = {"scene": "opening", "share_finished_preview": True}
    assert (await client.post(url + "/reopen")).status_code == 409
    assert (await client.post(url + "/submit", json=submission)).status_code == 200
    assert (await client.post(url + "/reopen")).status_code == 409
    rejected = await client.post(f"/api/media-templates/admin/{first['id']}/decision", headers=admin,
                                 json={"decision": "rejected", "reason": "Check the trial price"})
    assert rejected.status_code == 200, rejected.text

    mine = {row["id"]: row for row in (await client.get("/api/media-templates/mine")).json()["items"]}
    assert mine[first["id"]]["can_reopen"] is True and mine[first["id"]]["can_trial"] is False
    assert (await client.post(url + "/trial")).status_code == 409
    assert (await client.post(url + "/reopen", headers=other)).status_code == 404
    opened = await client.post(url + "/reopen")
    assert opened.status_code == 201, opened.text
    second = opened.json()
    assert second["id"] != first["id"] and second["status"] == "draft" and second["version"] == 2
    assert second["recipe"] == draft.recipe and second["family_id"] == first["family_id"]
    assert (await client.post(url + "/reopen")).json()["id"] == second["id"]

    mine = {row["id"]: row for row in (await client.get("/api/media-templates/mine")).json()["items"]}
    assert mine[first["id"]]["can_reopen"] is False and mine[first["id"]]["reason"] == "Check the trial price"
    assert mine[second["id"]]["can_trial"] is True and mine[second["id"]]["can_reopen"] is False
    again = f"/api/media-templates/{second['id']}"
    assert (await client.post(again + "/trial")).status_code == 201
    sent = await client.post(again + "/submit", json=submission)
    assert sent.status_code == 200 and sent.json()["status"] == "pending", sent.text
    assert (await client.post(f"/api/media-templates/admin/{second['id']}/decision", headers=admin,
                              json={"decision": "rejected", "reason": "Still wrong"})).status_code == 200

    # An unchanged recipe saved from the conversation also continues as a new draft.
    third = await media_templates.library.save(pro.user_id, pro.workspace_id, pro.id,
                                               draft.model_copy(update={"revises_edition_id": second["id"]}))
    assert third["id"] != second["id"] and third["status"] == "draft" and third["version"] == 3
    retry = await media_templates.library.save(pro.user_id, pro.workspace_id, pro.id,
                                               draft.model_copy(update={"revises_edition_id": second["id"]}))
    assert retry["id"] == third["id"]


async def test_historical_examples_remain_classified_and_selectable(scenario):
    example_id = "legacy_" + uuid4().hex
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(LightExample(id=example_id, title="Historical poster", entry_id="poster", industry="food",
                            scene="opening", status="active", outputs=[{"oss_key": "legacy/poster.png", "mime": "image/png"}],
                            created_at=now, updated_at=now))
        await db.flush()
        db.add(MediaTemplateImport(id=example_id, example_id=example_id))
    client = scenario.client
    response = await client.get("/api/media-templates?entry_id=poster&scene=opening")
    assert response.status_code == 200
    assert example_id in response.text
    response = await client.get("/api/media-templates?entry_id=menu")
    assert example_id not in response.text


async def test_admin_can_create_children_for_all_entries(scenario):
    client = scenario.client
    admin = {"X-Test-User": scenario.admin}
    original = (await client.get("/api/admin/examples/taxonomy", headers=admin)).json()
    assert "entries" in original
    scenes = {
        entry["id"]: [*entry["scenes"], {"label": f"Custom {index}"}]
        for index, entry in enumerate(original["entries"], start=1)
    }
    body = {"scenes": scenes, "industries": original["industries"]}
    assert (await client.put("/api/admin/examples/taxonomy", json=body)).status_code == 403
    saved = await client.put("/api/admin/examples/taxonomy", json=body, headers=admin)
    assert saved.status_code == 200, saved.text
    public = (await client.get("/api/media-templates/categories")).json()
    additions = [{scene["id"] for scene in entry["scenes"] if scene["label"].startswith("Custom ")}
                 for entry in public["entries"]]
    assert len(additions) == 4 and all(len(ids) == 1 for ids in additions)
    reset = {"scenes": {entry["id"]: entry["scenes"] for entry in original["entries"]},
             "industries": original["industries"]}
    assert (await client.put("/api/admin/examples/taxonomy", json=reset, headers=admin)).status_code == 200


@pytest.mark.parametrize("decision", ["apply", "dismiss"])
async def test_source_timeline_and_editable_copy_review(scenario, decision):
    from light.media_video_spec import retime
    from tool.light_production_form import SpokenWindow
    from tool.tool import ToolContext
    from tool.video_compose import _require_target_duration
    from video.timeline import Timeline

    owner = scenario.author
    workspace = scenario.scopes[owner]["workspace_id"]
    pro = await create_session(user_id=owner, workspace_id=workspace, title="Selected final cut")
    original = await asset(scenario, pro, "video/mp4")
    await deliver(scenario, pro, original, "video/mp4", guided=False)
    now = datetime.now(timezone.utc)
    timeline = {"canvas": {"width": 720, "height": 1280}, "shots": [
        {"asset": "oss://bucket/one.mp4", "duration_sec": 17.4},
        {"asset": "oss://bucket/two.mp4", "duration_sec": 6.2},
    ]}
    async with get_db_session() as db:
        source = await db.get(FileAsset, original)
        source.meta = {"duration_sec": 23.6, "width": 720, "height": 1280}
        db.add(VideoJob(id="job_" + uuid4().hex, user_id=owner, session_id=pro.id, kind="compose",
                        status="completed", idempotency_key="final", output_asset_id=original, request_data={"timeline": timeline},
                        created_at=now, updated_at=now, completed_at=now))
    library = media_templates.library
    draft = library.Draft(entry_id="video", asset_id=original, title="Source timing",
                          recipe="默认19.8秒，演员依次轮流把片尾广告词完整说两遍。", video_spec={
                              "duration_sec": 19.8, "shot_spans": [[0, 13.6], [13.6, 19.8]]})
    edition = await library.save(owner, workspace, pro.id, draft)
    trial = await library.start_trial(owner, workspace, edition["id"], "zh-CN")
    assert trial["template_duration"] == 23.6
    sid = trial["session_id"]
    url = "/api/light/productions/" + sid
    async with get_db_session() as db:
        row = await db.get(Session, sid)
        spec = row.light_production["media_template"]["video_spec"]
        assert spec["shot_spans"] == [[0, 17.4], [17.4, 23.6]]
        custom = retime(spec, 30)
        assert custom["duration_sec"] == custom["shot_spans"][-1][1] == 30
        assert custom["shot_spans"][0][1] == custom["shot_spans"][1][0]
        for shot, (start, end) in zip(timeline["shots"], custom["shot_spans"]):
            shot["duration_sec"] = end - start
        _require_target_duration(Timeline.model_validate(timeline), ToolContext(
            production_video_spec=custom, production_target_duration=30))
    photo = await asset(scenario, row, "image/jpeg", source="user")
    long_copy = "今年的秋冬新品茶百道固体杨枝甘露原价二十二直播间十五"
    short = "茶百道杨枝甘露"
    assert not SpokenWindow(start=17.4, end=23.6, line=long_copy, repetitions=2).fits(23.6)
    assert SpokenWindow(start=17.4, end=23.6, line=short, repetitions=2).fits(23.6)
    client = scenario.client
    saved = (await client.patch(url, json={"revision": trial["revision"], "asset_ids": [photo], "script": long_copy})).json()
    start = await client.post(url + "/actions", json={"revision": saved["revision"], "action": "render",
                                                      "request_id": uuid4().hex})
    assert start.status_code == 200, start.text
    async with get_db_session() as db:
        row = await db.get(Session, sid)
        run = row.light_production["run"]
        assert run["copy_fit"] == "pending"
        tools = {name: SimpleNamespace(id=name) for name in ("light_production_form", "video_generate", "image_gen")}
        assert set(production.forms.restrict_guided_tools(tools, row, "render")) == {"light_production_form"}
        receipt = await db.get(AgentInboxItem, run["id"])
        prompt = Message(id="message_" + uuid4().hex, user_id=owner, session_id=sid, role="user", created_at=now)
        db.add(prompt)
        await db.flush()
        receipt.message_id, receipt.claim_expires_at = prompt.id, now
        rid = "run_" + uuid4().hex
        receipt.state, receipt.run_id, receipt.generation = "claimed", rid, 1
        receipt.turn_id, receipt.step_id = "turn_" + uuid4().hex, "step"
        receipt.claim_token, receipt.claim_owner, receipt.claimed_at = "test", "worker", now
    ctx = ToolContext(user_id=owner, workspace_id=workspace, session_id=sid, run_id=rid, guided_video_render=True)
    await production.check_template_copy(ctx, saved["revision"], {"script": short}, "片尾6.2秒需说两遍。")
    async with get_db_session() as db:
        receipt = await db.get(AgentInboxItem, run["id"])
        receipt.state, receipt.settled_at, receipt.claim_expires_at = "settled", now, None
        (await db.get(Session, sid)).status = "idle"
    review = (await client.get(url)).json()
    assert review["status"] == "review" and review["script"] == long_copy
    assert review["proposal"]["changes"] == {"script": short}
    request = {"action": decision, "revision": review["revision"], "request_id": uuid4().hex}
    accepted = await client.post(url + "/actions", json=request)
    assert accepted.status_code == 200, accepted.text
    view = accepted.json()
    assert not view.get("proposal") and view["script"] == (short if decision == "apply" else long_copy)
    if decision == "apply":
        assert (await client.post(url + "/actions", json=request)).status_code == 200
    async with get_db_session() as db:
        run = (await db.get(Session, sid)).light_production.get("run")
        if decision == "apply":
            assert run["action"] == "render" and run["copy_fit"] == "ready" and run["target_duration"] == 23.6
        else:
            assert not run and view["status"] == "draft"


async def test_final_cut_workflow_keeps_mixed_modes_and_only_selected_takes(scenario):
    from light import media_workflow
    from tool.video_production import _prepare_provider_inputs, _RequestError

    owner = scenario.author
    workspace = scenario.scopes[owner]["workspace_id"]
    pro = await create_session(user_id=owner, workspace_id=workspace, title="Final cut with two techniques")
    other = await create_session(user_id=scenario.other, workspace_id=scenario.scopes[scenario.other]["workspace_id"])
    foreign = await asset(scenario, other, "image/png", source="user")
    final, pair, omni, discarded = [await asset(scenario, pro, "video/mp4") for _ in range(4)]
    product, second = [await asset(scenario, pro, "image/png", source="user") for _ in range(2)]
    frame = await asset(scenario, pro, "image/png")
    await deliver(scenario, pro, final, "video/mp4", guided=False)
    stamp = datetime.now(timezone.utc)

    def job(output, kind, data, prompt=None):
        return VideoJob(id="job_" + uuid4().hex, user_id=owner, session_id=pro.id, kind=kind,
                        idempotency_key=output, status="completed", output_asset_id=output, request_data=data,
                        prompt=prompt, created_at=stamp, updated_at=stamp, completed_at=stamp)

    async with get_db_session() as db:
        final_asset = await db.get(FileAsset, final)
        final_asset.meta = {**final_asset.meta, "duration_sec": 7}
        message = Message(id="message_" + uuid4().hex, session_id=pro.id, user_id=owner, role="assistant", created_at=stamp)
        db.add(message)
        await db.flush()
        db.add(Part(id="part_" + uuid4().hex, session_id=pro.id, message_id=message.id, user_id=owner, type="tool",
                    data={"tool": "image_gen", "status": "completed", "input": {"prompt": "private image prompt"},
                          "metadata": {"asset_ids": [frame], "input_asset_ids": [product]}}, created_at=stamp))
        db.add_all([
            job(pair, "segment", {"roles": ["first_frame", "last_frame"], "input_asset_ids": [frame, second]}, "private pair"),
            job(omni, "segment", {"roles": ["reference_image"] * 2, "input_asset_ids": [product, second]}, "private omni"),
            job(discarded, "segment", {"roles": [], "input_asset_ids": []}, "discarded take"),
            job(final, "compose", {"timeline": {"shots": [{"asset": omni, "duration_sec": 4},
                                                           {"asset": pair, "in_sec": 1, "duration_sec": 3}],
                                                "overlays": [{"asset": foreign, "from_sec": 0, "to_sec": 1}]}}),
        ])
    lib = media_templates.library
    draft = lib.Draft(entry_id="video", asset_id=final, title="Mixed workflow",
                      recipe="两镜演示商品。先跟拍运动，再用首尾帧从全景过渡到商品特写。")
    async with get_db_session() as db:
        trace = await media_workflow.capture(db, await db.get(FileAsset, final))
    root = trace["steps"][trace["root"]]
    first, last = [trace["steps"][shot["step"]] for shot in root["shots"]]
    omni_step, pair_step = (shot["step"] for shot in root["shots"])
    assert trace["shot_steps"] == [[omni_step], [pair_step]]
    preparation = trace["production_order"]
    assert preparation.index(last["inputs"][0]["step"]) < preparation.index(pair_step)
    assert preparation.index(omni_step) < preparation.index(trace["root"])
    from tool.media_template import _workflow_review
    review = _workflow_review(trace)
    assert "第 1 镜 · 全能参考（参考图、参考图）" in review and "第 2 镜 · 首帧 + 尾帧" in review
    assert [i["role"] for i in first["inputs"]] == ["reference_image", "reference_image"]
    assert [i["role"] for i in last["inputs"]] == ["first_frame", "last_frame"]
    assert trace["steps"][last["inputs"][0]["step"]]["inputs"] == [first["inputs"][0]["step"]]
    assert trace["steps"][last["inputs"][0]["step"]]["op"] == "image_generate"
    assert root["overlays"][0]["step"] is None
    assert [s["span"] for s in root["shots"]] == [[0, 4], [4, 7]]
    assert discarded not in str(trace) and foreign not in str(trace)
    creative = {tag: f"可复用拍摄方向 {tag}" for tag, record in trace["evidence"].items() if record.get("prompt")}
    edition = await lib.save(owner, workspace, pro.id, draft.model_copy(update={"workflow_prompts": creative}))
    assert (await lib.save(owner, workspace, pro.id, draft.model_copy(update={"workflow_prompts": creative})))["id"] == edition["id"]
    async with get_db_session() as db:
        saved = await db.get(MediaTemplateEdition, edition["id"])
        assert "private image prompt" in str(saved.source_workflow["evidence"])
        pin = await lib.pin(db, saved, "video")
    assert all(x not in str(pin) for x in (product, second, frame, "private", "discarded take"))
    assert all(direction in str(pin) for direction in creative.values())
    with pytest.raises(_RequestError, match="requires the saved template roles"):
        await _prepare_provider_inputs(None, {"shot": 2}, [], ["reference_image"],
                                       ToolContext(production_template_workflow=pin["workflow"]))
    with pytest.raises(_RequestError, match="cut number"):
        await _prepare_provider_inputs(None, {}, [], [], ToolContext(production_template_workflow=pin["workflow"]))


def test_workflow_accepts_editing_directions_with_the_recorded_shot_prompt():
    from light import media_workflow
    from light.mode import LightError

    workflow = {"steps": {"s1": {"op": "compose"}, "s2": {"op": "video_generate"}},
                "evidence": {"s1": {}, "s2": {"prompt": "source prompt"}}}
    with pytest.raises(LightError, match="仍需填写：s2"):
        media_workflow.bind_prompts(workflow, {"s1": "按切点剪辑"})
    with pytest.raises(LightError, match="可用步骤号：s1、s2"):
        media_workflow.bind_prompts(workflow, {"s2": "推近商品", "s3": "另一个步骤"})
    media_workflow.bind_prompts(workflow, {"s1": "按切点剪辑", "s2": "推近商品"})
    assert workflow["steps"]["s1"]["direction"] == "按切点剪辑"


def test_workflow_roles_follow_camera_cuts_across_nested_speed_edits():
    from light.media_workflow import _shot_steps, inputs_for_shot

    steps = {
        "frame_take": {"op": "video_generate", "inputs": [{"role": "first_frame", "step": "photo"}]},
        "omni_take": {"op": "video_generate", "inputs": [{"role": "reference_image", "step": "photo"}]},
        "photo": {"op": "material"},
        "inner": {"op": "compose", "shots": [
            {"step": "frame_take", "span": [0, 2], "in_sec": 1},
            {"step": "omni_take", "span": [2, 5], "in_sec": 0},
        ]},
        "final": {"op": "compose", "shots": [
            {"step": "inner", "span": [0, 1.5], "in_sec": 1},
            {"step": "inner", "span": [1.5, 2.5], "in_sec": 2.5, "speed": 2},
        ]},
    }
    # The media decoder placed the hard cut one frame after the edit-list boundary.
    spans = [[0, 1.0333], [1.0333, 2.5]]
    shots = _shot_steps(steps, "final", spans)
    assert shots == [["frame_take"], ["omni_take"]]
    workflow = {"root": "final", "steps": steps, "shot_steps": shots}
    assert inputs_for_shot(workflow, 1) == steps["frame_take"]["inputs"]
    assert inputs_for_shot(workflow, 2) == steps["omni_take"]["inputs"]


async def test_workflow_reuses_one_replacement_for_identical_keyframes():
    from tool.video_production import _prepare_provider_inputs, _RequestError

    workflow = {"root": "take", "shot_steps": [["take"]], "steps": {
        "take": {"op": "video_generate", "inputs": [
            {"role": "first_frame", "step": "art"}, {"role": "last_frame", "step": "art"}]},
        "art": {"op": "image_generate"},
    }}
    images = [SimpleNamespace(id=name, source="agent") for name in ("opening", "different-ending")]
    with pytest.raises(_RequestError, match="same replacement asset"):
        await _prepare_provider_inputs(None, {"shot": 1}, images, ["first_frame", "last_frame"],
                                       ToolContext(production_template_workflow=workflow))


async def test_trimmed_nested_cut_excludes_unused_inner_jobs(scenario):
    from light.media_workflow import capture
    owner = scenario.author
    pro = await create_session(user_id=owner, workspace_id=scenario.scopes[owner]["workspace_id"])
    outer, inner, removed, kept = [await asset(scenario, pro, "video/mp4") for _ in range(4)]
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        for result, shots in [(outer, [{"asset": inner, "in_sec": 5, "duration_sec": 2}]),
                              (inner, [{"asset": removed, "duration_sec": 4}, {"asset": kept, "duration_sec": 4}])]:
            db.add(VideoJob(id="job_" + uuid4().hex, session_id=pro.id, user_id=owner, kind="compose",
                            idempotency_key=result, output_asset_id=result, request_data={"timeline": {"shots": shots}},
                            status="completed", created_at=now, updated_at=now, completed_at=now))
        await db.flush()
        trace = await capture(db, await db.get(FileAsset, outer))
        assert removed not in str(trace)
        outer_step = trace["steps"][trace["root"]]["shots"][0]
        inner_cut, = trace["steps"][outer_step["step"]]["shots"]
        assert (inner_cut["in_sec"], inner_cut["duration_sec"]) == (1, 2)
        assert trace["evidence"][inner_cut["step"]]["asset_id"] == kept


async def test_single_segment_keeps_cached_image_recipe_without_chat_history(scenario):
    from db.models.image_gen_cache import ImageGenCache
    from light import media_workflow

    pro = await create_session(user_id=scenario.author, workspace_id=scenario.scopes[scenario.author]["workspace_id"])
    final = await asset(scenario, pro, "video/mp4")
    frame = await asset(scenario, pro, "image/png")
    photo = await asset(scenario, pro, "image/png", source="user")
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(ImageGenCache(id="cache_" + uuid4().hex, user_id=pro.user_id, fingerprint="a" * 64,
                             op="edit", model="image-model", asset_id=frame, created_at=now,
                             request_data={"prompt": "Original studio staging", "input_asset_ids": [photo]}))
        db.add(VideoJob(id="job_" + uuid4().hex, session_id=pro.id, user_id=pro.user_id, kind="segment",
                        idempotency_key=final, output_asset_id=final, prompt="Private single shot", status="completed",
                        request_data={"duration": 5, "ratio": "9:16", "roles": ["first_frame"], "input_asset_ids": [frame]},
                        created_at=now, updated_at=now, completed_at=now))
        await db.flush()
        trace = await media_workflow.capture(db, await db.get(FileAsset, final))
    step = trace["steps"][trace["root"]]
    assert step["generation_ratio"] == "9:16" and not trace["partial"]
    generator = step["inputs"][0]["step"]
    material, = trace["steps"][generator]["inputs"]
    assert trace["steps"][material]["op"] == "material"
    media_workflow.bind_prompts(trace, {trace["root"]: "镜头向商品缓缓推进", generator: "用本次商品图制作首帧", material: "商品正面照"})
    assert media_workflow.inputs_for_shot(trace, None) == media_workflow.inputs_for_shot(trace, 2)
    assert "Original studio staging" not in str(media_workflow.portable(trace))


async def test_extracted_tail_frame_follows_the_selected_video(scenario):
    from light import media_workflow
    from light.remake import _reference_id

    pro = await create_session(user_id=scenario.author, workspace_id=scenario.scopes[scenario.author]["workspace_id"])
    video, final = [await asset(scenario, pro, "video/mp4") for _ in range(2)]
    now = datetime.now(timezone.utc)
    key = f"shot-frame-{video}-last_frame"
    frame = _reference_id(SimpleNamespace(session_id=pro.id, workspace_id=pro.workspace_id), key)
    async with get_db_session() as db:
        db.add(FileAsset(id=frame, name=key + ".jpg", user_id=pro.user_id, workspace_id=pro.workspace_id,
                         session_id=pro.id, mime="image/jpeg", oss_key=frame, source="agent", status="ready",
                         transient=True, created_at=now, size=2))
        for output, roles, inputs in ((video, [], []), (final, ["first_frame"], [frame])):
            db.add(VideoJob(id="job_" + uuid4().hex, session_id=pro.id, user_id=pro.user_id, kind="segment",
                            idempotency_key=output, output_asset_id=output, status="completed",
                            request_data={"roles": roles, "input_asset_ids": inputs}, created_at=now,
                            updated_at=now, completed_at=now))
        await db.flush()
        trace = await media_workflow.capture(db, await db.get(FileAsset, final))
    root = trace["steps"][trace["root"]]
    extracted = trace["steps"][root["inputs"][0]["step"]]
    assert extracted["op"] == "extract_frame" and extracted["position"] == "last_frame"
    assert trace["evidence"][extracted["input"]]["asset_id"] == video


async def test_templates_are_filed_under_industries(scenario):
    """功能 → 类型 → 行业: a template serves the industries it names; none or all of them is every industry."""
    from db.models.media_template import MediaTemplateEdition
    client = scenario.client
    admin = {"X-Test-User": scenario.admin}
    scope = scenario.scopes[scenario.author]
    pro = await create_session(user_id=scenario.author, workspace_id=scope["workspace_id"], title="Professional")
    categories = (await client.get("/api/media-templates/categories")).json()
    every = [industry["id"] for industry in categories["industries"]]
    assert {"food", "beauty"} <= set(every) and set(categories["industries"][0]) == {"id", "label"}

    async def submitted(title, industries):
        original = await asset(scenario, pro, "image/png")
        await deliver(scenario, pro, original, "image/png", guided=False)
        draft = media_templates.library.Draft(entry_id="poster", asset_id=original, title=title,
                                             recipe="Keep the composition and visual hierarchy; adapt to current assets.")
        saved = await media_templates.library.save(pro.user_id, pro.workspace_id, pro.id, draft)
        body = {"scene": "opening", "industries": industries, "share_finished_preview": True}
        response = await client.post(f"/api/media-templates/{saved['id']}/submit", json=body)
        assert response.status_code == 200, response.text
        assert (await client.post(f"/api/media-templates/{saved['id']}/submit", json=body)).status_code == 200
        return response.json()

    food = await submitted("Food only", ["food"])
    both = await submitted("Two industries", ["beauty", "food"])
    everything = await submitted("Every industry", list(reversed(every)))
    assert food["industries"] == ["food"] and food["industry_labels"] == ["餐饮"]
    assert both["industries"] == ["food", "beauty"]
    assert everything["industries"] == []

    async def queue(query=""):
        response = await client.get("/api/media-templates/admin?entry_id=poster" + query, headers=admin)
        assert response.status_code == 200, response.text
        return {row["id"] for row in response.json()["items"]}

    assert await queue("&industry=food") >= {food["id"], both["id"], everything["id"]}
    served = await queue("&industry=beauty")
    assert {both["id"], everything["id"]} <= served and food["id"] not in served
    assert (await client.get("/api/media-templates/admin?industry=Bad%22id", headers=admin)).status_code == 422

    url = f"/api/media-templates/admin/{food['id']}/classification"
    refiled = {"scene": "holiday", "industries": ["beauty"]}
    assert (await client.put(url, json=refiled)).status_code == 403
    assert (await client.put(url, json={**refiled, "scene": "menu_red"}, headers=admin)).status_code == 422
    assert (await client.put(url, json={**refiled, "industries": ["nowhere"]}, headers=admin)).status_code == 422
    moved = await client.put(url, json=refiled, headers=admin)
    assert moved.status_code == 200, moved.text
    assert moved.json()["scene"] == "holiday" and moved.json()["industry_labels"] == ["美业"]
    assert food["id"] not in await queue("&industry=food")
    assert food["id"] in await queue("&industry=beauty&scene=holiday")
    assert moved.json()["scenes"] == ["holiday"] and moved.json()["scene_label"] == "节日活动"

    # Several types: stored in the taxonomy's order, found under each, and the first stays ``scene``.
    several = {"scenes": ["opening", "new_item"], "industries": ["beauty"]}
    assert (await client.put(url, json={**several, "scenes": ["opening", "menu_red"]}, headers=admin)).status_code == 422
    assert (await client.put(url, json={"scenes": [], "industries": []}, headers=admin)).status_code == 422
    typed = await client.put(url, json=several, headers=admin)
    assert typed.status_code == 200, typed.text
    assert typed.json()["scenes"] == ["new_item", "opening"] and typed.json()["scene"] == "new_item"
    assert typed.json()["scene_label"] == "新品上市、开业"
    assert food["id"] in await queue("&scene=opening") and food["id"] in await queue("&scene=new_item")
    assert food["id"] not in await queue("&scene=holiday")

    async with get_db_session() as db:
        for row in (food, both, everything):
            (await db.get(MediaTemplateEdition, row["id"])).status = "listed"
    listed = {"food": set(), "beauty": set(), "": set()}
    for industry in listed:
        response = await client.get("/api/media-templates?entry_id=poster" + (f"&industry={industry}" if industry else ""))
        assert response.status_code == 200, response.text
        listed[industry] = {row["id"] for row in response.json()["items"]}
    mine = {food["id"], both["id"], everything["id"]}
    assert listed[""] & mine == mine
    assert listed["food"] & mine == {both["id"], everything["id"]}
    assert listed["beauty"] & mine == mine


@pytest.mark.parametrize("seconds", [30, 45, 60])
async def test_motion_catalog_counts_every_segment_and_finds_dialogue_in_last(scenario, seconds):
    from db.models.media_template import MediaTemplate
    from light.media_motion_spec import MotionSpec

    count = seconds // 15
    mapping = {"action": "Walk"}
    segments = [
        {"whitebox_key": f"media-templates/motion/catalog/box-{number}.mp4", "duration_sec": 15,
         "aspect_ratio": "16:9", "action": "Keep walking"}
        for number in range(1, count + 1)
    ]
    segments[-1]["speech"] = [{"from_sec": 2, "to_sec": 5, "speaker": "hero"}]
    model = MotionSpec.model_validate({
        "segments": segments, "skeleton": [{"key": "action", "fact": "Keep walking"}], "core": "A walk",
        "samples": [{
            "output_key": "media-templates/motion/catalog/sample.mp4", "model": "Metaso-MiniMax-H3",
            "prompt": "Walk down the street", "mapping": mapping, "continuity": "The same walker",
            "segments": [{"prompt": "Keep walking", "mapping": mapping} for _ in segments],
        }],
    })
    owner = scenario.scopes[scenario.author]
    session = await create_session(user_id=owner["user_id"], workspace_id=owner["workspace_id"], visibility="private")
    source_asset = await asset(scenario, session, "video/mp4")
    edition_id = f"mt_catalog_{seconds}"
    async with get_db_session() as db:
        family = MediaTemplate(id=f"mf_catalog_{seconds}", owner_id=owner["user_id"],
                               workspace_id=owner["workspace_id"], entry_id="video")
        db.add(family)
        await db.flush()
        db.add(MediaTemplateEdition(id=edition_id, template_id=family.id, version=1,
                                    source_session_id=session.id, source_asset_id=source_asset,
                                    title="A walk", recipe="Show a walk", status="listed", scene="story",
                                    preview_key=model.samples[0].output_key, preview_mime="video/mp4",
                                    created_at=datetime.now(timezone.utc),
                                    video_spec=model.video_spec(), motion_spec=model.model_dump(mode="json")))
    client = scenario.client
    headers = {"x-test-user": scenario.other}
    url = "/api/media-templates?entry_id=video"
    unfiltered = await client.get(url, headers=headers)
    card = next(card for card in unfiltered.json()["items"] if card["id"] == edition_id)
    assert (card["duration_sec"], card["has_dialogue"]) == (seconds, True)
    result = await client.get(f"{url}&mode=motion&duration_sec={seconds}&has_dialogue=true", headers=headers)
    assert result.status_code == 200 and result.json()["items"] == [card]
    for query in ("duration_sec=15", "has_dialogue=false"):
        result = await client.get(f"{url}&mode=motion&{query}", headers=headers)
        assert result.status_code == 200 and result.json()["items"] == []
    invalid = await client.get(f"{url}&mode=motion&duration_sec=31", headers=headers)
    assert invalid.status_code == 422
