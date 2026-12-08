"""Validate a registration before it enters the registry."""
from __future__ import annotations

from dataclasses import dataclass
from types import MemberDescriptorType
from typing import Any, Callable

from . import contracts


# ---------------------------------------------------------------------------
# What each registration must provide (checked when it is registered)
# ---------------------------------------------------------------------------


class IncompleteRegistration(TypeError):
    """A registered object lacks what its interface requires, or defines a hook without its partner."""


#: The functions this module's Protocols define: an object that only inherits one does not implement it.
_PROTOCOL_STUBS = frozenset(
    value for protocol in vars(contracts).values()
    if isinstance(protocol, type) and getattr(protocol, "_is_protocol", False) and protocol.__module__ == contracts.__name__
    for value in vars(protocol).values() if callable(value))
_ABSENT = object()


def _member(item, name: str) -> Any:
    """``item``'s own or inherited attribute ``name``, read without running a property; ``_ABSENT`` when absent."""
    own = getattr(item, "__dict__", None)
    if isinstance(own, dict) and name in own:
        return own[name]
    for klass in type(item).__mro__:
        if name in vars(klass):
            return vars(klass)[name]
    return _ABSENT


def _implements(item, name: str) -> bool:
    """Whether ``item`` implements the method ``name`` (a Protocol's own stub does not count)."""
    value = _member(item, name)
    if isinstance(value, (staticmethod, classmethod)):
        value = value.__func__
    return value is not _ABSENT and value is not None and value not in _PROTOCOL_STUBS


@dataclass(frozen=True, slots=True)
class _Interface:
    """The required and optional members of one kind of registration."""

    protocol: str
    #: Members that must exist: a value, a property or a method.
    attributes: tuple[str, ...] = ()
    #: Methods that must be implemented.
    methods: tuple[str, ...] = ()
    #: Members the kernel looks up only when they are there.
    optional: tuple[str, ...] = ()
    #: ``(optional method, what it needs, why)``: halves of a pair the kernel calls without checking for the other.
    pairs: tuple[tuple[str, tuple[str, ...], str], ...] = ()


_STAGE_OPTIONAL = ("propagates",)

#: Every registration's interface, by the name its ``add_*``/``set_*`` method uses in messages.
_INTERFACES: dict[str, _Interface] = {
    "plugin": _Interface("Plugin", ("name",), ("register",), optional=(
        "mount", "startup", "start_background", "stop_background", "background_services", "shutdown"), pairs=(
        ("stop_background", ("background_services",), "the names it may return are checked at startup"),)),
    "turn observer": _Interface("Recorder", methods=(
        "record", "record_stream", "emit", "emit_control", "enabled", "current", "bind", "new_identity",
        "parse_identity", "saved_identity", "markers", "session_identity", "activity_identity",
        "mark_recording_in_tx", "paused_in_tx", "baseline_candidate_in_tx", "capture_asset_ids_in_tx",
        "context_of", "attach", "context_for_tool", "public_value", "tool_schema", "requested_tool_schema",
        "timestamp")),
    "call wrapper": _Interface("CallWrapper", methods=(
        "begin_model_call", "chunk_blocks", "capture_billing", "bind_model_billing", "active_request",
        "note_model_attempt", "media_capture", "note_tool_request", "pending_tool_request", "begin_tool_body",
        "tool_body", "running_tool_body", "retain_full_output", "retained_output")),
    "timing port": _Interface("TimingPort", methods=("start_run", "finish_run", "start_dependency")),
    "recovery hook": _Interface("RecoveryHook", ("name",), ("recover",)),
    "prompt section": _Interface("PromptSection", ("name", "order"), ("render",), optional=("required",)),
    # A catalog's optional members are looked up on the catalogs that have them,
    # never by name: the position before another catalog's tool
    # (agent.extensions.catalog_tools), the turn's workflow and title
    # (agent/tools/catalogue_sources.py), a scoped catalog's step binding
    # (agent/tools/resolution.py) and the rest (agent/tools/, agent/hooks.py).
    "tool catalog": _Interface("ToolCatalog", ("name",), ("tools",), optional=(
        "check_batch", "batch_guidance", "insert_before", "turn_workflow", "fallback_workflow", "session_title",
        "use_asset_references", "tool_ids", "scope", "bind", "deferred_description", "resource_tool",
        "activity_reader"), pairs=(
        ("bind", ("tool_ids", "scope"), "the kernel binds the tools it names in the scope it returns"),)),
    "tool pack": _Interface("ToolPack", ("name", "capability"), ("tools", "admit", "before_call"),
                            optional=("withholds", "intent_packs", "resident_candidates", "deliverable_asset_ids")),
    "tool guard": _Interface("ToolGuard", ("name",), ("check",), optional=_STAGE_OPTIONAL),
    "tool admission": _Interface("ToolAdmission", ("name",), ("admit",), optional=_STAGE_OPTIONAL),
    "tool wrapper": _Interface("ToolWrapper", ("name", "order"), ("wrap",), optional=_STAGE_OPTIONAL),
    "question continuation": _Interface("ContinuationHandler", ("kind",), ("apply_locked",),
                                        optional=("tools", "asked")),
    "answer interpreter": _Interface("AnswerInterpreter", ("name", "order"), ("interpret_locked",)),
    "card kind": _Interface("question.cards.CardKind", ("kind", "voice_label", "apply")),
    "execution space": _Interface("agent.execution_space.ExecutionSpace", ("name",), ("files", "processes"),
                                  optional=("kind",)),
    "context provider": _Interface("ContextProvider", ("name", "failure", "time_limit"), ("open_run",),
                                   optional=("claimed",)),
    "context isolation": _Interface("ContextIsolation", ("name", "withheld"), ("isolated",)),
    "transient output": _Interface("TransientOutput", ("name", "tool_ids"), ("operation", "guard")),
    "history projection": _Interface("HistoryProjection", ("name",), ("project", "needs_refresh"),
                                     optional=("request_needs_refresh",)),
    "inbox handler": _Interface("InboxSubscription", ("name",), ("apply_locked",)),
    "model meter": _Interface("ModelMeter", ("name",), ("start", "long_context_cutoff")),
    "answer gate": _Interface("AnswerGate", ("name",), ("check", "accepted_locked")),
    "outcome classifier": _Interface("OutcomeClassifier", ("name",), ("classify",)),
    "hold check": _Interface("HoldCheck", ("name",), ("held_locked", "require_locked", "held", "require"),
                             optional=("claim_kinds",)),
    "run participant": _Interface("RunParticipant", ("name",), optional=(
        "reserved_locked", "recovered_locked", "released_locked", "cancel_requested_locked", "finished",
        "read_continuation", "claim_kinds")),
    "agent choice": _Interface("AgentChoice", ("name",), ("agent_for_turn",),
                               optional=("validate_request", "revision_fragment")),
    "chat router": _Interface("ChatRouter", ("name",), ("route",)),
    "follow-through": _Interface("FollowThrough", ("name",), ("reminder",)),
    "question interaction": _Interface("QuestionInteraction", ("name",), optional=(
        "bind_locked", "waiting_locked", "deadline_changed", "changed_locked", "check_read", "visible", "take_reply",
        "owns_reply_locked", "resolved_locked", "detachable", "finish_detached_locked", "superseded_locked",
        "invalidated_locked", "verify_locked", "apply_failed_locked", "applied_locked", "resumes_through_inbox",
        "queue_resume_locked"), pairs=(
        ("verify_locked", ("applied_locked", "apply_failed_locked"),
         "a decision it verified is settled through them once the row applies or fails to"),
        ("detachable", ("finish_detached_locked",), "the kernel applies a detached row it keeps through it"),
        ("resumes_through_inbox", ("queue_resume_locked",), "the kernel queues the answered turn's resume through it"),
    )),
    "answer extra": _Interface("AnswerExtra", ("name",), ("check", "prepare", "same", "continuation")),
    "approval interaction": _Interface("ApprovalInteraction", ("name",), optional=(
        "register", "waiting", "resolved", "take_reply", "refuse_reply", "consume", "application_failed", "close"),
        pairs=(("register", ("consume",), "a request it binds waits on consume for its decision"),)),
    "session kind": _Interface("SessionKindPolicy", (
        "kind", "bound_agent", "owner_only", "defaults", "deletable", "forkable", "fixed_project", "uses_sandbox",
        "auto_title", "turn_budget", "rolling_summary", "protects_current_input", "interruption_note_opens_turn",
        "reserved_tools", "summary_instructions"), (
        "refusal", "agent_definition", "open_turn_budget", "system_prompt", "interruption_marker", "step_view",
        "view_tools",
        "view_fragments", "project_history", "guard_history_part", "request_built", "request_context",
        "model_request_context", "single_candidate", "ends_turn", "select_turn_locked", "claimed_locked",
        "message_finished_locked"), optional=("authorize_tool", "authorize_input_reference")),
    "session creation": _Interface("SessionCreation", ("name",), ("created_locked",)),
    "tool restriction": _Interface("ToolRestriction", ("name",), ("state", "admits", "admits_call", "instruction",
                                                                  "refusal")),
    "auxiliary context": _Interface("AuxiliaryContext", ("name",), ("suggestions",)),
    "effect adapter": _Interface("EffectAdapter", ("name", "owner_acknowledgeable", "can_reconcile_without_handle"),
                                 optional=("reconcile", "validate_locked")),
    "model adapter": _Interface("agent.model.adapter.ModelAdapter", ("channel",), ("stream",)),
    "file delivery": _Interface("FileDelivery", methods=("record_locked",)),
    "settlement participant": _Interface("SettlementParticipant", ("name",), ("settled_locked",)),
}


def _label(item) -> str:
    for attribute in ("name", "kind"):
        value = _member(item, attribute)
        if isinstance(value, MemberDescriptorType):  # a slotted dataclass field
            value = getattr(item, attribute, None)
        if isinstance(value, str):
            return value
    return type(item).__name__


def _checked(item, what: str):
    """``item``, or IncompleteRegistration naming what its interface (``_INTERFACES[what]``) lacks."""
    interface = _INTERFACES[what]
    missing = [name for name in interface.attributes if _member(item, name) is _ABSENT]
    missing += [name for name in interface.methods if not _implements(item, name)]
    if missing:
        raise IncompleteRegistration(
            f"{what} {_label(item)!r} lacks {', '.join(missing)}: {interface.protocol} requires "
            f"{', '.join((*interface.attributes, *interface.methods))} (agent.extensions.contracts)")
    for method, partners, why in interface.pairs:
        absent = [name for name in partners if not _implements(item, name)]
        if _implements(item, method) and absent:
            raise IncompleteRegistration(
                f"{what} {_label(item)!r} defines {method} without {', '.join(absent)}: {why}")
    if "propagates" in interface.optional:
        kinds = getattr(item, "propagates", ())
        if not isinstance(kinds, (tuple, list, frozenset, set)) or not all(
                isinstance(kind, type) and issubclass(kind, BaseException) for kind in kinds):
            raise IncompleteRegistration(f"{what} {_label(item)!r}: propagates must list exception types")
    if "background_services" in interface.optional and _implements(item, "stop_background"):
        names = getattr(item, "background_services", ())
        if not isinstance(names, (tuple, list, frozenset, set)) or not all(isinstance(name, str) for name in names):
            raise IncompleteRegistration(f"{what} {_label(item)!r}: background_services must list names")
    if "claim_kinds" in interface.optional:
        kinds = getattr(item, "claim_kinds", frozenset())
        if not isinstance(kinds, (tuple, list, frozenset, set)) or not all(
                isinstance(kind, tuple) and len(kind) == 2 and all(isinstance(part, str) for part in kind)
                for kind in kinds):
            raise IncompleteRegistration(f"{what} {_label(item)!r}: claim_kinds must list (plugin, kind) pairs")
    return item


def _background_services(plugin) -> frozenset[str]:
    return frozenset(getattr(plugin, "background_services", ()) or ())


def _defining(items, method: str) -> list[tuple[Any, Callable]]:
    """``(item, bound method)`` for the items that implement ``method`` (a Protocol's own stub does not count)."""
    found = []
    for item in items:
        hook = getattr(item, method, None)
        if hook is not None and getattr(hook, "__func__", None) not in _PROTOCOL_STUBS:
            found.append((item, hook))
    return found
