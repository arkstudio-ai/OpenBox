"""The kernel plugins this deployment runs (docs/kernel-refactor/plugin-interfaces.md).

This is the one list. main.py installs it at startup, every test starts with it
(tests/conftest.py), and any other process that creates sessions, runs agent
turns or model calls installs it the same way
(``agent.extensions.install(production_extensions())``, as
scripts/light_samples.py does); the kernel refuses to do any of them with
nothing installed (``agent.extensions.require_installed``).

A plugin added with ``required=True`` is one the product cannot run without:
credit metering, Task holds, the assistant's session rules, its question and
approval hooks, notices, memory redaction, recording, the tool catalogues.
Everything it registers is required. docs/kernel-refactor/plugin-interfaces.md
lists those registrations, generated from this list
(backend/scripts/kernel_docs.py); tests/unit/test_kernel_structure.py fails
while the committed table differs, so dropping a plugin here, or a
registration in its ``register``, shows up in review as a removed row; the
table also lists each plugin's lifecycle hooks and background services. Its
``startup`` failing stops startup. ``verify`` checks the built registry
still holds every required registration.

``MemoryPlugin`` is optional by design (memory/plugin.py): ``MemoryCleanup``
carries the obligations that must keep running without it, so no role that
only ``MemoryPlugin`` registers is required. Without it ``question.ask``
refuses its ``memory_proposal`` cards when they are asked.
"""
from __future__ import annotations

from agent.extensions import CallWrapper, KernelExtensions


def production_extensions(*, call_wrapper: CallWrapper | None = None) -> KernelExtensions:
    """A fresh, unsealed registry with every production plugin, in registration order."""
    from assets.plugin import AssetsPlugin
    from assistant.plugin import AssistantPlugin
    from autopilot.tool_catalog import AutopilotTools
    from billing.plugin import BillingPlugin
    from cron.plugin import CronPlugin
    from image.plugin import ImagePlugin
    from light.plugin import LightPromptPlugin
    from memory.plugin import MemoryCleanup, MemoryPlugin
    from notifications.plugin import NotificationsPlugin
    from project.plugin import ProjectPlugin
    from publish.tool_catalog import PublishingTools
    from sandbox.plugin import SandboxPlugin
    from tool.builtin.plan_mode import PlanModePlugin
    from tool.catalogs.builtin import BuiltinToolsPlugin
    from tool.catalogs.domain_packs import PlatformToolPacks
    from tool.catalogs.products import ProductToolsPlugin
    from trajectory.plugin import TrajectoryPlugin
    from trends.tool_catalog import TrendsTools
    from video.tool_pack import VideoToolPacks
    # BuiltinToolsPlugin lists the built-in tools register_builtin_tools() registers;
    # PlanModePlugin adds the plan and build agents' switch text and the plan card.
    # MemoryCleanup carries deletion and retention work that must keep running
    # even when the MemoryPlugin feature is left out (memory/plugin.py).
    # SandboxPlugin and AssistantPlugin carry define_tool's resource fence, Task
    # hold and turn budget; AssistantPlugin, MemoryPlugin, MemoryCleanup and
    # ProductToolsPlugin the desktop takeover continuation
    # (docs/kernel-refactor/tool-pipeline.md).
    # LightPromptPlugin adds the product-form persona to the base prompt.
    # The domain tool packs declare when their tools are preloaded (B3).
    # BillingPlugin admits and meters every model call and gates priced plan
    # confirmations, in every BILLING_MODE; ProjectPlugin adds the owner's project
    # brief to the system prompt (4bb0d546:docs/kernel-refactor/billing-plugin.md).
    # AssistantPlugin also takes part in durable questions, approvals and run
    # ends, and NotificationsPlugin sends their push notices
    # (docs/kernel-refactor/plugin-interfaces.md).
    # AssetsPlugin registers nothing: its part is the watermark check and the
    # asset description worker. CronPlugin runs the scheduler and its
    # confirmation card.
    # The order is also the lifespan's (main.py): ``startup`` and
    # ``start_background`` run in it, ``shutdown`` in reverse. The deployment
    # checks (AssetsPlugin, BillingPlugin) and the sandbox reconcile come
    # before CronPlugin, whose first pass replays missed jobs, and that before
    # VideoToolPacks' recovery of stranded video jobs; all of them before the
    # kernel's run recovery (tests/unit/test_startup_order.py).
    registry = KernelExtensions()
    for plugin, required in (
            (BuiltinToolsPlugin(), True), (PlanModePlugin(), True),
            (TrajectoryPlugin(call_wrapper=call_wrapper), True),
            (MemoryCleanup(), True), (MemoryPlugin(), False), (AssetsPlugin(), True), (BillingPlugin(), True),
            (SandboxPlugin(), True), (CronPlugin(), True), (AssistantPlugin(), True),
            (ProductToolsPlugin(), True), (ImagePlugin(), True), (LightPromptPlugin(), True),
            (PlatformToolPacks(), True), (VideoToolPacks(), True), (TrendsTools(), True), (PublishingTools(), True),
            (AutopilotTools(), True), (ProjectPlugin(), True), (NotificationsPlugin(), True)):
        registry.add(plugin, required=required)
    return registry


def verify(registry: KernelExtensions) -> KernelExtensions:
    """``registry``, or RuntimeError naming every required registration it no longer holds."""
    gaps = registry.missing_required()
    if gaps:
        raise RuntimeError("The kernel extensions lack " + "; ".join(gaps)
                           + ". Every production plugin is listed in backend/kernel_plugins.py.")
    return registry
