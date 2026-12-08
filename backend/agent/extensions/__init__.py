"""Kernel extension points and the registry an entry point builds.

The contracts are described in ``docs/kernel-refactor/plugin-interfaces.md``.
The kernel defines every interface here and never imports a plugin: an entry
point (``main.py``) builds one ``KernelExtensions``, lets each plugin register
into it, and installs it for the process. Without an installed registry the
accessor returns an empty one whose ports do nothing, so the kernel runs with
no plugin at all.
"""

from .contracts import (
    AdmissionReceiptCheck, AnswerExtra, AnswerGate, AnswerInterpreter,
    AnsweredQuestion, ApprovalInteraction, ApprovalResolved, ApprovalWaiting, AuxiliaryContext, CONTEXT_FAILURES, ChatRoute, ChatRouter, ChatStep,
    CONTEXT_FAILURE_RAISE, CONTEXT_FAILURE_SKIP, CONTEXT_FAILURE_STATUS, CallWrapper, Claim,
    ContextRun, ContextSource, ContextStep, ContextTurn, ContinuationHandler,
    Contribution, FULL_HISTORY, HoldCheck, HoldPoint, KindStep,
    Meter, ModelCall, ModelMeter, Outcome, PLAIN_SESSION_KIND,
    PROMPT_ORDER_PROJECT_BRIEF, PlainSessionKind, Plugin, PromptRequest, PromptSection,
    QuestionInteraction, REFUSALS, ReadScope, ReasoningProfile, RecordedDecision, Recorder, RecordingIdentity,
    RecoveryHook, Refusal, RollingSummary, RunContinuation, RunFinished, RunParticipant, SessionCreation, SessionDefaults,
    SessionKindPolicy, SessionStepPolicy, SessionTransactionPolicy, Settlement,
    SettlementParticipant, StepRefused, StoppedReply, TimingPort, ToolBody,
    ToolCall, ToolCatalog, ToolHook, ToolPack, TransientText,
    TurnBudget, TurnHook, TurnInputRefused, TurnObserver, UnhandledClaim,
    VerifiesAdmissionReceipt, current_turn_budget,
)
from .defaults import NULL_CALL_WRAPPER, NULL_RECORDER, _NullCallWrapper
from .validation import IncompleteRegistration, _INTERFACES
from .registry import (
    KERNEL_CONTINUATIONS, KernelExtensions, KernelExtensionsNotInstalled, _UNINSTALLED, extensions,
    install, require_installed, use,
)
from .tools import (
    STOPS_TOOL_CALL, admit_pack_tools, admit_tool_call, before_tool_call, catalog_tools, check_before_call,
    claim_staged_call, pack_tools, plugin_state,
    run_tool_call, set_plugin_state, spending_tools, staged_tool_call, stops_tool_call, tool_restrictions,
)
from .context import (
    claim_context, close_context_runs, context_isolated, context_read_scope, context_step_finished, gather_context,
    guard_transient_part, history_needs_refresh, long_context_cutoff, model_adapter, open_context_runs,
    prefetch_context, project_history, render_prompt_sections, settle_participants_locked,
    start_model_meter, transient_operation, withheld_tools,
)
from .interactions import (
    accept_answer_locked, answer_extras, answer_interpreters, approval_application_failed,
    bind_question_locked, card_kinds, check_answer_gates,
    check_question_read, close_approval, consume_approval, continuation_asked_from,
    decision_failed_locked, decisions_applied_locked, detached_keeper, inbox_resumer,
    question_changed_locked, question_continuation, question_deadline_changed,
    question_invalidated_locked, question_reply_owned_locked, question_resolved_locked,
    question_superseded_locked, question_visible, question_waiting_locked, read_run_continuation,
    refuse_approval_reply, register_approval, run_cancel_requested_locked,
    run_recovered_locked, run_released_locked, run_reserved_locked, take_approval_reply,
    take_question_reply, verify_decisions_locked,
)
from .runs import (
    chat_route, choose_agent, effect_adapters, follow_through_reminder, handled_claim_kinds, hold_locked, hold_of,
    observe, outcome_of,
    refusal_of, refused, require_handled_claims, require_unheld, require_unheld_locked,
    run_recovery_hooks, run_stopping,
)
from .spaces import (
    execution_space_refusal, finish_execution_space, open_execution_space, prepare_execution_space,
    release_execution_space, transfer_assets,
)
from .sessions import (
    agent_session_kind, evidence_kinds, guard_history_part, owner_only_kinds, reaction_reasons,
    reserved_agents, reserved_tools, session_created_locked, session_kind, suggestion_context,
)
