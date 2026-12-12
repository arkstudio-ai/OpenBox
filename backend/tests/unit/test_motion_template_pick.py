"""A recommendation pins a public edition only after an explicit durable answer."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from db.base import get_db_session
from db.models.media_template import MediaTemplate, MediaTemplateEdition
from db.models.part import Part
from db.models.session import Session
from db.models.video_job import VideoJob
from light import motion_admissions
from light.media_motion_spec import MotionSpec
from question import question
from question.continuation import apply_answers
from session.session import create_session
from tests.unit.test_assistant_sessions_v2 import card
from tests.unit.test_light_example_pick import _call
from tests.unit.test_media_template_library import asset, isolated_media_db, scenario  # noqa: F401
from tool import motion_template_pick as pick


@pytest.fixture
async def recommendation(scenario, monkeypatch):
    monkeypatch.setattr("agent.inbox.schedule_inbox_wake", lambda *_: None)
    author = scenario.author
    workspace = scenario.scopes[author]["workspace_id"]
    source = await create_session(user_id=author, workspace_id=workspace, visibility="private")
    source_id = await asset(scenario, source, "video/mp4")
    motion = MotionSpec.model_validate({
        "segments": [{"whitebox_key": "media-templates/motion/card/whitebox.mp4", "duration_sec": 12,
                      "aspect_ratio": "9:16", "action": "Runs away with a small bag"}],
        "skeleton": [{"key": "bag", "fact": "Holds a bag"}], "core": "An interrupted escape",
        "samples": [{"output_key": "media-templates/motion/card/sample.mp4", "model": "Metaso-MiniMax-H3",
                     "prompt": "Drops a bag", "mapping": {"bag": "A lunch bag"}}],
        "source": {"original_key": "media-templates/motion/card/source.mp4", "whitebox_prompt": "Private text"},
    })
    async with get_db_session() as db:
        db.add(MediaTemplate(id="mf_example", owner_id=author, workspace_id=workspace, entry_id="video"))
        await db.flush()
        db.add(MediaTemplateEdition(
            id="mt_example", template_id="mf_example", version=1, source_session_id=source.id,
            source_asset_id=source_id, title="逃跑", recipe="动作模板", status="listed",
            preview_key=motion.samples[0].output_key, preview_mime="video/mp4", tags=["追逐"],
            video_spec=motion.video_spec(), motion_spec=motion.model_dump(mode="json"),
            created_at=datetime.now(timezone.utc),
        ))
    owner = scenario.other
    response = await scenario.client.post("/api/light/productions", headers={"x-test-user": owner},
                                          json={"entry_id": "video", "template_first": True})
    assert response.status_code == 201
    form = response.json()
    session = SimpleNamespace(id=form["session_id"], workspace_id=scenario.scopes[owner]["workspace_id"])
    return session, owner, form


async def _offer(session, owner):
    return await _call(session, owner, _tool=pick.KIND,
                       _run=lambda ctx: pick.execute(pick.Args(filters={"aspect_ratio": "9:16"}), ctx))


@pytest.mark.parametrize("answer", ["pick", "manual", "edited", "withdrawn", "busy"])
async def test_recommendation_answer(recommendation, answer):
    session, owner, form = recommendation
    result, request_id = await _offer(session, owner)
    assert request_id, result
    pending = await card(request_id)
    options = pending.continuation["card"]["options"]
    assert [option["id"] for option in options] == ["mt_example", "manual"]
    assert "12s" in pending.questions[0]["options"][0]["description"]
    async with get_db_session() as db:
        row = await db.get(Session, session.id)
        assert row.light_example_id is None
        if answer == "edited":
            row.light_production = {**row.light_production, "revision": form["revision"] + 1, "brief": "Changed"}
        if answer == "withdrawn":
            (await db.get(MediaTemplateEdition, "mt_example")).status = "withdrawn"
        if answer == "busy":
            now = datetime.now(timezone.utc)
            db.add(VideoJob(id="job_current", session_id=row.id, user_id=owner, kind="segment",
                            idempotency_key="current-render", status="queued", created_at=now, updated_at=now))

    await question.reply(request_id, [[options[int(answer == "manual")]["label"]]], owner)
    assert await apply_answers(session.id, owner) is not None
    async with get_db_session() as db:
        row = await db.get(Session, session.id)
        if answer == "pick":
            assert row.light_example_id == "mt_example"
            assert row.light_production["media_template"]["video_spec"]["duration_sec"] == 12
            assert row.light_production["template_selected"] is True
            assert "source" not in row.light_production["media_template"]["motion_spec"]
        else:
            assert row.light_example_id is None
        expected_job = "job_current" if answer == "busy" else None
        assert await db.scalar(select(VideoJob.id).where(VideoJob.session_id == row.id)) == expected_job


@pytest.mark.parametrize("during_ranking", [False, True])
async def test_pause_refuses_to_open_a_new_motion_card(recommendation, monkeypatch, during_ranking):
    session, owner, _form = recommendation
    recommend = pick.recommend

    async def rank(*args, **kwargs):
        cards = await recommend(*args, **kwargs)
        monkeypatch.setenv(motion_admissions.ENV, "1")
        return cards

    ranked = AsyncMock(side_effect=rank)
    monkeypatch.setattr(pick, "recommend", ranked)
    if not during_ranking:
        monkeypatch.setenv(motion_admissions.ENV, "1")
    result, request_id = await _offer(session, owner)
    assert request_id is None
    assert result.metadata["failure_code"] == motion_admissions.CODE
    assert ranked.await_count == int(during_ranking)


@pytest.mark.parametrize("answer", ["pick", "late_pause", "manual", "dismiss"])
async def test_existing_motion_card_closes_during_pause_without_changing_the_video(
    scenario, recommendation, monkeypatch, answer,
):
    session, owner, form = recommendation
    _result, request_id = await _offer(session, owner)
    pending = await card(request_id)
    options = pending.continuation["card"]["options"]
    async with get_db_session() as db:
        row = await db.get(Session, session.id)
        before = row.light_production
        assert row.light_example_id is None

    if answer == "late_pause":
        pin = pick.media_templates.pin

        async def pin_then_pause(*args, **kwargs):
            pinned = await pin(*args, **kwargs)
            monkeypatch.setenv(motion_admissions.ENV, "1")
            return pinned

        monkeypatch.setattr(pick.media_templates, "pin", pin_then_pause)
    else:
        monkeypatch.setenv(motion_admissions.ENV, "1")
    if answer == "dismiss":
        await question.reject(request_id, owner)
    else:
        await question.reply(request_id, [[options[int(answer == "manual")]["label"]]], owner)
    assert await apply_answers(session.id, owner) is not None
    assert (await card(request_id)).applied is True

    async with get_db_session() as db:
        row = await db.get(Session, session.id)
        tool = await db.get(Part, pending.part_id)
        assert row.light_example_id is None and row.light_production == before
        assert row.light_production["revision"] == form["revision"]
        assert tool.data["status"] == "completed" and tool.data["metadata"]["template_id"] is None
        if answer in {"pick", "late_pause"}:
            assert tool.data["metadata"]["failure_code"] == motion_admissions.CODE
            assert "普通视频" in tool.data["output"]
        else:
            assert tool.data["metadata"]["card"]["option"] is None
        # The answered card queues a continuation. The fixture finishes it
        # without running a model so the next edit uses the idle production.
        assert row.status == "queued"
        row.status = "idle"

    endpoint = f"/api/light/productions/{session.id}"
    headers = {"x-test-user": owner}
    blocked = await scenario.client.patch(endpoint, headers=headers,
                                          json={"revision": form["revision"], "reference_example_id": "mt_example"})
    assert blocked.status_code == 503, blocked.text
    assert blocked.json()["detail"]["code"] == motion_admissions.CODE
    edited = await scenario.client.patch(endpoint, headers=headers, json={
        "revision": form["revision"], "reference_example_id": "", "script": "普通视频文案",
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["revision"] == form["revision"] + 1
    async with get_db_session() as db:
        row = await db.get(Session, session.id)
        assert row.light_example_id is None and row.light_production.get("media_template") is None
        assert row.light_production["script"] == "普通视频文案"
