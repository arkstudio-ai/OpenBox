"""The lifespan's startup and shutdown order, now that product services are plugins.

Before product startup moved into the plugins' lifecycle hooks
(backend/kernel_plugins.py), main.py's lifespan ran, in this order:

  1 product chat model check          14 video job recovery (hosted)
  2 watermark font check              15 desktop activation sweep
  3 billing currency and plan checks  16 question worker
  4 install the plugin registry       17 agent run recovery
  5 LiteLLM and tokenizer warm-up     18 assistant fold warm-up
  6 infrastructure and agent init     19 platform plugin watcher
  7 database engine                   20 plugins' start_background (memory)
  8 plugins' startup (trajectory)     21 asset description worker
  9 sandbox reconcile                 22 push worker
 10 Wuying desktop log lines          23 inbox janitor
 11 Wuying fleet patrol (per_user)    24 "OpenBox starting..."
 12 Redis event bus (hosted)          25 pricing rules
 13 cron scheduler                    26 shot review worker, then serve

and stopped: the shot review worker; the Wuying patrol; then together the
run recovery, question worker, cron, desktop activation, plugin watcher,
pricing, fold warm-up, asset descriptions, inbox janitor, push and the
plugins' stops; agent loops aborted; model clients; platform plugins; event
bus; sandbox containers; plugins' shutdown (memory's pool, then trajectory);
infrastructure.

Kept: the model check first; warm-ups, infrastructure and database before any
plugin; reconcile, Wuying lines and patrol, then cron, then video recovery;
every check and the scheduler before the question worker and run recovery
(cron before recovery; recovery's own phases keep its inbox wake-up last,
agent/recovery_service.py); recovery and the plugin watcher before plugins'
background workers, memory's first; push before the janitor; every
background stop requested together before agent loops are aborted; then
clients, platform plugins, the bus, containers, memory's pool, trajectory,
infrastructure.

Changed: the watermark and billing checks run after infrastructure and the
trajectory startup (still before any scheduler or worker); the event bus
starts before plugins' startup (earlier, never later); desktop activation
starts with the sandbox, before cron; the fold warm-up, pricing and shot
review start with the other plugins' background workers, in registration
order; the shot review and patrol stops join the stop group.
"""
import asyncio
import types
from unittest.mock import MagicMock

import pytest

import main
from core.config import OpenBoxConfig

#: The kernel's own background services the entry point stops itself.
OWN_SERVICES = {"recovery", "questions", "plugins"}

STARTUP = [
    "chat_model_check", "install", "warmup", "infrastructure", "agent_init", "database", "event_bus",
    # plugins' startup, in registration order
    "trajectory", "watermark_check", "currency_check", "plans_check",
    "sandbox_reconcile", "desktop_planes", "desktop_patrol", "desktop_activation",
    "cron_tasks", "cron", "video_recovery",
    # the kernel's own background services
    "question_worker", "agent_recovery", "plugin_watcher",
    # plugins' start_background, in registration order
    "memory_index", "memory_documents", "memory_extraction", "memory_wiki", "memory_wiki_organization",
    "asset_descriptions", "pricing", "fold_warmup", "shot_review", "push", "inbox_janitor",
    "serving",
]

SHUTDOWN = [
    "abort_loops", "model_clients", "platform_plugins", "close_event_bus",
    # plugins' shutdown, in reverse registration order
    "sandbox_release", "memory_pool", "trajectory_shutdown",
    "infrastructure_cleanup", "install",
]


@pytest.fixture
def lifespan_calls(monkeypatch, tmp_path):
    """Every lifespan step replaced by one that records its name (and, for stops, when it ends)."""
    monkeypatch.chdir(tmp_path)
    calls: list[str] = []

    def step(name, result=None):
        def run(*_args, **_kwargs):
            calls.append(name)
            return result
        return run

    def async_step(name, result=None):
        async def run(*_args, **_kwargs):
            calls.append(name)
            return result
        return run

    def stop(name):
        async def run(*_args, **_kwargs):
            calls.append(f"stop:{name}")
            await asyncio.sleep(0)
            calls.append(f"stopped:{name}")
        return run

    class Worker:
        def __init__(self, *_args, **_kwargs):
            pass

    def worker(name):
        return type(name, (Worker,), {"start": step(name), "stop": stop(name)})

    config = OpenBoxConfig(jwt_secret="fixture", sandbox_provider="wuying", wuying_mode="per_user",
                           model_tiers={"product_chat": True})
    monkeypatch.setattr("core.config.get_config", lambda: config)
    monkeypatch.delenv("OPENBOX_REQUIRE_PRODUCT_CHAT", raising=False)
    monkeypatch.setenv("TRAJECTORY_WORKER_MODE", "off")

    import agent.extensions as extensions
    install = extensions.install

    def recorded_install(registry):
        calls.append("install")
        return install(registry)

    patches = {
        "agent.model.llm.provider_configuration_readiness": step("chat_model_check", {"ready": True}),
        "agent.extensions.install": recorded_install,
        "core.runtime_gc.freeze_startup_heap": step("warmup"),
        "main._init_infrastructure": step("infrastructure"),
        "main._init_agent": step("agent_init"),
        "main._cleanup_infrastructure": async_step("infrastructure_cleanup"),
        "db.base.ensure_engine": async_step("database"),
        "bus.bus.init_redis_bus": async_step("event_bus"),
        "bus.bus.close_redis_bus": async_step("close_event_bus"),
        "trajectory.plugin.start_trajectory": async_step("trajectory"),
        "trajectory.plugin.shutdown_trajectory": async_step("trajectory_shutdown"),
        "assets.watermark.check_watermark_font": step("watermark_check"),
        "billing.denomination.check_deployment_denomination": step("currency_check"),
        "billing.plans.check_deployment_plans": step("plans_check"),
        "sandbox.provider": types.SimpleNamespace(reconcile=async_step("sandbox_reconcile")),
        "api.desktop._per_user": step("desktop_planes", True),
        "sandbox.get_provider": lambda: types.SimpleNamespace(desktop_id="probe"),
        "cron.internal_tasks.register_builtin_tasks": step("cron_tasks"),
        "video.job_recovery.schedule_startup_recovery": step("video_recovery"),
        "billing.rules.start": async_step("pricing"),
        "billing.rules.stop": stop("pricing"),
        "assistant.fold_warmup.schedule_fold_warmup": step("fold_warmup"),
        "assistant.fold_warmup.stop_fold_warmup": stop("fold_warmup"),
        "video.shot_review.start": step("shot_review"),
        "video.shot_review.stop": stop("shot_review"),
        "notifications.providers.PushProviders.from_env": classmethod(lambda cls: MagicMock()),
        "notifications.runtime.PushWorker": worker("push"),
        "notifications.announcements.InboxJanitor": worker("inbox_janitor"),
        "memory.providers.configured_read.schedule_transport_warmup": lambda _config: None,
        "memory.providers.common.close_shared_clients": async_step("memory_pool"),
        "session.status.abort_all": step("abort_loops", 0),
        "agent.model.gateway.close_clients": async_step("model_clients"),
        "tool.framework.registry.shutdown_platform_plugins": async_step("platform_plugins"),
    }
    for target, replacement in patches.items():
        monkeypatch.setattr(target, replacement)

    from agent.recovery_service import agent_recovery_service
    from assets.descriptions import DescriptionWorker
    from cron.service import cron_service
    from memory.documents.worker import MemoryDocumentWorker
    from memory.extraction import MemoryExtractionWorker
    from memory.outbox import MemoryIndexWorker
    from memory.wiki.organization_worker import WikiOrganizationWorker
    from memory.wiki.worker import MemoryWikiWorker
    from question.continuation import question_worker
    from sandbox.desktop_activation import desktop_activation_service
    from sandbox.manager import sandbox_manager
    from sandbox.wuying_desktop_service import wuying_desktop_service
    from tool.framework.registry import platform_plugin_watcher
    for owner, start, end, name in (
            (question_worker, step, stop, "question_worker"),
            (agent_recovery_service, async_step, stop, "agent_recovery"),
            (platform_plugin_watcher, async_step, stop, "plugin_watcher"),
            (cron_service, async_step, stop, "cron"),
            (desktop_activation_service, step, stop, "desktop_activation"),
            (DescriptionWorker, step, stop, "asset_descriptions"),
            (MemoryIndexWorker, step, stop, "memory_index"),
            (MemoryDocumentWorker, step, stop, "memory_documents"),
            (MemoryExtractionWorker, async_step, stop, "memory_extraction"),
            (MemoryWikiWorker, step, stop, "memory_wiki"),
            (WikiOrganizationWorker, step, stop, "memory_wiki_organization")):
        monkeypatch.setattr(owner, "start", start(name))
        monkeypatch.setattr(owner, "stop", end(name))
    monkeypatch.setattr(wuying_desktop_service, "start_patrol", step("desktop_patrol"))
    monkeypatch.setattr(wuying_desktop_service, "stop_patrol", step("stop:desktop_patrol"))
    monkeypatch.setattr(sandbox_manager, "release_all", async_step("sandbox_release"))

    stopped_together: list[set[str]] = []
    run_stops = main._stop_background_services

    async def recorded_stops(**services):
        stopped_together.append(set(services))
        await run_stops(**services)

    monkeypatch.setattr(main, "_stop_background_services", recorded_stops)
    return types.SimpleNamespace(calls=calls, stopped_together=stopped_together)


async def test_startup_runs_checks_and_schedulers_before_recovery_and_workers_after(lifespan_calls):
    calls = lifespan_calls.calls
    async with main.lifespan(main.create_app()):
        calls.append("serving")
        assert calls == STARTUP

    def before(first, then):
        assert calls.index(first) < calls.index(then), f"{first} must come before {then}"

    # The scheduler's first pass replays missed jobs: deployment checks, the
    # sandbox's routing and the event bus are ready before it.
    for ready in ("watermark_check", "currency_check", "plans_check", "sandbox_reconcile", "event_bus"):
        before(ready, "cron")
    before("cron", "video_recovery")
    before("video_recovery", "agent_recovery")
    before("question_worker", "agent_recovery")
    # Plugins' workers start after the kernel's own services, before serving.
    for kernel in ("agent_recovery", "plugin_watcher"):
        before(kernel, "memory_index")
    for worker in ("pricing", "shot_review", "inbox_janitor"):
        before(worker, "serving")


async def test_shutdown_requests_every_stop_together_then_drains_in_reverse(lifespan_calls):
    calls = lifespan_calls.calls
    app = main.create_app()
    async with main.lifespan(app):
        calls.append("serving")
    after = calls[calls.index("serving") + 1:]

    # One group: every stop is requested before any finishes.
    group = [call for call in after if call.startswith(("stop:", "stopped:"))]
    requested = [call for call in group if call.startswith("stop:")]
    assert group[:len(requested)] == requested
    assert after[len(group):] == SHUTDOWN
    # Each service the entry point or a plugin declared is stopped, under its own name.
    stopped, = lifespan_calls.stopped_together
    assert stopped == OWN_SERVICES | app.state.kernel_extensions.background_services()
    assert {call.removeprefix("stop:") for call in requested} == {
        "question_worker", "agent_recovery", "plugin_watcher", "cron", "desktop_activation", "desktop_patrol",
        "asset_descriptions", "memory_index", "memory_documents", "memory_extraction", "memory_wiki",
        "memory_wiki_organization", "pricing", "fold_warmup", "shot_review", "push", "inbox_janitor"}
