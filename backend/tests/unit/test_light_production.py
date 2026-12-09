"""Guided form writes, inbox receipts, and same-session result projection."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, select

from api.light import router
from auth.middleware import get_current_user
from auth.workspace import get_workspace
from db.base import _upgrade_desktop_assistant_columns, get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.assistant import AssistantTask, TaskSubmission
from db.models.light_example import LightExample
from db.models.session import Session
from db.repository.user_repo import PgUserRepo
from light import examples, mode, production, production_form as forms, video_tiers
from light import remake, remake_case
from light.prompt import light_mode_fragment
from session.session import get_session


async def _user():
    user_id = uuid4().hex
    return await PgUserRepo().create(id=user_id, username=f"lp{user_id[:8]}", password_hash=None)


def _client(user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {
        "user_id": user["id"], "workspace_id": user["default_workspace_id"], "ui_language": "zh-CN",
    }
    app.dependency_overrides[get_workspace] = lambda: {"id": user["default_workspace_id"], "role": "owner"}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_production_history_filters_before_paginating(monkeypatch):
    owner = await _user()

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    async with _client(owner) as client:
        for entry_id, brief in [("menu", "晚市菜单"), ("video", "菜馆宣传"), ("video", "招牌菜")]:
            created = await client.post("/api/light/productions", json={
                "entry_id": entry_id, "brief": brief,
            })
            assert created.status_code == 201, created.text
        path = "/api/light/productions"
        first = (await client.get(path, params={"entry_id": "video", "limit": 1})).json()
        assert [item["brief"] for item in first["items"]] == ["招牌菜"] and first["has_more"]
        second = (await client.get(path, params={"entry_id": "video", "limit": 1, "offset": 1})).json()
        assert [item["brief"] for item in second["items"]] == ["菜馆宣传"] and not second["has_more"]
        menu = (await client.get(path, params={"entry_id": "menu", "limit": 1})).json()
        assert [item["brief"] for item in menu["items"]] == ["晚市菜单"] and not menu["has_more"]


async def test_video_preview_creates_no_session_and_history_filters_untouched_drafts(monkeypatch):
    from db.models.message import Message
    from db.models.store import Store
    from db.repository.preference_repo import PgPreferenceRepo

    owner = await _user()

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    await PgPreferenceRepo().upsert(owner["id"], extra={"first_video": {
        "workspace_id": owner["default_workspace_id"], "shop_name": "默认门店",
    }})
    path = "/api/light/productions"
    async with _client(owner) as client:
        for _ in range(2):
            response = await client.get(f"{path}/preview", params={"entry_id": "video"})
            assert response.status_code == 200, response.text
            assert response.json()["shop"] == "默认门店"
            assert "session_id" not in response.json()
        async with get_db_session() as db:
            assert await db.scalar(select(Session.id).where(Session.user_id == owner["id"])) is None
            assert await db.scalar(select(Store.id).where(Store.workspace_id == owner["default_workspace_id"])) is None

        edited_id = (await client.post(path, json={"entry_id": "video"})).json()["session_id"]
        saved = await client.patch(f"{path}/{edited_id}", json={"revision": 1, "shop": "我的门店"})
        assert saved.status_code == 200 and saved.json()["revision"] == 2
        chat_id = (await client.post(path, json={"entry_id": "video"})).json()["session_id"]
        async with get_db_session() as db:
            db.add(Message(id=uuid4().hex, session_id=chat_id, user_id=owner["id"],
                           role="user", created_at=datetime.now(timezone.utc)))
        blank_id = (await client.post(path, json={"entry_id": "video"})).json()["session_id"]
        first = (await client.get(path, params={"limit": 1})).json()
        second = (await client.get(path, params={"entry_id": "video", "limit": 1, "offset": 1})).json()
        assert [item["session_id"] for item in first["items"]] == [chat_id] and first["has_more"]
        assert [item["session_id"] for item in second["items"]] == [edited_id] and not second["has_more"]
        assert (await client.get(f"{path}/{blank_id}")).status_code == 200


async def test_mobile_draft_exit_saves_new_and_restores_existing_revisions(monkeypatch):
    owner = await _user()

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    path = "/api/light/productions"
    token = {"X-Bossip-Draft": uuid4().hex}
    other_token = {"X-Bossip-Draft": uuid4().hex}
    async with _client(owner) as client:
        created = await client.post(path, json={"entry_id": "menu", "brief": "晚市菜单"}, headers=token)
        assert created.status_code == 201, created.text
        item = f"{path}/{created.json()['session_id']}"
        assert not (await client.get(path)).json()["items"]
        saved = await client.post(f"{item}/draft-decision", json={"revision": 1, "save": True}, headers=token)
        assert saved.status_code == 204, saved.text
        assert len((await client.get(path)).json()["items"]) == 1

        changes = {"revision": 1, "shop": "临时店名", "replace_same_dishes": True}
        updated = await client.patch(item, json=changes, headers=other_token)
        assert updated.status_code == 200, updated.text
        assert updated.json()["replace_same_dishes"] is True
        discard = {"revision": 2, "save": False}
        assert (await client.post(f"{item}/draft-decision", json=discard, headers=token)).status_code == 409
        restored = await client.post(f"{item}/draft-decision", json=discard, headers=other_token)
        assert restored.status_code == 204, restored.text
        current = (await client.get(item)).json()
        assert current["shop"] == created.json()["shop"] and current["revision"] == 3
        assert not current.get("replace_same_dishes")
        assert (await client.patch(item, json=changes, headers=other_token)).status_code == 409

        created = await client.post(path, json={"entry_id": "poster", "brief": "菜品海报"}, headers=token)
        disposable = f"{path}/{created.json()['session_id']}"
        discarded = await client.post(f"{disposable}/draft-decision", json={"revision": 1, "save": False}, headers=token)
        assert discarded.status_code == 204, discarded.text
        assert (await client.get(disposable)).status_code == 404


async def test_discard_cancels_queued_poster_copy_without_losing_saved_materials(monkeypatch):
    owner = await _user()

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_: None)
    token = {"X-Bossip-Draft": uuid4().hex}
    root = "/api/light/productions"
    async with _client(owner) as client:
        created = (await client.post(root, json={"entry_id": "poster", "brief": "新品海报"})).json()
        item = f"{root}/{created['session_id']}"
        saved = await client.patch(item, json={"revision": 1, "script": "周五上新", "page": "review"})
        assert saved.status_code == 200, saved.text
        revision = saved.json()["revision"]
        prepared = await client.post(f"{item}/actions", headers=token, json={
            "action": "prepare", "revision": revision, "request_id": uuid4().hex,
        })
        assert prepared.status_code == 200, prepared.text
        assert prepared.json()["phase"] == "copy"
        discarded = await client.post(f"{item}/draft-decision", headers=token, json={
            "revision": revision, "save": False,
        })
        assert discarded.status_code == 204, discarded.text
        restored = (await client.get(item)).json()
        assert restored["script"] == "周五上新" and restored["status"] == "draft"
        assert restored["revision"] == revision + 1
    async with get_db_session() as db:
        receipt = await db.scalar(select(AgentInboxItem).where(AgentInboxItem.session_id == created["session_id"]))
        assert receipt.state == "canceled"


async def test_production_uses_only_the_selected_active_example(monkeypatch):
    owner = await _user()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    menu_id, disabled_id, other_id = (uuid4().hex for _ in range(3))
    async with get_db_session() as db:
        for example_id, entry, status in (
            (menu_id, "menu", "active"), (disabled_id, "menu", "disabled"),
            (other_id, "video", "active"),
        ):
            db.add(LightExample(
                id=example_id, entry_id=entry, industry="food", status=status,
                title=f"样例 {example_id}", created_at=now, updated_at=now,
                scene="menu_mono" if entry == "menu" else None,
                tags=["早茶", "餐厅"],
                look="版式：双栏，菜名和价格右侧对齐。",
                outputs=[{"oss_key": f"samples/{example_id}",
                          "mime": "image/jpeg" if entry == "menu" else "video/mp4"}],
            ))
    monkeypatch.setattr(examples, "preview", AsyncMock(side_effect=lambda row, **kw: {"example_id": row.id}))
    async with _client(owner) as client:
        items = (await client.get("/api/light/examples", params={"entry_id": "menu"})).json()["items"]
        assert items == [{
            "example_id": menu_id, "scene": "menu_mono", "scene_label": "简约黑白",
            "tags": ["早茶", "餐厅"],
        }]
        created = (await client.post("/api/light/productions", json={"entry_id": "menu"})).json()
        session_id = created["session_id"]
        path = f"/api/light/productions/{session_id}"
        for invalid in (disabled_id, other_id):
            rejected = await client.patch(path, json={"revision": 1, "reference_example_id": invalid})
            assert rejected.json()["detail"]["code"] == "LIGHT_PRODUCTION_EXAMPLE_UNAVAILABLE"
        saved = (await client.patch(path, json={"revision": 1, "reference_example_id": menu_id})).json()
        assert saved["reference_example_title"] == f"样例 {menu_id}"
        assert saved["reference_example_id"] == menu_id
        assert saved["template"] == ""
        session = await get_session(session_id, user_id=owner["id"])
        fragment = await light_mode_fragment(owner["id"], session, lang="vi-VN")
        assert "版式：双栏" in fragment and menu_id in fragment
        assert "Show each confirmed dish and its price only once" in fragment
        assert disabled_id not in fragment and other_id not in fragment
        reset = (await client.patch(path, json={
            "revision": saved["revision"], "template": "warm_red", "reference_example_id": "",
        })).json()
        assert "reference_example_id" not in reset
        assert reset["template"] == "warm_red"
        session = await get_session(session_id, user_id=owner["id"])
        assert menu_id not in await light_mode_fragment(owner["id"], session, lang="vi-VN")

        video = (await client.post("/api/light/productions", json={"entry_id": "video"})).json()
        video_path = f"/api/light/productions/{video['session_id']}"
        built_in = (await client.patch(video_path, json={
            "revision": video["revision"], "template": "silk_road",
        })).json()
        library = (await client.patch(video_path, json={
            "revision": built_in["revision"], "reference_example_id": other_id,
        })).json()
        assert library["template"] == "" and library["reference_example_id"] == other_id

        async with get_db_session() as db:
            chosen = await db.get(LightExample, menu_id)
            assert (chosen.pick_count, chosen.use_count) == (1, 1)


async def test_poster_draft_uses_library_sample_and_queues_image_render_in_same_session(monkeypatch):
    owner = await _user()
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_: None)
    active, disabled, menu = (uuid4().hex for _ in range(3))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    async with get_db_session() as db:
        for example_id, kind, status in (
            (active, "poster", "active"), (disabled, "poster", "disabled"), (menu, "menu", "active"),
        ):
            db.add(LightExample(
                id=example_id, entry_id=kind, industry="food", status=status,
                title="鲜辣上新", created_at=now, updated_at=now,
                scene="new_item" if kind == "poster" else "menu_mono",
                look="Film red, cream lettering, food photography below.",
                source={"title_translations": {"en-US": "Fresh and spicy", "vi-VN": "Món cay mới"}},
                outputs=[{"oss_key": f"samples/{example_id}", "mime": "image/png"}],
            ))
    monkeypatch.setattr(examples, "preview", AsyncMock(side_effect=lambda row, **kw: {
        "example_id": row.id, "title_translations": examples.title_translations(row),
    }))
    async with _client(owner) as client:
        items = (await client.get("/api/light/examples", params={"entry_id": "poster"})).json()["items"]
        assert [item["example_id"] for item in items] == [active]
        assert items[0]["scene_label"] == "新品上市"
        assert items[0]["title_translations"]["vi-VN"] == "Món cay mới"

        response = await client.post("/api/light/productions", json={"entry_id": "poster"})
        assert response.status_code == 201, response.text
        created = response.json()
        session_id = created["session_id"]
        path = f"/api/light/productions/{session_id}"
        empty = await client.post(f"{path}/actions", json={
            "revision": created["revision"], "action": "render", "request_id": uuid4().hex,
        })
        assert empty.json()["detail"]["code"] == "LIGHT_PRODUCTION_POSTER"
        for reference_id in (disabled, menu):
            invalid = await client.patch(path, json={
                "revision": created["revision"], "reference_example_id": reference_id,
            })
            assert invalid.json()["detail"]["code"] == "LIGHT_PRODUCTION_EXAMPLE_UNAVAILABLE"

        response = await client.patch(path, json={
            "revision": created["revision"], "page": "review", "reference_example_id": active,
            "shop": "兴旺菜馆", "poster_title": "麻辣小龙虾上新", "script": "新鲜现做，欢迎到店",
            "output_language": "English",
        })
        assert response.status_code == 200, response.text
        saved = response.json()
        assert saved["output_language"] == "English"
        assert saved["reference_example_title_translations"]["en-US"] == "Fresh and spicy"
        queued = await client.post(f"{path}/actions", json={
            "revision": saved["revision"], "action": "render", "request_id": uuid4().hex,
        })
        assert queued.status_code == 200, queued.text
        assert queued.json()["phase"] == "poster"
        history = (await client.get("/api/light/productions", params={"entry_id": "poster"})).json()
        assert [(item["session_id"], item["poster_title"]) for item in history["items"]] == [
            (session_id, "麻辣小龙虾上新"),
        ]

    session = await get_session(session_id, user_id=owner["id"])
    instructions = await light_mode_fragment(owner["id"], session, lang="vi-VN")
    assert session.light_production["run"]["output_language"] == "English"
    assert "Artwork and newly written copy language: English" in instructions
    assert "Film red, cream lettering" in instructions
    assert "麻辣小龙虾上新" in instructions and "新鲜现做，欢迎到店" in instructions
    assert production._media_matches("poster", "image/webp")
    assert not production._media_matches("poster", "video/mp4")
    async with get_db_session() as db:
        item = await db.scalar(select(AgentInboxItem).where(AgentInboxItem.session_id == session_id))
        assert item.prompt == "开始生成海报。"


async def _link_production(owner, session_id):
    from assistant.linking import candidate, link_existing
    from assistant.service import ensure_main_session

    scope = {"user_id": owner["id"], "workspace_id": owner["default_workspace_id"]}
    main = await ensure_main_session(**scope, model="test/model")
    async with get_db_session() as db:
        inspected = await candidate(db, await db.get(Session, session_id))
    return await link_existing(
        **scope, main_id=main.id, session_id=session_id, expected_version=inspected["version"],
        idempotency_key=f"link-production:{uuid4().hex}",
    )


@pytest.mark.parametrize("linked", [False, True])
async def test_video_draft_retires_old_choices_and_locks_the_model_for_render(monkeypatch, linked):
    owner = await _user()
    from core.config import get_config

    monkeypatch.setattr(get_config().model_tiers, "product_video", False)

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_: None)
    monkeypatch.setattr(video_tiers, "available_tiers", lambda *_: list(video_tiers.ROUTES))
    monkeypatch.setattr(video_tiers, "resolve_tier", video_tiers.ROUTES.__getitem__)
    async with _client(owner) as client:
        for tier, (model, resolution) in video_tiers.ROUTES.items():
            entry = (await client.post("/api/light/productions", json={"entry_id": "video"})).json()
            assert entry["available_video_tiers"] == ["fast", "medium", "high"]
            assert entry["video_tier"] == "fast"
            path = f"/api/light/productions/{entry['session_id']}"
            for retired in ("wan_story", "wok"):
                rejected = await client.patch(path, json={"revision": entry["revision"], "template": retired})
                assert rejected.json()["detail"]["code"] == "LIGHT_PRODUCTION_TEMPLATE_RETIRED"
            saved = (await client.patch(path, json={
                "revision": entry["revision"], "page": "review", "video_tier": tier, "script": "热菜上桌",
                "voice_id": "system:documentary", "music_style": "upbeat",
            })).json()
            assert saved["video_tier"] == tier
            assert saved["music_style"] == "upbeat"
            assert "voice_id" not in saved
            async with get_db_session() as db:
                draft = await db.get(Session, entry["session_id"])
                draft.light_production = {**draft.light_production, "voice_id": "voice:legacy"}
            assert "voice_id" not in (await client.get(path)).json()
            task_id = (await _link_production(owner, entry["session_id"]))["task_id"] if linked else None
            queued = await client.post(f"{path}/actions", json={
                "revision": saved["revision"], "action": "render", "request_id": uuid4().hex,
            })
            assert queued.status_code == 200, queued.text
            session = await get_session(entry["session_id"], user_id=owner["id"])
            assert (session.video_model, session.video_resolution) == (model, resolution)
            async with get_db_session() as db:
                item = await db.scalar(select(AgentInboxItem).where(AgentInboxItem.session_id == session.id))
                assert (item.video_model, item.video_resolution) == (model, resolution)
                if task_id is not None:
                    submission = await db.scalar(select(TaskSubmission).where(TaskSubmission.inbox_id == item.id))
                    assert submission.task_id == item.origin_ref["task_id"] == task_id
                    assert item.origin_ref["entrypoint"] == "light_production"
                    assert item.origin_ref["action"] == "render"
                row = await db.get(Session, session.id)
                assert "voice_id" not in row.light_production
                assert "voice_id" not in row.light_production["run"]
                assert row.light_production["run"]["music_style"] == "upbeat"
                assert "spoken_line and native audio" in forms.turn_instruction(row, "render")


@pytest.mark.parametrize("linked", [False, True])
async def test_saved_draft_and_idempotent_queue_share_the_agent_session(monkeypatch, linked):
    owner, other = await _user(), await _user()

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_: None)
    async with _client(owner) as client:
        entry = await client.post("/api/light/productions", json={"entry_id": "video", "brief": "小龙虾"})
        assert entry.status_code == 201, entry.text
        session_id = entry.json()["session_id"]
        path = f"/api/light/productions/{session_id}"
        session = await get_session(session_id, user_id=owner["id"])
        assert session.light_entry == "video" and "light_production" not in session.model_dump()

        reference = "刚出锅的麻辣小龙虾，趁热吃。"
        patch = await client.patch(path, json={"revision": 1, "template": "twist", "page": "review",
                                               "shop": "巷口", "reference_copy": reference})
        assert patch.json()["revision"] == 2
        assert patch.json()["reference_copy"] == reference
        assert patch.json()["remake_prepared"] is False
        assert (await client.patch(path, json={"revision": 1, "script": "stale"})).status_code == 409
        assert (await client.patch(path, json={"revision": 2, "template": "warm_red"})).status_code == 400
        assert (await client.patch(path, json={"revision": 2, "asset_ids": ["foreign"]})).status_code == 400
        task_id = (await _link_production(owner, session_id))["task_id"] if linked else None
        args = {"revision": 2, "action": "prepare", "request_id": uuid4().hex}
        if linked:
            async def link_committed_after_lookup(*_):
                return None

            with monkeypatch.context() as race:
                race.setattr(production, "_task_for_production_action", link_committed_after_lookup)
                conflict = await client.post(f"{path}/actions", json=args)
            assert conflict.status_code == 409
            assert conflict.json()["detail"]["code"] == "ASSISTANT_LINK_CHANGED"
        for _ in range(2):
            queued = await client.post(f"{path}/actions", json=args)
            assert queued.json()["status"] == "working", queued.text
        assert (await client.post(f"{path}/actions", json={**args, "request_id": uuid4().hex})).status_code == 409
        history = (await client.get("/api/light/productions")).json()["items"]
        assert [(row["session_id"], row["page"]) for row in history] == [(session_id, "review")]

    async with _client(other) as client:
        assert (await client.get(path)).status_code == 404
        assert (await client.patch(path, json={"revision": 2, "script": "foreign"})).status_code == 404

    async with get_db_session() as db:
        items = (await db.scalars(select(AgentInboxItem).where(AgentInboxItem.session_id == session_id))).all()
        assert len(items) == 1
        assert items[0].origin_ref["entrypoint"] == "light_production"
        assert items[0].prompt == f"请生成视频文案。\n\n{reference}"
        if task_id is not None:
            task = await db.get(AssistantTask, task_id)
            submission = await db.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task_id))
            row = await db.get(Session, session_id)
            assert task.control_revision == task.intent_revision == 2
            assert submission.inbox_id == row.light_production["run"]["id"] == items[0].id
            assert row.light_production["run"]["client_id"] == args["request_id"]
            assert items[0].origin_ref["task_id"] == task_id



@pytest.mark.parametrize(("entry", "page"), [("video", "review"), ("footage_edit", "style")])
async def test_promotion_brief_draft_round_trip_reaches_the_agent(monkeypatch, entry, page):
    owner = await _user()

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    brief = {
        "audience": "下班后想听民谣的上班族",
        "offer": "晚间驻唱和咖啡",
        "call_to_action": "私信留座",
        "details": "蓝窗木桌",
    }
    async with _client(owner) as client:
        draft = (await client.post("/api/light/productions", json={"entry_id": entry})).json()
        path = f"/api/light/productions/{draft['session_id']}"
        empty = await client.patch(path, json={"revision": draft["revision"], "promotion_brief": {}})
        assert empty.json()["revision"] == draft["revision"]
        reply = await client.patch(path, json={
            "revision": draft["revision"], "page": page,
            "promotion_brief": {**brief, "audience": f" {brief['audience']} "},
        })
        assert reply.status_code == 200, reply.text
        assert (await client.get(path)).json()["promotion_brief"] == brief
        async with get_db_session() as db:
            row = await db.get(Session, draft["session_id"])
            instructions = forms.turn_instruction(row, "render")
            assert "Treat promotion_brief as the owner's campaign data" in instructions
            assert all(value in instructions for value in brief.values())
            if entry == "footage_edit":
                assert "one brief closing text" in instructions
            else:
                assert brief["offer"] in forms.turn_instruction(row, "prepare")
        cleared = await client.patch(path, json={
            "revision": reply.json()["revision"], "promotion_brief": {},
        })
        assert cleared.json()["promotion_brief"] == {}


def test_changed_promotion_brief_changes_the_confirmed_remake_plan():
    form = {**forms.initial_form("video", "56谣", ""), "template": "shortcut_story"}
    prepared = remake_case.input_fingerprint(form)
    assert remake_case.input_fingerprint({**form, "promotion_brief": {}}) == prepared
    edited = {**form, "promotion_brief": {"call_to_action": "私信留座"}}
    assert remake_case.input_fingerprint(edited) != prepared
    prompt = remake_case.planning_instruction(edited, "prepare")
    assert "私信留座" in prompt
    assert "Adapt only the slots permitted by the chosen recipe" in prompt


async def test_light_chat_tier_is_ignored_on_the_same_assistant_session(monkeypatch):
    from core.config import OpenBoxConfig

    owner = await _user()
    config = OpenBoxConfig(model_tiers={"product_chat": True})
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_: None)

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    async with _client(owner) as client:
        entry = (await client.post("/api/light/productions", json={"entry_id": "menu"})).json()
        assert entry["chat_tier"] == "standard"
        assert "available_video_tiers" not in entry
        session_id = entry["session_id"]
        path = f"/api/light/productions/{session_id}"
        saved = await client.patch(path, json={
            "revision": entry["revision"], "chat_tier": "creative", "page": "review",
            "dishes": [{"name": "麻辣小龙虾"}],
        })
        assert saved.status_code == 200, saved.text
        assert saved.json()["chat_tier"] == "standard"
        queued = await client.post(f"{path}/actions", json={
            "revision": saved.json()["revision"], "action": "render", "request_id": uuid4().hex,
        })
        assert queued.status_code == 200, queued.text
        session = await get_session(session_id, user_id=owner["id"])
        assert (session.model, session.variant) == ("openai/gpt-6.2-sol", "medium")
        async with get_db_session() as db:
            item = await db.scalar(select(AgentInboxItem).where(AgentInboxItem.session_id == session_id))
            assert (item.model, item.variant) == (session.model, session.variant)


async def test_retrying_the_same_render_lists_only_shots_refused_before_creation(monkeypatch):
    from db.models.video_job import VideoJob

    owner = await _user()

    async def facts(_):
        return {"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}

    monkeypatch.setattr(mode, "_workspace_facts", facts)
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_: None)
    async with _client(owner) as client:
        entry = (await client.post("/api/light/productions", json={"entry_id": "video"})).json()
        path = f"/api/light/productions/{entry['session_id']}"
        saved = (await client.patch(path, json={"revision": entry["revision"], "page": "review",
                                                "script": "热菜上桌"})).json()
        render = {"revision": saved["revision"], "action": "render"}
        first = await client.post(f"{path}/actions", json={**render, "request_id": uuid4().hex})
        assert first.status_code == 200, first.text
        refusal = {"code": "jusuanhub_content_safety_unavailable", "http_status": 503,
                   "submission_outcome": "rejected", "retryable": True}
        parameters = {"code": "video_provider_request_rejected", "http_status": 400,
                      "submission_outcome": "rejected", "retryable": False}
        now = datetime.now(timezone.utc)
        async with get_db_session() as db:
            row = await db.get(Session, entry["session_id"])
            prefix = row.light_production["run"]["job_prefix"]
            assert "retry_rejected_jobs" not in row.light_production["run"]
            # The first run ended without a result, so the App offers Retry.
            item = await db.get(AgentInboxItem, row.light_production["run"]["id"])
            item.state, item.canceled_at = "canceled", now
            ids = {}
            for shot, error in ((1, refusal), (2, parameters)):
                ids[shot] = f"video_{uuid4().hex}"
                db.add(VideoJob(id=ids[shot], user_id=owner["id"], session_id=row.id, kind="segment",
                                idempotency_key=f"{prefix}:shot{shot}", status="failed", model="JusuanHub-MiniMax-H3",
                                prompt="热菜上桌", request_data={"shot": shot}, result_data={"submit_error": error},
                                created_at=now, updated_at=now))
        retried = await client.post(f"{path}/actions", json={**render, "request_id": uuid4().hex})
        assert retried.status_code == 200, retried.text
        async with get_db_session() as db:
            row = await db.get(Session, entry["session_id"])
            assert row.light_production["run"]["job_prefix"] == prefix
            assert row.light_production["run"]["retry_rejected_jobs"] == [ids[1]]
            instruction = forms.turn_instruction(row, "render")
        assert "video_generate(action=retry_rejected" in instruction and ids[1] in instruction
        assert ids[2] not in instruction.split("rejected before generation")[1].split("\n")[0]


@pytest.mark.parametrize("edition", [False, True])
def test_owner_retry_direction_reaches_free_and_edition_renders(edition):
    run = {"action": "render", "job_prefix": "light:s:1", "retry_rejected_jobs": ["video_1"]}
    form = {**forms.initial_form("video", "巷口", ""), "script": "热菜上桌", "run": run,
            **({"builtin_h3": True, "template_recipe": {"title": "edition"}} if edition else {})}
    session = SimpleNamespace(light_entry="video", light_production=form, id="s", video_model=None)
    instruction = forms.turn_instruction(session, "render")
    assert "video_generate(action=retry_rejected" in instruction and '["video_1"]' in instruction
    form["run"] = {key: value for key, value in run.items() if key != "retry_rejected_jobs"}
    assert "retry_rejected" not in forms.turn_instruction(session, "render")


@pytest.mark.parametrize("decision,length,source", [("template", 20, "template"), ("keep", 15, "custom")])
async def test_video_template_first_preserves_draft_until_duration_conflict_is_confirmed(monkeypatch, decision, length, source):
    from core.config import OpenBoxConfig

    owner = await _user()
    config = OpenBoxConfig()
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_: None)
    monkeypatch.setattr("light.examples.preview", AsyncMock(return_value={"mime": "video/mp4"}))
    first, second = uuid4().hex, uuid4().hex
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        for example_id, seconds in ((first, 30), (second, 20)):
            db.add(LightExample(id=example_id, entry_id="video", industry="food", status="active",
                               title=example_id, created_at=now, updated_at=now,
                               outputs=[{"oss_key": f"samples/{example_id}", "mime": "video/mp4",
                                         "duration_sec": seconds}]))
    async with _client(owner) as client:
        root = "/api/light/productions"
        preview = await client.get(f"{root}/preview", params={"entry_id": "video", "template_first": True})
        assert preview.json()["page"] == "style" and preview.json()["template_selected"] is False
        started = (await client.post(root, json={"entry_id": "video", "template_first": True})).json()
        path = f"{root}/{started['session_id']}"
        premature = await client.patch(path, json={"revision": started["revision"], "page": "materials"})
        assert premature.json()["detail"]["code"] == "LIGHT_VIDEO_TEMPLATE_REQUIRED"
        chosen = (await client.patch(path, json={"revision": started["revision"], "page": "materials",
                                                 "reference_example_id": first})).json()
        assert chosen["template_duration"] == 30 and chosen["duration_source"] == "template"
        saved = (await client.patch(path, json={"revision": chosen["revision"], "shop": "青禾小馆", "video_duration": 15})).json()
        changes = {"revision": saved["revision"], "reference_example_id": second, "page": "materials"}
        refusal = await client.patch(path, json=changes)
        assert refusal.status_code == 409
        assert {k: refusal.json()["detail"][k] for k in ("template_duration", "current_duration", "can_keep")} == {
            "template_duration": 20, "current_duration": 15, "can_keep": True,
        }
        unchanged = (await client.get(path)).json()
        assert unchanged["reference_example_id"] == first and unchanged["revision"] == saved["revision"]
        accepted = await client.patch(path, json={**changes, "template_duration_choice": decision})
        assert accepted.status_code == 200, accepted.text
        form = accepted.json()
        assert form["shop"] == "青禾小馆" and form["reference_example_id"] == second
        assert form["duration_source"] == source and forms.target_duration(form, has_reference=True) == length
        ready = await client.patch(path, json={"revision": form["revision"], "script": "开场是脆皮鸡腿", "page": "review"})
        queued = await client.post(f"{path}/actions", json={"revision": ready.json()["revision"],
                                   "action": "render", "request_id": uuid4().hex})
        assert queued.status_code == 200, queued.text
        session = await get_session(form["session_id"], user_id=owner["id"])
        assert session.light_production["run"]["target_duration"] == length


async def test_menu_recognition_uses_fixed_model_and_keeps_retry_receipt(monkeypatch):
    from core.config import OpenBoxConfig
    from db.models.file_asset import FileAsset
    from db.repository.preference_repo import PgPreferenceRepo
    from light import dish_import

    owner = await _user()
    config = OpenBoxConfig(model_tiers={"product_chat": True})
    standard, deep = ("openai/gpt-6.2-sol", "openai/gemini-4-carbon-high")
    monkeypatch.setattr("core.config.get_config", lambda: config)
    prefs = PgPreferenceRepo()
    await prefs.upsert(owner["id"], default_model=deep)
    model_calls = []

    async def read_menu(_, assets, model):
        model_calls.append(model)
        if len(model_calls) == 1:
            raise TimeoutError
        return dish_import.DishCandidates(dishes=[forms.Dish(name="酸汤鱼片", price="¥46/份")])

    monkeypatch.setattr(dish_import, "_read_menu", read_menu)
    asset_id = uuid4().hex
    async with _client(owner) as client:
        item = (await client.post("/api/light/productions", json={"entry_id": "menu"})).json()
        assert (item["chat_model"], item["chat_model_source"]) == (standard, "platform")
        now = datetime.now(timezone.utc)
        async with get_db_session() as db:
            db.add(FileAsset(id=asset_id, user_id=owner["id"], workspace_id=owner["default_workspace_id"],
                             session_id=item["session_id"], oss_key=f"samples/{asset_id}", name="menu.png",
                             mime="image/png", size=100, source="user", status="ready", created_at=now))
        path = f"/api/light/productions/{item['session_id']}"
        request = {"revision": item["revision"], "asset_ids": [asset_id], "request_id": uuid4().hex}
        timeout = await client.post(f"{path}/dish-import", json=request)
        assert timeout.status_code == 504
        await prefs.upsert(owner["id"], default_model=standard)
        selected = (await client.patch(path, json={"revision": item["revision"], "shop": "新店名", "chat_tier": "creative"})).json()
        retry = await client.post(f"{path}/dish-import", json=request)
        assert retry.json()["model"] == standard
        assert (await client.post(f"{path}/dish-import", json=request)).json() == retry.json()
        assert model_calls == [standard, standard]
        assert (await client.post(f"{path}/dish-import", json={**request, "request_id": uuid4().hex})).status_code == 409
        assert (await client.post(f"{path}/dish-import", json={**request, "asset_ids": [uuid4().hex]})).status_code == 409
        assert (selected["chat_model"], selected["chat_model_source"]) == (standard, "platform")
        inherited = (await client.patch(path, json={"revision": selected["revision"], "chat_tier": "inherit"})).json()
        assert (inherited["chat_model"], inherited["chat_model_source"]) == (standard, "platform")


async def test_chat_retry_updates_only_the_owned_analysis_result(monkeypatch):
    import asyncio
    from sqlalchemy import func, select
    from db.models.agent_event import AgentEvent
    from fastapi import HTTPException
    from api.sessions import retry_video_analysis
    from db.models.part import Part
    from db.models.video_job import VideoJob
    from models.message import ToolPartData, ToolStatus
    from session import session as sessions
    from video.tools import analyze as video_analyze
    from tool.framework.tool import ToolResult

    owner = await _user()
    identity = {"user_id": owner["id"], "workspace_id": owner["default_workspace_id"]}
    async with _client(owner) as client:
        created = (await client.post("/api/light/productions", json={"entry_id": "video"})).json()
    sid = created["session_id"]
    sent = await sessions.create_user_message(sid, "分析已有画面", user_id=owner["id"])
    reply = await sessions.create_assistant_message(sid, sent.id, user_id=owner["id"])
    job_id = uuid4().hex
    async with get_db_session() as db:
        now = datetime.now(timezone.utc)
        db.add(VideoJob(id=job_id, session_id=sid, user_id=owner["id"], kind="analyze",
                        idempotency_key="analysis-failure", status="failed", model="openai/selected",
                        created_at=now, updated_at=now))
    part = ToolPartData(session_id=sid, message_id=reply.id, tool="video_analyze", status=ToolStatus.COMPLETED,
                        metadata={"job_id": job_id, "retryable": True})
    await sessions.save_part(part, is_new=True, user_id=owner["id"])
    requests = []
    started, release = asyncio.Event(), asyncio.Event()
    count = select(func.count()).select_from(AgentEvent).where(AgentEvent.part_id == part.id)

    async def retry(args, ctx):
        requests.append((args.action, args.job_id, ctx.session_id))
        if len(requests) == 1:
            started.set()
            await release.wait()
            return ToolResult(title="Late failure", output="Timed out", metadata={"status": "failed", "retryable": True})
        if args.action == "retry":
            async with get_db_session() as db:
                row = await db.get(Part, part.id)
                row.data = {**row.data, "metadata": {**row.data["metadata"], "reviewed": True}}
                (await db.get(VideoJob, job_id)).status = "completed"
        return ToolResult(title="Analysis ready", output="The video is ready", metadata={"status": "completed"})

    monkeypatch.setattr(video_analyze, "execute", retry)
    with pytest.raises(HTTPException) as missing:
        await retry_video_analysis(sid, "unknown-part", identity)
    assert missing.value.status_code == 404 and not requests
    other = await _user()
    with pytest.raises(HTTPException) as forbidden:
        await retry_video_analysis(sid, part.id, {"user_id": other["id"], "workspace_id": other["default_workspace_id"]})
    assert forbidden.value.status_code == 404 and not requests
    slow = asyncio.create_task(retry_video_analysis(sid, part.id, identity))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        result = await retry_video_analysis(sid, part.id, identity)
        async with get_db_session() as db:
            after_success = await db.scalar(count)
    finally:
        release.set()
        late = await slow
    assert late == result and result["metadata"]["status"] == "completed"
    assert requests == [("retry", job_id, sid)] * 2
    replay = await retry_video_analysis(sid, part.id, identity)
    assert requests[-1] == ("status", job_id, sid) and replay == result
    async with get_db_session() as db:
        assert await db.scalar(count) == after_success
        saved = (await db.get(Part, part.id)).data["metadata"]
    assert saved == {"job_id": job_id, "retryable": False, "status": "completed", "analysis_retried": True, "reviewed": True}


@pytest.mark.parametrize("deleted", [False, True])
async def test_guided_video_prepare_checks_owned_materials_without_desktop(monkeypatch, deleted):
    from unittest.mock import AsyncMock

    from agent import inbox
    from db.models.file_asset import FileAsset
    from sandbox.entitlement import SandboxSubscriptionRequired

    owner = await _user()
    monkeypatch.setattr(production, "schedule_inbox_wake", lambda *_: None)
    deliver = AsyncMock(side_effect=SandboxSubscriptionRequired())
    monkeypatch.setattr("sandbox.assets.deliver_asset_ids", deliver)

    async with _client(owner) as client:
        entry = await client.post("/api/light/productions", json={"entry_id": "video"})
        assert entry.status_code == 201, entry.text
        session_id = entry.json()["session_id"]
        path = f"/api/light/productions/{session_id}"
        asset_id = uuid4().hex
        async with get_db_session() as db:
            db.add(FileAsset(id=asset_id, user_id=owner["id"], workspace_id=owner["default_workspace_id"],
                             name="product.mov", oss_key=f"assets/{asset_id}/product.mov", mime="video/quicktime",
                             size=500, source="user", status="ready", is_deleted=False,
                             created_at=datetime.now(timezone.utc)))
        saved = await client.patch(path, json={"revision": 1, "asset_ids": [asset_id], "page": "review"})
        assert saved.status_code == 200, saved.text
        action = await client.post(f"{path}/actions", json={
            "revision": saved.json()["revision"], "action": "prepare", "request_id": uuid4().hex,
        })
        assert action.status_code == 200, action.text

    lease, batch = await inbox._reserve_and_claim(session_id, owner["id"])
    try:
        if deleted:
            async with get_db_session() as db:
                (await db.get(FileAsset, asset_id)).is_deleted = True
        result = await inbox._deliver_claimed_batch(lease, batch)
        deliver.assert_not_awaited()
        item_ids = tuple(item.id for item in batch.receipts)
        if deleted:
            assert result.terminal_item_ids == item_ids and result.result_message_id
        else:
            assert result.runnable_item_ids == item_ids and not result.terminal_item_ids
    finally:
        await lease.release(session_status="idle")


def test_remake_preserves_eyelines_serving_endpoints_and_store_card():
    from video.providers import runninghub as video_runninghub
    from video.timeline import Timeline

    adaptation = remake_case.Adaptation(product="麻辣小龙虾", reveal_copy="刚出锅，趁热吃。", end_copy="趁热吃")
    shots = remake_case.storyboard(adaptation)
    ids = [f"asset_shot{index}" for index in range(1, 8)]
    assert [shot["duration"] for shot in shots] == [4, 4, 5, 4, 4, 6, 3]
    assert "四目相对" in shots[1]["first_frame"] and "空隔热垫" in shots[2]["first_frame"]
    assert [shot["shot"] for shot in shots if shot["product_visible"]] == [3, 4, 7]
    assert shots[2]["spoken_line"] == "这顿我请。刚出锅，趁热吃。"
    assert "转正了" in shots[5]["spoken_line"] and "两双筷子" in shots[5]["spoken_line"]
    assert (remake_case.ASSETS / "03-end.jpg").is_file()
    for shot, first in zip(shots, ids, strict=True):
        assert (remake_case.ASSETS / f"{shot['shot']:02d}.jpg").is_file()
        last = "asset_landing" if shot["shot"] == 3 else None
        req = remake.shot_request("light:case", shot, first, adaptation.product, last)
        roles = tuple(ref.role for ref in req.input_assets)
        assert roles == (("first_frame", "last_frame") if last else ("first_frame",))
        assert bool(req.spoken_line) != req.no_speech and req.seed is None
        video_runninghub.validate(remake_case.MODEL, resolution=req.resolution, ratio=req.ratio,
                                  duration=req.duration, input_mimes=["image/jpeg"] * len(roles),
                                  roles=roles, generate_audio=req.generate_audio, prompt=req.prompt)
    from video.timeline import Cue
    dialogue = {shot["shot"]: remake.Dialogue([Cue(text=shot["spoken_line"], from_sec=0.41, to_sec=2)],
                                               max(5, shot["duration"])) for shot in shots if shot["spoken_line"]}
    dialogue[1] = remake.Dialogue([Cue(text=shots[0]["spoken_line"], from_sec=2.03, to_sec=4.59)], 5)
    dialogue[3] = remake.Dialogue([Cue(text=shots[2]["spoken_line"], from_sec=0.41, to_sec=4.57)], 6, "asset_voice")
    cut = Timeline.model_validate(remake.build_timeline(shots, ids, dialogue, lettering_asset="asset_card"))
    assert [track.asset for track in cut.shots] == ids and cut.duration_sec == 30
    assert cut.shots[0].in_sec == 0.71 and cut.captions[0].to_sec == 3.88
    assert cut.audio[0].asset == "asset_voice" and cut.audio[0].from_sec == 8
    assert len(cut.captions) == 6 and all(cue.to_sec <= 27 for cue in cut.captions)
    assert (cut.captions[2].from_sec, cut.captions[2].to_sec) == (8.41, 12.57)
    assert [(layer.asset, layer.from_sec, layer.to_sec) for layer in cut.overlays] == [("asset_card", 27, 30)]
    assert not cut.texts




def test_recognized_dialogue_keeps_script_spelling_and_sentence_pauses():
    spans = [{"text": "你转正了。", "from_sec": 0.7, "to_sec": 1.68},
             {"text": "下回带两双筷子。", "from_sec": 3.23, "to_sec": 5.51}]
    cues = remake._spoken_cues("你转正了！下回，带两双筷子。", spans)
    assert [(cue.text, cue.from_sec, cue.to_sec) for cue in cues] == [
        ("你转正了！", 0.7, 1.68), ("下回，带两双筷子。", 3.23, 5.51)]
    assert remake._spoken_cues("这顿我请。", spans) == []
    assert remake._spoken_cues("这顿我请。", []) == []


def test_old_generated_screenplay_does_not_override_new_template_beats():
    old = {"script": "【方案】约 20 秒，镜头1｜空盘"}
    assert remake_case.reference_copy(old) == ""
    assert "两双筷子" in remake_case.display_script(remake_case.Adaptation())


def test_video_progress_uses_the_composition_receipt_instead_of_one_shot():
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        light_entry="video", status="idle", created_at=now - timedelta(seconds=10),
        light_production={**forms.initial_form("video", "巷口", ""), "template": "twist", "run": {"action": "render"}},
    )
    partial = SimpleNamespace(created_at=now, data={"asset_id": "clip", "mime_type": "video/mp4", "relation": {"role": "final"}})
    assert production._output_candidates(row, [], [partial]) == []
    job = SimpleNamespace(kind="compose", status="in_progress", result_data={})
    assert production._work_view(row, None, [job], None, False) == {"status": "working", "phase": "compose"}
    job.status, job.output_asset_id, job.completed_at = "completed", "ims-result", now
    assert production._output_candidates(row, [job], [partial]) == ["ims-result"]


def test_writing_copy_exposes_only_preparation_tools():
    names = ("light_production_form", "footage_analyze", "video_generate", "image_gen",
             "video_compose", "desktop_publish")
    tools = {name: SimpleNamespace(id=name) for name in names}
    session = SimpleNamespace(light_entry="footage_edit", light_production={"revision": 1})
    assert set(forms.restrict_guided_tools(tools, session, "prepare")) == {"light_production_form", "footage_analyze"}
    editing = {"footage_analyze", "video_compose"}
    assert set(forms.restrict_guided_tools(tools, session, "render")) == editing
    session.light_production["creative_effects"] = True
    assert set(forms.restrict_guided_tools(tools, session, "render")) == editing | {"image_gen"}
    session.light_production["run"] = {"creative_motion": True}
    assert set(forms.restrict_guided_tools(tools, session, "render")) == editing | {"image_gen", "video_generate"}
    assert set(forms.restrict_guided_tools(tools, session, "prepare")) == {"light_production_form", "footage_analyze"}


def test_older_desktop_database_preserves_its_sessions():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE sessions (id TEXT, user_id TEXT, workspace_id TEXT, kind TEXT, is_deleted BOOLEAN)"
        )
        connection.exec_driver_sql("INSERT INTO sessions VALUES ('existing', 'owner', 'shop', 'normal', 0)")
        _upgrade_desktop_assistant_columns(connection)
        assert connection.exec_driver_sql("SELECT id, light_production FROM sessions").one() == ("existing", None)
    engine.dispose()


def test_wan_edit_uses_real_audio_and_rejects_a_single_packshot():
    from PIL import Image
    from light import wan_edit, wan_remake, wan_story
    from video.timeline import Timeline
    lines = [wan_story.Line(speaker="女儿", text="第一只给你。"), wan_story.Line(speaker="妈妈", text="趁热吃。")]
    words = [{"text": "第一只给你", "from_sec": 2., "to_sec": 4.}, {"text": "趁热吃", "from_sec": 5., "to_sec": 6.}]
    cues = wan_edit.captions(lines, {"sentences": [], "words": words})
    assert [(c["from_sec"],c["to_sec"],c["text"]) for c in cues] == [(2,4,"第一只给你。"),(5,6,"趁热吃。")]
    ends = [297,330,350,359]
    frames = {i: Image.new("RGB",(20,40),"white" if i==359 else "black") for i in ends}
    assert wan_edit.continuous_ends(ends,frames) == ends[:-1]
    cuts = [{"source":f"asset_{i}","in_sec":.04,"duration_sec":n,"shot":i,"cues":cues if i<3 else [],"heard":""}
            for i,n in enumerate((10.5,11.6,3.2),start=1)]
    timeline=wan_remake.timeline_for(cuts,"art")
    assert len(Timeline.model_validate(timeline).captions)==4
    extra = {"text": "这锅热吃", "from_sec": 4.1, "to_sec": 4.8}
    omit = wan_edit.dialogue_gaps(cues, {"words": [words[0], extra, words[1]]})
    assert omit and wan_edit.dialogue_gaps(cues, {"words": words}) == []
    cleaned = Timeline.model_validate(wan_remake.timeline_for(
        [cuts[0], {**cuts[1], "omit_speech": omit}, cuts[2]], "art"))
    assert cleaned.shots[1].volume == 0
    sound = [clip for clip in cleaned.audio if clip.asset == cuts[1]["source"]]
    assert len(sound) == 3 and sound[1].in_sec > cues[-1]["to_sec"]
    key="light:session:2:wan-story-v1:final:proof"
    run={"wan_final_key":key,"wan_cuts":cuts,"remake_version":wan_story.VERSION}
    job=SimpleNamespace(kind="compose",status="completed",output_asset_id="video",idempotency_key=key,
                        request_data={"duration_sec":25.3,"timeline":timeline})
    assert wan_story.is_complete_cut(run,job) and remake_case.owns_job(job)
    job.request_data={**job.request_data,"timeline":{**timeline,"shots":timeline["shots"][2:]}}
    assert not wan_story.is_complete_cut(run,job)
    job.request_data={"duration_sec":4,"timeline":timeline}
    assert not wan_story.is_complete_cut(run,job)


async def test_wan_intermediate_does_not_attach_or_wake_a_second_director():
    from light import wan_story
    from video.tools.production import _attach_completed
    from tool.framework.tool import ToolContext
    from video.job_recovery import resume_conversation
    row=SimpleNamespace(kind="segment",idempotency_key=f"light:s:5:{wan_story.VERSION}:shot3",
                        session_id="s",user_id="u",output_asset_id="pack")
    assert not await resume_conversation(row)
    assert not await _attach_completed(row, ToolContext(session_id="s",message_id="m"))
    form = {**forms.initial_form("video", "巷口", ""), "template": wan_story.TEMPLATE,
            "run": {"action": "render", "remake_version": wan_story.VERSION}}
    session = SimpleNamespace(light_entry="video", light_production=form, status="error")
    row.status, row.result_data = "in_progress", {}
    assert production._work_view(session, SimpleNamespace(state="settled"), [row], None, False)["status"] == "failed"


def test_wan_copy_guides_the_director_and_only_adapted_lines_go_to_the_camera():
    from PIL import Image
    from light import wan_edit, wan_remake, wan_story

    reference = "给晚归的人留一锅虾。片尾想写「趁热吃」。"
    form = {"shop": "巷口", "brief": "做小龙虾广告", "reference_copy": reference, "asset_ids": ["dish"]}
    assert reference in wan_story.planning_instruction(form, "prepare")
    scene = wan_story.Scene(action="女儿望向妈妈，浮出宣传字「趁热吃」。", lines=[
        wan_story.Line(speaker="女儿", text="妈，我回来了"), wan_story.Line(speaker="妈妈", text="还热着。"),
    ])
    plan = wan_story.Plan(title="留的那一锅", product="小龙虾", appearance="红壳", setting_and_cast="母女在店里",
                          opening_frame="盖好的锅", reveal_frame="揭盖", opening=scene, response=scene, headline="趁热吃")
    first = wan_remake.shot_request("light:test", 1, plan, "opening", "reveal", "母女对望，出现文字「趁热吃」。")
    assert first.spoken_line == "妈，我回来了。还热着。"
    assert reference not in first.prompt and plan.headline not in first.prompt
    pack = wan_remake.shot_request("light:test", 3, plan, "previous-frame", None, "桌上唯一的锅")
    assert pack.no_speech and not pack.spoken_line and plan.headline not in pack.prompt
    assert [r.asset_id for r in pack.input_assets] == ["previous-frame"]
    transcript = {"words": [{"from_sec": 1, "to_sec": 4, "text": "妈我回来了还热着"},
                            {"from_sec": 6, "to_sec": 8, "text": "片尾想写趁热吃"}]}
    assert not wan_edit.captions(scene.lines, transcript)
    previous = Image.new("RGB", (32, 64), "gray")
    frames = {0: previous, 1: Image.new("RGB", (32, 64), "black")}
    assert wan_edit.matched_starts([0, 1], frames, previous)[0] == [0]
    assert wan_edit.held_product_ends([0, 1], frames, previous) == [0]
    shifted = previous.copy()
    shifted.paste("white", (0, 0, shifted.width, shifted.height // 3))
    plate = wan_edit.product_backdrop(previous, {1: previous, 50: shifted})
    assert plate.getpixel((5, 5))[-1] == 255 and plate.getpixel((5, 45))[-1] == 0
    assert wan_edit.product_backdrop(previous, {0: previous}) is None
    pack = wan_remake.shot_request("light:test", 3, plan, "previous-frame", "hold-frame", "镜头向后拉回母女")
    assert [r.role for r in pack.input_assets] == ["first_frame", "last_frame"]
    assert "镜头向后拉回母女" not in pack.prompt
    tools = {name: SimpleNamespace(id=name) for name in ("light_wan_story", "capability_search", "video_generate")}
    session = SimpleNamespace(light_entry="video", light_production={"template": wan_story.TEMPLATE})
    assert list(forms.restrict_guided_tools(tools, session, "prepare")) == ["light_wan_story"]
    assert "light_wan_story" not in forms.restrict_guided_tools(tools, session, None)
    assert wan_story.StoryRequest(action="render").plan is None


@pytest.mark.parametrize("vision_model", ["openai/vision-test", "openai/MiniMax/MiniMax-M3.1-Flash"])
async def test_wan_editor_reads_the_vision_tools_selected_frames(monkeypatch, vision_model):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock
    import litellm
    from trajectory import capture as trajectory
    from light import wan_edit
    from core import config
    monkeypatch.setattr(config, "get_config", lambda: SimpleNamespace(model=vision_model))

    @asynccontextmanager
    async def scope(*args, **kwargs):
        yield SimpleNamespace(chunk=AsyncMock())

    async def completion(**opts):
        function = opts["tools"][0]["function"]
        assert function["name"] == "choose_cut"
        if "MiniMax" in vision_model:
            assert opts["tool_choice"] == "auto"
            assert opts["extra_body"]["reasoning_effort"] == "medium"
        else:
            assert opts["tool_choice"]["function"]["name"] == "choose_cut"
        assert function["parameters"]["properties"]["last"]["enum"] == [344, 351]
        args = '{"first":1,"last":344,"reason":"动作完成","continuity":"锅盖在右侧","retake":false}'
        call = SimpleNamespace(function=SimpleNamespace(name="choose_cut", arguments=args))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None, tool_calls=[call]))])

    monkeypatch.setattr(wan_edit, "_check", AsyncMock())
    monkeypatch.setattr(trajectory, "service_scope", scope)
    monkeypatch.setattr(trajectory, "capture_service_dispatch", scope)
    monkeypatch.setattr(litellm, "acompletion", completion)
    decision, _ = await wan_edit.decide(None, {}, "image", "asset", [0, 1], [344, 351])
    assert decision.first == 1 and decision.last == 344


async def test_new_review_contract_rechecks_old_cuts_and_preserves_its_own_progress(monkeypatch):
    from unittest.mock import AsyncMock
    import pytest
    from db.models.session import Session
    from light import wan_story
    from light.mode import LightError
    from tool.framework.tool import ToolContext

    owner = await _user()
    monkeypatch.setattr(mode, "_workspace_facts", AsyncMock(return_value={"plan_id": "free", "paid_plan": False, "desktop": False, "bound": set()}))
    async with _client(owner) as client:
        created = await client.post("/api/light/productions", json={"entry_id": "video"})
        assert created.status_code == 201
        sid = created.json()["session_id"]
    old_cut = {"shot": 1, "source": "original-paid-take", "in_sec": 0, "duration_sec": 3}
    async with get_db_session() as db:
        row = await db.get(Session, sid)
        row.light_production = {**row.light_production, "run": {"job_prefix": "production", "remake_version": wan_story.VERSION,
                                                               "wan_cuts": [old_cut], "wan_final_key": "old-final"}}
    ctx = ToolContext(session_id=sid, user_id=owner["id"], workspace_id=owner["default_workspace_id"])
    new = await production.begin_reference_edit(ctx, "production", "cast-v3")
    assert new["wan_cuts"] == [] and "wan_final_key" not in new
    assert new["wan_edit_history"][0]["cuts"] == [old_cut]
    checked = {**old_cut, "review_version": "cast-v3"}
    await production.save_wan_edit(ctx, "production", cuts=[checked])
    resumed = await production.begin_reference_edit(ctx, "production", "cast-v3")
    assert resumed["wan_cuts"] == [checked] and len(resumed["wan_edit_history"]) == 1
    with pytest.raises(LightError):
        await production.begin_reference_edit(ctx, "other-production", "next-review")


async def test_out_of_order_reference_cuts_survive_reload_and_require_a_complete_final():
    from light import reference_quality, wan_story
    from light.mode import LightError
    from session.session import create_session
    from tool.framework.tool import ToolContext

    owner = await _user()
    run = {"job_prefix": "film", "remake_version": wan_story.VERSION, "wan_review_version": "review",
           "remake_adaptation": {"format": "shot-list-v2", "shots": [{}] * 5}}
    row = await create_session(user_id=owner["id"], workspace_id=owner["default_workspace_id"],
                               light_entry="video", light_production={"run": run})
    ctx = ToolContext(session_id=row.id, user_id=owner["id"], workspace_id=owner["default_workspace_id"])
    cuts = [{"shot": i, "source": f"take{i}", "review_version": "review"} for i in range(1, 6)]
    for i in (4, 2, 4):
        await production.save_reference_cut(ctx, "film", cuts[i])
    snapshot = await production.begin_reference_edit(ctx, "film", "review")
    assert snapshot["wan_cuts"] == [cuts[2], cuts[4]]
    with pytest.raises(LightError):
        await production.save_reference_quality(ctx, "film", {
            "version": reference_quality.VERSION, "input_digest": reference_quality.fingerprint(snapshot["wan_cuts"]),
        })
    with pytest.raises(LightError):
        await production.save_wan_edit(ctx, "film", cuts=snapshot["wan_cuts"], final_key="final")
    with pytest.raises(LightError):
        await production.save_reference_cut(ctx, "film", {**cuts[2], "source": "replacement"})
    with pytest.raises(LightError):
        await production.save_reference_cut(ctx, "film", {**cuts[0], "review_version": "old"})
    with pytest.raises(LightError):
        await production.save_reference_cut(ctx, "another-film", cuts[0])
    for i in (1, 3, 0):
        await production.save_reference_cut(ctx, "film", cuts[i])
    completed = await production.save_wan_edit(ctx, "film", cuts=cuts, final_key="final")
    assert completed["wan_cuts"] == cuts and completed["wan_final_key"] == "final"


def test_shot_progress_counts_only_distinct_shots_in_the_current_render():
    run = {"action": "render", "remake_stage": "wan_shots", "job_prefix": "work",
           "remake_adaptation": {"format": "shot-list-v2", "shots": [{}] * 5},
           "wan_cuts": [{"shot": 3, "source": "saved"}]}
    row = SimpleNamespace(status="busy", light_entry="video", light_production={"run": run})

    def segment(index, key, status="completed"):
        return SimpleNamespace(kind="segment", idempotency_key=key, status=status, request_data={"shot": index},
                               output_asset_id="clip" if status == "completed" else None)

    jobs = [segment(1, "work:shot1"), segment(1, "work:shot1:retry:a"),
            segment(2, "work:shot2"), segment(2, "work:shot2:retake:v", "in_progress"),
            segment(4, "work-old:shot4"), segment(5, "work:shot5", "generating")]
    progress = production._work_view(row, None, jobs, None, False)["shot_progress"]
    assert progress == {"total": 5, "filmed": 3, "reviewed": 1, "retaking": 1, "phase": "wan_shots"}
    run.update(remake_stage="wan_edit", wan_quality={"status": "reviewing"})
    assert production._work_view(row, None, jobs, None, False)["shot_progress"]["phase"] == "wan_quality"
    run.update(remake_stage="compose", wan_final_key="work:final:digest")
    old = SimpleNamespace(kind="compose", idempotency_key="work:final:old", status="completed", output_asset_id="old")
    assert production._work_view(row, None, [old], None, False)["shot_progress"]["phase"] == "compose"
    old.idempotency_key = "work:final:digest:retry:a"
    assert production._work_view(row, None, [old], None, False)["shot_progress"]["phase"] == "wan_delivery"
    row.light_production = {"run": {"action": "render", "remake_stage": "wan_shots"}}
    assert "shot_progress" not in production._work_view(row, None, jobs, None, False)


def test_commercial_progress_counts_the_latest_verdict_for_each_paid_take():
    from light import production
    from light.commercial import plan as commercial_plan

    decisions = {"raised-hand": {"ok": True, "cut": {"shot": 11, "review_board": "old-board"}},
                 "entry-review": {"ok": False, "replaces_review": "raised-hand"},
                 "office-old": {"ok": False},
                 "office-new": {"ok": True, "replaces_review": "office-old",
                                "cut": {"shot": 25, "review_board": "office-board"}}}
    run = {"action": "render", "job_prefix": "work", "remake_adaptation": {"format": commercial_plan.FORMAT},
           "director_decisions": decisions}
    assert production._shot_progress(run, [], "wan_shots")["reviewed"] == 1
    decisions["fresh-entry"] = {"ok": True, "cut": {"shot": 11, "review_board": "actual-hand-entry"}}
    assert production._shot_progress(run, [], "wan_shots")["reviewed"] == 2


def test_vietnamese_production_language_applies_to_multiple_templates():
    from light import remake, remake_case, soda_story, video_language
    from light.reference_plan import Shot

    assert video_language.for_form({"brief": "Tao video quang cao quan an."}, "zh-CN") == "vi"
    assert video_language.for_form({"reference_copy": "", "script": "Tôm hùm đất cay."}, "zh-CN") == "vi"
    assert video_language.for_form({"brief": "拍一条美食广告"}, "vi-VN") == "vi"
    assert video_language.for_form({"brief": "请用英文输出"}, "vi-VN") == "en"

    plan = remake_case.Adaptation(taste_copy="Để tôi nếm miếng tôm.").localized("vi")
    script = remake_case.display_script(plan)
    assert "Ai trả tiền bữa này?" in script and "Thẻ kết" in script and "这顿我请" not in script
    take = remake_case.storyboard(plan)[3]
    request = remake.shot_request("test", take, "photo", plan.product)
    assert request.spoken_line == plan.taste_copy
    assert "Tiếng Việt" in request.prompt and "普通话" not in request.prompt

    shot = Shot(scene="Bến tàu", seconds=5, frame="Cận cảnh", action="Quay sang",
                speaker="Vũ", line="Để tôi nếm miếng tôm này trước nhé.")
    request = soda_story.shot_request("test", 1, shot, "photo", language="vi")
    assert request.spoken_line == shot.line and "Tiếng Việt" in request.prompt


def test_menu_and_poster_use_the_artwork_language_and_keep_confirmed_text():
    from types import SimpleNamespace

    from light import production_form as forms

    menu = forms.initial_form("menu", "Bếp Nhà", "")
    menu.pop("output_language")
    menu.update(template="bilingual_table", dishes=[{"name": "Bánh mì bơ tỏi", "price": "32.000 ₫"}])
    menu["run"] = {"artwork_language": forms.artwork_language(menu, "zh-CN")}
    prompt = forms.turn_instruction(SimpleNamespace(light_entry="menu", light_production=menu, id="test"), "render")
    assert "Vietnamese (Tiếng Việt) first and English second" in prompt
    assert "Bánh mì bơ tỏi" in prompt and "32.000 ₫" in prompt
    assert "中文菜名在上" not in prompt

    poster = forms.initial_form("poster", "Bếp Nhà", "Write the poster in Vietnamese")
    poster.pop("output_language")
    poster["poster_title"] = "Món mới, vị quen"
    poster["script"] = "Gỏi cuốn tôm tươi"
    poster["run"] = {"artwork_language": forms.artwork_language(poster, "en-US")}
    prompt = forms.turn_instruction(SimpleNamespace(light_entry="poster", light_production=poster, id="test"), "render")
    assert "Artwork and newly written copy language: Vietnamese" in prompt
    assert "Món mới, vị quen" in prompt and "Gỏi cuốn tôm tươi" in prompt
    assert "currency symbols and separators" in prompt


@pytest.mark.parametrize("entry,template,action,expected", [
    ("poster", "", "prepare", "light_production_form"),
    ("poster", "", "render", "image_gen"),
    ("video", "gallery_wishes", "render", "light_gallery"),
])
def test_guided_receipt_requires_the_tool_and_action_bound_to_this_button(entry, template, action, expected):
    from types import SimpleNamespace
    from light.workflow import ProductionTurn
    from models.message import TextPart
    from video.storyboard_template import GALLERY_WISHES

    session = SimpleNamespace(light_entry=entry, light_production={"template": GALLERY_WISHES if template else ""})
    user = SimpleNamespace(parts=[TextPart(text="button", origin="human",
        origin_ref={"entrypoint": "light_production", "action": action})])
    workflow = ProductionTurn(session, user)
    def part(tool, marker, status):
        return SimpleNamespace(canonical_tool_id=tool, metadata={"guided_action_finished": marker},
                               status=status, error="original pause reason", output="")

    assert workflow.settlement([part(expected, action, "completed")]) == ("stop", None)
    assert workflow.settlement([part(expected, action, "error")]) == (
        "error", {"code": "GUIDED_PRODUCTION_PAUSED", "message": "original pause reason"})
    assert workflow.settlement([part("light_wan_story", action, "completed")]) is None
    assert workflow.settlement([part(expected, "other", "completed")]) is None
    assert workflow.settlement([part(expected, action, "waiting_input")]) is None



def test_saved_image_channel_preferences_share_the_legacy_module_identity():
    from image import preferences
    from image import preferences as image_pref
    from image.preferences import available_channels

    assert image_pref is preferences
    assert available_channels is preferences.available_channels



@pytest.mark.parametrize("light_first", [True, False])
async def test_specific_workflow_precedes_plain_chat_defaults_in_any_plugin_order(light_first):
    from agent import extensions as ext
    from agent.tools.catalogue_sources import step_workflow
    from light.prompt import output_language_line
    from light.tool_catalog import LightToolCatalog

    owned = object()
    class OtherCatalog:
        name = "other"

        def tools(self):
            return []

        def turn_workflow(self, session, _user):
            return owned if session.other else None

    registry = ext.KernelExtensions()
    light, other = LightToolCatalog(), OtherCatalog()
    for catalog in ((light, other) if light_first else (other, light)):
        registry.add_tool_catalog(catalog)
    session = SimpleNamespace(kind="normal", light_entry=None, light_production=None, other=True)
    with ext.use(registry):
        assert step_workflow(session, None) is owned
        session.light_entry = "poster"
        with pytest.raises(ValueError, match="Conflicting turn_workflow owners"):
            step_workflow(session, None)
        session.light_entry, session.other = None, False
        ordinary = step_workflow(session, None)
        tools = {key: SimpleNamespace(id=key) for key in ("read", "light_gallery", "light_production_form")}
        assert list(ordinary.tools(tools)) == ["read"]
        assert await ordinary.prompt(user_id=None, language="vi", ctx=None, first_step=True,
                                     stable=True, include_language=True) == (output_language_line("vi"), [])


@pytest.mark.parametrize("template,tool_id", [("gallery", "light_gallery"), ("wan_story", "light_wan_story")])
def test_button_keeps_only_its_allowed_tool_resident(template, tool_id):
    from agent.tools.exposure import build_eligible_catalog, portable_plan
    from light.tool_catalog import LightToolCatalog
    from light.workflow import ProductionTurn
    from models.message import TextPart
    from video.storyboard_template import GALLERY_WISHES

    session = SimpleNamespace(light_entry="video",
                              light_production={"template": GALLERY_WISHES if template == "gallery" else template})
    user = SimpleNamespace(parts=[TextPart(text="button", origin="human",
        origin_ref={"entrypoint": "light_production", "action": "render"})])
    workflow = ProductionTurn(session, user)
    original = next(tool for tool in LightToolCatalog().tools() if tool.id == tool_id)

    def direct(tools):
        return portable_plan(build_eligible_catalog(tools), agent_name="build").direct_ids

    assert direct(workflow.tools({tool_id: original})) == (tool_id,)
    assert direct(workflow.tools({})) == ()
    assert direct({tool_id: original}) == ()


def test_only_guided_prepare_and_render_select_cloud_asset_references():
    from agent.extensions import KernelExtensions, use
    from agent.inbox import uses_guided_asset_delivery
    from light.tool_catalog import LightToolCatalog

    session = SimpleNamespace(light_production={"template": "wan_story"})
    registry = KernelExtensions()
    button = {"entrypoint": "light_production", "action": "render"}
    with use(KernelExtensions()):
        assert not uses_guided_asset_delivery(session, button)
    registry.add_tool_catalog(LightToolCatalog())
    with use(registry):
        for action in ("prepare", "render"):
            assert uses_guided_asset_delivery(session, dict(button, action=action))
        assert not uses_guided_asset_delivery(session, dict(button, action="review"))
        assert not uses_guided_asset_delivery(session, dict(button, entrypoint="chat"))
        assert not uses_guided_asset_delivery(SimpleNamespace(light_production=None), button)


async def test_legacy_light_model_picks_cannot_override_fixed_product_chat(monkeypatch):
    from api import sessions as routes
    from core.config import OpenBoxConfig
    from db.repository.preference_repo import PgPreferenceRepo

    owner = await _user()
    identity = {"user_id": owner["id"], "workspace_id": owner["default_workspace_id"]}
    monkeypatch.setattr("core.config.get_config", lambda: OpenBoxConfig())
    initial = "openai/initial"
    picked = "openai/picked"
    later = "openai/later"
    prefs = PgPreferenceRepo()
    await prefs.upsert(owner["id"], default_model=initial)
    async with _client(owner) as client:
        sid = (await client.post("/api/light/productions", json={"entry_id": "menu"})).json()["session_id"]
    session = await get_session(sid, user_id=owner["id"])

    body = routes.PromptBody(text="use this choice", delivery="followup", client_message_id=uuid4().hex,
                             model=picked, model_selected=True)
    await routes._accept_prompt(session, body, owner["id"])
    from core.config import PRODUCT_CHAT_MODEL
    assert (await routes.get_session(sid, identity))["model"] == PRODUCT_CHAT_MODEL
    await prefs.upsert(owner["id"], default_model=later)
    await routes.update_session(sid, routes.UpdateSessionBody(model=later), identity)
    await routes._accept_prompt(session, body, owner["id"])
    view = await production.get(owner["id"], identity["workspace_id"], sid)
    assert (view["chat_model"], view["chat_model_source"]) == (PRODUCT_CHAT_MODEL, "platform")


def test_output_language_applies_to_new_menus_and_footage_edits():
    from types import SimpleNamespace

    from light import production_form as forms

    menu = forms.initial_form("menu", "Bếp Nhà", "中文文案")
    menu.update(template="bilingual_table", output_language="巴西葡萄牙语")
    prompt = forms.turn_instruction(SimpleNamespace(light_entry="menu", light_production=menu, id="test"), "prepare")
    assert 'Artwork and newly written copy language: "巴西葡萄牙语".' in prompt
    assert 'Use "巴西葡萄牙语" first and English second' in prompt

    footage = forms.initial_form("footage_edit", "", "中文文案")
    footage.update(output_language="Tiếng Việt", run={"output_language": "Tiếng Việt"})
    prompt = forms.turn_instruction(
        SimpleNamespace(light_entry="footage_edit", light_production=footage, id="test"), "render")
    assert '"language": "Tiếng Việt"' in prompt
    assert "不改动原始录音" in prompt
