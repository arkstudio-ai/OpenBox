"""Run the workshop and review APIs against isolated storage and provider stubs."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from api.motion_workshop import router
from db.base import get_db_session
from db.models.billing import CreativeTeamWorkspace
from db.models.media_template import MediaTemplateEdition
from light import media_templates, motion_workshop, motion_workshop_media as media, motion_workshop_publish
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
    return draft, session


async def patch(client, draft, **changes):
    response = await client.patch(f"{BASE}/{draft['id']}", json={"revision": draft["revision"], **changes})
    assert response.status_code == 200, response.text
    return response.json()


async def act(client, draft, name, *, expected=200, request_id=None, **fields):
    response = await client.post(f"{BASE}/{draft['id']}/actions", json={
        "revision": draft["revision"], "request_id": request_id or uuid4().hex, "action": name, **fields,
    })
    assert response.status_code == expected, response.text
    return response.json()


async def test_workshop_reviews_and_versions_real_drafts_without_revealing_source(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    original, whitebox, one, two, retake = [await asset(scenario, session, "video/mp4") for _ in range(5)]
    start = AsyncMock(return_value={"job_id": "wan-1", "status": "queued"})
    poll = AsyncMock(return_value={"job_id": "wan-1", "status": "completed", "asset_id": whitebox})
    monkeypatch.setattr(media, "start_whitebox", start)
    monkeypatch.setattr(media, "status", poll)
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(return_value=FACTS))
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

    draft = await patch(client, draft, source_asset_id=original, whitebox_prompt="私有白模提示词",
                        scene="story", tags=["追逐"], handheld_shape="long")
    identity = uuid4().hex
    queued = await act(client, draft, "start_whitebox", request_id=identity)
    assert (await act(client, draft, "start_whitebox", request_id=identity))["revision"] == queued["revision"]
    start.assert_awaited_once()
    assert (await client.get(f"{BASE}/{draft['id']}")).json()["active"]["job_id"] == "wan-1"
    poll.assert_not_awaited()
    draft = await act(client, queued, "refresh")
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
                            start_sec=0, duration_sec=15, aspect_ratio="16:9")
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
    pending = await act(client, draft, "submit")
    assert pending["status"] == "pending"
    edition_id = pending["edition_id"]
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, edition_id)
        assert edition.industries == [] and edition.tags == ["追逐"]
        assert edition.motion_spec["handheld_shape"] == "long"
        pin = await media_templates.pin(db, edition, "video")
        assert len(pin["motion_spec"]["samples"]) == 2
        assert "私有白模提示词" not in str(pin) and "original_key" not in str(pin)
        assert "私有白模提示词" == edition.motion_spec["source"]["whitebox_prompt"]
    review_root = f"/api/media-templates/admin/{edition_id}"
    review = await client.get(review_root, headers={"X-Test-User": scenario.admin})
    assert review.status_code == 200, review.text
    assert len(review.json()["workshop_samples"]) == 2
    rejected = await client.post(f"{review_root}/decision", headers={"X-Test-User": scenario.admin},
                                 json={"decision": "rejected", "reason": "再检查道具外观"})
    assert rejected.status_code == 200, rejected.text
    current = (await client.get(f"{BASE}/{draft['id']}")).json()
    assert current["rejection_reason"] == "再检查道具外观"
    reopened = await act(client, current, "reopen")
    assert reopened["rejection_reason"] == current["rejection_reason"]
    again = await act(client, reopened, "submit")
    assert again["edition_id"] != edition_id and again["status"] == "pending"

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
    await act(client, text_found, "review_whitebox", approved=True, expected=409)
    valid = await act(client, text_found, "start_whitebox")
    accepted = await act(client, valid, "review_whitebox", approved=True)
    accepted = await act(client, accepted, "draft_rules")
    rerun = await act(client, accepted, "start_whitebox")
    assert rerun["whitebox"]["approved"] and rerun["active"]["job_id"] == "new-try"
    stopped = await act(client, rerun, "cancel")
    assert stopped["active"] is None and stopped["whitebox"]["approved"]
    cancel.assert_awaited_once()
    text_retake = await act(client, stopped, "start_whitebox")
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
        {"id": "one", "idea": "新口味", "prompt": "Actor says <d>[Chinese] 欢迎品尝。</d>",
         "mapping": {"carried": "托盘"}, "spoken_lines": [{"speaker": "hero", "text": "欢迎品尝。"}]},
        {"id": "two", "idea": "老招牌", "prompt": "Silent take.", "mapping": {"carried": "灯笼"}, "no_speech": True},
    ]
    mismatch = await client.patch(f"{BASE}/{draft['id']}", json={
        "revision": draft["revision"], "sample_plans": [{**plans[0], "prompt": "No tags."}],
    })
    assert mismatch.status_code == 422
    assert mismatch.json()["detail"]["code"] == "MOTION_WORKSHOP_DIALOGUE_TAG_MISMATCH"
    draft = await patch(client, draft, rules=RULES, sample_plans=plans)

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


async def test_an_accepted_hero_image_cannot_be_abandoned_as_an_unaccepted_video(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    source = await asset(scenario, session, "video/mp4")
    whitebox = await asset(scenario, session, "video/mp4")
    monkeypatch.setattr(media, "start_whitebox", AsyncMock(
        return_value={"job_id": "wan", "status": "completed", "asset_id": whitebox}))
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(return_value=FACTS))
    start = AsyncMock(side_effect=LightError(
        "MOTION_WORKSHOP_UNKNOWN_OUTCOME", "主角图已受理。", accepted_hero={"task_id": "original-hero-task"}))
    monkeypatch.setattr(media, "start_sample", start)
    draft = await patch(client, draft, source_asset_id=source)
    draft = await act(client, draft, "start_whitebox")
    draft = await act(client, draft, "review_whitebox", approved=True)
    draft = await patch(client, draft, rules=RULES, sample_plans=[
        {"id": "take", "idea": "夜市灯笼", "prompt": "Silent take.", "mapping": {"carried": "灯笼"}, "no_speech": True},
    ])
    draft = await act(client, draft, "start_sample", sample_id="take")
    assert draft["active"]["accepted_hero"]
    assert "original-hero-task" not in str(draft)
    await act(client, draft, "abandon_unknown", resolution_reason="没有视频任务。", expected=409)
    assert (await act(client, draft, "refresh"))["active"] == draft["active"]
    start.assert_awaited_once()
