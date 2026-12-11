"""Main WebSocket endpoint — replaces SSE for real-time bidirectional communication.

Server → Client: session events, message deltas, tool status, permission/question requests
Client → Server: question replies, build trigger. Stop goes through the HTTP route.
"""
import asyncio
import json
from asyncio import QueueEmpty
from time import monotonic

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, Query

from auth import socket_access
from auth.ticket import consume_ticket
from auth.middleware import is_auth_enabled
from auth.socket_access import SocketAccess
from bus import bus
from core.log import create_logger

log = create_logger("api.ws")

router = APIRouter()

CRITICAL_EVENT_TYPES = {"session.status", "session.finalizing", "session.error", "message.created"}
BROADCAST_WHITELIST = {"build.progress", "build.complete", "build.error", "server.announcement"}
ACTIVE_SESSION_STATUSES = {"busy", "retry", "compacting"}
#: Session grants one socket keeps before expired ones are dropped.
_READABLE_GRANTS = 256


async def _has_active_agent_sessions(user_id: str) -> bool:
    """Durable guard used before deleting a disconnected user's sandbox."""
    try:
        from session.session import list_sessions

        sessions = await list_sessions(user_id=user_id)
        return any(
            (s.status.value if hasattr(s.status, "value") else str(s.status)) in ACTIVE_SESSION_STATUSES
            for s in sessions
        )
    except Exception as exc:
        # Losing a sandbox under a live run is worse than retaining it longer.
        log.warning(
            f"Could not check active sessions for user={user_id}; "
            f"deferring cleanup: {type(exc).__name__}"
        )
        return True


async def _enqueue_recovery_snapshot(user_id: str, queue: asyncio.Queue) -> None:
    """Replay durable session statuses after a socket reconnect.

    Pub/sub only carries events produced while a client is connected. A page
    opened after SESSION_STATUS=busy was published otherwise has no real-time
    signal until the next transition, so it incorrectly looks idle throughout
    the run. The DB snapshot closes that gap without replaying large histories.
    """
    try:
        from sqlalchemy import select

        from db.base import get_db_session
        from db.models.agent_driver import AgentDriverState
        from db.models.session import Session as SessionRow
        from session.policy import readable_session

        # Read public status and its Driver revision in one statement. Two
        # independent snapshots could otherwise pair an old ``idle`` with a
        # newly reserved generation and make that stale terminal state look
        # current to a reconnecting client.
        async with get_db_session() as db:
            rows = list((await db.execute(
                select(
                    SessionRow.id,
                    SessionRow.status,
                    AgentDriverState.generation,
                )
                .outerjoin(
                    AgentDriverState,
                    AgentDriverState.session_id == SessionRow.id,
                )
                .where(
                    SessionRow.user_id == user_id,
                    readable_session(user_id, SessionRow.workspace_id),
                )
            )).all())

        for session_id, status, generation in rows:
            data = {
                "userId": user_id,
                "sessionId": session_id,
                "status": str(status),
                # Hydration, not a new transition. Clients already refresh
                # their read views once on reconnect; repeating those HTTP
                # reads for every stored chat floods the reply's event loop.
                "recovery": True,
            }
            if generation is not None:
                data["generation"] = int(generation)
            await queue.put({
                "type": "session.status",
                "data": data,
            })
    except Exception as exc:
        log.warning(
            f"Could not enqueue WS recovery snapshot for user={user_id}: "
            f"{type(exc).__name__}"
        )


# ---------------------------------------------------------------------------
# WebSocket Connection Manager
# ---------------------------------------------------------------------------

class WSConnectionManager:
    """Manages per-user WebSocket connections with send queues."""

    def __init__(self):
        # user_id -> {websocket: asyncio.Queue}
        self._connections: dict[str, dict[WebSocket, asyncio.Queue]] = {}
        self._cleanup_timers: dict[str, asyncio.Task] = {}  # user_id -> cleanup task

    def register(self, user_id: str, ws: WebSocket) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        if user_id not in self._connections:
            self._connections[user_id] = {}
        self._connections[user_id][ws] = queue
        log.info(f"WS registered: user={user_id} (total connections: {self._total()})")
        return queue

    def unregister(self, user_id: str, ws: WebSocket):
        conns = self._connections.get(user_id, {})
        conns.pop(ws, None)
        if not conns:
            self._connections.pop(user_id, None)
        log.info(f"WS unregistered: user={user_id} (total connections: {self._total()})")

    def has_connections(self, user_id: str) -> bool:
        """Return True if the user still has at least one WebSocket connection."""
        return bool(self._connections.get(user_id))

    def schedule_cleanup(self, user_id: str):
        """Schedule container cleanup 30 min after last WS disconnect."""
        self.cancel_cleanup(user_id)

        async def _cleanup():
            try:
                while True:
                    await asyncio.sleep(30 * 60)  # 30 minutes

                    outcome = await self._cleanup_user_if_inactive(user_id)
                    if outcome != "active":
                        return
                    # A closed page is not a stopped Agent. Keep the sandbox
                    # alive and reconsider after another window.
                    log.info(
                        f"User {user_id} has active background work; "
                        "deferring container cleanup"
                    )
            finally:
                current = asyncio.current_task()
                if self._cleanup_timers.get(user_id) is current:
                    self._cleanup_timers.pop(user_id, None)

        self._cleanup_timers[user_id] = asyncio.create_task(_cleanup())

    async def _cleanup_user_if_inactive(self, user_id: str) -> str:
        """Clean one user's containers, or explain why cleanup was deferred."""
        # Re-check: user may have reconnected while the timer was waking.
        if self.has_connections(user_id):
            log.info(f"User {user_id} reconnected during cleanup wait, skipping cleanup")
            return "connected"
        if await _has_active_agent_sessions(user_id):
            return "active"
        log.info(f"User {user_id} inactive for 30min, cleaning up containers")
        from sandbox import provider
        containers = provider.get_containers_for_user(user_id)
        for info in containers:
            # Double-check before each deletion in case user reconnects mid-cleanup
            if self.has_connections(user_id):
                log.info(f"User {user_id} reconnected during cleanup, aborting")
                return "connected"
            if await _has_active_agent_sessions(user_id):
                log.info(f"Agent work started for user {user_id} during cleanup, aborting")
                return "active"
            try:
                await provider.delete_container(info.id, user_id=user_id)
                log.info(f"Cleaned up container {info.name} ({info.id}) for inactive user {user_id}")
            except Exception as exc:
                log.warning(
                    f"Failed to cleanup container {info.id} for user {user_id}: "
                    f"{type(exc).__name__}"
                )

        # Also clean up sandbox manager state
        from sandbox import sandbox_manager
        for k in list(sandbox_manager._project_map.keys()):
            sb = sandbox_manager._project_map.get(k)
            if sb and sb.user_id == user_id:
                sandbox_manager._project_map.pop(k, None)
                sandbox_manager._clients.pop(k, None)
        return "cleaned"

    def cancel_cleanup(self, user_id: str):
        """Cancel a pending cleanup timer for a user."""
        task = self._cleanup_timers.pop(user_id, None)
        if task and not task.done():
            task.cancel()

    async def send_to_user(self, user_id: str, event: dict):
        conns = self._connections.get(user_id, {})
        for ws, queue in conns.items():
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                event_type = str(event.get("type", ""))
                if event_type not in CRITICAL_EVENT_TYPES:
                    log.warning(f"WS queue full for user={user_id}, dropping non-critical event {event_type}")
                    continue
                # Preserve critical events by evicting the first non-critical item.
                buffered: list[dict] = []
                evicted = False
                try:
                    while True:
                        old = queue.get_nowait()
                        old_type = str(old.get("type", ""))
                        if not evicted and old_type not in CRITICAL_EVENT_TYPES:
                            evicted = True
                            continue
                        buffered.append(old)
                except QueueEmpty:
                    pass

                # Rebuild queue and enqueue critical event.
                for item in buffered:
                    try:
                        queue.put_nowait(item)
                    except asyncio.QueueFull:
                        break
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    # Queue contains only critical events; drop oldest to keep latest status.
                    try:
                        _ = queue.get_nowait()
                        queue.put_nowait(event)
                        log.warning(f"WS queue full of critical events for user={user_id}, replaced oldest with {event_type}")
                    except Exception:
                        log.error(f"WS critical event dropped for user={user_id}: {event_type}")

    async def broadcast(self, event: dict):
        for user_id, conns in self._connections.items():
            for ws, queue in conns.items():
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass

    def _total(self) -> int:
        return sum(len(conns) for conns in self._connections.values())


ws_manager = WSConnectionManager()


# ---------------------------------------------------------------------------
# Bus → WebSocket bridge
# ---------------------------------------------------------------------------

async def _connected_members(workspace_id: str | None) -> list[str]:
    """The active members of a workspace who hold a socket in this process."""
    if not workspace_id or not ws_manager._connections:
        return []
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.workspace import WorkspaceMember

    async with get_db_session() as db:
        members = await db.scalars(select(WorkspaceMember.user_id).where(
            WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.status == "active"))
        return [user_id for user_id in members if ws_manager.has_connections(user_id)]


async def _on_bus_event(event: dict):
    """Forward bus events to the appropriate user's WebSocket connections.

    An event goes to the user named in ``data.userId``. ``session.deleted``
    instead goes to every connected active member of its ``workspaceId``:
    peers who could open the chat drop it from their sidebar too. Each send
    loop still decides per reader (``session.public_events.public_event``).
    """
    # Trace ownership is the executed user's identity, not a viewing grant.
    # Only the separate super-admin subscription endpoint consumes these.
    if event.get("type", "").startswith("trajectory."):
        return
    data = event.get("data", {})
    user_id = data.get("userId")
    if event.get("type") == "session.deleted":
        for member in await _connected_members(data.get("workspaceId")):
            await ws_manager.send_to_user(member, event)
    elif user_id:
        await ws_manager.send_to_user(user_id, event)
    else:
        event_type = event.get("type", "")
        if event_type in BROADCAST_WHITELIST:
            await ws_manager.broadcast(event)
        elif event_type not in ("server.heartbeat",):
            log.warning(f"Dropping event without userId: {event_type}")


# Subscribe to all bus events
bus.subscribe_all(_on_bus_event)


# ---------------------------------------------------------------------------
# Client → Server message handling
# ---------------------------------------------------------------------------

async def _handle_client_message(user_id: str, user_role: str, msg: dict):
    """Process a message received from the client via WebSocket."""
    msg_type = msg.get("type")

    if msg_type == "question.reply":
        from question import question as q_mod
        await q_mod.reply(msg.get("id", ""), msg.get("answers", []), user_id=user_id)

    elif msg_type == "question.reject":
        from question import question as q_mod
        await q_mod.reject(msg.get("id", ""), user_id=user_id)

    elif msg_type == "build.start":
        if user_role != "admin":
            return
        asyncio.create_task(_stream_build_to_user(user_id))

    else:
        log.warning(f"Unknown WS message type: {msg_type}")


async def _stream_build_to_user(user_id: str):
    """Keep the legacy message contract while failing closed on WUYING."""
    await ws_manager.send_to_user(user_id, {
        "type": "build.error",
        "data": {
            "userId": user_id,
            "message": (
                "WUYING system components are provisioned by the controlled "
                "deployment workflow; runtime image builds are not supported"
            ),
        },
    })


async def _ensure_user_container(user_id: str, access: SocketAccess) -> None:
    """Ensure each connected user has exactly one sandbox container."""
    try:
        from sandbox import provider
        from sandbox.ownership import owner_for

        owner = access.workspace_id or await owner_for(user_id)
        await access.check()
        await provider.ensure_user_container(user_id=owner, project_id="default")
    except Exception as e:
        log.warning(f"Failed to ensure container for user={user_id}: {e}")


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------

@router.websocket("/ws/agent")
async def agent_websocket(websocket: WebSocket, ticket: str = Query(default=""), surface: str = Query(default="workspace")):
    """Main WebSocket endpoint for real-time communication.

    Authentication: ticket query parameter (one-time use, 30s TTL).
    In single-user mode (no JWT_SECRET), accepts without ticket.
    """
    # Authenticate
    user_id = "default"
    user_data = {"user_id": user_id, "client": "web"}

    authenticated = is_auth_enabled()
    if authenticated:
        if not ticket:
            await websocket.close(code=4001, reason="Ticket required")
            return
        user_data = await consume_ticket(ticket)
        if not user_data:
            await websocket.close(code=4001, reason="Invalid or expired ticket")
            return
        user_id = user_data["user_id"]

    access = SocketAccess.from_ticket(user_data, authenticated=authenticated)
    try:
        await access.check()
    except HTTPException:
        await websocket.close(code=4003, reason="Socket access denied")
        return

    await websocket.accept()

    # Cancel any pending cleanup timer on reconnect
    ws_manager.cancel_cleanup(user_id)

    send_queue = ws_manager.register(user_id, websocket)

    # Send connection confirmation
    await send_queue.put({"type": "server.connected", "data": {}})
    if surface != "assistant":
        asyncio.create_task(_ensure_user_container(user_id, access))

    pumps = [asyncio.create_task(_receive_loop(websocket, access)),
             asyncio.create_task(_send_loop(websocket, send_queue, access=access)),
             asyncio.create_task(_heartbeat_loop(send_queue)),
             asyncio.create_task(access.watch())]
    # Start the consumer before filling its bounded queue. Otherwise an
    # account with >=1000 chats deadlocks before even receiving a heartbeat.
    # Recovery finishing is not a reason to close the live connection.
    recovery = asyncio.create_task(_enqueue_recovery_snapshot(user_id, send_queue))
    try:
        done, _ = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    except WebSocketDisconnect:
        pass
    except asyncio.CancelledError:
        pass
    except Exception as e:
        log.error(f"WS error for user={user_id}: {e}")
    finally:
        for task in [*pumps, recovery]:
            task.cancel()
        ws_manager.unregister(user_id, websocket)
        # If user has no more connections, schedule cleanup
        if not ws_manager.has_connections(user_id):
            ws_manager.schedule_cleanup(user_id)
        # TestClient/ASGI can cancel the connection while a pump finishes.
        # Release registry state synchronously and drain our tasks even then.
        import anyio
        with anyio.CancelScope(shield=True):
            await asyncio.gather(*pumps, recovery, return_exceptions=True)
            try:
                await websocket.close(code=4001, reason="Session closed")
            except (Exception, asyncio.CancelledError):
                pass


async def _receive_loop(ws: WebSocket, access: SocketAccess):
    """Receive and process client messages."""
    try:
        while True:
            raw = await ws.receive_text()
            user_role = await access.recent()
            try:
                msg = json.loads(raw)
                await _handle_client_message(access.user_id, user_role, msg)
            except json.JSONDecodeError:
                log.warning(f"Invalid JSON from WS user={access.user_id}")
    except WebSocketDisconnect:
        raise
    except Exception as e:
        log.error(f"WS receive error: {e}")
        raise


async def _send_loop(ws: WebSocket, send_queue: asyncio.Queue, *, access: SocketAccess):
    """Serial send loop — takes events from queue and sends them one at a time.

    Each event is authorized at egress, after any queueing delay: the socket's
    membership and the readability of the session it names. A grant covers
    ``RECHECK_SECONDS`` of later events, like ``SocketAccess.recent``; a session
    the reader cannot open is read again for its next event. ``session.deleted``
    is sent under a grant or a fresh check alike, and ends its session's grant.
    """
    from session.public_events import public_event

    readable: dict[str, float] = {}  # session id -> end of its last grant
    while True:
        event = await send_queue.get()
        data = event.get("data") or {}
        session_id = data.get("sessionId") or data.get("session_id")
        if session_id and readable.get(session_id, float("-inf")) <= monotonic():
            started = monotonic()
            # public_event filters and never rewrites, so a reused grant
            # sends the event exactly as a fresh read would.
            if await public_event(access.user_id, event) is None:
                readable.pop(session_id, None)
                continue
            if len(readable) >= _READABLE_GRANTS:
                readable = {key: until for key, until in readable.items() if until > started}
            readable[session_id] = started + socket_access.RECHECK_SECONDS
        if event.get("type") == "session.deleted":
            # The deleted session is unreadable: a later frame for it is read
            # afresh and dropped rather than sent under the old grant.
            readable.pop(session_id, None)
        await access.recent()
        await ws.send_json(event)


async def _heartbeat_loop(send_queue: asyncio.Queue):
    """Send heartbeat every 25 seconds (below typical 30s proxy timeout)."""
    try:
        while True:
            await asyncio.sleep(25)
            await send_queue.put({"type": "server.heartbeat", "data": {}})
    except Exception:
        raise
