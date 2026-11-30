"""Kernel extension points and the registry an entry point builds.

The contracts are described in ``docs/kernel-refactor/plugin-interfaces.md``.
The kernel defines every interface here and never imports a plugin: an entry
point (``main.py``) builds one ``KernelExtensions``, lets each plugin register
into it, and installs it for the process. Without an installed registry the
accessor returns an empty one whose ports do nothing, so the kernel runs with
no plugin at all.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from typing import (TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, ContextManager, Iterator, Mapping, Protocol, Sequence,
                    runtime_checkable)

from core.log import create_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from db.models.agent_event import AgentEvent

log = create_logger("agent.extensions")


# ---------------------------------------------------------------------------
# Interfaces
# ---------------------------------------------------------------------------


class TurnObserver(Protocol):
    """Delivery tier 1: after the caller's commit, in process, at most once.

    A fact recorded with ``db`` is delivered only when that session's outermost
    transaction commits and is dropped on rollback; one without ``db`` is
    delivered now. Implementations never raise.
    """

    async def record(self, type: str, data: dict, *, context: Any = None, db: Any = None,
                     event_id: str | None = None, occurred_at: Any = None) -> None: ...

    def record_stream(self, context: Any, event: dict) -> None: ...

    def emit(self, type: str, data: dict, *, context: Any = None, event_id: str | None = None) -> Any: ...

    def emit_control(self, control: dict, *, db: Any = None) -> Any: ...


class RecordingIdentity(Protocol):
    """The observer's own identity of a write; opaque to the kernel beyond ``derive``/``to_dict``.

    The ``*_in_tx`` methods read or write the business row they are handed in
    the caller's transaction (the recording markers); they never touch the
    observer's own storage.
    """

    def enabled(self, user_id: str | None = None) -> bool: ...
    def current(self) -> Any: ...
    def bind(self, context: Any) -> ContextManager: ...
    def new_identity(self, user_id: str, session_id: str, **fields) -> Any: ...
    def parse_identity(self, saved: Any) -> Any: ...
    def saved_identity(self, saved: Any) -> dict: ...
    def markers(self, saved: Any) -> dict: ...
    async def session_identity(self, db, user_id: str, session_id: str, **ids) -> Any: ...
    async def activity_identity(self, db, user_id: str, session_id: str, *, saved: dict | None = None,
                                **ids) -> Any: ...
    async def mark_recording_in_tx(self, db, execution, *, user_id: str, session_id: str, context) -> None: ...
    async def paused_in_tx(self, db, context) -> bool: ...
    async def baseline_candidate_in_tx(self, db, *, user_id: str, session_id: str, context,
                                       pause: bool = False) -> None: ...
    async def capture_asset_ids_in_tx(self, db, context, asset_ids, *, role: str) -> dict: ...
    def context_of(self, ctx) -> Any: ...
    def attach(self, ctx, context) -> None: ...
    async def context_for_tool(self, ctx) -> Any: ...
    def public_value(self, value: Any) -> Any: ...
    def tool_schema(self, tool_info, name: str) -> dict: ...
    def requested_tool_schema(self, ctx, name: str, tool_info=None) -> tuple[dict, str]: ...
    def timestamp(self, value) -> str | None: ...


class Recorder(TurnObserver, RecordingIdentity, Protocol):
    """What the registry's single recorder slot holds this round."""


class ModelCall(Protocol):
    """Observer of one provider request, opened before it is sent."""

    context: Any
    finished: bool

    def stream_chunks(self, stream, block_builder: Callable[[Any], list]) -> AsyncIterator: ...
    async def chunk(self, raw: Any, *, blocks: list | None = None) -> None: ...
    async def capture_usage(self, usage: dict) -> None: ...
    async def finish(self, status: str, *, reason: str | None = None, error: BaseException | None = None) -> None: ...
    async def route_changed(self, reason: str) -> None: ...


class ToolBody(Protocol):
    """Observer of one tool call's output."""

    closed: bool
    finished: bool

    async def update(self, output: str) -> None: ...
    async def finish(self, output: Any, **fields: Any) -> None: ...
    async def close(self) -> None: ...


class CallWrapper(Protocol):
    """Sees every model call and tool body, their results and usage."""

    async def begin_model_call(self, ctx, *, purpose: str, model_id: str, payload: Mapping,
                               capture_level: str) -> ModelCall: ...
    def chunk_blocks(self, kind: str) -> Callable[[Any], list]: ...
    async def capture_billing(self, context, meter, usage, credits, purpose: str) -> None: ...
    def bind_model_billing(self, ctx, meter) -> None: ...
    def active_request(self, ctx) -> Any: ...
    def note_model_attempt(self, ctx, attempt: int) -> None: ...
    def media_capture(self, ctx, enabled: bool) -> tuple[dict | None, dict | None]: ...
    def note_tool_request(self, ctx, tool_info, provider_call_id, arguments_raw) -> None: ...
    def pending_tool_request(self, ctx) -> tuple: ...
    def begin_tool_body(self, ctx, context, *, tool: str, owner: Any, stopped=None) -> ToolBody: ...
    def tool_body(self, ctx, context, *, tool: str, owner: Any) -> ToolBody: ...
    def running_tool_body(self, ctx) -> ToolBody | None: ...
    def retain_full_output(self, ctx, output: str | None) -> None: ...
    def retained_output(self, ctx, fallback: str) -> str: ...


class TimingPort(Protocol):
    """Opens a run timer (``core.timing.RunTimer``) per run and per speculative dependency."""

    def start_run(self) -> Any: ...
    def finish_run(self, timer, *, session_id: str, run_id: str | None, ended: float) -> None: ...
    def start_dependency(self, parent: Any) -> Any: ...


class Meter(Protocol):
    """One model call's open meter (``ModelMeter.start``).

    The kernel awaits ``finish(usage)`` once per call, shielded from
    cancellation, and reads ``finished`` to settle an abandoned stream with the
    usage observed so far. ``finish`` returns the call's credits, or None when
    it could not price them.
    """

    finished: bool

    async def finish(self, usage: dict | None) -> Any: ...


class ModelMeter(Protocol):
    """Admits and meters every model call (``agent.llm.stream_llm``, ``metered_completion``).

    ``start`` runs after the run checks (current run, Task hold) and before the
    request is built: it refuses the call by raising (nothing is sent), returns
    None to leave it unmetered, or opens its ``Meter``. Admission and opening
    are one step so one transaction can check the balance and record the call.
    ``long_context_cutoff`` is the input size above which the model's calls
    cost more (compaction summarises before it); None when there is none.
    """

    name: str

    async def start(self, *, model_id: str, session_id: str | None, user_id: str | None,
                    message_id: str | None, kind: str) -> Meter | None: ...

    def long_context_cutoff(self, model_id: str) -> int | None: ...


@runtime_checkable
class RecoveryHook(Protocol):
    """Runs in registration order after the kernel's Driver, Inbox and Task recovery, before its effect scan."""

    name: str

    async def recover(self) -> int: ...


#: The project brief's order (project/plugin.py). A section whose ``order`` is
#: lower renders after the kernel's static parts and the account identity,
#: before the brief; the others render after it, at the end.
PROMPT_ORDER_PROJECT_BRIEF = 500


@dataclass(frozen=True, slots=True)
class PromptRequest:
    """What a prompt section sees of one system prompt assembly (``agent.loop._build_system_prompt``)."""

    agent_name: str
    model_id: str
    user_id: str = ""
    project_id: str = ""
    workspace_id: str = ""
    session_kind: str | None = None
    # The agent loop fills these from the registered isolation policies and the
    # step's context contributions (docs/kernel-refactor/memory-stage2-3.md).
    memory_isolated: bool = False
    include_user_memory: bool = True
    #: A step contribution carries the account settings (``Contribution.carries_settings``).
    carries_settings: bool = False
    #: The kernel's calendar line (date, time zone, accepted time) and the device language.
    calendar: str = ""
    language: str | None = None


class PromptSection(Protocol):
    """A system prompt section rendered per assembly; None or "" adds nothing.

    Optional ``required = True``: the section's exception reaches the caller
    instead of skipping the section.
    """

    name: str
    order: int

    async def render(self, request: PromptRequest) -> str | None: ...


class ToolCatalog(Protocol):
    """The platform's built-in tools, registered by ``register_builtin_tools()`` before any pack's.

    Catalogs register in registration order, each in the order it lists. A
    catalog that cannot list its tools fails the registration (an import error
    of a built-in tool stops startup, as it did when the registry imported them).
    """

    name: str

    def tools(self) -> list: ...


class ToolPack(Protocol):
    """A group of tools: registered with the built-ins, narrowed per step, checked before each call.

    A pack whose ``tools()`` fails stops startup (``pack_tools``). Optional
    ``withholds``: tool ids beyond its own that ``admit`` may withhold (another
    product's tools of the same capability); when ``admit`` fails the kernel
    withholds them with the pack's own tools.
    """

    name: str
    capability: str | None

    def tools(self) -> Mapping[str, Any]: ...

    def admit(self, tools: dict[str, Any], *, user_id: str | None) -> dict[str, Any]:
        """The step's resolved tools without the ones this pack does not offer now."""

    async def before_call(self, tool_id: str, args: dict, ctx) -> Any:
        """A refusal (``ToolResult``) of this call, or None to go on to the permission policy."""


# Tool pipeline (docs/kernel-refactor/tool-pipeline.md). One tool body runs as:
# guards -> admissions -> (body clock starts) -> wrappers around the body -> finishers.
# Every stage runs in its own transaction or none, never in the caller's.
#
# Each runs once per call, wherever the call comes from. ``define_tool`` runs
# all four for a call nobody dispatched (a direct call). ``ToolHooks``, which
# dispatches every model, Batch and nested call, runs them itself
# (``staged_tool_call``): the guards when it prepares the call (an early
# refusal, before permission is asked) and again right before the admissions
# (a hold committed while permission was asked still refuses the body), the
# admissions once, the wrappers around the body once, and the finishers on a
# body that has none of its own; a ``define_tool`` body it calls runs only its
# finishers, on its own result before truncation.


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One tool call as the pipeline stages see it."""

    tool_id: str
    #: The arguments as the model sent them, before validation.
    args: Any
    #: The call's ``ToolContext``.
    ctx: Any
    part_id: str = ""


class ToolGuard(Protocol):
    """A dispatch guard: it can only refuse, by raising; it never grants anything.

    Run by ``ToolContext.assert_dispatch_allowed()`` in registration order, the
    first refusal stops the rest. ``propagates`` (optional) names the exception
    types a refusal raises; generic tool error handlers re-raise them instead of
    reporting them as the tool's own error (``tool_control_exceptions``).
    """

    name: str

    async def check(self, ctx) -> None: ...


class ToolAdmission(Protocol):
    """Pre-execute: admits one body after the guards passed, before its clock starts.

    Registration order; an exception refuses the call (nothing has started).
    """

    name: str

    async def admit(self, call: ToolCall) -> None: ...


class ToolWrapper(Protocol):
    """Execute: wraps the body. Lower ``order`` wraps outside higher; equal orders by registration."""

    name: str
    order: int

    async def wrap(self, call: ToolCall, proceed: Callable[[], Any]) -> Any: ...


class ToolFinisher(Protocol):
    """Post-execute: sees a body's result (never its exception) and returns the result to keep."""

    name: str

    async def finish(self, call: ToolCall, result: Any) -> Any: ...


# Question continuations (question/continuation.py). An answered or dismissed
# durable question is applied inside the transaction that locked its Session;
# every handler receives that transaction's ``db`` and writes only through it.


@dataclass(slots=True)
class AnsweredQuestion:
    """What a continuation handler sees of one question row being applied."""

    questions: list
    answers: list
    #: The tool part's metadata so far (questions, answers, ids, reply reference,
    #: attachments); a handler merges its own fields into the result it returns.
    metadata: dict
    #: ``{"command_id", "reply_id"}`` when a recorded reply decided it, else {}.
    reply_ref: dict
    command: Any = None


class ContinuationHandler(Protocol):
    """Applies one ``continuation["kind"]`` for both answered and dismissed rows.

    Returns ``(tool result, bus events to publish after commit)``. Raising
    ``ValueError`` fails the continuation (the caller reports it to the user).
    ``question.ask`` accepts only the kernel's kinds and registered ones.

    Optional: ``tools``, the tools whose own call may ask a question of this
    kind (``question.ask`` checks the call's part against them; no other
    handler may name the same tool); ``asked(session)``, keys saved with the
    continuation when such a question is asked.
    """

    kind: str

    async def apply_locked(self, db, session, row, answer: AnsweredQuestion) -> tuple[dict, list[dict]]: ...


class AnswerInterpreter(Protocol):
    """Reads an answered ``kind == "question"`` row; the first non-None result wins.

    Tried by ``order`` (then registration) after attachments were accepted and
    before the kernel's plain answer text. None means "not mine".
    """

    name: str
    order: int

    async def interpret_locked(self, db, session, row, answer: AnsweredQuestion) -> dict | None: ...


class AnswerGate(Protocol):
    """Checks a user's answer to a durable question; registration order, every gate runs.

    ``check`` runs before anything applies or takes over the answer (no
    transaction; raising refuses it and the exception reaches the caller).
    ``accepted_locked`` runs once the answer is accepted, inside the transaction
    that locked the Session: it may only change the Session row it is handed,
    never do I/O.
    """

    name: str

    async def check(self, session_id: str, questions: list, answers: list) -> None: ...

    def accepted_locked(self, session, questions: list, answers: list) -> None: ...


# Question and approval interaction (docs/kernel-refactor/plugin-interfaces.md).
# A product takes part in a durable question's life without the kernel importing
# it: it binds a question when it is asked, filters what is read, may take a reply
# over, verifies and settles its decision around the continuation, keeps a
# decision across a new turn, holds the saved answers or queues their resume.
# Permission requests have their own small interface; the question runtime's run
# ends are two methods of ``RunParticipant``. Every hook runs exactly where the
# kernel used to call the product, in the same transaction and after the same locks.


@dataclass(frozen=True, slots=True)
class RecordedDecision:
    """A product's record of the reply that decided a question (``QuestionInteraction.verify_locked``)."""

    command_id: str
    reply_id: str
    #: The reply's source kind, saved as ``origin`` in the tool result's ``reply_ref``.
    origin: str
    #: The product's own record of the decision. It is handed back to the same
    #: interaction once the row applied, and to continuation handlers as
    #: ``AnsweredQuestion.command``.
    record: Any = None


class QuestionInteraction(Protocol):
    """A product's part in the life of a durable question (``question/``).

    Every method is optional: at each call point the kernel calls, in registration
    order, every registered interaction that defines it. Methods ending in
    ``_locked`` run inside the kernel transaction that locked the question's
    Session row (``question.runtime.transaction``, or the transaction a
    ``take_reply`` opened before it called ``resolve_locked``). They write only
    through ``db``; never commit or open another database session; lock only the
    product's own rows, after the Session row (Session, then product rows, then
    the Driver state). Their exceptions reach the caller and roll the transaction
    back. A product keeps its data on the row under its own ``row.continuation``
    keys; the kernel merges what a method returns.
    """

    name: str

    async def bind_locked(self, db, session, execution, row) -> Mapping[str, Any] | None:
        """``ask``: right after the row is inserted, before it is recorded.

        Returns keys merged into ``row.continuation``; raising refuses the question.
        """

    async def waiting_locked(self, db, session, row) -> None:
        """``ask``: at the end of that transaction, once the card is shown and the status set."""

    def deadline_changed(self, row) -> Mapping[str, Any] | None:
        """The kernel brought ``row.expires_at`` forward (``fold``): keys merged into ``row.continuation``."""

    async def changed_locked(self, db, row, event: str) -> None:
        """Before the kernel records a change of the row (``question.asked``, ``question.resolved``,
        ``question.draft_saved``, ``question.cancelled``), and after an apply failed
        (``question.apply_failed``)."""

    async def check_read(self, db, row) -> None:
        """A detail read, a reply (both before any lock) or a draft save (under the lock): raise to refuse it."""

    async def visible(self, db, row) -> bool:
        """The pending list, in its own read: False leaves the row out."""

    async def take_reply(self, row, *, answers, attachments, **binding) -> dict | None:
        """After the answer gates, before the kernel locks anything.

        A receipt when the product took the reply over (it locks in its own
        transaction and calls ``question.question.resolve_locked``); None when it
        is not the product's row. ``binding`` is the reply's remaining keywords.
        """

    async def owns_reply_locked(self, db, row) -> bool:
        """In the kernel's own reply transaction: True refuses the reply (the row became the product's)."""

    async def resolved_locked(self, db, row) -> None:
        """``resolve_locked``: after the resolution was recorded, before the turn resumes."""

    def detachable(self, row, session) -> bool:
        """Whether the product keeps this decision alive across a new turn (``row.detached``)."""

    async def finish_detached_locked(self, db, session, execution, row, *, enqueue: bool) -> None:
        """``resolve_locked`` of a detached row the product keeps: apply the saved choice."""

    async def superseded_locked(self, db, session, execution, row) -> bool:
        """``invalidate_locked`` for a new turn: True when the product kept the row (the kernel leaves it)."""

    async def invalidated_locked(self, db, row) -> None:
        """``invalidate_locked``: the kernel is about to cancel or supersede the row (its status is unchanged)."""

    # A product hold that keeps every saved answer pending is a ``HoldCheck`` at
    # ``HoldPoint.ANSWER_APPLY``, asked at the same place (``apply_answers``,
    # before any row).

    async def verify_locked(self, db, session, execution, row) -> RecordedDecision | None:
        """``apply_answers``, before the row applies: the decision it applies with, or None.

        Raise ``question.question.QuestionGone`` to void the row (no answer applies).
        """

    async def apply_failed_locked(self, db, row, error_code: str) -> bool:
        """The row's saved answer will not apply: settle the product's decision; True when it had one."""

    async def applied_locked(self, db, row, decision: RecordedDecision) -> None:
        """After the row applied with the decision this interaction verified."""

    def resumes_through_inbox(self, session) -> bool:
        """An answered turn of this session resumes through an Inbox input, not a direct run."""

    async def queue_resume_locked(self, db, session, execution, generation: int) -> None:
        """Queue that input (``agent.inbox.accept_inbox_item_locked``); the kernel wakes the Inbox after commit."""


class AnswerExtra(Protocol):
    """A named value a reply may carry beside its answers: ``question.reply(..., <name>=value)``.

    None means not given. The methods run in the reply's order: ``check`` before
    the reply is taken over or locked, the others inside ``resolve_locked``.
    ``ValueError`` refuses the reply.
    """

    #: The keyword the reply carries it as.
    name: str

    def check(self, row, value) -> None:
        """Before the answer gates: whether this row takes the value at all."""

    def prepare(self, row, answers: list | None, value) -> Any:
        """Right after the answers were validated: the value to keep."""

    def same(self, row, prepared) -> bool:
        """The row was already resolved: whether it kept this value (False is a conflict)."""

    def continuation(self, row, prepared) -> Mapping[str, Any]:
        """Keys merged into ``row.continuation`` with the answer."""


# The question runtime's run ends (a stop of an exact run, a finished run) are
# two methods of ``RunParticipant`` below, beside the driver's reservation hooks.


class ApprovalInteraction(Protocol):
    """A product's part in a permission request's life (``permission/permission.py``).

    Every method is optional (registration order). None runs in a kernel
    transaction; each opens its own. A request a product bound carries the
    binding in ``request.assistant`` and waits on ``consume`` instead of a reply
    in this process.
    """

    name: str

    async def register(self, request) -> Any:
        """Before the request is published: the request to wait on, or None to keep it."""

    async def waiting(self, request, ticket) -> None:
        """The person is being asked. A failure is logged; the wait goes on."""

    async def resolved(self, request_id: str, user_id: str) -> None:
        """The wait ended, decided or not. A failure is logged."""

    async def take_reply(self, request_id: str, action: str, message: str | None, user_id: str,
                         **binding) -> dict | None:
        """Before the kernel reads its own copy: a receipt when the product took the reply over."""

    async def refuse_reply(self, request) -> None:
        """A reply the product did not take: raise to refuse it."""

    async def consume(self, request) -> dict | None:
        """A bound request's wait polls this: the decision once there is one.

        Raise ``permission.permission.PermissionUnavailableError`` when it can no
        longer be decided; any other exception is retried after ``application_failed``.
        """

    async def application_failed(self, request) -> None: ...

    async def close(self, request) -> None:
        """A bound request's wait ended without a decision."""


# Per-turn context (docs/kernel-refactor/memory-stage2-3.md). A context provider
# adds a step's per-turn input: text on the newest user message, the account
# settings in the system prompt, and the turn's read scope. A contribution is
# ephemeral: rebuilt each step, re-authorized before each request is frozen and
# again close to dispatch, never saved as history, never shown to compaction.

#: ``ContextProvider.failure``: what an exception or the time limit of ``contribute`` does.
CONTEXT_FAILURE_SKIP = "skip"        # the step goes on without this provider
CONTEXT_FAILURE_STATUS = "status"    # the provider's ``unavailable`` contribution: a status the model discloses
CONTEXT_FAILURE_RAISE = "raise"      # the error reaches the run, which ends the turn
CONTEXT_FAILURES = frozenset({CONTEXT_FAILURE_SKIP, CONTEXT_FAILURE_STATUS, CONTEXT_FAILURE_RAISE})


@dataclass(frozen=True, slots=True)
class ReadScope:
    """How much of the conversation a step's requests carry: a hard gate the kernel applies and logs."""

    #: False: every request of the step starts at the turn's newest user message.
    history: bool = True
    #: Why, for the log (for example ``read_policy:no_history``).
    reason: str = ""


FULL_HISTORY = ReadScope()


@dataclass(frozen=True, slots=True)
class ContextTurn:
    """A turn as a context provider sees it once its newest user message is known."""

    session: Any
    session_id: str
    user_id: str
    run_id: str
    #: The model the run would use now (a step may still change it).
    model_id: str
    user_message: Any
    #: The model surface the turn was claimed from (``MessageWithParts``).
    history: Sequence[Any]
    #: ``core.config.OpenBoxConfig``.
    config: Any


@dataclass(frozen=True, slots=True)
class ContextStep:
    """One step of a turn: the turn and the step's ``ToolContext``."""

    turn: ContextTurn
    ctx: Any
    step: int


class Contribution(Protocol):
    """One provider's input to a step's requests. Ephemeral: never persisted as history."""

    #: Prepended to the newest user message of each request the step sends; never to compaction's.
    fragment: str
    #: The contribution carries the person's context for the turn, so the system prompt
    #: leaves out the legacy static user context (``PromptRequest.include_user_memory``).
    replaces_user_context: bool

    def carries_settings(self) -> bool:
        """The account settings ride on ``system()``; the prompt leaves its own settings section out."""

    def read_scope(self) -> ReadScope: ...

    def render(self) -> None:
        """Render ``fragment`` (once the step's system prompt is built)."""

    def system(self, parts: list[str]) -> list[str]:
        """The system prompt parts this request is frozen with."""

    async def refresh(self) -> None:
        """Re-authorize before a request is frozen; ``fragment`` and ``system`` follow the result."""

    async def verify(self, *, model_id: str, step: int, rebuild: Callable[[], Awaitable[None]]) -> None:
        """The final check close to dispatch; calls ``rebuild()`` when the frozen request is stale."""


class ContextRun(Protocol):
    """One provider's state for one run: opened with the run, closed when it ends."""

    def prefetch(self, turn: ContextTurn) -> None:
        """Start the turn's work early, at most once per turn. Must not block."""

    async def contribute(self, step: ContextStep) -> Contribution | None: ...

    async def unavailable(self, step: ContextStep, error: BaseException) -> Contribution | None:
        """What a ``status`` provider contributes when ``contribute`` failed or ran out of time."""

    def close(self) -> None: ...


class ContextProvider(Protocol):
    """Registered once; the kernel opens one ``ContextRun`` per agent run.

    ``failure`` is one of ``CONTEXT_FAILURES``. ``time_limit`` (seconds) bounds
    ``contribute``; None leaves the bound to the provider. Optional:
    ``claimed(lease, batch)`` when a woken run claims its input, before it starts.
    """

    name: str
    failure: str
    time_limit: float | None

    def open_run(self, session_id: str) -> ContextRun: ...


class ContextIsolation(Protocol):
    """A persistent session policy that cuts a session off from the person's own context.

    An isolated session gets none of ``withheld`` (tool names or ids), and the
    kernel leaves the person's account identity out of what it builds for it.
    """

    name: str
    withheld: frozenset[str]

    def isolated(self, session) -> bool: ...


class TransientOutput(Protocol):
    """Tool results whose text is only ever read fresh: history keeps references, never the text.

    Applies to records saved before the rule too, so it is registered with the
    obligations that stay when the feature that writes such results is left out.
    ``tool_ids`` are the tools whose parts it may declare transient: it is asked
    only about those, and when it fails it fails closed only for them.
    """

    name: str
    tool_ids: frozenset[str]

    def operation(self, tool: Any, part: Mapping[str, Any]) -> str | None:
        """The transient read a tool part (or a batch of calls) performed, or None; asked only for ``tool_ids``."""

    def guard(self, part: dict, *, verified: bool) -> dict:
        """A request's copy of ``part``: unchanged only when ``verified`` by a history projection."""


class HistoryProjection(Protocol):
    """Re-reads transient tool evidence of a request's history under current permissions.

    Returns detached messages; saved history is never changed. Called with the
    step's ``ctx``, or (compaction) with the session and user only.
    """

    name: str

    async def project(self, messages: list, *, ctx=None, session_id: str | None = None,
                      user_id: str | None = None, for_compaction: bool = False) -> list: ...

    def needs_refresh(self, messages: Sequence[Any]) -> bool:
        """The projected history holds evidence that must be re-read again close to dispatch."""


@dataclass(frozen=True, slots=True)
class Settlement:
    """One driver generation's Inbox settlement, inside the transaction that settles it."""

    #: The Session row, locked for this write.
    session: Any
    lease: Any
    result_message_id: str | None
    #: The settled ``AgentInboxItem`` rows, in claim order.
    inbox_rows: list
    outcome: str
    #: A completed logical turn: it succeeded, finished with "stop" and has a result Message.
    turn_completed: bool
    now: Any


class SettlementParticipant(Protocol):
    """Runs inside the kernel's settlement transaction, after the kernel's own writes.

    It writes only through ``db``. Its exception reaches the caller and rolls
    the settlement back, as the kernel's own failures do.
    """

    name: str

    async def settled_locked(self, db, settlement: Settlement) -> None: ...


# Typed outcomes, Task holds, run participants and turn policies
# (docs/kernel-refactor/plugin-interfaces.md). A plugin declares what its
# exceptions mean; the kernel keeps, per call site, what each meaning does there.


class Outcome(StrEnum):
    """What a plugin's exception asks of the kernel, wherever it is raised."""

    #: The work is held (a paused or canceled Task): stop dispatching; what was
    #: running closes as aborted, and the work waits to be resumed.
    ABORT = "abort"
    #: The turn's own limit is spent (its budget or deadline): stop now; the
    #: loop settles the turn as failed with the guard's error. A site that
    #: closes its own operation on a refusal never absorbs it.
    END_TURN = "end_turn"
    #: The turn's input is no longer valid (a reviewed plan changed): close the
    #: turn as failed with this error; recovery does not retry it.
    FAIL_TURN = "fail_turn"
    #: This request or call is refused: the site closes what it was doing with
    #: the refusal's code and message (a step error, a blocked tool, no sandbox).
    FAIL_STEP = "fail_step"


#: The outcomes a site that closes its own operation on any refusal handles
#: alike (a degraded sandbox, a step error, a rejected summary). END_TURN is not
#: one of them: it always reaches the loop, which settles the turn.
REFUSALS = frozenset({Outcome.ABORT, Outcome.FAIL_TURN, Outcome.FAIL_STEP})


@dataclass(frozen=True, slots=True)
class Refusal:
    """One exception as the kernel reads it: its outcome, a stable code and the public message."""

    outcome: Outcome
    code: str
    message: str
    plugin: str = ""
    #: A tool call it stops: the card's title, and its error before and after
    #: the body started (both default to ``message``).
    title: str = ""
    not_started: str | None = None
    started: str | None = None

    def tool_error(self, started: bool) -> str:
        text = self.started if started else self.not_started
        return self.message if text is None else text


class StepRefused(Exception):
    """The kernel's own refusal of one request (``Outcome.FAIL_STEP``) with a stable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class OutcomeClassifier(Protocol):
    """Reads a plugin's exception; None means "not mine". Registration order, first answer wins.

    Never raises and does no I/O: it runs in exception handlers. One that raises
    anyway is logged and counts as "not mine" (``refusal_of``).
    """

    name: str

    def classify(self, error: BaseException) -> Refusal | None: ...


class HoldPoint(StrEnum):
    """Where the kernel asks whether a Session's automatic work is held."""

    #: ``driver.reserve_run``: the caller's transaction, after the Session row
    #: lock and before the driver state lock (``lock=True``).
    RUN_RESERVE = "run_reserve"
    #: ``driver.reserve_recovered_run``: the same, taking over an expired run.
    RUN_RECOVER = "run_recover"
    #: ``session.agent_event_log.checkpoint_model_request``: the checkpoint's
    #: write transaction, after the kernel prepared the Session row.
    CHECKPOINT = "checkpoint"
    #: Inbox claims (``agent.inbox``): the claim transaction, Session locked.
    INPUT_CLAIM = "input_claim"
    #: A durable question's saved answers (``question.continuation.apply_answers``):
    #: the apply transaction, after the Session row lock and before any question
    #: row is read (``lock=True``). A hold keeps every saved answer pending, applied
    #: later, so a check returns one here only for a state that defers answers.
    ANSWER_APPLY = "answer_apply"
    #: ``loop._start_run``: own transaction; a hold aborts the run before its sandbox.
    RUN_START = "run_start"
    #: ``loop._claim_step_inputs``: own transaction, before each step claims input.
    STEP = "step"
    #: ``llm.stream_llm`` / ``metered_completion``: own transaction, before the
    #: meter opens and again just before dispatch (``ChannelDeps.dispatch_allowed``).
    MODEL_REQUEST = "model_request"
    #: Delivering a claimed input's attachments (``agent.inbox``): own transaction.
    ATTACHMENTS = "attachments"
    #: The lease monitor (``driver.RunLease.abort_was_requested``): own read, observe only.
    HEARTBEAT = "heartbeat"


@dataclass(frozen=True, slots=True)
class Claim:
    """A token a plugin issues and only it reads; the kernel passes it through an entry point.

    ``reserve_run(claims=...)`` hands it to the hold checks and the run
    participants of that reservation (for example, the Task resume command that
    is exempt from its own Task's "resuming" hold). The hold check or run
    participant that carries a claim out declares its ``(plugin, kind)`` in
    ``claim_kinds``; ``reserve_run`` refuses a claim none of them declares
    (``UnhandledClaim``), since nothing would act on it.
    """

    plugin: str
    kind: str
    id: str = ""


class UnhandledClaim(ValueError):
    """A reservation carries a claim no registered hold check or run participant carries out."""


class HoldCheck(Protocol):
    """Persisted product state that holds a Session's automatic work (a paused Task).

    ``*_locked`` run in the caller's transaction after the kernel locked
    ``session``: they read and lock only the plugin's own rows, through
    ``db``, and never commit. The others open their own transaction. ``held*``
    return the hold (any object; None when not held); ``require*`` raise the
    plugin's exception for it, ``require`` setting ``abort`` first when given.
    All four are required. Optional ``claim_kinds``: the ``(plugin, kind)`` of
    each ``Claim`` this check carries out (one it only reads is not one).
    """

    name: str

    async def held_locked(self, db, session, point: HoldPoint, *, lock: bool = False,
                          claims: tuple[Claim, ...] = ()) -> Any: ...

    async def require_locked(self, db, session, point: HoldPoint, *, lock: bool = False,
                             claims: tuple[Claim, ...] = ()) -> None: ...

    async def held(self, session_id: str, user_id: str, point: HoldPoint) -> Any: ...

    async def require(self, session_id: str, user_id: str, point: HoldPoint, *, abort=None) -> None: ...


@dataclass(frozen=True, slots=True)
class RunContinuation:
    """The durable identity and per-step instruction of an explicitly resumed run."""

    continuation_id: str  # stable across takeover generations
    trigger_message_id: str | None  # an absent anchor cannot authorize attachment delivery
    instruction: str


class RunParticipant(Protocol):
    """Takes part in a run's ownership transitions, inside the transaction that made them.

    Every method is optional: at each call point the kernel calls, in
    registration order, every registered participant that defines it (the
    Protocol's own stubs do not count). The lifecycle callbacks run in the caller's transaction
    after the kernel locked the Session row, writes only through ``db``, never
    commits or opens another database session, and locks only the product's own
    rows after the Session row; its exception rolls the transaction back.

    The driver's ownership transactions (``agent/driver.py``), after the
    kernel's own writes:

    - ``reserved_locked``: ``reserve_run``, after the driver state was flushed,
      with the reservation's claims.
    - ``recovered_locked``: ``reserve_recovered_run`` of a reserved run, after
      the kernel appended ``turn.recovered``.
    - ``released_locked``: ``RunLease.release``, once the exact generation was
      released, before the Session status is written.

    The driver state row they are handed is the kernel's: only a resume claim
    may set its ``trigger_message_id`` (the resumed turn's trigger).

    A stop of a run, in the stop's transaction:

    - ``cancel_requested_locked``: the question runtime's ``cancel_session``
      with ``expected_run_id``, before the kernel records the cancel and ends
      the turn (it ends the turn whatever this returns); and the driver's
      ``request_abort(reason="user_stop")``, right after the abort request was
      written (``expected_run_id`` None: the Session's current run). It returns
      the id of the run it closed itself (the assistant's report run), else
      None; the driver then invalidates that run's questions, revokes it and
      sets the Session idle in the same transaction.

    The question runtime's run end (``question/runtime.py``):

    - ``finished_locked``: a run ended in error or completed idle
      (``finish_run``), or a lost lease ended it in error.

    Optional ``claim_kinds``: the ``(plugin, kind)`` of each ``Claim`` this
    participant carries out (``reserved_locked`` consumes it).

    The optional read side, ``read_continuation``, looks up the exact session,
    run and generation in the caller's transaction. This plain read also runs
    during loop startup and recovery inspection, without a Session write lock.
    It returns None for an unowned run. At most one participant may identify
    a continuation; lookup failures propagate to the caller.
    """

    name: str

    async def reserved_locked(self, db, session, state, claims: tuple[Claim, ...]) -> None: ...

    async def recovered_locked(self, db, session, state, record) -> None: ...

    async def read_continuation(self, db, session_id: str, run_id: str, generation: int) -> RunContinuation | None: ...

    async def released_locked(self, db, session, ending_run: Mapping[str, Any]) -> None: ...

    async def cancel_requested_locked(self, db, session, *, expected_run_id: str | None) -> str | None: ...

    async def finished_locked(self, db, session, ticket, *, failed: bool) -> None: ...


class AgentChoice(Protocol):
    """Chooses a turn's agent instead of the one its user message names; None leaves it."""

    name: str

    async def agent_for_turn(self, session, user_message_id: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class StoppedReply:
    """A step whose reply stopped with text, as a follow-through policy sees it."""

    ctx: Any
    session_kind: str | None
    session_id: str
    user_id: str
    text: str
    #: The run's Assistant message ids so far (the loop's own set).
    message_ids: Any
    #: The session kind's runtime view of this step, if it has one (opaque to the kernel).
    view: Mapping[str, Any] | None = None


class FollowThrough(Protocol):
    """May give a stopped reply one corrective step: the reminder the next request carries.

    Asked only when the loop would take another step (the reply stopped with
    text, nothing aborted, steps and model requests remain, no reminder yet
    this run). Registration order, first reminder wins; an exception reaches the run.
    """

    name: str

    async def reminder(self, reply: StoppedReply) -> str | None: ...


# Session kinds (docs/kernel-refactor/assistant-session-kind.md). What the kernel
# decides differently for one ``Session.kind`` is asked of that kind's policy,
# registered by the package that owns the kind. A kind nobody registered
# (``normal``, ``cron``) gets ``PLAIN_SESSION_KIND``: a plain build session.


@dataclass(frozen=True, slots=True)
class SessionDefaults:
    """What every session of a kind is created with, whatever the caller asked for."""

    agent: str
    visibility: str
    memory_policy: str


class TurnBudget(Protocol):
    """What the agent loop uses of a run's turn budget (``SessionKindPolicy.open_turn_budget``).

    ``check`` raises once the turn's limit is spent (an exception the kind's
    plugin classifies as ``Outcome.END_TURN``); ``admit`` counts one model
    request (``kind`` ``"request"``) by its identity; ``needs_reply`` asks
    for the final answer instead of another round; ``error`` (a step error's
    ``code``/``message``) is set once spent, and ``reconcile_error`` may
    rewrite it; ``close`` stops its clock and may be called more than once.
    """

    @property
    def session_id(self) -> str:
        """Session whose requests consume this budget."""
        ...

    turn_id: str
    mode: str
    error: dict | None
    limits: Mapping[str, Any]
    slowest_step_seconds: float

    def check(self) -> None: ...
    async def admit(self, kind: str, identity: str) -> None: ...
    def needs_reply(self, step: int) -> bool: ...
    async def reconcile_error(self) -> None: ...
    async def close(self) -> None: ...


AdmissionReceiptCheck = Callable[["AsyncSession", "AgentEvent"], Awaitable[bool]]


@runtime_checkable
class VerifiesAdmissionReceipt(Protocol):
    """Optional budget support for reusing a projection across its own admission.

    Capture the view before projection. The returned check reads the exact receipt
    in the kernel's verified prefix snapshot. Returning None requires a rebuild.
    """

    async def freeze_receipt_check(self, view: Any) -> AdmissionReceiptCheck | None: ...


#: The current run's turn budget, bound by the agent loop for the run's task: None
#: outside a run and for a kind without one. Plugins' tool stages and compaction read it.
current_turn_budget: ContextVar[TurnBudget | None] = ContextVar("turn_budget", default=None)


class TurnInputRefused(Exception):
    """A session kind refuses the turn's input before anything runs (``open_turn_budget``).

    The loop closes the turn once, with ``code`` and ``message`` as the error of
    a step that dispatches nothing; recovery does not retry it.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True, slots=True)
class KindStep:
    """One step of a run, as ``SessionKindPolicy.step_view`` sees it."""

    session: Any
    session_id: str
    user_id: str
    run_id: str
    generation: int


class SessionKindPolicy(Protocol):
    """How the kernel treats sessions of one kind. ``PlainSessionKind`` is the default.

    Audience and identity:

    - ``bound_agent``: the only agent a session of this kind runs, and an agent
      no other kind may run (``reserved_agents``); None: any agent.
      ``agent_definition()`` is that agent's ``AgentDef`` and ``system_prompt``
      assembles its whole system prompt (the kernel adds nothing to it).
    - ``owner_only``: only the owner ever sees it, whatever its visibility
      column says, and every child is private (``owner_only_kinds``).
    - ``defaults``: the agent, visibility and memory policy it is created with.
    - ``deletable`` / ``forkable``: through the ordinary deletion and fork
      services. ``fixed_project``: its project never changes.
    - ``refusal(code)``: the error text when one of these refuses
      (``delete``, ``fork``, ``container``, ``profile``, ``agent``, ``reserved``).

    Runs:

    - ``uses_sandbox``: a run prepares the session's sandbox; when False it never
      does and attachments stay asset references.
    - ``auto_title``: the first step generates a title.
    - ``turn_budget``: a run opens a turn budget before its first step:
      ``open_turn_budget(lease)`` returns it (``TurnBudget``), or raises
      ``TurnInputRefused`` to close the turn without dispatch. A kind that
      sets ``turn_budget`` implements it; ``PlainSessionKind`` opens none.
    - ``rolling_summary``: an answered ordinary turn folds old history afterwards
      with ``summary_instructions``, which compaction also uses.
    - ``protects_current_input``: compaction keeps this run's human input verbatim.
    - ``interruption_note_opens_turn``: the server's note about an earlier stop
      starts a turn; ``interruption_marker`` adds the note's message fields.
    - ``reserved_tools``: tool ids no session of another kind is offered.

    Steps: ``step_view`` is the kind's view of a step (None: none, and the
    kernel treats the step as a plain one). With a view the kernel asks the
    ``view_*`` methods, ``project_history``, ``request_built``,
    ``request_context``, ``single_candidate`` and ``ends_turn``; without one it
    asks none of them. ``guard_history_part`` runs on every request's history
    parts of every session, ``verified`` when this kind's view projected it.

    Transactions: ``select_turn_locked`` (None: the kernel's own Inbox order),
    ``claimed_locked`` and ``message_finished_locked`` run inside the caller's
    transaction with the session row locked; they write only through ``db``
    and their exceptions roll it back. ``model_request_context`` is what a
    provider checkpoint records of ``request_context``.
    """

    kind: str
    bound_agent: str | None
    owner_only: bool
    defaults: SessionDefaults | None
    deletable: bool
    forkable: bool
    fixed_project: bool
    uses_sandbox: bool
    auto_title: bool
    turn_budget: bool
    rolling_summary: bool
    protects_current_input: bool
    interruption_note_opens_turn: bool
    reserved_tools: frozenset[str]
    summary_instructions: str | None

    def refusal(self, code: str) -> str: ...
    def agent_definition(self) -> Any: ...
    async def open_turn_budget(self, lease) -> TurnBudget | None: ...
    async def system_prompt(self, request: PromptRequest) -> list[str] | None: ...
    def interruption_marker(self, *, reason: str, run_id: str | None, generation: int | None) -> dict: ...
    async def step_view(self, step: KindStep) -> Any: ...
    def view_tools(self, view: Any) -> frozenset[str] | None: ...
    def view_fragments(self, view: Any) -> list[str]: ...
    async def project_history(self, view: Any, messages: list, *, ctx, for_compaction: bool) -> list: ...
    def guard_history_part(self, part: dict, *, verified: bool) -> dict: ...
    def request_built(self, view: Any, ctx, messages: list) -> None: ...
    def request_context(self, view: Any, ctx) -> Any: ...
    def model_request_context(self, context: Any) -> dict | None: ...
    def single_candidate(self, view: Any) -> bool: ...
    async def ends_turn(self, view: Any, ctx) -> bool: ...
    async def select_turn_locked(self, db, owner, *, include_next_turn: bool) -> list | None: ...
    async def claimed_locked(self, db, owner, rows: list, *, run_fence, turn_id: str) -> None: ...
    async def message_finished_locked(self, db, session_row, row, info, *, run_fence,
                                      created_parts: list | None) -> None: ...


class PlainSessionKind:
    """A plain build session: the kernel's own behaviour, and the base a kind's policy may extend."""

    kind = "normal"
    bound_agent: str | None = None
    owner_only = False
    defaults: SessionDefaults | None = None
    deletable = True
    forkable = True
    fixed_project = False
    uses_sandbox = True
    auto_title = True
    turn_budget = False
    rolling_summary = False
    protects_current_input = False
    interruption_note_opens_turn = True
    reserved_tools: frozenset[str] = frozenset()
    summary_instructions: str | None = None

    def refusal(self, code: str) -> str:
        return f"A {self.kind} session refuses this ({code})"

    def agent_definition(self) -> Any:
        return None

    async def open_turn_budget(self, lease) -> TurnBudget | None:
        return None

    async def system_prompt(self, request: PromptRequest) -> list[str] | None:
        return None

    def interruption_marker(self, *, reason: str, run_id: str | None, generation: int | None) -> dict:
        return {}

    async def step_view(self, step: KindStep) -> Any:
        return None

    def view_tools(self, view: Any) -> frozenset[str] | None:
        return None

    def view_fragments(self, view: Any) -> list[str]:
        return []

    async def project_history(self, view: Any, messages: list, *, ctx, for_compaction: bool) -> list:
        return messages

    def guard_history_part(self, part: dict, *, verified: bool) -> dict:
        return part

    def request_built(self, view: Any, ctx, messages: list) -> None:
        return None

    def request_context(self, view: Any, ctx) -> Any:
        return None

    def model_request_context(self, context: Any) -> dict | None:
        return None

    def single_candidate(self, view: Any) -> bool:
        return False

    async def ends_turn(self, view: Any, ctx) -> bool:
        return False

    async def select_turn_locked(self, db, owner, *, include_next_turn: bool) -> list | None:
        return None

    async def claimed_locked(self, db, owner, rows: list, *, run_fence, turn_id: str) -> None:
        return None

    async def message_finished_locked(self, db, session_row, row, info, *, run_fence,
                                      created_parts: list | None) -> None:
        return None


PLAIN_SESSION_KIND = PlainSessionKind()


class SessionCreation(Protocol):
    """Runs when a session row is created (``create_session``, a fork), in that transaction.

    It writes only through ``db``; its exception rolls the creation back.
    ``source_session_id`` names the session a fork copied.
    """

    name: str

    async def created_locked(self, db, row, *, source_session_id: str | None = None) -> None: ...


class ToolRestriction(Protocol):
    """A mode a run's earlier tool results put it in, narrowing the tools it may call.

    ``state(parts)`` reads the run's completed tool parts (None or falsy: not
    in this mode). While in it, the step offers only the tools ``admits``,
    its run-state fragments carry ``instruction(state)``, and a call that
    ``admits_call`` refuses is answered with ``refusal(state)``:
    ``(title, text, failure_code)``, before permission. Registration order.
    """

    name: str

    def state(self, parts: Sequence[Any]) -> Any: ...
    def admits(self, state: Any, tool_id: str) -> bool: ...
    def admits_call(self, state: Any, tool_id: str, arguments: Any) -> bool: ...
    def instruction(self, state: Any) -> str: ...
    def refusal(self, state: Any) -> tuple[str, str, str]: ...


class AuxiliaryContext(Protocol):
    """Text an auxiliary model call of the kernel adds to its system prompt (next-step suggestions).

    Asked only for a session no isolation policy cuts off from the person's own
    context (``context_isolated``); None adds nothing. Registration order; an
    exception reaches the caller.
    """

    name: str

    async def suggestions(self, user_id: str) -> str | None: ...


class Plugin(Protocol):
    """A first-party module registered once at startup.

    Optional hooks, each run at a fixed position of the entry point's lifespan:
    ``mount(app)`` adds routes; ``startup(app)`` runs once the database engine
    is ready; ``start_background(app)`` runs after the kernel's own background
    services started; ``stop_background(app)`` returns named stop operations
    that the entry point runs together with its own; ``shutdown(app)`` runs
    last, after agent loops drained. A plugin's ``startup``,
    ``start_background``, ``stop_background`` or ``shutdown`` that raises is
    logged and the other plugins' go on.

    A plugin with ``stop_background`` declares ``background_services``: every
    name it may return. Names are unique across plugins, and the entry point
    refuses at startup a name it uses for one of its own services.
    """

    name: str

    def register(self, registry: "KernelExtensions") -> None: ...


# ---------------------------------------------------------------------------
# Empty implementations: the kernel with no plugin
# ---------------------------------------------------------------------------


class _NullRecorder:
    async def record(self, type, data, *, context=None, db=None, event_id=None, occurred_at=None):
        return None

    def record_stream(self, context, event):
        return None

    def emit(self, type, data, *, context=None, event_id=None):
        return None

    def emit_control(self, control, *, db=None):
        return False

    def enabled(self, user_id=None):
        return False

    def current(self):
        return None

    def bind(self, context):
        return nullcontext(context)

    def new_identity(self, user_id, session_id, **fields):
        return None

    def parse_identity(self, saved):
        return None

    def saved_identity(self, saved):
        return {}

    def markers(self, saved):
        return {}

    async def session_identity(self, db, user_id, session_id, **ids):
        return None

    async def activity_identity(self, db, user_id, session_id, *, saved=None, **ids):
        return None

    async def mark_recording_in_tx(self, db, execution, *, user_id, session_id, context):
        return None

    async def paused_in_tx(self, db, context):
        return False

    async def baseline_candidate_in_tx(self, db, *, user_id, session_id, context, pause=False):
        return None

    async def capture_asset_ids_in_tx(self, db, context, asset_ids, *, role):
        return {}

    def context_of(self, ctx):
        return None

    def attach(self, ctx, context):
        return None

    async def context_for_tool(self, ctx):
        return None

    def public_value(self, value):
        return value

    def tool_schema(self, tool_info, name):
        return {}

    def requested_tool_schema(self, ctx, name, tool_info=None):
        return {}, "executor_registry"

    def timestamp(self, value):
        return None


class _NullModelCall:
    context = None

    def __init__(self):
        self.finished = False

    async def stream_chunks(self, stream, block_builder):
        from agent.timing import provider_chunks
        async for chunk in provider_chunks(stream):
            yield chunk

    async def chunk(self, raw, *, blocks=None):
        return None

    async def capture_usage(self, usage):
        return None

    async def finish(self, status, *, reason=None, error=None):
        self.finished = True

    async def route_changed(self, reason):
        return None


class _NullToolBody:
    def __init__(self):
        self.closed = False
        self.finished = False

    async def update(self, output):
        return None

    async def append(self, chunk, *, output=None):
        return None

    async def finish(self, output, **fields):
        self.finished = self.closed = True

    async def close(self):
        self.closed = True


def _no_blocks(_chunk) -> list:
    return []


class _NullCallWrapper:
    async def begin_model_call(self, ctx, *, purpose, model_id, payload, capture_level):
        return _NullModelCall()

    def chunk_blocks(self, kind):
        return _no_blocks

    async def capture_billing(self, context, meter, usage, credits, purpose):
        return None

    def bind_model_billing(self, ctx, meter):
        return None

    def active_request(self, ctx):
        return None

    def note_model_attempt(self, ctx, attempt):
        return None

    def media_capture(self, ctx, enabled):
        return None, None

    def note_tool_request(self, ctx, tool_info, provider_call_id, arguments_raw):
        return None

    def pending_tool_request(self, ctx):
        return None, None, None

    def begin_tool_body(self, ctx, context, *, tool, owner, stopped=None):
        return _NullToolBody()

    def tool_body(self, ctx, context, *, tool, owner):
        return _NullToolBody()

    def running_tool_body(self, ctx):
        return None

    def retain_full_output(self, ctx, output):
        return None

    def retained_output(self, ctx, fallback):
        return fallback


NULL_RECORDER = _NullRecorder()
NULL_CALL_WRAPPER = _NullCallWrapper()


# ---------------------------------------------------------------------------
# What each registration must provide (checked when it is registered)
# ---------------------------------------------------------------------------


class IncompleteRegistration(TypeError):
    """A registered object lacks what its interface requires, or defines a hook without its partner."""


#: The functions this module's Protocols define: an object that only inherits one does not implement it.
_PROTOCOL_STUBS = frozenset(
    value for protocol in list(globals().values())
    if isinstance(protocol, type) and getattr(protocol, "_is_protocol", False) and protocol.__module__ == __name__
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
    "tool catalog": _Interface("ToolCatalog", ("name",), ("tools",)),
    "tool pack": _Interface("ToolPack", ("name", "capability"), ("tools", "admit", "before_call"),
                            optional=("withholds", "intent_packs", "resident_candidates")),
    "tool guard": _Interface("ToolGuard", ("name",), ("check",), optional=_STAGE_OPTIONAL),
    "tool admission": _Interface("ToolAdmission", ("name",), ("admit",), optional=_STAGE_OPTIONAL),
    "tool wrapper": _Interface("ToolWrapper", ("name", "order"), ("wrap",), optional=_STAGE_OPTIONAL),
    "tool finisher": _Interface("ToolFinisher", ("name",), ("finish",), optional=_STAGE_OPTIONAL),
    "question continuation": _Interface("ContinuationHandler", ("kind",), ("apply_locked",),
                                        optional=("tools", "asked")),
    "answer interpreter": _Interface("AnswerInterpreter", ("name", "order"), ("interpret_locked",)),
    "card kind": _Interface("question.cards.CardKind", ("kind", "voice_label", "apply")),
    "execution space": _Interface("agent.execution_space.ExecutionSpace", ("name",), ("files", "processes")),
    "context provider": _Interface("ContextProvider", ("name", "failure", "time_limit"), ("open_run",),
                                   optional=("claimed",)),
    "context isolation": _Interface("ContextIsolation", ("name", "withheld"), ("isolated",)),
    "transient output": _Interface("TransientOutput", ("name", "tool_ids"), ("operation", "guard")),
    "history projection": _Interface("HistoryProjection", ("name",), ("project", "needs_refresh")),
    "settlement participant": _Interface("SettlementParticipant", ("name",), ("settled_locked",)),
    "model meter": _Interface("ModelMeter", ("name",), ("start", "long_context_cutoff")),
    "answer gate": _Interface("AnswerGate", ("name",), ("check", "accepted_locked")),
    "outcome classifier": _Interface("OutcomeClassifier", ("name",), ("classify",)),
    "hold check": _Interface("HoldCheck", ("name",), ("held_locked", "require_locked", "held", "require"),
                             optional=("claim_kinds",)),
    "run participant": _Interface("RunParticipant", ("name",), optional=(
        "reserved_locked", "recovered_locked", "released_locked", "cancel_requested_locked", "finished_locked",
        "read_continuation", "claim_kinds")),
    "agent choice": _Interface("AgentChoice", ("name",), ("agent_for_turn",)),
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
        "message_finished_locked")),
    "session creation": _Interface("SessionCreation", ("name",), ("created_locked",)),
    "tool restriction": _Interface("ToolRestriction", ("name",), ("state", "admits", "admits_call", "instruction",
                                                                  "refusal")),
    "auxiliary context": _Interface("AuxiliaryContext", ("name",), ("suggestions",)),
}


def _label(item) -> str:
    for attribute in ("name", "kind"):
        value = _member(item, attribute)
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
            f"{', '.join((*interface.attributes, *interface.methods))} (agent/extensions.py)")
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


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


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
    tool_finishers: tuple[ToolFinisher, ...] = ()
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
    answer_gates: tuple[AnswerGate, ...] = ()
    outcome_classifiers: tuple[OutcomeClassifier, ...] = ()
    hold_checks: tuple[HoldCheck, ...] = ()
    #: The driver's reservation hooks and the question runtime's run ends (one interface).
    run_participants: tuple[RunParticipant, ...] = ()
    agent_choices: tuple[AgentChoice, ...] = ()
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
    plugins: tuple[Plugin, ...] = ()
    _sealed: bool = field(default=False, repr=False)

    def _open(self) -> None:
        if self._sealed:
            raise RuntimeError("kernel extensions are registered only at startup")

    def add(self, plugin: Plugin) -> "KernelExtensions":
        self._open()
        _checked(plugin, "plugin")
        if any(existing.name == plugin.name for existing in self.plugins):
            raise ValueError(f"plugin {plugin.name!r} is already registered")
        taken = self.background_services() & _background_services(plugin)
        if taken:
            raise ValueError(f"plugin {plugin.name!r} declares background services another plugin declares: "
                             + ", ".join(sorted(taken)))
        try:
            plugin.register(self)
        except IncompleteRegistration as error:
            raise IncompleteRegistration(f"plugin {plugin.name!r}: {error}") from None
        self.plugins = (*self.plugins, plugin)
        return self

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

    def add_recovery_hook(self, hook: RecoveryHook) -> None:
        self._open()
        self.recovery_hooks = (*self.recovery_hooks, _checked(hook, "recovery hook"))

    def add_prompt_section(self, section: PromptSection) -> None:
        self._open()
        self.prompt_sections = (*self.prompt_sections, _checked(section, "prompt section"))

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

    def add_tool_finisher(self, finisher: ToolFinisher) -> None:
        self._open()
        self.tool_finishers = (*self.tool_finishers, _unique(self.tool_finishers, finisher, "tool finisher"))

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
        self.question_continuations = {**self.question_continuations, handler.kind: handler}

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

    def add_settlement_participant(self, participant: SettlementParticipant) -> None:
        self._open()
        self.settlement_participants = (*self.settlement_participants,
                                        _unique(self.settlement_participants, participant, "settlement participant"))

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

    def seal(self) -> None:
        self._sealed = True

    def background_services(self) -> frozenset[str]:
        """Every name a plugin declared for a background stop operation (``Plugin.background_services``)."""
        return frozenset(name for plugin in self.plugins for name in _background_services(plugin))

    def mount(self, app) -> None:
        """Let plugins add their routes, at the position the entry point calls this."""
        for plugin in self.plugins:
            mount = getattr(plugin, "mount", None)
            if mount is not None:
                mount(app)

    async def startup(self, app) -> None:
        """Each plugin's ``startup``, in registration order; one that fails is logged and the rest go on."""
        for plugin in self.plugins:
            await _lifecycle(plugin, "startup", app)

    async def start_background(self, app) -> None:
        """Plugins' background workers, after the kernel's own background services started.

        One that fails to start is logged and the rest go on.
        """
        for plugin in self.plugins:
            await _lifecycle(plugin, "start_background", app)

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

    async def shutdown(self, app) -> None:
        """Each plugin's ``shutdown``, in reverse registration order; one that fails is logged and the rest go on."""
        for plugin in reversed(self.plugins):
            await _lifecycle(plugin, "shutdown", app)


#: Continuation kinds the kernel applies itself (question/continuation.py).
KERNEL_CONTINUATIONS = frozenset({"question", "plan_enter"})


def _background_services(plugin) -> frozenset[str]:
    return frozenset(getattr(plugin, "background_services", ()) or ())


async def _lifecycle(plugin, hook: str, app) -> None:
    """Run one plugin's lifecycle hook; its failure is logged and never stops another plugin's."""
    call = getattr(plugin, hook, None)
    if call is None:
        return
    try:
        await call(app)
    except Exception:
        log.exception("Plugin %s failed plugin=%s", hook, plugin.name)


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


async def run_recovery_hooks() -> int:
    """Plugins' recovery, before the kernel's external-effect scan; one failure never stops the rest."""
    changed = 0
    for hook in extensions().recovery_hooks:
        try:
            changed += int(await hook.recover() or 0)
        except Exception:
            log.exception("Plugin recovery deferred hook=%s", getattr(hook, "name", type(hook).__name__))
    return changed


async def render_prompt_sections(request: PromptRequest, *, start: int | None = None,
                                 stop: int | None = None) -> list[str]:
    """Registered sections with ``start <= order < stop``, by order then registration.

    A section that fails is skipped and logged and the prompt is still built,
    unless it is ``required``: then its exception reaches the caller.
    """
    chosen = [(section.order, index, section) for index, section in enumerate(extensions().prompt_sections)
              if (start is None or section.order >= start) and (stop is None or section.order < stop)]
    parts = []
    for _order, _index, section in sorted(chosen, key=lambda item: item[:2]):
        try:
            text = await section.render(request)
        except Exception as exc:
            if getattr(section, "required", False):
                raise
            log.warning("Prompt section skipped section=%s error_type=%s",
                        getattr(section, "name", type(section).__name__), type(exc).__name__)
            continue
        if text:
            parts.append(text)
    return parts


def catalog_tools() -> list:
    """The installed catalogs' tools, in registration order; a catalog's exception reaches the caller."""
    found = []
    for catalog in extensions().tool_catalogs:
        found.extend(catalog.tools())
    return found


def pack_tools() -> list:
    """The installed packs' tools, in registration order; a pack's exception reaches the caller.

    ``register_builtin_tools`` calls this at startup, so a pack that cannot list
    its tools stops startup, as an import error of one of its tools did when
    the registry imported them itself.
    """
    found = []
    for pack in extensions().tool_packs:
        found.extend(pack.tools().values())
    return found


def admit_pack_tools(tools: dict, *, user_id: str | None) -> dict:
    """A step's resolved tools after every pack withheld what it does not offer now.

    A pack whose ``admit`` fails withholds its own tools and every id it
    declares in ``withholds`` (fail closed).
    """
    for pack in extensions().tool_packs:
        try:
            tools = pack.admit(tools, user_id=user_id)
        except Exception:
            log.exception("Tool pack withheld after a failure pack=%s", pack.name)
            withheld: set = set()
            try:
                withheld |= set(pack.tools())
            except Exception:
                log.exception("Tool pack lists no tools after a failure pack=%s", pack.name)
            try:
                withheld |= set(getattr(pack, "withholds", ()))
            except Exception:
                log.exception("Tool pack declares no withheld tools after a failure pack=%s", pack.name)
            tools = {tool_id: tool for tool_id, tool in tools.items() if tool_id not in withheld}
    return tools


async def check_before_call(tool_id: str, args: dict, ctx) -> Any:
    """The first pack refusal of this call, or None. A pack's exception reaches the caller, never allows."""
    for pack in extensions().tool_packs:
        refusal = await pack.before_call(tool_id, args, ctx)
        if refusal is not None:
            return refusal
    return None


# ---------------------------------------------------------------------------
# Tool pipeline: the kernel's call points (tool/tool.py)
# ---------------------------------------------------------------------------
#
# A stage's exception always reaches the caller unchanged: a guard or admission
# that fails refuses the call, it never lets it through.


async def check_tool_guards(ctx) -> None:
    """Every registered guard, in registration order (``ToolContext.assert_dispatch_allowed``)."""
    for guard in extensions().tool_guards:
        await guard.check(ctx)


async def admit_tool_call(call: ToolCall) -> None:
    """Every registered admission, in registration order, before the body clock starts."""
    for admission in extensions().tool_admissions:
        await admission.admit(call)


async def run_tool_call(call: ToolCall, body: Callable[[], Any]) -> Any:
    """``body()`` inside every registered wrapper, the lowest ``order`` outermost."""
    proceed = body
    for wrapper in reversed(extensions().tool_wrappers):
        proceed = _wrapped(wrapper, call, proceed)
    return await proceed()


def _wrapped(wrapper: ToolWrapper, call: ToolCall, proceed: Callable[[], Any]) -> Callable[[], Any]:
    async def run():
        return await wrapper.wrap(call, proceed)
    return run


async def finish_tool_call(call: ToolCall, result: Any) -> Any:
    """The result after every registered finisher, in registration order."""
    for finisher in extensions().tool_finishers:
        result = await finisher.finish(call, result)
    return result


@dataclass(slots=True, eq=False)
class _StagedCall:
    ctx: Any
    part_id: str
    open: bool = True
    claimed: bool = False


_staged_call: ContextVar[_StagedCall | None] = ContextVar("staged_tool_call", default=None)


@contextmanager
def staged_tool_call(ctx, part_id: str) -> Iterator[_StagedCall]:
    """A dispatcher runs this call's stages itself around the body it calls in this block.

    The body claims the call (``claim_staged_call``) when it runs a pipeline of
    its own (``define_tool``): it then runs only its finishers. After the body,
    ``claimed`` tells the dispatcher whether to run the finishers itself.
    """
    state = _StagedCall(ctx, part_id)
    token = _staged_call.set(state)
    try:
        yield state
    finally:
        state.open = False
        _staged_call.reset(token)


def claim_staged_call(ctx) -> bool:
    """``define_tool``: whether a dispatcher staged exactly this call, and nothing claimed it yet.

    True claims it, so its body runs only the finishers. False means nobody
    staged this call (a direct call, or a body's own nested call): the body runs
    every stage itself.
    """
    state = _staged_call.get()
    if (state is None or not state.open or state.claimed or state.ctx is not ctx
            or state.part_id != getattr(ctx, "part_id", None)):
        return False
    state.claimed = True
    return True


def tool_control_exceptions() -> tuple[type[BaseException], ...]:
    """Exception types a registered stage raises to stop a run; a generic tool error handler re-raises them."""
    registry = extensions()
    found: list[type[BaseException]] = []
    for stage in (*registry.tool_guards, *registry.tool_admissions, *registry.tool_wrappers,
                  *registry.tool_finishers):
        for kind in getattr(stage, "propagates", ()):
            if kind not in found:
                found.append(kind)
    return tuple(found)


#: The outcomes that stop a tool call where it is (a held Task, a spent turn
#: budget), wherever the exception is raised: in a stage or in the body itself.
STOPS_TOOL_CALL = frozenset({Outcome.ABORT, Outcome.END_TURN})


def stops_tool_call(error: BaseException) -> bool:
    """Whether a generic tool error handler re-raises ``error`` instead of reporting it as the tool's error.

    True for a type a registered stage declares (``propagates``) and for any
    exception whose outcome stops the call (``STOPS_TOOL_CALL``), so a plugin's
    hold or spent budget reaches the loop however it was raised.
    """
    return isinstance(error, tool_control_exceptions()) or outcome_of(error) in STOPS_TOOL_CALL


# ---------------------------------------------------------------------------
# Question continuations: lookups (question/continuation.py, question/cards.py)
# ---------------------------------------------------------------------------


def question_continuation(kind: str | None) -> ContinuationHandler | None:
    return extensions().question_continuations.get(kind or "")


def continuation_asked_from(tool: str | None) -> str | None:
    """The registered kind whose ``tools`` name this tool (its own call asks it), or None."""
    for kind, handler in extensions().question_continuations.items():
        if tool in getattr(handler, "tools", ()):
            return kind
    return None


def answer_interpreters() -> tuple[AnswerInterpreter, ...]:
    return extensions().answer_interpreters


def card_kinds() -> Mapping[str, Any]:
    return extensions().card_kinds


# ---------------------------------------------------------------------------
# Per-turn context: the kernel's call points (agent/loop.py, agent/inbox.py)
# ---------------------------------------------------------------------------


def claim_context(lease, batch) -> None:
    """A woken run claimed its input: providers may start the turn's work before the run starts.

    Only a head start: a provider whose ``claimed`` fails is logged and skipped,
    the others still run, and its run does that work itself once it starts. The
    claimed input and its lease always reach the run (``agent.inbox``).
    """
    for provider in extensions().context_providers:
        claimed = getattr(provider, "claimed", None)
        if claimed is None:
            continue
        try:
            claimed(lease, batch)
        except Exception:
            log.exception("Context provider head start skipped provider=%s",
                          getattr(provider, "name", type(provider).__name__))


def open_context_runs(session_id: str) -> tuple:
    """``(provider, run)`` for every provider, in registration order.

    When a provider's ``open_run`` raises, the runs opened before it are closed
    and the exception reaches the caller: ``run_loop`` opens them inside its
    guarded section, so the run fails and releases what it holds.
    """
    runs = []
    try:
        for provider in extensions().context_providers:
            runs.append((provider, provider.open_run(session_id)))
    except BaseException:
        close_context_runs(runs)
        raise
    return tuple(runs)


def prefetch_context(runs: Sequence, turn: ContextTurn) -> None:
    for _provider, run in runs:
        run.prefetch(turn)


async def _contribution(provider, run, step: ContextStep):
    try:
        if provider.time_limit is None:
            return await run.contribute(step)
        return await asyncio.wait_for(run.contribute(step), provider.time_limit)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # the time limit included
        log.warning("Context provider failed provider=%s policy=%s error_type=%s",
                    provider.name, provider.failure, type(exc).__name__)
        if provider.failure == CONTEXT_FAILURE_SKIP:
            return None
        if provider.failure == CONTEXT_FAILURE_STATUS:
            return await run.unavailable(step, exc)
        raise


async def gather_context(runs: Sequence, step: ContextStep) -> tuple:
    """Every provider's contribution to this step, gathered concurrently, in registration order.

    Each provider's failure policy applies to its own exception or time limit;
    an exception the policy lets through (``raise``, or ``unavailable`` failing)
    reaches the caller.
    """
    if not runs:
        return ()
    if len(runs) == 1:
        found = [await _contribution(*runs[0], step)]
    else:
        found = await asyncio.gather(*(_contribution(provider, run, step) for provider, run in runs))
    return tuple(contribution for contribution in found if contribution is not None)


def close_context_runs(runs: Sequence) -> None:
    """End each provider's run state; one failure never stops the rest or the run's own release."""
    for provider, run in runs:
        try:
            run.close()
        except Exception:
            log.exception("Context run not closed provider=%s", provider.name)


def context_read_scope(contributions: Sequence) -> ReadScope:
    """The step's read scope: full history only when every contribution allows it."""
    for contribution in contributions:
        scope = contribution.read_scope()
        if not scope.history:
            return scope
    return FULL_HISTORY


def context_isolated(session) -> bool:
    """Whether a registered isolation policy cuts this session off from the person's context."""
    return any(isolation.isolated(session) for isolation in extensions().context_isolations)


def withheld_tools(session) -> frozenset[str]:
    """Tool names and ids this session never gets under its persistent isolation policies."""
    withheld: frozenset[str] = frozenset()
    for isolation in extensions().context_isolations:
        if isolation.isolated(session):
            withheld |= isolation.withheld
    return withheld


def transient_operation(tool: Any, part: Mapping[str, Any]) -> str | None:
    """The transient read a tool part performed, or None.

    Only the declarations whose ``tool_ids`` hold ``tool`` are asked. One that
    fails counts as a transient read of that part (fail closed); the parts of
    tools it does not cover are never touched by its failure.
    """
    if not isinstance(tool, str):
        return None
    for declaration in extensions().transient_outputs:
        if tool not in declaration.tool_ids:
            continue
        try:
            operation = declaration.operation(tool, part)
        except Exception:
            log.exception("Transient output check failed declaration=%s tool=%s", declaration.name, tool)
            return "unknown"
        if operation:
            return operation
    return None


def guard_transient_part(part: dict, *, verified: bool) -> dict:
    """A request's copy of a history part after every transient-output guard."""
    for declaration in extensions().transient_outputs:
        part = declaration.guard(part, verified=verified)
    return part


async def project_history(messages: list, *, ctx=None, session_id: str | None = None, user_id: str | None = None,
                          for_compaction: bool = False) -> list:
    """A request's history after every history projection; unchanged when none is registered."""
    for projection in extensions().history_projections:
        messages = await projection.project(messages, ctx=ctx, session_id=session_id, user_id=user_id,
                                            for_compaction=for_compaction)
    return messages


def history_needs_refresh(messages: Sequence[Any]) -> bool:
    return any(projection.needs_refresh(messages) for projection in extensions().history_projections)


async def settle_participants_locked(db, settlement: Settlement) -> None:
    """Every settlement participant, in registration order, inside the caller's transaction."""
    for participant in extensions().settlement_participants:
        await participant.settled_locked(db, settlement)


# ---------------------------------------------------------------------------
# Model call metering (agent/llm.py, agent/context_budget.py) and answer gates
# (question/question.py). An exception always reaches the caller unchanged.
# ---------------------------------------------------------------------------


async def start_model_meter(*, model_id: str, session_id: str | None, user_id: str | None,
                            message_id: str | None, kind: str) -> Meter | None:
    """The call's open meter, None when it is not metered; raises when the call is refused."""
    meter = require_installed("A model call").model_meter
    if meter is None:
        return None
    return await meter.start(model_id=model_id, session_id=session_id, user_id=user_id,
                             message_id=message_id, kind=kind)


def long_context_cutoff(model_id: str) -> int | None:
    meter = extensions().model_meter
    return None if meter is None else meter.long_context_cutoff(model_id)


async def check_answer_gates(session_id: str, questions: list, answers: list) -> None:
    for gate in extensions().answer_gates:
        await gate.check(session_id, questions, answers)


def accept_answer_locked(session, questions: list, answers: list) -> None:
    for gate in extensions().answer_gates:
        gate.accepted_locked(session, questions, answers)


# ---------------------------------------------------------------------------
# Typed outcomes, Task holds and turn policies: the kernel's call points
# (docs/kernel-refactor/plugin-interfaces.md has the per-site table). The run
# participants' call points are with the interaction ones below.
# ---------------------------------------------------------------------------


def refusal_of(error: BaseException) -> Refusal | None:
    """How the kernel reads ``error``: the kernel's own refusal, else the first classifier's answer.

    A classifier that raises has no opinion: it is logged and the next one is
    asked, so its failure never replaces ``error`` in the handler that asked.
    """
    if isinstance(error, StepRefused):
        return Refusal(Outcome.FAIL_STEP, error.code, str(error), plugin="kernel")
    for classifier in extensions().outcome_classifiers:
        try:
            refusal = classifier.classify(error)
        except Exception:
            log.exception("Outcome classifier failed classifier=%s error_type=%s",
                          getattr(classifier, "name", type(classifier).__name__), type(error).__name__)
            continue
        if refusal is not None:
            return refusal
    return None


def outcome_of(error: BaseException) -> Outcome | None:
    refusal = refusal_of(error)
    return None if refusal is None else refusal.outcome


def refused(error: BaseException) -> Refusal | None:
    """``error`` as a refusal a site closes its own operation on (``REFUSALS``), else None."""
    refusal = refusal_of(error)
    return refusal if refusal is not None and refusal.outcome in REFUSALS else None


def handled_claim_kinds() -> frozenset[tuple[str, str]]:
    """The ``(plugin, kind)`` of every claim a registered hold check or run participant carries out."""
    registry = extensions()
    return frozenset(kind for item in (*registry.hold_checks, *registry.run_participants)
                     for kind in getattr(item, "claim_kinds", ()))


def require_handled_claims(claims) -> None:
    """UnhandledClaim when a claim's ``(plugin, kind)`` is carried out by no registered check or participant."""
    handled = handled_claim_kinds()
    unhandled = [claim for claim in claims if (claim.plugin, claim.kind) not in handled]
    if unhandled:
        raise UnhandledClaim("No registered hold check or run participant carries out the claim "
                             + ", ".join(f"{claim.plugin}/{claim.kind}" for claim in unhandled)
                             + "; nothing would act on it (agent.extensions.Claim)")


async def hold_locked(db, session, point: HoldPoint, *, lock: bool = False, claims=()) -> Any:
    """The first registered hold of ``session`` at ``point``, inside the caller's transaction; None when free."""
    for check in extensions().hold_checks:
        hold = await check.held_locked(db, session, point, lock=lock, claims=tuple(claims))
        if hold is not None:
            return hold
    return None


async def require_unheld_locked(db, session, point: HoldPoint, *, lock: bool = False, claims=()) -> None:
    """Every hold check at ``point`` in the caller's transaction; a held one raises its plugin's exception."""
    for check in extensions().hold_checks:
        await check.require_locked(db, session, point, lock=lock, claims=tuple(claims))


async def hold_of(session_id: str, user_id: str, point: HoldPoint) -> Any:
    """The first registered hold at ``point``, each check in its own transaction; None when free."""
    for check in extensions().hold_checks:
        hold = await check.held(session_id, user_id, point)
        if hold is not None:
            return hold
    return None


async def require_unheld(session_id: str, user_id: str, point: HoldPoint, *, abort=None) -> None:
    """Every hold check at ``point`` in its own transaction; a held one sets ``abort`` and raises."""
    for check in extensions().hold_checks:
        await check.require(session_id, user_id, point, abort=abort)


async def choose_agent(session, user_message_id: str) -> str | None:
    """The first registered agent choice for this turn, or None to keep the turn's own agent."""
    for choice in extensions().agent_choices:
        agent = await choice.agent_for_turn(session, user_message_id)
        if agent is not None:
            return agent
    return None


async def follow_through_reminder(reply: StoppedReply) -> str | None:
    """The first registered follow-through reminder for this stopped reply, or None."""
    for policy in extensions().follow_throughs:
        reminder = await policy.reminder(reply)
        if reminder is not None:
            return reminder
    return None


# ---------------------------------------------------------------------------
# Question and approval interaction, and run participants: the kernel's call
# points (question/, permission/, agent/driver.py). Each calls, in registration
# order, every registered interaction or participant that defines the method;
# an exception reaches the caller unchanged.
# ---------------------------------------------------------------------------


def _defining(items, method: str) -> list[tuple[Any, Callable]]:
    """``(item, bound method)`` for the items that implement ``method`` (a Protocol's own stub does not count)."""
    found = []
    for item in items:
        hook = getattr(item, method, None)
        if hook is not None and getattr(hook, "__func__", None) not in _PROTOCOL_STUBS:
            found.append((item, hook))
    return found


def _merge_continuation(row, changes: Mapping[str, Any] | None) -> None:
    if changes:
        row.continuation = {**row.continuation, **changes}


async def bind_question_locked(db, session, execution, row) -> None:
    """``question.ask``, right after the row is inserted (``QuestionInteraction.bind_locked``)."""
    for _item, bind in _defining(extensions().question_interactions, "bind_locked"):
        _merge_continuation(row, await bind(db, session, execution, row))


async def question_waiting_locked(db, session, row) -> None:
    for _item, waiting in _defining(extensions().question_interactions, "waiting_locked"):
        await waiting(db, session, row)


def question_deadline_changed(row) -> None:
    for _item, changed in _defining(extensions().question_interactions, "deadline_changed"):
        _merge_continuation(row, changed(row))


async def question_changed_locked(db, row, event: str) -> None:
    for _item, changed in _defining(extensions().question_interactions, "changed_locked"):
        await changed(db, row, event)


async def check_question_read(db, row) -> None:
    for _item, check in _defining(extensions().question_interactions, "check_read"):
        await check(db, row)


async def question_visible(db, row) -> bool:
    for _item, visible in _defining(extensions().question_interactions, "visible"):
        if not await visible(db, row):
            return False
    return True


async def take_question_reply(row, *, answers, attachments, **binding) -> dict | None:
    """The first receipt of an interaction that took the reply over, or None for the kernel's own reply."""
    for _item, take in _defining(extensions().question_interactions, "take_reply"):
        receipt = await take(row, answers=answers, attachments=attachments, **binding)
        if receipt is not None:
            return receipt
    return None


async def question_reply_owned_locked(db, row) -> bool:
    for _item, owns in _defining(extensions().question_interactions, "owns_reply_locked"):
        if await owns(db, row):
            return True
    return False


async def question_resolved_locked(db, row) -> None:
    for _item, resolved in _defining(extensions().question_interactions, "resolved_locked"):
        await resolved(db, row)


def detached_keeper(row, session) -> QuestionInteraction | None:
    """The interaction that keeps this decision across a new turn, or None."""
    for item, detachable in _defining(extensions().question_interactions, "detachable"):
        if detachable(row, session):
            return item
    return None


async def question_superseded_locked(db, session, execution, row) -> bool:
    """Whether an interaction kept the row a new turn supersedes (the first that did stops the rest)."""
    for _item, superseded in _defining(extensions().question_interactions, "superseded_locked"):
        if await superseded(db, session, execution, row):
            return True
    return False


async def question_invalidated_locked(db, row) -> None:
    for _item, invalidated in _defining(extensions().question_interactions, "invalidated_locked"):
        await invalidated(db, row)


async def verify_decisions_locked(db, session, execution, row) -> tuple[tuple[Any, RecordedDecision], ...]:
    """``(interaction, decision)`` for every interaction that verified a decision for this row."""
    found = []
    for item, verify in _defining(extensions().question_interactions, "verify_locked"):
        decision = await verify(db, session, execution, row)
        if decision is not None:
            found.append((item, decision))
    return tuple(found)


async def decision_failed_locked(db, row, error_code: str, *, announce: str | None = None) -> tuple[Any, ...]:
    """The interactions that had a decision for this row and settled it as failed.

    With ``announce``, each of them hears that change (``changed_locked``) right after it settled.
    """
    failed = []
    for item, fail in _defining(extensions().question_interactions, "apply_failed_locked"):
        if await fail(db, row, error_code):
            failed.append(item)
            if announce is not None:
                for _same, changed in _defining((item,), "changed_locked"):
                    await changed(db, row, announce)
    return tuple(failed)


async def decisions_applied_locked(db, row, decisions: Sequence[tuple[Any, RecordedDecision]]) -> None:
    for item, decision in decisions:
        await item.applied_locked(db, row, decision)


def inbox_resumer(session) -> QuestionInteraction | None:
    """The interaction whose sessions resume an answered turn through an Inbox input, or None."""
    for item, resumes in _defining(extensions().question_interactions, "resumes_through_inbox"):
        if resumes(session):
            return item
    return None


def answer_extras() -> tuple[AnswerExtra, ...]:
    return extensions().answer_extras


async def read_run_continuation(db, session_id: str, run_id: str, generation: int) -> RunContinuation | None:
    binding = None
    for participant, read in require_installed("Run continuation lookup").continuation_readers():
        candidate = await read(db, session_id, run_id, generation)
        if candidate is not None:
            if binding is not None:
                raise RuntimeError(f"Multiple run participants own the continuation for {run_id} "
                                   f"generation {generation} (also {participant.name})")
            binding = candidate
    return binding


async def run_reserved_locked(db, session, state, claims=()) -> None:
    for _item, reserved in _defining(extensions().run_participants, "reserved_locked"):
        await reserved(db, session, state, tuple(claims))


async def run_recovered_locked(db, session, state, record) -> None:
    for _item, recovered in _defining(extensions().run_participants, "recovered_locked"):
        await recovered(db, session, state, record)


async def run_released_locked(db, session, ending_run: Mapping[str, Any]) -> None:
    for _item, released in _defining(extensions().run_participants, "released_locked"):
        await released(db, session, ending_run)


async def run_cancel_requested_locked(db, session, *, expected_run_id: str | None) -> str | None:
    """Every participant hears the stop; the first run id one of them closed itself, or None."""
    closed = None
    for _item, cancel in _defining(extensions().run_participants, "cancel_requested_locked"):
        run_id = await cancel(db, session, expected_run_id=expected_run_id)
        if closed is None:
            closed = run_id
    return closed


async def run_finished_locked(db, session, ticket, *, failed: bool) -> None:
    for _item, finished in _defining(extensions().run_participants, "finished_locked"):
        await finished(db, session, ticket, failed=failed)


async def register_approval(request):
    """The request to wait on after every interaction registered it."""
    for _item, register in _defining(extensions().approval_interactions, "register"):
        registered = await register(request)
        if registered is not None:
            request = registered
    return request


async def approval_waiting(request, ticket) -> None:
    for _item, waiting in _defining(extensions().approval_interactions, "waiting"):
        await waiting(request, ticket)


async def approval_resolved(request_id: str, user_id: str) -> None:
    for _item, resolved in _defining(extensions().approval_interactions, "resolved"):
        await resolved(request_id, user_id)


async def take_approval_reply(request_id: str, action: str, message: str | None, user_id: str,
                              **binding) -> dict | None:
    for _item, take in _defining(extensions().approval_interactions, "take_reply"):
        receipt = await take(request_id, action, message, user_id, **binding)
        if receipt is not None:
            return receipt
    return None


async def refuse_approval_reply(request) -> None:
    for _item, refuse in _defining(extensions().approval_interactions, "refuse_reply"):
        await refuse(request)


async def consume_approval(request) -> dict | None:
    for _item, consume in _defining(extensions().approval_interactions, "consume"):
        decision = await consume(request)
        if decision is not None:
            return decision
    return None


async def approval_application_failed(request) -> None:
    for _item, failed in _defining(extensions().approval_interactions, "application_failed"):
        await failed(request)


async def close_approval(request) -> None:
    for _item, close in _defining(extensions().approval_interactions, "close"):
        await close(request)


# ---------------------------------------------------------------------------
# Session kinds, session creation and tool restrictions: the kernel's lookups.
# A policy's exception always reaches the caller unchanged.
# ---------------------------------------------------------------------------


def session_kind(subject: Any) -> SessionKindPolicy:
    """The policy of a kind (a ``Session.kind`` value, or anything with ``.kind``); plain when unregistered."""
    kind = subject if isinstance(subject, str) or subject is None else getattr(subject, "kind", None)
    return extensions().session_kinds.get(kind or "normal", PLAIN_SESSION_KIND)


def agent_session_kind(agent_name: str | None) -> SessionKindPolicy | None:
    """The registered kind that binds this agent, or None."""
    if not agent_name:
        return None
    for policy in extensions().session_kinds.values():
        if policy.bound_agent == agent_name:
            return policy
    return None


def reserved_agents() -> frozenset[str]:
    """Agents bound to a registered kind: no session of another kind runs them."""
    return frozenset(policy.bound_agent for policy in extensions().session_kinds.values()
                     if policy.bound_agent is not None)


def owner_only_kinds() -> tuple[str, ...]:
    """Kinds only their owner ever sees, in registration order."""
    return tuple(kind for kind, policy in extensions().session_kinds.items() if policy.owner_only)


def reserved_tools(kind: str | None) -> frozenset[str]:
    """Tool ids reserved to registered kinds other than ``kind``."""
    reserved: frozenset[str] = frozenset()
    for other, policy in extensions().session_kinds.items():
        if other != (kind or "normal"):
            reserved |= policy.reserved_tools
    return reserved


def guard_history_part(part: dict, *, projected_kind: str | None = None) -> dict:
    """A request's copy of a history part after every kind's guard.

    ``projected_kind``: the kind whose step view projected this history; only
    that kind's guard sees it as ``verified``.
    """
    for kind, policy in extensions().session_kinds.items():
        part = policy.guard_history_part(part, verified=projected_kind == kind)
    return part


async def session_created_locked(db, row, *, source_session_id: str | None = None) -> None:
    """Every session creation participant, in registration order, inside the caller's transaction."""
    for participant in extensions().session_creations:
        await participant.created_locked(db, row, source_session_id=source_session_id)


def tool_restrictions() -> tuple[ToolRestriction, ...]:
    return extensions().tool_restrictions


async def suggestion_context(user_id: str) -> list[str]:
    """Every auxiliary context's text for next-step suggestions, in registration order."""
    parts = []
    for context in extensions().auxiliary_contexts:
        text = await context.suggestions(user_id)
        if text:
            parts.append(text)
    return parts


def reaction_reasons() -> frozenset[str]:
    return extensions().reaction_reasons


# ---------------------------------------------------------------------------
# Plugin-private state on a ToolContext
# ---------------------------------------------------------------------------
#
# ``ToolContext._plugin_state`` maps a plugin's keys to its values; the kernel
# never reads it. A write replaces the whole mapping instead of mutating it, so
# ``copy.copy(ctx)`` copies keep the semantics of separate attributes: a write
# on a copy never changes the original.


def plugin_state(ctx, key: str, default: Any = None) -> Any:
    state = getattr(ctx, "_plugin_state", None)
    if not state:
        return default
    return state.get(key, default)


def set_plugin_state(ctx, key: str, value: Any) -> None:
    state = getattr(ctx, "_plugin_state", None) or {}
    ctx._plugin_state = {**state, key: value}
