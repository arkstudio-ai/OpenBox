"""Tool execution hooks: permission checks, doom loop detection, SSE events.

The permission decision is ``agent/tool_permission.py``.
"""
import asyncio
import copy
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
from urllib.parse import urlsplit

from pydantic import BaseModel

from agent.execution_space import BoundExecutionSpace, using_execution_space
from agent.tools.permission import ToolPermissionPolicy, declared_tool
from agent.tools.result_metadata import ToolDispatchOutcome
from bus import bus
from bus.events import TOOL_RUNNING, TOOL_COMPLETED, TOOL_ERROR
from tool.framework.tool import (
    DelegatedToolArguments, ToolContext, ToolInfo, ToolResult, bounded_result, needs_sandbox, validate_tool_arguments,
)
from core.log import create_logger

log = create_logger("agent.hooks")

_execution_context: ContextVar[ToolContext | None] = ContextVar("tool_execution_context", default=None)


def current_tool_context() -> ToolContext | None:
    """The isolated executor identity, also available when recording is disabled."""
    return _execution_context.get()


@contextmanager
def _bind_tool_context(context: ToolContext):
    token = _execution_context.set(context)
    try:
        yield context
    finally:
        _execution_context.reset(token)


def _httpx_targets_sandbox(exc: Exception, ctx: ToolContext) -> bool:
    """Classify transport failures by the actual request origin.

    A provider/OSS outage must not be diagnosed as a dead cloud desktop merely
    because the same tool also has a sandbox context.
    """
    request = getattr(exc, "request", None)
    request_url = str(getattr(request, "url", "") or "")
    sandbox_url = str(getattr(getattr(ctx, "sandbox", None), "base_url", "") or "")
    if not request_url or not sandbox_url:
        return False
    def normalized_origin(raw: str) -> tuple[str, str, int | None] | None:
        try:
            parsed = urlsplit(raw)
            scheme = parsed.scheme.casefold()
            hostname = (parsed.hostname or "").casefold()
            if not scheme or not hostname:
                return None
            port = parsed.port
        except ValueError:
            # A malformed request URL must never be allowed to impersonate the
            # platform-owned sandbox origin.
            return None
        if port is None:
            port = {"http": 80, "https": 443}.get(scheme)
        return scheme, hostname, port

    request_origin = normalized_origin(request_url)
    sandbox_origin = normalized_origin(sandbox_url)
    return request_origin is not None and request_origin == sandbox_origin


def _generation_payload(ctx: ToolContext, payload: dict) -> dict:
    generation = int(getattr(ctx, "run_generation", 0) or 0)
    if generation > 0:
        payload["generation"] = generation
    return payload


@dataclass
class PreparedToolExecution:
    """Permission-approved execution state owned by one scheduler slot."""

    tool_id: str
    execute_fn: Any
    args: dict
    shared_ctx: ToolContext
    run_ctx: ToolContext
    part_id: str
    start_time: float
    isolated: bool
    #: The tool's definition: its argument model, output kind and sandbox use.
    definition: ToolInfo | None = None
    previous_output_callback: Any = None
    previous_authorize_callback: Any = None
    previous_nested_runtime: Any = None
    blocked_result: ToolResult | None = None
    validated_arguments: BaseModel | None = None
    before_dispatch: Callable[[], Awaitable[None]] | None = None
    running_event_open: bool = False
    cleaned: bool = False
    execution_space: BoundExecutionSpace | None = None


class ToolHooks(ToolPermissionPolicy):
    """Wraps tool execution with permission checks, doom loop detection, and SSE events.

    The permission decision itself is ``ToolPermissionPolicy`` (agent/tool_permission.py);
    this class adds the product admission check and the tool- and sandbox-specific
    permission subjects it needs, then stages each approved call's execution.
    """

    async def wrap_execute(
        self, tool_id: str, execute_fn: Any, args: dict, ctx: ToolContext,
        part_id: str = "", *, tool_info=None, provider_call_id: str | None = None,
        arguments_raw: str | None = None, requested_recorded: bool = False,
    ) -> ToolResult:
        from agent import recording
        recording.note_tool_request(ctx, tool_info, provider_call_id, arguments_raw)
        if requested_recorded:
            ctx._requested_part_id = part_id
        return await self._wrap_execute_impl(tool_id, execute_fn, args, ctx, part_id, tool=tool_info)

    async def dispatch_execute(self, prepared: PreparedToolExecution) -> ToolDispatchOutcome:
        if prepared.blocked_result is not None:
            return ToolDispatchOutcome(prepared.blocked_result)
        tool_id, execute_fn, args = prepared.tool_id, prepared.execute_fn, prepared.args
        ctx, part_id = prepared.run_ctx, prepared.part_id
        tool_info = None
        provider_call_id = None
        arguments_raw = None
        requested_recorded = getattr(ctx, "_requested_part_id", None) == part_id
        from agent import recording
        from agent.recording import bind, context_for_tool, public_value, record, requested_tool_schema
        from question.runtime import current_run
        from agent.run_fence import is_revoked
        from core.identifier import ascending
        context = await context_for_tool(ctx)
        if context is not None:
            context = context.derive(
                call_id=part_id or ascending("call"), part_id=part_id or None,
                message_id=ctx.message_id or context.message_id,
            )
            recording.attach(ctx, context)
        ctx._body_started = None
        # The call's tool.output recorder; a revoked run records no further output.
        ticket = current_run.get()
        stream = recording.begin_tool_body(
            ctx, context, tool=tool_id, owner=execute_fn,
            stopped=(lambda: is_revoked(ticket.run_id)) if ticket is not None else None)
        started = time.monotonic()
        with bind(context), _bind_tool_context(ctx), using_execution_space(ctx, prepared.execution_space):
            if not requested_recorded:
                schema, schema_source = requested_tool_schema(ctx, tool_id, tool_info)
                await record("tool.requested", {
                    "tool": tool_id, "provider_call_id": provider_call_id,
                    "arguments_raw": arguments_raw, "requested_arguments": public_value(args),
                    "schema": schema, "schema_source": schema_source,
                }, context=context)
            try:
                outcome = await self._dispatch_execute_body(prepared, stream)
                result = outcome.result
            except BaseException as exc:
                self._cleanup_prepared(prepared)
                from question.question import QuestionSuspended
                from agent.run_fence import RunRevoked
                from agent.extensions import stops_tool_call
                # A refusal that stops the call (Task hold, turn budget) stops
                # the tool like an aborted one, as a revoked run does.
                stopped = stops_tool_call(exc)
                status = "waiting" if isinstance(exc, QuestionSuspended) else (
                    "cancelled" if isinstance(exc, (asyncio.CancelledError, RunRevoked)) or stopped else "failed")
                await stream.close()
                await record("tool.finished", {
                    "tool": tool_id, "status": status,
                    "error": {"type": type(exc).__name__, "message": str(exc)},
                    "total_duration_ms": (time.monotonic() - started) * 1000,
                    "duration_ms": (time.monotonic() - ctx._body_started) * 1000 if ctx._body_started is not None else None,
                    "result_availability": "pending" if status == "waiting" else (
                        "not_started" if stopped
                        and ctx._body_started is None else "unknown"),
                    "timing_source": "producer_monotonic",
                }, context=context)
                raise
            await stream.close()
            execution_duration = result.metadata.get("duration")
            if execution_duration is None and ctx._body_started is not None:
                execution_duration = time.monotonic() - ctx._body_started
            status = "denied" if result.metadata.get("blocked") or result.metadata.get("rejected") else (
                "failed" if result.metadata.get("error") else "completed")
            await record("tool.finished", {
                "tool": tool_id, "status": status, "title": result.title,
                "model_output": result.output, "metadata": public_value(result.metadata),
                "duration_ms": execution_duration * 1000 if execution_duration is not None else None,
                "total_duration_ms": (time.monotonic() - started) * 1000,
                "timing_source": "producer_monotonic",
            }, context=context)
            return outcome

    async def _wrap_execute_impl(
        self,
        tool_id: str,
        execute_fn: Any,
        args: dict,
        ctx: ToolContext,
        part_id: str = "",
        *,
        tool: ToolInfo | None = None,
    ) -> ToolResult:
        """Compatibility entry point for ordinary serial/nested callers."""
        prepared = await self.prepare_execute(
            tool_id,
            execute_fn,
            args,
            ctx,
            part_id=part_id,
            isolate_context=False,
            tool=tool,
        )
        if prepared.blocked_result is not None:
            return prepared.blocked_result
        outcome = await self.dispatch_execute(prepared)
        return await self.finalize_execute(prepared, outcome)

    async def prepare_execute(
        self, tool_id: str, execute_fn: Any, args: dict, ctx: ToolContext,
        *, part_id: str = "", isolate_context: bool = False, tool: ToolInfo | None = None,
        parent_call_id: str | None = None,
    ) -> PreparedToolExecution:
        """Ordered preparation of one call: guards, validation, then permission.

        ``tool`` is the definition ``execute_fn`` belongs to. With it the
        arguments are validated before anything is asked or started, and the
        body receives that validated form; without it (a bare executor) they
        are passed on as sent.

        ``parent_call_id`` names the running call this one is nested in (a
        batch child). The child is traced under its own identity with that
        parent; the parent's ``ctx`` keeps its own trace and provider request.
        """
        from agent import recording
        from agent.recording import bind, context_for_tool, public_value, record, requested_tool_schema

        context = await context_for_tool(ctx)
        if context is not None:
            context = context.derive(call_id=part_id or None, part_id=part_id or None,
                                     message_id=ctx.message_id or context.message_id,
                                     **({"parent_call_id": parent_call_id} if parent_call_id else {}))
        caller_context = recording.context_of(ctx) if parent_call_id else None
        recording.attach(ctx, context)
        try:
            with bind(context), _bind_tool_context(ctx):
                if getattr(ctx, "_requested_part_id", None) != part_id:
                    # A nested call has no provider request of its own; the one
                    # noted on ``ctx`` belongs to the parent.
                    tool_info, provider_call_id, arguments_raw = (
                        (tool, None, None) if parent_call_id else recording.pending_tool_request(ctx))
                    schema, schema_source = requested_tool_schema(ctx, tool_id, tool_info)
                    await record("tool.requested", {"tool": tool_id, "provider_call_id": provider_call_id,
                        "arguments_raw": arguments_raw, "requested_arguments": public_value(args),
                        "schema": schema, "schema_source": schema_source}, context=context)
                    ctx._requested_part_id = part_id
                prepared = await self._prepare_execute_impl(tool_id, execute_fn, args, ctx,
                    part_id=part_id, isolate_context=isolate_context, tool=tool)
                if prepared.blocked_result is not None:
                    result = prepared.blocked_result
                    status = "failed" if result.metadata.get("error_code") == "invalid_arguments" else "denied"
                    await record("tool.finished", {"tool": tool_id, "status": status,
                        "title": result.title, "model_output": result.output,
                        "metadata": public_value(result.metadata), "duration_ms": None}, context=context)
                return prepared
        finally:
            if parent_call_id:
                # The isolated copy made above carries the child's context.
                recording.attach(ctx, caller_context)

    async def _prepare_execute_impl(
        self,
        tool_id: str,
        execute_fn: Any,
        args: dict,
        ctx: ToolContext,
        *,
        part_id: str = "",
        isolate_context: bool = False,
        tool: ToolInfo | None = None,
    ) -> PreparedToolExecution:
        """Run permission/policy in order and prepare a body-only dispatch.

        Parallel bodies receive a shallow call-local ToolContext plus detached
        mutable budget state. Their externally visible context is merged only
        by :meth:`finalize_execute`, which the scheduler invokes in model order.
        """
        from agent.extensions import ToolCall
        await ctx.assert_dispatch_allowed(ToolCall(tool_id, args, ctx, part_id))
        await ctx.assert_run_current()
        start_time = time.time()
        from question.skip_gate import refusal

        validated = None
        declared = tool if tool is not None else declared_tool(tool_id, ctx)
        blocked = await refusal(tool_id, args, self.session_id, self.user_id)
        if blocked is None and getattr(declared, "desktop_input", False) and ctx.sandbox is not None:
            from agent.execution_space import DesktopInputPreparation
            if isinstance(ctx.sandbox, DesktopInputPreparation):
                blocked = await ctx.sandbox.prepare_computer(ctx, args, part_id=part_id)
            elif isinstance(getattr(ctx.sandbox, "desktop_id", None), str) and ctx.sandbox.desktop_id and ctx.run_fence:
                raise RuntimeError("Physical desktop lacks pre-approval input preparation")
        if blocked is None:
            # Authorization runs before the body context is installed. Keep
            # probes and permission receipts on this call, never the previous
            # sibling's Part left on a shared context.
            authorization_ctx = copy.copy(ctx)
            authorization_ctx.part_id = part_id
            with _bind_tool_context(authorization_ctx), using_execution_space(authorization_ctx) as space:
                async def authorize(identity, arguments, aliases=()):
                    callback = self.authorize_tool
                    if callback is None:
                        return ToolResult(title="Permission unavailable", metadata={"blocked": True},
                                          output="The underlying tool permission could not be checked.")
                    if getattr(callback, "__func__", None) is ToolHooks.authorize_tool:
                        return await callback(identity, arguments, ctx=authorization_ctx, aliases=aliases,
                                              tool=declared if identity == tool_id else None)
                    return await callback(identity, arguments)

                # Validation precedes permission: an invalid call never asks
                # anyone, and a delegated operation is authorized once, on the
                # validated arguments its body sends.
                if tool is not None:
                    validated = validate_tool_arguments(tool_id, tool.parameters, args)
                    if isinstance(validated, ToolResult):
                        blocked, validated = validated, None
                target = validated.permission_target() if isinstance(validated, DelegatedToolArguments) else None
                if blocked is None and (target is None or target[0] != tool_id):
                    blocked = await authorize(tool_id, args)
                if blocked is None and target is not None:
                    blocked = await authorize(*target, validated.permission_aliases())
        await ctx.assert_run_current()
        if blocked is not None:
            return PreparedToolExecution(
                tool_id=tool_id,
                execute_fn=execute_fn,
                args=args,
                shared_ctx=ctx,
                run_ctx=ctx,
                part_id=part_id,
                start_time=start_time,
                isolated=False,
                blocked_result=blocked,
            )

        run_ctx = copy.copy(ctx) if isolate_context else ctx
        # An isolated call counts its discovery on a fork, merged at its result cursor.
        if isolate_context and getattr(ctx, "exposure", None) is not None:
            run_ctx.exposure = ctx.exposure.fork()

        previous_output_callback = getattr(run_ctx, "_on_output", None)
        previous_authorize_callback = getattr(run_ctx, "_authorize_tool", None)
        previous_nested_runtime = getattr(run_ctx, "_nested_tool_runtime", None)
        if (
            getattr(previous_authorize_callback, "__self__", None) is self
            and getattr(previous_authorize_callback, "__func__", None)
            is ToolHooks.authorize_tool
        ):
            async def _authorize_nested(nested_tool_id: str, nested_args: dict, *, check_only: bool = False):
                return await self.authorize_tool(
                    nested_tool_id, nested_args, ctx=current_tool_context() or run_ctx, check_only=check_only,
                    nested=True,
                )

            run_ctx._authorize_tool = _authorize_nested

        # Set part_id on the call-local context so tools can reference their
        # own card even while a sibling body is running.
        run_ctx.part_id = part_id
        if getattr(declared, "needs_nested_runtime", False) and run_ctx.session_id and run_ctx.message_id:
            from agent.tools.nested_runtime import NestedToolRuntime

            run_ctx._nested_tool_runtime = NestedToolRuntime(self, run_ctx)

        # Set up incremental output callback for real-time streaming
        from bus.events import PART_UPDATED
        _last_output = {"text": ""}

        async def _on_output(output: str) -> None:
            """Push incremental tool output to frontend via part.updated."""
            await run_ctx.assert_run_current()
            if output == _last_output["text"]:
                return
            _last_output["text"] = output
            from agent.recording import running_tool_body
            stream = running_tool_body(run_ctx)
            if stream is not None:
                await stream.update(output)
            bus.publish(PART_UPDATED, _generation_payload(run_ctx, {
                "userId": self.user_id,
                "sessionId": self.session_id,
                "messageId": run_ctx.message_id,
                "part": {
                    "type": "tool",
                    "id": part_id,
                    "tool": tool_id,
                    "status": "running",
                    "output": output[-2000:] if len(output) > 2000 else output,
                    "input": args,
                },
            }))

        run_ctx._on_output = _on_output

        return PreparedToolExecution(
            tool_id=tool_id,
            execute_fn=execute_fn,
            args=args,
            shared_ctx=ctx,
            run_ctx=run_ctx,
            part_id=part_id,
            start_time=start_time,
            isolated=isolate_context,
            definition=tool,
            previous_output_callback=previous_output_callback,
            previous_authorize_callback=previous_authorize_callback,
            previous_nested_runtime=previous_nested_runtime,
            execution_space=space,
            validated_arguments=validated,
        )

    async def _dispatch_execute_body(
        self,
        prepared: PreparedToolExecution,
        stream: Any,
    ) -> ToolDispatchOutcome:
        """Run only the around/body phase; no terminal state is published.

        Every call's body runs here the same way: its admissions, then
        ``tool.started``, the body inside the wrappers, the recorded output
        (``stream``), and last the length limits.
        """
        if prepared.blocked_result is not None:
            return ToolDispatchOutcome(prepared.blocked_result)

        from agent.run_fence import RunRevoked
        tool_id = prepared.tool_id
        execute_fn, args = prepared.execute_fn, prepared.args
        part_id = prepared.part_id
        ctx = prepared.run_ctx
        from agent.extensions import ToolCall, admit_tool_call, run_tool_call, staged_tool_call, stops_tool_call
        call = ToolCall(tool_id, args, ctx, part_id)
        # tool.before again (it ran when the call was prepared): a hold committed
        # while permission was asked still refuses the body.
        await ctx.assert_dispatch_allowed(call)
        # The dispatch boundary: one statement checks the lease and the run's
        # turn and marks the run's progress; what follows up to the body reads
        # and writes only the database.
        await ctx.assert_run_current(progress=True)
        from question.skip_gate import refusal
        blocked = await refusal(tool_id, args, self.session_id, self.user_id)
        if blocked is not None:
            return ToolDispatchOutcome(blocked)
        # This call's tool.admit and tool.around, once each; a define_tool body
        # it reaches runs only the body (agent.extensions.staged_tool_call).
        await admit_tool_call(call)

        if prepared.before_dispatch is not None:
            # Failure to persist the dispatch boundary belongs to recovery.
            await prepared.before_dispatch()

        # Execute. A capable sandbox adds end-to-end trace headers here.
        validated = prepared.validated_arguments
        try:
            prepared.running_event_open = True
            bus.publish(TOOL_RUNNING, _generation_payload(ctx, {
                "userId": self.user_id,
                "sessionId": self.session_id,
                "partId": part_id,
                "tool": tool_id,
                "input": args,
            }))

            from agent.recording import context_of, public_value, record
            await record("tool.started", {"tool": tool_id,
                "effective_arguments": public_value(validated if validated is not None else args),
                "timing_source": "producer_monotonic"}, context=context_of(ctx))
            ctx._body_started = time.monotonic()
            request_context = getattr(ctx.sandbox, "request_context", None)

            with staged_tool_call(ctx, part_id, validated):
                async def run_body():
                    return await run_tool_call(call, partial(execute_fn, args, ctx))

                if request_context is not None:
                    async with request_context(
                        session_id=self.session_id,
                        tool_call_id=part_id,
                        operation=tool_id,
                    ):
                        result = await run_body()
                else:
                    result = await run_body()
        except Exception as e:
            from agent.run_fence import LeaseLostError
            # A refusal that stops the call (agent.extensions.stops_tool_call) is
            # not this tool's error: it reaches the processor, which closes the card.
            if isinstance(e, (RunRevoked, LeaseLostError)) or stops_tool_call(e):
                raise
            from question.question import QuestionSuspended
            if isinstance(e, QuestionSuspended):
                raise
            # The execution space refused. One raised as an OSError (a missing
            # subscription is a PermissionError) must not read as the lost
            # connection below.
            from agent.extensions import execution_space_refusal
            unavailable = execution_space_refusal(e) if isinstance(e, OSError) else None
            if unavailable is not None:
                return ToolDispatchOutcome(ToolResult(title="Sandbox unavailable", output=unavailable.detail,
                    metadata={"error": True, **unavailable.evidence}), terminal_event="error",
                    terminal_error=unavailable.detail)
            # A question the person rejected is an answer, not the tool's error.
            from question.question import QuestionRejectedError
            if isinstance(e, QuestionRejectedError):
                return ToolDispatchOutcome(
                    ToolResult(
                        title="Rejected",
                        output=str(e),
                        metadata={"rejected": True},
                    )
                )

            # Handle container connection errors with a clear message
            import httpx as _httpx
            if isinstance(e, _httpx.TransportError) and not _httpx_targets_sandbox(e, ctx):
                log.warning(
                    "External service transport error during %s: %s",
                    tool_id,
                    type(e).__name__,
                )
                return ToolDispatchOutcome(
                    ToolResult(
                        title="External Service Error",
                        output=(
                            "The external provider or object store connection failed. "
                            "The operation was not automatically retried because its outcome may be unknown."
                        ),
                        metadata={
                            "error": True,
                            "failure_code": "external_transport_error",
                            "outcome_unknown": True,
                        },
                    ),
                    terminal_event="error",
                    terminal_error=f"External transport failed: {type(e).__name__}",
                )
            if isinstance(e, (_httpx.TransportError, ConnectionError, OSError)):
                log.warning(f"Container connection error during {tool_id}: {e}")
                return ToolDispatchOutcome(
                    ToolResult(
                        title="Container Error",
                        output=(
                            f"The sandbox connection failed: {e}. "
                            "The operation may have started; its outcome is unknown. "
                            "Check the connection and execution result before trying again."
                        ),
                        metadata={
                            "error": True,
                            "failure_code": "sandbox_transport_error",
                            "container_error": True,
                            "outcome_unknown": True,
                        },
                    ),
                    terminal_event="error",
                    terminal_error=f"Container unavailable: {e}",
                )

            return ToolDispatchOutcome(
                ToolResult(
                    title=f"Error in {tool_id}",
                    output=str(e),
                    metadata={"error": True, "failure_code": "tool_exception"},
                ),
                terminal_event="error",
                terminal_error=str(e),
            )
        finally:
            self._cleanup_prepared(prepared)

        duration = time.monotonic() - ctx._body_started
        from agent import recording
        # The execution result is recorded before the length limits apply.
        await stream.finish(recording.retained_output(ctx, result.output), title=result.title,
                            metadata=public_value(result.metadata), duration_ms=round(duration * 1000, 3))
        definition = prepared.definition
        result = await bounded_result(
            result, ctx, narrowable=bool(getattr(definition, "narrowable_output", False)),
            runs_in_sandbox=definition is not None and needs_sandbox(definition.sandbox_required, args),
            duration=duration)
        return ToolDispatchOutcome.for_result(result)

    async def abandon_execute(self, prepared: PreparedToolExecution) -> None:
        """Release a prepared call whose body was cancelled before dispatch."""
        self._cleanup_prepared(prepared)

    async def timeout_execute(
        self,
        prepared: PreparedToolExecution,
        timeout_seconds: float,
    ) -> ToolDispatchOutcome:
        """Close a scheduler-cancelled body as an ordered terminal error.

        ``dispatch_execute`` normally reaches its ``finally`` block before the
        scheduler invokes this method.  Cleanup remains explicit and
        idempotent here so a custom dispatch implementation cannot leave
        permission or output callbacks installed after a timeout.
        """
        self._cleanup_prepared(prepared)
        duration = f"{timeout_seconds:g}"
        message = (
            f"Tool execution exceeded {duration} seconds and was cancelled."
        )
        return ToolDispatchOutcome(
            ToolResult(
                title=f"{prepared.tool_id} timed out",
                output=message,
                metadata={
                    "error": True,
                    "failure_code": "tool_timeout",
                    "outcome_unknown": True,
                },
            ),
            terminal_event="error",
            terminal_error=message,
        )

    async def finalize_execute(
        self,
        prepared: PreparedToolExecution,
        outcome: ToolDispatchOutcome,
    ) -> ToolResult:
        """Commit context and terminal SSE for one model-order result slot."""
        await prepared.run_ctx.assert_run_current()
        self._merge_context(prepared)
        prepared.running_event_open = False
        result = outcome.result
        if outcome.terminal_event == "error":
            bus.publish(TOOL_ERROR, _generation_payload(prepared.run_ctx, {
                "userId": self.user_id,
                "sessionId": self.session_id,
                "partId": prepared.part_id,
                "error": outcome.terminal_error or result.output,
            }))
            return result

        if outcome.terminal_event != "completed":
            return result

        duration = time.time() - prepared.start_time
        bus.publish(TOOL_COMPLETED, _generation_payload(prepared.run_ctx, {
            "userId": self.user_id,
            "sessionId": self.session_id,
            "partId": prepared.part_id,
            # Clients refresh what the tool changed (a project made or deleted by the assistant).
            "tool": prepared.tool_id,
            "output": result.output[:2000] if result.output else "",
            "title": result.title,
        }))

        result.metadata.setdefault("duration", duration)
        return result

    @staticmethod
    def _cleanup_prepared(prepared: PreparedToolExecution) -> None:
        if prepared.cleaned or prepared.blocked_result is not None:
            return
        prepared.cleaned = True
        ctx = prepared.run_ctx
        ctx._on_output = prepared.previous_output_callback
        ctx._authorize_tool = prepared.previous_authorize_callback
        ctx._nested_tool_runtime = prepared.previous_nested_runtime

    @staticmethod
    def _merge_context(prepared: PreparedToolExecution) -> None:
        """Apply call-local mutations at the ordered result cursor."""
        shared = prepared.shared_ctx
        local = prepared.run_ctx
        shared.part_id = prepared.part_id
        if prepared.isolated and getattr(shared, "exposure", None) is not None:
            shared.exposure.merge(local.exposure)

    async def _admit_call(
        self,
        tool_id: str,
        args: dict,
        ctx: ToolContext | None,
        *, input_reference: bool = False,
    ) -> ToolResult | None:
        """Run kind-owned call restrictions before asking for permission."""
        from agent.extensions import extensions

        if ctx is not None and ctx.session_id and ctx.user_id:
            for policy in extensions().session_kinds.values():
                authorize = getattr(policy, "authorize_tool", None)
                if input_reference:
                    authorize = getattr(policy, "authorize_input_reference", authorize)
                if authorize is not None and (refusal := await authorize(ctx, tool_id, args)) is not None:
                    return refusal
        return None
