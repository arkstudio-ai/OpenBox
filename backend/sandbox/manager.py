"""Shared workspace runtimes: one sandbox per workspace, reused by its Sessions."""
import asyncio
import shlex
from dataclasses import dataclass, field

from core.log import create_logger
from agent.timing import measured_span
from models.container import ContainerStatus
from sandbox.client import SandboxClient, user_scope_for
from sandbox.provider import build_sandbox_name

def _desktop_id_of(container_id: str | None) -> str:
    """The WUYING provider names containers by their ECD desktop id."""
    return container_id if container_id and container_id.startswith("ecd-") else ""


log = create_logger("sandbox.manager")


async def _close(clients: dict[str, SandboxClient]) -> None:
    await asyncio.gather(*(client.aclose() for client in clients.values()))


#: Prefix of the synthetic session id management calls acquire under.
_MANAGEMENT_SESSION = "__management__:"


def _map_key(user_id: str, project_id: str = "default") -> str:
    """Build a stable in-memory mapping key for a user's sandbox."""
    return user_id


@dataclass
class SandboxInfo:
    """Information about a user-level sandbox container shared across sessions."""
    container_id: str
    user_id: str
    host: str
    port: int
    api_key: str
    project_id: str
    session_ids: set[str] = field(default_factory=set)
    base_url: str | None = None   # set by URL-addressed providers (wuying)

    @property
    def alive_url(self) -> str:
        return f"{(self.base_url or f'http://{self.host}:{self.port}').rstrip('/')}/alive"


class SandboxManager:
    """Reuse one shared workspace sandbox for every Session in the workspace.

    Project directories organize files, but do not provide privacy. The
    assistant's own conversation is refused a sandbox (sandbox.privacy).
    """

    def __init__(self):
        self._project_map: dict[str, SandboxInfo] = {}    # user_id -> sandbox
        self._session_project: dict[str, str] = {}        # session_id -> user_id
        # Workspace -> member user scope -> client. Members share the sandbox,
        # but each request carries its own member's scope (USER_SCOPE_HEADER),
        # which the resource fence and the skill catalogue check.
        self._clients: dict[str, dict[str, SandboxClient]] = {}
        self._lock = asyncio.Lock()
        # Provider cold starts run outside the short global map lock. Serialize
        # them per user so two sessions cannot both observe "no sandbox" and
        # create duplicate containers; different tenants still start in parallel.
        self._acquire_locks: dict[str, asyncio.Lock] = {}

    @measured_span("runtime_health")
    async def _verify_sandbox_alive(self, sandbox: SandboxInfo, key: str) -> bool:
        """Return True when the tracked sandbox still responds to /alive."""
        import httpx

        try:
            client = next(iter(self._clients.get(key, {}).values()), None)
            if client is not None:
                return await client.alive()
            # trust_env=False — the sandbox endpoint is direct infrastructure and
            # must not be routed through a developer's HTTP(S)_PROXY.
            async with httpx.AsyncClient(timeout=5.0, trust_env=False) as http:
                resp = await http.get(sandbox.alive_url)
            if resp.status_code == 200:
                return True
        except Exception:
            pass

        log.warning(f"Sandbox {sandbox.container_id} not responsive for key {key}")
        return False

    async def _cleanup_stale_sandbox(
        self,
        sandbox: SandboxInfo,
        key: str,
        session_id: str | None = None,
    ) -> None:
        """Clear stale sandbox state from both manager and provider caches."""
        from sandbox import provider

        # A failed liveness probe is not proof that a pre-provisioned remote
        # desktop was deleted. In particular, a Wuying tunnel outage must keep
        # the existing SandboxClient: it owns the last-known-good catalogue
        # projection needed to replay historical canonical tool calls. Replacing
        # that client turns a warm outage into a cold empty catalogue and makes
        # the provider transcript unreplayable before the executor can report
        # the real connectivity error.
        if not getattr(provider, "owns_containers", True):
            log.warning(
                "Retaining unresponsive externally managed sandbox %s for key %s",
                sandbox.container_id,
                key,
            )
            return

        async with self._lock:
            # The health probe ran without the map lock. Another coroutine may
            # already have replaced this entry; never let an old failed probe
            # evict the replacement.
            if self._project_map.get(key) is not sandbox:
                return
            self._project_map.pop(key, None)
            clients = self._clients.pop(key, {})
            stale_sessions = [
                sid for sid, mapped_key in self._session_project.items() if mapped_key == key
            ]
            for sid in stale_sessions:
                self._session_project.pop(sid, None)
            if session_id:
                self._session_project.pop(session_id, None)

        await _close(clients)
        provider._containers.pop(sandbox.container_id, None)
        provider._api_keys.pop(sandbox.container_id, None)
        if hasattr(provider, "_container_owners"):
            provider._container_owners.pop(sandbox.container_id, None)
        if hasattr(provider, "_container_projects"):
            provider._container_projects.pop(sandbox.container_id, None)

    async def check_health(
        self,
        project_id: str = "default",
        user_id: str = "default",
        workspace_id: str | None = None,
    ) -> dict:
        """Check whether the selected workspace's sandbox is healthy."""
        if workspace_id is None:
            from sandbox.ownership import owner_for

            workspace_id = await owner_for(user_id)
        key = _map_key(workspace_id)
        async with self._lock:
            acquire_lock = self._acquire_locks.setdefault(key, asyncio.Lock())
        async with acquire_lock:
            async with self._lock:
                sandbox = self._project_map.get(key)
            if sandbox:
                if await self._verify_sandbox_alive(sandbox, key):
                    return {
                        "available": True,
                        "container_id": sandbox.container_id,
                        "container_name": build_sandbox_name(workspace_id),
                        "status": "running",
                    }
                await self._cleanup_stale_sandbox(sandbox, key)

        from sandbox import provider
        containers = provider.get_containers_for_user(workspace_id)
        return {
            "available": False,
            "containers": [
                {
                    "id": c.id,
                    "name": c.name,
                    "status": c.status.value,
                    "host": c.host,
                    "port": c.port,
                }
                for c in containers
            ],
        }

    async def acquire(
        self,
        session_id: str,
        project_id: str = "default",
        *,
        user_id: str,
        prepare: bool = True,
    ) -> SandboxInfo:
        from sandbox.ownership import owner_for_session

        owner = await owner_for_session(session_id, user_id)
        key = _map_key(owner)
        async with self._lock:
            acquire_lock = self._acquire_locks.setdefault(key, asyncio.Lock())
        async with acquire_lock:
            return await self._acquire_for_user(
                session_id,
                project_id,
                user_id=user_id,
                owner=owner,
                prepare=prepare,
            )

    @measured_span("runtime_acquire_locked")
    async def _acquire_for_user(
        self,
        session_id: str,
        project_id: str = "default",
        *,
        user_id: str,
        owner: str | None = None,
        prepare: bool = True,
    ) -> SandboxInfo:
        """Acquire a sandbox for a session. Reuses the user's existing container if available."""
        from sandbox.privacy import require_shared_runtime
        # A synthetic management id names no Session row, so only a bound
        # Driver's own Session is left to check.
        await require_shared_runtime(None if session_id.startswith(_MANAGEMENT_SESSION) else session_id)
        if owner is None:
            from sandbox.ownership import owner_for_session

            owner = await owner_for_session(session_id, user_id)
        key = _map_key(owner)
        scope = user_scope_for(user_id)

        from sandbox import provider
        # Externally managed runtimes have no local start/recreate lifecycle.
        # Conversation preparation needs their scoped catalogue, not a health
        # round trip or a filesystem mutation. Owned containers are still
        # checked, and replaced when dead. Either way the session directory is
        # made only when the caller prepares: a run opens its space without it
        # and makes it once before its first tool (SandboxExecutionSpace.prepare).
        verify = prepare or getattr(provider, "owns_containers", True) is not False

        # Per-desktop routing is database-authoritative on every acquisition.
        # This makes a revoke or credential rotation invalidate a cached route
        # immediately instead of waiting for an unauthenticated /alive probe.
        authoritative = None
        per_owner_route = getattr(provider, "routes_per_user", False) is True
        if per_owner_route:
            authoritative = await provider.resolve_user_container(owner, project_id)

        async with self._lock:
            existing_key = self._session_project.get(session_id)
            if existing_key is not None and existing_key != key:
                raise RuntimeError(f"Sandbox session ownership mismatch for {session_id}")
            sandbox = self._project_map.get(key)
            client = self._clients.get(key, {}).get(scope)

        def connect(container_id: str, host: str, port: int, api_key: str, base_url: str | None) -> SandboxClient:
            return SandboxClient(
                host=host,
                port=port,
                api_key=api_key,
                base_url=base_url,
                user_scope=scope,
                workspace_id=owner if per_owner_route else None,
                desktop_id=_desktop_id_of(container_id),
                reuse_connections=True,
            )

        if authoritative is not None and sandbox is not None:
            route_changed = (
                sandbox.container_id != authoritative.id
                or sandbox.host != authoritative.host
                or sandbox.port != authoritative.port
                or sandbox.api_key != (authoritative.api_key or "")
            )
            if route_changed:
                stale_clients = {}
                async with self._lock:
                    if self._project_map.get(key) is sandbox:
                        self._project_map.pop(key, None)
                        stale_clients = self._clients.pop(key, {})
                await _close(stale_clients)
                sandbox = None
                client = None

        # Provider probes and filesystem setup are network operations. The
        # per-user acquire lock already serializes this tenant; holding the
        # global map lock here would make one slow desktop block every user.
        if sandbox:
            if not verify or await self._verify_sandbox_alive(sandbox, key):
                created = None
                if client is None:
                    client = created = connect(sandbox.container_id, sandbox.host, sandbox.port,
                                               sandbox.api_key, sandbox.base_url)
                async with self._lock:
                    if self._project_map.get(key) is not sandbox:
                        sandbox = None
                    else:
                        # get_client_any does not hold the acquire lock: keep a
                        # client another caller cached for this scope meanwhile.
                        client = self._clients.setdefault(key, {}).setdefault(scope, client)
                        sandbox.session_ids.add(session_id)
                        self._session_project[session_id] = key
                if created is not None and (sandbox is None or created is not client):
                    await created.aclose()
                if sandbox is not None:
                    log.info(
                        f"Reusing sandbox {sandbox.container_id} for session {session_id} "
                        f"(user {user_id})"
                    )
                    if prepare:
                        await self.ensure_session_dir(client, session_id)
                    return sandbox
            else:
                await self._cleanup_stale_sandbox(sandbox, key, session_id)
                # Externally managed desktops are retained on a transient
                # health failure. Reattach this session to its member's client
                # and let catalogue reads use its stale projection. Do not run
                # the directory bootstrap here: the failed probe already proved
                # it would only add latency and another transport error.
                async with self._lock:
                    retained = self._project_map.get(key) is sandbox
                    if retained:
                        clients = self._clients.setdefault(key, {})
                        if scope not in clients:
                            clients[scope] = connect(sandbox.container_id, sandbox.host, sandbox.port,
                                                     sandbox.api_key, sandbox.base_url)
                        sandbox.session_ids.add(session_id)
                        self._session_project[session_id] = key
                if retained:
                    return sandbox

        try:
            info = (
                authoritative
                if per_owner_route
                else provider.get_user_container(owner)
            )
            if info:
                if info.status != ContainerStatus.RUNNING:
                    await provider.start_container(info.id, user_id=owner)
                    info = await provider.get_container(info.id, user_id=owner)
            else:
                info = await provider.create_container(
                    name=build_sandbox_name(user_id),
                    image=None,
                    project_id=None,
                    user_id=owner,
                )

            sandbox = SandboxInfo(
                container_id=info.id,
                # Despite the legacy field name this is the infrastructure
                # owner, now a workspace id.  Actor identity remains on the
                # SandboxClient as its filesystem/user scope.
                user_id=owner,
                host=info.host,
                port=info.port,
                api_key=info.api_key or "",
                project_id=project_id,
                session_ids={session_id},
                base_url=getattr(provider, "client_base_url", None),
            )

            client = connect(info.id, info.host, info.port, info.api_key or "",
                             getattr(provider, "client_base_url", None))

            async with self._lock:
                self._project_map[key] = sandbox
                self._session_project[session_id] = key
                # Other members' clients addressed the sandbox this one replaces.
                self._clients[key] = {scope: client}

            if prepare:
                await self.ensure_session_dir(client, session_id)

            log.info(f"Created sandbox {info.id} for user {user_id}, session {session_id}")
            return sandbox

        except Exception as exc:
            log.error(
                f"Failed to acquire sandbox for session {session_id}: "
                f"{type(exc).__name__}"
            )
            raise

    @measured_span("runtime_directory")
    async def ensure_session_dir(self, client: SandboxClient, session_id: str) -> None:
        """Create the directory this session will run in.

        That is the project's directory, not one per session: sessions in a
        project share a working tree the way two terminals open on the same
        checkout do, so the agent can pick up where the last conversation left
        off instead of starting in an empty folder every time.
        """
        from sandbox.privacy import require_shared_runtime
        await require_shared_runtime(session_id)
        from project.workspace import (
            INTERNAL_ROOT, project_directory, slug_for, WORKSPACE_ROOT,
        )
        slug = "default"
        try:
            from session.session import project_id_for
            slug = await slug_for(await project_id_for(session_id))
        except Exception as exc:
            log.debug(
                f"Could not resolve project for session {session_id}: "
                f"{type(exc).__name__}"
            )

        workdir = project_directory(slug)
        command = f"mkdir -p -- {shlex.quote(workdir)} {shlex.quote(INTERNAL_ROOT)}"
        from agent.driver import current_lease
        from agent.effect_ledger import EffectLedgerError
        from assistant.policy import AssistantError
        from sandbox.runtime_operation import run_runtime_operation

        async def initialize():
            result = await client.execute(command=command, timeout=10, workdir=WORKSPACE_ROOT)
            if result.exit_code != 0:
                raise RuntimeError("Project directory initialization failed")
            return {"directory": workdir}

        try:
            lease = current_lease()
            if lease is None:
                await initialize()
            else:
                await run_runtime_operation(client, session_id=session_id, user_id=lease.user_id,
                    stage="project_directory", payload={"command": command, "workdir": WORKSPACE_ROOT},
                    operation=initialize)
        except (AssistantError, EffectLedgerError):
            raise
        except Exception as exc:
            log.warning(
                f"Failed to create project dir {workdir}: {type(exc).__name__}"
            )

    async def get_session_workdir(self, session_id: str) -> str:
        """The directory a session's tools run in — its project's directory."""
        from project.workspace import project_directory, slug_for
        try:
            from session.session import project_id_for
            return project_directory(await slug_for(await project_id_for(session_id)))
        except Exception as exc:
            log.debug(
                f"Could not resolve workdir for {session_id}: "
                f"{type(exc).__name__}"
            )
        return project_directory("default")

    async def release(self, session_id: str, *, user_id: str) -> None:
        """Detach one session without deciding the sandbox's global lifetime.

        ``session_ids`` is process-local. In a multi-replica deployment it
        cannot prove that no other process still uses the execution
        environment. Destruction belongs to the database-guarded idle reaper
        or an explicit owner action, never this local reference release.
        """
        async with self._lock:
            key = self._session_project.get(session_id)
            if not key:
                log.warning(f"No sandbox found for session {session_id}")
                return
            acquire_lock = self._acquire_locks.setdefault(key, asyncio.Lock())

        # Serialize provider deletion with this user's health check/cold start.
        # Otherwise an acquire can rediscover a container while release is
        # deleting it and cache an endpoint that is already going away.
        async with acquire_lock:
            async with self._lock:
                if self._session_project.get(session_id) != key:
                    return
                self._session_project.pop(session_id, None)
                sandbox = self._project_map.get(key)
                if not sandbox:
                    return

                sandbox.session_ids.discard(session_id)

                if sandbox.session_ids:
                    log.info(
                        f"Session {session_id} released, {len(sandbox.session_ids)} "
                        "local sessions still using sandbox"
                    )
                    return

                self._project_map.pop(key, None)
                clients = self._clients.pop(key, {})
                log.info(
                    f"Session {session_id} released; retained sandbox "
                    f"{sandbox.container_id} for durable/background work"
                )
            await _close(clients)

    async def get_client(self, session_id: str, *, user_id: str, prepare: bool = True) -> SandboxClient:
        """Get the SandboxClient for a session. Acquires sandbox if needed."""
        from agent.driver import current_lease
        lease = current_lease()
        if lease is not None:
            from assistant.scheduling import require_runnable
            await require_runnable(lease.session_id, lease.user_id, abort=lease.abort)
        from sandbox.ownership import owner_for_session

        expected_key = _map_key(await owner_for_session(session_id, user_id))
        # Acquire is also the health-checked, per-user serialized fast path.
        # Using it unconditionally keeps map reads and provider lifecycle in one
        # ownership protocol instead of racing a separate probe here.
        await self.acquire(session_id, user_id=user_id, prepare=prepare)
        async with self._lock:
            key = self._session_project.get(session_id)
            if key is not None and key != expected_key:
                raise RuntimeError(f"Sandbox session ownership mismatch for {session_id}")
            client = self._clients.get(key, {}).get(user_scope_for(user_id)) if key else None
        if client is not None:
            return client

        raise RuntimeError(f"No sandbox client for session {session_id}")

    async def get_only_client(self) -> SandboxClient | None:
        """The one sandbox, when this deployment has exactly one.

        For maintenance that cannot choose a sandbox based on a user identity.
        """
        async with self._lock:
            if len(self._clients) != 1:
                return None
            return next(iter(next(iter(self._clients.values())).values()), None)

    async def get_workspace_clients(self) -> list[tuple[str, SandboxClient]]:
        """Snapshot connected desktops for maintenance without acquiring any."""
        runtimes = []
        async with self._lock:
            for key, clients in self._clients.items():
                # Maintenance acts on the workspace's tree, so any member's client will do.
                client = next(iter(clients.values()), None)
                info = self._project_map.get(key)
                if (key and client is not None and info is not None and info.user_id == key
                        and client.workspace_id in (None, key)):
                    runtimes.append((key, client))
        return runtimes

    def cached_client(self, workspace_id: str, *, user_id: str) -> SandboxClient | None:
        """The member's connected client on the workspace's sandbox, without acquiring one."""
        key = _map_key(workspace_id)
        sandbox = self._project_map.get(key)
        if sandbox is None or sandbox.user_id != workspace_id:
            return None
        return self._clients.get(key, {}).get(user_scope_for(user_id))

    async def get_client_any(
        self,
        *,
        user_id: str,
        workspace_id: str | None = None,
    ) -> SandboxClient | None:
        """Get any available SandboxClient (not session-specific).

        Used by management endpoints (skills, MCP) that operate at the container level.
        Returns the first available client. If none exists, auto-acquires a default sandbox.
        """
        try:
            # A global synthetic session id lets user B evict user A's manager
            # mapping on the shared WUYING desktop. Namespace it without
            # exposing the raw owner in filesystem/log identifiers.
            import hashlib

            if workspace_id is None:
                from sandbox.ownership import owner_for

                workspace_id = await owner_for(user_id)
            management_session = _MANAGEMENT_SESSION + hashlib.sha256(
                f"{workspace_id}:{user_id}".encode("utf-8")
            ).hexdigest()[:16]
            # Skills, MCP and project maintenance address absolute paths and
            # never run in a session directory, so a warm call makes no mkdir
            # and, on an externally managed desktop, no /alive probe.
            await self._acquire_for_user(
                management_session,
                "default",
                user_id=user_id,
                owner=workspace_id,
                prepare=False,
            )
            async with self._lock:
                key = self._session_project.get(management_session)
                if key:
                    return self._clients.get(key, {}).get(user_scope_for(user_id))
        except Exception as exc:
            log.warning(
                f"Failed to auto-acquire sandbox: {type(exc).__name__}"
            )
        return None

    def get_info(self, session_id: str) -> SandboxInfo | None:
        """Get sandbox info for a session (non-async, may return None)."""
        key = self._session_project.get(session_id)
        if key:
            return self._project_map.get(key)
        return None

    async def release_all(self, destroy: bool = True) -> None:
        """Release all sandboxes (used during shutdown)."""
        if destroy:
            keys = list(self._project_map.keys())
            for key in keys:
                sandbox = self._project_map.get(key)
                if sandbox:
                    from sandbox import provider
                    try:
                        await provider.delete_container(sandbox.container_id, user_id=sandbox.user_id)
                    except Exception as exc:
                        log.warning(
                            f"Error releasing sandbox for {key}: "
                            f"{type(exc).__name__}"
                        )
        clients = [client for scoped in self._clients.values() for client in scoped.values()]
        self._project_map.clear()
        self._session_project.clear()
        self._clients.clear()
        self._acquire_locks.clear()
        await asyncio.gather(*(client.aclose() for client in clients))


sandbox_manager = SandboxManager()
