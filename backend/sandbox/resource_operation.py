"""Bind tool sandbox requests to their original resource control and effects.

Bound v2 Action Servers also fence HTTP requests against the pinned journal.
Legacy servers and direct CDP/native clients remain outside that coverage, so
resource_control deliberately never grants exclusive human control yet.
"""
import asyncio
import copy
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
import re
import secrets
from typing import Any, Awaitable, Callable

from agent import effect_ledger as effects
from assistant import resource_control as controls
from core.log import create_logger
from tool.framework.tool import ToolContext, ToolResult

log = create_logger("sandbox.resource_operation")


@dataclass
class BoundOperation:
    sandbox: Any
    claim: effects.EffectClaim
    fence: controls.ResourceFence
    journal_id: str | None = None
    request_failed: bool = False
    active_clients: int = 0
    closed: bool = False
    before_request: Callable[[], Awaitable[None]] | None = None
    submitted: bool = True
    observation: dict | None = None
    observation_recorded: bool | None = None
    #: Requests that passed every local check and so may have left this
    #: process. Zero proves that each attempted request was refused unsent.
    dispatched: int = 0
    admission_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


_current_operation: ContextVar[BoundOperation | None] = ContextVar("resource_operation", default=None)
_current_tool_scope: ContextVar["ToolResourceScope | None"] = ContextVar("tool_resource_scope", default=None)


def _physical_driver(ctx):
    desktop_id = getattr(ctx.sandbox, "desktop_id", None)
    return isinstance(desktop_id, str) and bool(desktop_id) and ctx.run_fence is not None


def _tool_scope():
    scope = _current_tool_scope.get()
    if scope is not None:
        from agent.driver import current_lease
        lease = current_lease()
        if lease is not None and (lease.session_id, lease.run_id, lease.generation) != scope.ctx.run_fence:
            # A child Driver has its own provider checkpoint and tool scopes.
            # Do not attribute its startup work to an inherited parent call.
            return None
    return scope


def _bound_operation():
    explicit = _explicit_operation()
    scope = _tool_scope()
    return explicit or (scope.bound if scope is not None else None)


def _explicit_operation():
    operation = _current_operation.get()
    if operation is not None:
        from agent.driver import current_lease
        lease = current_lease()
        if lease is not None and (lease.session_id, lease.run_id, lease.generation) != (
                operation.claim.session_id, operation.claim.run_id, operation.claim.run_generation):
            return None
    return operation


def current_desktop_client(record, *, host, port, api_key):
    """Reuse this tool's exact client for platform/CDP desktop operations.

    A new client cannot inherit the call's frozen resource admission. Resolve
    only the current call's existing client, requiring the same SQL desktop,
    tenant, route and key; its normal request hooks still validate the epoch.
    Outside a tool operation the auth center keeps its standalone client.
    """
    operation, scope = _explicit_operation(), _tool_scope()
    if operation is not None:
        if operation.closed:
            raise controls.unavailable()
        client, user_id = operation.sandbox, operation.claim.tenant_id
    elif scope is not None:
        if scope.closed:
            raise controls.unavailable()
        client, user_id = scope.ctx.sandbox, scope.ctx.user_id
    else:
        return None
    from sandbox.client import user_scope_for
    if (client.desktop_id != record.get("desktop_id")
            or client.workspace_id != record.get("workspace_id")
            or client.user_scope != user_scope_for(user_id)
            or client.base_url != f"http://{host}:{port}"
            or client.api_key != api_key):
        raise controls.unavailable()
    return client


async def authorize_request(sandbox, request) -> None:
    from sandbox.client import stops_command
    # Stopping a command needs the admission that started it, never a new one.
    cleanup = stops_command(request)
    operation = _explicit_operation()
    if operation is None:
        scope = _tool_scope()
        if scope is not None:
            operation = scope.bound if cleanup else await scope.admit(sandbox)
    if operation is None:
        return
    if operation.sandbox is not sandbox:
        raise controls.unavailable()
    # Release can only relinquish the exact temporary token; it cannot send
    # input. A close during a compound action must not prevent that cleanup.
    if request.method == "POST" and request.url.path == "/desktop/lease/release":
        return
    # A kill is sent after its stream was lost or its run revoked: the effect
    # is no longer dispatchable, but the Action Server still checks its epoch.
    if not cleanup:
        if operation.closed:
            raise controls.unavailable()
        if operation.request_failed:
            raise effects.EffectNotDispatchableError("A previous sandbox request has an unknown outcome")
        if operation.before_request is not None:
            await operation.before_request()
        if not operation.submitted:
            async with operation.admission_lock:
                if operation.closed or operation.request_failed:
                    raise controls.unavailable()
                if not operation.submitted:
                    await effects.mark_effect_submitting(operation.claim)
                    operation.submitted = True
        await effects.assert_effect_dispatchable(operation.claim)
        if operation.closed or operation.request_failed:
            raise controls.unavailable()
    # Past every local check: count the request before it may leave.
    operation.dispatched += 1
    request.headers.update({
        "X-OpenBox-Resource": operation.fence.resource_id,
        "X-OpenBox-Resource-Epoch": str(operation.fence.epoch),
        "X-OpenBox-Resource-Owner": operation.fence.owner_kind,
        "X-OpenBox-Resource-Owner-Id": operation.fence.owner_id,
        "X-OpenBox-Resource-Operation": operation.claim.effect_id,
    })
    # Re-sending this HTTP request must carry the same child operation ID.
    # Separate requests in one compound tool share the durable parent effect,
    # but cannot accidentally deduplicate two legitimate sequential inputs.
    request.headers.setdefault("X-OpenBox-Resource-Step", "rop_" + secrets.token_hex(24))
    if operation.journal_id is not None:
        request.headers["X-OpenBox-Resource-Journal"] = operation.journal_id


async def observe_response(sandbox, response) -> None:
    operation = _bound_operation()
    if operation is None:
        return
    if response.request.method == "POST" and response.request.url.path == "/desktop/lease/release":
        return
    remote_id = response.headers.get("X-OpenBox-Remote-Operation")
    journal_id = response.headers.get("X-OpenBox-Resource-Journal")
    if remote_id is None and journal_id is None:
        if operation.journal_id is not None:
            raise effects.EffectLedgerError("Pinned resource admission receipt is missing")
        return  # Legacy servers remain explicitly uncertified for takeover.
    if (operation.sandbox is not sandbox or not remote_id
            or remote_id != response.request.headers.get("X-OpenBox-Resource-Step")
            or not journal_id or not re.fullmatch(r"[0-9a-f]{32}", journal_id)):
        raise effects.EffectLedgerError("Invalid remote resource admission receipt")
    if operation.journal_id is not None and journal_id != operation.journal_id:
        raise effects.EffectLedgerError("Remote resource journal changed")
    from sandbox.client import stops_command
    if stops_command(response.request):
        return  # Cleanup of an effect that may already be settled; it is no progress of it.
    await effects.record_effect_dispatch_progress(operation.claim, phase="resource.admitted",
        evidence={"remote_operation_id": remote_id, "remote_journal_id": journal_id,
                  "remote_exclusivity_verified": False})


async def request_failed(sandbox) -> None:
    """Latch uncertainty before a tool can swallow the error and send again."""
    operation = _bound_operation()
    if operation is None:
        scope = _tool_scope()
        if scope is not None:
            scope.request_failed = True
        return
    # Submitting was committed before sending. Keep its claim alive until the
    # enclosing tool settles unknown; even a process crash cannot make it
    # eligible to resend. The local latch also blocks caught-error fallbacks.
    operation.request_failed = True


def client_started():
    scope = _explicit_operation() or _tool_scope()
    if scope is not None:
        scope.active_clients += 1
    return scope


def client_finished(scope):
    if scope is not None:
        scope.active_clients -= 1


async def prepare_desktop_tool(ctx: ToolContext, args, *, part_id=None):
    """Persist the original model request's resource fence before approval/queueing."""
    # Docker and non-Driver legacy tools have no physical adapter yet. They
    # remain outside the takeover coverage inventory, never silently certified.
    if not _physical_driver(ctx):
        return None
    from tool.builtin.computer import ComputerArgs
    args = ComputerArgs.model_validate(args) if isinstance(args, dict) else args
    if args.action == "wait":
        return None
    part_id = part_id or ctx.part_id
    payload = args.model_dump(mode="json")
    resource, journal_id, request = await _original_call_resource(ctx, "computer", part_id,
        payload, normalize=lambda value: ComputerArgs.model_validate(value).model_dump(mode="json"))
    observation = None
    if args.action not in {"screenshot", "open_browser", "cursor_position"}:
        from assistant.resource_observations import for_call
        observation = await for_call(ctx, request, resource, journal_id)
    run = effects.EffectRunFence.from_tool_context(ctx)
    prepared = await effects.prepare_effect(run, adapter="computer", provider="wuying",
        operation="desktop_tool", logical_key=part_id, request_payload=payload,
        resource_fence=resource, project_id=ctx.project_id or None,
        safe_context={"tool_part_id": part_id, "action": args.action,
            **({"resource_observation": observation} if observation is not None else {}),
            **_request_context(request, journal_id)})
    return prepared, resource, journal_id


def _request_context(request, journal_id):
    return {"resource_request_sequence": request.sequence,
            "resource_request_id": request.payload["request_id"], "resource_journal_id": journal_id}


async def _original_call_resource(ctx, tool_id, part_id, args, *, normalize=lambda value: value):
    desktop_id = ctx.sandbox.desktop_id
    if (not part_id or not ctx.message_id or not ctx.workspace_id
            or getattr(ctx.sandbox, "workspace_id", None) != ctx.workspace_id):
        raise controls.unavailable()
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.agent_event import AgentEvent
    from db.models.part import Part
    async with get_db_session() as db:
        part = await db.get(Part, part_id)
        if (part is None or part.user_id != ctx.user_id or part.session_id != ctx.session_id
                or part.message_id != ctx.message_id or part.canonical_tool_id != tool_id):
            raise controls.unavailable()
        # Recovery may use a new Driver. The first canonical call, not its
        # newest update or the latest provider step, owns the original request.
        called = await db.scalar(select(AgentEvent).where(AgentEvent.session_id == ctx.session_id,
            AgentEvent.user_id == ctx.user_id, AgentEvent.part_id == part_id,
            AgentEvent.message_id == ctx.message_id, AgentEvent.kind == "tool.called")
            .order_by(AgentEvent.sequence).limit(1))
        request = await db.scalar(select(AgentEvent).where(AgentEvent.session_id == ctx.session_id,
            AgentEvent.user_id == ctx.user_id, AgentEvent.message_id == ctx.message_id,
            AgentEvent.kind == "model.requested", AgentEvent.run_id == called.run_id,
            AgentEvent.generation == called.generation, AgentEvent.sequence < called.sequence)
            .order_by(AgentEvent.sequence.desc()).limit(1)) if called else None
        context = request.payload.get("resource_context") if request else None
        if (not isinstance(context, dict) or type(context.get("version")) is not int
                or context["version"] not in {1, 2}
                or set(context) != ({"version", "desktop_id", "fence", "journal_id"}
                    | ({"observation"} if context["version"] == 2 else set()))
                or context.get("desktop_id") != desktop_id or not isinstance(context.get("fence"), dict)):
            raise controls.unavailable()
        try:
            resource = controls.ResourceFence(**context["fence"])
        except (TypeError, ValueError) as exc:
            raise controls.unavailable() from exc
        journal_id = context.get("journal_id")
        if journal_id is not None and (not isinstance(journal_id, str) or not re.fullmatch(r"[0-9a-f]{32}", journal_id)):
            raise controls.unavailable()
        row = await controls.validate_locked(db, resource, user_id=ctx.user_id, session_id=ctx.session_id)
        if row.remote_journal_id != journal_id:
            raise controls.unavailable()
        if effects.request_hash(normalize(part.data.get("input"))) != effects.request_hash(args):
            raise effects.EffectConflictError("Sandbox call input differs from its persisted tool arguments")
    return resource, journal_id, request


class ToolResourceScope:
    """Call-local scope; actual HTTP use, not tool metadata, admits its effect."""

    def __init__(self, ctx, tool_id, args, *, phase="tool_execute", preparation=None):
        self.ctx = copy.copy(ctx)
        self.tool_id, self.args = tool_id, copy.deepcopy(args)
        self.phase, self.preparation = phase, copy.deepcopy(preparation)
        self.bound = None
        self.closed = False
        self.active_clients = 0
        self.request_failed = False
        self.admitted = asyncio.Event()
        self.lock = asyncio.Lock()

    async def admit(self, sandbox):
        async with self.lock:
            if self.closed or sandbox is not self.ctx.sandbox:
                raise controls.unavailable()
            if self.bound is None:
                ctx = self.ctx
                resource, journal, request = await _original_call_resource(
                    ctx, self.tool_id, ctx.part_id, self.args)
                if self.closed:
                    raise controls.unavailable()
                run = effects.EffectRunFence.from_tool_context(ctx)
                payload = {"tool": self.tool_id, "arguments": self.args}
                if self.preparation is not None:
                    payload["preparation"] = self.preparation
                prepared = await effects.prepare_effect(run,
                    adapter="sandbox_tool" if self.phase == "tool_execute" else "sandbox_preparation",
                    provider="wuying", operation=self.phase, logical_key=ctx.part_id,
                    request_payload=payload,
                    resource_fence=resource, project_id=ctx.project_id or None,
                    safe_context={"tool_part_id": ctx.part_id, "tool_id": self.tool_id,
                        **_request_context(request, journal)})
                if prepared.snapshot.state != "prepared":
                    raise effects.EffectNotDispatchableError("This sandbox call already crossed its send boundary")
                if self.closed:
                    raise controls.unavailable()
                claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, run)
                if claim is None:
                    raise effects.EffectNotDispatchableError("This sandbox call is already being processed")
                if self.closed:
                    raise controls.unavailable()
                await effects.mark_effect_submitting(claim)
                self.bound = BoundOperation(sandbox, claim, resource, journal)
                if self.closed:
                    self.bound.closed = True
                    with suppress(Exception):
                        await effects.record_effect_outcome_unknown(claim,
                            error={"code": "scope_closed_during_admission"})
                    raise controls.unavailable()
                self.admitted.set()
            return self.bound


async def run_tool_resource_scope(ctx, tool_id, args, operation):
    """Fence every sandbox request from a tool, including dynamic MCP/composites.

    Tools with no physical HTTP use need no resource claim. Detached work keeps
    the closed scope and cannot send after the owning call has finished.
    """
    if not _physical_driver(ctx):
        return await operation()
    parent = _tool_scope()
    if (parent is not None and parent.ctx.run_fence == ctx.run_fence
            and parent.ctx.part_id == ctx.part_id and parent.tool_id == tool_id
            and parent.phase == "tool_execute"):
        if effects.request_hash(parent.args) != effects.request_hash(args):
            raise effects.EffectConflictError("Nested tool arguments changed inside their resource scope")
        return await operation()
    return await _run_resource_scope(ToolResourceScope(ctx, tool_id, args), operation)


async def prepare_computer_input(ctx, args, *, part_id):
    """Translate a refused desktop observation or resource claim into the existing tool response."""
    from pydantic import ValidationError
    from agent.extensions import refused
    from assistant.resource_observations import failure_metadata

    try:
        await prepare_desktop_tool(ctx, args, part_id=part_id)
    except ValidationError:
        return None  # The tool's input validator reports this after authorization.
    except Exception as exc:
        if not isinstance(exc, effects.EffectLedgerError) and refused(exc) is None:
            raise
        observation_required = getattr(exc, "code", None) == "RESOURCE_OBSERVATION_REQUIRED"
        diagnosis = failure_metadata(exc)
        log.info(
            "Desktop input refused before dispatch session_id=%s part_id=%s code=%s reason=%s",
            ctx.session_id, part_id, getattr(exc, "code", type(exc).__name__), diagnosis.get("observation_reason"))
        return ToolResult(title="Desktop operation unavailable",
            output=(str(exc) if observation_required else
                "This call cannot use its original resource control. Read the current state before requesting a new operation."),
            metadata={"blocked": True, "error_code":
                "RESOURCE_OBSERVATION_REQUIRED" if observation_required else "RESOURCE_CONTROL_HELD", **diagnosis})
    return None


async def resolve_permission_paths(ctx, tool_id, args, targets, *, files=None):
    """The fixed pre-approval probe has its own durable send boundary.

    A completed probe never grants the later body dispatch: both use the
    original provider request's control snapshot and independent effects.
    Probe results are not reused after recovery because filesystem aliases
    may have changed; a new model call must obtain a fresh permission check.
    ``files`` may be the call's narrow file system: the checks compare the
    space it runs on (agent.execution_space.space_of), never the wrapper.
    """
    from agent.execution_space import space_of
    files = space_of(files)
    if (files is not None and files is not ctx.sandbox
            and getattr(files, "desktop_id", None) and ctx.run_fence is not None):
        raise ValueError("Permission probe must use the desktop bound to this run")
    from sandbox.client import SandboxClient
    outer = _tool_scope()
    implicit = outer is not None and outer.phase == "directory_instructions"
    async def resolve():
        client = ctx.sandbox if files is None else files
        if tool_id == "read" and not implicit and isinstance(client, SandboxClient) and len(targets) == 1:
            # Discover candidate names while this read's canonical target is
            # already being probed. A document with no rules costs no extra RPC.
            resolved = await client.resolve_paths(targets, instruction_root=ctx.workdir)
            if len(resolved) == 1:
                from session.instruction import remember_instruction_paths
                remember_instruction_paths(ctx, client, targets[0].path, resolved[0].canonical_path, resolved[0].instruction_paths)
        else:
            resolved = await client.resolve_paths(targets)
        if len(resolved) != len(targets):
            raise RuntimeError("sandbox returned incomplete canonical targets")
        return resolved

    if implicit and tool_id == "read" and outer.ctx.part_id == ctx.part_id and outer.ctx.sandbox is files:
        # The candidate authorization belongs to the original read's optional
        # scope. Starting a second top-level permission effect here would bind
        # the candidate path to the original read Part's different arguments.
        return await resolve()
    if not _physical_driver(ctx):
        return await resolve()
    from dataclasses import asdict
    scope = ToolResourceScope(ctx, tool_id, args, phase="permission_paths",
        preparation={"targets": [asdict(target) for target in targets]})
    return await _run_resource_scope(scope, resolve)


async def load_read_instructions(ctx, files, candidates, load):
    if not _physical_driver(ctx):
        return await load()
    from agent.execution_space import space_of
    parent = _tool_scope()
    if (parent is None or parent.tool_id != "read" or parent.ctx.part_id != ctx.part_id
            or space_of(files) is not ctx.sandbox):
        return {}
    scope = ToolResourceScope(ctx, "read", parent.args, phase="directory_instructions",
                              preparation={"paths": list(candidates)})
    return await _run_resource_scope(scope, load)


async def run_plan_review_scope(ctx, path, freeze):
    """Finish the plan snapshot read before the durable question suspends."""
    if not _physical_driver(ctx):
        return await freeze()
    scope = ToolResourceScope(ctx, "plan_exit", {}, phase="plan_review", preparation={"path": path})
    return await _run_resource_scope(scope, freeze)


async def _run_resource_scope(scope, operation):
    ctx = scope.ctx
    token = _current_tool_scope.set(scope)
    body = asyncio.create_task(operation())
    admitted = asyncio.create_task(scope.admitted.wait())
    try:
        await asyncio.wait({body, admitted}, return_when=asyncio.FIRST_COMPLETED)
        result = (await effects.run_with_effect_claim_heartbeat(scope.bound.claim, body)
                  if scope.bound is not None else await body)
        scope.closed = True
        if scope.bound is not None:
            scope.bound.closed = True
            metadata = result.metadata if isinstance(result, ToolResult) else {}
            # This built-in composite has already joined its durable children
            # and attached a fresh observation. An action error is a settled
            # failure, not a command still running on the desktop. Do not trust
            # the same claim from arbitrary dynamic tools or incomplete I/O.
            browser_setup_failed = (scope.tool_id in {"bash", "browser_action"}
                and metadata.get("failure_code") == "browser_not_ready")
            known_browser_result = (scope.tool_id == "browser_action"
                and (metadata.get("execution_complete") is True or browser_setup_failed))
            # A failed image observation describes the missing model attachment.
            # A lost desktop response or an in-flight request still wins below.
            settled_observation = (scope.tool_id == "view_image"
                and metadata.get("observation_complete") is False)
            failed = (scope.active_clients > 0 or scope.bound.request_failed
                or bool(metadata.get("outcome_unknown"))
                or (bool(metadata.get("error") or metadata.get("observation_error")) and not (known_browser_result or settled_observation)))
            if failed and scope.phase == "directory_instructions":
                raise OSError("Could not finish reading workspace instructions")
            # Admission crossed the durable send boundary, but every request
            # was then refused before leaving (none passed the final check and
            # none is in flight): provably nothing ran, so this is not unknown.
            unsent = failed and scope.bound.dispatched == 0 and scope.active_clients == 0
            if unsent:
                try:
                    await effects.settle_effect(scope.bound.claim, state="failed",
                        error={"code": "sandbox_request_not_sent"}, evidence={"provider_called": False})
                except Exception:
                    unsent = False  # Keep the conservative unknown below.
            if unsent:
                if not isinstance(result, ToolResult):
                    raise effects.EffectNotDispatchableError("Sandbox preparation was not sent")
                result = result.model_copy(update={
                    "output": result.output + "\nThe sandbox request was not sent.",
                    "metadata": {**result.metadata, "error": True, "resource_outcome": "not_dispatched",
                        "resource_effect_id": scope.bound.claim.effect_id}})
            elif failed:
                await effects.record_effect_outcome_unknown(scope.bound.claim,
                    error={"code": "sandbox_result_uncertain"})
                if not isinstance(result, ToolResult):
                    raise effects.EffectNotDispatchableError("Sandbox preparation has an unknown outcome")
                warning = ("Browser preparation may have partially completed. Check readiness before retrying."
                           if browser_setup_failed else
                           "This sandbox operation may have partially completed. Inspect current state before any retry.")
                result = result.model_copy(update={
                    "output": result.output if result.output.endswith(warning) else result.output + "\n" + warning,
                    "metadata": {**result.metadata, "error": True, "resource_outcome": "outcome_unknown",
                        "resource_effect_id": scope.bound.claim.effect_id}})
            else:
                await effects.settle_effect(scope.bound.claim,
                    state="failed" if metadata.get("error") else "succeeded",
                    receipt={"tool_part_id": ctx.part_id, "response_received": True,
                        "remote_exclusivity_verified": False})
        elif scope.request_failed:
            if not isinstance(result, ToolResult):
                raise effects.EffectNotDispatchableError("Sandbox preparation was not admitted")
            result = result.model_copy(update={
                "output": result.output + "\nThe sandbox request was not admitted.",
                "metadata": {**result.metadata, "error": True, "resource_outcome": "not_dispatched"}})
        return result
    except BaseException:
        body.cancel()
        with suppress(BaseException):
            await body
        if scope.bound is not None:
            with suppress(Exception):
                if scope.phase == "directory_instructions":
                    # The fixed candidate lookup and file reads have no side
                    # effects to reconcile. An unavailable rule cannot hold a Task.
                    await effects.settle_effect(scope.bound.claim, state="failed",
                        error={"code": "directory_instructions_unavailable"})
                else:
                    await effects.record_effect_outcome_unknown(scope.bound.claim,
                        error={"code": "sandbox_tool_interrupted"})
        raise
    finally:
        scope.closed = True
        if scope.bound is not None:
            scope.bound.closed = True
        admitted.cancel()
        with suppress(asyncio.CancelledError):
            await admitted
        _current_tool_scope.reset(token)


async def run_desktop_tool(ctx: ToolContext, args, operation: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
    binding = await prepare_desktop_tool(ctx, args)
    if binding is None:
        return await operation()
    prepared, resource, journal_id = binding
    run = effects.EffectRunFence.from_tool_context(ctx)
    if prepared.snapshot.state != "prepared":
        raise effects.EffectNotDispatchableError(
            "This desktop operation already crossed the send boundary. Do not repeat it; inspect its outcome first.")
    claim = await effects.claim_effect_for_dispatch(prepared.snapshot.effect_id, run)
    if claim is None:
        raise effects.EffectNotDispatchableError("This desktop operation is already being processed")
    await effects.mark_effect_submitting(claim)
    bound = BoundOperation(ctx.sandbox, claim, resource, journal_id,
        observation=prepared.snapshot.safe_context.get("resource_observation"))
    token = _current_operation.set(bound)
    try:
        result = await effects.run_with_effect_claim_heartbeat(claim, operation())
        bound.closed = True
        if (bound.active_clients > 0 or bound.request_failed or result.metadata.get("error")
                or result.metadata.get("observation_error")):
            await effects.record_effect_outcome_unknown(claim, error={"code": "desktop_result_uncertain"})
            result = result.model_copy(update={
                "output": result.output + "\nThis desktop operation may have partially completed. Inspect current state before any retry.",
                "metadata": {**result.metadata, "resource_outcome": "outcome_unknown",
                             "resource_effect_id": claim.effect_id, "error": True},
            })
        else:
            # A successful tool response settles this tracked invocation. It
            # does not certify that all other physical channels have drained.
            await effects.settle_effect(claim, state="succeeded",
                receipt={"tool_part_id": ctx.part_id, "response_received": True,
                         "remote_exclusivity_verified": False})
            if bound.observation_recorded is False:
                result = result.model_copy(update={"output": result.output +
                    "\nThis frame cannot be used for further input while another resource operation is unresolved. "
                    "Resolve that operation and take a new screenshot first."})
        return result
    except BaseException:
        # Cancellation, transport loss and a dead Driver cannot prove that a
        # remote command stopped. If even this write fails, submitting remains
        # durable and also blocks drainage; recovery must never resend it.
        with suppress(Exception):
            await effects.record_effect_outcome_unknown(claim, error={"code": "desktop_response_lost"})
        raise
    finally:
        bound.closed = True
        _current_operation.reset(token)
