"""Public plugin contracts and the values exchanged with the kernel."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import (
    Any, AsyncIterator, Awaitable, Callable, ContextManager, Mapping, Protocol, Sequence,
    TYPE_CHECKING, TypeVar, runtime_checkable,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from db.models.agent_event import AgentEvent
    from .registry import KernelExtensions


# ---------------------------------------------------------------------------
# Interfaces
# ---------------------------------------------------------------------------


_EffectInput = TypeVar("_EffectInput", contravariant=True)
_EffectDecision = TypeVar("_EffectDecision", covariant=True)


class EffectAdapter(Protocol[_EffectInput, _EffectDecision]):
    """One kind of external effect, registered by the product that sends it (agent/effect_ledger.py).

    ``name`` is the ``adapter`` its effects are prepared with.
    ``owner_acknowledgeable``: its lost outcomes can only be parked in
    ``manual_review``, and the owner, after looking, may release them as
    failed (``acknowledge_parked_effects_locked``). Without ``reconcile``,
    recovery parks every unknown outcome; ``can_reconcile_without_handle``
    lets ``reconcile`` see an effect that recorded no provider handle. An
    effect bound to a physical resource is prepared and dispatched only
    through ``validate_locked``.
    """

    name: str
    owner_acknowledgeable: bool
    can_reconcile_without_handle: bool

    async def reconcile(self, effect: _EffectInput) -> _EffectDecision:
        """Interpret durable evidence without replaying the original paid dispatch."""

    async def validate_locked(self, db, fence, *, tenant_id: str, session_id: str, require_open: bool = True,
                              effect: Any = None, consume: bool = False) -> None:
        """Admit work on the resource ``fence`` names, in the ledger's transaction; raise to refuse.

        Lock order Session/Driver -> resource -> effect. ``require_open=False``
        (an effect already in flight looked up again) proves only that the
        resource still belongs to the session's owner. At the send boundary
        ``effect`` is the stored row, whose own pins are checked too, and
        ``consume`` is set when it crosses into ``submitting``.
        """


class FileDelivery(Protocol):
    """Record a delivered file within the transaction that commits its assistant part."""

    async def record_locked(self, db, session, part: dict) -> None: ...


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
    """Admits and meters every metered model call (``agent.model.llm.stream_llm`` and ``complete``, which reads it).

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


class RecoveryPhase(StrEnum):
    BEFORE_DRIVER = "before_driver"
    BEFORE_INBOX_WAKE = "before_inbox_wake"
    BEFORE_EFFECTS = "before_effects"


@runtime_checkable
class RecoveryHook(Protocol):
    """Runs in registration order in its declared recovery phase."""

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
    #: The sandbox working directory of the run.
    workdir: str = "/workspace"
    #: The agent's prompt is the base prompt (agent/prompts/system.py): build and
    #: plan, not a Task preset that carries its own accepted prompt.
    base_prompt: bool = False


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
    Optional check_batch(calls) receives canonical (tool_id, arguments) pairs across
    the whole response before dispatch. Return a ToolResult with failure_code to block
    every call. Optional batch_guidance() contributes its matching model instructions.

    A scoped catalog binds a step's tools to a directory read for that step
    (agent/tools/resolution.py): ``tool_ids`` names the declared tools whose
    registered definitions it replaces, ``scope(scope_key, user_id, project_id,
    workdir)`` checks the caller's scope before any directory is read, and
    ``async bind(tools, step)`` returns the step's tools with its own bound
    (``step`` is a ``CatalogueStep``). Scoped catalogs bind in registration
    order, each after the step's denied tools are stripped and stripped again.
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


# Tool hooks (docs/kernel-refactor/tool-pipeline.md). One tool body runs as:
# tool.before -> tool.admit -> (body clock starts) -> tool.around the body.
# None runs in the caller's transaction; each opens its own or none.
#
# Each runs once per call, wherever the call comes from. ``define_tool`` runs
# them for a call nobody dispatched (a direct call). ``ToolHooks``, which
# dispatches every model, Batch and nested call, runs them itself
# (``staged_tool_call``): ``tool.before`` when it prepares the call (an early
# refusal, before permission is asked) and again right before ``tool.admit``
# (a hold committed while permission was asked still refuses the body),
# ``tool.admit`` once and ``tool.around`` the body once; a ``define_tool`` body
# it calls runs none of them again.


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One tool call as the tool hooks see it."""

    tool_id: str
    #: The arguments as the model sent them, before validation.
    args: Any
    #: The call's ``ToolContext``.
    ctx: Any
    part_id: str = ""


class ToolHook(Protocol):
    """A plugin's part in tool calls: ordered hooks around one call, and run modes that narrow a step's tools.

    Every method is optional: at each hook the kernel calls, in registration
    order, every registered tool hook that defines it. An exception reaches
    the caller unchanged and refuses the call; what it means to the run (a
    held Task stops it, a spent budget ends the turn) is the plugin's outcome
    classification (``TurnHook.classify``), and a generic tool error handler
    re-raises one that stops the call (``stops_tool_call``).

    - ``tool.before``: ``before(call)`` when the call is prepared, before
      permission is asked, and again right before it is dispatched, each time
      after the hold checks' ``HoldPoint.TOOL``. It can only refuse.
    - ``tool.admit``: ``admit(call)`` once, after the run fence and the skip
      gate, right before the body clock starts: it counts the call or refuses it.
    - ``tool.around``: ``around(call, proceed)`` wraps the body. ``order`` comes
      with it: lower wraps outside higher, equal orders by registration.
    - ``tool.restrict``: ``restrict(parts)`` reads the run's completed tool
      parts: the mode they put it in, or None (falsy). In a mode the step offers
      only the tools ``admits(mode, tool_id)`` allows and its run-state fragments
      carry ``instruction(mode)``; every call is asked ``admits(mode, tool_id,
      arguments)`` before permission, and one refused is answered with
      ``refusal(mode)``: ``(title, text, failure_code)``.
    """

    name: str
    #: With ``around`` only.
    order: int

    async def before(self, call: ToolCall) -> None: ...

    async def admit(self, call: ToolCall) -> None: ...

    async def around(self, call: ToolCall, proceed: Callable[[], Any]) -> Any: ...

    def restrict(self, parts: Sequence[Any]) -> Any: ...

    def admits(self, mode: Any, tool_id: str, arguments: Any = None) -> bool: ...

    def instruction(self, mode: Any) -> str: ...

    def refusal(self, mode: Any) -> tuple[str, str, str]: ...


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
    in this process. That the person is being asked, and that the wait ended,
    is told to ``TurnHook.observe`` (``ApprovalWaiting``, ``ApprovalResolved``).
    """

    name: str

    async def register(self, request) -> Any:
        """Before the request is published: the request to wait on, or None to keep it."""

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


# Per-turn context (docs/kernel-refactor/memory-stage2-3.md). A context source
# adds a step's per-turn input: text on the newest user message, the account
# settings in the system prompt, and the turn's read scope. A contribution is
# ephemeral: rebuilt each step, re-authorized before each request is frozen and
# again close to dispatch, never saved as history, never shown to compaction.

#: ``ContextSource.failure``: what an exception or the time limit of ``contribute`` does.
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


class TransientText(str):
    """Request-only text that must not be stored: what was recalled from the person's memory.

    A prompt section may render it, and a contribution's ``fragment`` always
    counts as it. A request checkpoint records its digest and ``sources``
    (the ids of what it was read from), never the text
    (``session.request_checkpoint``). It is an ordinary ``str`` otherwise; a
    copy keeps the mark, text built from it does not.
    """

    sources: tuple[str, ...]

    def __new__(cls, text: str, sources: Sequence[str] = ()) -> "TransientText":
        value = super().__new__(cls, text)
        value.sources = tuple(str(source) for source in sources)
        return value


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
    """One provider's input to a step's requests. Ephemeral: never persisted as history.

    Optional ``source``: the name a request checkpoint lists ``fragment``
    under (default ``context``). A ``TransientText`` fragment (recalled
    memory) is recorded by its digest and ``sources``; any other fragment
    (the plan mode switch, a revision's baseline) by its text.
    """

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
    """One source's state for one run: opened with the run, closed when it ends."""

    def prefetch(self, turn: ContextTurn) -> None:
        """Start the turn's work early, at most once per turn. Must not block."""

    async def contribute(self, step: ContextStep) -> Contribution | None: ...

    async def unavailable(self, step: ContextStep, error: BaseException) -> Contribution | None:
        """What a ``status`` source contributes when ``contribute`` failed or ran out of time."""

    # Optional: ``async step_finished(step, message_id)`` once the step's assistant
    # message is saved, under the provider's failure policy (plan mode's plan card).

    def close(self) -> None: ...


class ContextSource(Protocol):
    """Where a request's context comes from beside saved history, and what of history it may carry.

    Every method is optional: at each call point the kernel asks, in
    registration order, every registered source that defines it.

    - Per-turn input: ``open_run(session_id)`` opens one ``ContextRun`` per
      agent run; ``failure`` (one of ``CONTEXT_FAILURES``) and ``time_limit``
      (seconds bounding ``contribute``; None leaves the bound to the source)
      come with it. ``claimed(lease, batch)``: a woken run claimed its input,
      before it starts.
    - Isolation: ``isolated(session)``, a persistent session policy that cuts
      a session off from the person's own context. An isolated session gets
      none of ``withheld`` (tool names or ids), and the kernel leaves the
      person's account identity out of what it builds for it.
    - Transient output: tool results whose text is only ever read fresh;
      history keeps references, never the text. ``operation(tool, part)`` is
      asked only about ``tool_ids`` (and fails closed only for them);
      ``guard(part, verified=)`` is every request's copy of a history part.
      It applies to records saved before the rule too, so it is registered
      with the obligations that stay when the feature writing such results is
      left out.
    - History projection: ``project(messages, ...)`` re-reads transient tool
      evidence of a request's history under current permissions and returns
      detached messages (saved history never changes), with the step's
      ``ctx`` or, for compaction, the session and user only;
      ``needs_refresh(messages, ctx=)`` says whether evidence must be re-read
      close to dispatch (with ``ctx``: what its latest projection used).
    """

    name: str
    #: With ``open_run``.
    failure: str
    time_limit: float | None
    #: With ``isolated``.
    withheld: frozenset[str]
    #: With ``operation``.
    tool_ids: frozenset[str]

    def open_run(self, session_id: str) -> ContextRun: ...

    def claimed(self, lease: Any, batch: Any) -> None: ...

    def isolated(self, session) -> bool: ...

    def operation(self, tool: Any, part: Mapping[str, Any]) -> str | None: ...

    def guard(self, part: dict, *, verified: bool) -> dict: ...

    async def project(self, messages: list, *, ctx=None, session_id: str | None = None,
                      user_id: str | None = None, for_compaction: bool = False) -> list: ...

    def needs_refresh(self, messages: Sequence[Any], *, ctx=None) -> bool: ...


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


@dataclass(frozen=True, slots=True)
class InboxSubscription:
    """One registered transactional callback for a specific Inbox transition."""
    name: str
    apply_locked: Callable[[Any, Any], Awaitable[Any]]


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


class HoldPoint(StrEnum):
    """Where the kernel asks whether a Session's automatic work is held."""

    #: ``driver.reserve_run``: the caller's transaction, after the Session row
    #: lock and before the driver state lock (``lock=True``).
    RUN_RESERVE = "run_reserve"
    #: ``driver.reserve_recovered_run``: the same, taking over an expired run.
    RUN_RECOVER = "run_recover"
    #: ``session.request_checkpoint.checkpoint_model_request``: the checkpoint's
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
    #: ``tool.before`` (``ToolContext.assert_dispatch_allowed``): own
    #: transaction, when a tool call is prepared and again right before it is
    #: dispatched, before the tool hooks' ``before``.
    TOOL = "tool"
    #: ``llm.stream_llm`` (and ``complete``): own transaction, before the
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
    Protocol's own stubs do not count). The ``_locked`` callbacks run in the caller's transaction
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

    The question runtime's run end, after its transaction committed, is told
    to ``TurnHook.observe`` (``RunFinished``).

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


@dataclass(frozen=True)
class ReasoningProfile:
    """Selectable effort ids for one exact model route, and what each sends.

    A model's own controls are ``agent.model.profile.ModelProfile.reasoning``.
    Values are model-owned rather than one global enum: DeepSeek's strongest
    tier is ``max``, while recent GPT-5 models call the equivalent tier
    ``xhigh``.  Keeping that distinction lets the API advertise only values
    the selected model can actually honor. A chat route may offer other
    controls on a model (``ChatStep.reasoning``), derived from the model's own
    with ``unpinned``.
    """

    variants: tuple[str, ...] = ()
    default_variant: str | None = None
    #: Every effort the model honours (``variants`` and ``vision_variant``
    #: among them), lowered to provider parameters.
    wire: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: The effort the server picks for direct visual inspection.
    vision_variant: str | None = None
    #: A product tier fixes the effort: any requested variant is the default.
    pinned: bool = False

    def unpinned(self, default: str) -> "ReasoningProfile":
        """These controls with every effort the model honours selectable, ``default`` unless named."""
        variants = tuple(self.wire)
        return replace(self, variants=variants, pinned=False,
                       default_variant=default if default in variants else self.default_variant)


@dataclass(frozen=True, slots=True)
class ChatStep:
    """The model one step of a conversation calls, and the reasoning it may choose there.

    The loop binds it to the step's ``ToolContext.chat_step``; model calls read
    ``reasoning`` from there.
    """

    model_id: str
    variant: str | None
    #: The reasoning controls offered on ``model_id``; None keeps the model's own.
    reasoning: ReasoningProfile | None = None


class ChatRoute(Protocol):
    """One conversation's own route for a run, as its ``ChatRouter`` opened it.

    ``model_id`` names the conversation's model until a step resolves its own.
    ``step`` resolves a step from the turn's user message, the agent's own
    model and a resumed compaction marker's message; ``step(user_message)``
    alone gives the model of an auxiliary call such as the title.
    """

    model_id: str

    def step(self, user_message, *, agent_model: str | None = None, compaction=None) -> ChatStep: ...


class ChatRouter(Protocol):
    """Takes a conversation off the product chat route; at most one is registered.

    ``route`` is asked once per run and returns None for a conversation on the
    product route. A routed run resolves each step's model through its route,
    starts its context prefetch once that model is known, and generates its
    title on the route's model at that model's own reasoning default.
    """

    name: str

    async def route(self, session) -> ChatRoute | None: ...


@dataclass(frozen=True, slots=True)
class StoppedReply:
    """A step whose reply stopped with text, as ``TurnHook.reminder`` sees it."""

    ctx: Any
    session_kind: str | None
    session_id: str
    user_id: str
    text: str
    #: The run's Assistant message ids so far (the loop's own set).
    message_ids: Any
    #: The session kind's runtime view of this step, if it has one (opaque to the kernel).
    view: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class RunFinished:
    """A run ended in error or completed idle (the release of its Driver lease settled its turn),
    or its recovery ended it in error; told once, after the transaction that ended it committed."""

    ticket: Any
    failed: bool


@dataclass(frozen=True, slots=True)
class ApprovalWaiting:
    """A permission request is asking the person (``permission/permission.py``), ``ticket`` its run."""

    request: Any
    ticket: Any


@dataclass(frozen=True, slots=True)
class ApprovalResolved:
    """A permission request's wait ended, decided or not."""

    request_id: str
    user_id: str


class TurnHook(Protocol):
    """The ordered hooks of a turn's life. Every method is optional.

    The kernel calls, in registration order, every hook that defines the method:

    - ``step.pre``: ``agent_for_turn(session, user_message_id)`` when a step
      resolves its agent (and when a routed conversation asks before its run).
      The first agent wins; None keeps the user's selection.
    - ``request.error``: ``classify(error)`` reads a plugin's exception, None
      meaning "not mine"; the first answer wins. It never raises and does no
      I/O, since it runs in exception handlers; one that raises anyway is
      logged and counts as "not mine" (``refusal_of``).
    - ``turn.stopping``: ``reminder(reply)`` may give a stopped reply one
      corrective step, the reminder the next request carries. Asked only when
      the loop would take another step (the reply stopped with text, nothing
      aborted, steps and model requests remain, no reminder yet this run).
      The first reminder wins. ``stopping(session_id, user_id)``: the run's
      last step is done and it still owns the Session, before its finalizing
      phase and before the Session goes idle, so a prompt racing the idle
      Session never meets what it appends (cron/plugin.py: scheduled results
      queued while the Session was busy). It opens its own transactions. A
      revoked run calls none; ``RunRevoked`` stops the run, a lost lease
      reaches its caller, and any other exception is logged and skips the
      hooks after it: what they would have appended waits for the next run.
    - ``observe``: ``observe(fact)`` is told ``RunFinished``, ``ApprovalWaiting``
      and ``ApprovalResolved`` after the change they report is durable. It opens
      its own transaction; its exception is logged and never raised (a notice
      is not part of the turn). It ignores facts it does not know.

    Exceptions of the other hooks reach the caller.
    """

    name: str

    async def agent_for_turn(self, session, user_message_id: str) -> str | None: ...

    def classify(self, error: BaseException) -> Refusal | None: ...

    async def reminder(self, reply: StoppedReply) -> str | None: ...

    async def stopping(self, session_id: str, user_id: str) -> None: ...

    async def observe(self, fact: RunFinished | ApprovalWaiting | ApprovalResolved) -> None: ...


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
class RollingSummary:
    """How a kind folds old history after an answered ordinary turn (``agent.context.pressure.roll_history``).

    Once the model surface holds more than ``messages`` messages, the history
    is summarized with the kind's ``summary_instructions``, keeping the newest
    ``tail_turns`` turns (at most ``tail_tokens``) verbatim. The summary has
    its own ``seconds`` deadline and yields to input that arrives meanwhile;
    one that was cut short is not tried again for ``retry_minutes``.
    """

    messages: int
    tail_turns: int
    tail_tokens: int
    seconds: float
    retry_minutes: int


class TurnBudget(Protocol):
    """What the agent loop uses of a run's turn budget (``SessionKindPolicy.open_turn_budget``).

    ``check`` raises once the turn's limit is spent (an exception the kind's
    plugin classifies as ``Outcome.END_TURN``); ``admit`` counts one model
    request (``kind`` ``"request"``) by its identity; ``needs_reply`` asks
    for the final answer instead of another round; ``error`` (a step error's
    ``code``/``message``) is set once spent, and ``reconcile_error`` may
    rewrite it; ``close`` stops its clock and may be called more than once.
    Budgets may supply ``final_reply_prompt`` when requesting a final answer.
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
    """The turn input cannot be dispatched, including after a request is rebuilt.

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


class SessionStepPolicy(Protocol):
    """Projection, request context and completion for one model step.

    Session kinds can implement authorize_tool(ctx, tool_id, args) to refuse
    a call before permission is requested. authorize_input_reference(ctx, tool_id,
    args) can distinguish a human-selected read from model tool access. Without
    it, the same admission applies to both. Each policy checks its ownership.
    """

    async def step_view(self, step: KindStep) -> Any: ...
    def view_tools(self, view: Any) -> frozenset[str] | None: ...
    def view_fragments(self, view: Any) -> list[str]: ...
    async def project_history(self, view: Any, messages: list, *, ctx, for_compaction: bool) -> list: ...
    def guard_history_part(self, part: dict, *, verified: bool) -> dict: ...
    def request_built(self, view: Any, ctx, messages: list) -> None: ...
    def request_context(self, view: Any, ctx) -> Any: ...
    def single_candidate(self, view: Any) -> bool: ...
    async def ends_turn(self, view: Any, ctx) -> bool: ...


class SessionTransactionPolicy(Protocol):
    """Session-kind hooks called inside the kernel's write transaction."""

    def model_request_context(self, context: Any) -> dict | None: ...
    async def select_turn_locked(self, db, owner, *, include_next_turn: bool) -> list | None: ...
    async def claimed_locked(self, db, owner, rows: list, *, run_fence, turn_id: str) -> None: ...
    async def message_finished_locked(self, db, session_row, row, info, *, run_fence,
                                      created_parts: list | None) -> None: ...


class SessionKindPolicy(SessionStepPolicy, SessionTransactionPolicy, Protocol):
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
      as this ``RollingSummary`` says (None: never), with ``summary_instructions``,
      which compaction also uses.
    - ``protects_current_input``: compaction keeps this run's human input verbatim.
    - ``interruption_note_opens_turn``: the server's note about an earlier stop
      starts a turn; ``interruption_marker`` adds the note's message fields.
    - ``reserved_tools``: tool ids no session of another kind is offered.

    Steps: ``step_view`` is the kind's view of a step (None: none, and the
    kernel treats the step as a plain one). With a view the kernel asks the
    ``view_*`` methods, ``project_history``, ``request_built``,
    ``request_context``, ``single_candidate`` and ``ends_turn``; without one it
    asks none of them. ``view_tools`` is the turn's tool scope: the system
    message lists exactly it, so it should not change between a turn's steps.
    ``guard_history_part`` runs on every request's history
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
    rolling_summary: RollingSummary | None
    protects_current_input: bool
    interruption_note_opens_turn: bool
    reserved_tools: frozenset[str]
    summary_instructions: str | None

    def refusal(self, code: str) -> str: ...
    def agent_definition(self) -> Any: ...
    async def open_turn_budget(self, lease) -> TurnBudget | None: ...
    async def system_prompt(self, request: PromptRequest) -> list[str] | None: ...
    def interruption_marker(self, *, reason: str, run_id: str | None, generation: int | None) -> dict: ...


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
    rolling_summary: RollingSummary | None = None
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
    ``source_session_id`` names the session a fork copied; a fork runs it
    after the copied history, so its events follow the copy's seed.
    """

    name: str

    async def created_locked(self, db, row, *, source_session_id: str | None = None) -> None: ...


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

    Optional hooks, each run at a fixed position of the entry point's lifespan
    and, between plugins, in registration order (backend/kernel_plugins.py):
    ``mount(app)`` adds routes; ``startup(app)`` runs once the database engine
    and event bus are ready, before the kernel's own background services
    (startup checks, schedulers and recovery a later plugin or the kernel's
    recovery relies on); ``start_background(app)`` runs after the kernel's own
    background services started; ``stop_background(app)`` returns named stop
    operations that the entry point runs together with its own;
    ``shutdown(app)`` runs last, in reverse order, after agent loops drained.
    A plugin's ``startup``, ``start_background``, ``stop_background`` or
    ``shutdown`` that raises is logged and the other plugins' go on.

    A plugin with ``stop_background`` declares ``background_services``: every
    name it may return. Names are unique across plugins; one that matches a
    name of the entry point's own services is kept as ``<plugin>.<name>``.
    """

    name: str

    def register(self, registry: "KernelExtensions") -> None: ...
