"""OpenBox unified server: sandbox management + AI agent platform."""
import asyncio
import importlib
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, APIRouter
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

# Load .env from project root before anything reads os.environ
load_dotenv(Path(__file__).parent / ".env")

from core.log import create_logger

log = create_logger("main")


def _init_agent():
    """Initialize the agent subsystem: register tools and start background tasks."""
    from tool.framework.registry import register_builtin_tools
    register_builtin_tools()

    try:
        from tool.framework.truncation import start_cleanup_task
        start_cleanup_task()
    except Exception as e:
        log.warning(f"Could not start truncation cleanup: {e}")

    log.info("Agent subsystem initialized")


def _init_infrastructure(config):
    """Initialize multi-user infrastructure (DB, Redis, Blob, Auth).

    Multi-user mode initializes shared database, Redis and authentication.
    Desktop mode only needs a local one-time subscription ticket store.
    """
    if not config.jwt_secret:
        from cache.memory_cache import MemoryCache
        from auth.ticket import init_ticket_store
        config._cache = MemoryCache()
        init_ticket_store(config._cache)
        log.info("No JWT_SECRET configured — running in single-user mode (no auth)")
        return

    from db.base import init_engine
    init_engine(config.database_url, config.db_pool_size, config.db_pool_overflow)

    from cache.redis_cache import RedisCache
    from cache import set_cache
    cache = RedisCache(config.redis_url)
    set_cache(cache)

    from auth import setup_auth
    setup_auth(config, cache)

    config._cache = cache
    log.info("Multi-user infrastructure initialized")


async def _cleanup_infrastructure(config):
    """Close the shared database and the initialized ticket/cache resources."""
    try:
        from db.base import close_engine
        await close_engine()
    except Exception as e:
        log.warning(f"Error closing database: {e}")

    try:
        cache = getattr(config, '_cache', None)
        if cache:
            await cache.close()
    except Exception as e:
        log.warning(f"Error closing cache: {e}")


def _build_kernel_extensions(config):
    """The kernel's plugins for this process, checked for what the product needs.

    The list is backend/kernel_plugins.py (docs/kernel-refactor/plugin-interfaces.md).
    Built once per app and installed by the lifespan; the kernel reaches it
    through ``agent.extensions.extensions()``. A required registration that is
    missing stops startup here; a required plugin's ``startup`` failing stops
    it in the lifespan.
    """
    from kernel_plugins import production_extensions, verify
    return verify(production_extensions())


async def _stop_background_services(**services) -> None:
    """Request every consumer to stop before waiting for any one to drain.

    A slow warm-up or client shutdown must not leave this retired process
    claiming new work while its replacement is already serving requests.
    Each service retains its own lease-safe shutdown policy.
    """
    async def stop(name, operation):
        log.info("Stopping background service %s", name)
        try:
            await operation
        except Exception:
            log.exception("Error stopping background service %s", name)
        else:
            log.info("Stopped background service %s", name)

    await asyncio.gather(*(stop(name, operation) for name, operation in services.items()))


@asynccontextmanager
async def lifespan(app: FastAPI):
    from core.config import PRODUCT_CHAT_MODEL, get_config
    config = get_config()
    if os.getenv("OPENBOX_REQUIRE_PRODUCT_CHAT", "1").strip() == "0":
        log.warning(
            "OPENBOX_REQUIRE_PRODUCT_CHAT=0 disables the startup model check for /v1-only deployments. "
            "Consumer chat availability is not guaranteed on this deployment."
        )
    elif config.model_tiers.product_chat:
        from agent.model.llm import provider_configuration_readiness, provider_configuration_slot

        route = provider_configuration_readiness(PRODUCT_CHAT_MODEL, config)
        if not route["ready"]:
            slot = provider_configuration_slot(PRODUCT_CHAT_MODEL, config)
            detail = (
                f"Required chat model {PRODUCT_CHAT_MODEL} is unavailable: {route['reason']}. "
                f"Configure api_key and the gateway base_url as needed under provider.{slot} in openbox.json."
            )
            if config.jwt_secret:
                raise RuntimeError(detail)
            log.error(detail)

    from agent.extensions import install as install_kernel_extensions
    kernel_extensions = getattr(app.state, "kernel_extensions", None) or _build_kernel_extensions(config)
    previous_kernel_extensions = install_kernel_extensions(kernel_extensions)

    # LiteLLM's first import is expensive and may fetch its price map. Do it
    # before accepting requests, off the event loop, using the same local-map
    # default as the production image. No model request or billing occurs.
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    warmup_started = time.monotonic()
    await asyncio.to_thread(importlib.import_module, "litellm")
    log.info("Model runtime ready warmup_ms=%.1f", (time.monotonic() - warmup_started) * 1000)

    from agent.model.tool_payload import _proxy_encoding
    tokenizer_started = time.monotonic()
    encoding = await asyncio.to_thread(_proxy_encoding)
    log.info("Context tokenizer ready mode=%s warmup_ms=%.1f",
             "local_vocabulary" if encoding is not None else "estimate",
             (time.monotonic() - tokenizer_started) * 1000)

    from core.runtime_gc import freeze_startup_heap
    freeze_startup_heap()

    _init_infrastructure(config)
    _init_agent()

    # Desktop mode has no auth bootstrap, but sessions/projects still need the
    # shared SQL store. Multi-user infrastructure already initialized it, so
    # this is a no-op there.
    from db.base import ensure_engine

    await ensure_engine(config)
    # Initialize Redis event bus for cross-worker broadcasting (if in multi-user mode)
    if config.jwt_secret:
        from bus.bus import init_redis_bus
        await init_redis_bus(config.redis_url)

    # Product startup, in registration order (backend/kernel_plugins.py): the
    # deployment checks, the sandbox reconcile, the scheduler and the startup
    # recoveries that the kernel's run recovery below comes after
    # (tests/unit/test_startup_order.py).
    await kernel_extensions.startup(app)

    from question.continuation import question_worker
    question_worker.start()
    from agent.recovery_service import agent_recovery_service
    await agent_recovery_service.start()
    from tool.framework.registry import platform_plugin_watcher
    await platform_plugin_watcher.start(interval_seconds=5.0)

    # Plugins' background workers start after the kernel's own services.
    await kernel_extensions.start_background(app)
    log.info("OpenBox starting...")
    yield
    log.info("OpenBox shutting down, cleaning up...")

    own_services = dict(
        recovery=agent_recovery_service.stop(),
        questions=question_worker.stop(),
        plugins=platform_plugin_watcher.stop(),
    )
    # A plugin's stop keeps its own name; one that takes another's is renamed, never dropped.
    await _stop_background_services(
        **own_services, **kernel_extensions.stop_background(app, reserved=frozenset(own_services)))

    # Abort active agent loops
    from session.status import abort_all, active_session_ids
    aborted = abort_all()
    if aborted:
        log.info(f"Sent abort signal to {aborted} active session(s), waiting up to 30s...")
        for _ in range(30):
            remaining = active_session_ids()
            if not remaining:
                break
            await asyncio.sleep(1)
        else:
            remaining = active_session_ids()
            if remaining:
                log.warning(f"{len(remaining)} session(s) still active after 30s timeout")

    # Execution leases recover interrupted runs. Never mark every busy
    # session as failed here: other workers may still be executing them.

    from agent.model.gateway import close_clients
    await close_clients()

    # Close Redis event bus
    from tool.framework.registry import shutdown_platform_plugins
    await shutdown_platform_plugins()
    try:
        from bus.bus import close_redis_bus
        await close_redis_bus()
    except Exception as e:
        log.warning(f"Error closing Redis bus: {e}")

    # Plugins' shutdown, in reverse registration order: the sandbox's container
    # state first, then memory's pooled clients, then recording.
    try:
        await kernel_extensions.shutdown(app)
    finally:
        try:
            await _cleanup_infrastructure(config)
        finally:
            install_kernel_extensions(previous_kernel_extensions)


def create_app() -> FastAPI:
    """Application factory: build and configure the FastAPI app."""
    from core.config import get_config
    config = get_config()

    application = FastAPI(
        title="OpenBox API",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.kernel_extensions = _build_kernel_extensions(config)

    from sandbox.entitlement import SandboxSubscriptionRequired
    from fastapi.responses import JSONResponse

    @application.exception_handler(SandboxSubscriptionRequired)
    async def sandbox_subscription_required(_request, exc):
        return JSONResponse(exc.payload, status_code=403)

    from api.v1.app import CORSMiddlewareExemptingV1

    from assistant.scheduling import TaskSchedulingHeld

    @application.exception_handler(TaskSchedulingHeld)
    async def assistant_task_held(_request, exc):
        return JSONResponse({"detail": {"code": exc.code, "message": str(exc)}}, status_code=exc.status)

    # Accept-Language → request.state.ui_language (4bb0d546:docs/LIGHT_MODE_I18N_PLAN.md §2.1).
    from core.ui_language import UILanguageMiddleware
    application.add_middleware(UILanguageMiddleware)
    application.add_middleware(
        CORSMiddlewareExemptingV1,
        allow_origins=config.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # ── Auth routes (no auth required for register/login/refresh) ──
    if config.jwt_secret:
        from auth.routes import router as auth_router
        application.include_router(auth_router)
        from auth.legal import router as legal_router
        application.include_router(legal_router)

    # ── WebSocket endpoint (replaces SSE) ──
    from api.ws import router as ws_router
    application.include_router(ws_router)
    from api.voice import router as voice_router
    application.include_router(voice_router)

    # ── Container management routes ──
    from api.containers import router as containers_router, preview_router
    from api.terminal import router as terminal_router
    from api.files import router as files_router
    from api.dev_browser import router as dev_browser_router

    application.include_router(containers_router)
    application.include_router(preview_router)  # No auth — browser accesses directly
    application.include_router(terminal_router)
    application.include_router(files_router)
    application.include_router(dev_browser_router)

    from api.cron import router as cron_router
    application.include_router(cron_router)

    from api.desktop import router as desktop_router
    application.include_router(desktop_router)

    from api.internal import router as internal_router
    application.include_router(internal_router)

    from api.browser import router as browser_router
    application.include_router(browser_router)

    from api.publish_route import router as publish_route_router
    application.include_router(publish_route_router)

    from api.assets import router as assets_router
    application.include_router(assets_router)

    from api.android_downloads import router as android_downloads_router
    application.include_router(android_downloads_router)

    from api.assistant import router as assistant_router
    application.include_router(assistant_router)
    from api.assistant_appearance import router as assistant_appearance_router
    application.include_router(assistant_appearance_router)

    from api.video_productions import router as video_productions_router
    application.include_router(video_productions_router)

    from api.first_video import router as first_video_router
    application.include_router(first_video_router)

    from api.light import router as light_router
    application.include_router(light_router)
    from api.video_templates import router as video_templates_router
    application.include_router(video_templates_router)
    from api.media_templates import router as media_templates_router
    application.include_router(media_templates_router)
    from api.stores import router as stores_router
    application.include_router(stores_router)

    from api.workspaces import router as workspaces_router
    from api.admin import router as admin_router
    from api.admin_billing import router as admin_billing_router
    from api.admin_pricing import router as admin_pricing_router
    from api.admin_partners import router as admin_partners_router
    from api.admin_resellers import router as admin_resellers_router
    from api.resellers import invitation_router as reseller_invitations_router, router as resellers_router
    from api.admin_fleet import router as admin_fleet_router
    from api.admin_skills import router as admin_skills_router
    application.include_router(workspaces_router)
    application.include_router(admin_router)
    application.include_router(admin_fleet_router)
    application.include_router(admin_skills_router)
    application.include_router(admin_billing_router)
    application.include_router(admin_pricing_router)
    application.include_router(admin_partners_router)
    application.include_router(admin_resellers_router)
    application.include_router(resellers_router)
    application.include_router(reseller_invitations_router)
    # Plugin routes mount here, in registration order (the embedded admin
    # trajectory API first); none of them overlaps a route included above.
    application.state.kernel_extensions.mount(application)

    from api.billing import router as billing_router
    application.include_router(billing_router)

    # ── 授权中心: platform accounts, publish jobs, notifications, webhooks ──
    from api.platform_accounts import (
        jobs_router as publish_jobs_router,
        platforms_router,
        public_router as platform_callback_router,
        router as platform_accounts_router,
    )
    from api.notifications import router as notifications_router
    from api.webhooks_douyin import router as douyin_webhook_router
    application.include_router(platform_accounts_router)
    application.include_router(platform_callback_router)  # No auth — OAuth redirect lands here
    application.include_router(platforms_router)
    application.include_router(publish_jobs_router)
    application.include_router(notifications_router)
    from api.push import router as push_router
    application.include_router(push_router)
    from api.admin_push import router as admin_push_router
    application.include_router(admin_push_router)
    # ── 消息中心: inbox, public topic pages, admin announcements ──
    from api.inbox import router as inbox_router, topics_router
    from api.admin_messages import router as admin_messages_router
    application.include_router(inbox_router)
    application.include_router(topics_router)  # No auth — published topics are shareable
    application.include_router(admin_messages_router)
    from api.admin_examples import router as admin_examples_router
    application.include_router(admin_examples_router)  # Light 参考样例库
    application.include_router(douyin_webhook_router)  # No auth — signed by the platform

    # ── Agent routes ──
    agent_router = APIRouter(prefix="/api/agent", tags=["Agent"])

    from api.projects import brief_router as project_brief_router, router as project_router
    from api.sessions import router as session_router
    from api.permissions import router as perm_router
    from api.questions import router as question_router
    from api.metadata import router as metadata_router

    agent_router.include_router(project_router)
    agent_router.include_router(session_router)
    agent_router.include_router(perm_router)
    agent_router.include_router(question_router)
    agent_router.include_router(metadata_router)

    from api.prompt_history import router as prompt_history_router
    agent_router.include_router(prompt_history_router)

    application.include_router(agent_router)
    application.include_router(project_brief_router)

    # ── Public harness API (API-key auth, its own error contract) ──
    from api.v1.app import create_v1_app
    application.mount("/v1", create_v1_app())

    # ── Deployment environment (public; feeds the UI badge) ──
    @application.get("/api/environment")
    async def environment():
        return {"name": get_config().app_env}

    # ── Health check ──
    @application.get("/health")
    async def health():
        from db.base import database_schema_ready

        if not await database_schema_ready():
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "version": "0.1.0"},
            )
        return {"status": "ok", "version": "0.1.0"}

    return application


app = create_app()
