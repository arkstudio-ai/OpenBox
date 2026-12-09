"""Session message routes: bounded pages, and edits that touch one message.

A todo edit and a plan save no longer read the whole conversation. ASGI
dispatch and Session/Message/Part SQL are real; only the sandbox the plan
file is written to is replaced.
"""
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from api import sessions as routes
from models.message import PlanPart, TextPart
from session import session as sessions
from tests.unit.test_assistant_foundation import accounts, assistant_database  # noqa: F401


@pytest.fixture
async def conversation():
    from db.base import _ensure_single_user_legacy_tables, get_engine

    # The todo store is the pre-ORM kv_store.
    async with get_engine().begin() as connection:
        await connection.run_sync(_ensure_single_user_legacy_tables)
    owner, _, workspace = await accounts()
    session = await sessions.create_session(user_id=owner, workspace_id=workspace, title="edits")
    replies = []
    for turn in range(3):
        user = await sessions.create_user_message(session.id, f"turn {turn}", user_id=owner)
        if turn == 2:
            break  # the newest message is the person's, not yet answered
        reply = await sessions.create_assistant_message(session.id, user.id, model_id="m", user_id=owner)
        await sessions.save_part(TextPart(text=f"answer {turn}", session_id=session.id, message_id=reply.id),
                                 is_new=True, user_id=owner)
        replies.append(reply.id)
    plans = []
    for message_id, content in ((replies[0], "first draft"), (replies[1], "second draft"), (replies[1], "final")):
        part = PlanPart(path="/workspace/.openbox/plans/default.md", status="ready", content=content,
                        session_id=session.id, message_id=message_id)
        await sessions.save_part(part, is_new=True, user_id=owner)
        plans.append(part.id)
    return SimpleNamespace(owner=owner, workspace=workspace, session=session, replies=replies, plans=plans)


@pytest.fixture
def reads(monkeypatch):
    """Every get_messages call: its keyword arguments and the messages it returned."""
    calls = []
    get_messages = sessions.get_messages

    async def recording(*args, **kwargs):
        found = await get_messages(*args, **kwargs)
        calls.append((kwargs, [message.id for message in found]))
        return found

    monkeypatch.setattr(sessions, "get_messages", recording)
    return calls


def _client(world) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/agent")
    app.dependency_overrides[routes.get_current_user] = lambda: {"user_id": world.owner,
                                                                 "workspace_id": world.workspace}
    app.dependency_overrides[routes.get_workspace] = lambda: {"id": world.workspace}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://edits.test")


async def _parts(world, kind):
    return [(part["id"], message.id, part) for message in await sessions.get_messages(world.session.id,
                                                                                   user_id=world.owner)
            for part in (p.model_dump() for p in message.parts) if part["type"] == kind]


async def test_a_todo_edit_lands_on_the_newest_reply_without_reading_the_conversation(conversation, reads):
    async with _client(conversation) as client:
        response = await client.post(f"/api/agent/session/{conversation.session.id}/todo/items",
                                     json={"subject": "check the numbers"})
    assert response.status_code == 200, response.text
    assert reads == []
    [(_, message_id, todo)] = await _parts(conversation, "todo")
    assert message_id == conversation.replies[-1]
    assert [item["subject"] for item in todo["items"]] == ["check the numbers"]


async def test_a_plan_save_reads_only_the_message_holding_the_newest_plan(conversation, reads, monkeypatch):
    written = {}

    async def write_file(path, content):
        written[path] = content

    async def get_client(session_id, user_id):
        return SimpleNamespace(write_file=write_file)

    monkeypatch.setattr("sandbox.sandbox_manager.get_client", get_client)
    async with _client(conversation) as client:
        response = await client.put(f"/api/agent/session/{conversation.session.id}/plan",
                                    json={"content": "edited by hand"})
    assert response.status_code == 200, response.text
    assert list(written.values()) == ["edited by hand"]
    assert [ids for _, ids in reads] == [[conversation.replies[-1]]]
    assert {part_id: part["content"] for part_id, _, part in await _parts(conversation, "plan")} == {
        conversation.plans[0]: "first draft", conversation.plans[1]: "second draft",
        conversation.plans[2]: "edited by hand"}


async def test_the_offset_page_route_refuses_out_of_range_paging(conversation):
    path = f"/api/agent/session/{conversation.session.id}/message"
    async with _client(conversation) as client:
        # Old app builds walk the transcript 200 at a time.
        first = await client.get(path, params={"offset": 0, "limit": 200})
        beyond = await client.get(path, params={"offset": 200, "limit": 200})
        refused = [(await client.get(path, params=params)).status_code for params in (
            {"limit": 0}, {"limit": 201}, {"limit": 10**20}, {"offset": -1}, {"offset": 10**20})]
    assert first.status_code == 200 and len(first.json()) == 5
    assert beyond.status_code == 200 and beyond.json() == []
    assert refused == [422] * 5
