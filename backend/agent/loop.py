"""Agent loop: the core orchestration engine.

``run_loop`` is a small driver over named phases that share one ``_Run``
state object: ``_open_run`` and ``_start_run`` take ownership of the run and
set it up; ``_run_steps`` takes one step at a time: ``_claim_step_inputs``
returns its inputs, ``_REQUEST_PHASES`` plan its ``_StepRequest`` (resolve
agent and tools, build context and system prompt, size the request),
``_dispatch_step`` returns its ``_ProviderStep`` (freeze the request, call the
provider) and ``_settle_step`` settles and persists it and returns how the
turn goes on; ``_close_turn_budget`` and ``_finalize_run`` settle the
turn; ``_close_run`` releases what the run holds whichever way it ended.

The mechanisms the phases use live in their own kernel modules: the history
projection (``message_projection``) and per-request additions
(``request_messages``), the image window, request freezing
(``provider_request``), the retry loops (``provider_retry``), token
accounting, the permission decision (``tool_permission``), the turn-state
rules (``turn_state``) and the run's durable boundaries (``run_boundaries``).
For the original split, see 4bb0d546:docs/kernel-refactor/core-split.md.
"""
import asyncio
import copy
import functools
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agent.model.native_tool_search import NativeCapabilityKey, OpenAINativePlan

_background_tasks: set[asyncio.Task] = set()  # prevent GC of fire-and-forget tasks

from agent.agent import get_agent, AgentDef
from agent.caching import session_cache_key
from agent.context.compaction import get_model_context_limit  # noqa: F401 - tests patch it on the loop
from agent.context.pressure import (
    CANDIDATE_COMPACT,
    CANDIDATE_EXHAUSTED,
    CANDIDATE_PRUNED,
    COMPACTION_EXHAUSTED,
    COMPACTION_NEXT_STEP,
    ContextPressure,
    _find_pending_compaction,
    roll_history,
)
from agent.context.stall import CONTEXT_STALLED_MESSAGE, ContextStallDetector
from agent.extensions import KindStep, agent_session_kind, context_isolated, session_kind
from agent.execution_space import request_context_capture
from agent.hooks import ToolHooks
from agent.input_origin import is_plain_greeting
from agent.tools.permission import _get_permission_rules, _get_platform_guard_rules
from agent.context.token_accounting import current_context_usage, step_token_usage
from agent.turn_state import (  # noqa: F401 - re-exported for callers and tests
    ABORTED_TOOL_ERROR,
    MessageScan,
    _part_as_dict,
    has_live_tool_calls,
    is_compaction_control,
    is_orphaned_interrupted_tool,
    resolve_agent_name,
    scan_messages,
    should_terminate,
    turn_input,
)
from agent.context.image_window import (  # noqa: F401 - re-exported for callers and tests
    MAX_DURABLE_IMAGES,
    MAX_TRANSIENT_IMAGES,
    _cap_images,
    _fit_inline_image,
    _image_ref_for_part,
    resolve_images,
)
from agent.session_title import _ensure_title, _generate_title_with_llm  # noqa: F401 - re-exported
from agent.timing import (
    measured_run, measured_span as latency_measured_span, phase as latency_phase,
    bind_run as bind_latency_run, span as latency_span,
)
from agent.processor import StepOutcome, StepResult, StreamAttemptParts, process_step
from agent.structured_output import (
    SYSTEM_PROMPT as STRUCTURED_OUTPUT_SYSTEM_PROMPT,
    TOOL_NAME as STRUCTURED_OUTPUT_TOOL,
    create_structured_output_tool,
    requested_schema,
)
from agent.tools.resolution import resolve_step_tools
from project.workspace import workdir_for_session
from agent.model.llm import (
    ensure_fc_id,  # noqa: F401 - re-exported
    model_profile,
    provider_tool_binding,
    stream_llm,
)
from agent.tools.payload_report import log_step_tool_payload, measure_step_tool_payload
from agent.tools.runtime import (
    StepToolBinding,
    assemble_tool_runtime,
    effective_exposure_mode,
    enforce_serialized_payload_limits,
)
from agent.tools.exposure_signals import collect_exposure_signals
from agent.tools.exposure import continuation_ids, preferred_editor_id
from agent.tools.step_catalogue import StepCatalogue, StepToolScope, TurnToolState
from agent.tools.prompt_visibility import StepToolPrompt
from agent.tools.provider_binding import bind_native_tool_search
from agent.model.retry import PROVIDER_RETRY_POLICY, RetryPolicy
from agent.context.history import to_llm_messages as _to_llm_messages
from agent.model.request import (  # noqa: F401 - re-exported for callers and tests
    MAX_PROVIDER_PREFIX_REBUILDS,
    FrozenProviderAttempt,
    _acknowledge_dispatched_todo_notices,
    can_reuse_after_admission,
    _prepare_checkpointed_provider_attempt,
)
from agent.extensions import (
    HoldPoint, Outcome, StepRefused, StoppedReply, TransientText, choose_agent, follow_through_reminder, hold_of,
    outcome_of, VerifiesAdmissionReceipt, read_run_continuation, refused, require_installed,
)
from agent.model.provider_retry import run_provider_attempts
from agent.model.tool_payload import FrozenProviderTools
from agent.context.request_messages import (  # noqa: F401 - re-exported for callers and tests
    MAX_STEPS_PROMPT,
    RequestAdditions,
    _REQUEST_ORIGINS,
    _accepted_time_prefixes,
    _append_runtime_reminder,
    _append_step_instructions,
    _insert_todo_notice_snapshot,
    _insert_todo_notices,
    _insert_todo_pacing,
    _legacy_tool_aliases,
    _prepend_to_user,
    _recent_exchange,
    _resolve_history_tool_names,
    _visible_text,
    _wire_by_canonical,
)
from agent.run_boundaries import (  # noqa: F401 - re-exported for callers and tests
    close_dangling_tool_parts,
    record_step_changes,
    _close_failed_provider_step,
    _finish_step_gateway,
    _preserve_failed_run,
    _publish_session_status,
    _settle_run_status,
)
from bus import bus
from bus.events import (
    SESSION_STATUS, SESSION_ERROR, SESSION_UPDATED,
    SESSION_FINALIZING, MESSAGE_CREATED, MESSAGE_TEXT_DELTA,
)
from db.read_memo import ReadMemo, reading as reading_memo
from models.message import (
    SessionStatus, MessageWithParts, ReasoningPart, TextPart, ToolPartData, ToolStatus,
    StepStartPart, RetryPart,
)
from session.session import (
    get_session, update_session,
    create_assistant_message, update_message_info, save_part, get_messages,
)
from snapshot import snapshot
from tool.framework.tool import ToolContext, ToolInfo, ToolResult
from core.device_locale import DeviceLocale, for_turn as device_locale_for_turn
from core.identifier import ascending
from core.log import create_logger

log = create_logger("agent.loop")

class _CandidateCompaction(Exception):
    """Sizing queued compaction before admitting an ordinary model request."""


async def _run_provider_attempts(
    attempt,
    on_retry,
    *,
    policy: RetryPolicy = PROVIDER_RETRY_POLICY,
    sleep=asyncio.sleep,
    abort: asyncio.Event | None = None,
    before_attempt=None,
):
    """Retry one *persisted* Assistant step without creating retry ghosts.

    ``run_loop`` creates the Assistant Message and its ``step-start`` before
    entering this helper.  Every transport retry therefore belongs to that
    same logical step.  The previous outer-loop retry recreated the Message on
    every pre-stream 429/503, leaving a row containing only ``step-start`` for
    each attempt and eventually publishing idle over an open transcript.

    ``on_retry`` is the durable/UI checkpoint: callers append a ``RetryPart``
    and publish the retry status before sleeping.  The final failed attempt is
    returned to the caller so it can close the one Assistant Message honestly.

    The loop itself is ``agent.model.provider_retry.run_provider_attempts``. A
    held Task (``Outcome.ABORT``) ends the attempts as aborted (and sets
    ``abort``); a spent turn budget (``Outcome.END_TURN``) ends them as an
    error. Every other exception propagates.
    """

    def stop_for(exc: Exception) -> StepResult | None:
        outcome = outcome_of(exc)
        if outcome is Outcome.ABORT:
            if abort is not None:
                abort.set()
            return StepResult(outcome=StepOutcome.CONTINUE, finish_reason="aborted")
        if outcome is Outcome.END_TURN:
            return StepResult(outcome=StepOutcome.ERROR, error=str(exc))
        return None

    return await run_provider_attempts(
        attempt,
        on_retry,
        policy=policy,
        sleep=sleep,
        abort=abort,
        before_attempt=before_attempt,
        stop_for=stop_for,
    )


# The registry already folds config into every agent it hands out, so this is
# re-exported only for callers (and tests) that layer overrides by hand.
from agent.agent import apply_agent_overrides  # noqa: E402,F401


class _StepFlow(Enum):
    """What a step phase asks of the step loop; a phase returns None to go on."""

    CONTINUE = "continue"   # start the next step
    BREAK = "break"         # the turn is over


@dataclass(slots=True)
class _ProviderStep:
    """One dispatched step: its Assistant message and step start, request attempts and result."""

    step_start: StepStartPart | None = None
    assistant_info: object = None  # the step's Assistant MessageInfo
    runtime_prepared: bool = False  # the session directory and snapshot, before the first tool
    attempts: int = 0
    budget_attempts: int = 0
    retries: int = 0
    frozen: FrozenProviderAttempt | None = None
    admitted: bool = False
    compact: bool = False
    error: dict | None = None
    started_at: float = 0.0
    result: StepResult | None = None

    def blocked_result(self) -> StepResult | None:
        if self.error is not None:
            return StepResult(outcome=StepOutcome.ERROR, error=self.error["message"])
        if self.compact:
            return StepResult(outcome=StepOutcome.COMPACT, finish_reason="compact")
        return None


@dataclass(slots=True)
class _StepInputs:
    """What ``_claim_step_inputs`` read for one step: the canonical surface and its anchors."""

    model_surface: object
    msgs: list
    compaction_pending: object = None
    scan: object = None
    last_assistant: object = None
    last_finished: object = None  # the last assistant with a finish field


@dataclass(slots=True)
class _StepAgent:
    """The step's agent and model (``_resolve_step_agent``)."""

    name: str | None = None
    definition: "AgentDef | None" = None
    chat_step: object = None  # agent.extensions.ChatStep


@dataclass(slots=True)
class _StepTools:
    """The step's tools: permission hooks, catalogue and provider binding (``_assemble_step_tools``,
    ``_bind_provider_tools``). ``structured`` is the structured-output tool's one-slot mailbox."""

    exposure_mode: str | None = None
    assistant_view: object = None
    hooks: "ToolHooks | None" = None
    device_locale: DeviceLocale | None = None
    catalogue: StepCatalogue | None = None
    provider_tools: Mapping[str, ToolInfo] = field(default_factory=dict)
    binding: StepToolBinding | None = None
    replay_provider_to_canonical: dict[str, str] = field(default_factory=dict)
    current_wire_by_canonical: dict[str, str] = field(default_factory=dict)
    native_plan: "OpenAINativePlan | None" = None
    capability_key: "NativeCapabilityKey | None" = None
    structured: dict | None = None


class _StepRequest:
    """One step's request as planning builds it: the claimed inputs, agent, tools and projected material.

    ``reads`` is the planning's read memo (``_run_steps``); ``prefix`` is the
    sized request prefix the provider attempts and compaction share.
    """

    __slots__ = (
        "inputs", "agent", "tools", "reads", "prefix",
        "contributions", "read_scope_logged", "system", "step_instructions", "workflow_context",
        "refresh_before_dispatch", "single_candidate",
        "todo_notice_snapshot", "llm_messages",
    )

    def __init__(self, inputs: _StepInputs | None = None, reads: ReadMemo | None = None):
        self.inputs = inputs
        self.reads = reads
        self.agent = _StepAgent()
        self.tools = _StepTools()
        self.prefix = None


@dataclass(slots=True)
class _StepReply:
    """The result being settled, from provider completion through ordered commit."""

    finish_reason: str
    structured_complete: bool = False
    guided_complete: bool = False
    coordinated: bool = False
    continue_reply: bool = False


@dataclass(slots=True)
class _RunTrace:
    """The run's trace context and each step's trace, timing, request and attempt count."""

    run: object  # the run's recording context, or None when the run is not recorded
    scope: object = None  # the run trace binding, entered for the run
    step_scope: object = None  # the current step's trace binding
    steps: dict = field(default_factory=dict)  # step -> its trace context
    started: dict = field(default_factory=dict)  # step -> monotonic start
    requests: dict = field(default_factory=dict)  # step -> its last provider request id
    attempts: dict = field(default_factory=dict)  # step -> model attempts so far
    finished: set = field(default_factory=set)  # steps whose step.finished is recorded


@dataclass(slots=True)
class _TurnInputs:
    """What the run's step boundaries have claimed (``_claim_step_inputs``) and learnt about the turn's input."""

    turn_input: object = None  # the input the turn answers (agent.turn_state.turn_input); kept across compactions
    last_user: object = None  # the newest user message, for termination and parent links
    inbox_turn_boundary_closed: bool = False  # the run has consumed its one next-turn item
    undelivered_inputs: tuple = ()  # claimed files a boundary could not deliver yet
    continuation: object = None  # the run's continuation (agent.turn_state.read_run_continuation)
    inbox_accepted_at: dict = field(default_factory=dict)  # Inbox id -> accepted_at
    device_locales: dict = field(default_factory=dict)  # turn input id -> its DeviceLocale


class _Run:
    """The state of one ``run_loop`` call, shared by its phases.

    The lease, budget and cancellation signal span the run. A step's state
    is passed from phase to phase instead: its inputs and request
    (``_StepInputs``, ``_StepRequest``), the dispatched provider step
    (``_ProviderStep``) and the reply being settled (``_StepReply``). The last
    reply's truncation status survives an early exit from the following step
    so final settlement can use it.
    """

    __slots__ = (
        "last_reply_truncated",
        # run_loop's arguments
        "session_id", "user_id", "lease",
        # first set in _open_run
        "lease_context", "ticket",
        "trace",  # _RunTrace: the run's and each step's trace context and timing
        "run_context", "abort", "failed", "completed", "interrupted",
        "run_message_ids", "suggestion_target", "main_budget",
        "ctx",  # the latest step's ToolContext; a failed run clears its plugin state on close
        "budget_context", "context_runs",
        # first set in _start_run
        "session", "kind_policy", "inherited_authority", "run_fence",
        "sandbox_error", "sandbox", "sandbox_directory_prepared",
        "step", "follow_through_nudge", "last_assistant_msg",
        "config", "chat_route", "model_id",
        "inputs",  # _TurnInputs: what the step boundaries claimed for the turn
        "turn_tools",  # agent.tools.step_catalogue.TurnToolState: tool material carried across steps
        "context_stall",
        "pressure",  # agent.context.pressure.ContextPressure: compaction counters and band
        "last_step_info",
        "system_prompt",  # (its inputs, the parts): the system prompt the run's steps share
        # first set in _on_run_error
        "preserved",
    )

    def __init__(self, session_id, user_id, lease):
        self.session_id = session_id
        self.user_id = user_id
        self.lease = lease
        self.last_reply_truncated = False


@measured_run
async def run_loop(
    session_id: str,
    user_id: str = "default",
    *,
    lease=None,
    expected_generation: int | None = None,
) -> MessageWithParts | None:
    """Run the agent loop for a session.

    This is the core orchestration function. It:
    1. Loads messages and applies compaction filtering
    2. Checks termination conditions
    3. Handles compaction on context overflow
    4. Calls LLM with prompt caching and instruction files
    5. Records snapshots at step start/finish
    6. Prunes old tool outputs when done
    """
    from agent.run_fence import LeaseLostError
    from question import runtime as question_runtime
    # Without the deployment's plugins a turn would run with no Task hold, no
    # credit metering and plain session rules, and nothing would say so.
    require_installed("An agent turn")
    r = _Run(session_id, user_id, lease)
    if not await _open_run(r, expected_generation):
        return None
    try:
        # Per-turn context (memory recall) starts as soon as the turn's user
        # message is known, so its routing call overlaps the tool, budget and
        # prompt preparation instead of preceding the provider request. It is
        # opened here, inside the guarded section: a provider that cannot open
        # fails the run, and _close_run releases the lease and the Session as
        # for any other failure.
        from agent.extensions import open_context_runs
        r.context_runs = open_context_runs(r.session_id)
        if not await _start_run(r):
            return None
        request = await _run_steps(r)
        await _close_turn_budget(r)
        return await _finalize_run(r, request)
    except question_runtime.RunRevoked:
        return await _on_run_revoked(r)
    except LeaseLostError as e:
        return await _on_lease_lost(r, e)
    except asyncio.CancelledError:
        await _on_run_cancelled(r)
        raise
    except Exception as e:
        refusal = refused(e)
        if refusal is not None and refusal.outcome is Outcome.FAIL_TURN:
            return await _on_turn_failed(r, refusal)
        return await _on_run_error(r, e)
    finally:
        await _close_run(r)


async def _run_steps(r: _Run) -> "_StepRequest | None":
    """Take steps until one ends the turn; return the last step's request (None if it ended at its claim).

    A step claims its inputs (``_claim_step_inputs``), plans one
    ``_StepRequest`` (``_REQUEST_PHASES``), dispatches it into one
    ``_ProviderStep`` (``_dispatch_step``) and settles the reply
    (``_settle_step``). Planning reads the todo list and the user's
    preferences more than once; until the first provider attempt each is read
    once (``db.read_memo``). The memo is closed when the first attempt starts,
    before any tool runs, so tool bodies, retries and later steps read afresh.
    """
    while True:
        flow, request = await _take_step(r)
        if flow is _StepFlow.BREAK:
            return request


async def _take_step(r: _Run) -> "tuple[_StepFlow | None, _StepRequest | None]":
    """One step through its phases, each of which may end it early."""
    reads = ReadMemo()
    request = None
    try:
        with reading_memo(reads):
            inputs = await _claim_step_inputs(r)
            if isinstance(inputs, _StepFlow):
                return inputs, None
            request = _StepRequest(inputs, reads)
            for phase in _REQUEST_PHASES:
                if (flow := await phase(r, request)) is not None:
                    return flow, request
        provider_step = await _dispatch_step(r, request)
        if isinstance(provider_step, _StepFlow):
            return provider_step, request
        return await _settle_step(r, request, provider_step), request
    finally:
        catalogue = request.tools.catalogue if request is not None else None
        if catalogue is not None and catalogue.activated:
            r.turn_tools.remote_requested = True
        reads.close()


async def _dispatch_step(r: _Run, request: _StepRequest) -> "_ProviderStep | _StepFlow":
    """Open the step's Assistant message (still under the planning's read memo), then run its provider attempts."""
    with reading_memo(request.reads):
        provider_step = await _open_assistant_step(r, request)
    if isinstance(provider_step, _StepFlow):
        return provider_step
    await _run_provider_step(r, request, provider_step)
    return provider_step


async def _settle_step(r: _Run, request: _StepRequest, provider_step: _ProviderStep) -> "_StepFlow | None":
    """Close a failed step, or settle the reply, persist the step and decide whether the turn goes on."""
    if (flow := await _close_failed_step(r, provider_step)) is not None:
        return flow
    reply = await _apply_step_result(r, request, provider_step)
    await _finish_step(r, request, provider_step)
    if (flow := await _record_step_reply(r, request, provider_step, reply)) is not None:
        return flow
    return await _next_step(r, request, provider_step, reply)


async def _open_run(r: _Run, expected_generation: int | None) -> bool:
    """Reserve the lease if needed, start the question run and bind its traces.

    Returns False when there is no executable turn; run_loop then returns None.
    """
    from question import runtime as question_runtime
    if r.lease is None:
        from agent.driver import reserve_run
        from agent.run_fence import DriverBusyError
        if await get_session(r.session_id, user_id=r.user_id) is None:
            return False
        # Direct command/cron/question callers have already committed input.
        # Resolve the same User the model can see: a later SQL User may have
        # been refused while a question was pending and excluded from model
        # context. Binding that User would put the resumed reply in another
        # logical turn. The read repairs nothing: the waiting tail stays as it
        # is until a lease exists.
        from session.request_checkpoint import load_canonical_model_surface

        trigger_surface = await load_canonical_model_surface(r.session_id, user_id=r.user_id)
        trigger = next((message.id for message in reversed(trigger_surface.messages)
                        if message.role == "user" and message.agent != "compaction"), None)
        try:
            r.lease = await reserve_run(r.session_id, r.user_id, trigger_message_id=trigger)
        except DriverBusyError:
            return False
    bind_latency_run(r.lease.run_id)
    r.lease_context = None
    try:
        r.ticket = await question_runtime.start_run(
            r.session_id, r.user_id, expected_generation=expected_generation, driver_lease=r.lease,
        )
    except BaseException:
        await r.lease.preserve_for_recovery()
        raise
    if r.ticket is None:
        # A pending question is not a new executable turn. Preserve its status.
        # Input this generation claimed never reached the model: close it now
        # (not_run, hidden from the model) instead of leaving it claimed forever.
        try:
            from agent.inbox import settle_refused_claims
            await settle_refused_claims(r.lease)
        except BaseException:
            await r.lease.preserve_for_recovery(session_status=None)
            raise
        # The reservation wrote "busy": the session shows its resting status again
        # (waiting on its card, queued to resume, or idle after a Stop).
        resting = await question_runtime.resting_status(r.session_id, r.user_id)
        await r.lease.release(session_status=resting)
        await question_runtime.publish_status(r.session_id, r.user_id, resting)
        return False
    from agent.recording import bind as bind_trace
    try:
        r.trace = _RunTrace(await question_runtime.get_run_trace(r.ticket))
    except BaseException:
        await r.lease.preserve_for_recovery(ending=question_runtime.RunEnd(r.ticket, failed=True))
        raise
    r.trace.scope = bind_trace(r.trace.run)
    r.trace.scope.__enter__()
    # The lease's monitor is the run's only renewal: it aborts the run when
    # the lease is lost or its turn moved on (agent.driver.RunLease.renew).
    r.run_context = question_runtime.current_run.set(r.ticket)
    r.abort = r.lease.abort
    if question_runtime.is_revoked(r.ticket.run_id):
        r.abort.set()
    r.failed = False
    r.completed = False
    r.interrupted = False
    r.run_message_ids = set()
    r.suggestion_target = None
    from agent.extensions import current_turn_budget
    r.main_budget = None
    r.ctx = None
    # This run sees no turn budget until its session kind opens one (_resolve_step_agent),
    # whatever its caller's context holds.
    r.budget_context = current_turn_budget.set(None)
    # The context providers' runs are opened by run_loop, inside its guarded section.
    r.context_runs = ()
    return True


async def _start_run(r: _Run) -> bool:
    """Establish ownership, the Session, the sandbox and the run-wide step state.

    Returns False when the Session is gone (its lease is already settled).
    """
    from agent.run_fence import LeaseLostError
    from agent.driver import bind_current_lease
    from question import runtime as question_runtime
    r.lease_context = bind_current_lease(r.lease)
    r.session = await get_session(r.session_id, user_id=r.user_id)
    if not r.session:
        log.error(f"Session {r.session_id} not found")
        await _settle_run_status(
            r.lease,
            session_id=r.session_id,
            user_id=r.user_id,
            status=SessionStatus.IDLE,
        )
        return False
    # What differs by the session's kind (agent.extensions.SessionKindPolicy).
    r.kind_policy = session_kind(r.session)

    # A Task child never derives its ceiling from its current AgentDef
    # alone.  The immutable descriptor snapshot survives worker takeover,
    # cold resume, Agent switches, and continuable follow-ups.
    from agent.subagent_authority import load_subagent_authority

    r.inherited_authority = await load_subagent_authority(r.session)

    await r.lease.set_phase("running")
    r.run_fence = (r.session_id, r.lease.run_id, r.lease.generation)
    # F2: Load persisted permission rules (once per user)
    try:
        from permission.permission import load_persisted_rules
        await load_persisted_rules(r.user_id)
    except Exception as e:
        log.debug(f"Could not load persisted permissions: {e}")
    # The Session already shows "busy": the admission (question.runtime.start_run)
    # wrote it with the run's turn and published it with the run's generation.

    latency_phase("runtime_acquire")
    from agent.effect_ledger import EffectLedgerError
    from agent.extensions import execution_space_refusal, open_execution_space
    if await hold_of(r.session_id, r.user_id, HoldPoint.RUN_START) is not None:
        r.abort.set()
    r.sandbox_error = None
    try:
        if r.abort.is_set() or not r.kind_policy.uses_sandbox:
            r.sandbox = None
        else:
            r.sandbox = await open_execution_space(r.session_id, r.user_id, run=r.session)
    except Exception as exc:
        r.sandbox = None
        unavailable = execution_space_refusal(exc)
        if unavailable is not None:
            r.sandbox_error = dict(unavailable.evidence)
        # A refused resource preparation (a held control, an unconfirmed
        # preparation) leaves pure conversation available.
        elif isinstance(exc, EffectLedgerError) or refused(exc) is not None:
            r.sandbox_error = {"code": "RESOURCE_PREPARATION_UNAVAILABLE",
                "detail": "桌面控制权已变化，或准备操作结果尚未确认。请检查当前桌面状态后再发起新的执行。"}
        else:
            raise
    # A scoped catalogue remains available during pure conversation. The
    # working directory and snapshots are prepared before actual tools.

    latency_phase("history")
    r.sandbox_directory_prepared = False
    r.step = 0
    # (step, reminder): a reply that promised later work nothing will do gets one more step
    # (assistant/follow_through.py); the reminder follows that reply in the next request only.
    r.follow_through_nudge = None
    r.last_assistant_msg = None
    from core.config import get_config
    r.config = get_config()
    r.inputs = _TurnInputs()

    from agent.extensions import chat_route
    from core.config import PRODUCT_CHAT_MODEL
    # A registered router may keep this conversation on its own route
    # (agent.extensions.ChatRouter); each step resolves its model through it.
    r.chat_route = await chat_route(r.session)
    r.model_id = PRODUCT_CHAT_MODEL if r.chat_route is None else r.chat_route.model_id
    r.turn_tools = TurnToolState()
    r.system_prompt = None
    r.context_stall = ContextStallDetector()
    # Cleanup is scoped to this generation.  A legacy overlapping worker
    # must never mark another generation's pending tool cards as aborted.
    r.run_message_ids = set()
    r.pressure = ContextPressure(r.config.compaction, session_id=r.session_id, user_id=r.user_id,
                                 run_fence=r.run_fence, generation=r.lease.generation)

    r.last_step_info = None  # Persists an explicit aborted boundary between steps.
    from agent.inbox import run_has_claimed_turn
    from db.base import get_db_session

    # The run's starting facts are plain reads; one transaction reads them all.
    async with get_db_session() as db:
        await r.context_stall.restore(db, r.session_id, r.user_id)
        # A logical turn consumes at most one next-turn item. The wake path may
        # already have materialized it; direct regenerate/command triggers also
        # own their turn and therefore must not absorb a queued followup.
        r.inputs.inbox_turn_boundary_closed = await run_has_claimed_turn(r.lease, db=db)
        r.inputs.continuation = await read_run_continuation(db, r.session_id, r.lease.run_id, r.lease.generation)
    return True


def _context_turn(r: _Run, user_message, history):
    """The turn as context providers see it (agent.extensions.ContextTurn)."""
    from agent.extensions import ContextTurn
    return ContextTurn(session=r.session, session_id=r.session_id, user_id=r.user_id, run_id=r.lease.run_id,
                       model_id=r.model_id, user_message=user_message, history=history, config=r.config)


async def _roll_history(r: _Run, request: "_StepRequest | None") -> None:
    """After a settled, answered ordinary turn of a kind that rolls its history, fold old history.

    Runs once the turn's outcome is recorded, so stopping the summary or
    any failure in it never changes that outcome. The summary has its
    own deadline; the user's Stop ends it early. Only a lost lease,
    revocation or cancellation propagates. The summary itself is
    ``agent.context.pressure.roll_history``.
    """
    from agent.run_fence import LeaseLostError
    from agent.extensions import current_turn_budget
    from question import runtime as question_runtime
    try:
        await roll_history(
            r.kind_policy.rolling_summary, session_id=r.session_id, user_id=r.user_id, run_fence=r.run_fence,
            generation=r.lease.generation, model_id=r.model_id,
            prefix=request.prefix if request is not None else None,
            build_messages=functools.partial(_compaction_messages, r, request),
            load_messages=functools.partial(_load_rolling_messages, r),
            abort=r.abort, budget=current_turn_budget, instructions=r.kind_policy.summary_instructions,
        )
    except (question_runtime.RunRevoked, LeaseLostError, asyncio.CancelledError):
        raise
    except Exception:
        log.warning("Rolling summary skipped for session %s", r.session_id, exc_info=True)


async def _load_rolling_messages(r: _Run) -> list:
    """The canonical messages the rolling summary reads."""
    from session.request_checkpoint import load_canonical_model_surface
    surface = await load_canonical_model_surface(r.session_id, user_id=r.user_id, run_fence=r.run_fence)
    return list(surface.messages)


async def _folded_turn_input(r: _Run):
    """The input of a turn whose compaction folded it into the summary, for a later run of the turn.

    The run that compacted keeps the input it resolved before (``turn_input``).
    A run that resumes the turn (a question's answer, recovery) sees only the
    compaction's note: it finds the input by the turn the note belongs to.
    """
    from session.session import turn_opening_message
    opened = await turn_opening_message(r.session_id, r.inputs.last_user.id, user_id=r.user_id)
    if opened is None or opened.role != "user" or is_compaction_control(opened):
        return None
    return opened


async def _claim_step_inputs(r: _Run) -> "_StepInputs | _StepFlow":
    """Fence the step, claim Inbox input and load the canonical surface; stop when the turn is over."""
    from question import runtime as question_runtime
    latency_phase("history")
    try:
        # The run's lease checks itself and the run's turn in one statement
        # (agent.driver.RunLease.assert_current): it fences the step before it
        # can dispatch another model request or tool side effect.
        await question_runtime.assert_current("step")
    except question_runtime.RunRevoked:
        r.abort.set()
    if await hold_of(r.session_id, r.user_id, HoldPoint.STEP) is not None:
        r.abort.set()
    if r.abort.is_set():
        if r.main_budget is not None and r.main_budget.error:
            return _StepFlow.BREAK
        await r.lease.assert_current()
        log.info(f"Session {r.session_id} aborted")
        if r.last_step_info is None:
            # An accepted input may already own a Turn even though no
            # provider step was started. Close its latest consumed
            # input, including steering, within the same logical Turn.
            from agent.driver import get_driver_state
            driver = await get_driver_state(r.session_id)
            if (driver is not None and driver.run_id == r.lease.run_id
                    and driver.generation == r.lease.generation and driver.trigger_message_id):
                from agent.inbox import latest_turn_input_locked
                from db.base import get_db_session
                async with get_db_session() as db:
                    parent_id = await latest_turn_input_locked(db, session_id=r.session_id,
                        user_id=r.user_id, trigger_message_id=driver.trigger_message_id)
                r.last_step_info = await create_assistant_message(
                    r.session_id, parent_id or driver.trigger_message_id, agent=r.session.agent,
                    model_id=r.model_id, user_id=r.user_id, run_fence=r.run_fence)
                r.run_message_ids.add(r.last_step_info.id)
        if r.last_step_info and r.last_step_info.finish in (None, "unknown", "tool_calls", "tool-calls"):
            r.last_step_info.finish = "aborted"
            await update_message_info(
                r.last_step_info,
                user_id=r.user_id,
                run_fence=r.run_fence,
            )
        return _StepFlow.BREAK

    # Inbox materialization is the step boundary: claim, Message,
    # FileParts, lifecycle evidence and Driver trigger all commit under
    # this exact fence before context is read or another model/tool is
    # dispatched. Only the first boundary may consume one next-turn;
    # every boundary drains bounded next-step input first. A later
    # boundary's file that cannot be delivered yet stays claimed and is
    # retried at the next one (agent.inbox.deliver_step_inputs).
    from agent.inbox import claim_inbox_boundary, deliver_step_inputs

    opens_turn = not r.inputs.inbox_turn_boundary_closed
    batch = await claim_inbox_boundary(r.lease, step=max(r.step + 1, 1), include_next_turn=opens_turn)
    r.inputs.inbox_turn_boundary_closed = True
    r.inputs.undelivered_inputs = await deliver_step_inputs(
        r.lease, batch, opens_turn=opens_turn, retry=r.inputs.undelivered_inputs)

    # Agent context is built only from one canonical Event prefix. First
    # seed a legacy Session, conservatively close an older interrupted tail
    # without touching this exact run, and anchor this run's trigger; the
    # read after it writes nothing.
    from session.request_checkpoint import load_canonical_model_surface
    from session.tail_repair import repair_canonical_tail

    await repair_canonical_tail(r.session_id, user_id=r.user_id, run_fence=r.run_fence)
    model_surface = await load_canonical_model_surface(
        r.session_id,
        user_id=r.user_id,
        run_fence=r.run_fence,
    )
    inputs = _StepInputs(model_surface, list(model_surface.messages))
    if not inputs.msgs:
        return _StepFlow.BREAK

    # Resolve the conversational turn before building the request prefix.
    # A compaction marker is control input, not an Agent/model choice.
    inputs.compaction_pending = _find_pending_compaction(inputs.msgs)
    # Refresh anchors before deciding whether the next request fits.
    # Cached anchors lagged a step, skipped checks on a new run, and
    # could keep triggering on pre-compaction usage after replacement.
    inputs.scan = scan_messages(inputs.msgs)
    r.inputs.last_user, inputs.last_assistant, inputs.last_finished = (
        inputs.scan.last_user, inputs.scan.last_assistant, inputs.scan.last_finished,
    )
    if inputs.compaction_pending:
        r.inputs.last_user = next((msg for msg in reversed(inputs.msgs)
                          if msg.role == "user" and msg.agent != "compaction"), r.inputs.last_user)
    if not r.inputs.last_user:
        return _StepFlow.BREAK
    r.inputs.turn_input = (turn_input(inputs.msgs, r.inputs.turn_input) or await _folded_turn_input(r)
                           or r.inputs.last_user)

    # A reply that promised later work nothing will do was just given one more step.
    follow_through_due = r.follow_through_nudge is not None and r.follow_through_nudge[0] == r.step
    if (not inputs.compaction_pending and not (r.inputs.continuation is not None and r.last_step_info is None)
            and not follow_through_due and should_terminate(inputs.last_assistant, r.inputs.last_user)):
        # Todo state is presentation, not a scheduler. An already
        # finished turn must not trigger another model/summary call.
        if getattr(inputs.last_assistant, "error", None) is None:
            r.last_assistant_msg = inputs.last_assistant
        return _StepFlow.BREAK
    # A routed conversation's step model depends on the step's agent, so its
    # prefetch starts once _resolve_step_agent has resolved it.
    if r.context_runs and r.chat_route is None:
        from agent.extensions import prefetch_context
        prefetch_context(r.context_runs, _context_turn(r, r.inputs.turn_input, inputs.msgs))
    return inputs


async def _stop_before_provider(r: _Run, *, agent: str, model: str, code: str, message: str) -> _StepFlow:
    """Give refusals before a provider call their own fenced, balanced terminal step."""
    r.failed = True
    info = await create_assistant_message(
        r.session_id, r.inputs.last_user.id, agent=agent, model_id=model, user_id=r.user_id, run_fence=r.run_fence,
        step_start=StepStartPart(id=ascending("part"), step=r.step, session_id=r.session_id, message_id=""),
    )
    r.last_step_info = info
    r.run_message_ids.add(info.id)
    error = await _close_failed_provider_step(
        info, session_id=r.session_id, user_id=r.user_id, run_fence=r.run_fence, step=r.step,
        start_snapshot=None, duration=0, code=code, message=message,
    )
    bus.publish(SESSION_ERROR, {"userId": r.user_id, "sessionId": r.session_id,
                                "generation": r.lease.generation, "error": error})
    r.last_assistant_msg = info
    return _StepFlow.BREAK


MAX_RUN_STEPS = 200


async def routed_step(route, session, user_message, history):
    """The step ``_resolve_step_agent`` resolves for ``user_message`` on a routed conversation, asked before the run.

    ``memory.recall_ahead`` starts a turn's recall early with this step's
    model; the run adopts that recall only when its own step has the same one.
    """
    agent_name = await choose_agent(session, user_message.id) or resolve_agent_name(
        user_message, session, is_child=bool(getattr(session, "parent_id", None)))
    pending = _find_pending_compaction(history)
    return route.step(user_message, agent_model=get_agent(agent_name).model,
                      compaction=pending[0] if pending else None)


async def _resolve_step_agent(r: _Run, request: _StepRequest) -> "_StepFlow | None":
    """Open the session kind's turn budget, resolve this step's agent and model, open its trace."""
    from agent.extensions import ChatStep, TurnInputRefused, current_turn_budget, prefetch_context
    from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT
    from agent.recording import bind as bind_trace
    from agent.recording import record as record_trace
    from question import runtime as question_runtime
    if r.kind_policy.turn_budget and r.main_budget is None:
        try:
            r.main_budget = await r.kind_policy.open_turn_budget(r.lease)
        except TurnInputRefused as refusal:
            # The kind refuses this input (the assistant: a legacy raw trigger
            # surviving a deployment or recovery). Close it once without
            # model/tool dispatch; preserving the marker as a transient
            # failure would retry it indefinitely.
            r.step += 1
            return await _stop_before_provider(r, agent=r.kind_policy.bound_agent or r.session.agent,
                model=r.model_id, code=refusal.code, message=refusal.message)
        current_turn_budget.set(r.main_budget)

    # Get agent definition (copy to avoid mutating global).
    # A child session is exactly where a subagent belongs, so the
    # guard below only applies to top-level conversations.
    request.agent.name = resolve_agent_name(
        r.inputs.last_user, r.session, is_child=bool(getattr(r.session, "parent_id", None))
    )
    plan_agent = await choose_agent(r.session, r.inputs.last_user.id)
    if plan_agent is not None:
        request.agent.name = plan_agent

    # Sync session agent if the user message requests a different one
    # (e.g. plan_exit creates a synthetic user message with agent="build")
    if request.agent.name != r.session.agent:
        # user_id is not optional: update_session filters on it, so
        # omitting it wrote against the literal user "default" and
        # matched nothing. The switch out of plan mode has been
        # silently failing to stick for every real account.
        await update_session(
            r.session_id,
            user_id=r.user_id,
            agent=request.agent.name,
            run_fence=r.run_fence,
        )
        r.session = await get_session(r.session_id, user_id=r.user_id)
        # Notify frontend of agent change via SSE
        from bus.events import SESSION_UPDATED
        bus.publish(SESSION_UPDATED, {
            "userId": r.user_id,
            "sessionId": r.session_id,
            "generation": r.lease.generation,
            "agent": request.agent.name,
        })

    import copy
    request.agent.definition = copy.copy(get_agent(request.agent.name))
    request.agent.definition.permission = list(request.agent.definition.permission)  # Deep copy the mutable list

    if r.chat_route is None:
        request.agent.chat_step = ChatStep(PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT)
    else:
        pending = request.inputs.compaction_pending
        request.agent.chat_step = r.chat_route.step(r.inputs.last_user, agent_model=request.agent.definition.model,
                                                     compaction=pending[0] if pending else None)
    r.model_id = request.agent.chat_step.model_id
    if r.context_runs and r.chat_route is not None:
        prefetch_context(r.context_runs, _context_turn(r, r.inputs.turn_input, request.inputs.msgs))

    r.step += 1
    if r.trace.step_scope is not None:
        r.trace.step_scope.__exit__(None, None, None)
        r.trace.step_scope = None
    if r.trace.run is not None:
        if r.step not in r.trace.steps:
            r.trace.steps[r.step] = r.trace.run.derive(step_id=ascending("step"))
            r.trace.started[r.step] = time.monotonic()
            await record_trace("step.started", {"step": r.step, "timing_source": "producer_monotonic"},
                               context=r.trace.steps[r.step])
        r.trace.step_scope = bind_trace(r.trace.steps[r.step])
        r.trace.step_scope.__enter__()

    if r.step > MAX_RUN_STEPS:
        log.warning("Session %s exceeded %s steps", r.session_id, MAX_RUN_STEPS)
        return await _stop_before_provider(r, agent=request.agent.name, model=r.model_id, code="STEP_LIMIT_REACHED",
            message=f"本轮已达到 {MAX_RUN_STEPS} 步的上限。可以查看已完成的结果，再发消息继续。")

    # Generate title once — only if the user hasn't named it yet
    # (empty, or the legacy "New session - <iso>" default)
    if r.kind_policy.auto_title and r.step == 1 and (not r.session.title or r.session.title.startswith("New session")):
        # Run alongside the reply; never await this task from the main
        # turn, including teardown. Keep it alive until it can publish
        # its own update, even after the reply ends. A new turn fences it.
        task = asyncio.create_task(question_runtime.run_auxiliary(
            r.ticket, "title", _ensure_title(r.session_id, r.inputs.turn_input, user_id=r.user_id, route=r.chat_route)))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)


def _catalogue_deferrable(r: _Run, request: _StepRequest) -> bool:
    """Whether this session's steps defer the remote catalogue until the model asks for a capability."""
    return (request.tools.exposure_mode == "portable" and r.session.kind == "normal"
            and r.inherited_authority is None)


async def _assemble_step_tools(r: _Run, request: _StepRequest) -> "_StepFlow | None":
    """Resolve and narrow this step's tools and assemble the provider tool runtime."""
    # Per-agent config is already folded in by get_agent(); applying
    # it again here appended the config's permission rules a second
    # time.

    config_rules = _get_permission_rules(r.config)
    guard_rules = _get_platform_guard_rules(r.config)
    request.tools.exposure_mode = effective_exposure_mode(
        r.config.tool_exposure.mode,
        request.agent.name,
        portable_opt_in=request.agent.definition.portable_opt_in,
    )
    if r.inherited_authority is not None:
        # Apply static inheritance before resolution so a child cannot
        # trigger setup side effects for a declared capability (for
        # example personal Skill restore) that its parent never had.
        # Dynamic sandbox entries are intersected again below.
        request.agent.definition.tools = [
            tool_id
            for tool_id in request.agent.definition.tools
            if tool_id in r.inherited_authority.tool_ids
        ]
    # Skill discovery is project/workdir scoped. Resolve the session
    # directory before tool materialization and pass it explicitly;
    # providers must never infer a long-lived backend process cwd.
    latency_phase("tool_catalogue")
    with latency_span("catalogue.workdir"):
        workdir = await workdir_for_session(r.session)
    # Create hooks with config permission rules + agent permission rules
    request.tools.hooks = ToolHooks(
        session_id=r.session_id,
        user_id=r.user_id,
        config_rules=config_rules,
        inherited_tool_ids=r.inherited_authority.tool_ids if r.inherited_authority is not None else None,
        agent_rules=request.agent.definition.permission,
        guard_rules=guard_rules,
        authority_rule_planes=(
            r.inherited_authority.permission_planes
            if r.inherited_authority is not None else ()
        ),
        authority_guard_planes=(
            r.inherited_authority.guard_planes
            if r.inherited_authority is not None else ()
        ),
        workdir=workdir,
    )
    # Tools revealed by an earlier run of this session must stay
    # callable without another capability_search: a deferred step
    # skips reveal restoration, so defer only when nothing is live.
    from session.internal_parts import has_live_reveals

    live_reveals = has_live_reveals(
        getattr(r.session, "tool_exposure_state", None), request.agent.name,
    )
    with latency_span("catalogue.resolve_tools"):
        resolved = await resolve_step_tools(
            request.agent.definition,
            r.sandbox,
            config_rules,
            user_id=r.user_id,
            project_id=r.session.project_id or "",
            workdir=workdir,
            include_discovery=request.tools.exposure_mode
            in {"shadow", "portable", "native_auto"},
            return_catalogue_state=True,
            defer_remote=(_catalogue_deferrable(r, request) and not r.turn_tools.remote_requested
                          and not live_reveals),
            compact_skills=request.tools.exposure_mode in {"portable", "native_auto"},
            catalogue_permissions=request.tools.hooks.permission_planes,
            workspace_id=r.session.workspace_id,
        )
    latency_phase("context")
    from agent.subagent_authority import compose_subagent_authority

    request.tools.assistant_view = await r.kind_policy.step_view(KindStep(
        session=r.session, session_id=r.session_id, user_id=r.user_id,
        run_id=r.lease.run_id, generation=r.lease.generation))
    allowed = r.kind_policy.view_tools(request.tools.assistant_view) if request.tools.assistant_view is not None else None
    scope = StepToolScope.for_step(r.session, r.inputs.turn_input, r.inherited_authority, allowed, r.turn_tools.doom_loop_history)
    scope = await scope.prepare_turn(r.inputs.turn_input.id, r.turn_tools.workflows, request.inputs.msgs, run_fence=r.run_fence)
    eligible_tools = scope.tools(resolved.tools)
    portable = request.tools.exposure_mode in {"portable", "native_auto"}
    prompt = await StepToolPrompt.prepare(
        scope.tools(resolved.tools, for_prompt=True), portable=portable, permissions=request.tools.hooks.permission_planes,
        workspace_id=r.session.workspace_id, agent_name=request.agent.name, model_id=r.model_id, config=r.config.tool_exposure,
    )
    authority = compose_subagent_authority(
        tool_ids=eligible_tools,
        permission_rules=[*config_rules, *request.agent.definition.permission],
        guard_rules=guard_rules,
        inherited=r.inherited_authority,
    )

    # Structured output is a synthetic tool rather than a provider
    # response_format: every provider that can call tools supports it.
    # `structured` is a one-slot mailbox the tool writes into.
    schema = requested_schema(r.inputs.turn_input)
    synthetic_tools = {}
    if schema:
        structured = request.tools.structured = {}
        synthetic_tools[STRUCTURED_OUTPUT_TOOL] = create_structured_output_tool(
            schema, lambda payload: structured.setdefault("value", payload)
        )

    with latency_span("context.exposure_signals"):
        signals = await collect_exposure_signals(
            r.inputs.turn_input,
            session_id=r.session_id,
            user_id=r.user_id,
        )
    if getattr(scope.workflow, "initial_tool_ids", None) is not None:
        signals = replace(signals, workflow_direct=scope.workflow.initial_tool_ids)
    if required := getattr(scope.workflow, "required_tool_ids", frozenset()):
        signals = replace(signals, required_tool_ids=required)
    if (portable and request.agent.name == "build" and len(request.inputs.msgs) == 1
            and is_plain_greeting(r.inputs.turn_input) and r.session.kind == "normal"
            and not r.session.parent_id and not r.session.light_entry and not r.session.light_production):
        signals = replace(signals, opening_greeting=True)
    reuse_scope = ((r.inputs.turn_input.id, r.model_id)
                  if r.session.kind == "normal" and request.agent.name == "build" and request.tools.exposure_mode == "portable"
                  else None)
    r.turn_tools.reuse_for(reuse_scope)
    plan = functools.partial(
        assemble_tool_runtime, mode=request.tools.exposure_mode, agent_name=request.agent.name, signals=signals,
        used_tool_ids=frozenset(r.turn_tools.used_ids), editor_id=preferred_editor_id(r.model_id, eligible_tools),
        synthetic_tools=synthetic_tools, exposure_config=r.config.tool_exposure,
    )
    catalogue = await StepCatalogue.prepare(
        eligible_tools, resolved, scope, prompt, plan, portable=portable, session_id=r.session_id, user_id=r.user_id,
        agent_id=request.agent.name, fresh=r.turn_tools.fresh_reveals, continued=r.turn_tools.continued,
    )
    request.tools.catalogue = catalogue
    request.tools.provider_tools = catalogue.runtime.provider_tools
    await _bind_step_context(r, request, catalogue, authority)


async def _bind_step_context(r: _Run, request: _StepRequest, catalogue: StepCatalogue, authority) -> None:
    """Build the step's ToolContext and ToolHooks and its catalogue callbacks."""
    from agent import recording
    # Sessions run in their project's directory, so a follow-up
    # conversation lands on the files the last one left behind.
    if r.inputs.turn_input.id not in r.inputs.device_locales:
        r.inputs.device_locales[r.inputs.turn_input.id] = await device_locale_for_turn(r.user_id, r.inputs.turn_input)
    request.tools.device_locale = r.inputs.device_locales[r.inputs.turn_input.id]

    r.ctx = ToolContext(
        session_id=r.session_id,
        run_id=r.lease.run_id,
        run_generation=r.lease.generation,
        user_id=r.user_id,
        timezone=request.tools.device_locale.timezone,
        workspace_id=r.session.workspace_id,
        project_id=r.session.project_id or "",
        agent_id=request.agent.name,
        model_id=r.model_id,
        chat_step=request.agent.chat_step,
        sandbox=r.sandbox,
        sandbox_error=r.sandbox_error,
        bus=bus,
        abort=r.abort,
        _assert_current=r.lease.assert_current,
        _assert_all_current=getattr(r.lease, "assert_tool_current", None),
        workdir=request.tools.hooks.workdir,
        available_tools=catalogue.runtime.step_executable_ids,
        exposure=catalogue.new_exposure(r.config.tool_exposure),
        _subagent_authority_snapshot=authority.to_json(),
    )
    catalogue.scope.workflow.bind_context(r.ctx)
    recording.attach(r.ctx, r.trace.steps[r.step].derive(request_id=r.trace.requests.get(r.step))
                     if r.step in r.trace.steps else None)

    r.trace.attempts[r.step] = r.trace.attempts.get(r.step, 0) + 1
    recording.note_model_attempt(r.ctx, r.trace.attempts[r.step])

    r.ctx._authorize_tool = request.tools.hooks.authorize_tool


async def _commit_reveals(catalogue: StepCatalogue, ctx: ToolContext, config, message_id: str,
                          ids: tuple[str, ...], generation: str, digests: dict[str, str]) -> None:
    """Persist a capability search against its originating step and tool call."""
    catalog = catalogue.check_reveal(ctx, ids, generation)
    from session.internal_parts import ToolRevealEvent, commit_tool_reveals

    from agent.hooks import current_tool_context
    call_origin = current_tool_context()
    events = []
    for stream_seq, tool_id in enumerate(ids):
        entry = catalog.entries.get(tool_id)
        if entry is None or digests.get(tool_id) != entry.schema_digest:
            raise ValueError("capability schema digest changed")
        events.append(
            ToolRevealEvent(
                session_id=ctx.session_id,
                user_id=ctx.user_id,
                message_id=message_id,
                origin_part_id=call_origin.part_id if call_origin is not None else ctx.part_id,
                agent_id=ctx.agent_id,
                canonical_tool_id=tool_id,
                schema_digest=entry.schema_digest,
                catalog_generation=generation,
                evidence_source="portable",
                stream_seq=stream_seq,
            )
        )
    await commit_tool_reveals(
        tuple(events),
        ttl_seconds=config.reveal_ttl_seconds,
        max_reveals=config.max_persisted_reveals,
    )


async def _gather_step_context(r: _Run, request: _StepRequest) -> "_StepFlow | None":
    """This step's per-turn context (memory recall) and the read scope it sets."""
    # Per-turn recall rides on the newest user message, never the system
    # prompt: a system prompt that changes between turns would void the
    # provider prompt cache for the entire conversation behind it.
    from agent.extensions import ContextStep, gather_context
    request.read_scope_logged = None
    request.contributions = ()
    if r.context_runs:
        request.contributions = await gather_context(
            r.context_runs, ContextStep(turn=_context_turn(r, r.inputs.turn_input, request.inputs.msgs), ctx=r.ctx, step=r.step))


def _step_read_scope(r: _Run, request: _StepRequest):
    """The step's read scope: a hard gate on history, logged whenever it changes within the step."""
    from agent.extensions import context_read_scope
    scope = context_read_scope(request.contributions)
    if scope.history and (workflow := getattr(request.tools.catalogue.scope.workflow, "read_scope", None)):
        scope = workflow
    if scope != request.read_scope_logged:
        request.read_scope_logged = scope
        (log.debug if scope.history else log.info)(
            "Read scope session=%s turn=%s step=%s history=%s reason=%s",
            r.session_id, r.inputs.turn_input.id, r.step, "full" if scope.history else "current_turn", scope.reason or "-")
    return scope


async def _build_step_system(r: _Run, request: _StepRequest) -> "_StepFlow | None":
    """Assemble the system prompt for this step, and the instructions only this step carries.

    The system message heads the cached prefix of every request, so it holds
    what the run's steps share. What one step changes (a restriction, the
    continuation, the assistant view, sandbox availability, the step's tool
    narrowing, structured output) follows the history (``_append_step_instructions``).
    """
    catalogue = request.tools.catalogue
    isolated = context_isolated(r.session)
    inputs = dict(
        workdir=request.tools.hooks.workdir,
        user_id=r.user_id,
        project_id=r.session.project_id or "",
        workspace_id=r.session.workspace_id,
        include_user_memory=not isolated and not any(c.replaces_user_context for c in request.contributions),
        memory_isolated=isolated,
        session_kind=r.session.kind,
        memory_packet=any(c.carries_settings() for c in request.contributions),
        device_locale=request.tools.device_locale,
        prompt_tool_ids=frozenset(catalogue.prompt.tools),
        model_invocable_skills=r.turn_tools.skills_for_prompt(
            catalogue.runtime, deferrable=_catalogue_deferrable(r, request)),
    )
    # Rendered once per run: the sections read the brief, the persona and the
    # memories from the database, and an edit to them during the run must not
    # rewrite the message that heads every cached prefix. A step whose inputs
    # differ (another agent or model, a plan mode switch, a step contribution
    # that carries the user's context) renders it again.
    key = (request.agent.definition, r.model_id, *inputs.items())
    if r.system_prompt is None or r.system_prompt[0] != key:
        r.system_prompt = key, tuple(await _build_system_prompt(request.agent.definition, r.model_id, **inputs))
    request.system = list(r.system_prompt[1])
    workflow_fragment, workflow_data = await catalogue.scope.workflow.prompt(
        user_id=r.user_id, language=request.tools.device_locale.language, ctx=r.ctx, first_step=r.step == 1,
        stable=True, include_language=agent_session_kind(request.agent.definition.name) is None,
    )
    if workflow_fragment:
        request.system.append(workflow_fragment)
    request.workflow_context = "\n\n".join(filter(None, workflow_data))
    instructions = [restriction.instruction(state) for restriction, state in catalogue.scope.restrictions]
    if r.inputs.continuation is not None:
        instructions.append(r.inputs.continuation.instruction)
    if request.tools.assistant_view is not None:
        instructions.extend(r.kind_policy.view_fragments(request.tools.assistant_view))
    for contribution in request.contributions:
        contribution.render()
    if r.sandbox_error:
        instructions.append("Sandbox availability: " + r.sandbox_error["detail"]
            + " Answer ordinary conversation normally. Do not claim to have executed sandbox tools."
            + " Cloud tools that need no desktop (video_generate, video_compose, image_gen, question)"
            " still work: use them when the task only needs them.")
    # A3 names only what this step can fetch: guided, repair and recovery
    # steps narrow the discovery frontier (agent/prompt_visibility.py).
    from agent.tools.prompt_visibility import fetchable_names, stable_tool_visibility
    fetchable = fetchable_names(catalogue.runtime.eligible_catalog, catalogue.runtime.provider_plan.discovery_ids)
    visibility, visibility_note = stable_tool_visibility(
        catalogue.prompt.tools, request.tools.provider_tools.keys(),
        strategy=catalogue.runtime.provider_plan.strategy,
        deferred_count=len(catalogue.runtime.provider_plan.deferred_ids),
        agent_name=request.agent.name, model_id=r.model_id,
        synthetic_names=(STRUCTURED_OUTPUT_TOOL,) if request.tools.structured is not None else (), listing=catalogue.prompt.listing,
        resident_prompts=catalogue.prompt.resident, fetchable=fetchable,
    )
    instructions.append(visibility_note)
    if request.tools.structured is not None:
        instructions.append(STRUCTURED_OUTPUT_SYSTEM_PROMPT)
    # Native tool search swaps this last part for its own (bind_native_tool_search).
    request.system.append(visibility)
    request.step_instructions = tuple(part for part in instructions if part.strip())


async def _bind_provider_tools(r: _Run, request: _StepRequest) -> "_StepFlow | None":
    """Bind provider tool names, and native tool search when its gate passes."""
    # Provider-visible tool names are request bindings, never stable
    # authorization identities. Resolve every historical ToolPart
    # through its API-hidden identity before constructing provider
    # messages. Structured output has a stable replay-only name even
    # on later turns where it is not an active tool definition.
    runtime = request.tools.catalogue.runtime
    dialect = model_profile(r.model_id).tool_dialect
    request.tools.replay_provider_to_canonical = dict(runtime.provider_to_canonical)
    request.tools.replay_provider_to_canonical.setdefault(
        STRUCTURED_OUTPUT_TOOL,
        STRUCTURED_OUTPUT_TOOL,
    )
    # So are the tools a person's input calls (_record_input_calls): their
    # recorded calls stay in history on steps that do not offer them.
    for tool in _input_call_tools():
        request.tools.replay_provider_to_canonical.setdefault(tool.id, tool.canonical_id or tool.id)
    provider_binding = provider_tool_binding(
        r.model_id,
        provider_to_canonical=request.tools.replay_provider_to_canonical,
        dialect=dialect,
        config=r.config,
    )
    request.tools.binding = runtime.bind_provider(provider_binding.digest(), dialect)

    await bind_native_tool_search(
        request.tools, request.system, r.ctx, mode=request.tools.exposure_mode, model_id=r.model_id,
        config=r.config, session_id=r.session_id, user_id=r.user_id, provider_binding=provider_binding,
    )
    request.tools.provider_tools = FrozenProviderTools.freeze(request.tools.provider_tools, dialect)
    request.tools.current_wire_by_canonical = _wire_by_canonical(
        request.tools.replay_provider_to_canonical
    )
    request.refresh_before_dispatch = False


def _input_call_tools() -> list[ToolInfo]:
    """The registered tools a person's input can call (``ToolInfo.input_calls``)."""
    from tool.framework.registry import list_tools
    return [tool for tool in list_tools() if tool.input_calls is not None]


async def _record_input_calls(r: _Run, request: _StepRequest) -> "_StepFlow | None":
    """Record the calls the turn's human input makes to tools (a /name Skill selection), once.

    Each input part is asked once per tool: the step that first sees it
    records the results before its request is sized, and every later step and
    retry finds their call ids (``input_call_id``) in the surface. The model
    then reads them as calls already made (agent/processor.py
    ``record_input_calls``). A compaction step records nothing; the step after
    it does, if the input is still in the surface.
    """
    if request.inputs.compaction_pending:
        return None
    tools = _input_call_tools()
    messages = request.inputs.msgs
    start = next((index for index, message in enumerate(messages) if message.id == r.inputs.turn_input.id), None)
    if not tools or start is None:
        return None
    # Inputs claimed together arrive as consecutive user messages; the turn answers them all.
    while start and messages[start - 1].role == "user":
        start -= 1
    from agent.processor import InputCall, input_call_id, record_input_calls
    turn = messages[start:]
    recorded = {part.call_id for message in turn if message.role == "assistant"
                for part in message.parts if isinstance(part, ToolPartData)}
    calls = []
    for message in turn:
        if message.role != "user":
            continue
        for part in message.parts:
            if not isinstance(part, TextPart) or part.origin != "human" or part.synthetic or part.ignored:
                continue
            for tool in tools:
                if input_call_id(r.session_id, part.id, tool.canonical_id or tool.id, 0) in recorded:
                    continue
                for index, (arguments, result) in enumerate(await tool.input_calls(part, r.ctx)):
                    calls.append(InputCall(tool, part.id, index, arguments, result))
    if not calls:
        return None
    message_id = await record_input_calls(calls, ctx=r.ctx, binding=request.tools.binding,
                                          parent_id=r.inputs.last_user.id, model_id=r.model_id, agent=request.agent.name)
    r.run_message_ids.add(message_id)
    await _reload_surface(r, request)
    return None


async def _build_projected_llm_messages(
    r: _Run,
    request: _StepRequest,
    frozen_surface,
    *,
    todo_notices: Sequence[str] = (),
    for_compaction: bool = False,
    pending_message_id: str | None = None,
    record: list | None = None,
) -> list[dict]:
    """Build the provider payload from the exact frozen prefix.

    ``record`` receives how the messages were built beyond the prefix
    (``session.request_checkpoint.RequestMessages``) for the checkpoint.
    """
    from agent import recording
    # Partial text and tool cards belong to the output being replaced on a retry.
    projected_messages = [msg for msg in frozen_surface.messages if msg.id != pending_message_id]
    # The turn's request-only context attaches to its input. A compaction that
    # folded the input into its summary leaves the note continuing the turn.
    anchor_id = (r.inputs.turn_input.id if any(message.id == r.inputs.turn_input.id for message in projected_messages)
                 else r.inputs.last_user.id)
    # The read scope is a hard gate: a restricted turn sends nothing before its input.
    read_scope = None if for_compaction else _step_read_scope(r, request)
    if read_scope is not None and not read_scope.history:
        start = next((i for i, message in enumerate(projected_messages) if message.id == anchor_id), None)
        projected_messages = projected_messages[start:] if start is not None else []
    read_from = projected_messages[0].id if projected_messages else None
    # Every request-only addition goes through ``additions``, which records it for the checkpoint.
    additions = RequestAdditions()
    from agent.extensions import history_needs_refresh, project_history
    projected_messages = await project_history(projected_messages, ctx=r.ctx, for_compaction=for_compaction,
                                               projected=additions.history if record is not None else None)
    # Evidence a projection re-checks in the request: rebuild it close to dispatch.
    request.refresh_before_dispatch = history_needs_refresh(projected_messages, ctx=r.ctx)
    if request.tools.assistant_view is not None:
        projected_messages = await r.kind_policy.project_history(
            request.tools.assistant_view, projected_messages, ctx=r.ctx, for_compaction=for_compaction)
    if not for_compaction:
        r.ctx._history_view = tuple(projected_messages)
    history_tool_names = await _resolve_history_tool_names(
        projected_messages,
        session_id=r.session_id,
        user_id=r.user_id,
        current_binding_digest=request.tools.binding.provider_digest,
        current_provider_dialect=request.tools.binding.dialect,
        current_wire_by_canonical=request.tools.current_wire_by_canonical,
        legacy_aliases=_legacy_tool_aliases(
            request.tools.replay_provider_to_canonical,
            request.tools.catalogue.runtime.execution_lookup,
        ),
    )
    provider_replay_by_message: dict[str, list[dict]] = {}
    if request.tools.native_plan is not None:
        from agent.model.native_tool_search import build_openai_native_replay_sequence

        grouped_replay = frozen_surface.provider_replay_for(
            request.tools.capability_key.digest()
        )
        provider_replay_by_message = {
            message_id: build_openai_native_replay_sequence(records)
            for message_id, records in grouped_replay.items()
        }
    additions.last_id = projected_messages[-1].id if projected_messages else None
    user_prefixes = None
    if not for_compaction:
        user_prefixes = await _accepted_time_prefixes(
            projected_messages, user_id=r.user_id,
            timezone_name=request.tools.device_locale.timezone, accepted_at=r.inputs.inbox_accepted_at)
        if request.workflow_context:
            # A tool's screenshot becomes a user-role message on the wire. Attach
            # the form to the canonical input before those image carriers exist.
            additions.prefix(user_prefixes, "workflow_context", request.workflow_context, anchor_id)
    user_positions = {}
    additions.projected(_to_llm_messages(
        projected_messages,
        user_id=r.user_id,
        tool_replay_names=history_tool_names,
        provider_replay_by_message=provider_replay_by_message,
        memory_projection_verified=True,
        projected_kind=r.kind_policy.kind if request.tools.assistant_view is not None else None,
        user_prefixes=user_prefixes, user_positions=user_positions,
    ), user_positions)
    if not for_compaction:
        r.context_stall.capture_projection(additions.messages)
    # Before any reminder, so the recall block keeps one position
    # while this turn's steps add messages after it. Compaction
    # never sees it: a summary must not outlive a later forget.
    # Each fragment goes ahead of the ones before it. Only a TransientText
    # fragment (recalled memory) is recorded by digest; the plan mode switch
    # and a revision's baseline keep their text in the record.
    if not for_compaction and anchor_id in user_positions:
        for contribution in request.contributions:
            if contribution.fragment:
                additions.prepend(getattr(contribution, "source", None) or "context", contribution.fragment,
                                  anchor_id, transient=isinstance(contribution.fragment, TransientText),
                                  sources=getattr(contribution.fragment, "sources", ()))
    if not for_compaction and r.step > 1:
        additions.rewritten("queued_input", _insert_reminders(
            additions.messages, last_finished_id=request.inputs.last_finished.id if request.inputs.last_finished else None,
            own_request_index=await _own_request_index(r, additions.messages, user_positions),
        ))
    if not for_compaction:
        additions.appended("step_instructions",
                           _append_step_instructions(additions.messages, request.step_instructions))
    additions.appended("todo_notice", _insert_todo_notice_snapshot(additions.messages, todo_notices))
    if not for_compaction:
        additions.appended("todo_pacing", await _insert_todo_pacing(additions.messages, r.session_id))
        if r.follow_through_nudge is not None and r.step == r.follow_through_nudge[0] + 1:
            # A follow-up can quote free text from previously confirmed tool arguments.
            additions.appended("follow_through", [*additions.messages,
                                                  {"role": "user", "content": r.follow_through_nudge[1]}])
        if r.step >= request.agent.definition.max_steps:
            additions.appended("max_steps", [*additions.messages, {"role": "user", "content": MAX_STEPS_PROMPT}])
        elif r.main_budget is not None and r.main_budget.needs_reply(r.step):
            prompt = getattr(r.main_budget, "final_reply_prompt", MAX_STEPS_PROMPT)
            additions.appended("final_reply", [*additions.messages, {"role": "user", "content": prompt}])
    result = additions.messages
    if record is not None and read_scope is not None:
        record.append(additions.record(first_message_id=read_from, scope=read_scope,
                                       time_zone=request.tools.device_locale.timezone))
    if for_compaction:
        # The summarizer decides whether the source fits a visual request before fetching assets.
        return result
    # Fetch image bytes only for the actual provider-shaped path.
    media_sources, inline_media = recording.media_capture(r.ctx, recording.enabled(r.user_id))
    r.ctx._resource_image_inputs = {} if isinstance(getattr(r.sandbox, "desktop_id", None), str) else None
    r.ctx._image_input_uris = {}
    result = await resolve_images(result, r.model_id,
        media_sources=media_sources, media_inputs=inline_media,
        resource_images=r.ctx._resource_image_inputs, image_inputs=r.ctx._image_input_uris,
        compact_generated=request.tools.catalogue.scope.workflow.compact_generated)
    if request.tools.assistant_view is not None and not for_compaction:
        r.kind_policy.request_built(request.tools.assistant_view, r.ctx, result)
    return result


async def _measure_tool_payload(r: _Run, request: _StepRequest) -> "_StepFlow | None":
    """Project the history when it is sized up front, and enforce and log the tool payload budget.

    Measuring and logging the payload is agent.tools.payload_report; the
    hard limits are enforced here, before any provider request.
    """
    # Size the request we will checkpoint, rather than projecting the
    # entire history once for preflight and again before dispatch.
    request.single_candidate = (
        not request.inputs.compaction_pending and bool(request.tools.provider_tools) and (
            (request.tools.assistant_view is not None and r.kind_policy.single_candidate(request.tools.assistant_view))
            or (r.session.kind == "normal" and request.agent.definition.name == "build")
        )
    )
    from session.todo import notice_snapshot
    request.todo_notice_snapshot = tuple(await notice_snapshot(r.session_id))
    request.llm_messages = []
    if not request.single_candidate:
        request.llm_messages = await _build_projected_llm_messages(r, request,
            request.inputs.model_surface, todo_notices=request.todo_notice_snapshot,
            for_compaction=bool(request.inputs.compaction_pending),
        )

    payload = measure_step_tool_payload(
        request.tools.provider_tools, request.tools.catalogue.runtime, request.tools.native_plan, request.tools.binding.dialect, request.llm_messages,
    )
    exposure_config = r.config.tool_exposure
    # A workflow's trusted state can require tools this step must offer; a
    # step without them is refused like an oversized catalogue, never sent.
    unavailable_required = (frozenset(getattr(request.tools.catalogue.scope.workflow, "required_tool_ids", ()))
                            - request.tools.catalogue.runtime.step_executable_ids)
    try:
        if unavailable_required:
            raise RuntimeError(f"Required workflow tools are unavailable: {', '.join(sorted(unavailable_required))}")
        enforce_serialized_payload_limits(
            exposure_mode=request.tools.exposure_mode,
            catalogue_wire_chars=payload.catalogue_wire_chars,
            initial_visible_chars=payload.initial_visible_chars,
            native_wire_hard_chars=exposure_config.native_wire_hard_chars,
            active_hard_chars=exposure_config.active_hard_chars,
        )
    except RuntimeError as budget_error:
        # Deterministic for this state: recovery would replay the same
        # step, fail identically and finally leave the turn "aborted"
        # with no explanation. Close it once, visibly, before any
        # provider request or tool execution.
        log.error("Tool exposure refused session=%s agent=%s: %s",
                  r.session_id, request.agent.name, budget_error)
        if unavailable_required:
            return await _stop_before_provider(r, agent=request.agent.name, model=r.model_id,
                code="REQUIRED_WORKFLOW_TOOL_UNAVAILABLE",
                message="当前制作所需的工具暂时不可用。已保存的素材和制作进度可以在恢复后继续使用。")
        return await _stop_before_provider(r, agent=request.agent.name, model=r.model_id,
            code="TOOL_DEFINITION_BUDGET",
            message="这一步需要的工具说明超出了当前模型请求的上限，尚未发送给模型，也没有执行任何工具。"
                    "已完成的成果不受影响；请稍后继续，或联系管理员调整工具配置。")
    log_step_tool_payload(
        payload, tools=request.tools.provider_tools, runtime=request.tools.catalogue.runtime, native_plan=request.tools.native_plan,
        exposure_mode=request.tools.exposure_mode, requested_exposure_mode=r.config.tool_exposure.mode,
        exposure_config=exposure_config,
    )


async def _size_step_request(r: _Run, request: _StepRequest) -> "_StepFlow | None":
    """Price the request, prune or compact under context pressure (agent.context.pressure)."""
    # Final provider adapters own cache serialization because the wire
    # shape differs between Responses, OpenAI Chat, Anthropic and
    # Bedrock. The orchestration layer supplies only a non-reversible
    # tenant/session affinity key.
    cache_key = session_cache_key(
        secret=r.config.jwt_secret,
        user_id=r.user_id,
        session_id=r.session_id,
    )

    from agent.context.budget import RequestPrefix

    r.pressure.begin_step(r.model_id, previous_usage=current_context_usage(request.inputs.msgs, request.inputs.scan),
                          stage_summary_allowed=(
        r.session.kind == "normal" and request.agent.name == "build"
        and not getattr(r.session, "api_key_id", None) and not request.tools.catalogue.scope.workflow.active
    ))

    request.prefix = RequestPrefix(
        system=copy.deepcopy(request.system), tools=request.tools.provider_tools,
        variant=request.agent.chat_step.variant, cache_key=cache_key,
        native_plan=copy.deepcopy(request.tools.native_plan),
        binding_digest=request.tools.binding.provider_digest,
        tool_choice="required" if (request.tools.structured is not None
                                   or getattr(request.tools.catalogue.scope.workflow, "requires_tool", False)) else None,
    )

    # Price the complete request after reminders, images and tool
    # discovery have been resolved.
    budget = None
    if not request.single_candidate:
        budget, request.llm_messages = await r.pressure.size_preflight(
            model_id=r.model_id, messages=request.llm_messages, prefix=request.prefix,
            may_prune=not request.inputs.compaction_pending, rebuild=functools.partial(_reload_after_prune, r, request),
        )
    if request.inputs.compaction_pending or (budget is not None and r.pressure.wants_compaction(budget)):
        outcome = await r.pressure.compact_for_step(
            budget=budget, pending=request.inputs.compaction_pending, msgs=request.inputs.msgs, model_id=r.model_id,
            prefix=request.prefix,
            instructions=r.kind_policy.summary_instructions,
            abort=r.abort, assert_current=r.lease.assert_current,
            build_messages=functools.partial(_compaction_messages, r, request),
            reload_messages=functools.partial(_reload_surface, r, request),
            load_messages=functools.partial(_load_surface_messages, r),
            after_compaction=functools.partial(_trace_compaction_step, r),
            resume_agent=request.agent.name, resume_variant=request.agent.chat_step.variant,
        )
        if outcome == COMPACTION_EXHAUSTED:
            r.failed = True
            return _StepFlow.BREAK
        return _StepFlow.CONTINUE if outcome == COMPACTION_NEXT_STEP else _StepFlow.BREAK
    if not request.single_candidate:
        r.pressure.reset_compaction_failures()


async def _reload_surface(r: _Run, request: _StepRequest) -> list:
    """Reload the run's canonical surface, after pruning or a compaction request."""
    from session.request_checkpoint import load_canonical_model_surface
    request.inputs.model_surface = await load_canonical_model_surface(
        r.session_id, user_id=r.user_id, run_fence=r.run_fence,
    )
    request.inputs.msgs = list(request.inputs.model_surface.messages)
    return request.inputs.msgs


async def _reload_after_prune(r: _Run, request: _StepRequest) -> list[dict]:
    """The step's up-front request again, from the surface left after pruning."""
    await _reload_surface(r, request)
    request.llm_messages = await _build_projected_llm_messages(r, request,
        request.inputs.model_surface, todo_notices=request.todo_notice_snapshot,
    )
    return request.llm_messages


async def _load_surface_messages(r: _Run) -> list:
    """The current canonical messages, read without keeping them."""
    from session.request_checkpoint import load_canonical_model_surface
    return list((await load_canonical_model_surface(
        r.session_id, user_id=r.user_id, run_fence=r.run_fence,
    )).messages)


async def _trace_compaction_step(r: _Run) -> None:
    """Close this step's trace as a compaction step."""
    from agent.recording import record as record_trace
    if r.trace.run is not None:
        await record_trace("step.finished", {
            "step": r.step, "status": "completed", "finish_reason": "compact",
            "duration_ms": (time.monotonic() - r.trace.started[r.step]) * 1000,
            "timing_source": "producer_monotonic",
        }, context=r.trace.steps[r.step])
        r.trace.finished.add(r.step)


async def _compaction_messages(r: _Run, request: "_StepRequest | None", source):
    """The provider projection of ``source`` for a compaction request."""
    from dataclasses import replace
    return await _build_projected_llm_messages(r, request,
        replace(request.inputs.model_surface, messages=tuple(source)), for_compaction=True,
    )


async def _open_assistant_step(r: _Run, request: _StepRequest) -> "_ProviderStep | _StepFlow":
    """Create this step's Assistant message and its snapshot-on-first-tool hook."""
    from question import runtime as question_runtime
    # Create assistant message with agent tracking. The step's lease
    # check ran at the top; only an in-process revocation is new here.
    if question_runtime.is_revoked(r.ticket.run_id):
        r.abort.set()
        return _StepFlow.BREAK
    provider_step = _ProviderStep()
    provider_step.step_start = StepStartPart(id=ascending("part"), step=r.step,
        session_id=r.session_id, message_id="", snapshot=None)
    provider_step.assistant_info = await create_assistant_message(
        session_id=r.session_id,
        parent_id=r.inputs.last_user.id,
        model_id=r.model_id,
        agent=request.agent.name,
        user_id=r.user_id,
        run_fence=r.run_fence,
        step_start=provider_step.step_start,
    )
    r.run_message_ids.add(provider_step.assistant_info.id)
    r.last_step_info = provider_step.assistant_info
    r.ctx.exposure.commit_reveal = functools.partial(
        _commit_reveals, request.tools.catalogue, r.ctx, r.config.tool_exposure, provider_step.assistant_info.id,
    )

    # Snapshot immediately before tool execution, not every text reply.
    provider_step.runtime_prepared = False
    latency_phase("request_prepare")
    return provider_step


async def _prepare_step_runtime(r: _Run, provider_step: _ProviderStep):
    """Before the first tool that needs it: prepare the session directory and snapshot."""
    if r.sandbox is None or provider_step.runtime_prepared:
        return
    latency_phase("snapshot_before")
    # Keep the exact client used to freeze this step's catalogue.
    # Directory initialization retains its lease/resource checks;
    # a revoked route cannot be replaced under an existing step.
    if not r.sandbox_directory_prepared:
        from agent.extensions import prepare_execution_space
        await prepare_execution_space(r.sandbox, r.session_id)
        r.sandbox_directory_prepared = True
    provider_step.step_start.snapshot = await snapshot.track(r.session_id, r.sandbox)
    await save_part(provider_step.step_start, user_id=r.user_id, run_fence=r.run_fence)
    provider_step.runtime_prepared = True
    latency_phase("model_and_tools")


async def _run_provider_step(r: _Run, request: _StepRequest, provider_step: _ProviderStep) -> None:
    """Checkpoint and dispatch the provider request, retrying within this one step."""
    from agent import recording
    from agent.recording import record as record_trace

    admit = None
    scope = KindStep(session=r.session, session_id=r.session_id, user_id=r.user_id,
                     run_id=r.lease.run_id, generation=r.lease.generation)
    if r.main_budget is not None:
        admit = functools.partial(
            _admit_assistant_request, provider_step, budget=r.main_budget, message_id=provider_step.assistant_info.id,
            current_view=functools.partial(r.kind_policy.step_view, scope),
            expected_view=request.tools.assistant_view, single_candidate=request.single_candidate,
        )
    prepare = functools.partial(
        _prepare_provider_attempt, request, provider_step, r.ctx, scope=scope,
        model_id=r.model_id, assert_current=r.lease.assert_current,
        message_id=provider_step.assistant_info.id, turn_id=r.inputs.turn_input.id, step=r.step, prefix=request.prefix,
        portable_base=tuple(r.ctx.exposure.native_portable_system) if request.tools.native_plan is not None else None,
        budget=r.main_budget, pressure=r.pressure, view=request.tools.assistant_view, admit=admit,
        project=functools.partial(_build_projected_llm_messages, r, request, todo_notices=request.todo_notice_snapshot,
                                  pending_message_id=provider_step.assistant_info.id),
        request_context=(functools.partial(r.kind_policy.request_context, request.tools.assistant_view, r.ctx)
                         if request.tools.assistant_view is not None else None),
    )
    provider_step.started_at = time.monotonic()
    attempt_parts = StreamAttemptParts()
    try:
        provider_step.result, provider_step.retries = await _run_provider_attempts(
            functools.partial(_attempt_provider_step, r, request, provider_step, prepare, attempt_parts),
            functools.partial(_checkpoint_provider_retry, r, provider_step),
            abort=r.abort,
            before_attempt=functools.partial(
                _before_provider_attempt, provider_step, prepare=prepare,
                admit=admit if request.tools.assistant_view is not None else None,
                single_candidate=request.single_candidate, step_reads=request.reads,
            ),
        )
    finally:
        await attempt_parts.close_pending(user_id=r.user_id, run_fence=r.run_fence)
    if r.main_budget is not None and r.main_budget.error:
        await r.main_budget.reconcile_error()
        provider_step.result = replace(provider_step.result, outcome=StepOutcome.ERROR, error=r.main_budget.error["message"])
    elif r.main_budget is not None:
        r.main_budget.slowest_step_seconds = max(r.main_budget.slowest_step_seconds, provider_step.result.duration or 0)
    r.last_reply_truncated = getattr(provider_step.result, "truncated", False)
    if recording.context_of(r.ctx) is not None:
        r.trace.requests[r.step] = recording.context_of(r.ctx).request_id
    if r.trace.run is not None:
        await record_trace("step.finished", {
            "step": r.step, "status": "failed" if provider_step.result.outcome in (StepOutcome.RETRY, StepOutcome.ERROR) else
                "cancelled" if r.abort.is_set() else "waiting" if provider_step.result.finish_reason == "waiting_input" else "completed",
            "finish_reason": provider_step.result.finish_reason, "error": provider_step.result.error,
            "duration_ms": (time.monotonic() - r.trace.started[r.step]) * 1000,
            "timing_source": "producer_monotonic",
        }, context=r.trace.steps[r.step])
        r.trace.finished.add(r.step)
    # No check of its own here: every attempt ended in a fence (the reply's
    # fenced save or process_step's last check, or the request checkpoint of
    # an attempt that never dispatched), and what settles the step is fenced.


async def _admit_assistant_request(provider_step, *, budget, message_id, current_view, expected_view, single_candidate):
    """Charge this attempt, then verify its assistant mode is still current."""
    await budget.admit("request", f"{message_id}:{provider_step.budget_attempts}")
    provider_step.admitted = True
    if await current_view() != expected_view:
        if single_candidate:
            raise StepRefused("ASSISTANT_CONTEXT_MODE_CHANGED",
                "assistant execution mode changed before provider dispatch")
        raise RuntimeError("assistant execution mode changed before provider dispatch")


async def _prepare_provider_attempt(
    request: _StepRequest, provider_step: _ProviderStep, ctx: ToolContext, *,
    scope: KindStep, model_id: str, assert_current, message_id: str, turn_id: str, step: int, prefix, budget, pressure: ContextPressure,
    view, admit, project, request_context, portable_base: tuple[str, ...] | None = None, refresh_memory: bool = True,
) -> None:
    """Freeze the complete request, then CAS its Event prefix."""
    from question import runtime as question_runtime
    from session.event_fold import AgentEventPrefixDriftError
    from session.request_checkpoint import ModelRequestRecord, checkpoint_model_request, load_canonical_model_surface
    run_fence = (scope.session_id, scope.run_id, scope.generation)
    provider_step.frozen, provider_step.compact, provider_step.error = None, False, None
    if budget is not None:
        budget.check()
    ticket = question_runtime.current_run.get()
    if ticket is not None and ticket.run_id == scope.run_id:
        # The run's lease checks itself and the run's turn, and marks the
        # run's progress, in one statement (agent.driver.RunLease.assert_current).
        await assert_current(question_ticket=ticket, progress=True, boundary="request")
    else:
        await assert_current(progress=True)
        await question_runtime.assert_current("request", progress=True)
    if refresh_memory:
        for contribution in request.contributions:
            await contribution.refresh()
    # Retries and authorization changes start from the original route prompts.
    system = list(prefix.system)
    portable_system = list(portable_base) if portable_base is not None else None
    for contribution in request.contributions:
        system = contribution.system(system)
        if portable_system is not None:
            portable_system = contribution.system(portable_system)
    provider_step.attempts += 1
    request_id = f"{message_id}:{provider_step.attempts}"
    pending_projection = latest_messages = latest_record = None
    receipt_check = None

    async def _build_candidate(candidate):
        nonlocal pending_projection, latest_messages, latest_record, receipt_check
        if pending_projection is not None:
            # Only the one budget receipt appended by this exact
            # attempt can reuse bytes. Consume the slot even when
            # proof fails; any further drift fully rebuilds.
            previous, messages, check = pending_projection
            pending_projection = None
            if await can_reuse_after_admission(
                previous, candidate, run_fence=run_fence, user_id=scope.user_id, turn_id=turn_id,
                identity=f"{message_id}:{provider_step.budget_attempts}", check_receipt=check,
            ):
                return messages
        if request.single_candidate and isinstance(budget, VerifiesAdmissionReceipt):
            receipt_check = await budget.freeze_receipt_check(view)
        recorded: list = []
        latest_messages = await project(candidate, record=recorded)
        # A reused projection (above) keeps the record of the projection it copied.
        latest_record = recorded[-1] if recorded else None
        if request.single_candidate:
            sizing = await pressure.size_candidate(
                model_id=model_id, messages=latest_messages, prefix=replace(prefix, system=system),
                surface_messages=list(candidate.messages),
            )
            if sizing == CANDIDATE_PRUNED:
                raise AgentEventPrefixDriftError("Reload the candidate after pruning tool output")
            if sizing == CANDIDATE_EXHAUSTED:
                raise StepRefused("COMPACTION_FAILED",
                    "Context remains above the configured budget after compaction.")
            if sizing == CANDIDATE_COMPACT:
                raise _CandidateCompaction()
        return latest_messages

    async def _checkpoint_candidate(candidate, prepared: FrozenProviderAttempt):
        nonlocal pending_projection
        if request.single_candidate and budget is not None and not provider_step.admitted:
            await assert_current()
            # Pressure/pruning is resolved before spending a
            # request. Compaction has its own durable admission.
            await admit()
            if receipt_check is not None:
                pending_projection = candidate, copy.deepcopy(latest_messages), receipt_check
            raise AgentEventPrefixDriftError("Reload this attempt's budget receipt before checkpointing")
        return await checkpoint_model_request(
            scope.session_id,
            user_id=scope.user_id,
            run_fence=run_fence,
            request_id=request_id,
            model_id=model_id,
            provider_binding_digest=request.tools.binding.provider_digest,
            tool_schema_digest=prepared.tool_schema_digest,
            prompt_shape_digest=prepared.prompt_shape_digest,
            expected_event_sequence=candidate.event_sequence,
            expected_event_digest=candidate.event_digest,
            projected_candidate=candidate,
            turn_id=turn_id,
            step_id=f"{scope.run_id}:{scope.generation}:{step}",
            message_id=message_id,
            kind_context=request_context() if request_context else None,
            resource_context=request_context_capture(
                ctx, images=list((ctx._resource_image_inputs or {}).values()), run_fence=run_fence),
            record=ModelRequestRecord(
                system=prepared.system, tool_definitions=prepared.tool_definitions,
                tool_choice=prepared.tool_choice, variant=prepared.user_variant,
                prompt_cache_key=prepared.prompt_cache_key, messages=latest_record,
                portable_system=prepared.native_portable_system,
            ) if latest_record is not None else None,
        )

    try:
        provider_step.frozen = await _prepare_checkpointed_provider_attempt(
            load_surface=functools.partial(load_canonical_model_surface, scope.session_id, user_id=scope.user_id, run_fence=run_fence),
            build_messages=_build_candidate,
            checkpoint=_checkpoint_candidate,
            system=system,
            tools=request.tools.provider_tools,
            model_id=model_id,
            provider_binding_digest=request.tools.binding.provider_digest,
            payload_dialect=request.tools.binding.dialect,
            tool_choice=prefix.tool_choice,
            user_variant=prefix.variant,
            prompt_cache_key=prefix.cache_key,
            native_plan=request.tools.native_plan,
            native_portable_tools=ctx.exposure.native_portable_tools,
            native_portable_system=portable_system,
        )
    except _CandidateCompaction:
        provider_step.compact = True
    except Exception as exc:
        refusal = refused(exc)
        if refusal is None or not request.single_candidate:
            raise
        # Sizing now runs after StepStart. A revoked candidate is
        # terminal, and must close that step without dispatch.
        provider_step.error = {"code": refusal.code, "message": refusal.message}


async def _before_provider_attempt(provider_step: _ProviderStep, *, prepare, admit, single_candidate: bool, step_reads):
    """Before each provider attempt: admit it, then freeze and checkpoint the request."""
    provider_step.admitted = provider_step.compact = False
    provider_step.error = None
    if admit is not None:
        provider_step.budget_attempts += 1
        # A transport retry was already a conservative admitted
        # attempt before rebuilding. Keep that durable charge
        # even when its new source check refuses dispatch.
        if not single_candidate or provider_step.budget_attempts > 1:
            try:
                await admit()
            except Exception as exc:
                refusal = refused(exc)
                if refusal is None or not single_candidate:
                    raise
                provider_step.error = {"code": refusal.code, "message": refusal.message}
                return
    # This candidate is local sizing/checkpoint work (the Event
    # stores digests, not recalled bodies). Every dispatch below
    # still performs a fresh SQL evidence check, rebuilding the
    # candidate if anything changed. Avoid validating the same
    # full lineage both here and at that final boundary.
    # The first attempt freezes the request the step prepared, from the same
    # reads (the memo is already closed for a retry).
    with reading_memo(step_reads):
        await prepare(refresh_memory=False)


async def _attempt_provider_step(r: _Run, request: _StepRequest, provider_step: _ProviderStep, prepare,
                                 attempt_parts: StreamAttemptParts):
    """One provider attempt: final checks, then process_step on the frozen request."""
    from session.todo import acknowledge_notices
    # Tools may run from here on: nothing below reads through the step's memo.
    request.reads.close()
    if (blocked := provider_step.blocked_result()) is not None:
        return blocked
    if provider_step.frozen is None:
        raise RuntimeError("provider attempt was not checkpointed")
    for contribution in request.contributions:
        # The final re-authorization close to dispatch; a stale request is rebuilt.
        await contribution.verify(model_id=r.model_id, step=r.step,
                                  rebuild=prepare)
    if request.refresh_before_dispatch:
        # Rebuild and checkpoint temporary evidence after any
        # schema discovery/diagnostic awaits, close to dispatch.
        await prepare()
    if (blocked := provider_step.blocked_result()) is not None:
        return blocked
    # The canonical prefix can change while a request is being
    # prepared. Recheck the final owned payload before dispatch.
    frozen = provider_step.frozen
    if frozen is None:
        raise RuntimeError("provider attempt lost its checkpoint before dispatch")
    final_budget, refused, stage_summary = await r.pressure.check_dispatch(
        frozen, prefix=request.prefix,
        load_messages=functools.partial(_load_surface_messages, r),
    )
    if refused is not None:
        if refused.outcome is StepOutcome.COMPACT:
            provider_step.compact = stage_summary
        return refused
    r.ctx.exposure.native_plan = frozen.native_plan
    r.ctx.exposure.native_portable_tools = frozen.native_portable_tools
    r.ctx.exposure.native_portable_system = frozen.native_portable_system
    latency_phase("model_and_tools")
    result = await process_step(
        session_id=r.session_id,
        user_id=r.user_id,
        agent_def=request.agent.definition,
        system=frozen.system,
        llm_messages=frozen.llm_messages,
        tools=frozen.tools,
        model_id=frozen.model_id,
        ctx=r.ctx,
        hooks=request.tools.hooks,
        assistant_info=provider_step.assistant_info,
        before_tools=functools.partial(_prepare_step_runtime, r, provider_step),
        abort=r.abort,
        doom_loop_history=r.turn_tools.doom_loop_history,
        user_variant=frozen.user_variant,
        prompt_tokens=final_budget.input_tokens,
        binding=request.tools.binding,
        attempt_parts=attempt_parts,
        prompt_cache_key=frozen.prompt_cache_key,
        # "required" makes the model pick some tool; the system
        # prompt names which one. Left unset otherwise so ordinary
        # turns can still answer in plain text.
        tool_choice=frozen.tool_choice,
    )
    if (result.outcome is StepOutcome.CONTINUE and result.finish_reason != "aborted"
            and result.usage.get("input") and frozen.native_plan is None):
        # A native request can fall back to a different wire payload inside the adapter.
        from models.message import InputTokenAnchor
        result.input_anchor = InputTokenAnchor(
            prompt_digest=frozen.prompt_shape_digest, message_count=len(frozen.llm_messages),
            estimated_tokens=final_budget.estimated_input_tokens, estimator=final_budget.estimator,
        )
    try:
        acknowledged = await _acknowledge_dispatched_todo_notices(
            session_id=r.session_id,
            notices=request.todo_notice_snapshot,
            result=result,
            abort=r.abort,
            acknowledge=acknowledge_notices,
        )
        if (
            request.todo_notice_snapshot
            and result.outcome is StepOutcome.CONTINUE
            and acknowledged is False
            and not r.abort.is_set()
        ):
            log.warning(
                "Todo notice snapshot changed before acknowledgement; "
                "retaining notices for a later provider step"
            )
    except Exception:
        # Todo notices are ephemeral presentation hints. A failed
        # ack must be at-least-once (repeat later), never
        # at-most-once (silently lost before a provider retry).
        log.warning("Could not acknowledge Todo notices", exc_info=True)
    return result


async def _checkpoint_provider_retry(
    r: _Run,
    provider_step: _ProviderStep,
    attempt_number: int,
    max_attempts: int,
    delay: float,
    retry_result,
) -> None:
    """Persist and publish a retry of this step before its backoff."""
    from agent import recording
    from agent.recording import record as record_trace
    await r.lease.assert_current()
    log.warning(
        "Retryable LLM error in session %s (attempt %s/%s): %s. "
        "Retrying in %.1fs",
        r.session_id,
        attempt_number,
        max_attempts,
        retry_result.retry_reason,
        delay,
    )
    # This is a persisted part of the same Assistant step, not a
    # new empty Assistant Message for each transport attempt.
    await save_part(
        RetryPart(
            id=ascending("part"),
            attempt=attempt_number,
            reason=retry_result.retry_reason,
            usage=step_token_usage(retry_result.usage) if retry_result.usage else None,
            session_id=r.session_id,
            message_id=provider_step.assistant_info.id,
        ),
        is_new=True,
        user_id=r.user_id,
        run_fence=r.run_fence,
    )
    bus.publish(SESSION_STATUS, {
        "userId": r.user_id,
        "sessionId": r.session_id,
        "status": "retry",
        "generation": r.lease.generation,
        "attempt": attempt_number,
        "maxAttempts": max_attempts,
    })
    await record_trace("request.retry_scheduled", {
        "attempt": attempt_number + 1, "max_attempts": max_attempts + 1,
        "reason": retry_result.retry_reason, "wait_ms": delay * 1000,
    }, context=recording.context_of(r.ctx))


async def _close_failed_step(r: _Run, provider_step: _ProviderStep) -> "_StepFlow | None":
    """Close a step whose provider attempts failed; the run ends."""
    # The retry budget is exhausted. Close the one logical Assistant
    # step before settling the Session so reconnect/recovery never sees
    # idle paired with an open tail.
    if provider_step.result.outcome in (StepOutcome.RETRY, StepOutcome.ERROR):
        r.failed = True
        exhausted = provider_step.result.outcome is StepOutcome.RETRY
        public_error = await _close_failed_provider_step(
            provider_step.assistant_info,
            session_id=r.session_id,
            user_id=r.user_id,
            run_fence=r.run_fence,
            step=r.step,
            start_snapshot=provider_step.step_start.snapshot,
            duration=time.monotonic() - provider_step.started_at,
            usage=provider_step.result.usage,
            error_details=provider_step.result.error_details,
            code=r.main_budget.error["code"] if r.main_budget is not None and r.main_budget.error else
                provider_step.error["code"] if provider_step.error is not None else
                provider_step.result.error_code or ("LLM_UNAVAILABLE" if exhausted else "LLM_ERROR"),
            message=(
                provider_step.result.error
                or (
                    "LLM request failed"
                    if exhausted
                    else "LLM response failed"
                )
            ),
        )
        log.error(
            "LLM error in session %s after %s retries: %s",
            r.session_id,
            provider_step.retries,
            provider_step.result.error,
        )
        bus.publish(SESSION_ERROR, {
            "userId": r.user_id,
            "sessionId": r.session_id,
            "generation": r.lease.generation,
            "error": public_error,
        })
        return _StepFlow.BREAK


async def _settle_step_result(result: StepResult, *, structured: bool, workflow, abort, ends_turn):
    """Resolve the next-step decision before the loop persists it and carries tools forward."""
    reply = _StepReply("stop" if structured else result.finish_reason, structured_complete=structured)
    settlement = None if abort.is_set() else workflow.settlement(result.completed_tool_parts)
    reply.guided_complete = settlement is not None
    error = None
    if settlement is not None:
        reply.finish_reason, error = settlement
    if ends_turn and reply.finish_reason in {"tool_calls", "tool-calls"} and not abort.is_set():
        reply.coordinated = await ends_turn()
        if reply.coordinated:
            reply.finish_reason = "stop"
    if abort.is_set() and reply.finish_reason != "stop":
        reply.finish_reason = "aborted"
    return reply, error


async def _apply_step_result(r: _Run, request: _StepRequest, provider_step: _ProviderStep) -> _StepReply:
    reply, error = await _settle_step_result(
        provider_step.result, structured=request.tools.structured is not None and "value" in request.tools.structured,
        workflow=request.tools.catalogue.scope.workflow, abort=r.abort,
        ends_turn=(functools.partial(r.kind_policy.ends_turn, request.tools.assistant_view, r.ctx)
                   if request.tools.assistant_view is not None else None),
    )
    if reply.structured_complete:
        provider_step.assistant_info.structured = request.tools.structured["value"]
    if error is not None:
        r.failed, provider_step.assistant_info.error = True, error
    if r.pressure.count_provider_compaction(reply.finish_reason, candidate_compaction=provider_step.compact):
        public_error = {
            "code": "COMPACTION_FAILED",
            "message": (
                "Context too large and compaction failed. "
                "Please start a new session."
            ),
        }
        provider_step.assistant_info.error = public_error
        reply.finish_reason = "error"
        log.error(
            "Session %s: compaction failed %s times, aborting to "
            "prevent infinite loop",
            r.session_id,
            r.pressure.provider_compact_fail_count,
        )
        bus.publish(SESSION_ERROR, {
            "userId": r.user_id,
            "sessionId": r.session_id,
            "generation": r.lease.generation,
            "error": public_error,
        })
    latency_phase("postprocess")
    r.turn_tools.doom_loop_history.extend(provider_step.result.completed_tool_parts)
    r.turn_tools.continued = continuation_ids(
        provider_step.result.completed_tool_parts, (tool.id for tool in request.tools.provider_tools.values()), r.turn_tools.continued,
    )
    if r.turn_tools.reuse_scope is not None:
        for part in provider_step.result.completed_tool_parts:
            tool_id = getattr(part, "canonical_tool_id", None) or getattr(part, "tool", None)
            if tool_id in request.tools.catalogue.runtime.step_executable_ids:
                r.turn_tools.used_ids.add(tool_id)
    # Older searches are still in the persisted reveal set, at ordinary priority.
    r.turn_tools.fresh_reveals = frozenset(r.ctx.exposure.revealed_ids).difference(
        part.tool for part in provider_step.result.completed_tool_parts if getattr(part, "tool", None)
    )
    return reply


async def _finish_step(r: _Run, request: _StepRequest, provider_step: _ProviderStep) -> None:
    """Persist the step's finish and its file changes, then let context providers record the step."""
    # Step finish with snapshot
    latency_phase("snapshot_after")
    end_snapshot = await snapshot.track(r.session_id, r.sandbox) if provider_step.runtime_prepared else None
    latency_phase("finalize_step")
    await _finish_step_gateway(
        session_id=r.session_id,
        message_id=provider_step.assistant_info.id,
        user_id=r.user_id,
        run_fence=r.run_fence,
        step=r.step,
        snapshot_id=end_snapshot,
        usage=provider_step.result.usage,
        duration=provider_step.result.duration,
    )

    # Notify frontend of file changes if snapshots differ, and record
    # which files this step touched (agent.run_boundaries).
    if provider_step.step_start.snapshot and end_snapshot and provider_step.step_start.snapshot != end_snapshot:
        await record_step_changes(
            r.session_id, user_id=r.user_id, run_fence=r.run_fence, generation=r.lease.generation,
            message_id=provider_step.assistant_info.id, sandbox=r.sandbox,
            start_snapshot=provider_step.step_start.snapshot, end_snapshot=end_snapshot,
        )

    if r.context_runs:
        # A provider's own record of the step (plan mode: the plan card).
        from agent.extensions import ContextStep, context_step_finished
        await context_step_finished(r.context_runs, ContextStep(
            turn=_context_turn(r, r.inputs.turn_input, request.inputs.msgs), ctx=r.ctx, step=r.step), provider_step.assistant_info.id)


async def _record_step_reply(r: _Run, request: _StepRequest, provider_step: _ProviderStep,
                             reply: _StepReply) -> "_StepFlow | None":
    """Decide a follow-through step, close the budget, persist finish and usage."""
    # Decide a bounded follow-through before closing the deadline
    # watcher. A corrective step is still part of the same turn.
    reply.continue_reply = False
    if (reply.finish_reason == "stop" and not reply.structured_complete and not reply.guided_complete and not r.abort.is_set()
            and r.follow_through_nudge is None and provider_step.result.text.strip()
            and r.step < request.agent.definition.max_steps
            and (r.main_budget is None or r.step + 1 < r.main_budget.limits["model_requests"])):
        reminder = await follow_through_reminder(StoppedReply(
            ctx=r.ctx, session_kind=r.session.kind, session_id=r.session_id, user_id=r.user_id,
            text=provider_step.result.text, message_ids=r.run_message_ids, view=request.tools.assistant_view))
        if reminder is not None:
            r.follow_through_nudge = (r.step, reminder)
            reply.continue_reply = True
            log.info("Session %s: incomplete follow-through; one corrective step", r.session_id)

    # Update assistant message metadata
    if r.main_budget is not None and not reply.continue_reply and reply.finish_reason in {"stop", "error", "aborted", "waiting_input"}:
        # Freeze the outcome before committing it; a deadline racing
        # post-turn cleanup must not invalidate an already saved report.
        if not r.abort.is_set():
            try:
                r.main_budget.check()
            except Exception as exc:
                # A spent budget is recorded on main_budget.error, read just below.
                if outcome_of(exc) is not Outcome.END_TURN:
                    raise
        await r.main_budget.close()
        if r.main_budget.error:
            await r.main_budget.reconcile_error()
            provider_step.assistant_info.error = r.main_budget.error
            reply.finish_reason, r.failed = "error", True
    provider_step.assistant_info.finish = reply.finish_reason
    last_finished_tokens = step_token_usage(provider_step.result.usage, input_anchor=provider_step.result.input_anchor)
    last_finished_tokens.context_progress = r.context_stall.dispatched_progress(
        continuing=reply.finish_reason in {"tool_calls", "tool-calls", "waiting_input"},
        portable=provider_step.result.portable_fallback,
    )
    provider_step.assistant_info.tokens = last_finished_tokens
    stalled = (r.context_stall.observe(last_finished_tokens.input, last_finished_tokens.context_progress)
               and reply.finish_reason not in {"stop", "aborted", "waiting_input", "compact", "error"})
    if stalled:
        log.error("Session %s stalled for %s steps", r.session_id, r.context_stall.repeats)
        r.failed = True
        provider_step.assistant_info.finish = reply.finish_reason = "error"
        provider_step.assistant_info.error = {"code": "CONTEXT_STALLED", "message": CONTEXT_STALLED_MESSAGE}
    # The step's finish and its addition to the session-level token_usage (for
    # ContextPanel) commit in one fenced transaction: they were adjacent writes
    # at the step's end, and recovery reads neither counter.
    await update_message_info(
        provider_step.assistant_info,
        user_id=r.user_id,
        run_fence=r.run_fence,
        session_tokens=last_finished_tokens if provider_step.result.usage else None,
    )

    if stalled:
        bus.publish(SESSION_ERROR, {"userId": r.user_id, "sessionId": r.session_id,
                                    "generation": r.lease.generation, "error": provider_step.assistant_info.error})
        return _StepFlow.BREAK



async def _next_step(r: _Run, request: _StepRequest, provider_step: _ProviderStep,
                     reply: _StepReply) -> "_StepFlow | None":
    """Decide whether the run takes another step."""
    # Check result
    log.info(f"Step {r.step} finished: reason={reply.finish_reason}, tool_calls={len(provider_step.result.completed_tool_parts)}, text={len(provider_step.result.text)} chars")
    if reply.structured_complete:
        r.last_assistant_msg = provider_step.assistant_info
        from agent.inbox import has_pending_next_step

        if await has_pending_next_step(r.session_id, user_id=r.user_id):
            return _StepFlow.CONTINUE
        return _StepFlow.BREAK
    if reply.finish_reason == "stop":
        r.completed = (bool(provider_step.result.text.strip()) or reply.coordinated or reply.guided_complete) and not r.abort.is_set()
        if len(request.inputs.msgs) == 1 and is_plain_greeting(r.inputs.last_user):
            r.suggestion_target = None
        else:
            r.suggestion_target = (provider_step.assistant_info.id, r.model_id)
        from models.message import id_to_iso
        r.last_assistant_msg = MessageWithParts(
            id=provider_step.assistant_info.id,
            session_id=r.session_id,
            role="assistant",
            parts=[],
            created_at=id_to_iso(provider_step.assistant_info.id),
        )
        from agent.inbox import has_pending_next_step
        if reply.continue_reply and r.completed:
            return _StepFlow.CONTINUE
        if await has_pending_next_step(r.session_id, user_id=r.user_id):
            return _StepFlow.CONTINUE
        return _StepFlow.BREAK
    elif reply.finish_reason in {"aborted", "waiting_input"}:
        return _StepFlow.BREAK
    elif reply.finish_reason == "error":
        return _StepFlow.BREAK
    elif reply.finish_reason == "compact":
        return _StepFlow.CONTINUE


async def _close_turn_budget(r: _Run):
    """Close the turn budget and give an expired deadline its own terminal step."""
    if r.main_budget is not None:
        await r.main_budget.close()
        if r.main_budget.error:
            await r.main_budget.reconcile_error()
            r.failed, r.completed = True, False
            # Deadline expiry during context preparation/compaction has no
            # active provider step to close. Preserve earlier tool results
            # and commit a separate honest terminal boundary for this input.
            if getattr(r.last_step_info, "error", None) != r.main_budget.error:
                r.step += 1
                r.last_step_info = await create_assistant_message(r.session_id, r.main_budget.turn_id,
                    agent=r.session.agent, model_id=r.model_id, user_id=r.user_id, run_fence=r.run_fence)
                r.run_message_ids.add(r.last_step_info.id)
                await save_part(StepStartPart(id=ascending("part"), step=r.step,
                    session_id=r.session_id, message_id=r.last_step_info.id),
                    is_new=True, user_id=r.user_id, run_fence=r.run_fence)
                await _close_failed_provider_step(r.last_step_info, session_id=r.session_id,
                    user_id=r.user_id, run_fence=r.run_fence, step=r.step, start_snapshot=None,
                    duration=0, **r.main_budget.error)
                bus.publish(SESSION_ERROR, {"userId": r.user_id, "sessionId": r.session_id,
                    "generation": r.lease.generation, "error": r.main_budget.error})
            r.last_assistant_msg = r.last_step_info


async def _finalize_run(r: _Run, request: "_StepRequest | None"):
    """Let turn hooks append what waited for the run, clean up, settle the Inbox and the Session status."""
    from agent.run_fence import LeaseLostError
    from agent.extensions import run_stopping
    from question import runtime as question_runtime
    # Before the Session goes idle, so a racing prompt never meets it
    # (cron/plugin.py appends the scheduled results queued while a turn was
    # open, unless this run leaves its turn waiting for an answer).
    try:
        # A revoked run must not consume callbacks into a turn it no longer owns.
        await question_runtime.assert_current("flush")
        await run_stopping(r.session_id, r.user_id)
    except question_runtime.RunRevoked:
        r.abort.set()
    except LeaseLostError:
        raise
    except Exception as e:
        # What a hook could not append waits for the next run.
        log.debug(f"Run stopping skipped: {e}")

    # set_phase writes only under this exact live lease: it is the check.
    await r.lease.set_phase("finalizing")
    bus.publish(SESSION_FINALIZING, {
        "userId": r.user_id,
        "sessionId": r.session_id,
        "generation": r.lease.generation,
    })

    # Finalization is part of the run's ownership window.  Publishing IDLE
    # before this settled let a new turn start while the old cleanup was
    # still scanning the same transcript; it could then mark the new
    # turn's pending tool cards as interrupted.  Keep the session in the
    # explicit finalizing phase until every read-model cleanup is durable.
    # The cleanup's writes, and the Inbox settlement after it, are fenced.
    latency_phase("finalize_run")
    await _post_loop_cleanup(r)
    from agent.inbox import settle_claimed_inbox_items

    inbox_error = getattr(r.last_step_info, "error", None) if r.last_step_info else None
    last_finish = getattr(r.last_step_info, "finish", None) if r.last_step_info else None
    if r.main_budget is not None and r.main_budget.error:
        outcome = "error"
    elif r.abort.is_set() or last_finish == "aborted":
        outcome = "aborted"
    elif inbox_error is not None or last_finish == "error":
        outcome = "error"
    else:
        outcome = "succeeded"
    inbox_result_id = (
        getattr(r.last_assistant_msg, "id", None)
        or getattr(r.last_step_info, "id", None)
    )
    await settle_claimed_inbox_items(
        r.lease,
        result_message_id=inbox_result_id,
        outcome=outcome,
        error=inbox_error if isinstance(inbox_error, dict) else None,
        # Waiting for input, an interrupted tool, and intermediate stops
        # are not completed logical turns. The transaction also validates
        # the canonical terminal and exact frozen user-source boundary.
        turn_completed=(
            outcome == "succeeded" and not r.failed and not r.abort.is_set()
            and last_finish == "stop" and inbox_result_id is not None and not r.last_reply_truncated
        ),
    )
    run_aborted = r.abort.is_set() and not (r.main_budget is not None and r.main_budget.error)
    if outcome == "succeeded" and not r.failed and not run_aborted and last_finish == "stop":
        try:
            from agent.extensions import finish_execution_space
            await finish_execution_space(r.sandbox)
        except Exception as cache_error:
            # Retain pins on uncertainty; recovery may prove completion
            # later. Never turn a failed cleanup into data loss.
            log.warning("Task cache retained after finalization: %s", type(cache_error).__name__)
    if (outcome == "succeeded" and not r.failed and last_finish == "stop"
            and r.kind_policy.rolling_summary and r.main_budget is not None
            and r.main_budget.mode == "ordinary" and r.config.compaction.auto):
        await _roll_history(r, request)
        await r.lease.assert_current()
    # One transaction settles the turn, sets the Session status and ends the
    # lease, then publishes that status (agent.driver.RunLease.release).
    if not await r.lease.release(ending=await _run_end(r)):
        raise LeaseLostError(f"agent lease lost while settling {r.session_id} generation {r.lease.generation}")
    return r.last_assistant_msg


async def _post_loop_cleanup(r: _Run) -> None:
    """Close dangling tool cards and running Todos, then prune old tool output."""
    from agent.run_fence import LeaseLostError
    from question import runtime as question_runtime
    # Clean up any pending/running tool parts (matching opencode's processor cleanup)
    surface = None
    try:
        surface = await close_dangling_tool_parts(
            r.session_id, user_id=r.user_id, run_fence=r.run_fence, message_ids=r.run_message_ids,
        )
    except LeaseLostError:
        raise
    except Exception as cleanup_err:
        if isinstance(cleanup_err, question_runtime.RunRevoked):
            raise
        log.warning(f"Tool cleanup error: {cleanup_err}")

    # The same problem one level up: a task still flagged in_progress
    # after the loop has exited is claiming to be happening when
    # nothing is. Deliberate stops settle this in session.abort before
    # the loop even notices; this covers every other way a run ends —
    # an error, an exhausted retry, a model that simply stopped without
    # closing its last task.
    try:
        from session.abort import settle_running_todos

        await settle_running_todos(
            r.session_id,
            r.user_id,
            assert_current=r.lease.assert_current,
            generation=r.lease.generation,
        )
    except LeaseLostError:
        raise
    except Exception as todo_err:
        log.warning(f"Todo settle error: {todo_err}")

    # Post-loop: prune old tool outputs, from the surface the card cleanup
    # read when it wrote nothing (the Todo settlement writes no event).
    try:
        await r.pressure.prune_after_run(surface)
    except LeaseLostError:
        raise
    except Exception as prune_err:
        if isinstance(prune_err, question_runtime.RunRevoked):
            raise
        log.warning(f"Tool prune error: {prune_err}")


async def _on_run_revoked(r: _Run):
    """A newer request revoked this run: release quietly."""
    r.abort.set()
    await r.lease.release(ending=await _run_end(r))
    return None


async def _on_lease_lost(r: _Run, e: Exception):
    """A newer generation owns the session: stop without writing its state."""
    log.warning("Stale agent driver stopped session=%s error=%s", r.session_id, e)
    return None


async def _on_run_cancelled(r: _Run):
    """Preserve the run for recovery before the cancellation propagates."""
    r.interrupted = True
    try:
        await _preserve_failed_run(
            r.lease,
            session_id=r.session_id,
            user_id=r.user_id,
            ending=await _run_end(r),
        )
    except asyncio.CancelledError:
        # A repeated cancellation is re-raised below after the shielded
        # marker transaction finishes.
        pass
    except Exception:
        # The still-owned identity was never cleared. Its existing lease
        # deadline remains a durable recovery path when the DB is down.
        log.exception(
            "Could not preserve cancelled agent marker session=%s",
            r.session_id,
        )


async def _on_turn_failed(r: _Run, refusal):
    """Close the turn on a refusal of its input (``Outcome.FAIL_TURN``: a changed plan approval)."""
    from agent.run_fence import LeaseLostError
    r.failed = True
    try:
        await r.lease.assert_current()
        if r.last_step_info is None or r.last_step_info.finish is not None:
            r.step += 1
            r.last_step_info = await create_assistant_message(r.session_id, r.inputs.last_user.id,
                agent=r.session.agent, model_id=r.model_id, user_id=r.user_id, run_fence=r.run_fence)
            r.run_message_ids.add(r.last_step_info.id)
            await save_part(StepStartPart(id=ascending("part"), step=r.step,
                session_id=r.session_id, message_id=r.last_step_info.id),
                is_new=True, user_id=r.user_id, run_fence=r.run_fence)
        await _close_failed_provider_step(r.last_step_info, session_id=r.session_id,
            user_id=r.user_id, run_fence=r.run_fence, step=r.step, start_snapshot=None, duration=0,
            code=refusal.code, message=refusal.message)
        from agent.inbox import settle_claimed_inbox_items
        await settle_claimed_inbox_items(r.lease, result_message_id=r.last_step_info.id,
            outcome="error", error=r.last_step_info.error)
        if not await r.lease.release(session_status=SessionStatus.ERROR.value, ending=await _run_end(r)):
            raise LeaseLostError(f"agent lease lost while settling {r.session_id} generation {r.lease.generation}")
        bus.publish(SESSION_ERROR, {"userId": r.user_id, "sessionId": r.session_id,
            "generation": r.lease.generation, "error": r.last_step_info.error})
        return r.last_step_info
    except Exception:
        await _preserve_failed_run(r.lease, session_id=r.session_id, user_id=r.user_id, ending=await _run_end(r))
        raise


async def _on_run_error(r: _Run, e: Exception):
    """Preserve a failed run for recovery and publish the error."""
    r.failed = True
    log.error(f"Agent loop error for session {r.session_id}: {e}")
    try:
        r.preserved = await _preserve_failed_run(
            r.lease,
            session_id=r.session_id,
            user_id=r.user_id,
            ending=await _run_end(r),
        )
    except Exception:
        # A failed preserve does not clear the driver identity. The
        # original deadline makes it recoverable without publishing a
        # Session state that was not committed atomically.
        log.exception(
            "Could not preserve failed agent marker session=%s",
            r.session_id,
        )
    else:
        if not r.preserved:
            return None
        bus.publish(SESSION_ERROR, {
            "userId": r.user_id,
            "sessionId": r.session_id,
            "generation": r.lease.generation,
            "error": {"message": str(e)},
        })
    return None


async def _run_end(r: _Run):
    """How the run ended, for the release of its lease to settle its turn (``question.runtime.RunEnd``).

    The release or preservation it goes to records the run's terminal fact
    when it commits, so the steps the run left open end here first: a run's
    terminal fact comes after all of its step facts (its tool calls settled
    before the error reached the run). A step this records is not recorded again.
    """
    from agent.recording import record as record_trace
    from question import runtime as question_runtime
    for unfinished_step in sorted(set(r.trace.steps) - r.trace.finished):
        r.trace.finished.add(unfinished_step)
        await record_trace("step.finished", {
            "step": unfinished_step, "status": "cancelled" if r.interrupted or r.abort.is_set() else "failed",
            "reason": "run_ended_before_step_result",
            "duration_ms": (time.monotonic() - r.trace.started[unfinished_step]) * 1000,
            "timing_source": "producer_monotonic",
        }, context=r.trace.steps[unfinished_step])
    budget_error = r.main_budget is not None and r.main_budget.error
    return question_runtime.RunEnd(r.ticket, failed=r.failed, interrupted=r.interrupted, completed=r.completed,
                                   aborted=r.abort.is_set() and not r.interrupted and not budget_error)


async def _close_run(r: _Run):
    """Release everything the run holds, whatever way it ended.

    A run that ended without settling its turn (an error before its handler
    ran, a lost lease) settles it with this release; a release that matches
    nothing leaves it to its new owner or to recovery.

    Then, however it ended, input queued behind the run (a follow-up, a
    steer) is woken now rather than at the next recovery pass. The release
    comes first, so the wake can reserve the next generation; the periodic
    recovery scan is the durable fallback if this process exits in between,
    and the one path for a run left as a recovery marker, whose wake
    finds that marker and leaves it. An interrupted run's process is
    shutting down and wakes nothing.
    """
    ending = await _run_end(r)
    try:
        await _close_run_ticket(r)
    finally:
        await _close_run_lease(r, ending)
        if not r.interrupted:
            from agent.inbox import schedule_inbox_wake
            schedule_inbox_wake(r.session_id, r.user_id)


async def _close_run_ticket(r: _Run) -> None:
    """Close the run's context, budget, trace bindings and question ticket context.

    Its unfinished steps' facts were recorded with its end (``_run_end``).
    """
    from agent.extensions import close_context_runs, current_turn_budget
    from question import runtime as question_runtime
    from session.status import clear_abort
    close_context_runs(r.context_runs)
    if r.failed and r.ctx is not None:
        # A failed run's context keeps no plugin's per-step state: a rejected
        # candidate must not survive as reusable authority. Consumed provider
        # receipts already have their own durable copy.
        r.ctx._plugin_state = {}
    if r.main_budget is not None:
        await r.main_budget.close()
    current_turn_budget.reset(r.budget_context)
    suggest = r.suggestion_target is not None and not r.failed and not r.interrupted and not r.abort.is_set()
    question_runtime.current_run.reset(r.run_context)
    clear_abort(r.session_id, r.abort)
    try:
        if suggest and r.suggestion_target is not None:
            from agent.suggestions import generate_suggestions
            task = asyncio.create_task(question_runtime.run_auxiliary(
                r.ticket, "suggestions", generate_suggestions(r.ticket, *r.suggestion_target)))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)
    finally:
        if r.trace.step_scope is not None:
            r.trace.step_scope.__exit__(None, None, None)
        r.trace.scope.__exit__(None, None, None)


async def _close_run_lease(r: _Run, ending) -> None:
    """Release the run's lease with ``ending``, or preserve it for recovery when the release fails."""
    from agent.driver import reset_current_lease
    from question import runtime as question_runtime
    try:
        if r.lease_context is not None:
            reset_current_lease(r.lease_context)
    finally:
        # Idempotent after a successful release/preserve. On stale-owner
        # paths it retires only the exact old identity; after a handler's
        # release failed it is the last safe atomic settlement, an error
        # unless the run was revoked. Normal success/preserve paths are
        # already closed, while a stale generation cannot match and
        # therefore cannot overwrite status.
        revoked = question_runtime.is_revoked(r.ticket.run_id)
        try:
            await r.lease.release(
                session_status=None if revoked else SessionStatus.ERROR.value,
                ending=ending if revoked else replace(ending, failed=True),
            )
        except Exception:
            log.exception(
                "Could not release agent lease in finalizer session=%s",
                r.session_id,
            )
            try:
                r.preserved = await r.lease.preserve_for_recovery(
                    session_status=SessionStatus.ERROR.value,
                )
                if r.preserved:
                    _publish_session_status(
                        r.session_id,
                        r.user_id,
                        SessionStatus.ERROR,
                        r.lease.generation,
                    )
            except Exception:
                # The existing expiry remains the final durable fallback;
                # preserve retires the local activity even when its own
                # database transaction cannot commit.
                log.exception(
                    "Could not preserve final agent marker session=%s",
                    r.session_id,
                )


#: How a step plans its request once its inputs are claimed, phase by phase;
#: each may end the step early. They run with the step's read memo (``_run_steps``).
_REQUEST_PHASES = (
    _resolve_step_agent,
    _assemble_step_tools,
    _gather_step_context,
    _build_step_system,
    _bind_provider_tools,
    _record_input_calls,
    _measure_tool_payload,
    _size_step_request,
)


@latency_measured_span("context.system_prompt")
async def _build_system_prompt(
    agent_def: AgentDef,
    model_id: str,
    workdir: str = "/workspace",
    user_id: str = "",
    project_id: str = "",
    workspace_id: str = "",
    include_user_memory: bool = True,
    memory_isolated: bool = False,
    session_kind: str | None = None,
    memory_packet: bool = False,
    device_locale: DeviceLocale | None = None,
    prompt_tool_ids: frozenset[str] | None = None,
    model_invocable_skills: frozenset[str] | None = None,
) -> list[str]:
    """Build the system prompt for an LLM call.

    The agent's prompt, the instruction files, then the registered sections
    by order: the workspace's (sandbox/prompt.py, environment first), the
    account identity, the persona, memory, the project brief. The build and
    plan agents share the base prompt (agent/prompts/system.py).
    ``prompt_tool_ids`` is the agent's static eligible tool set; the base
    prompt's tool-specific text is gated on it.
    """
    from agent.extensions import PROMPT_ORDER_PROJECT_BRIEF, PromptRequest, render_prompt_sections
    from agent.prompts.system import BASE_PROMPT_AGENTS
    from agent.subagent_authority import current_frozen_subagent_agent

    locale = device_locale or DeviceLocale()
    local_now = locale.now()
    calendar = f"Today's date: {local_now.date().isoformat()}"
    if locale.timezone:
        calendar += f"\nUser's time zone: {locale.timezone}."
    base_prompt = agent_def.name in BASE_PROMPT_AGENTS
    frozen_subagent = current_frozen_subagent_agent(agent_def.name)
    prompt_request = PromptRequest(
        agent_name=agent_def.name, model_id=model_id, user_id=user_id, project_id=project_id,
        workspace_id=workspace_id, session_kind=session_kind, memory_isolated=memory_isolated,
        include_user_memory=include_user_memory, carries_settings=memory_packet, calendar=calendar,
        language=locale.language, workdir=workdir, base_prompt=base_prompt and frozen_subagent is None,
    )
    # An agent bound to a session kind (the personal assistant) gets the whole
    # prompt its kind assembles (agent.extensions.SessionKindPolicy.system_prompt).
    bound = agent_session_kind(agent_def.name)
    if bound is not None:
        bound_prompt = await bound.system_prompt(prompt_request)
        if bound_prompt is not None:
            return bound_prompt

    parts = []
    if frozen_subagent is not None and frozen_subagent.prompt:
        # A descriptor-bound Task preset is already the exact accepted system
        # prompt plus persona overlay. Names such as build/plan must not route
        # around that durable composition on a cold worker.
        parts.append(frozen_subagent.prompt)
    elif base_prompt:
        from agent.prompts.system import get_system_prompt
        parts.append(get_system_prompt(
            model_id, workspace_id=workspace_id or None, tool_ids=prompt_tool_ids,
            model_invocable_skills=model_invocable_skills,
        ))
    elif agent_def.prompt:
        # Other agents (explore, title, a config-defined one) use their own static prompts.
        parts.append(agent_def.prompt)
    else:
        parts.append("You are a helpful AI coding assistant.")

    # Load instruction files (AGENTS.md, CLAUDE.md, etc.)
    try:
        from session.instruction import instruction_system_with_config
        from core.config import get_config
        instructions = await instruction_system_with_config(get_config(), discover_local=False)
        parts.extend(instructions)
    except Exception as e:
        log.debug(f"Could not load instruction files: {e}")

    # Sections below the project brief render first: the workspace's
    # (environment, local files, how to work in it), then the account identity
    # of the user's own chats (assistant/session_kind.py, order 0), the persona.
    parts.extend(await render_prompt_sections(prompt_request, stop=PROMPT_ORDER_PROJECT_BRIEF))

    # The owner's project brief (project/plugin.py, at PROMPT_ORDER_PROJECT_BRIEF)
    # rarely changes, so it renders first here, before per-turn memory. The most
    # volatile sections come last: keeping them after the cached prefix
    # preserves the prompt cache when they change.
    parts.extend(await render_prompt_sections(prompt_request, start=PROMPT_ORDER_PROJECT_BRIEF))
    return parts


def _queued_request(message: dict) -> bool:
    """A user message the queued-message reminder would wrap (``_insert_reminders``)."""
    if message.get("role") != "user" or message.get("_synthetic") or message.get("_ignored"):
        return False
    text = message.get("content", "").strip()
    return bool(text) and not text.startswith("<system-reminder>")


async def _run_trigger_id(r: _Run) -> str | None:
    """The message that started this run, as its Driver generation records it.

    Read once per step while its request is prepared (``db.read_memo``).
    """
    from db.read_memo import memoized

    async def read():
        from agent.driver import get_driver_state
        state = await get_driver_state(r.session_id)
        if state is None or state.run_id != r.lease.run_id or state.generation != r.lease.generation:
            return None
        return state.trigger_message_id
    return await memoized(("run_trigger", r.session_id, r.lease.run_id, r.lease.generation), read)


async def _own_request_index(r: _Run, messages: list[dict], user_positions: dict[str, int]) -> int | None:
    """Find the Driver's trigger among the actual user inputs after the last assistant step."""
    last = max((i for i, msg in enumerate(messages) if msg.get("role") == "assistant"), default=-1)
    if last < 0 or not any(_queued_request(msg) for msg in messages[last + 1:]):
        return None
    return user_positions.get(await _run_trigger_id(r))


def _insert_reminders(messages: list[dict], *, last_finished_id: str | None,
                      own_request_index: int | None) -> list[dict]:
    """Wrap newly queued inputs, excluding the input that triggered this run."""
    result = list(messages)
    # Wrap queued user messages after the last assistant message with system-reminder
    # (matching opencode's ephemeral wrapping of queued user messages)
    if last_finished_id:
        # Find the index of the last assistant message in the conversation
        last_assistant_idx = -1
        for i, msg in enumerate(result):
            if msg.get("role") == "assistant":
                last_assistant_idx = i

        # Any user messages after the last assistant message are "queued" messages
        if last_assistant_idx >= 0:
            for i in range(last_assistant_idx + 1, len(result)):
                msg = result[i]
                if msg.get("role") == "user":
                    # Skip synthetic/ignored messages (plan_enter/plan_exit transitions)
                    if msg.get("_synthetic") or msg.get("_ignored") or i == own_request_index:
                        continue
                    text = msg.get("content", "").strip()
                    if text and not text.startswith("<system-reminder>"):
                        result[i] = dict(msg)
                        result[i]["content"] = (
                            "<system-reminder>\n"
                            "The user sent the following message:\n"
                            f"{text}\n\n"
                            "Please address this message and continue with your tasks.\n"
                            "</system-reminder>"
                        )

    # Strip internal metadata before returning to LLM
    for msg in result:
        msg.pop("_synthetic", None)
        msg.pop("_ignored", None)

    return result
