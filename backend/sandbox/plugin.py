"""The sandbox's kernel registrations (docs/kernel-refactor/tool-pipeline.md).

The tool wrapper that fences every sandbox request a tool body makes
(``sandbox.resource_operation.run_tool_resource_scope``), the outermost
wrapper around the body, as ``define_tool`` called it before; the execution
space; the effect adapters of the desktop requests it sends; the evidence
kind its runtime operations append; and the system prompt's sections about
the workspace (sandbox/prompt.py). Its lifecycle reconciles the provider,
starts the desktop activation sweep and Wuying's fleet patrol, and releases
container state at shutdown.

The method resolves the sandbox function when it is called, so the same
function runs with the same arguments and a test that patches it still
reaches it.
"""
from __future__ import annotations

#: The resource scope is the outermost tool wrapper: the assistant's turn
#: deadline (assistant.plugin.TURN_DEADLINE_ORDER) runs inside it.
RESOURCE_SCOPE_ORDER = 100


class ToolResourceScope:
    """Every physical sandbox request of one tool call crosses one durable send boundary."""

    name = "sandbox.resource_scope"
    order = RESOURCE_SCOPE_ORDER

    async def wrap(self, call, proceed):
        from sandbox.resource_operation import run_tool_resource_scope
        return await run_tool_resource_scope(call.ctx, call.tool_id, call.args, proceed)


class SandboxExecutionSpace:
    """File and process operations in the disposable sandbox or bound physical desktop."""

    name = "sandbox"

    def files(self, ctx):
        return ctx.sandbox

    def processes(self, ctx):
        return ctx.sandbox

    def kind(self, ctx) -> str:
        """A client bound to a user's own cloud desktop, or the provider's sandbox.

        ``desktop_id`` marks the desktop client, as for the resource fence
        (``resource_operation._physical_driver``).
        """
        desktop_id = getattr(ctx.sandbox, "desktop_id", None)
        return "desktop" if isinstance(desktop_id, str) and desktop_id else "sandbox"


#: The ledger adapters of physical desktop requests: a tool's sandbox calls,
#: their preparation, the runtime's own requests and computer input.
DESKTOP_ADAPTERS = ("sandbox_tool", "sandbox_preparation", "sandbox_runtime", "computer")


class DesktopEffects:
    """Requests sent to a physical desktop under its resource control (assistant/resource_control.py).

    No provider can be asked whether a lost request happened, so recovery parks
    its unknown outcome and only the owner, after looking at the desktop,
    releases it.
    """

    owner_acknowledgeable = True
    can_reconcile_without_handle = False

    def __init__(self, name: str) -> None:
        self.name = name

    async def validate_locked(self, db, fence, *, tenant_id, session_id, require_open=True, effect=None,
                              consume=False):
        from assistant import resource_control as controls
        if effect is None:
            await controls.validate_locked(db, fence, user_id=tenant_id, session_id=session_id,
                                           require_open=require_open)
        else:
            await controls.validate_effect_locked(db, effect, consume_observation=consume)


class SandboxPlugin:
    name = "sandbox"
    background_services = frozenset({"desktop_activation", "desktop_patrol"})

    def register(self, registry) -> None:
        from sandbox.prompt import SECTIONS
        registry.set_execution_space(SandboxExecutionSpace())
        registry.add_tool_wrapper(ToolResourceScope())
        for adapter in DESKTOP_ADAPTERS:
            registry.add_effect_adapter(DesktopEffects(adapter))
        # The runtime request a desktop operation recorded (sandbox/runtime_operation.py).
        registry.add_evidence_kinds({"resource.runtime_requested"})
        for section in SECTIONS:
            registry.add_prompt_section(section)

    async def startup(self, app) -> None:
        """Process-local routing from the real execution plane, before anything schedules work on it.

        Runs before the scheduler (cron/plugin.py) replays missed jobs and the
        kernel recovers interrupted runs.
        """
        from core.config import get_config
        from core.log import create_logger
        from sandbox import provider
        log = create_logger("sandbox.plugin")
        config = get_config()
        # Provider resources can outlive one web process; deleting them on
        # startup would kill work that a restarted process still needs to recover.
        await provider.reconcile()
        log.info(f"OpenBox starting ({config.sandbox_provider} provider, reconciled)")
        if config.sandbox_provider == "wuying":
            _log_desktop_planes(config, log)
            if config.wuying_mode == "per_user":
                # Per-user ECD fleet patrol (log-only; desktops are subscription-resident).
                from sandbox.wuying_desktop_service import wuying_desktop_service
                wuying_desktop_service.start_patrol(config.wuying_health_interval_sec)
        from sandbox.desktop_activation import desktop_activation_service
        desktop_activation_service.start()

    def stop_background(self, app) -> dict:
        from sandbox.desktop_activation import desktop_activation_service
        return {"desktop_activation": desktop_activation_service.stop(), "desktop_patrol": _stop_patrol()}

    async def shutdown(self, app) -> None:
        # Container state only, after agent loops drained. Provider resources
        # intentionally outlive the web process: explicit owner deletion and
        # the database-guarded idle reaper own cleanup.
        from sandbox import sandbox_manager
        await sandbox_manager.release_all(destroy=False)


def _log_desktop_planes(config, log) -> None:
    """Say, in one place, which desktop each plane means.

    They drifted apart once already — the view streamed a per-user desktop
    while the agent ran on the shared one — and nothing in the logs put the two
    side by side, so it read as "the agent is lying" rather than "these are two
    machines". The region belongs here too: a desktop id that is real in
    another region fails as NotFindDesktopId, which reads like a missing desktop.
    """
    if config.wuying_routing == "per_desktop":
        log.info("Cloud desktop — agent and view route to each caller's assigned desktop in %s",
                 config.wuying_region_id)
        return
    # The view's routing rule lives with the view (api/desktop.py).
    from api.desktop import _per_user
    from sandbox import get_provider
    view = "the caller's own desktop" if _per_user() else (
        f"{config.wuying_desktop_id or '(unset)'} in {config.wuying_region_id}")
    log.info(f"Cloud desktop — agent runs on: {get_provider().desktop_id}; view streams: {view}")


async def _stop_patrol() -> None:
    from core.config import get_config
    config = get_config()
    if config.sandbox_provider == "wuying" and config.wuying_mode == "per_user":
        from sandbox.wuying_desktop_service import wuying_desktop_service
        wuying_desktop_service.stop_patrol()
