"""Tool registry: manages all available tools."""
from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from tool.platform_loader.lifecycle import PluginGeneration
from tool.framework.tool import ToolInfo
from core.log import create_logger

log = create_logger("tool.registry")

# Global tool registry
_tools: dict[str, ToolInfo] = {}
_loading_platform_plugin: ContextVar[int] = ContextVar(
    "openbox_loading_platform_plugin",
    default=0,
)
_loaded_platform_plugins: dict[str, PluginGeneration] = {}
_registry_pointer_lock = threading.RLock()


class _AsyncThreadLock:
    """Loop-independent async lock used by sync compatibility bridges too."""

    def __init__(self) -> None:
        self._lock = threading.Lock()

    @property
    def locked(self) -> bool:
        return self._lock.locked()

    async def __aenter__(self) -> None:
        acquire = asyncio.create_task(asyncio.to_thread(self._lock.acquire))
        try:
            await asyncio.shield(acquire)
        except asyncio.CancelledError:
            # ``to_thread`` cannot cancel a blocking Lock.acquire.  Join it and
            # release the ownership it eventually obtained, otherwise one
            # cancelled reconcile would wedge every future reload.
            await acquire
            self._lock.release()
            raise

    async def __aexit__(self, *_exc: Any) -> None:
        self._lock.release()


_platform_reconcile_lock = _AsyncThreadLock()


def register(tool: ToolInfo) -> None:
    """Register a tool."""
    if _loading_platform_plugin.get():
        raise RuntimeError("platform plugins must export ToolInfo instead of registering during import")
    global _tools
    with _registry_pointer_lock:
        existing = _tools.get(tool.id)
        if existing is not None and existing is not tool:
            raise ValueError(f"Tool id is already registered: {tool.id}")
        # Copy-on-write makes the live dictionary itself a CAS token for
        # plugin reconciliation; readers still need no lock.
        _tools = {**_tools, tool.id: tool}
    log.debug(f"Registered tool: {tool.id}")


@contextmanager
def platform_plugin_import_guard() -> Iterator[None]:
    """Reject live registry side effects during plugin import/setup.

    Context-local state survives awaits and is inherited by plugin-created
    tasks without blocking unrelated trusted registrations in other tasks.
    """
    token = _loading_platform_plugin.set(_loading_platform_plugin.get() + 1)
    try:
        yield
    finally:
        _loading_platform_plugin.reset(token)


def get_tool(tool_id: str) -> ToolInfo | None:
    """Get a tool by ID."""
    return _tools.get(tool_id)


def list_tools() -> list[ToolInfo]:
    """List all registered tools."""
    return list(_tools.values())


def get_tools_for_agent(tool_ids: list[str]) -> dict[str, ToolInfo]:
    """Get tools filtered by a list of tool IDs."""
    tools = _tools  # The copy-on-write pointer freezes one generation for the whole lookup.
    return {tid: tools[tid] for tid in tool_ids if tid in tools}


def register_builtin_tools(*, load_custom: bool = True) -> None:
    """Register all built-in tools: the registered catalogs' (tool/catalogs/builtin.py), then the packs'."""
    from agent.extensions import catalog_tools, pack_tools, require_installed
    # With no registry the catalogue is empty and this would register no tool at all.
    require_installed("Registering the built-in tools")
    for tool in catalog_tools():
        register(tool)
    # Tools of registered plugins' tool packs (agent/extensions.py), after the built-ins.
    for tool in pack_tools():
        register(tool)

    log.info(f"Registered {len(_tools)} built-in tools")

    # Load custom tools from .openbox/tools/*.py (fallback .openagent/tools/)
    if load_custom:
        register_custom_tools()


def platform_snapshot() -> tuple[dict[str, ToolInfo], dict[str, PluginGeneration]]:
    """Return the current registries together. Their identities are the CAS tokens."""
    with _registry_pointer_lock:
        return _tools, _loaded_platform_plugins


def publish_platform_snapshot(expected_tools, expected_loaded, next_tools, next_loaded, retiring) -> bool:
    """Fence stale tool handles and publish both new registry pointers under one lock."""
    global _tools, _loaded_platform_plugins
    with _registry_pointer_lock:
        if _tools is not expected_tools or _loaded_platform_plugins is not expected_loaded:
            return False
        for generation in retiring:
            generation.retire()
        unchanged = {id(item) for item in expected_loaded.values()}
        for generation in next_loaded.values():
            if id(generation) not in unchanged:
                generation.activate()
        _tools = next_tools
        _loaded_platform_plugins = next_loaded
        return True


async def reconcile_platform_plugins(workspace_root: Path | None = None) -> bool:
    from tool.platform_loader.reconcile import reconcile_platform_plugins as reconcile
    return await reconcile(workspace_root)


async def shutdown_platform_plugins() -> None:
    from tool.platform_loader.reconcile import shutdown_platform_plugins as shutdown
    await shutdown()


def _run_reconcile_compatibly() -> bool:
    """Bridge the historical synchronous startup/test API.

    Production lifespan uses the native async API.  If a legacy caller invokes
    this function from an already-running event loop, a short-lived helper
    thread owns reconciliation so the caller still observes completion before
    return.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(reconcile_platform_plugins())

    watcher = globals().get("platform_plugin_watcher")
    if _platform_reconcile_lock.locked or (
        watcher is not None and watcher.running
    ):
        raise RuntimeError(
            "register_custom_tools() cannot block an active async plugin lifecycle; "
            "await reconcile_platform_plugins() instead"
        )

    result: list[bool] = []
    error: list[BaseException] = []

    def run() -> None:
        try:
            result.append(asyncio.run(reconcile_platform_plugins()))
        except BaseException as exc:  # propagate bridge/runtime defects
            error.append(exc)

    worker = threading.Thread(target=run, name="openbox-plugin-reconcile", daemon=False)
    worker.start()
    worker.join()
    if error:
        raise error[0]
    return result[0]


def register_custom_tools() -> None:
    """Compatibility wrapper for explicit synchronous plugin reconciliation."""
    _run_reconcile_compatibly()


class PlatformPluginWatcher:
    """Low-frequency production trigger for explicit generation reconcile."""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None
        self._workspace_root: Path | None = None
        self._interval_seconds = 5.0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(
        self,
        *,
        workspace_root: Path | None = None,
        interval_seconds: float = 5.0,
    ) -> None:
        if self.running:
            return
        if interval_seconds < 0.25 or interval_seconds > 3_600:
            raise ValueError("platform plugin watch interval must be between 0.25 and 3600 seconds")
        self._workspace_root = (workspace_root or Path.cwd()).absolute()
        self._interval_seconds = float(interval_seconds)
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(
            self._run(),
            name="platform-plugin-watcher",
        )
        log.info(
            "Platform plugin watcher started interval_seconds=%s root=%s",
            self._interval_seconds,
            self._workspace_root,
        )

    async def stop(self) -> None:
        task = self._task
        stop = self._stop
        if task is None:
            return
        try:
            if task.get_loop() is not asyncio.get_running_loop():
                # Left behind by an event loop that has already shut down
                # (an earlier app lifespan): there is nothing left to await.
                return
            if stop is not None:
                stop.set()
            await task
        finally:
            self._task = None
            self._stop = None
            self._workspace_root = None
        log.info("Platform plugin watcher stopped")

    async def _run(self) -> None:
        assert self._stop is not None
        assert self._workspace_root is not None
        while True:
            try:
                await asyncio.wait_for(
                    self._stop.wait(),
                    timeout=self._interval_seconds,
                )
                return
            except TimeoutError:
                pass

            try:
                reconciled = await reconcile_platform_plugins(self._workspace_root)
                if not reconciled:
                    log.warning(
                        "Platform plugin watcher retained last-known-good graph after invalid desired state"
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                # One broken scan/reconcile must not terminate the production
                # trigger.  The live pointer remains the last committed graph.
                log.exception(
                    "Platform plugin watcher reconcile failed; retained last-known-good graph"
                )


platform_plugin_watcher = PlatformPluginWatcher()
