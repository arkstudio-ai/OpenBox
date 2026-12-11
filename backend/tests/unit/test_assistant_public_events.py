"""Queued frames and reconnect snapshots obey current audience at egress.

V2 (PERSONAL_ASSISTANT_DESIGN_V2.md 4.2, 11.2): assistant and task sessions
stream like ordinary chats to their current readers; there is no
"assistant.history.changed" collapsing.
"""
import asyncio
import json
import pytest
from fastapi import HTTPException

from db.base import get_db_session
from db.models.workspace import WorkspaceMember
from assistant.service import ensure_main_session
from session.public_events import public_event
from session.session import create_session
from api.ws import _enqueue_recovery_snapshot, _send_loop
from auth.socket_access import SocketAccess
from tests.unit.test_assistant_foundation import accounts, assistant_database  # noqa: F401


async def test_private_main_frames_stream_to_the_owner_and_other_members_cannot_subscribe():
    owner, other, workspace = await accounts()
    main = await ensure_main_session(user_id=owner, workspace_id=workspace)
    for kind in ("message.created", "message.updated", "tool.completed", "session.compaction.complete",
                 "part.delta", "message.text_delta"):
        event = {"type": kind, "data": {"sessionId": main.id, "userId": owner, "generation": 1,
            "message": {"parts": [{"text": "OWNER_TRANSCRIPT"}]}, "delta": "OWNER_TRANSCRIPT"}}
        assert await public_event(owner, event) == event
        assert await public_event(other, event) is None


async def test_send_pump_checks_membership_after_payload_was_queued_and_recovery_omits_revoked_sessions():
    owner, _, workspace = await accounts()
    main = await ensure_main_session(user_id=owner, workspace_id=workspace)
    queue = asyncio.Queue()
    queue.put_nowait({"type": "message.created", "data": {"sessionId": main.id, "message": {"text": "OLD_SECRET"}}})
    async with get_db_session() as db:
        (await db.get(WorkspaceMember, (workspace, owner))).status = "removed"
    queue.put_nowait({"type": "server.heartbeat", "data": {}})
    sent = []
    class Socket:
        async def send_json(self, event):
            sent.append(event)
            raise asyncio.CancelledError()
    with pytest.raises(HTTPException) as denied:
        await _send_loop(Socket(), queue,
            access=SocketAccess(owner, workspace, "web", None, True))
    assert denied.value.status_code == 403
    assert sent == []
    recovery = asyncio.Queue()
    await _enqueue_recovery_snapshot(owner, recovery)
    assert recovery.empty()
    assert "OLD_SECRET" not in json.dumps(sent)


async def test_workspace_session_streaming_is_preserved_for_authorized_viewers():
    owner, other, workspace = await accounts()
    normal = await create_session(user_id=owner, workspace_id=workspace)
    event = {"type": "part.delta", "data": {"sessionId": normal.id, "delta": "Ordinary live text"}}
    assert await public_event(owner, event) == event
    assert await public_event(other, event) == event


async def test_private_descendant_frames_reach_only_their_owner():
    owner, other, workspace = await accounts()
    main = await ensure_main_session(user_id=owner, workspace_id=workspace)
    child = await create_session(user_id=owner, workspace_id=workspace, parent_id=main.id)
    for kind in ('message.created', 'message.updated', 'tool.completed', 'session.title', 'question.asked',
                 'question.updated', 'permission.asked', 'todo.updated', 'part.delta', 'part.created',
                 'part.updated', 'message.text_delta', 'tool.running', 'session.status'):
        event = {'type': kind, 'data': {'sessionId': child.id, 'generation': 4, 'status': 'waiting_input',
            'text': 'OWNER_ONLY_TEXT', 'title': 'OWNER_ONLY_TEXT', 'question': {'text': 'OWNER_ONLY_TEXT'}}}
        assert await public_event(owner, event) == event
        assert await public_event(other, event) is None


async def test_failure_frame_follows_the_current_audience():
    owner, other, workspace = await accounts()
    main = await ensure_main_session(user_id=owner, workspace_id=workspace)
    for code in ("ASSISTANT_TURN_BUDGET", "PROVIDER_CODE"):
        event = {"type": "session.error", "data": {"sessionId": main.id, "generation": 1,
            "error": {"code": code, "message": "Provider detail for the owner"}}}
        assert await public_event(owner, event) == event
        assert await public_event(other, event) is None
    async with get_db_session() as db:
        (await db.get(WorkspaceMember, (workspace, owner))).status = "removed"
    assert await public_event(owner, event) is None


async def _pump(access: SocketAccess, events: list[dict], between=None) -> list[str]:
    """The frame types the real send loop hands one socket; ``between`` runs after the first frame is sent."""
    queue, sent, drained = asyncio.Queue(), [], asyncio.Event()

    class Socket:
        async def send_json(self, event):
            if event["type"] == "server.heartbeat":
                drained.set()
            else:
                sent.append(event["type"])

    async def flush():
        queue.put_nowait({"type": "server.heartbeat", "data": {}})
        await asyncio.wait_for(drained.wait(), 5)
        drained.clear()

    pump = asyncio.create_task(_send_loop(Socket(), queue, access=access))
    try:
        for index, event in enumerate(events):
            queue.put_nowait(event)
            if index == 0 and between is not None:
                await flush()
                await between()
        await flush()
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
    return sent


async def test_session_deleted_reaches_its_prior_readers_whether_or_not_the_socket_saw_the_session():
    from session.session import delete_session

    owner, peer, workspace = await accounts()
    access = SocketAccess(owner, workspace, "web", None, True)

    def deleted(session_id):
        return {"type": "session.deleted", "data": {"userId": owner, "sessionId": session_id,
                                                    "workspaceId": workspace}}

    # No grant is cached for the session: the notice is authorized afresh.
    cold = await create_session(user_id=owner, workspace_id=workspace, title="cold")
    await delete_session(cold.id, user_id=owner, workspace_id=workspace)
    assert await _pump(access, [deleted(cold.id)]) == ["session.deleted"]

    # A status frame just before the deletion left a five-second grant. The
    # notice arrives all the same, and a late frame for the session does not.
    warm = await create_session(user_id=owner, workspace_id=workspace, title="warm")
    status = {"type": "session.status", "data": {"userId": owner, "sessionId": warm.id, "status": "idle"}}
    assert await _pump(access, [status, deleted(warm.id), status],
                       between=lambda: delete_session(warm.id, user_id=owner, workspace_id=workspace)) == [
        "session.status", "session.deleted"]

    # Someone who has left the workspace hears of no deletion.
    shared = await create_session(user_id=owner, workspace_id=workspace, title="shared")
    await delete_session(shared.id, user_id=owner, workspace_id=workspace)
    assert await public_event(peer, deleted(shared.id)) == deleted(shared.id)
    async with get_db_session() as db:
        (await db.get(WorkspaceMember, (workspace, peer))).status = "removed"
    assert await public_event(peer, deleted(shared.id)) is None


async def test_deleting_a_chat_reaches_the_sockets_of_everyone_who_could_open_it(monkeypatch):
    """DELETE /session/{id}, the bus, its WebSocket bridge and each reader's send loop, all real."""
    import httpx
    from fastapi import FastAPI

    from api import sessions as routes
    from api.ws import ws_manager
    from auth import jwt, middleware
    from cache.memory_cache import MemoryCache
    from tests.unit.test_assistant_foundation import stranger

    owner, peer, workspace = await accounts()
    outsider = await stranger()
    monkeypatch.setattr(jwt, "_secret", "session-deleted-fanout-test-key")
    monkeypatch.setattr(middleware, "_auth_enabled", True)
    monkeypatch.setattr(middleware, "_cache", MemoryCache())
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/agent")
    headers = {"Authorization": "Bearer " + jwt.create_access_token(owner, "user"), "X-Workspace-Id": workspace}

    readers = {"owner": (owner, workspace), "owner's phone": (owner, workspace), "peer": (peer, workspace),
               "outsider": (outsider.user_id, outsider.workspace_id)}
    received = {name: [] for name in readers}
    sockets, pumps, drained = {}, [], {name: asyncio.Event() for name in readers}

    class Socket:
        def __init__(self, name):
            self.name = name

        async def send_json(self, event):
            if event["type"] == "server.heartbeat":
                drained[self.name].set()
            elif event["type"] == "session.deleted":
                received[self.name].append(event["data"]["sessionId"])

    for name, (user_id, socket_workspace) in readers.items():
        socket = sockets[name] = Socket(name)
        queue = ws_manager.register(user_id, socket)
        pumps.append(asyncio.create_task(_send_loop(
            socket, queue, access=SocketAccess(user_id, socket_workspace, "web", None, True))))

    async def delete(session_id):
        before = len(received["owner"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ws.test") as api:
            assert (await api.delete(f"/api/agent/session/{session_id}", headers=headers)).json() == {"ok": True}
        # The bridge queues the frame for every recipient at once, so the
        # owner's copy means the others' are queued too; a heartbeat behind it
        # shows each send loop has decided.
        async with asyncio.timeout(5):
            while len(received["owner"]) == before:
                await asyncio.sleep(0.01)
        for name, (user_id, _) in readers.items():
            drained[name].clear()
            await ws_manager.send_to_user(user_id, {"type": "server.heartbeat", "data": {}})
        async with asyncio.timeout(5):
            for event in drained.values():
                await event.wait()

    try:
        shared = await create_session(user_id=owner, workspace_id=workspace, title="shared")
        private = await create_session(user_id=owner, workspace_id=workspace, title="private", visibility="private")
        await delete(shared.id)
        await delete(private.id)
    finally:
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        for name, (user_id, _) in readers.items():
            ws_manager.unregister(user_id, sockets[name])

    # Both of the owner's devices hear of both; the peer only of the chat it could open.
    assert received == {"owner": [shared.id, private.id], "owner's phone": [shared.id, private.id],
                        "peer": [shared.id], "outsider": []}
