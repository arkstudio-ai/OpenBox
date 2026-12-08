"""Tool base class and define_tool factory."""
from __future__ import annotations

import asyncio
import time
import posixpath
from dataclasses import InitVar, dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Awaitable, Literal

from pydantic import BaseModel, Field

from agent.extensions import (
    ToolCall, admit_tool_call, check_tool_guards, claim_staged_call, plugin_state, run_tool_call,
    set_plugin_state,
)
from core.log import create_logger

from tool.framework.permission_subjects import PermissionSubjects, require_declared

if TYPE_CHECKING:
    from permission.permission import CataloguePermissions

log = create_logger("tool")

#: Product fields kept in ``ToolContext._plugin_state`` (agent.extensions.plugin_state),
#: not in kernel fields: name -> (plugin state key, default). Reading or assigning
#: the attribute, the constructor keyword and ``dataclasses.replace`` work as they
#: did when each was a field, and ``copy.copy`` keeps the same separation.
PLUGIN_FIELDS: dict[str, tuple[str, Any]] = {
    # Original session for cron jobs (cron tool uses this).
    "origin_session_id": ("cron.origin_session_id", ""),
    # App submission or the same render resumed by the backend.
    "guided_video_render": ("video.guided_render", False),
    # Also applies to subsequent edits in this conversation.
    "production_output_language": ("video.output_language", ""),
    # Ephemeral source projection; only the main loop binds it into the exact
    # model.requested checkpoint. Never populated from model/tool metadata.
    "_assistant_context": ("assistant.context", None),
    # Bound by the loop to the original user turn, never by tool arguments.
    "memory_turn": ("memory.turn", None),
    "memory_read_budget": ("memory.read_budget", None),
    # Directors explicitly mark constituent media that are only inputs to a later deliverable.
    "transient_output": ("media.transient_output", False),
}
_UNSET: Any = object()


class DelegatedToolArguments(BaseModel):
    """Validated arguments for a tool which delegates to a separately authorized operation.

    The dispatcher (``ToolHooks``) authorizes ``permission_target()`` once, on
    these validated arguments, before the body runs.
    """

    def permission_target(self) -> tuple[str, dict]:
        raise NotImplementedError

    def permission_aliases(self) -> tuple[tuple[str, bool], ...]:
        """Other names a permission rule may use for the target, each with whether several tools share it.

        A rule naming an alias applies to the target as if it named the target;
        for a shared alias only deny and wildcard rules do
        (``agent.tools.permission.aliased_rules``).
        """
        return ()


class ToolResult(BaseModel):
    """Result returned by a tool execution."""
    title: str = ""
    output: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def failure(cls, title: str, output: str, code: str, **metadata) -> ToolResult:
        return cls(title=title, output=output, metadata={**metadata, "error": True, "failure_code": code})


@dataclass
class ToolContext:
    """Context passed to tool execution functions."""
    session_id: str = ""
    origin_session_id: InitVar[str] = _UNSET  # PLUGIN_FIELDS
    user_id: str = ""
    workspace_id: str = ""
    timezone: str | None = None
    project_id: str = ""
    sandbox: Any = None  # SandboxClient
    sandbox_error: dict | None = None  # Expected unavailability, not a failed LLM turn
    bus: Any = None
    abort: asyncio.Event = field(default_factory=asyncio.Event)
    message_id: str = ""
    part_id: str = ""  # The tool call's part ID
    # Stable for the complete Agent run, including all tool-result steps and
    # compaction. In-memory budgets must not reset with every assistant message.
    run_id: str = ""
    run_generation: int = 0
    guided_video_render: InitVar[bool] = _UNSET  # PLUGIN_FIELDS
    production_output_language: InitVar[str] = _UNSET  # PLUGIN_FIELDS
    agent_id: str = ""
    # Bound by the loop for attribution, never accepted from tool arguments.
    model_id: str = ""
    # The step's route (agent.extensions.ChatStep): its variant and the
    # reasoning controls offered on its model. None outside a loop step.
    chat_step: Any = field(default=None, kw_only=True)
    # Opaque per-plugin state (agent.extensions.plugin_state). The kernel never
    # reads it; a write replaces the mapping, so a copy never changes its parent.
    _plugin_state: dict[str, Any] = field(default_factory=dict, repr=False)
    # Monotonic time the current call's body was admitted; None until it is.
    _body_started: float | None = None
    # The tool part whose request this context last announced to observers;
    # dedupes tool.requested and binds a permission request to its call.
    _requested_part_id: str | None = None
    workdir: str = "/workspace"  # Session-specific working directory
    # Tools exposed for this agent turn. Nested dispatchers such as `batch`
    # must not use the global registry to escape the current agent's allowlist.
    available_tools: frozenset[str] | None = None
    # Exact ToolInfo objects selected for this provider step. Composite tools
    # execute through this immutable lookup instead of re-reading the global
    # registry after a plugin/catalogue generation has changed.
    _tool_execution_lookup: Any = None
    _step_tool_binding: Any = None
    # Copied call contexts share only their step's namespaced read/search state.
    _step_state: dict[tuple[str, object], Any] = field(default_factory=dict, repr=False, kw_only=True)
    _assistant_context: InitVar[dict[str, Any] | None] = _UNSET  # PLUGIN_FIELDS
    memory_turn: InitVar[Any] = _UNSET  # PLUGIN_FIELDS
    memory_read_budget: InitVar[Any] = _UNSET  # PLUGIN_FIELDS
    # Actual image bytes retained in this provider request, independent of
    # optional trajectory recording. Never supplied by the model or tool args.
    _resource_image_inputs: dict[str, dict] | None = None
    # Inline bytes actually sent in this request, kept only in memory for a
    # bounded multimodal review. Never persisted as tool metadata or history.
    _image_input_uris: dict[str, str] | None = field(default=None, repr=False)
    # Permission callback installed by the processor for nested tool calls.
    # It returns a ToolResult when execution must be blocked, else None.
    _authorize_tool: Any = None
    # Staged nested-tool lifecycle installed by ToolHooks for composite tools.
    # Production ``batch`` must use this instead of calling registry executors
    # directly; direct tool unit tests may omit it.
    _nested_tool_runtime: Any = None
    _on_output: Any = None  # Callback: async fn(output: str) for incremental output updates
    # Exact Agent ownership callback. Agent-loop contexts install the current
    # RunLease method; Cron/compaction/direct tool contexts intentionally leave
    # it unset because they are not owned by an Agent Driver generation.
    _assert_current: Any = None
    # Optional combined callback: it MUST check both the question execution
    # and exact Agent Driver lease from fresh SQL, never a cached decision.
    _assert_all_current: Any = None
    # Portable capability discovery. The catalogue has already passed the
    # agent allowlist and whole-tool permission filter. Only the reviewed
    # capability_search implementation invokes the typed commit callback;
    # ordinary ToolResult metadata is never interpreted as a capability grant.
    _capability_catalog: Any = None
    _capability_discovery_ids: frozenset[str] | None = None
    _commit_tool_reveal: Any = None
    # Resolves a previously deferred directory only inside a real discovery
    # call. It may update discovery, never this response's executable tools.
    _activate_tool_catalog: Any = None
    _capability_search_calls: int = 0
    _capability_revealed_ids: set[str] = field(default_factory=set)
    _capability_result_chars: int = 0
    # Request-scoped hard limits copied from ToolExposureConfig.  Keeping
    # these on the context makes the discovery tool pure with respect to
    # global config reloads: one step observes one immutable budget snapshot.
    _capability_max_search_calls: int = 2
    _capability_max_reveals: int = 5
    _capability_max_result_chars: int = 2_000
    # Versioned, JSON-safe effective authority that Task persists on a child
    # descriptor.  It is built by the loop after tool resolution and includes
    # every inherited must-pass permission plane.
    _subagent_authority_snapshot: dict[str, Any] | None = None
    # Provider-native discovery is populated only after endpoint/model/account
    # binding and catalogue gates pass.  The portable slot remains resident in
    # the logical catalogue but is removed from the native provider wire.
    _native_tool_plan: Any = None
    _native_portable_tools: Any = None
    _native_portable_system: Any = None
    _native_binding: Any = None
    _native_capability_key: Any = None
    _native_record_capability: Any = None
    _native_reveal_ttl_seconds: int = 1_800
    _native_max_persisted_reveals: int = 8
    transient_output: InitVar[bool] = _UNSET  # PLUGIN_FIELDS
    # The projected Messages the provider received in this step (after the
    # compaction replacement, memory read policy and assistant projection).
    # Bound by the loop, read-only for tools: the Skill loader uses it to tell
    # whether an unchanged body is still in context. None outside the loop.
    _history_view: Any = field(default=None, repr=False)

    def __post_init__(self, origin_session_id, guided_video_render, production_output_language,
                      _assistant_context, memory_turn, memory_read_budget, transient_output) -> None:
        values = {"origin_session_id": origin_session_id, "guided_video_render": guided_video_render,
                  "production_output_language": production_output_language,
                  "_assistant_context": _assistant_context, "memory_turn": memory_turn,
                  "memory_read_budget": memory_read_budget, "transient_output": transient_output}
        for name, (key, default) in PLUGIN_FIELDS.items():
            value = values[name]
            if value is _UNSET:
                continue
            # A default for a key never set adds nothing (dataclasses.replace passes every field).
            if key not in self._plugin_state and type(value) is type(default) and value == default:
                continue
            set_plugin_state(self, key, value)

    def step_state[T](self, namespace: object, factory: Callable[[], T]) -> T:
        key = (self.message_id, namespace)
        if key not in self._step_state:
            self._step_state[key] = factory()
        return self._step_state[key]

    async def update_output(self, output: str) -> None:
        """Push incremental output update (for real-time tool display)."""
        if self._on_output:
            await self._on_output(output)

    async def assert_run_current(self) -> None:
        """Fence a provider/tool commit when this context belongs to a run."""
        if self._assert_all_current is not None:
            await self._assert_all_current()
            return
        from question.runtime import assert_current
        await assert_current("tool")
        if self._assert_current is not None:
            await self._assert_current()

    async def assert_dispatch_allowed(self) -> None:
        """The registered tool guards (agent.extensions.ToolGuard), in registration order."""
        await check_tool_guards(self)

    @property
    def files(self):
        """The call's file system (agent.execution_space.FileSystem); ``sandbox`` unless a plugin chose another."""
        from agent.execution_space import files_of
        return files_of(self)

    @property
    def processes(self):
        """The call's process runner (agent.execution_space.ProcessRunner); ``sandbox`` unless a plugin chose another."""
        from agent.execution_space import processes_of
        return processes_of(self)

    @property
    def run_fence(self) -> tuple[str, str, int] | None:
        if not self.session_id or not self.run_id or self.run_generation <= 0:
            return None
        return self.session_id, self.run_id, self.run_generation

    def resolve_file_path(
        self,
        raw_path: str,
        *,
        allow_user_scope: bool = False,
    ) -> str:
        """Resolve one model path against the Session project directory.

        Desktops are assigned per user. Absolute workspace paths keep their
        existing meaning (in particular /workspace/uploads attachments), while
        relative paths resolve inside the current project.

        The existing per-user sandbox owns filesystem access. Keep main's
        absolute paths (including /tmp and installed Skill directories); a
        project directory is a working directory, not a tenant boundary.
        ``allow_user_scope`` remains accepted for existing tool callers.
        """
        value = str(raw_path or "")
        if not value or "\x00" in value:
            raise ValueError("file path is empty or invalid")

        workspace_root = "/workspace"
        workdir = posixpath.normpath(str(self.workdir or workspace_root))
        if not posixpath.isabs(workdir):
            raise ValueError("Session workdir is not absolute")
        normalized_input = posixpath.normpath(value)
        if value.startswith("/"):
            candidate = normalized_input
        else:
            candidate = posixpath.join(workdir, value)
        candidate = posixpath.normpath(candidate)

        return candidate


def _plugin_field(name: str, key: str, default: Any) -> property:
    def get(self):
        return plugin_state(self, key, default)

    def set(self, value):
        set_plugin_state(self, key, value)

    return property(get, set, doc=f"``{name}``, kept in the plugin state slot {key!r}.")


for _name, (_key, _default) in PLUGIN_FIELDS.items():
    setattr(ToolContext, _name, _plugin_field(_name, _key, _default))
del _name, _key, _default


SandboxRequirement = bool | Callable[[dict], bool]
BatchCheck = Callable[[tuple[tuple[str, Any], ...]], ToolResult | None]
#: Result metadata a ``BatchCheck`` refusal carries (the image batch limit).
BATCH_CHECK_METADATA = frozenset({"max_batch_calls", "requested_calls"})
Interaction = Literal["none", "question", "approval"]
Exposure = Literal["default", "resident", "discovery", "loader"]


def needs_sandbox(requirement: SandboxRequirement, arguments) -> bool:
    if callable(requirement):
        return requirement(arguments) if isinstance(arguments, dict) else True
    return requirement


@dataclass(frozen=True, slots=True)
class Supersedes:
    """How a later output of a tool replaces an earlier one (agent/context/compaction.py).

    ``key(arguments, metadata)`` names what a completed call loaded, from its
    arguments and result metadata; None when that output is not a copy a later
    one may replace (a pointer to an earlier copy, a failed load). The pruner
    keeps the newest copy per key and may clear the older ones, even when
    ``never_prune`` is set; outputs without a key stay protected. In a
    summary's input a kept copy becomes ``note(key)``: the summary replaces the
    copy, so it should say what to load again.
    """

    key: Callable[[dict, dict], str | None]
    note: Callable[[str], str]


@dataclass
class ToolInfo:
    """Definition of a tool."""
    id: str
    description: str
    parameters: type[BaseModel]
    execute: Callable[..., Awaitable[ToolResult]]
    # Metadata
    sandbox_required: SandboxRequirement = True
    # Whether output should never be pruned (agent/context/compaction.py).
    never_prune: bool = False
    # Whether a later output replaces an earlier one (the Skill tool's bodies).
    supersedes: Supersedes | None = None
    # Optional coroutine ``(ruleset, workspace_id) -> str`` giving prompt text
    # the tool adds beside the A3 tool-name listing in portable mode (the
    # Skill tool's built-in catalogue, A4); "" adds none. The text counts
    # toward the resident budget, not the definition gate. The kernel calls it
    # instead of importing the tool's package.
    resident_prompt: Callable[[CataloguePermissions, str | None], Awaitable[str]] | None = None
    # False for tools that mutate one shared state machine and therefore must
    # never be launched by the generic parallel batch dispatcher.
    # None preserves legacy Batch availability, but runs the tool serially.
    # Only an explicit True enables the new scheduler's parallel execution.
    parallel_safe: bool | None = None
    # Explicit permission for independent, serial children in a composite.
    # This does not grant permission to overlap their paid side effects.
    batch_serial_safe: bool = False
    body_timeout: Callable[[dict, ToolContext], float] | None = None
    # A JSON Schema to advertise verbatim instead of deriving one from
    # `parameters`. Needed for tools whose shape is only known at runtime —
    # structured output builds its schema from what the caller asked for.
    raw_schema: dict | None = None
    # Exposure identity is platform-owned metadata.  It is intentionally
    # separate from descriptions/SKILL content so untrusted text cannot grant
    # a tool a pack, a trust plane, or same-response execution authority.
    source: str = "builtin"  # builtin | custom | mcp | synthetic
    plane: str = "platform"  # platform | sandbox
    canonical_id: str | None = None
    provider_name: str | None = None
    discovery_hint: str = ""
    pack: str | None = None
    same_response_safe: bool = False
    # Read-only and takes a range or filter (read, grep, glob): when its
    # result is cut, the note says to call it again narrower. Every other
    # tool's note only says what was omitted, since a second call would
    # repeat its side effects (another bash command, a new paid Task child).
    narrowable_output: bool = False
    # Optional plugin-supplied description while discovery is deferred.
    deferred_description: Callable[[CataloguePermissions, str | None], Awaitable[str | None]] | None = None
    # A scoped workflow may require its sole permitted tool on this step.
    resident_when_sole: bool = False
    # Read the owner-scoped receipt after an interrupted dispatch, without submitting work.
    interrupted_receipt: Callable[[dict, ToolContext, str], Awaitable[ToolResult | None]] | None = None
    # Exact names the step's loader can offer to the model, before its directory is shortened.
    model_invocable_names: frozenset[str] = frozenset()
    # A directly bound tool keeps its whole-response admission policy outside production assembly.
    check_batch: BatchCheck | None = None
    # What the tool declares to the kernel, which never branches on its id.
    # The subjects its permission rules match (tool/framework/permission_subjects.py);
    # None matches every rule for the tool against "*". Required when the
    # parameters name a path (PATH_ARGUMENTS).
    permission_subjects: PermissionSubjects | None = None
    # A call that asks the person something on its own card ("question") or
    # for an approval ("approval") may run while another question waits. A
    # callable decides from the call's arguments.
    interaction: Interaction | Callable[[dict], Interaction] = "none"
    # The tool's own keys of result metadata its persisted part keeps, beside
    # the keys every part keeps (agent/tools/result_metadata.py).
    persisted_metadata: frozenset[str] = frozenset()
    # Dispatches child calls: each call gets a NestedToolRuntime, so every
    # child is a durable call authorized like a direct one.
    needs_nested_runtime: bool = False
    # Drives a desktop's input: a physical desktop prepares the input
    # (resource controls, an observation) before the call is approved.
    desktop_input: bool = False
    # How the exposure planner treats it (agent/tools/exposure.py). "resident":
    # materialized for every agent allowed to call it. "discovery": resident,
    # and it reads the step's directory, so a deferred step activates the
    # directory when it is called. "loader": reads the directory, not resident.
    exposure: Exposure = "default"
    # May be named in the prompt's listing of tools to load: not the
    # discovery tools, whose descriptions can carry sandbox Skill names.
    listed: bool = True
    # Tools whose definitions a call needs in the same request.
    companions: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        require_declared(self.id, self.parameters, self.permission_subjects)


def call_interaction(tool: ToolInfo | None, args: dict) -> Interaction:
    """What a call of ``tool`` asks the person (``ToolInfo.interaction``); "none" for an unknown tool."""
    interaction = getattr(tool, "interaction", "none")
    return interaction(args) if callable(interaction) else interaction


def validate_tool_arguments(tool_id, schema, args):
    """``args`` validated (and repaired) against ``schema``, or the invalid-arguments result."""
    from tool.framework.argument_repair import validate
    try:
        return validate(schema, args, tool_id=tool_id)
    except Exception as exc:
        # Arguments may contain credentials or signed URLs.
        log.warning(f"Tool {tool_id} validation failed: {type(exc).__name__}")
        return ToolResult(title=f"Invalid input for {tool_id}", output=f"Parameter validation error: {exc}",
                          metadata={"error": True, "error_code": "invalid_arguments"})


async def bounded_result(result: ToolResult, ctx, *, narrowable: bool, runs_in_sandbox: bool,
                         duration: float) -> ToolResult:
    """``result`` as the model is shown it: its output within the length limits, with its body time.

    A result its body already bounded to these limits (a Task result) is left
    as it is; the body's own ``truncated`` mark is kept either way. Only a tool
    that runs in the sandbox may have its full output written there
    (``bound_tool_output``).
    """
    from tool.framework.truncation import bound_tool_output
    truncated = await bound_tool_output(result.output, ctx, narrowable=narrowable, runs_in_sandbox=runs_in_sandbox)
    return ToolResult(
        title=result.title,
        output=truncated.content,
        metadata={**result.metadata,
                  "truncated": truncated.truncated or bool(result.metadata.get("truncated")),
                  "duration": duration},
    )


async def authorize_delegated(arguments: DelegatedToolArguments, ctx) -> ToolResult | None:
    """Authorize a delegated operation no dispatcher authorized (a direct call), through the call's callback."""
    target, target_arguments = arguments.permission_target()
    if ctx._authorize_tool is None:
        return ToolResult(title="Permission unavailable", metadata={"blocked": True},
                          output="The underlying tool permission could not be checked.")
    return await ctx._authorize_tool(target, target_arguments)


def define_tool(
    tool_id: str,
    *,
    description: str,
    parameters: type[BaseModel],
    execute: Callable[..., Awaitable[ToolResult]],
    sandbox_required: SandboxRequirement = True,
    execution_service: Literal["files", "processes"] | None = None,
    never_prune: bool = False,
    supersedes: Supersedes | None = None,
    deferred_description: Callable[[CataloguePermissions, str | None], Awaitable[str | None]] | None = None,
    resident_prompt: Callable[[CataloguePermissions, str | None], Awaitable[str]] | None = None,
    parallel_safe: bool | None = None,
    batch_serial_safe: bool = False,
    body_timeout: Callable[[dict, ToolContext], float] | None = None,
    interrupted_receipt: Callable[[dict, ToolContext, str], Awaitable[ToolResult | None]] | None = None,
    raw_schema: dict | None = None,
    source: str = "builtin",
    plane: str = "platform",
    canonical_id: str | None = None,
    provider_name: str | None = None,
    discovery_hint: str = "",
    pack: str | None = None,
    same_response_safe: bool = False,
    narrowable_output: bool = False,
    check_batch: BatchCheck | None = None,
    permission_subjects: PermissionSubjects | None = None,
    interaction: Interaction | Callable[[dict], Interaction] = "none",
    persisted_metadata: frozenset[str] = frozenset(),
    needs_nested_runtime: bool = False,
    desktop_input: bool = False,
    exposure: Exposure = "default",
    listed: bool = True,
    companions: frozenset[str] = frozenset(),
) -> ToolInfo:
    """A tool whose body receives its validated arguments.

    The dispatcher (``ToolHooks``) validates the arguments before the call
    starts and bounds the result after it (docs/kernel-refactor/tool-pipeline.md);
    when it staged this very call, only the body runs here. A call nobody
    dispatched (a direct call) runs the same steps here, without permission.
    """

    async def wrapped_execute(args: dict, ctx: ToolContext) -> ToolResult:
        ctx = ctx or ToolContext()
        if execution_service is not None:
            from agent.execution_space import using_execution_space
            with using_execution_space(ctx):
                return await _execute_call(args, ctx)
        return await _execute_call(args, ctx)

    async def _execute_call(args: dict, ctx: ToolContext) -> ToolResult:
        staged = claim_staged_call(ctx)
        if getattr(ctx, "sandbox_error", None) and needs_sandbox(sandbox_required, args):
            service = getattr(ctx, execution_service) if execution_service else None
            if service is None or service is ctx.sandbox:
                return ToolResult(
                    title="Sandbox unavailable",
                    output=ctx.sandbox_error["detail"],
                    metadata={"error": True, **ctx.sandbox_error},
                )
        validated = staged.arguments if staged is not None else None
        if type(validated) is not parameters:
            # A direct call, or a wrapper whose dispatcher validated another definition.
            validated = validate_tool_arguments(tool_id, parameters, args)
            if isinstance(validated, ToolResult):
                return validated
            if isinstance(validated, DelegatedToolArguments):
                refusal = await authorize_delegated(validated, ctx)
                if refusal is not None:
                    return refusal
        if staged is not None:
            return await execute(validated, ctx)
        return await _direct_call(args, validated, ctx)

    async def _direct_call(args: dict, validated: BaseModel, ctx: ToolContext) -> ToolResult:
        from agent import recording
        trace = recording.context_of(ctx) or recording.current()
        if trace is not None:
            await recording.record("tool.started", {"tool": tool_id,
                "effective_arguments": recording.public_value(validated),
                "timing_source": "producer_monotonic"}, context=trace)
        stream = recording.tool_body(ctx, trace, tool=tool_id, owner=wrapped_execute)
        # Guards, admissions, then the body inside the registered wrappers,
        # each once (docs/kernel-refactor/tool-pipeline.md).
        call = ToolCall(tool_id, args, ctx, ctx.part_id)
        await ctx.assert_dispatch_allowed()
        await admit_tool_call(call)
        ctx._body_started = time.monotonic()
        recording.retain_full_output(ctx, None)
        result = await run_tool_call(call, lambda: execute(validated, ctx))
        duration = time.monotonic() - ctx._body_started
        # The execution result is recorded before the length limits apply.
        if trace is not None:
            await stream.finish(recording.retained_output(ctx, result.output), title=result.title,
                                metadata=result.metadata, duration_ms=round(duration * 1000, 3))
        return await bounded_result(result, ctx, narrowable=narrowable_output,
                                    runs_in_sandbox=needs_sandbox(sandbox_required, args), duration=duration)

    return ToolInfo(
        id=tool_id,
        description=description,
        parameters=parameters,
        execute=wrapped_execute,
        sandbox_required=sandbox_required,
        never_prune=never_prune,
        supersedes=supersedes,
        deferred_description=deferred_description,
        resident_prompt=resident_prompt,
        parallel_safe=parallel_safe,
        batch_serial_safe=batch_serial_safe,
        body_timeout=body_timeout,
        interrupted_receipt=interrupted_receipt,
        raw_schema=raw_schema,
        source=source,
        plane=plane,
        canonical_id=canonical_id,
        provider_name=provider_name,
        discovery_hint=discovery_hint,
        pack=pack,
        same_response_safe=same_response_safe,
        narrowable_output=narrowable_output,
        check_batch=check_batch,
        permission_subjects=permission_subjects,
        interaction=interaction,
        persisted_metadata=frozenset(persisted_metadata),
        needs_nested_runtime=needs_nested_runtime,
        desktop_input=desktop_input,
        exposure=exposure,
        listed=listed,
        companions=frozenset(companions),
    )


def tool_body_timeout(tool: ToolInfo | None, args: dict, ctx: ToolContext) -> float:
    """Resolve a trusted tool definition's deadline, never a model argument."""
    import math
    budget = getattr(tool, "body_timeout", None)
    value = budget(args, ctx) if budget else 600.0
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("tool body timeout must be finite and positive")
    return float(value)
