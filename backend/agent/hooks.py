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
from agent.tools.permission import ToolPermissionPolicy
from agent.tools.result_metadata import ToolDispatchOutcome
from bus import bus
from bus.events import TOOL_RUNNING, TOOL_COMPLETED, TOOL_ERROR
from tool.framework.tool import (
    DelegatedToolArguments, ToolContext, ToolResult, permission_arguments_key, validate_tool_arguments,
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
    previous_authorized_id: str = ""
    previous_authorized_args: str = ""
    previous_output_callback: Any = None
    previous_authorize_callback: Any = None
    previous_nested_runtime: Any = None
    baseline_search_calls: int = 0
    baseline_result_chars: int = 0
    baseline_revealed_ids: frozenset[str] = frozenset()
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
        return await self._wrap_execute_impl(tool_id, execute_fn, args, ctx, part_id, stream=None)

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
        from question.runtime import current_run, is_revoked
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
                outcome = await self._dispatch_execute_body(prepared)
                result = outcome.result
            except BaseException as exc:
                self._cleanup_prepared(prepared)
                from question.question import QuestionSuspended
                from question.runtime import RunRevoked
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
            if not getattr(execute_fn, "_validates_arguments", False) and not stream.finished:
                duration = (time.monotonic() - ctx._body_started
                            if ctx._body_started is not None else None)
                result.metadata["duration"] = duration
                retained = recording.retained_output(ctx, result.output)
                await stream.finish(retained, title=result.title, metadata=public_value(result.metadata),
                                    duration_ms=duration * 1000 if duration is not None else None)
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
        stream: Any,
    ) -> ToolResult:
        """Compatibility entry point for ordinary serial/nested callers."""
        prepared = await self.prepare_execute(
            tool_id,
            execute_fn,
            args,
            ctx,
            part_id=part_id,
            isolate_context=False,
        )
        if prepared.blocked_result is not None:
            return prepared.blocked_result
        outcome = await self.dispatch_execute(prepared)
        return await self.finalize_execute(prepared, outcome)

    async def prepare_execute(
        self, tool_id: str, execute_fn: Any, args: dict, ctx: ToolContext,
        *, part_id: str = "", isolate_context: bool = False, argument_schema: type[BaseModel] | None = None,
    ) -> PreparedToolExecution:
        from agent import recording
        from agent.recording import bind, context_for_tool, public_value, record, requested_tool_schema

        context = await context_for_tool(ctx)
        if context is not None:
            context = context.derive(call_id=part_id or None, part_id=part_id or None,
                                     message_id=ctx.message_id or context.message_id)
        recording.attach(ctx, context)
        with bind(context), _bind_tool_context(ctx):
            if getattr(ctx, "_requested_part_id", None) != part_id:
                tool_info, provider_call_id, arguments_raw = recording.pending_tool_request(ctx)
                schema, schema_source = requested_tool_schema(ctx, tool_id, tool_info)
                await record("tool.requested", {"tool": tool_id, "provider_call_id": provider_call_id,
                    "arguments_raw": arguments_raw, "requested_arguments": public_value(args),
                    "schema": schema, "schema_source": schema_source}, context=context)
                ctx._requested_part_id = part_id
            prepared = await self._prepare_execute_impl(tool_id, execute_fn, args, ctx,
                part_id=part_id, isolate_context=isolate_context, argument_schema=argument_schema)
            if prepared.blocked_result is not None:
                result = prepared.blocked_result
                status = "failed" if result.metadata.get("error_code") == "invalid_arguments" else "denied"
                await record("tool.finished", {"tool": tool_id, "status": status,
                    "title": result.title, "model_output": result.output,
                    "metadata": public_value(result.metadata), "duration_ms": None}, context=context)
            return prepared

    async def _prepare_execute_impl(
        self,
        tool_id: str,
        execute_fn: Any,
        args: dict,
        ctx: ToolContext,
        *,
        part_id: str = "",
        isolate_context: bool = False,
        argument_schema: type[BaseModel] | None = None,
    ) -> PreparedToolExecution:
        """Run permission/policy in order and prepare a body-only dispatch.

        Parallel bodies receive a shallow call-local ToolContext plus detached
        mutable budget state. Their externally visible context is merged only
        by :meth:`finalize_execute`, which the scheduler invokes in model order.
        """
        await ctx.assert_dispatch_allowed()
        await ctx.assert_run_current()
        start_time = time.time()
        authorized_id, authorized_key = tool_id, permission_arguments_key(args)
        from question.skip_gate import refusal

        validated = None
        blocked = await refusal(tool_id, args, self.session_id, self.user_id)
        if blocked is None and tool_id == "computer" and ctx.sandbox is not None:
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
                async def authorize(callback, identity, arguments):
                    if callback is None:
                        return ToolResult(title="Permission unavailable", metadata={"blocked": True},
                                          output="The underlying tool permission could not be checked.")
                    if getattr(callback, "__func__", None) is ToolHooks.authorize_tool:
                        return await callback(identity, arguments, ctx=authorization_ctx)
                    return await callback(identity, arguments)

                blocked = await authorize(self.authorize_tool, tool_id, args)
                if blocked is None and argument_schema is not None:
                    validated = validate_tool_arguments(tool_id, argument_schema, args)
                    if isinstance(validated, ToolResult):
                        blocked = validated
                    elif isinstance(validated, DelegatedToolArguments):
                        target, target_args = validated.permission_target()
                        target_key = permission_arguments_key(target_args)
                        if (target, target_key) != (authorized_id, authorized_key):
                            blocked = await authorize(ctx._authorize_tool, target, target_args)
                            authorized_id, authorized_key = target, target_key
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
        baseline_revealed = frozenset(getattr(ctx, "_capability_revealed_ids", set()))
        if isolate_context and hasattr(run_ctx, "_capability_revealed_ids"):
            run_ctx._capability_revealed_ids = set(baseline_revealed)

        previous_authorized_id = getattr(run_ctx, "_authorized_tool_id", "")
        previous_authorized_args = getattr(run_ctx, "_authorized_tool_args_key", "")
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
                    nested_tool_id, nested_args, ctx=current_tool_context() or run_ctx, check_only=check_only
                )

            run_ctx._authorize_tool = _authorize_nested
        run_ctx._authorized_tool_id = authorized_id
        run_ctx._authorized_tool_args_key = authorized_key

        # Set part_id on the call-local context so tools can reference their
        # own card even while a sibling body is running.
        run_ctx.part_id = part_id
        if tool_id in {"batch", "browser_action"} and run_ctx.session_id and run_ctx.message_id:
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
            previous_authorized_id=previous_authorized_id,
            previous_authorized_args=previous_authorized_args,
            previous_output_callback=previous_output_callback,
            previous_authorize_callback=previous_authorize_callback,
            previous_nested_runtime=previous_nested_runtime,
            execution_space=space,
            validated_arguments=validated,
            baseline_search_calls=int(getattr(ctx, "_capability_search_calls", 0)),
            baseline_result_chars=int(getattr(ctx, "_capability_result_chars", 0)),
            baseline_revealed_ids=baseline_revealed,
        )

    async def _dispatch_execute_body(
        self,
        prepared: PreparedToolExecution,
    ) -> ToolDispatchOutcome:
        """Run only the around/body phase; no terminal state is published."""
        if prepared.blocked_result is not None:
            return ToolDispatchOutcome(prepared.blocked_result)

        from question.runtime import RunRevoked, assert_current
        tool_id = prepared.tool_id
        execute_fn, args = prepared.execute_fn, prepared.args
        part_id = prepared.part_id
        ctx = prepared.run_ctx
        # The guards again (they ran when the call was prepared): a hold committed
        # while permission was asked still refuses the body.
        await ctx.assert_dispatch_allowed()
        await ctx.assert_run_current()
        from question.skip_gate import refusal
        blocked = await refusal(tool_id, args, self.session_id, self.user_id)
        if blocked is not None:
            return ToolDispatchOutcome(blocked)
        # This call's admissions, wrappers and finishers, once each; a define_tool
        # body runs none of them again but its finishers (agent.extensions.staged_tool_call).
        from agent.extensions import (ToolCall, admit_tool_call, finish_tool_call, run_tool_call,
                                      staged_tool_call, stops_tool_call)
        call = ToolCall(tool_id, args, ctx, part_id)
        await admit_tool_call(call)

        await assert_current("tool", progress=True)
        if prepared.before_dispatch is not None:
            # Failure to persist the dispatch boundary belongs to recovery.
            await prepared.before_dispatch()

        # Execute. A capable sandbox adds end-to-end trace headers here.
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
            if not getattr(execute_fn, "_validates_arguments", False):
                await record("tool.started", {"tool": tool_id, "effective_arguments": public_value(args),
                             "timing_source": "producer_monotonic"}, context=context_of(ctx))
            start_time = time.monotonic()
            if not getattr(execute_fn, "_validates_arguments", False):
                ctx._body_started = start_time
            request_context = getattr(ctx.sandbox, "request_context", None)

            with staged_tool_call(ctx, part_id) as staged:
                async def run_body():
                    validated = prepared.validated_arguments
                    if isinstance(validated, DelegatedToolArguments):
                        invoke = partial(execute_fn, validated, ctx)
                    elif validated is not None and getattr(execute_fn, "_validates_arguments", None) is execute_fn:
                        invoke = partial(execute_fn, args, ctx, _validated=validated)
                    else:
                        invoke = partial(execute_fn, args, ctx)
                    result = await run_tool_call(call, invoke)
                    # A body with its own pipeline (define_tool) finished its result itself.
                    return result if staged.claimed else await finish_tool_call(call, result)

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
            from agent.driver import LeaseLostError
            # A refusal that stops the call (agent.extensions.stops_tool_call) is
            # not this tool's error: it reaches the processor, which closes the card.
            if isinstance(e, (RunRevoked, LeaseLostError)) or stops_tool_call(e):
                raise
            from question.question import QuestionSuspended
            if isinstance(e, QuestionSuspended):
                raise
            from sandbox.entitlement import SandboxSubscriptionRequired
            if isinstance(e, SandboxSubscriptionRequired):
                return ToolDispatchOutcome(ToolResult(title="Sandbox unavailable", output=e.detail,
                    metadata={"error": True, **e.payload}), terminal_event="error", terminal_error=e.detail)
            # Handle plan mode rejection gracefully (not a real error)
            from tool.builtin.plan import PlanRejectedError
            from question.question import QuestionRejectedError
            if isinstance(e, (PlanRejectedError, QuestionRejectedError)):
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
        ctx._authorized_tool_id = prepared.previous_authorized_id
        ctx._authorized_tool_args_key = prepared.previous_authorized_args

    @staticmethod
    def _merge_context(prepared: PreparedToolExecution) -> None:
        """Apply call-local mutations at the ordered result cursor."""
        shared = prepared.shared_ctx
        local = prepared.run_ctx
        shared.part_id = prepared.part_id
        if not prepared.isolated:
            return

        if hasattr(shared, "_capability_search_calls"):
            delta = int(getattr(local, "_capability_search_calls", 0)) - prepared.baseline_search_calls
            shared._capability_search_calls += max(0, delta)
        if hasattr(shared, "_capability_result_chars"):
            delta = int(getattr(local, "_capability_result_chars", 0)) - prepared.baseline_result_chars
            shared._capability_result_chars += max(0, delta)
        if hasattr(shared, "_capability_revealed_ids"):
            local_ids = set(getattr(local, "_capability_revealed_ids", set()))
            shared._capability_revealed_ids.update(
                local_ids.difference(prepared.baseline_revealed_ids)
            )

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

    async def _canonical_permission_patterns(
        self,
        tool_id: str,
        args: dict,
        ctx: ToolContext,
    ) -> list[str]:
        """Resolve static aliases and project canonical targets into policy.

        This is an execution-plane snapshot, not a path lock. The Action Server
        still owns confinement at execution time, while this preflight makes a
        pre-existing symlink unable to hide a target from permission rules.
        """
        from agent.execution_space import PathTarget, resolve_permission_paths

        targets: list[PathTarget]
        if tool_id in {"read", "write", "edit", "multiedit"}:
            execution_path = ctx.resolve_file_path(
                str(args.get("file_path") or ""),
                allow_user_scope=(tool_id == "read"),
            )
            targets = [PathTarget(
                path=execution_path,
                allow_missing=(tool_id == "write"),
                allow_scoped_skills=(tool_id == "read"),
            )]
        elif tool_id == "apply_patch":
            targets = [PathTarget(path=ctx.resolve_file_path(target.path), allow_missing=target.allow_missing)
                       for target in self._patch_targets(args)]
        elif tool_id in {"grep", "glob"}:
            execution_path = ctx.resolve_file_path(
                str(args.get("path") or "/workspace"),
                allow_user_scope=True,
            )
            targets = [PathTarget(
                path=execution_path,
                allow_scoped_skills=True,
            )]
        else:
            return []

        resolved = await resolve_permission_paths(ctx, tool_id, args, targets)

        if tool_id == "glob":
            selector = str(args.get("pattern") or "").lstrip("/")
            return [
                self._join_permission_path(root, selector)
                for root in self._resolved_path_variants(resolved[0])
            ]
        if tool_id == "grep":
            patterns: list[str] = []
            file_type = str(args.get("type") or "").lstrip(".")
            for root in self._resolved_path_variants(resolved[0]):
                patterns.extend([
                    root,
                    self._join_permission_path(root, "**"),
                ])
                if file_type:
                    patterns.append(
                        self._join_permission_path(root, f"**/*.{file_type}")
                    )
            return patterns

        patterns = []
        for item in resolved:
            patterns.extend(self._resolved_path_variants(item))
        return patterns

    def _resolved_path_variants(self, resolved: Any) -> list[str]:
        """Return canonical absolute, workspace-relative and workdir-relative forms."""
        canonical = str(getattr(resolved, "canonical_path", "") or "")
        workspace_relative = getattr(resolved, "workspace_relative", None)
        variants = [canonical]
        if isinstance(workspace_relative, str) and workspace_relative:
            variants.append(workspace_relative)

        workdir = str(self.workdir or "/workspace").rstrip("/") or "/"
        if canonical == workdir:
            variants.append(".")
        elif canonical.startswith(f"{workdir.rstrip('/')}/"):
            variants.append(canonical[len(workdir.rstrip("/")) + 1:])

        return list(dict.fromkeys(value for value in variants if value))

    @staticmethod
    def _join_permission_path(root: str, suffix: str) -> str:
        if not suffix:
            return root
        if root in {"", "."}:
            return suffix
        if root == "/":
            return f"/{suffix}"
        return f"{root.rstrip('/')}/{suffix}"

    def _effective_search_path(self, args: dict) -> str:
        """Mirror grep/glob's runtime substitution before policy evaluation."""
        path = str(args.get("path") or "/workspace")
        if path == "/workspace":
            path = str(getattr(self, "workdir", "/workspace") or "/workspace")
        return path.rstrip("/") or "/"

    @staticmethod
    def _patch_targets(args):
        from agent.tools.catalogue_sources import tool_catalog
        catalog = tool_catalog("builtin")
        if catalog is None:
            raise ValueError("Patch permission targets unavailable")
        return catalog.patch_targets(args)

    def _extract_patterns(self, tool_id: str, args: dict) -> list[str]:
        """The subject a permission rule matches against, taken from the args.

        Falling back to "*" is not a safe default — it is the opposite. A rule
        like skill/secret-* => deny is evaluated against the pattern passed in,
        and "*" does not match "secret-*", so the rule never fires and the call
        is allowed. Any tool whose rules are written per-target has to name that
        target here or its deny rules are decorative.
        """
        if tool_id == "bash":
            return [args.get("command", "")]
        elif tool_id in ("read", "write", "edit", "multiedit"):
            return [args.get("file_path", "")]
        elif tool_id == "apply_patch":
            return [target.path for target in self._patch_targets(args)]
        elif tool_id == "glob":
            path = self._effective_search_path(args)
            pattern = str(args.get("pattern") or "").lstrip("/")
            # Authorize the object names the call can reveal, not merely the
            # glob expression detached from its search root.
            return [f"{path}/{pattern}"]
        elif tool_id == "grep":
            path = self._effective_search_path(args)
            patterns = [path, f"{path.rstrip('/')}/**"]
            file_type = str(args.get("type") or "").lstrip(".")
            if file_type:
                patterns.append(f"{path.rstrip('/')}/**/*.{file_type}")
            return patterns
        elif tool_id == "skill":
            from core.markdown import skill_call_name
            return [skill_call_name(args) or ""]
        elif tool_id == "mcp_read_resource":
            # Resource bodies are not catalogue data. Authorize the exact raw
            # server/URI tuple through a fixed-size, unambiguous subject before
            # the executor can fetch any body bytes. Existing rule evaluation
            # remains last-match-wins.
            from agent.tools.catalogue_sources import tool_catalog
            catalog = tool_catalog("mcp")
            if catalog is None:
                raise ValueError("MCP resource permission targets unavailable")
            return [catalog.resource_subject(args)]
        elif tool_id == "web_fetch":
            return [args.get("url", "")]
        return ["*"]

