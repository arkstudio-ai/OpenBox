"""The kernel plugins this deployment runs (docs/kernel-refactor/plugin-interfaces.md).

This is the one list. main.py installs it at startup, every test starts with it
(tests/conftest.py), and any other process that creates sessions, runs agent
turns or model calls installs it the same way
(``agent.extensions.install(production_extensions())``, as
scripts/light_samples.py does); the kernel refuses to do any of them with
nothing installed (``agent.extensions.require_installed``).

``verify`` names what the product cannot run without. A plugin dropped from the
list, or one whose registration stopped registering, then stops the backend at
startup instead of quietly switching off credit metering, Task holds, the
assistant's session rules, its question and approval hooks, notices, memory
redaction or recording.

``MemoryPlugin`` is optional by design (memory/plugin.py): ``MemoryCleanup``
carries the obligations that must keep running without it, so no role that
only ``MemoryPlugin`` registers is required. Without it ``question.ask``
refuses its ``memory_proposal`` cards when they are asked.
"""
from __future__ import annotations

from agent.extensions import NULL_CALL_WRAPPER, NULL_RECORDER, CallWrapper, KernelExtensions


def production_extensions(*, call_wrapper: CallWrapper | None = None) -> KernelExtensions:
    """A fresh, unsealed registry with every production plugin, in registration order."""
    from assistant.plugin import AssistantPlugin
    from autopilot.tool_catalog import AutopilotTools
    from billing.plugin import BillingPlugin
    from image.plugin import ImagePlugin
    from light.plugin import LightPromptPlugin
    from memory.plugin import MemoryCleanup, MemoryPlugin
    from notifications.plugin import NotificationsPlugin
    from project.plugin import ProjectPlugin
    from publish.tool_catalog import PublishingTools
    from sandbox.plugin import SandboxPlugin
    from tool.catalogs.builtin import BuiltinToolsPlugin
    from tool.catalogs.domain_packs import PlatformToolPacks
    from tool.catalogs.products import ProductToolsPlugin
    from trajectory.plugin import TrajectoryPlugin
    from trends.tool_catalog import TrendsTools
    from video.tool_pack import VideoToolPacks
    # BuiltinToolsPlugin lists the built-in tools register_builtin_tools() registers.
    # MemoryCleanup carries deletion and retention work that must keep running
    # even when the MemoryPlugin feature is left out (memory/plugin.py).
    # SandboxPlugin and AssistantPlugin carry define_tool's resource fence, Task
    # hold and turn budget; AssistantPlugin, MemoryPlugin, MemoryCleanup and
    # ProductToolsPlugin the desktop takeover continuation
    # (docs/kernel-refactor/tool-pipeline.md).
    # LightPromptPlugin adds the product-form persona (unified_base_prompt).
    # The domain tool packs declare when their tools are preloaded (B3).
    # BillingPlugin admits and meters every model call and gates priced plan
    # confirmations, in every BILLING_MODE; ProjectPlugin adds the owner's project
    # brief to the system prompt (4bb0d546:docs/kernel-refactor/billing-plugin.md).
    # AssistantPlugin also takes part in durable questions, approvals and run
    # ends, and NotificationsPlugin sends their push notices
    # (docs/kernel-refactor/plugin-interfaces.md).
    return (KernelExtensions()
            .add(BuiltinToolsPlugin()).add(TrajectoryPlugin(call_wrapper=call_wrapper)).add(MemoryCleanup()).add(MemoryPlugin())
            .add(SandboxPlugin()).add(AssistantPlugin()).add(ProductToolsPlugin())
            .add(ImagePlugin()).add(LightPromptPlugin()).add(PlatformToolPacks()).add(VideoToolPacks())
            .add(TrendsTools()).add(PublishingTools()).add(AutopilotTools())
            .add(BillingPlugin()).add(ProjectPlugin()).add(NotificationsPlugin()))


def _names(items) -> set[str]:
    return {item.name for item in items}


def _has(slot: str, *names: str):
    """A check that the registry's ``slot`` holds registrations with all of ``names``."""
    return lambda r: set(names) <= _names(getattr(r, slot))


def _catalog_roles(name, plugin, role, *methods):
    """Name each callable the deployment uses so startup reports the missing operation."""
    def has_method(registry, method):
        catalog = next((item for item in registry.tool_catalogs if item.name == name), None)
        return callable(getattr(catalog, method, None))

    return [(f"{role}: {name}.{method}", plugin,
             lambda registry, method=method: has_method(registry, method))
            for method in ("tools", *methods)]


#: The general tool packs' names (tool/catalogs/domain_packs.py): they state when their tools are preloaded.
_GENERAL_PACKS = ("platform.planning", "platform.editing", "platform.web", "platform.browser", "platform.vision",
                  "platform.delivery", "platform.automation", "platform.image", "platform.skill_admin")

def _has_inbox_handlers(registry):
    from agent.extensions.inbox import BindInput, ClaimBoundary, NewInput, SubmissionChanged, TurnResult, VoiceInput
    required = {VoiceInput: "assistant.voice", NewInput: "assistant.link", BindInput: "assistant.review_baseline",
                ClaimBoundary: "assistant.steering", SubmissionChanged: "assistant.task_submission",
                TurnResult: "assistant.task_result"}
    return len(registry.inbox_handlers.get(VoiceInput, ())) == 1 and all(
        any(h.name == name for h in registry.inbox_handlers.get(event, ())) for event, name in required.items()
    )


def _has_recovery_scanners(registry):
    from agent.extensions.contracts import RecoveryPhase
    phases = registry.recovery_groups
    return (any(h.name == "resource_leases_held" for h in phases.get(RecoveryPhase.BEFORE_DRIVER, ()))
            and {"assistant_results_recovered", "assistant_controls_recovered", "resource_commands_recovered",
                 "assistant_permissions_recovered", "assistant_events_projected"}
            <= {h.name for h in phases.get(RecoveryPhase.BEFORE_INBOX_WAKE, ())})


#: What the product cannot run without: (what it is, the plugin that registers it, the check).
#: Each is checked by name, so a plugin that stops registering one of its roles is caught even
#: when another plugin fills the same slot.
REQUIRED = (
    ("the model meter that admits every model call by credit and meters it", "billing",
     lambda r: r.model_meter is not None),
    ("completion reward evidence for committed file cards", "billing", lambda r: r.file_delivery is not None),
    ("the recovery of delivered image charges", "billing", _has("recovery_hooks", "billing.image_settlements")),
    ("the answer gate for priced plan confirmations", "billing", _has("answer_gates", "billing.plan_quote")),
    ("the Task hold check", "assistant", _has("hold_checks", "assistant.scheduling")),
    ("the transaction handlers for accepted inputs, claimed submissions and terminal results", "assistant",
     _has_inbox_handlers),
    ("the resource lease and before-wake recovery scanners", "assistant", _has_recovery_scanners),
    ("the tool stages for Task holds, turn budgets and deadlines", "assistant",
     lambda r: (_has("tool_guards", "assistant.scheduling", "assistant.budget")(r)
                and _has("tool_admissions", "assistant.budget")(r)
                and _has("tool_wrappers", "assistant.budget.deadline")(r))),
    ("the sandbox file and process execution space", "sandbox", lambda r: r.execution_space is not None),
    ("the desktop resource fence around tool bodies", "sandbox", _has("tool_wrappers", "sandbox.resource_scope")),
    ("the outcome classifier for the assistant's refusals", "assistant", _has("outcome_classifiers", "assistant")),
    ("the assistant session kind (owner only, not deletable, its own agent)", "assistant",
     lambda r: callable(getattr(r.session_kinds.get("assistant"), "authorize_tool", None))),
    ("the transient memory output rule (memory text is never saved as history)", "memory.cleanup",
     _has("transient_outputs", "memory.transient_reads")),
    ("the memory isolation of sessions that must not see a person's context", "memory.cleanup",
     _has("context_isolations", "memory.isolation")),
    ("the extraction receipt written with each Inbox settlement", "memory.cleanup",
     _has("settlement_participants", "memory.extraction_receipt")),
    ("the forget card's continuation (memory_forget)", "memory.cleanup",
     lambda r: "memory_forget" in r.question_continuations),
    ("the turn observer that records trajectories", "trajectory", lambda r: r.recorder is not NULL_RECORDER),
    ("the call wrapper that records model calls and tool bodies", "trajectory",
     lambda r: r.call_wrapper is not NULL_CALL_WRAPPER),
    ("the run timing port", "trajectory", lambda r: r.timing is not None),
    ("the cron_create confirmation for scheduled tasks", "tool.builtin", lambda r: "cron_create" in r.question_continuations),
    *_catalog_roles("builtin", "tool.builtin", "the built-in tool catalogue", "patch_targets"),
    # Without these an answered assistant card resumes by a direct run and its turn
    # closes with ASSISTANT_INPUT_REQUIRED, a Task resume is never claimed, a stop
    # leaves the report run open, and people get no notice of waiting cards,
    # approvals or finished runs; nothing else says so.
    ("the Task run participant (resume claims, takeover, release and continuation lookup)", "assistant",
     lambda r: any(item.name == "assistant.control" for item, _read in r.continuation_readers())),
    ("the report stop of the assistant's main session", "assistant",
     _has("run_participants", "assistant.report_stop")),
    ("the assistant's part in durable questions (bound Task questions, kept decisions, resume through the Inbox)",
     "assistant", _has("question_interactions", "assistant.requests")),
    ("the assistant's durable permission requests", "assistant",
     _has("approval_interactions", "assistant.permission_requests")),
    ("the server price on a video generation review", "video", _has("question_interactions", "video.review_quote")),
    ("the notices of waiting cards", "notifications", _has("question_interactions", "notifications.questions")),
    ("the notices of waiting approvals", "notifications", _has("approval_interactions", "notifications.approvals")),
    ("the notices of finished runs", "notifications", _has("run_participants", "notifications.runs")),
    ("the plan review continuation (plan_exit)", "assistant", lambda r: "plan_exit" in r.question_continuations),
    ("the assistant's answer interpreters (Task setup, placement, confirmation)", "assistant",
     _has("answer_interpreters", "assistant.task_setup", "assistant.placement", "assistant.confirmation")),
    ("the placement answer's new project name", "assistant", _has("answer_extras", "placement_project_name")),
    ("the agent an applied plan decision chooses", "assistant", lambda r: any(item.name == "assistant.plans"
                   and callable(getattr(item, "validate_request", None))
                   and callable(getattr(item, "revision_fragment", None)) for item in r.agent_choices)),
    ("the follow-through reminders", "assistant", _has("follow_throughs", "assistant.follow_through")),
    ("the account settings section of the user's own chats", "assistant",
     _has("prompt_sections", "assistant.account_settings")),
    ("the birth record of an isolated session", "assistant", _has("session_creations", "assistant.isolation_birth")),
    ("the proposal repair and Task recovery tool restrictions", "assistant",
     _has("tool_restrictions", "assistant.review_repair", "assistant.task_recovery")),
    ("the account identity next-step suggestions keep to", "assistant", _has("auxiliary_contexts", "assistant.identity")),
    ("the reasons a reply may be marked unhelpful", "assistant", lambda r: bool(r.reaction_reasons)),
    ("the desktop takeover card's answer", "tool.products", _has("answer_interpreters", "desktop_takeover")),
    ("the video model switch card", "video", lambda r: "video_model_switch" in r.card_kinds),
    ("the media template save card", "light.prompt", lambda r: "media_template_save" in r.card_kinds),
    ("the example pick card", "light.prompt", lambda r: "light_example_pick" in r.card_kinds),
    ("user-selected Skill instructions", "tool.builtin", _has("history_projections", "skill.selected")),
    *_catalog_roles("skill", "tool.builtin", "the step's Skill directory",
                    "scope", "listing", "from_snapshot", "deferred_description"),
    *_catalog_roles("mcp", "tool.builtin", "the step's MCP directory",
                    "discover", "resource_tool", "resource_subject"),
    *_catalog_roles("light", "light.prompt", "the guided production tools and workflow",
                    "turn_workflow", "fallback_workflow", "session_title", "use_asset_references"),
    ("the assistant tool catalogue", "assistant", _has("tool_catalogs", "assistant")),
    *_catalog_roles("image", "image", "the image tool catalogue", "check_batch", "batch_guidance"),
    ("the paid image effect reconciler", "image", lambda r: "image_gen" in r.effect_reconcilers),
    *_catalog_roles("trends", "trends", "the trends tools"),
    *_catalog_roles("publish", "publish", "the publishing tools"),
    *_catalog_roles("publish.douyin", "publish", "the Douyin publishing tools"),
    *_catalog_roles("autopilot", "autopilot", "the marketing automation tools"),
    *_catalog_roles("video", "video", "the video tool catalogue", "activity_reader"),
    ("the owned deliverable asset lookup", "platform.tool_packs",
     lambda r: any(item.name == "platform.delivery" and callable(getattr(item, "deliverable_asset_ids", None))
                   for item in r.tool_packs)),
    ("the product-form persona", "light.prompt", _has("prompt_sections", "light.persona")),
    ("the owner's project brief", "project", _has("prompt_sections", "project.brief")),
    ("the general tool packs' preload declarations", "platform.tool_packs", _has("tool_packs", *_GENERAL_PACKS)),
    ("the video tool pack's preload declaration", "video", _has("tool_packs", "video")),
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
