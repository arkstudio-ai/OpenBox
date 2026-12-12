import json
"""Run the workshop and review APIs against isolated storage and provider stubs."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.motion_workshop import router
from db.base import get_db_session
from db.models.billing import CreativeTeamWorkspace
from db.models.media_template import MediaTemplate, MediaTemplateEdition
from db.models.motion_workshop import MotionWorkshop
from light import media_templates, taxonomy, motion_workshop, motion_workshop_images as images, motion_workshop_media as media, motion_workshop_publish
from light.media_motion_spec import MotionSpec
from light.mode import LightError
from tests.unit.test_media_template_library import asset, isolated_media_db, scenario  # noqa: F401

BASE = "/api/media-templates/workshop"
FACTS = {"duration_matches": True, "ratio_matches": True, "has_audio": False,
         "has_subtitles": False, "has_text": False, "duration_sec": 15, "width": 854, "height": 480}
RULES = {"action": "跟拍主角扛物", "core": "亮出宝贝", "skeleton": [{"key": "carried", "fact": "左肩扛物"}]}


@pytest.fixture
def client(scenario):
    scenario.client._transport.app.include_router(router)
    return scenario.client


async def setup(client, scenario, monkeypatch):
    assert (await client.get(BASE)).status_code == 403
    workspace = scenario.scopes[scenario.author]["workspace_id"]
    async with get_db_session() as db:
        db.add(CreativeTeamWorkspace(workspace_id=workspace, granted_by=scenario.admin,
                                     created_at=datetime.now(timezone.utc)))
    response = await client.post(BASE, json={"title": "扛着宝贝跑"})
    assert response.status_code == 201, response.text
    monkeypatch.setattr(motion_workshop, "get_oss", lambda: scenario.objects)
    monkeypatch.setattr(motion_workshop_publish, "get_oss", lambda: scenario.objects)
    async def head(key):
        size = scenario.objects.keys.get(key)
        return {"size": size} if size else None
    monkeypatch.setattr(scenario.objects, "head_object_info", head, raising=False)
    monkeypatch.setattr(media, "existing", AsyncMock(return_value=None))
    draft = response.json()
    session = SimpleNamespace(id=draft["session_id"], user_id=scenario.author, workspace_id=workspace)
    monkeypatch.setattr(media, "validate_sample", AsyncMock())

    async def image_ready(_ctx, _prompt, _key, _receipt):
        return {"status": "ready", "asset_id": await asset(scenario, session, "image/png")}

    monkeypatch.setattr(images, "start_image", AsyncMock(side_effect=image_ready))
    return draft, session


async def client_get(client, draft):
    response = await client.get(f"{BASE}/{draft['id']}")
    assert response.status_code == 200, response.text
    return response.json()


async def patch(client, draft, **changes):
    response = await client.patch(f"{BASE}/{draft['id']}", json={"revision": draft["revision"], **changes})
    assert response.status_code == 200, response.text
    return response.json()


async def act(client, draft, name, *, expected=200, request_id=None, advance=True, **fields):
    response = await client.post(f"{BASE}/{draft['id']}/actions", json={
        "revision": draft["revision"], "request_id": request_id or uuid4().hex, "action": name, **fields,
    })
    assert response.status_code == expected, response.text
    result = response.json()
    if advance and name == "start_sample" and expected == 200 and (result.get("active") or {}).get("status") == "preparing_images":
        return await act(client, result, "refresh")
    return result


@pytest.mark.parametrize("actor", ["author", "admin"])
async def test_delete_private_workshop_draft_requires_its_author_or_live_admin(client, scenario, monkeypatch, actor):
    draft, _ = await setup(client, scenario, monkeypatch)
    path = f"{BASE}/{draft['id']}"
    assert (await client.delete(path, headers={"X-Test-User": scenario.other})).status_code == 403
    assert (await client_get(client, draft))["status"] == "draft"
    headers = {"X-Test-User": getattr(scenario, actor)}
    assert (await client.delete(path, headers=headers)).status_code == 204
    assert (await client.delete(path, headers=headers)).status_code == 204
    assert (await client.get(path)).status_code == 404
    assert (await client.get(BASE)).json()["items"] == []
    async with get_db_session() as db:
        archived = await db.get(MotionWorkshop, draft["id"])
        assert archived.deleted_at and archived.session_id == draft["session_id"]


async def test_voice_crop_rechecks_revision_when_another_edit_finishes_first(client, scenario, monkeypatch):
    from light import motion_voice

    draft, session = await setup(client, scenario, monkeypatch)
    original = await asset(scenario, session, "video/mp4")
    cropped = await asset(scenario, session, "audio/wav")
    draft = await patch(client, draft, source_asset_id=original)

    async def extract(ctx, source_id, start, duration):
        assert ctx.session_id == session.id and source_id == original
        # The media probe has no draft write lock, so a separate request can
        # finish first. The older edit must not overwrite that new revision.
        changed = await patch(client, draft, title="别的编辑已经保存")
        assert changed["revision"] > draft["revision"]
        return cropped, {"mime": "audio/wav", "extension": "wav", "duration_sec": duration}

    monkeypatch.setattr(motion_voice, "extract", AsyncMock(side_effect=extract))
    response = await client.patch(f"{BASE}/{draft['id']}", json={
        "revision": draft["revision"], "voice_reference": {"kind": "source", "start_sec": 3, "duration_sec": 5},
    })
    assert response.status_code == 409
    latest = await client_get(client, draft)
    assert latest["title"] == "别的编辑已经保存" and not latest.get("voice_reference")


@pytest.mark.parametrize("variant", ["valid", "changed", "silent", "outage", "stale"])
async def test_workshop_rechecks_voice_bytes_before_edition_publish(client, scenario, monkeypatch, variant):
    from core.oss import OssError
    from light import motion_voice

    draft, session = await setup(client, scenario, monkeypatch)
    original, whitebox, sample_a, sample_b = [await asset(scenario, session, "video/mp4") for _ in range(4)]
    uploaded = await asset(scenario, session, "audio/wav", source="user")
    current_tag = "owner-checked"
    blobs = {uploaded: b"x" * 40}
    events = []
    original_owned = motion_workshop._owned

    async def owned(*args, **kwargs):
        if kwargs.get("lock"):
            events.append("draft lock")
        return await original_owned(*args, **kwargs)

    monkeypatch.setattr(motion_workshop, "_owned", owned)
    offline = False

    async def head(key):
        if key == uploaded:
            events.append("voice head")
            if offline:
                raise OssError(503, "ServiceUnavailable", "", "")
        size = scenario.objects.keys.get(key)
        return {"size": size, "etag": current_tag} if size else None

    async def chunks(key, **_kwargs):
        events.append("read voice")
        yield blobs[key]

    async def put(key, data, **_kwargs):
        events.append("archive voice")
        blobs[key] = data
        if variant == "stale":
            async with get_db_session() as db:
                row = await db.get(MotionWorkshop, draft["id"])
                row.revision += 1
        return "archive-uses-another-etag"

    monkeypatch.setattr(scenario.objects, "head_object_info", head)
    monkeypatch.setattr(scenario.objects, "get_object_chunks", chunks, raising=False)
    monkeypatch.setattr(scenario.objects, "put_object", put, raising=False)
    monkeypatch.setattr(scenario.objects, "presign_get", lambda key, **kwargs: f"https://fixture.invalid/{key}")
    monkeypatch.setattr(motion_voice, "get_oss", lambda: scenario.objects)
    facts = {"duration_sec": 5.0, "mime": "audio/wav", "extension": "wav"}
    probe = AsyncMock(return_value=facts)
    monkeypatch.setattr(motion_voice, "_audio_facts", probe)
    draft = await patch(client, draft, source_asset_id=original, scene="story",
                        voice_reference={"kind": "upload", "asset_id": uploaded})
    plans = [
        {"id": "one", "idea": "有对白", "prompt": "托盘举起。", "mapping": {"carried": "托盘"},
         "spoken_lines": [{"speaker": "hero", "text": "请品尝。"}]},
        {"id": "two", "idea": "无对白", "prompt": "The hero waves silently.", "mapping": {"carried": "招牌"},
         "no_speech": True},
    ]
    if variant == "silent":
        plans[0] = {**plans[0], "prompt": "The hero waves silently.", "spoken_lines": [], "no_speech": True}
    monkeypatch.setattr(media, "start_whitebox", AsyncMock(
        return_value={"job_id": "wan", "status": "completed", "asset_id": whitebox}))
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(return_value=FACTS))
    samples = AsyncMock(side_effect=[
        {"job_id": "h3-one", "status": "completed", "asset_id": sample_a},
        {"job_id": "h3-two", "status": "completed", "asset_id": sample_b},
    ])
    monkeypatch.setattr(media, "start_sample", samples)
    monkeypatch.setattr(media, "transcribe", AsyncMock(side_effect=[
        {"status": "completed", "text": "" if variant == "silent" else "请品尝。"},
        {"status": "completed", "text": ""},
    ]))
    draft = await act(client, draft, "start_whitebox")
    draft = await act(client, draft, "review_whitebox", approved=True)
    draft = await patch(client, draft, rules=RULES, sample_plans=plans)
    for sample_id in ("one", "two"):
        draft = await act(client, draft, "start_sample", sample_id=sample_id)
        draft = await act(client, draft, "transcribe_sample", sample_id=sample_id)
        draft = await act(client, draft, "review_sample", sample_id=sample_id, approved=True)
    assert samples.await_args_list[0].kwargs.get("voice_asset_id") == (None if variant == "silent" else uploaded)
    assert "voice_asset_id" not in samples.await_args_list[1].kwargs
    events.clear()
    if variant == "changed":
        blobs[uploaded] = b"y" * 40  # Same metadata and duration but different bytes.
        rejected = await act(client, draft, "submit", expected=409)
        assert rejected["detail"]["code"] == "MOTION_WORKSHOP_VOICE_CHANGED"
        assert "archive voice" not in events
    elif variant == "silent":
        rejected = await act(client, draft, "submit", expected=422)
        assert rejected["detail"]["code"] == "MOTION_WORKSHOP_VOICE_DIALOGUE_REQUIRED"
    elif variant == "outage":
        offline = True
        rejected = await act(client, draft, "submit", expected=503)
        assert rejected["detail"]["code"] == "MOTION_WORKSHOP_VOICE_UNAVAILABLE"
        assert events == ["voice head"]
    elif variant == "stale":
        await act(client, draft, "submit", expected=409)
        assert (await client_get(client, draft))["status"] == "draft"
        assert events == ["voice head", "read voice", "voice head", "archive voice", "draft lock"]
    else:
        pending = await act(client, draft, "submit")
        assert pending["status"] == "pending"
        async with get_db_session() as db:
            edition = await db.get(MediaTemplateEdition, pending["edition_id"])
            key = edition.motion_spec["voice_reference"]["key"]
            assert key.endswith(".wav") and blobs[key] == blobs[uploaded]
        assert events == ["voice head", "read voice", "voice head", "archive voice", "draft lock"]
        assert probe.await_count == 2


async def test_delete_rejected_motion_template_hides_both_workshop_and_library(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    source = await asset(scenario, session, "video/mp4")
    family_id = f"mf_{draft['id']}"
    edition_id = "mt_delete_rejected"
    spec = MotionSpec.model_validate({
        "segments": [{"whitebox_key": "media-templates/motion/delete/whitebox.mp4", "duration_sec": 15,
                      "aspect_ratio": "16:9", "action": RULES["action"]}],
        "skeleton": RULES["skeleton"], "core": RULES["core"],
        "samples": [{"output_key": "media-templates/motion/delete/sample.mp4", "model": "Metaso-MiniMax-H3",
                     "prompt": "主角扛着托盘逃跑", "mapping": {"carried": "托盘"}}],
    })
    async with get_db_session() as db:
        db.add(MediaTemplate(id=family_id, owner_id=session.user_id, workspace_id=session.workspace_id, entry_id="video"))
        await db.flush()
        db.add(MediaTemplateEdition(id=edition_id, template_id=family_id, version=1, source_session_id=session.id,
                                    source_asset_id=source, title=draft["title"], recipe="照抄动作",
                                    status="rejected", video_spec=spec.video_spec(), motion_spec=spec.model_dump(mode="json"),
                                    created_at=datetime.now(timezone.utc)))
        await db.flush()
        (await db.get(MotionWorkshop, draft["id"])).edition_id = edition_id
    author_url = f"/api/media-templates/{edition_id}"
    admin_url = f"/api/media-templates/admin/{edition_id}"
    admin = {"X-Test-User": scenario.admin}
    assert (await client.delete(author_url, headers={"X-Test-User": scenario.other})).status_code == 404
    assert (await client_get(client, draft))["status"] == "rejected"
    assert (await client.get(admin_url, headers=admin)).status_code == 200
    mine = "/api/media-templates/mine"
    assert edition_id in {item["id"] for item in (await client.get(mine)).json()["items"]}
    assert (await client.delete(author_url)).status_code == 204
    assert (await client.get(admin_url, headers=admin)).status_code == 404
    assert (await client.get(f"{BASE}/{draft['id']}")).status_code == 404
    assert (await client.get(BASE)).json()["items"] == []
    assert edition_id not in {item["id"] for item in (await client.get(mine)).json()["items"]}
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, edition_id)
        assert edition.status == "rejected" and edition.source_asset_id == source


@pytest.mark.parametrize("retain_audio", [False, True])
async def test_workshop_reviews_and_versions_real_drafts_without_revealing_source(client, scenario, monkeypatch, retain_audio):
    draft, session = await setup(client, scenario, monkeypatch)
    original, whitebox, one, two, retake = [await asset(scenario, session, "video/mp4") for _ in range(5)]
    start = AsyncMock(return_value={"job_id": "wan-1", "status": "queued"})
    poll = AsyncMock(return_value={"job_id": "wan-1", "status": "completed", "asset_id": whitebox})
    monkeypatch.setattr(media, "start_whitebox", start)
    monkeypatch.setattr(media, "status", poll)
    inspect = AsyncMock(return_value={**FACTS, "has_audio": retain_audio})
    monkeypatch.setattr(media, "inspect_whitebox", inspect)
    monkeypatch.setattr(media, "draft_rules", AsyncMock(return_value=RULES))
    monkeypatch.setattr(media, "start_sample", AsyncMock(side_effect=[
        {"job_id": "h3-1", "status": "completed", "asset_id": one},
        {"job_id": "h3-2", "status": "completed", "asset_id": two},
        {"job_id": "h3-retake", "status": "completed", "asset_id": retake},
    ]))
    monkeypatch.setattr(media, "transcribe", AsyncMock(side_effect=[
        {"status": "completed", "text": "不相符"},
        {"status": "completed", "text": "这就是招牌。"},
        {"status": "completed", "text": ""},
        {"status": "completed", "text": "还是不相符"},
    ]))

    assert draft["retain_source_audio"] is False
    draft = await patch(client, draft, source_asset_id=original, whitebox_prompt="私有白模提示词",
                        scene="story", tags=["追逐"], handheld_shape="long", retain_source_audio=retain_audio)
    identity = uuid4().hex
    queued = await act(client, draft, "start_whitebox", request_id=identity)
    assert (await act(client, draft, "start_whitebox", request_id=identity))["revision"] == queued["revision"]
    start.assert_awaited_once()
    assert start.await_args.kwargs["retain_source_audio"] is retain_audio
    assert (await client.get(f"{BASE}/{draft['id']}")).json()["active"]["job_id"] == "wan-1"
    poll.assert_not_awaited()
    draft = await act(client, queued, "refresh")
    assert inspect.await_args.kwargs["retain_source_audio"] is retain_audio
    assert draft["whitebox"]["facts"]["has_audio"] is retain_audio
    assert draft["whitebox"]["retain_source_audio"] is retain_audio
    draft = await act(client, draft, "review_whitebox", approved=True)
    draft = await act(client, draft, "draft_rules")
    draft = await patch(client, draft, sample_plans=[
        {"id": "one", "idea": "招牌菜", "prompt": "Protagonist says <d>[Chinese] 这就是招牌。</d>",
         "mapping": {"carried": "托盘"}, "spoken_lines": [{"speaker": "hero", "text": "这就是招牌。"}]},
        {"id": "two", "idea": "夜市道具", "prompt": "Silent night market chase.",
         "mapping": {"carried": "纸灯"}, "no_speech": True},
    ])
    await act(client, draft, "submit", expected=409)
    draft = await act(client, draft, "start_sample", sample_id="one")
    draft = await act(client, draft, "transcribe_sample", sample_id="one")
    assert draft["samples"][0]["dialogue_matches"] is False
    await act(client, draft, "review_sample", sample_id="one", approved=True, expected=409)
    draft = await act(client, draft, "transcribe_sample", sample_id="one")
    draft = await act(client, draft, "review_sample", sample_id="one", approved=True)
    draft = await act(client, draft, "start_sample", sample_id="two")
    draft = await act(client, draft, "transcribe_sample", sample_id="two")
    draft = await act(client, draft, "review_sample", sample_id="two", approved=True)
    # The draft generator stores nullable fields; the form omits empty values.
    unchanged = await patch(client, draft, rules=RULES)
    assert unchanged["samples"] == draft["samples"] and unchanged["revision"] == draft["revision"]
    unchanged = await patch(client, unchanged, source_asset_id=original, whitebox_prompt="私有白模提示词",
                            start_sec=0, duration_sec=15, aspect_ratio="16:9", retain_source_audio=retain_audio)
    assert unchanged["samples"] == draft["samples"] and unchanged["revision"] == draft["revision"]
    redrafted = await act(client, unchanged, "draft_rules")
    assert redrafted["samples"] == draft["samples"]
    draft = redrafted
    retaken = await act(client, draft, "start_sample", sample_id="one")
    retaken = await act(client, retaken, "transcribe_sample", sample_id="one")
    samples = {sample["sample_id"]: sample for sample in retaken["samples"]}
    assert samples["one"]["asset_id"] == retake and not samples["one"]["dialogue_matches"]
    assert samples["two"]["asset_id"] == two and samples["two"]["approved"]
    await act(client, retaken, "submit", expected=409)
    draft = await act(client, retaken, "review_sample", sample_id="one", approved=False)
    samples = {sample["sample_id"]: sample for sample in draft["samples"]}
    assert samples["one"]["asset_id"] == one and samples["one"]["approved"]
    known = taxonomy.taxonomy().industry_ids()
    unknown = await patch(client, draft, industries=["no_such_industry"])
    await act(client, unknown, "submit", expected=422)
    one_industry = await patch(client, unknown, industries=[known[1]])
    assert one_industry["rules"]["scope"] == known[1] and one_industry["samples"] == draft["samples"]
    # Any number of industries, as in the template library; picked order does not matter.
    draft = await patch(client, one_industry, industries=[known[2], known[0]])
    assert draft["rules"]["scope"] == "general" and draft["samples"] == one_industry["samples"]
    assert draft["scene"] == "story" and draft["scenes"] == ["story"]
    await act(client, await patch(client, draft, scenes=[]), "submit", expected=422)
    draft = await patch(client, await client_get(client, draft), scenes=["story", "visit"])
    assert draft["scene"] == "story" and draft["samples"] == one_industry["samples"]
    pending = await act(client, draft, "submit")
    assert pending["status"] == "pending"
    edition_id = pending["edition_id"]
    deletion = await client.delete(f"{BASE}/{draft['id']}")
    assert deletion.status_code == 409 and deletion.json()["detail"]["code"] == "MEDIA_TEMPLATE_DELETE_PENDING"
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, edition_id)
        assert edition.industries == [known[0], known[2]] and edition.tags == ["追逐"]
        assert edition.motion_spec["scope"] == "general"
        # Filed in the taxonomy's order (story before visit), whatever order was picked.
        assert edition.scenes == taxonomy.taxonomy().typed_under("video", ["story", "visit"])
        assert edition.scene == edition.scenes[0]
        assert edition.motion_spec["handheld_shape"] == "long"
        pin = await media_templates.pin(db, edition, "video")
        assert edition.motion_spec["segments"][0].get("has_audio", False) is retain_audio
        assert pin["motion_spec"]["segments"][0].get("has_audio", False) is retain_audio
        assert len(pin["motion_spec"]["samples"]) == 2
        assert "私有白模提示词" not in str(pin) and "original_key" not in str(pin)
        assert "私有白模提示词" == edition.motion_spec["source"]["whitebox_prompt"]
    review_root = f"/api/media-templates/admin/{edition_id}"
    review = await client.get(review_root, headers={"X-Test-User": scenario.admin})
    assert review.status_code == 200, review.text
    assert len(review.json()["workshop_samples"]) == 2
    assert all(sample["image_sources"] == {"hero_image": "generated", "product_image": "generated"}
               for sample in review.json()["workshop_samples"])
    assert all("workshop_image_sources" not in sample for sample in pin["motion_spec"]["samples"])
    rejected = await client.post(f"{review_root}/decision", headers={"X-Test-User": scenario.admin},
                                 json={"decision": "rejected", "reason": "再检查道具外观"})
    assert rejected.status_code == 200, rejected.text
    current = (await client.get(f"{BASE}/{draft['id']}")).json()
    assert current["rejection_reason"] == "再检查道具外观"
    reopened = await act(client, current, "reopen")
    assert reopened["rejection_reason"] == current["rejection_reason"]
    again = await act(client, reopened, "submit")
    assert again["edition_id"] != edition_id and again["status"] == "pending"
    with monkeypatch.context() as settings:
        settings.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
        paused = await client.post(f"/api/media-templates/admin/{again['edition_id']}/decision",
                                   headers={"X-Test-User": scenario.admin}, json={"decision": "listed"})
        assert paused.status_code == 503, paused.text
        assert paused.json()["detail"]["code"] == "MOTION_ADMISSIONS_PAUSED"

    # Start from an already published edition to exercise a concurrent public
    # listing and revision. The review queue's approval flow is tested separately.
    published_id = again["edition_id"]
    async with get_db_session() as db:
        (await db.get(MediaTemplateEdition, published_id)).status = "listed"
    revision_url = f"{BASE}/{draft['id']}"
    current = (await client.get(revision_url)).json()
    await act(client, current, "withdraw", expected=409)
    revision = await act(client, current, "reopen")
    revision = await patch(client, revision, title="同一模板的新版本")
    pending = await act(client, revision, "submit")
    rejected = await client.post(f"/api/media-templates/admin/{pending['edition_id']}/decision",
                                 headers={"X-Test-User": scenario.admin},
                                 json={"decision": "rejected", "reason": "保留旧版本"})
    assert rejected.status_code == 200, rejected.text
    current = (await client.get(revision_url)).json()
    pending = await act(client, await act(client, current, "reopen"), "submit")
    request = uuid4().hex
    withdrawn = await act(client, pending, "withdraw", request_id=request)
    assert withdrawn["status"] == "draft"
    assert await act(client, pending, "withdraw", request_id=request) == withdrawn
    async with get_db_session() as db:
        assert (await db.get(MediaTemplateEdition, pending["edition_id"])).status == "withdrawn"
    public = await client.get("/api/media-templates?entry_id=video", headers={"X-Test-User": scenario.other})
    assert public.status_code == 200
    assert published_id in {item["id"] for item in public.json()["items"]}
    assert pending["edition_id"] not in {item["id"] for item in public.json()["items"]}
    deletion = await client.delete(revision_url)
    assert deletion.status_code == 409 and deletion.json()["detail"]["code"] == "MEDIA_TEMPLATE_DELETE_LISTED"
    withdrawn_old = await client.post(
        f"/api/media-templates/admin/{published_id}/decision",
        headers={"X-Test-User": scenario.admin},
        json={"decision": "withdrawn", "reason": "下架旧版本"},
    )
    assert withdrawn_old.status_code == 200, withdrawn_old.text
    # An old edition's archive button cannot archive a concurrently opened version.
    stale = await client.delete(f"/api/media-templates/{published_id}")
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "MEDIA_TEMPLATE_DELETE_STATE"
    assert (await client.delete(f"/api/media-templates/{pending['edition_id']}")).status_code == 204
    assert (await client.get(revision_url)).status_code == 404
    async with get_db_session() as db:
        assert (await db.get(MediaTemplate, f"mf_{draft['id']}")).deleted_at
        assert (await db.get(MotionWorkshop, draft["id"])).deleted_at
        assert (await db.get(MediaTemplateEdition, published_id)).status == "withdrawn"
        assert (await db.get(MediaTemplateEdition, pending["edition_id"])).status == "withdrawn"


async def test_rejected_whitebox_cancel_and_changed_source(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    source, whitebox, replacement, candidate = [await asset(scenario, session, "video/mp4") for _ in range(4)]
    monkeypatch.setattr(media, "start_whitebox", AsyncMock(side_effect=[
        {"job_id": "contains-text", "status": "completed", "asset_id": whitebox},
        {"job_id": "clear", "status": "completed", "asset_id": whitebox},
        {"job_id": "new-try", "status": "queued"},
        {"job_id": "new-text", "status": "completed", "asset_id": candidate},
        {"job_id": "human-check", "status": "completed", "asset_id": candidate},
    ]))
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(side_effect=[
        {**FACTS, "has_text": True}, FACTS, {**FACTS, "has_text": True}, FACTS,
    ]))
    monkeypatch.setattr(media, "draft_rules", AsyncMock(return_value=RULES))
    cancel = AsyncMock(return_value={"job_id": "new-try", "status": "cancelled"})
    monkeypatch.setattr(media, "cancel", cancel)
    draft = await patch(client, draft, source_asset_id=source, whitebox_prompt="只保留动作")
    text_found = await act(client, draft, "start_whitebox")
    refused = await client.post(f"{BASE}/{text_found['id']}/actions", json={
        "revision": text_found["revision"], "request_id": uuid4().hex, "action": "review_whitebox", "approved": True})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "MOTION_WORKSHOP_TEXT_OVERRIDE_REQUIRED"
    waived = await act(client, text_found, "review_whitebox", approved=True, override_reason=" 靴子上的装饰，不是文字 ")
    assert waived["whitebox"]["approved"]
    assert waived["whitebox"]["text_override"]["reason"] == "靴子上的装饰，不是文字"
    assert waived["whitebox"]["text_override"]["operator_id"] == scenario.author
    text_found = await act(client, waived, "review_whitebox", approved=False)
    assert not text_found["whitebox"]["approved"] and "text_override" not in text_found["whitebox"]
    valid = await act(client, text_found, "start_whitebox")
    accepted = await act(client, valid, "review_whitebox", approved=True)
    accepted = await act(client, accepted, "draft_rules")
    rerun = await act(client, accepted, "start_whitebox")
    assert rerun["whitebox"]["approved"] and rerun["active"]["job_id"] == "new-try"
    stopped = await act(client, rerun, "cancel")
    assert stopped["active"] is None and stopped["whitebox"]["approved"]
    cancel.assert_awaited_once()
    text_retake = await act(client, stopped, "start_whitebox")
    assert text_retake["whitebox"]["asset_id"] == candidate and not text_retake["whitebox"]["approved"]
    text_retake = await act(client, text_retake, "review_whitebox", approved=False)
    assert text_retake["whitebox"]["asset_id"] == whitebox and text_retake["rules"] == accepted["rules"]
    assert text_retake["step_error"]
    review_retake = await act(client, text_retake, "start_whitebox")
    assert review_retake["whitebox"]["asset_id"] == candidate and not review_retake["whitebox"]["approved"]
    assert review_retake["rules"] is None
    restored = await act(client, review_retake, "review_whitebox", approved=False)
    assert restored["whitebox"]["asset_id"] == whitebox and restored["whitebox"]["approved"]
    assert restored["rules"] == accepted["rules"]
    changed = await patch(client, restored, source_asset_id=replacement)
    assert changed["whitebox"] is None and changed["rules"] is None
    await act(client, changed, "draft_rules", expected=409)


async def test_cancel_keeps_an_unknown_dispatch_reserved(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    source = await asset(scenario, session, "video/mp4")
    start = AsyncMock(side_effect=LightError("MOTION_WORKSHOP_UNKNOWN_OUTCOME", "等待受理确认。"))
    monkeypatch.setattr(media, "start_whitebox", start)
    draft = await patch(client, draft, source_asset_id=source)
    pending = await act(client, draft, "start_whitebox")
    assert pending["active"]["status"] == "outcome_unknown"
    deletion = await client.delete(f"{BASE}/{draft['id']}")
    assert deletion.status_code == 409 and deletion.json()["detail"]["code"] == "MOTION_WORKSHOP_DELETE_ACTIVE"
    cancelled = await act(client, pending, "cancel")
    assert cancelled["active"] == pending["active"]
    checked = await act(client, cancelled, "refresh")
    assert checked["active"] == pending["active"]
    await act(client, cancelled, "start_whitebox", expected=409)
    await act(client, checked, "abandon_unknown", resolution_reason=" ", expected=422)
    resolved = await act(client, checked, "abandon_unknown", resolution_reason="服务商客服确认未创建该任务。")
    assert resolved["active"] is None
    assert resolved["last_unknown_resolution"]["operator_id"] == scenario.author
    assert resolved["last_unknown_resolution"]["reason"] == "服务商客服确认未创建该任务。"
    assert (await patch(client, resolved, whitebox_prompt="调整手势"))["whitebox_prompt"] == "调整手势"
    start.assert_awaited_once()


async def test_partial_dialogue_matches_require_auditable_override_on_submission(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    original, whitebox, spoken, silent = [await asset(scenario, session, "video/mp4") for _ in range(4)]
    monkeypatch.setattr(media, "start_whitebox", AsyncMock(
        return_value={"job_id": "wan", "status": "completed", "asset_id": whitebox}))
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(return_value=FACTS))
    monkeypatch.setattr(media, "start_sample", AsyncMock(side_effect=[
        {"job_id": "h3-one", "status": "completed", "asset_id": spoken},
        {"job_id": "h3-two", "status": "completed", "asset_id": silent},
    ]))
    monkeypatch.setattr(media, "transcribe", AsyncMock(side_effect=[
        {"status": "completed", "text": "欢迎品偿。"},
        {"status": "completed", "text": "。"},
    ]))
    draft = await patch(client, draft, source_asset_id=original, scene="story")
    draft = await act(client, draft, "start_whitebox")
    draft = await act(client, draft, "review_whitebox", approved=True)
    plans = [
        {"id": "one", "idea": "新口味", "prompt": "主角举起托盘，在结尾邀请客人品尝。",
         "mapping": {"carried": "托盘"}, "spoken_lines": [{"speaker": "hero", "text": "欢迎品尝。"}]},
        {"id": "two", "idea": "老招牌", "prompt": "Silent take.", "mapping": {"carried": "灯笼"}, "no_speech": True},
    ]
    mismatch = await client.patch(f"{BASE}/{draft['id']}", json={
        "revision": draft["revision"], "sample_plans": [{
            **plans[0], "prompt": "Private scene notes. <d>[Chinese] 欢迎 品尝！</d><d>[English] Goodbye.</d>",
            "spoken_lines": [*plans[0]["spoken_lines"], {"speaker": "hero", "text": "Come again."}],
        }],
    })
    assert mismatch.status_code == 422
    detail = mismatch.json()["detail"]
    assert detail["code"] == "MOTION_WORKSHOP_DIALOGUE_TAG_MISMATCH"
    assert (detail["line_number"], detail["prompt_line"], detail["script_line"]) == (2, "Goodbye.", "Come again.")
    assert "Private scene notes" not in detail["message"]
    assert "Goodbye." in detail["message"] and "Come again." in detail["message"]
    draft = await patch(client, draft, rules=RULES, sample_plans=plans)
    assert draft["sample_plans"][0]["prompt"] == plans[0]["prompt"]

    for sample_id, reason in (("one", "人工试听确认同音字误识。"), ("two", "确认只有环境声。")):
        draft = await act(client, draft, "start_sample", sample_id=sample_id)
        await act(client, draft, "review_sample", sample_id=sample_id, approved=True,
                  override_reason=reason, expected=409)
        draft = await act(client, draft, "transcribe_sample", sample_id=sample_id)
        before = next(sample for sample in draft["samples"] if sample["sample_id"] == sample_id)
        assert before["dialogue_matches"] is False
        await act(client, draft, "review_sample", sample_id=sample_id, approved=True,
                  override_reason="  ", expected=409)
        draft = await act(client, draft, "review_sample", sample_id=sample_id, approved=True, override_reason=reason)
        after = next(sample for sample in draft["samples"] if sample["sample_id"] == sample_id)
        assert after["dialogue_override"]["operator_id"] == scenario.author
        assert after["dialogue_override"]["reason"] == reason
        assert datetime.fromisoformat(after["dialogue_override"]["created_at"]).tzinfo

    pending = await act(client, draft, "submit")
    review = await client.get(f"/api/media-templates/admin/{pending['edition_id']}", headers={"X-Test-User": scenario.admin})
    assert review.status_code == 200, review.text
    audits = review.json()["workshop_sample_reviews"]
    assert [(row["expected_dialogue"], row["transcript"]) for row in audits] == [
        ("欢迎品尝。", "欢迎品偿。"), ("", "。"),
    ]
    assert audits[0]["dialogue_override"]["reason"] == "人工试听确认同音字误识。"
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, pending["edition_id"])
        pinned = await media_templates.pin(db, edition, "video")
    assert all("workshop_review" not in sample for sample in pinned["motion_spec"]["samples"])
    assert "<d>[Chinese] 欢迎品尝。</d>" in pinned["motion_spec"]["samples"][0]["prompt"]


@pytest.mark.parametrize("prompt,lines,expected_code", [
    ("<d>[English] Hello.</d>", [], "MOTION_WORKSHOP_DIALOGUE_TAG_MISMATCH"),
    ("<D>[English] Hello.</D>", ["Hello."], "MOTION_WORKSHOP_DIALOGUE_TAG_FORMAT"),
    ("The hero speaks.", ["<d>Hi</d>"], "MOTION_WORKSHOP_DIALOGUE_LINE_FORMAT"),
])
def test_sample_dialogue_rejects_malformed_tags_or_dialogue_in_silent_take(prompt, lines, expected_code):
    with pytest.raises(LightError) as caught:
        motion_workshop.sample_dialogue_prompt(prompt, lines)
    assert caught.value.code == expected_code


async def _sample_draft(client, scenario, monkeypatch, **plan_fields):
    draft, session = await setup(client, scenario, monkeypatch)
    source = await asset(scenario, session, "video/mp4")
    whitebox = await asset(scenario, session, "video/mp4")
    monkeypatch.setattr(media, "start_whitebox", AsyncMock(
        return_value={"job_id": "wan", "status": "completed", "asset_id": whitebox}))
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(return_value=FACTS))
    output = await asset(scenario, session, "video/mp4")
    video = AsyncMock(return_value={"job_id": "h3", "status": "completed", "asset_id": output})
    monkeypatch.setattr(media, "start_sample", video)
    draft = await patch(client, draft, source_asset_id=source)
    draft = await act(client, draft, "start_whitebox")
    draft = await act(client, draft, "review_whitebox", approved=True)
    plan = {"id": "take", "idea": "夜市灯笼", "prompt": "Silent take.", "mapping": {"carried": "灯笼"},
            "no_speech": True, **plan_fields}
    draft = await patch(client, draft, rules={**RULES, "needs": {"hero_image": "optional", "product_image": "required"}}, sample_plans=[plan])
    return draft, session, video


def _image_provider(monkeypatch, polls):
    async def accept(_ctx, prompt, role_key, save):
        assert len(role_key) < 100
        role = "hero_image" if "主角参考照" in prompt else "product_image"
        assert await save({"role": role, "task_id": f"private-{role}", "role_key": role_key})
        return {"status": "pending"}

    submit = AsyncMock(side_effect=accept)
    monkeypatch.setattr(images, "start_image", submit)
    monkeypatch.setattr(images, "poll_image", AsyncMock(side_effect=polls))
    return submit


async def test_sample_two_async_images_complete_across_reload_and_replayed_request(client, scenario, monkeypatch):
    draft, session, video = await _sample_draft(client, scenario, monkeypatch)
    hero, product = [await asset(scenario, session, "image/png") for _ in range(2)]
    calls = []

    async def poll(_ctx, receipt):
        role = receipt["role"]
        calls.append(role)
        if role == "product_image" and calls.count(role) == 1:
            return {"status": "pending"}
        return {"status": "ready", "asset_id": hero if role == "hero_image" else product}

    submit = _image_provider(monkeypatch, poll)
    identity = "r" * 64
    draft = await act(client, draft, "start_sample", sample_id="take", request_id=identity, advance=False)
    assert draft["active"]["status"] == "preparing_images"
    submit.assert_not_awaited()
    draft = await act(client, draft, "refresh")
    assert submit.await_count == 2 and video.await_count == 0
    assert {item["role"] for item in draft["active"]["image_tasks"]} == {"hero_image", "product_image"}
    assert "private-" not in str(draft)
    reloaded = (await client.get(f"{BASE}/{draft['id']}")).json()
    draft = await act(client, reloaded, "refresh")
    assert draft["sample_images"]["take"][0]["asset_id"] == hero
    draft = await act(client, draft, "refresh")
    assert draft["active"] is None and draft["samples"][0]["status"] == "completed"
    assert draft["samples"][0]["image_sources"] == {"hero_image": "generated", "product_image": "generated"}
    assert video.await_args.args[6]["hero_image"]["asset_id"] == hero
    assert video.await_args.args[6]["product_image"]["asset_id"] == product
    assert video.await_args.args[7].endswith(identity)
    draft = await patch(client, draft, title="改名后回放旧请求")
    draft = await act(client, draft, "start_sample", sample_id="take", request_id=identity, advance=False)
    assert draft["active"] is None and submit.await_count == 2
    video.assert_awaited_once()
    async with get_db_session() as db:
        stored = await db.get(MotionWorkshop, draft["id"])
        persisted = stored.data["sample_image_attempts"][identity]["image_tasks"]
        assert persisted["product_image"]["receipt"]["task_id"] == "private-product_image"
    assert "private-" not in str(draft)


async def test_sample_image_failure_retains_other_image_for_uploaded_replacement(client, scenario, monkeypatch):
    draft, session, video = await _sample_draft(client, scenario, monkeypatch)
    hero, replacement = [await asset(scenario, session, "image/png") for _ in range(2)]

    async def poll(_ctx, receipt):
        if receipt["role"] == "hero_image":
            return {"status": "ready", "asset_id": hero}
        return {"status": "failed", "reason": "image_task_failed"}

    submit = _image_provider(monkeypatch, poll)
    draft = await act(client, draft, "start_sample", sample_id="take")
    draft = await act(client, draft, "refresh")
    assert draft["active"] is None and draft["samples"][0]["status"] == "failed"
    assert draft["samples"][0]["image_error"] == {"role": "product_image", "reason": "image_task_failed"}
    assert draft["sample_images"]["take"][0]["asset_id"] == hero
    video.assert_not_awaited()
    plan = {**draft["sample_plans"][0], "product_image_id": replacement}
    draft = await patch(client, draft, sample_plans=[plan])
    draft = await act(client, draft, "start_sample", sample_id="take")
    assert draft["samples"][0]["image_sources"] == {"hero_image": "generated", "product_image": "uploaded"}
    video.assert_awaited_once()
    assert video.await_args.args[6]["hero_image"]["asset_id"] == hero and submit.await_count == 2
    draft = await patch(client, draft, sample_plans=[{**plan, "hero_image_id": hero}])
    draft = await act(client, draft, "start_sample", sample_id="take")
    assert draft["samples"][0]["image_sources"] == {"hero_image": "generated", "product_image": "uploaded"}
    assert submit.await_count == 2
    draft = await patch(client, draft, sample_plans=[{**plan, "prompt": "Silent take in a new visual style."}])
    assert not draft["sample_images"]
    await act(client, draft, "start_sample", sample_id="take")
    assert submit.await_count == 3


async def test_sample_with_uploaded_hero_only_generates_product_role(client, scenario, monkeypatch):
    draft, session, video = await _sample_draft(client, scenario, monkeypatch)
    hero, product = [await asset(scenario, session, "image/png") for _ in range(2)]
    draft = await patch(client, draft, sample_plans=[{**draft["sample_plans"][0], "hero_image_id": hero}])

    async def poll(_ctx, receipt):
        assert receipt["role"] == "product_image"
        return {"status": "ready", "asset_id": product}

    submit = _image_provider(monkeypatch, poll)
    draft = await act(client, draft, "start_sample", sample_id="take")
    draft = await act(client, draft, "refresh")
    assert draft["samples"][0]["image_sources"] == {"hero_image": "uploaded", "product_image": "generated"}
    assert video.await_args.args[6]["hero_image"]["asset_id"] == hero
    assert video.await_args.args[6]["product_image"]["asset_id"] == product
    submit.assert_awaited_once()
    video.assert_awaited_once()


async def test_sample_images_can_be_left_to_the_video_model(client, scenario, monkeypatch):
    draft, _session, video = await _sample_draft(client, scenario, monkeypatch)
    submit = _image_provider(monkeypatch, AsyncMock())
    plan = {**draft["sample_plans"][0], "hero_image_mode": "model", "product_image_mode": "model"}
    draft = await patch(client, draft, sample_plans=[plan])
    draft = await act(client, draft, "start_sample", sample_id="take")
    submit.assert_not_awaited()
    video.assert_awaited_once()
    assert all(image["source"] == "none" for image in video.await_args.args[6].values())
    assert draft["samples"][0]["image_sources"] == {}

    draft = await patch(client, draft, sample_plans=[{**plan, "hero_image_mode": "upload"}])
    await act(client, draft, "start_sample", sample_id="take", expected=422)
    submit.assert_not_awaited()


async def test_motion_description_may_be_left_blank(client, scenario, monkeypatch):
    draft, _session, _video = await _sample_draft(client, scenario, monkeypatch)
    draft = await patch(client, draft, rules={**RULES, "action": ""}, sample_plans=draft["sample_plans"])
    assert draft["rules"]["action"] == ""
    plans = [motion_workshop.SamplePlan.model_validate(plan) for plan in draft["sample_plans"]]
    assert motion_workshop.specification(draft, plans).segments[0].action == motion_workshop.ACTION_FROM_WHITEBOX


async def test_template_names_its_own_reference_pictures(client, scenario, monkeypatch):
    draft, session, video = await _sample_draft(client, scenario, monkeypatch)
    submit = _image_provider(monkeypatch, AsyncMock())
    chaser, drink = [await asset(scenario, session, "image/png") for _ in range(2)]
    slots = {"needs": {"chaser": "optional", "drink_a": "required", "drink_b": "optional"},
             "need_names": {"chaser": "追的人", "drink_a": "第一款饮品", "drink_b": "第二款饮品"}}
    unnamed = await client.patch(f"{BASE}/{draft['id']}", json={
        "revision": draft["revision"], "rules": {**RULES, "needs": {"chaser": "optional"}}})
    assert unnamed.status_code == 422
    plan = {**draft["sample_plans"][0], "extra_images": {
        "chaser": {"mode": "upload", "asset_id": chaser}, "drink_a": {"mode": "upload", "asset_id": drink},
        "drink_b": {"mode": "model"}}}
    draft = await patch(client, draft, rules={**RULES, **slots}, sample_plans=[plan])
    draft = await act(client, draft, "start_sample", sample_id="take")
    submit.assert_not_awaited()
    sent = video.await_args.args[6]
    assert list(sent) == ["chaser", "drink_a", "drink_b"] and sent["chaser"]["name"] == "追的人"
    assert [image.get("asset_id") for image in sent.values()] == [chaser, drink, None]
    assert draft["samples"][0]["image_sources"] == {"chaser": "uploaded", "drink_a": "uploaded"}

    draft = await patch(client, draft, rules={**RULES, "needs": {}}, sample_plans=[draft["sample_plans"][0]])
    draft = await act(client, draft, "start_sample", sample_id="take")
    assert video.await_args.args[6] == {} and draft["samples"][0]["image_sources"] == {}


@pytest.mark.parametrize("exit_action", ["cancel", "abandon_unknown", "second_tab", "pause"])
async def test_sample_image_poll_releases_lock_and_late_result_cannot_relaunch(client, scenario, monkeypatch, exit_action):
    draft, session, video = await _sample_draft(client, scenario, monkeypatch)
    hero, product = [await asset(scenario, session, "image/png") for _ in range(2)]
    started, release = asyncio.Event(), asyncio.Event()

    async def poll(_ctx, receipt):
        if receipt["role"] == "hero_image":
            started.set()
            await release.wait()
        return {"status": "ready", "asset_id": hero if receipt["role"] == "hero_image" else product}

    submit = _image_provider(monkeypatch, poll)
    draft = await act(client, draft, "start_sample", sample_id="take")
    pending = asyncio.create_task(act(client, draft, "refresh"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        reloaded = (await client.get(f"{BASE}/{draft['id']}")).json()
        if exit_action == "second_tab":
            other_tab = await asyncio.wait_for(act(client, reloaded, "refresh"), timeout=5)
            assert other_tab["active"]["status"] == "preparing_images"
            assert images.poll_image.await_count == 1
        elif exit_action == "pause":
            monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
            other_tab = await asyncio.wait_for(act(client, reloaded, "refresh"), timeout=5)
            assert other_tab["active"] == reloaded["active"]
            assert images.poll_image.await_count == 1
        else:
            if exit_action == "abandon_unknown":
                await act(client, reloaded, exit_action, resolution_reason="未返回图片。", expected=409)
                monkeypatch.setattr(motion_workshop, "IMAGE_WAIT_SECONDS", 0)
                reloaded = (await client.get(f"{BASE}/{draft['id']}")).json()
                assert reloaded["active"]["can_abandon"] is True
                await act(client, reloaded, exit_action, resolution_reason="", expected=422)
            retired = await asyncio.wait_for(act(client, reloaded, exit_action, resolution_reason="等候过久。"), timeout=5)
            assert retired["active"] is None
            await patch(client, retired, title="可以继续编辑")
    finally:
        release.set()
        final = await asyncio.wait_for(pending, timeout=5)
    assert submit.await_count == 2
    if exit_action == "second_tab":
        assert final["active"] is None and final["samples"][0]["status"] == "completed"
        assert images.poll_image.await_count == 2
        video.assert_awaited_once()
    elif exit_action == "pause":
        assert final["active"]["status"] == "preparing_images"
        assert final["sample_images"]["take"][0]["asset_id"] == hero
        video.assert_not_awaited()
        monkeypatch.delenv("OPENBOX_MOTION_ADMISSIONS_PAUSED")
        done = await act(client, final, "refresh")
        assert done["active"] is None and done["samples"][0]["status"] == "completed"
        video.assert_awaited_once()
        assert submit.await_count == 2
    else:
        assert final["active"] is None and final["samples"][0]["status"] == "cancelled"
        video.assert_not_awaited()


async def test_old_accepted_image_has_safe_exit_without_resubmitting(client, scenario, monkeypatch):
    draft, _session, video = await _sample_draft(client, scenario, monkeypatch)
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {**row.data, "active": {"action": "start_sample", "sample_id": "take", "key": "old-key",
                    "request_id": "old-request", "status": "outcome_unknown",
                    "accepted_hero": {"task_id": "private-legacy"}}}
    draft = (await client.get(f"{BASE}/{draft['id']}")).json()
    assert draft["active"]["status"] == "preparing_images" and "private-legacy" not in str(draft)
    draft = await act(client, draft, "cancel")
    assert draft["active"] is None
    images.start_image.assert_not_awaited()
    video.assert_not_awaited()


async def test_pause_blocks_workshop_admissions_and_keeps_prior_generation_recoverable(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    source, whitebox = [await asset(scenario, session, "video/mp4") for _ in range(2)]
    start = AsyncMock(return_value={"job_id": "already-admitted", "status": "queued"})
    poll = AsyncMock(return_value={"job_id": "already-admitted", "status": "completed", "asset_id": whitebox})
    monkeypatch.setattr(media, "start_whitebox", start)
    monkeypatch.setattr(media, "status", poll)
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(return_value=FACTS))
    draft = await patch(client, draft, source_asset_id=source)
    request_id = uuid4().hex
    draft = await act(client, draft, "start_whitebox", request_id=request_id)

    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
    replay = await act(client, draft, "start_whitebox", request_id=request_id)
    assert replay["revision"] == draft["revision"] and replay["active"] == draft["active"]
    for action in ("start_whitebox", "start_sample", "draft_rules", "transcribe_sample", "submit",
                   "reopen", "withdraw", "review_whitebox", "review_sample"):
        blocked = await act(client, draft, action, expected=503)
        assert blocked["detail"]["code"] == "MOTION_ADMISSIONS_PAUSED"
    url = f"{BASE}/{draft['id']}"
    for method, endpoint, options in (
        ("POST", BASE, {"json": {"title": "暂停期间的新工坊"}}),
        ("PATCH", url, {"json": {"revision": draft["revision"], "title": "暂停期间的编辑"}}),
        ("DELETE", url, {}),
        ("POST", f"{url}/assist", {"json": {"target": "rules"}}),
        ("POST", f"{url}/chat", {"json": {"step": "source", "messages": [{"role": "user", "content": "调整节奏"}]}}),
    ):
        blocked = await client.request(method, endpoint, **options)
        assert blocked.status_code == 503, blocked.text
        assert blocked.json()["detail"]["code"] == "MOTION_ADMISSIONS_PAUSED"
    current = await client_get(client, draft)
    assert current["active"] is not None
    poll.assert_not_awaited()
    done = await act(client, current, "refresh")
    assert done["active"] is None and done["whitebox"]["asset_id"] == whitebox
    start.assert_awaited_once()
    poll.assert_awaited_once()


async def test_pause_keeps_queued_image_attempt_readable_and_cancellable(client, scenario, monkeypatch):
    draft, _session, video = await _sample_draft(client, scenario, monkeypatch)
    submit = _image_provider(monkeypatch, AsyncMock())
    request_id = uuid4().hex
    operation = await act(client, draft, "start_sample", sample_id="take", request_id=request_id, advance=False)
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
    tabs = await asyncio.gather(*(act(client, operation, "refresh") for _ in range(2)))
    assert all(tab == operation for tab in tabs)
    replay = await act(client, operation, "start_sample", sample_id="take", request_id=request_id, advance=False)
    assert replay == operation
    submit.assert_not_awaited()
    images.poll_image.assert_not_awaited()
    cancelled = await act(client, operation, "cancel")
    monkeypatch.delenv("OPENBOX_MOTION_ADMISSIONS_PAUSED")
    refreshed = await act(client, cancelled, "refresh")
    assert refreshed["active"] is None and refreshed["samples"][0]["status"] == "cancelled"
    submit.assert_not_awaited()
    video.assert_not_awaited()


async def test_pause_after_image_claim_restores_its_unsent_role(client, scenario, monkeypatch):
    draft, session, video = await _sample_draft(client, scenario, monkeypatch, hero_image_mode="model")
    product = await asset(scenario, session, "image/png")
    submit = _image_provider(monkeypatch, AsyncMock(return_value={"status": "ready", "asset_id": product}))
    draft = await act(client, draft, "start_sample", sample_id="take", advance=False)
    context = motion_workshop._ctx

    async def context_then_pause(db, row):
        ctx = await context(db, row)
        monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
        return ctx

    monkeypatch.setattr(motion_workshop, "_ctx", context_then_pause)
    parked = await act(client, draft, "refresh")
    assert parked["active"]["image_tasks"] == draft["active"]["image_tasks"]
    submit.assert_not_awaited()
    images.poll_image.assert_not_awaited()
    video.assert_not_awaited()
    monkeypatch.setattr(motion_workshop, "_ctx", context)
    monkeypatch.delenv("OPENBOX_MOTION_ADMISSIONS_PAUSED")

    accepted = await act(client, parked, "refresh")
    assert accepted["active"]["status"] == "preparing_images"
    submit.assert_awaited_once()
    finished = await act(client, accepted, "refresh")
    assert finished["active"] is None and finished["samples"][0]["status"] == "completed"
    submit.assert_awaited_once()
    video.assert_awaited_once()


@pytest.mark.parametrize("boundary", ["reserved", "provider"])
async def test_pause_between_video_reservation_and_dispatch_resumes_the_same_request(
    client, scenario, monkeypatch, boundary,
):
    draft, _session, video = await _sample_draft(client, scenario, monkeypatch, hero_image_mode="model",
                                                product_image_mode="model")
    submit = _image_provider(monkeypatch, AsyncMock())
    reserve = motion_workshop._advance_sample_images

    async def reserve_then_pause(*args):
        reserved = await reserve(*args)
        assert reserved["status"] == "submitting"
        monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
        return reserved

    async def pause_on_provider(*_args, **_kwargs):
        monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
        motion_workshop.motion_admissions.require_open()

    if boundary == "reserved":
        monkeypatch.setattr(motion_workshop, "_advance_sample_images", reserve_then_pause)
    else:
        monkeypatch.setattr(media, "start_sample", pause_on_provider)
    request_id = uuid4().hex
    draft = await act(client, draft, "start_sample", sample_id="take", request_id=request_id, advance=False)
    deferred = await act(client, draft, "refresh")
    assert deferred["active"]["status"] == "submitting"
    assert "dispatch_deferred" not in deferred["active"]
    assert await act(client, deferred, "refresh") == deferred
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, deferred["id"])
        key = row.data["active"]["key"]
        assert row.data["active"]["dispatch_deferred"] and key.endswith(request_id)
    submit.assert_not_awaited()
    video.assert_not_awaited()

    monkeypatch.delenv("OPENBOX_MOTION_ADMISSIONS_PAUSED")
    monkeypatch.setattr(media, "start_sample", video)
    finished = await act(client, deferred, "refresh")
    assert finished["active"] is None and finished["samples"][0]["status"] == "completed"
    assert await act(client, finished, "refresh") == finished
    video.assert_awaited_once()
    assert video.await_args.args[7] == key


async def test_paused_refresh_does_not_restart_workshop_rules_or_transcription(client, scenario, monkeypatch):
    draft, _session, _video = await _sample_draft(client, scenario, monkeypatch,
                                                  hero_image_mode="model", product_image_mode="model")
    rules = AsyncMock(return_value={"status": "queued"})
    transcript = AsyncMock(return_value={"status": "in_progress"})
    monkeypatch.setattr(media, "draft_rules", rules)
    monkeypatch.setattr(media, "transcribe", transcript)
    draft = await act(client, draft, "start_sample", sample_id="take")
    for action, call in (("draft_rules", rules), ("transcribe_sample", transcript)):
        running = await act(client, draft, action, sample_id="take")
        monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
        assert await act(client, running, "refresh") == running
        call.assert_awaited_once()
        draft = await act(client, running, "cancel")
        assert draft["active"] is None
        monkeypatch.delenv("OPENBOX_MOTION_ADMISSIONS_PAUSED")


async def test_assist_lists_options_then_fills_the_picked_one(client, scenario, monkeypatch):
    from light import motion_workshop_assist as assist

    draft, session = await setup(client, scenario, monkeypatch)
    source, whitebox = [await asset(scenario, session, "video/mp4") for _ in range(2)]
    monkeypatch.setattr(media, "start_whitebox", AsyncMock(return_value={"job_id": "wan-1", "status": "queued"}))
    monkeypatch.setattr(media, "status", AsyncMock(return_value={"job_id": "wan-1", "status": "completed",
                                                                 "asset_id": whitebox}))
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(return_value=FACTS))
    observed = {**RULES, "directions": [], "industry_hints": {}}
    monkeypatch.setattr(media, "draft_rules", AsyncMock(return_value=observed))
    url = f"{BASE}/{draft['id']}/assist"
    draft = await patch(client, draft, source_asset_id=source)
    draft = await act(client, draft, "start_whitebox")
    draft = await act(client, draft, "refresh")
    assert (await client.post(url, json={"target": "rules", "brief": "追逐"})).status_code == 409
    draft = await act(client, draft, "review_whitebox", approved=True)
    assert (await client.post(url, json={"target": "sample"})).status_code == 409

    answers, seen = [], []

    async def ask(ctx, instruction, material, model):
        seen.append(material)
        return model.model_validate(answers.pop(0))

    monkeypatch.setattr(assist, "_ask", ask)
    option = {"title": "最后一份", "summary": "主角护着最后一份商品被熟客追。"}
    answers.append({"options": [option, {"title": "抢座", "summary": "主角护着最后一个座位。"}]})
    listed = await client.post(url, json={"target": "rules", "brief": "餐饮搞笑追逐"})
    assert listed.status_code == 200, listed.text
    assert listed.json()["options"][0] == option and seen[-1]["author_description"] == "餐饮搞笑追逐"
    assert seen[-1]["motion_description"] == RULES["action"]

    answers.append({"core": "主角护住最后一份，熟客紧追不放。", "points": ["主角扛着长条物奔跑", "一群人在后面追"],
                    "directions": [{"name": "反转", "example": "追的人其实是来送东西的"}],
                    "industry_examples": [{"name": "餐饮", "example": "扛着最后一份招牌菜"},
                                          {"name": "不存在的行业", "example": "丢弃"}]})
    filled = await client.post(url, json={"target": "rules", "brief": "餐饮搞笑追逐", "choice": option})
    assert filled.status_code == 200, filled.text
    rules = filled.json()["rules"]
    assert [item["key"] for item in rules["skeleton"]] == ["k1", "k2"] and rules["action"] == RULES["action"]
    assert rules["industry_hints"] == {"餐饮": "扛着最后一份招牌菜"} and seen[-1]["chosen"] == option
    # Nothing is saved until the author saves the filled form.
    assert (await client_get(client, draft))["rules"] is None
    draft = await patch(client, draft, rules=rules)

    prompt = "<Video 1> 提供动作。主角扛着托盘奔跑。(S1) 喊：<d>[Chinese] 这是最后一份！</d>"
    answers.append({"idea": "托盘追逐", "mapping": {"k1": "扛托盘"}, "prompt": prompt})
    answers.append({"idea": "托盘追逐", "mapping": {"k1": "扛托盘", "k2": "食客追", "extra": "忽略"}, "prompt": prompt})
    sample = await client.post(url, json={"target": "sample", "brief": "", "choice": option})
    assert sample.status_code == 200, sample.text
    plan = sample.json()["sample"]
    assert plan["mapping"] == {"k1": "扛托盘", "k2": "食客追"} and not plan["no_speech"]
    assert plan["spoken_lines"] == [{"speaker": "hero", "text": "这是最后一份！"}]
    motion_workshop.SamplePlan(id="one", **plan).check_prompt_dialogue()

    # One step fills the classification; unknown ids are dropped and types follow the taxonomy's order.
    answers.append({"title": "扛着就跑", "scenes": ["visit", "story", "nope"], "industries": ["food", "nope"],
                    "handheld_shape": "huge", "tags": ["追逐", "追逐", "搞笑"]})
    suggested = await client.post(url, json={"target": "publish"})
    assert suggested.status_code == 200, suggested.text
    assert suggested.json()["publish"] == {
        "title": "扛着就跑", "scenes": taxonomy.taxonomy().typed_under("video", ["story", "visit"]),
        "industries": ["food"], "handheld_shape": None, "tags": ["追逐", "搞笑"]}
    assert {option["id"] for option in seen[-1]["type_options"]} >= {"story", "visit"}

    answers.append({"text": "主角死守最后一份。"})
    rewritten = await client.post(url, json={"target": "rewrite", "part": "core", "text": "旧戏核", "brief": "更短"})
    assert rewritten.json() == {"text": "主角死守最后一份。"}
    assert seen[-1]["current_text"] == "旧戏核" and seen[-1]["instruction"] == "更短"
    assert (await client.post(url, json={"target": "rewrite", "part": "point"})).status_code == 422
    answers.append({"idea": "托盘追逐", "mapping": {"k1": "扛托盘", "k2": "食客追"}, "prompt": "<Video 1> 提供动作。主角扛着托盘一路奔跑，全程无对白。"})
    revised = await client.post(url, json={"target": "rewrite", "part": "sample", "sample": plan, "brief": "去掉台词"})
    assert revised.status_code == 200, revised.text
    assert revised.json()["sample"]["no_speech"] and seen[-1]["current_sample"] == plan

    async def broken(*_):
        raise ValueError("bad answer")

    monkeypatch.setattr(assist, "_ask", broken)
    assert (await client.post(url, json={"target": "sample", "choice": option})).status_code == 502


async def test_chat_remembers_the_conversation_and_hands_back_form_content(client, scenario, monkeypatch):
    from light import motion_workshop_assist as assist

    draft, _session, _video = await _sample_draft(client, scenario, monkeypatch)
    url = f"{BASE}/{draft['id']}/chat"
    answers, seen = [], []

    async def ask(ctx, instruction, material, model, messages=None):
        seen.append((material, messages))
        return model.model_validate(answers.pop(0))

    monkeypatch.setattr(assist, "_ask", ask)
    talk = [{"role": "user", "content": "这条是两个模特的穿搭展示"}]
    answers.append({"reply": "明白，两位模特。想突出衣服还是包？"})
    first = await client.post(url, json={"messages": talk, "step": "rules"})
    assert first.status_code == 200, first.text
    assert first.json() == {"reply": "明白，两位模特。想突出衣服还是包？"}
    assert seen[-1][0]["saved_rules"]["core"] == RULES["core"] and seen[-1][0]["step_on_screen"] == "rules"

    talk += [{"role": "assistant", "content": first.json()["reply"]}, {"role": "user", "content": "突出包，帮我填"}]
    kept = RULES["skeleton"][0]["fact"]
    answers.append({"reply": "已按突出手包写好。", "rules": {"core": "两位模特同框展示手包。", "points": [kept, "各提一只包"]}})
    second = await client.post(url, json={"messages": talk, "step": "rules", "on_screen": draft["rules"]})
    rules = second.json()["rules"]
    assert seen[-1][1] == talk and rules["core"] == "两位模特同框展示手包。" and rules["action"] == RULES["action"]
    assert rules["skeleton"][0]["key"] == draft["rules"]["skeleton"][0]["key"] and rules["skeleton"][1]["fact"] == "各提一只包"
    assert rules["skeleton"][1]["key"] not in {item["key"] for item in draft["rules"]["skeleton"]}
    assert (await client_get(client, draft))["rules"] == draft["rules"]  # nothing is saved

    keys = [item["key"] for item in draft["rules"]["skeleton"]]
    sample = {"idea": "两位模特提包走过店门", "mapping": {key: "照做" for key in keys},
              "prompt": "15秒竖屏，动作与镜头完全遵循<Video 1>。S1、S2 是两位女模特，各提一只棕色手包。无人说话。"}
    answers.append({"reply": "写好了。", "sample": sample})
    third = await client.post(url, json={"messages": talk, "step": "samples", "sample_id": "take"})
    assert third.json()["sample"]["no_speech"] is True and third.json()["sample"]["mapping"].keys() == set(keys)

    answers.append({"reply": "写好了。", "sample": {**sample, "mapping": {}}})
    unfit = await client.post(url, json={"messages": talk, "step": "samples"})
    assert unfit.json() == {"reply": "写好了。", "dropped": True}
    assert (await client.post(url, json={"messages": talk[:2], "step": "rules"})).status_code == 422


async def test_chat_decides_every_part_of_the_rules_form(client, scenario, monkeypatch):
    from light import motion_workshop_assist as assist

    draft, _session, _video = await _sample_draft(client, scenario, monkeypatch)
    url = f"{BASE}/{draft['id']}/chat"
    answers = []

    async def ask(ctx, instruction, material, model, messages=None):
        return model.model_validate(answers.pop(0))

    monkeypatch.setattr(assist, "_ask", ask)
    talk = [{"role": "user", "content": "整页都帮我填"}]
    shown = {**draft["rules"], "needs": {"hero_image": "optional", "product_image": "optional"}}
    label = taxonomy.taxonomy().label("food")
    answers.append({"reply": "整页写好了。", "rules": {
        "core": "主角护住最后一份。",
        "points": [{"fact": draft["rules"]["skeleton"][0]["fact"], "limit": "物件始终在肩上"}, "最后一份不被抢走"],
        "directions": [{"name": "反转", "example": "其实是送给追的人"}],
        "industry_examples": [{"name": label, "example": "扛着招牌菜跑"}, {"name": "不存在的行业", "example": "x"}],
        "pictures": [{"key": "hero_image", "name": "店员", "required": True}, {"name": "招牌菜", "required": False}],
        "motion": "", "speaking": [{"from_sec": 1, "to_sec": 99, "speaker": "店员"}],
    }})
    filled = (await client.post(url, json={"messages": talk, "step": "rules", "on_screen": shown})).json()["rules"]
    assert filled["core"] == "主角护住最后一份。" and filled["action"] == ""
    assert filled["skeleton"][0]["key"] == draft["rules"]["skeleton"][0]["key"]
    assert filled["skeleton"][0]["physical"] == "物件始终在肩上" and filled["skeleton"][1]["fact"] == "最后一份不被抢走"
    assert filled["directions"] == [{"name": "反转", "example": "其实是送给追的人"}]
    assert filled["industry_hints"] == {label: "扛着招牌菜跑"}
    assert filled["needs"] == {"hero_image": "required", "picture_1": "optional"}
    assert filled["need_names"] == {"hero_image": "店员", "picture_1": "招牌菜"}
    assert [{key: item[key] for key in ("from_sec", "to_sec", "speaker")} for item in filled["speech"]] == [
        {"from_sec": 1.0, "to_sec": float(draft["duration_sec"]), "speaker": "店员"}]  # clipped to the template

    answers.append({"reply": "只改戏核。", "rules": {"core": "换个说法。", "points": ["最后一份不被抢走"]}})
    kept = (await client.post(url, json={"messages": talk, "step": "rules", "on_screen": filled})).json()["rules"]
    assert kept["directions"] == filled["directions"] and kept["needs"] == filled["needs"]  # null keeps the form


def test_chat_fills_one_sample_part_per_segment():
    from light import motion_workshop_chat as chat

    rules = {"skeleton": [{"key": "all", "fact": "全程扛着"}, {"key": "late", "fact": "结尾举起", "segment": 2}]}
    prompt = "跟随 <Video 1> 的动作与镜头，主角是店员，扛着托盘。"
    fill = chat._Sample(idea="托盘接力", continuity="店员穿白衬衫，在小面馆里。", segments=[
        chat._SamplePart(mapping={"all": "扛托盘"}, prompt=prompt + "无人说话。"),
        chat._SamplePart(mapping={"all": "扛托盘", "late": "举起碗"}, prompt=prompt + "店员说 <d>[Chinese] 来咯</d>"),
    ])
    sample = chat._filled_sample(rules, fill, 2)
    assert sample["continuity"] == "店员穿白衬衫，在小面馆里。" and sample["prompt"] == ""
    assert [part["mapping"] for part in sample["segments"]] == [{"all": "扛托盘"}, {"all": "扛托盘", "late": "举起碗"}]
    assert sample["segments"][0]["no_speech"] and sample["segments"][1]["spoken_lines"] == [{"speaker": "hero", "text": "来咯"}]
    spoken = fill.model_copy(update={"segments": [
        chat._SamplePart(mapping={"all": "扛托盘"}, prompt=prompt, lines=["欢迎光临", "今天的面刚出锅"]),
        chat._SamplePart(mapping={"all": "扛托盘", "late": "举起碗"}, prompt=prompt, lines=[]),
    ]})
    parts = chat._filled_sample(rules, spoken, 2)["segments"]
    assert parts[0]["no_speech"] is False and [line["text"] for line in parts[0]["spoken_lines"]] == ["欢迎光临", "今天的面刚出锅"]
    assert parts[1]["no_speech"] is True and parts[1]["spoken_lines"] == []
    single = chat._filled_sample({"skeleton": [{"key": "all", "fact": "全程扛着"}]},
                                 chat._Sample(idea="一段", mapping={"all": "扛托盘"}, prompt=prompt, lines=["来咯"]), 1)
    assert single["spoken_lines"] == [{"speaker": "hero", "text": "来咯"}] and single["no_speech"] is False
    assert single["prompt"] == prompt
    with pytest.raises(ValueError):  # the second segment's own point is missing
        chat._filled_sample(rules, fill.model_copy(update={"segments": [fill.segments[0], fill.segments[0]]}), 2)
    with pytest.raises(ValueError):  # what the parts share is needed
        chat._filled_sample(rules, fill.model_copy(update={"continuity": " "}), 2)
    with pytest.raises(ValueError):  # one part per segment
        chat._filled_sample(rules, fill.model_copy(update={"segments": fill.segments[:1]}), 2)


def test_chat_times_the_originals_lines_from_the_part_the_template_uses():
    from light import motion_workshop_chat as chat

    data = {"duration_sec": 28, "start_sec": 2, "segment_starts": [2, 18.7]}
    sentences = [{"from_sec": 0.5, "to_sec": 1.5, "text": "片头"}, {"from_sec": 3, "to_sec": 5, "text": "来碗面"},
                 {"from_sec": 19.7, "to_sec": 21, "text": "好嘞"}, {"from_sec": 40, "to_sec": 41, "text": "片尾"}]
    assert chat._source_sentences(data, sentences) == [
        {"from_sec": 1, "to_sec": 3, "text": "来碗面", "segment": 1, "segment_from_sec": 1},
        {"from_sec": 16, "to_sec": 17.3, "text": "好嘞", "segment": 2, "segment_from_sec": 1},
    ]


async def test_chat_listens_to_the_original_when_asked(client, scenario, monkeypatch):
    from light import motion_workshop_assist as assist

    draft, _session, _video = await _sample_draft(client, scenario, monkeypatch)
    transcribe = AsyncMock(return_value={"job_id": "stt", "status": "completed", "text": "来碗面",
                                         "sentences": [{"from_sec": 1, "to_sec": 2, "text": "来碗面"}]})
    monkeypatch.setattr(media, "transcribe", transcribe)
    seen = []

    async def ask(ctx, instruction, material, model, messages=None):
        seen.append(material)
        if not material["heard"]:
            return model.model_validate({"reply": "我听一下原片。", "listen": ["source", "whitebox"]})
        return model.model_validate({"reply": "原片说的是「来碗面」。"})

    monkeypatch.setattr(assist, "_ask", ask)
    talk = [{"role": "user", "content": "原片说了什么"}]
    answer = await client.post(f"{BASE}/{draft['id']}/chat", json={"messages": talk, "step": "samples"})
    assert answer.status_code == 200, answer.text
    assert answer.json()["reply"] == "原片说的是「来碗面」。" and answer.json()["heard"] == ["source"]
    assert "whitebox" not in seen[0]["can_listen"] and "source" in seen[0]["can_listen"]
    assert seen[-1]["heard"]["source"]["text"] == "来碗面"
    assert transcribe.await_count == 1  # the silent whitebox is never sent to transcription
    again = await client.post(f"{BASE}/{draft['id']}/chat", json={"messages": talk, "step": "samples", "heard": ["source"]})
    assert again.status_code == 200 and len(seen) == 3 and seen[-1]["heard"]["source"]["text"] == "来碗面"


async def test_chat_sets_the_samples_pictures_from_attached_photos(client, scenario, monkeypatch):
    import io

    from PIL import Image

    from light import motion_workshop_assist as assist

    draft, session, _video = await _sample_draft(client, scenario, monkeypatch)
    photo = await asset(scenario, session, "image/png")
    png = io.BytesIO()
    Image.new("RGB", (40, 40), "blue").save(png, "PNG")

    async def get_object(key, **_):
        return png.getvalue()

    monkeypatch.setattr(scenario.objects, "get_object", get_object, raising=False)
    seen = []

    async def ask(ctx, instruction, material, model, messages=None):
        seen.append(material)
        return model.model_validate({"reply": "用你的照片当商品图。", "sample": {
            "idea": "夜市灯笼", "mapping": {"carried": "灯笼"}, "prompt": "跟随 <Video 1> 的动作，主角提着灯笼走过夜市。",
            "lines": [], "pictures": [
                {"key": "product_image", "source": "upload", "file": "result.png"},
                {"key": "hero_image", "source": "model"},
                {"key": "hero_image_2", "source": "generate"},
            ]}})

    monkeypatch.setattr(assist, "_ask", ask)
    talk = [{"role": "user", "content": "这是我的灯笼，用它", "attachments": [photo]}]
    answer = await client.post(f"{BASE}/{draft['id']}/chat", json={"messages": talk, "step": "samples"})
    assert answer.status_code == 200, answer.text
    sample = answer.json()["sample"]
    assert sample["product_image_mode"] == "upload" and sample["product_image_id"] == photo
    assert sample["hero_image_mode"] == "model" and sample["hero_image_id"] is None
    assert "extra_images" not in sample and sample["no_speech"] is True
    assert seen[0]["attached_pictures"] == ["result.png"]
    assert seen[0]["saved_rules"]["reference_pictures"]["product_image"]["need"] == "required"


async def test_chat_reads_attached_pictures_and_documents(client, scenario, monkeypatch):
    import io

    from PIL import Image

    from light import motion_workshop_assist as assist

    draft, session, _video = await _sample_draft(client, scenario, monkeypatch)
    url = f"{BASE}/{draft['id']}/chat"
    picture, script = await asset(scenario, session, "image/png"), await asset(scenario, session, "text/plain")
    png = io.BytesIO()
    Image.new("RGB", (3000, 1000), "red").save(png, "PNG")
    files = {picture: png.getvalue(), script: "第一句：来碗面。".encode()}

    async def get_object(key, **_):
        return files[key]

    monkeypatch.setattr(scenario.objects, "get_object", get_object, raising=False)
    seen = []

    async def ask(ctx, instruction, material, model, messages=None):
        seen.append((material, messages))
        return model.model_validate({"reply": "看到了红色的图和台词。"})

    monkeypatch.setattr(assist, "_ask", ask)
    talk = [{"role": "user", "content": "参考这张图和台词", "attachments": [picture, script]}]
    answer = await client.post(url, json={"messages": talk, "step": "samples"})
    assert answer.status_code == 200, answer.text
    material, messages = seen[-1]
    # Two files with one name stay apart, so a picture can be named exactly.
    assert messages[0]["content"].endswith(f"[附件：result.png、result.png ({script[-6:]})]") and "attachments" not in messages[0]
    image = messages[0]["_images"][0]
    assert image.startswith("data:image/jpeg;base64,")
    import base64
    assert Image.open(io.BytesIO(base64.b64decode(image.split(",", 1)[1]))).size == (1600, 533)
    assert material["attachments"] == {f"result.png ({script[-6:]})": {"text": "第一句：来碗面。"}}
    assert material["attached_pictures"] == ["result.png"]

    other = await client.post(url, json={"messages": [{**talk[0], "attachments": ["asset_missing"]}], "step": "samples"})
    assert other.status_code == 422
    many = [f"asset_{index}" for index in range(7)]
    assert (await client.post(url, json={"messages": [{**talk[0], "attachments": many}], "step": "samples"})).status_code == 422


async def test_chat_reads_the_whole_page_and_watches_clips_on_request(client, scenario, monkeypatch):
    from types import SimpleNamespace
    from light import motion_workshop_assist as assist, motion_workshop_chat as chat

    draft, _session, _video = await _sample_draft(client, scenario, monkeypatch)
    url = f"{BASE}/{draft['id']}/chat"
    answers, seen, watched = [], [], []

    async def ask(ctx, instruction, material, model, messages=None):
        seen.append(material)
        return model.model_validate(answers.pop(0))

    async def analyze(ctx, asset_id, *, text_only):
        watched.append(asset_id)
        return SimpleNamespace(metadata={"status": "completed", "analysis": {
            "structure": [{"from_sec": 0, "to_sec": 4, "what": "两人从左走到右"}], "visual_style": "固定机位全身"}})

    monkeypatch.setattr(assist, "_ask", ask)
    monkeypatch.setattr(chat.media, "_analyze", analyze)
    monkeypatch.setattr(chat.media, "_scope", AsyncMock())
    monkeypatch.setattr(chat.media, "cuts", AsyncMock(return_value=[4.9, 6.4]))
    talk = [{"role": "user", "content": "白模里一共切了几次镜头"}]
    answers += [{"reply": "我先看一下白模。", "look": ["whitebox", "sample"]}, {"reply": "看到一段，没有切镜头。"}]
    first = await client.post(url, json={"messages": talk, "step": "rules"})
    assert first.status_code == 200, first.text
    assert first.json() == {"reply": "看到一段，没有切镜头。", "seen": ["whitebox"]}
    assert seen[0]["can_watch"] == ["source", "whitebox"] and seen[0]["videos"] == {}
    assert seen[1]["videos"]["whitebox"]["structure"][0]["what"] == "两人从左走到右"
    assert seen[1]["videos"]["whitebox"]["hard_cuts_at_sec"] == [4.9, 6.4]
    page = seen[0]["page"]
    assert page["title"] == draft["title"] and page["whitebox"]["approved"] is True
    assert "source_asset_id" not in page and "media_url" not in json.dumps(seen[0])
    assert seen[0]["saved_samples"][0]["idea"] == draft["sample_plans"][0]["idea"]

    answers.append({"reply": "还是没有切镜头。"})
    again = await client.post(url, json={"messages": talk, "step": "rules", "seen": ["whitebox"]})
    assert again.json()["seen"] == ["whitebox"] and seen[-1]["videos"]["whitebox"]["visual_style"] == "固定机位全身"
    assert len(watched) == 2 and len(set(watched)) == 1



async def test_original_soundtrack_validates_source_and_dialogue_then_archives_only_safe_review_details(
    client, scenario, monkeypatch,
):
    from light import motion_soundtrack, motion_voice

    draft, session, video = await _sample_draft(client, scenario, monkeypatch)
    assert not draft.get("use_original_soundtrack")
    url = f"{BASE}/{draft['id']}"
    probe = AsyncMock(side_effect=motion_soundtrack.UnavailableSoundtrack(motion_soundtrack.SOURCE_ERROR))
    monkeypatch.setattr(motion_soundtrack, "validate_source", probe)
    refused = await client.patch(url, json={"revision": draft["revision"], "use_original_soundtrack": True})
    assert refused.status_code == 422 and "MOTION_WORKSHOP_SOUNDTRACK_SOURCE" in refused.text
    probe.side_effect = None
    spoken = {**draft["sample_plans"][0], "prompt": "(S1) says <d>[English] Hi.</d>",
              "no_speech": False, "spoken_lines": [{"speaker": "hero", "text": "Hi."}]}
    refused = await client.patch(url, json={"revision": draft["revision"], "use_original_soundtrack": True,
                                           "sample_plans": [spoken]})
    assert refused.status_code == 422 and "MOTION_WORKSHOP_SOUNDTRACK_DIALOGUE" in refused.text
    draft = await patch(client, draft, use_original_soundtrack=True)
    voice = await asset(scenario, session, "audio/wav", source="user")
    with monkeypatch.context() as scoped:
        inspect = AsyncMock(side_effect=AssertionError("original soundtrack must reject before probing audio"))
        scoped.setattr(motion_voice, "workshop_voice_facts", inspect)
        refused = await client.patch(url, json={"revision": draft["revision"],
                                               "voice_reference": {"kind": "upload", "asset_id": voice}})
        assert refused.status_code == 422 and "MOTION_WORKSHOP_SOUNDTRACK_VOICE" in refused.text
        inspect.assert_not_awaited()
    refused = await client.patch(url, json={"revision": draft["revision"], "sample_plans": [spoken]})
    assert refused.status_code == 422 and "MOTION_WORKSHOP_SOUNDTRACK_DIALOGUE" in refused.text

    plan = draft["sample_plans"][0]
    second = {**plan, "id": "second", "idea": "纸伞", "mapping": {"carried": "纸伞"}}
    draft = await patch(client, draft, sample_plans=[plan, second], scene="story")
    one, two = [await asset(scenario, session, "video/mp4") for _ in range(2)]
    video.side_effect = [
        {"job_id": "mixed-1", "status": "completed", "asset_id": one},
        {"job_id": "mixed-2", "status": "completed", "asset_id": two},
    ]
    transcribe = AsyncMock(return_value={"status": "completed", "text": "音乐里的歌词"})
    monkeypatch.setattr(media, "transcribe", transcribe)
    for sample_id in (plan["id"], second["id"]):
        draft = await act(client, draft, "start_sample", sample_id=sample_id)
        assert video.await_args.kwargs["soundtrack"] == {"asset_id": draft["source_asset_id"], "start_sec": 0}
        draft = await act(client, draft, "transcribe_sample", sample_id=sample_id)
        draft = await act(client, draft, "review_sample", sample_id=sample_id, approved=True)
    transcribe.assert_not_awaited()
    pending = await act(client, draft, "submit")
    assert probe.await_count == 3  # invalid initial choice, valid choice, and publication recheck
    review = await client.get(f"/api/media-templates/admin/{pending['edition_id']}", headers={"X-Test-User": scenario.admin})
    assert review.status_code == 200 and review.json()["uses_original_soundtrack"] is True
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, pending["edition_id"])
        pinned = await media_templates.pin(db, edition, "video")
    assert edition.motion_spec["use_original_soundtrack"] and edition.motion_spec["source"]["soundtrack_start_sec"] == 0
    assert pinned["motion_spec"]["use_original_soundtrack"] is True
    assert edition.motion_spec["source"]["original_key"] not in review.text
    assert "source" not in pinned["motion_spec"]
    assert not {"original_key", "soundtrack_start_sec", "source_asset_id"} & review.json().keys()


async def test_explicit_false_does_not_clear_existing_samples(client, scenario, monkeypatch):
    draft, session, video = await _sample_draft(client, scenario, monkeypatch)
    ready = await asset(scenario, session, "video/mp4")
    video.return_value = {"status": "completed", "job_id": "existing", "asset_id": ready}
    draft = await act(client, draft, "start_sample", sample_id=draft["sample_plans"][0]["id"])
    assert not draft.get("use_original_soundtrack") and draft["samples"][0]["asset_id"] == ready
    unchanged = await patch(client, draft, use_original_soundtrack=False)
    assert unchanged["revision"] == draft["revision"] and unchanged["samples"] == draft["samples"]


@pytest.mark.parametrize("hand_edit", [False, True])
async def test_enabling_original_sound_clears_only_untouched_ai_speech_windows(client, scenario, monkeypatch, hand_edit):
    from light import motion_soundtrack

    draft, _, _ = await _sample_draft(client, scenario, monkeypatch)
    windows = [{"from_sec": 1, "to_sec": 3, "speaker": "主角", "chars": 10}]
    monkeypatch.setattr(media, "draft_rules", AsyncMock(return_value={**RULES, "speech": windows}))
    monkeypatch.setattr(motion_soundtrack, "validate_source", AsyncMock())
    draft = await act(client, draft, "draft_rules")
    assert draft["rules"]["speech"] == windows
    assert "suggested_speech" not in draft
    if hand_edit:
        draft = await patch(client, draft, rules={**draft["rules"], "speech": [{**windows[0], "to_sec": 4}]})
    response = await client.patch(f"{BASE}/{draft['id']}", json={
        "revision": draft["revision"], "use_original_soundtrack": True,
    })
    if hand_edit:
        assert response.status_code == 422 and "MOTION_WORKSHOP_SOUNDTRACK_DIALOGUE" in response.text
    else:
        assert response.status_code == 200 and response.json()["rules"]["speech"] == []


async def test_workshop_fallback_can_be_previewed_but_not_certified_as_mixed(client, scenario, monkeypatch):
    from light import motion_soundtrack

    draft, session, video = await _sample_draft(client, scenario, monkeypatch)
    monkeypatch.setattr(motion_soundtrack, "validate_source", AsyncMock())
    draft = await patch(client, draft, use_original_soundtrack=True)
    ready = await asset(scenario, session, "video/mp4")
    video.return_value = {"status": "completed", "job_id": "fallback", "asset_id": ready, "soundtrack_fallback": True}
    sample = draft["sample_plans"][0]["id"]
    draft = await act(client, draft, "start_sample", sample_id=sample)
    assert draft["samples"][0]["media_url"] and draft["samples"][0]["soundtrack_fallback"]
    await act(client, draft, "review_sample", sample_id=sample, approved=True, expected=422)


async def test_soundtrack_probe_releases_the_draft_lock_and_rechecks_revision(client, scenario, monkeypatch):
    from light import motion_soundtrack

    draft, _, _ = await _sample_draft(client, scenario, monkeypatch)

    async def changed(*_args):
        moved = await patch(client, draft, title="另一个编辑")
        assert moved["revision"] > draft["revision"]

    monkeypatch.setattr(motion_soundtrack, "validate_source", AsyncMock(side_effect=changed))
    response = await client.patch(f"{BASE}/{draft['id']}", json={
        "revision": draft["revision"], "use_original_soundtrack": True,
    })
    assert response.status_code == 409
    latest = await client_get(client, draft)
    assert latest["title"] == "另一个编辑" and not latest.get("use_original_soundtrack")
