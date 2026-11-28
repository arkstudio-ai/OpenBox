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
from dataclasses import dataclass, field
from typing import (Any, AsyncIterator, Awaitable, Callable, ContextManager, Iterator, Mapping, Protocol, Sequence,
                    runtime_checkable)

from core.log import create_logger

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
    """Runs after the kernel's fixed recovery order, in registration order."""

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
    """A group of tools: registered with the built-ins, narrowed per step, checked before each call."""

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
    """

    name: str

    def operation(self, tool: Any, part: Mapping[str, Any]) -> str | None:
        """The transient read a tool part (or a batch of calls) performed, or None."""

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
    - ``turn_budget``: a run opens a turn budget before its first step.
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
    last, after agent loops drained.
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
# Registry
# ---------------------------------------------------------------------------


@dataclass
class KernelExtensions:
    """Everything registered for one process; built at startup, sealed once installed."""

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
        if any(existing.name == plugin.name for existing in self.plugins):
            raise ValueError(f"plugin {plugin.name!r} is already registered")
        plugin.register(self)
        self.plugins = (*self.plugins, plugin)
        return self

    def set_recorder(self, recorder: Recorder) -> None:
        self._open()
        if self.recorder is not NULL_RECORDER:
            raise ValueError("one turn observer is supported this round")
        self.recorder = recorder

    def set_call_wrapper(self, wrapper: CallWrapper) -> None:
        self._open()
        if self.call_wrapper is not NULL_CALL_WRAPPER:
            raise ValueError("one call wrapper is supported this round")
        self.call_wrapper = wrapper

    def set_timing(self, timing: TimingPort) -> None:
        self._open()
        if self.timing is not None:
            raise ValueError("one timing port is supported")
        self.timing = timing

    def add_recovery_hook(self, hook: RecoveryHook) -> None:
        self._open()
        self.recovery_hooks = (*self.recovery_hooks, hook)

    def add_prompt_section(self, section: PromptSection) -> None:
        self._open()
        self.prompt_sections = (*self.prompt_sections, section)

    def add_tool_catalog(self, catalog: ToolCatalog) -> None:
        self._open()
        self.tool_catalogs = (*self.tool_catalogs, _unique(self.tool_catalogs, catalog, "tool catalog"))

    def add_tool_pack(self, pack: ToolPack) -> None:
        self._open()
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
        if handler.kind in self.question_continuations or handler.kind in KERNEL_CONTINUATIONS:
            raise ValueError(f"question continuation {handler.kind!r} is already registered")
        self.question_continuations = {**self.question_continuations, handler.kind: handler}

    def add_answer_interpreter(self, interpreter: AnswerInterpreter) -> None:
        self._open()
        added = (*self.answer_interpreters, _unique(self.answer_interpreters, interpreter, "answer interpreter"))
        self.answer_interpreters = tuple(sorted(added, key=lambda item: item.order))

    def add_card_kind(self, card: Any) -> None:
        self._open()
        if card.kind in self.card_kinds:
            raise ValueError(f"card kind {card.kind!r} is already registered")
        self.card_kinds = {**self.card_kinds, card.kind: card}

    def set_execution_space(self, space: Any) -> None:
        self._open()
        if self.execution_space is not None:
            raise ValueError("one execution space is supported")
        self.execution_space = space

    def add_context_provider(self, provider: ContextProvider) -> None:
        self._open()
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
        self.model_meter = meter

    def add_answer_gate(self, gate: AnswerGate) -> None:
        self._open()
        self.answer_gates = (*self.answer_gates, _unique(self.answer_gates, gate, "answer gate"))

    def add_session_kind(self, policy: SessionKindPolicy) -> None:
        self._open()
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

    def mount(self, app) -> None:
        """Let plugins add their routes, at the position the entry point calls this."""
        for plugin in self.plugins:
            mount = getattr(plugin, "mount", None)
            if mount is not None:
                mount(app)

    async def startup(self, app) -> None:
        for plugin in self.plugins:
            start = getattr(plugin, "startup", None)
            if start is not None:
                await start(app)

    async def start_background(self, app) -> None:
        """Plugins' background workers, after the kernel's own background services started."""
        for plugin in self.plugins:
            start = getattr(plugin, "start_background", None)
            if start is not None:
                await start(app)

    def stop_background(self, app) -> dict[str, Any]:
        """Plugins' named stop operations, for the entry point to run alongside its own."""
        stops: dict[str, Any] = {}
        for plugin in self.plugins:
            stop = getattr(plugin, "stop_background", None)
            if stop is None:
                continue
            for name, operation in stop(app).items():
                if name in stops:
                    raise ValueError(f"background service {name!r} is registered twice")
                stops[name] = operation
        return stops

    async def shutdown(self, app) -> None:
        for plugin in reversed(self.plugins):
            stop = getattr(plugin, "shutdown", None)
            if stop is not None:
                await stop(app)


#: Continuation kinds the kernel applies itself (question/continuation.py).
KERNEL_CONTINUATIONS = frozenset({"question", "plan_enter"})


def _unique(registered, item, what: str):
    if any(existing.name == item.name for existing in registered):
        raise ValueError(f"{what} {item.name!r} is already registered")
    return item


_EMPTY = KernelExtensions(_sealed=True)
#: The registry the entry point installed; one slot, nothing appends to it.
_installed: KernelExtensions = _EMPTY


def extensions() -> KernelExtensions:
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
    """Plugins' recovery, after the kernel's own fixed order; one failure never stops the rest."""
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
    """The installed packs' tools, in registration order; a pack that cannot list them registers none."""
    found = []
    for pack in extensions().tool_packs:
        try:
            found.extend(pack.tools().values())
        except Exception:
            log.exception("Tool pack not registered pack=%s", pack.name)
    return found


def admit_pack_tools(tools: dict, *, user_id: str | None) -> dict:
    """A step's resolved tools after every pack withheld what it does not offer now.

    A pack that fails withholds its own tools (fail closed).
    """
    for pack in extensions().tool_packs:
        try:
            tools = pack.admit(tools, user_id=user_id)
        except Exception:
            log.exception("Tool pack withheld after a failure pack=%s", pack.name)
            try:
                own = set(pack.tools())
            except Exception:
                own = set()
            tools = {tool_id: tool for tool_id, tool in tools.items() if tool_id not in own}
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


# ---------------------------------------------------------------------------
# Question continuations: lookups (question/continuation.py, question/cards.py)
# ---------------------------------------------------------------------------


def question_continuation(kind: str | None) -> ContinuationHandler | None:
    return extensions().question_continuations.get(kind or "")


def answer_interpreters() -> tuple[AnswerInterpreter, ...]:
    return extensions().answer_interpreters


def card_kinds() -> Mapping[str, Any]:
    return extensions().card_kinds


# ---------------------------------------------------------------------------
# Per-turn context: the kernel's call points (agent/loop.py, agent/inbox.py)
# ---------------------------------------------------------------------------


def claim_context(lease, batch) -> None:
    """A woken run claimed its input: providers may start the turn's work before the run starts."""
    for provider in extensions().context_providers:
        claimed = getattr(provider, "claimed", None)
        if claimed is not None:
            claimed(lease, batch)


def open_context_runs(session_id: str) -> tuple:
    """``(provider, run)`` for every provider, in registration order."""
    return tuple((provider, provider.open_run(session_id)) for provider in extensions().context_providers)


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
    """The transient read a tool part performed, or None; a declaration that fails counts as one (fail closed)."""
    for declaration in extensions().transient_outputs:
        try:
            operation = declaration.operation(tool, part)
        except Exception:
            log.exception("Transient output check failed declaration=%s", declaration.name)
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
    meter = extensions().model_meter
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
