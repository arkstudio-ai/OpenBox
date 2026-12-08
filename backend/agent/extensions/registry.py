"""Process-wide plugin registration, installation and lifecycle."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Mapping

from core.log import create_logger
from .contracts import (
    AgentChoice, AnswerExtra, AnswerGate, AnswerInterpreter, ApprovalInteraction, AuxiliaryContext, ChatRouter,
    CONTEXT_FAILURES, CallWrapper, ContextIsolation, ContextProvider, ContinuationHandler, EffectAdapter, FileDelivery,
    FollowThrough, HistoryProjection, HoldCheck, ModelMeter, OutcomeClassifier, PlainSessionKind,
    InboxSubscription, Plugin, PromptSection, QuestionInteraction, Recorder, RecoveryHook, RecoveryPhase, RunParticipant,
    SessionCreation, SessionKindPolicy, Settlement, SettlementParticipant, TimingPort, ToolAdmission,
    ToolCatalog, ToolGuard, ToolPack, ToolRestriction, ToolWrapper, TransientOutput,
)
from .defaults import NULL_CALL_WRAPPER, NULL_RECORDER
from .validation import (
    _INTERFACES, IncompleteRegistration, _background_services, _checked, _defining, _implements, _label, _member,
)

log = create_logger("agent.extensions")


# ---------------------------------------------------------------------------
# Dispatchers and their failure policies
# ---------------------------------------------------------------------------

#: What a dispatcher does when a registration it calls raises. Rendered, with
#: every dispatcher, into docs/kernel-refactor/plugin-interfaces.md
#: (backend/scripts/kernel_docs.py).
FAILURES = {
    "propagate": "异常原样到调用方，不吞、不换类型；`_locked` 的随调用方事务回滚",
    "open": "记日志，跳过出错的这一个，其余照常，当作它没有意见",
    "closed": "记日志，按拒绝或收窄处理（失败即关闭）",
    "declared": "每个注册自己声明（上下文提供者的 `failure`、提示段的 `required`、插件加入时的 `required`）",
}


@dataclass(frozen=True, slots=True)
class Dispatcher:
    """One call point that calls registered plugins, and what it does when one raises."""

    module: str
    name: str
    failure: str
    line: int
    summary: str


#: Every dispatcher, by qualified name (agent.extensions.<module>.<name>).
DISPATCHERS: dict[str, Dispatcher] = {}


def dispatcher(failure: str):
    """Declare a function as a dispatcher with ``failure`` (a key of ``FAILURES``) as its policy.

    The declaration describes the body, which implements the policy itself;
    tests/unit/test_kernel_structure.py requires one on every function of this
    package that reads the registry.
    """
    if failure not in FAILURES:
        raise ValueError(f"unknown failure policy {failure!r}; one of {', '.join(FAILURES)}")

    def declare(function):
        doc = (function.__doc__ or "").strip().splitlines()
        DISPATCHERS[f"{function.__module__}.{function.__qualname__}"] = Dispatcher(
            function.__module__, function.__qualname__, failure, function.__code__.co_firstlineno,
            doc[0] if doc else "")
        function.failure = failure
        return function
    return declare


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Registration:
    """One thing a plugin registered: the registry slot, its name there and the optional methods it implements."""

    plugin: str
    slot: str
    name: str
    members: tuple[str, ...] = ()

    def describe(self) -> str:
        with_members = f" with {', '.join(self.members)}" if self.members else ""
        return f"{self.slot} {self.name!r}{with_members} ({self.plugin})"


#: Slots that are not registrations.
_NOT_SLOTS = frozenset({"plugins", "required_plugins", "registrations", "_sealed"})
#: Singleton slots and the value that means "none registered".
_EMPTY_SLOTS = {"recorder": NULL_RECORDER, "call_wrapper": NULL_CALL_WRAPPER, "timing": None,
                "execution_space": None, "model_meter": None, "file_delivery": None,
                "chat_router": None}
#: Slots whose interface (validation._INTERFACES) is not named by the slot in the singular.
_SLOT_INTERFACES = {"recorder": "turn observer", "timing": "timing port", "follow_throughs": "follow-through",
                    "recovery_groups": "recovery hook", "reaction_reasons": None, "evidence_kinds": None,
                    "question_tools": None, "spending_tools": None}
#: Slots that hold names (a frozenset of strings), each name one registration.
_NAME_SLOTS = frozenset({"reaction_reasons", "evidence_kinds", "question_tools"})


def _slot_interface(slot: str) -> str | None:
    return _SLOT_INTERFACES[slot] if slot in _SLOT_INTERFACES else slot.replace("_", " ").removesuffix("s")


def _entry(slot: str, name: str, item) -> tuple[str, str, tuple[str, ...]]:
    """``(slot, name, optional methods item implements)``."""
    what = _slot_interface(slot)
    optional = _INTERFACES[what].optional if what else ()
    return slot, name, tuple(member for member in optional
                             if _implements(item, member) and callable(getattr(item, member, None)))


@dataclass
class KernelExtensions:
    """Everything registered for one process; built at startup, sealed once installed.

    Every ``add_*`` and ``set_*`` checks the object against its interface
    (``_INTERFACES``): the members it requires, and both halves of each pair of
    hooks the kernel calls without checking for the other. A gap raises
    IncompleteRegistration, naming the plugin, so startup fails instead of the
    first call that needs the missing member.
    """

    recorder: Recorder = field(default=NULL_RECORDER)
    call_wrapper: CallWrapper = field(default=NULL_CALL_WRAPPER)
    timing: TimingPort | None = None
    prompt_sections: tuple[PromptSection, ...] = ()
    tool_catalogs: tuple[ToolCatalog, ...] = ()
    tool_packs: tuple[ToolPack, ...] = ()
    recovery_hooks: tuple[RecoveryHook, ...] = ()
    tool_guards: tuple[ToolGuard, ...] = ()
    tool_admissions: tuple[ToolAdmission, ...] = ()
    #: Outermost first (sorted by ``order`` at registration).
    tool_wrappers: tuple[ToolWrapper, ...] = ()
    question_continuations: Mapping[str, ContinuationHandler] = field(default_factory=dict)
    #: Sorted by ``order`` at registration.
    answer_interpreters: tuple[AnswerInterpreter, ...] = ()
    #: ``question.cards.CardKind`` by kind.
    card_kinds: Mapping[str, Any] = field(default_factory=dict)
    #: ``agent.execution_space.ExecutionSpace``; None means every call uses ``ctx.sandbox``.
    execution_space: Any = None
    context_providers: tuple[ContextProvider, ...] = ()
    context_isolations: tuple[ContextIsolation, ...] = ()
    transient_outputs: tuple[TransientOutput, ...] = ()
    history_projections: tuple[HistoryProjection, ...] = ()
    settlement_participants: tuple[SettlementParticipant, ...] = ()
    #: None: model calls are neither admitted by credit nor metered.
    model_meter: ModelMeter | None = None
    file_delivery: FileDelivery | None = None
    answer_gates: tuple[AnswerGate, ...] = ()
    outcome_classifiers: tuple[OutcomeClassifier, ...] = ()
    hold_checks: tuple[HoldCheck, ...] = ()
    #: The driver's reservation hooks and the question runtime's run ends (one interface).
    run_participants: tuple[RunParticipant, ...] = ()
    agent_choices: tuple[AgentChoice, ...] = ()
    #: None: every conversation stays on the product chat route.
    chat_router: ChatRouter | None = None
    follow_throughs: tuple[FollowThrough, ...] = ()
    question_interactions: tuple[QuestionInteraction, ...] = ()
    answer_extras: tuple[AnswerExtra, ...] = ()
    approval_interactions: tuple[ApprovalInteraction, ...] = ()
    #: ``SessionKindPolicy`` by ``Session.kind``; an unregistered kind is ``PLAIN_SESSION_KIND``.
    session_kinds: Mapping[str, SessionKindPolicy] = field(default_factory=dict)
    session_creations: tuple[SessionCreation, ...] = ()
    tool_restrictions: tuple[ToolRestriction, ...] = ()
    auxiliary_contexts: tuple[AuxiliaryContext, ...] = ()
    #: Why a person may say a reply was not helpful ("down" reactions); none without a plugin.
    reaction_reasons: frozenset[str] = frozenset()
    #: Agent event kinds a product appends as evidence only: no projection is built from them
    #: (session/event_fold.py keeps the kernel's own).
    evidence_kinds: frozenset[str] = frozenset()
    #: Tools whose own call may file an ordinary question (it resumes as ``question``).
    question_tools: frozenset[str] = frozenset()
    #: ``(actions, the action a call that names none means)`` by tool: the calls that spend credits.
    spending_tools: Mapping[str, tuple[frozenset[str], str | None]] = field(default_factory=dict)
    plugins: tuple[Plugin, ...] = ()
    #: Plugins added with ``required=True``: the product cannot run without them.
    required_plugins: frozenset[str] = frozenset()
    #: What each plugin registered, in registration order (``add`` records it).
    registrations: tuple[Registration, ...] = ()
    _sealed: bool = field(default=False, repr=False)

    # Non-default phases of the existing recovery and Inbox registration points.
    # Keep the two original default buckets as public dataclass constructor fields.
    recovery_groups: dict[RecoveryPhase, tuple[RecoveryHook, ...]] = field(default_factory=dict)
    inbox_handlers: dict[type, tuple[InboxSubscription, ...]] = field(default_factory=dict)

    #: ``EffectAdapter`` by the ``adapter`` name its effects are prepared with.
    effect_adapters: Mapping[str, EffectAdapter[Any, Any]] = field(default_factory=dict)
    #: ``agent.model.adapter.ModelAdapter`` by ``ModelProfile.channel``; a channel
    #: registered here replaces the built-in adapter of that name.
    model_adapters: Mapping[str, Any] = field(default_factory=dict)

    def add_model_adapter(self, channel: str, adapter: Any) -> None:
        """Send the requests of every model whose profile names ``channel`` through ``adapter``."""
        self._open()
        if channel in self.model_adapters:
            raise ValueError(f"model adapter already registered: {channel}")
        _checked(adapter, "model adapter")
        self.model_adapters = {**self.model_adapters, channel: adapter}

    def add_effect_adapter(self, adapter: EffectAdapter[Any, Any]) -> None:
        """Bind an adapter before a worker can prepare, dispatch or reconcile its effects."""
        self._open()
        _checked(adapter, "effect adapter")
        name = adapter.name
        # The ledger's bound on ExternalEffect.adapter.
        if not isinstance(name, str) or not 1 <= len(name) <= 64:
            raise IncompleteRegistration(f"effect adapter name {name!r} is not 1..64 characters")
        for flag in ("owner_acknowledgeable", "can_reconcile_without_handle"):
            if not isinstance(getattr(adapter, flag), bool):
                raise IncompleteRegistration(f"effect adapter {name!r}: {flag} must be True or False")
        if name in self.effect_adapters:
            raise ValueError(f"external-effect adapter already registered: {name}")
        self.effect_adapters = {**self.effect_adapters, name: adapter}

    def _open(self) -> None:
        if self._sealed:
            raise RuntimeError("kernel extensions are registered only at startup")

    def add(self, plugin: Plugin, *, required: bool = False) -> "KernelExtensions":
        """Let ``plugin`` register, and record what it registered.

        ``required``: the product cannot run without this plugin. Everything it
        registers is then required (``required_registrations``, listed in
        docs/kernel-refactor/plugin-interfaces.md), and its ``startup`` failing
        stops startup instead of being logged.
        """
        self._open()
        _checked(plugin, "plugin")
        if any(existing.name == plugin.name for existing in self.plugins):
            raise ValueError(f"plugin {plugin.name!r} is already registered")
        taken = self.background_services() & _background_services(plugin)
        if taken:
            raise ValueError(f"plugin {plugin.name!r} declares background services another plugin declares: "
                             + ", ".join(sorted(taken)))
        before = set(self._registered())
        try:
            plugin.register(self)
        except IncompleteRegistration as error:
            raise IncompleteRegistration(f"plugin {plugin.name!r}: {error}") from None
        self.registrations = (*self.registrations, *(
            Registration(plugin.name, *entry) for entry in self._registered() if entry not in before))
        self.plugins = (*self.plugins, plugin)
        if required:
            self.required_plugins = self.required_plugins | {plugin.name}
        return self

    def _registered(self) -> list[tuple[str, str, tuple[str, ...]]]:
        """``_entry`` of everything registered so far, in slot and registration order."""
        found = []
        for slot in self.__dataclass_fields__:
            if slot in _NOT_SLOTS:
                continue
            value = getattr(self, slot)
            if slot in _EMPTY_SLOTS:
                if value is not _EMPTY_SLOTS[slot]:
                    found.append(_entry(slot, _label(value), value))
            elif slot in _NAME_SLOTS:
                found += [_entry(slot, name, name) for name in sorted(value)]
            elif slot in ("recovery_groups", "inbox_handlers"):
                found += [_entry(slot, f"{getattr(key, 'name', None) or getattr(key, '__name__', key)}: {_label(item)}",
                                 item) for key, items in value.items() for item in items]
            elif isinstance(value, Mapping):
                found += [_entry(slot, str(key), item) for key, item in value.items()]
            else:
                found += [_entry(slot, _label(item), item) for item in value]
        return found

    def required_registrations(self) -> tuple[Registration, ...]:
        """Everything a required plugin registered."""
        return tuple(item for item in self.registrations if item.plugin in self.required_plugins)

    def missing_required(self) -> list[str]:
        """Each required registration no longer in the registry, and each required plugin with no part at all.

        A plugin whose only part is its lifecycle (assets/plugin.py) registers
        nothing and still counts.
        """
        present = set(self._registered())
        gaps = [item.describe() for item in self.required_registrations()
                if (item.slot, item.name, item.members) not in present]
        taking_part = {item.plugin for item in self.registrations} | {
            plugin.name for plugin in self.plugins if lifecycle_hooks(plugin)}
        gaps += [f"anything from the required plugin {name!r}" for name in sorted(self.required_plugins - taking_part)]
        return gaps

    def set_recorder(self, recorder: Recorder) -> None:
        self._open()
        if self.recorder is not NULL_RECORDER:
            raise ValueError("one turn observer is supported this round")
        self.recorder = _checked(recorder, "turn observer")

    def set_call_wrapper(self, wrapper: CallWrapper) -> None:
        self._open()
        if self.call_wrapper is not NULL_CALL_WRAPPER:
            raise ValueError("one call wrapper is supported this round")
        self.call_wrapper = _checked(wrapper, "call wrapper")

    def set_timing(self, timing: TimingPort) -> None:
        self._open()
        if self.timing is not None:
            raise ValueError("one timing port is supported")
        self.timing = _checked(timing, "timing port")

    def add_recovery_hook(self, hook: RecoveryHook, *, phase: RecoveryPhase = RecoveryPhase.BEFORE_EFFECTS) -> None:
        self._open()
        phase = RecoveryPhase(phase)
        # Names are unique across the phases: recovery reports count by name.
        hook = _unique((*self.recovery_hooks, *(item for hooks in self.recovery_groups.values() for item in hooks)),
                       hook, "recovery hook")
        if phase == RecoveryPhase.BEFORE_EFFECTS:
            self.recovery_hooks = (*self.recovery_hooks, hook)
        else:
            hooks = self.recovery_groups.get(phase, ())
            self.recovery_groups = {**self.recovery_groups, phase: (*hooks, hook)}

    def add_prompt_section(self, section: PromptSection) -> None:
        self._open()
        self.prompt_sections = (*self.prompt_sections, _unique(self.prompt_sections, section, "prompt section"))

    def add_tool_catalog(self, catalog: ToolCatalog) -> None:
        self._open()
        self.tool_catalogs = (*self.tool_catalogs, _unique(self.tool_catalogs, catalog, "tool catalog"))

    def add_tool_pack(self, pack: ToolPack) -> None:
        self._open()
        _checked(pack, "tool pack")
        if any(existing.name == pack.name for existing in self.tool_packs):
            raise ValueError(f"tool pack {pack.name!r} is already registered")
        self.tool_packs = (*self.tool_packs, pack)

    def add_tool_guard(self, guard: ToolGuard) -> None:
        self._open()
        self.tool_guards = (*self.tool_guards, _unique(self.tool_guards, guard, "tool guard"))

    def add_tool_admission(self, admission: ToolAdmission) -> None:
        self._open()
        self.tool_admissions = (*self.tool_admissions, _unique(self.tool_admissions, admission, "tool admission"))

    def add_tool_wrapper(self, wrapper: ToolWrapper) -> None:
        self._open()
        added = (*self.tool_wrappers, _unique(self.tool_wrappers, wrapper, "tool wrapper"))
        self.tool_wrappers = tuple(sorted(added, key=lambda item: item.order))  # stable: ties keep registration

    def add_question_continuation(self, handler: ContinuationHandler) -> None:
        self._open()
        _checked(handler, "question continuation")
        if handler.kind in self.question_continuations or handler.kind in KERNEL_CONTINUATIONS:
            raise ValueError(f"question continuation {handler.kind!r} is already registered")
        tools = getattr(handler, "tools", frozenset())
        if not isinstance(tools, (tuple, list, frozenset, set)) or not all(isinstance(tool, str) for tool in tools):
            raise IncompleteRegistration(f"question continuation {handler.kind!r}: tools must list tool ids")
        for other in self.question_continuations.values():
            if set(tools) & set(getattr(other, "tools", ())):
                raise ValueError(f"question continuation {handler.kind!r} names a tool {other.kind!r} names")
        if set(tools) & self.question_tools:
            raise ValueError(f"question continuation {handler.kind!r} names a registered question tool")
        self.question_continuations = {**self.question_continuations, handler.kind: handler}

    def add_question_tools(self, tools) -> None:
        """Tools of this product whose own call may file an ordinary question (a card, a confirmation).

        Its answer resumes as ``question``. ``question.ask`` refuses a question
        filed from any other tool's call, unless a registered continuation
        names that tool in its ``tools``.
        """
        self._open()
        tools = frozenset(tools)
        if not all(isinstance(tool, str) and 1 <= len(tool) <= 128 for tool in tools):
            raise IncompleteRegistration(f"question tools must be tool ids: {sorted(map(repr, tools))}")
        taken = tools & (self.question_tools | {tool for handler in self.question_continuations.values()
                                                for tool in getattr(handler, "tools", ())})
        if taken:
            raise ValueError(f"question tools already registered: {', '.join(sorted(taken))}")
        self.question_tools = self.question_tools | tools

    def add_spending_tool(self, tool: str, actions, *, default_action: str | None = None) -> None:
        """Calls of ``tool`` whose ``action`` is one of ``actions`` spend credits.

        ``default_action`` is what a call that names no action does. A skipped
        or expired card stands against these calls until the person says
        something new (question/skip_gate.py).
        """
        self._open()
        actions = frozenset(actions)
        if (not isinstance(tool, str) or not tool or not actions
                or not all(isinstance(action, str) and action for action in actions)
                or default_action is not None and not isinstance(default_action, str)):
            raise IncompleteRegistration(f"spending tool {tool!r} must name its paying actions")
        if tool in self.spending_tools:
            raise ValueError(f"spending tool already registered: {tool}")
        self.spending_tools = {**self.spending_tools, tool: (actions, default_action)}

    def add_answer_interpreter(self, interpreter: AnswerInterpreter) -> None:
        self._open()
        added = (*self.answer_interpreters, _unique(self.answer_interpreters, interpreter, "answer interpreter"))
        self.answer_interpreters = tuple(sorted(added, key=lambda item: item.order))

    def add_card_kind(self, card: Any) -> None:
        self._open()
        _checked(card, "card kind")
        if card.kind in self.card_kinds:
            raise ValueError(f"card kind {card.kind!r} is already registered")
        self.card_kinds = {**self.card_kinds, card.kind: card}

    def set_execution_space(self, space: Any) -> None:
        self._open()
        if self.execution_space is not None:
            raise ValueError("one execution space is supported")
        self.execution_space = _checked(space, "execution space")

    def add_context_provider(self, provider: ContextProvider) -> None:
        self._open()
        _checked(provider, "context provider")
        if provider.failure not in CONTEXT_FAILURES:
            raise ValueError(f"context provider {provider.name!r} declares an unknown failure policy")
        self.context_providers = (*self.context_providers,
                                  _unique(self.context_providers, provider, "context provider"))

    def add_context_isolation(self, isolation: ContextIsolation) -> None:
        self._open()
        self.context_isolations = (*self.context_isolations,
                                   _unique(self.context_isolations, isolation, "context isolation"))

    def add_transient_output(self, declaration: TransientOutput) -> None:
        self._open()
        self.transient_outputs = (*self.transient_outputs,
                                  _unique(self.transient_outputs, declaration, "transient output"))

    def add_history_projection(self, projection: HistoryProjection) -> None:
        self._open()
        self.history_projections = (*self.history_projections,
                                    _unique(self.history_projections, projection, "history projection"))

    def add_inbox_handler(self, transition: type, handler: InboxSubscription) -> None:
        self._open()
        if not callable(getattr(handler, "apply_locked", None)):
            raise IncompleteRegistration(f"inbox handler {getattr(handler, 'name', None)!r} needs an async callback")
        if transition is Settlement:
            raise IncompleteRegistration(f"inbox handler {handler.name!r}: settlement participants "
                                         "register with add_settlement_participant")
        from .inbox import VoiceInput

        handlers = self.inbox_handlers.get(transition, ())
        handler = _unique(handlers, handler, "inbox handler")
        if transition is VoiceInput and handlers:
            # bind_voice_locked needs exactly one verifier; refuse the second at startup, not on a recording.
            raise ValueError(f"voice input has one recording verifier, {_label(handlers[0])!r}; "
                             f"{handler.name!r} cannot be another")
        self.inbox_handlers = {**self.inbox_handlers, transition: (*handlers, handler)}

    def add_settlement_participant(self, participant: SettlementParticipant) -> None:
        """Register a participant in Inbox settlement (the only entry point for ``Settlement``)."""
        self._open()
        _checked(participant, "settlement participant")
        subscription = InboxSubscription(participant.name, participant.settled_locked)
        _unique(self.settlement_participants, subscription, "inbox handler")
        self.settlement_participants = (*self.settlement_participants, participant)

    def set_file_delivery(self, delivery: FileDelivery) -> None:
        self._open()
        if self.file_delivery is not None:
            raise IncompleteRegistration("file delivery participant already registered")
        self.file_delivery = _checked(delivery, "file delivery")

    def set_model_meter(self, meter: ModelMeter) -> None:
        self._open()
        if self.model_meter is not None:
            raise ValueError("one model meter is supported")
        self.model_meter = _checked(meter, "model meter")

    def add_answer_gate(self, gate: AnswerGate) -> None:
        self._open()
        self.answer_gates = (*self.answer_gates, _unique(self.answer_gates, gate, "answer gate"))

    def add_outcome_classifier(self, classifier: OutcomeClassifier) -> None:
        self._open()
        self.outcome_classifiers = (*self.outcome_classifiers,
                                    _unique(self.outcome_classifiers, classifier, "outcome classifier"))

    def add_hold_check(self, check: HoldCheck) -> None:
        self._open()
        self.hold_checks = (*self.hold_checks, _unique(self.hold_checks, check, "hold check"))

    def add_run_participant(self, participant: RunParticipant) -> None:
        self._open()
        self.run_participants = (*self.run_participants,
                                 _unique(self.run_participants, participant, "run participant"))

    def continuation_readers(self) -> list[tuple[RunParticipant, Callable]]:
        return _defining(self.run_participants, "read_continuation")

    def add_agent_choice(self, choice: AgentChoice) -> None:
        self._open()
        self.agent_choices = (*self.agent_choices, _unique(self.agent_choices, choice, "agent choice"))

    def set_chat_router(self, router: ChatRouter) -> None:
        self._open()
        if self.chat_router is not None:
            raise ValueError("one chat router is supported")
        self.chat_router = _checked(router, "chat router")

    def add_follow_through(self, policy: FollowThrough) -> None:
        self._open()
        self.follow_throughs = (*self.follow_throughs, _unique(self.follow_throughs, policy, "follow-through"))

    def add_question_interaction(self, interaction: QuestionInteraction) -> None:
        self._open()
        self.question_interactions = (*self.question_interactions,
                                      _unique(self.question_interactions, interaction, "question interaction"))

    def add_answer_extra(self, extra: AnswerExtra) -> None:
        self._open()
        self.answer_extras = (*self.answer_extras, _unique(self.answer_extras, extra, "answer extra"))

    def add_approval_interaction(self, interaction: ApprovalInteraction) -> None:
        self._open()
        self.approval_interactions = (*self.approval_interactions,
                                      _unique(self.approval_interactions, interaction, "approval interaction"))

    def add_session_kind(self, policy: SessionKindPolicy) -> None:
        self._open()
        _checked(policy, "session kind")
        if policy.turn_budget and _member(policy, "open_turn_budget") is vars(PlainSessionKind)["open_turn_budget"]:
            raise IncompleteRegistration(f"session kind {policy.kind!r} sets turn_budget without its own "
                                         "open_turn_budget: its runs would open no budget")
        if policy.kind in self.session_kinds:
            raise ValueError(f"session kind {policy.kind!r} is already registered")
        bound = policy.bound_agent
        if bound is not None and any(other.bound_agent == bound for other in self.session_kinds.values()):
            raise ValueError(f"agent {bound!r} is already bound to another session kind")
        self.session_kinds = {**self.session_kinds, policy.kind: policy}

    def add_session_creation(self, participant: SessionCreation) -> None:
        self._open()
        self.session_creations = (*self.session_creations,
                                  _unique(self.session_creations, participant, "session creation"))

    def add_tool_restriction(self, restriction: ToolRestriction) -> None:
        self._open()
        self.tool_restrictions = (*self.tool_restrictions,
                                  _unique(self.tool_restrictions, restriction, "tool restriction"))

    def add_auxiliary_context(self, context: AuxiliaryContext) -> None:
        self._open()
        self.auxiliary_contexts = (*self.auxiliary_contexts,
                                   _unique(self.auxiliary_contexts, context, "auxiliary context"))

    def add_reaction_reasons(self, reasons) -> None:
        self._open()
        self.reaction_reasons = self.reaction_reasons | frozenset(reasons)

    def add_evidence_kinds(self, kinds) -> None:
        """Agent event kinds this product appends as evidence only, before any session is read.

        The event fold skips them; one it meets unregistered is refused unless the
        event says it may be skipped (session/event_fold.py).
        """
        self._open()
        kinds = frozenset(kinds)
        for kind in kinds:
            # The append limit (append_agent_event_locked) and a dotted product prefix.
            if not isinstance(kind, str) or not 1 <= len(kind) <= 48 or "." not in kind:
                raise IncompleteRegistration(f"evidence kind {kind!r} is not a dotted name of 1..48 characters")
        taken = kinds & self.evidence_kinds
        if taken:
            raise ValueError(f"evidence kinds already registered: {', '.join(sorted(taken))}")
        self.evidence_kinds = self.evidence_kinds | kinds

    def seal(self) -> None:
        self._sealed = True

    def background_services(self) -> frozenset[str]:
        """Every name a plugin declared for a background stop operation (``Plugin.background_services``)."""
        return frozenset(name for plugin in self.plugins for name in _background_services(plugin))

    @dispatcher("propagate")
    def mount(self, app) -> None:
        """Let plugins add their routes, at the position the entry point calls this."""
        for plugin in self.plugins:
            mount = getattr(plugin, "mount", None)
            if mount is not None:
                mount(app)

    @dispatcher("declared")
    async def startup(self, app) -> None:
        """Each plugin's ``startup``, in registration order.

        A required plugin's failure reaches the caller and stops startup; an
        optional one's is logged and the rest go on.
        """
        for plugin in self.plugins:
            await _lifecycle(plugin, "startup", app, propagate=plugin.name in self.required_plugins)

    @dispatcher("open")
    async def start_background(self, app) -> None:
        """Plugins' background workers, after the kernel's own background services started.

        One that fails to start is logged and the rest go on.
        """
        for plugin in self.plugins:
            await _lifecycle(plugin, "start_background", app)

    @dispatcher("open")
    def stop_background(self, app, *, reserved: frozenset[str] = frozenset()) -> dict[str, Any]:
        """Plugins' named stop operations, for the entry point to run alongside its own.

        ``reserved`` are the entry point's own names. A plugin whose
        ``stop_background`` fails is logged and the others still stop. A name
        the plugin did not declare, or one already taken, is logged and kept
        as ``<plugin>.<name>``, so every operation still runs and none replaces
        another.
        """
        stops: dict[str, Any] = {}
        for plugin in self.plugins:
            stop = getattr(plugin, "stop_background", None)
            if stop is None:
                continue
            try:
                operations = dict(stop(app))
            except Exception:
                log.exception("Plugin background stop not collected plugin=%s", plugin.name)
                continue
            declared = _background_services(plugin)
            for name, operation in operations.items():
                if name not in declared or name in stops or name in reserved:
                    log.error("Plugin background stop renamed plugin=%s name=%s", plugin.name, name)
                    name = f"{plugin.name}.{name}"
                stops[name] = operation
        return stops

    @dispatcher("open")
    async def shutdown(self, app) -> None:
        """Each plugin's ``shutdown``, in reverse registration order; one that fails is logged and the rest go on."""
        for plugin in reversed(self.plugins):
            await _lifecycle(plugin, "shutdown", app)


#: ``Plugin``'s optional hooks, in the order the entry point's lifespan reaches them.
LIFECYCLE_HOOKS = ("mount", "startup", "start_background", "stop_background", "shutdown")


def lifecycle_hooks(plugin) -> tuple[str, ...]:
    """The lifecycle hooks ``plugin`` defines."""
    return tuple(hook for hook in LIFECYCLE_HOOKS if getattr(plugin, hook, None) is not None)


#: Continuation kinds the kernel applies itself (question/continuation.py).
KERNEL_CONTINUATIONS = frozenset({"question", "plan_enter"})


async def _lifecycle(plugin, hook: str, app, *, propagate: bool = False) -> None:
    """Run one plugin's lifecycle hook; its failure is logged and, unless ``propagate``, never stops another's."""
    call = getattr(plugin, hook, None)
    if call is None:
        return
    try:
        await call(app)
    except Exception:
        log.exception("Plugin %s failed plugin=%s", hook, plugin.name)
        if propagate:
            raise


def _unique(registered, item, what: str):
    _checked(item, what)
    if any(existing.name == item.name for existing in registered):
        raise ValueError(f"{what} {item.name!r} is already registered")
    return item


#: A kernel without plugins, installed on purpose (``install(None)``: tests, benchmarks).
_EMPTY = KernelExtensions(_sealed=True)
#: What a process sees before its entry point installed anything. It answers
#: lookups like the empty registry, so observing code (recording, timing) stays
#: a no-op in tools and scripts, but ``require_installed`` refuses it.
_UNINSTALLED = KernelExtensions(_sealed=True)
#: The registry the entry point installed; one slot, nothing appends to it.
_installed: KernelExtensions = _UNINSTALLED


class KernelExtensionsNotInstalled(RuntimeError):
    """Kernel work that depends on the deployment's plugins ran before any were installed."""


def extensions() -> KernelExtensions:
    return _installed


def require_installed(what: str) -> KernelExtensions:
    """The installed registry; raises when this process never installed one.

    Called where running on no registry would silently drop what the
    deployment's plugins enforce: an agent turn, a model call (credit
    admission and metering), run continuation lookup, registering the built-in tools. ``install(None)``
    installs a deliberately empty kernel, which passes.
    """
    if _installed is _UNINSTALLED:
        raise KernelExtensionsNotInstalled(
            f"{what} needs the kernel extensions, and this process installed none. Install them "
            "at startup with agent.extensions.install(...) and the deployment's list "
            "(backend/kernel_plugins.py), or install(None) for a kernel without plugins.")
    return _installed


def install(registry: KernelExtensions | None) -> KernelExtensions:
    """Install ``registry`` for the process (None installs the empty one); returns the previous one."""
    global _installed
    previous = _installed
    registry = registry if registry is not None else _EMPTY
    registry.seal()
    _installed = registry
    return previous


@contextmanager
def use(registry: KernelExtensions | None) -> Iterator[KernelExtensions]:
    """Run a block with ``registry`` installed (tests and benchmarks)."""
    previous = install(registry)
    try:
        yield extensions()
    finally:
        install(previous)
