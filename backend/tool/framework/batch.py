"""Batch tool: parallel tool execution."""
from pydantic import BaseModel, Field

from tool.framework.tool import ToolResult, ToolContext, define_tool

MAX_CONCURRENT_IMAGES = 10


class Invocation(BaseModel):
    tool: str
    parameters: dict = {}


class BatchArgs(BaseModel):
    invocations: list[Invocation] = Field(description="List of tool calls to execute in parallel (max 25)")


def image_batch_limit() -> int:
    import os
    value = int(os.environ.get("IMAGE_BATCH_MAX_CALLS", str(MAX_CONCURRENT_IMAGES)))
    if not 1 <= value <= 25:
        raise ValueError("IMAGE_BATCH_MAX_CALLS must be between 1 and 25")
    return min(value, MAX_CONCURRENT_IMAGES)


def _bound_name(name, wire_names):
    if not isinstance(name, str):
        return ""
    return wire_names.get(name, name) if wire_names else name


def _batch_binding(ctx):
    binding = getattr(ctx, "_step_tool_binding", None)
    if binding is not None:
        return binding.execution_lookup, binding.provider_to_canonical
    return ctx._tool_execution_lookup, {}


def image_call_count(tool_id: str, args: dict, lookup, wire_names=None) -> int:
    def canonical_name(name):
        bound = _bound_name(name, wire_names)
        return getattr(lookup.get(bound), "id", bound) if lookup is not None else bound

    def generates_image(canonical, parameters):
        read_only = isinstance(parameters, dict) and parameters.get("action") in ("models", "validate")
        return canonical == "image_gen" and not read_only

    canonical = canonical_name(tool_id)
    if canonical != "batch":
        return int(generates_image(canonical, args))
    invocations = args.get("invocations")
    if not isinstance(invocations, list):
        return 0
    # Recursion is rejected by the dispatcher, never traversed here.
    return sum(generates_image(canonical_name(item.get("tool")), item.get("parameters"))
               for item in invocations if isinstance(item, dict))


def image_batch_rejection(count: int) -> ToolResult | None:
    limit = image_batch_limit()
    if count <= limit:
        return None
    return ToolResult(title="Image batch limit exceeded",
        output=f"本批包含 {count} 次图片生成或修改调用，单批最多允许 {limit} 次。整批未执行、未提交付费请求；请减少数量后重新提交。",
        metadata={"error": True, "blocked": True, "failure_code": "image_batch_limit_exceeded",
                  "max_batch_calls": limit, "requested_calls": count})


def batch_counts(results: list[ToolResult], total: int) -> dict[str, int]:
    """Count provider outcomes independently of the return of each tool call."""
    completed = failed = pending = unknown = 0
    for result in results:
        state = result.metadata
        if state.get("outcome_unknown"):
            unknown += 1
        elif state.get("pending"):
            pending += 1
        elif state.get("error") or state.get("blocked"):
            failed += 1
        else:
            completed += 1
    return {"returned_count": len(results), "completed_count": completed, "failed_count": failed,
            "pending_count": pending, "unknown_count": unknown, "remaining_count": total - completed - failed}


def batch_progress(counts: dict[str, int]) -> str:
    line = (f"{counts['completed_count']} completed, {counts['failed_count']} failed, "
            f"{counts['remaining_count']} remaining")
    if counts["pending_count"] or counts["unknown_count"]:
        line += (f" ({counts['pending_count']} pending, {counts['unknown_count']} outcome unknown, "
                 f"{counts['returned_count']} calls returned)")
    return "Batch: " + line


def _batch_result(invocations, results):
    counts = batch_counts(results, len(invocations))
    title = (batch_progress(counts) if counts["remaining_count"] or counts["failed_count"] else
             f"Batch: {len(invocations)} tools executed")
    do_not_retry = counts["remaining_count"] > 0 or any(r.metadata.get("do_not_retry") for r in results)
    return ToolResult(title=title, output="\n\n---\n\n".join(
        f"[{inv.tool}] {result.title}" + (f"\n{result.output}" if result.output else "")
        for inv, result in zip(invocations, results, strict=True)),
        metadata={**counts, "error": bool(counts["failed_count"] or counts["unknown_count"]),
                  **({"pending": True} if counts["pending_count"] else {}),
                  **({"outcome_unknown": True} if counts["unknown_count"] else {}),
                  **({"do_not_retry": True} if do_not_retry else {})})


def _blocked_child(reason):
    return ToolResult(title="Error: " + reason, output="", metadata={"blocked": True, "error": True})


async def execute(args: BatchArgs, ctx: ToolContext) -> ToolResult:
    """Execute multiple tool calls in parallel."""
    if len(args.invocations) > 25:
        return ToolResult(title="Error", output="Maximum 25 invocations allowed.", metadata={"error": True, "blocked": True})
    # A child can name its canonical ID or the provider alias from this attempt.
    # Resolve the alias before applying recursion, billing and permission checks.
    lookup, wire_names = _batch_binding(ctx)
    if wire_names:
        args = args.model_copy(update={"invocations": [
            inv.model_copy(update={"tool": _bound_name(inv.tool, wire_names)})
            for inv in args.invocations
        ]})
    rejected = image_batch_rejection(image_call_count("batch", args.model_dump(), lookup))
    if rejected is not None:
        return rejected

    if ctx._nested_tool_runtime is not None:
        results = await ctx._nested_tool_runtime.execute_batch([
            (inv.tool, inv.parameters) for inv in args.invocations
        ])
        return _batch_result(args.invocations, results)
    if ctx.run_fence is not None:
        return ToolResult(title="Batch unavailable",
            output="The current run has no durable nested tool dispatcher.",
            metadata={"error": True, "blocked": True})

    from tool.framework.registry import get_tool as registry_tool
    from agent.extensions import transient_operation

    def get_tool(tool_id):
        return lookup.get(tool_id) if lookup is not None else registry_tool(tool_id)

    from agent.tools.scheduler import ScheduledToolCall, ToolCallPreparation, run_ordered_tool_calls
    from tool.framework.tool import tool_body_timeout

    prepared_hooks = []

    async def prepare_one(inv: Invocation):
        import copy
        from agent.hooks import ToolHooks
        from agent import recording
        from agent.recording import bind, context_for_tool, public_value, record, tool_schema
        from core.identifier import ascending
        child = copy.copy(ctx)
        child._capability_revealed_ids = set(ctx._capability_revealed_ids)
        child.part_id = ascending("call")
        child._on_output = None
        child._authorized_tool_id = ""
        child._authorized_tool_args_key = ""
        trace = await context_for_tool(ctx)
        if trace is not None:
            trace = trace.derive(parent_call_id=trace.call_id, call_id=child.part_id, part_id=None)
        recording.attach(child, trace)
        tool = get_tool(inv.tool)
        with bind(trace):
            await record("tool.requested", {
                "tool": inv.tool, "requested_arguments": public_value(inv.parameters),
                "schema": tool_schema(tool, inv.tool),
                "schema_source": "executor_registry",
            }, context=trace)
            rejection = None
            if inv.tool == "batch":
                rejection = "Cannot recursively call batch tool."
            elif ctx.available_tools is not None and inv.tool not in ctx.available_tools:
                rejection = "Tool is not available to the current agent."
            elif not tool:
                rejection = "Tool not found"
            elif transient_operation(inv.tool, {"input": inv.parameters}):
                rejection = "Call memory and task reads directly so their temporary results retain authorization and version checks."
            elif tool.parallel_safe is False and not getattr(tool, "batch_serial_safe", False):
                rejection = "Tool is not safe for parallel execution."
                if inv.tool == "computer":
                    rejection += " Use computer(action='batch', actions=[...]) for ordered desktop actions."
            if rejection:
                await record("tool.finished", {"tool": inv.tool, "status": "denied", "reason": rejection}, context=trace)
                return ToolCallPreparation.ready(_blocked_child(rejection))
            hooks = getattr(ctx._authorize_tool, "__self__", None)
            if not isinstance(hooks, ToolHooks):
                hooks = ToolHooks(session_id=ctx.session_id, user_id=ctx.user_id)
                if ctx._authorize_tool is not None:
                    hooks.authorize_tool = ctx._authorize_tool
            child._requested_part_id = child.part_id
            prepared = await hooks.prepare_execute(inv.tool, tool.execute, inv.parameters, child, part_id=child.part_id)
            prepared_hooks.append((hooks, prepared))
            if prepared.blocked_result is not None:
                return ToolCallPreparation.ready(prepared.blocked_result)

        async def dispatch():
            with bind(trace):
                outcome = await hooks.dispatch_execute(prepared)
                return await hooks.finalize_execute(prepared, outcome)

        return ToolCallPreparation.dispatch(dispatch)

    results = []

    async def commit(result):
        results.append(result)

    def scheduled(inv, admission):
        async def prepare():
            return admission

        async def aborted():
            return _blocked_child("Tool call aborted before dispatch.")

        async def timed_out(seconds):
            return ToolResult(title=f"Error: Tool execution exceeded {seconds:g} seconds.", output="",
                              metadata={"error": True, "outcome_unknown": True, "do_not_retry": True})

        return ScheduledToolCall(
            prepare, commit, aborted, timed_out,
            parallel_safe=lambda: getattr(get_tool(inv.tool), "parallel_safe", False) is True,
            body_timeout=lambda: tool_body_timeout(get_tool(inv.tool), inv.parameters, ctx),
        )

    try:
        admissions = []
        for inv in args.invocations:
            if ctx.abort.is_set():
                admissions.append(ToolCallPreparation.ready(_blocked_child("Tool call aborted before dispatch.")))
            else:
                admissions.append(await prepare_one(inv))
        if any(admission.body is None for admission in admissions):
            admissions = [
                admission if admission.body is None else ToolCallPreparation.ready(
                    _blocked_child("A child failed preflight. No new batch tool was dispatched."))
                for admission in admissions
            ]
        await run_ordered_tool_calls(
            [scheduled(inv, admission) for inv, admission in zip(args.invocations, admissions)],
            ctx.abort, cancel_on_failure=True)
    finally:
        for hooks, prepared in prepared_hooks:
            await hooks.abandon_execute(prepared)
    return _batch_result(args.invocations, results)


BATCH_DESCRIPTION = """\
Authorize all 1-25 independent tool calls before dispatch. If any child is denied,
none start. Approved tool bodies can overlap; unmarked tools run serially.
Independent image generations/edits run concurrently (up to 10 calls per response);
use returned asset IDs in subsequent calls when a frame depends on another.
Call memory/task reads directly. No nesting, dependent calls or overlapping mutations.
`computer` is rejected; use computer(action='batch', ...) for ordered desktop actions."""

def _batch_body_timeout(args: dict, ctx: ToolContext) -> float:
    from tool.framework.tool import tool_body_timeout
    lookup, wire_names = _batch_binding(ctx)
    invocations = args.get("invocations") or []
    if not isinstance(invocations, list) or len(invocations) > 25:
        return 600.0
    # Include serial barriers and time spent waiting for provider capacity.
    timeout = 60.0
    for invocation in invocations:
        child = invocation if isinstance(invocation, dict) else {}
        name = _bound_name(child.get("tool"), wire_names)
        tool = lookup.get(name) if lookup is not None else None
        # Nested batch is rejected before dispatch. Never evaluate its body recursively.
        if getattr(tool, "id", None) == "batch":
            tool = None
        timeout += tool_body_timeout(tool, child.get("parameters") or {}, ctx)
    return timeout


batch_tool = define_tool(
    "batch",
    description=BATCH_DESCRIPTION,
    parameters=BatchArgs,
    execute=execute,
    sandbox_required=False,
    body_timeout=_batch_body_timeout,
)
