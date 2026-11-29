"""The kernel plugins this deployment runs (docs/kernel-refactor/plugin-interfaces.md).

This is the one list. main.py installs it at startup, every test starts with it
(tests/conftest.py), and any other process that runs agent turns or model calls
installs it the same way (``agent.extensions.install(production_extensions())``);
the kernel refuses to do either with nothing installed
(``agent.extensions.require_installed``).

``verify`` names what the product cannot run without. A plugin dropped from the
list, or one whose registration stopped registering, then stops the backend at
startup instead of quietly switching off credit metering, Task holds, the
assistant's session rules, memory redaction or recording.
"""
from __future__ import annotations

from agent.extensions import NULL_RECORDER, KernelExtensions


def production_extensions() -> KernelExtensions:
    """A fresh, unsealed registry with every production plugin, in registration order."""
    from assistant.plugin import AssistantPlugin
    from billing.plugin import BillingPlugin
    from light.persona import LightPromptPlugin
    from memory.plugin import MemoryCleanup, MemoryPlugin
    from notifications.plugin import NotificationsPlugin
    from project.plugin import ProjectPlugin
    from sandbox.plugin import SandboxPlugin
    from tool.builtin_catalog import BuiltinToolsPlugin
    from tool.domain_packs import PlatformToolPacks
    from tool.product_plugin import ProductToolsPlugin
    from trajectory.plugin import TrajectoryPlugin
    from video.tool_pack import VideoToolPacks
    # BuiltinToolsPlugin lists the built-in tools register_builtin_tools() registers.
    # MemoryCleanup carries deletion and retention work that must keep running
    # even when the MemoryPlugin feature is left out (memory/plugin.py).
    # SandboxPlugin and AssistantPlugin carry define_tool's resource fence, Task
    # hold and turn budget; AssistantPlugin, MemoryPlugin, MemoryCleanup and
    # ProductToolsPlugin the question continuations and card kinds
    # (docs/kernel-refactor/tool-pipeline.md).
    # LightPromptPlugin adds the product-form persona (unified_base_prompt).
    # The domain tool packs declare when their tools are preloaded (B3).
    # BillingPlugin admits and meters every model call and gates priced plan
    # confirmations, in every BILLING_MODE; ProjectPlugin adds the owner's project
    # brief to the system prompt (docs/kernel-refactor/billing-plugin.md).
    # AssistantPlugin also takes part in durable questions, approvals and run
    # ends, and NotificationsPlugin sends their push notices
    # (docs/kernel-refactor/assistant-interaction.md).
    return (KernelExtensions()
            .add(BuiltinToolsPlugin()).add(TrajectoryPlugin()).add(MemoryCleanup()).add(MemoryPlugin())
            .add(SandboxPlugin()).add(AssistantPlugin()).add(ProductToolsPlugin())
            .add(LightPromptPlugin()).add(PlatformToolPacks()).add(VideoToolPacks())
            .add(BillingPlugin()).add(ProjectPlugin()).add(NotificationsPlugin()))


#: What the product cannot run without: (what it is, the plugin that registers it, the check).
REQUIRED = (
    ("the model meter that admits every model call by credit and meters it", "billing",
     lambda r: r.model_meter is not None),
    ("the answer gate for priced plan confirmations", "billing",
     lambda r: bool(r.answer_gates)),
    ("the Task hold check", "assistant",
     lambda r: bool(r.hold_checks)),
    ("the tool stages for Task holds, turn budgets and deadlines", "assistant",
     lambda r: bool(r.tool_guards and r.tool_admissions and r.tool_wrappers)),
    ("the desktop resource fence around tool bodies", "sandbox",
     lambda r: any(wrapper.name == "sandbox.resource_scope" for wrapper in r.tool_wrappers)),
    ("the outcome classifier for the assistant's refusals", "assistant",
     lambda r: bool(r.outcome_classifiers)),
    ("the assistant session kind (owner only, not deletable, its own agent)", "assistant",
     lambda r: "assistant" in r.session_kinds),
    ("the transient memory output rule (memory text is never saved as history)", "memory.cleanup",
     lambda r: bool(r.transient_outputs)),
    ("the memory isolation of sessions that must not see a person's context", "memory.cleanup",
     lambda r: bool(r.context_isolations)),
    ("the extraction receipt written with each Inbox settlement", "memory.cleanup",
     lambda r: bool(r.settlement_participants)),
    ("the turn observer that records trajectories", "trajectory",
     lambda r: r.recorder is not NULL_RECORDER),
    ("the built-in tool catalogue", "tool.builtin",
     lambda r: bool(r.tool_catalogs)),
)


def missing(registry: KernelExtensions) -> list[str]:
    """Each required role ``registry`` lacks, with the plugin that should have registered it."""
    return [f"{what} ({plugin})" for what, plugin, check in REQUIRED if not check(registry)]


def verify(registry: KernelExtensions) -> KernelExtensions:
    """``registry``, or RuntimeError naming every required role it lacks."""
    gaps = missing(registry)
    if gaps:
        raise RuntimeError("The kernel extensions lack " + "; ".join(gaps)
                           + ". Every production plugin is listed in backend/kernel_plugins.py.")
    return registry
