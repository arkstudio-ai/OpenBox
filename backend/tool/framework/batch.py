"""Batch tool: parallel tool execution."""
import asyncio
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

    canonical = canonical_name(tool_id)
    if canonical == "image_gen":
        return 1
    if canonical == "batch":
        invocations = args.get("invocations") or []
        if isinstance(invocations, list):
            # Recursion is rejected by the dispatcher, never traversed here.
            return sum(canonical_name(item.get("tool")) == "image_gen"
                       for item in invocations if isinstance(item, dict))
    return 0


def image_batch_rejection(count: int) -> ToolResult | None:
    limit = image_batch_limit()
    if count <= limit:
        return None
    return ToolResult(title="Image batch limit exceeded",
        output=f"本批包含 {count} 次图片生成或修改调用，单批最多允许 {limit} 次。整批未执行、未提交付费请求；请减少数量后重新提交。",
        metadata={"error": True, "blocked": True, "failure_code": "image_batch_limit_exceeded",
                  "max_batch_calls": limit, "requested_calls": count})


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
        return ToolResult(
            title=f"Batch: {len(args.invocations)} tools executed",
            output="\n\n---\n\n".join(
                f"[{inv.tool}] {result.title}\n{result.output}"
                for inv, result in zip(args.invocations, results)
            ),
            metadata={"error": any(result.metadata.get("error") or result.metadata.get("blocked")
                for result in results),
                "completed_count": sum(not (r.metadata.get("error") or r.metadata.get("blocked")) for r in results),
                "failed_count": sum(bool(r.metadata.get("error") or r.metadata.get("blocked")) for r in results),
                "remaining_count": 0},
        )
    if ctx.run_fence is not None:
        return ToolResult(title="Batch unavailable",
            output="The current run has no durable nested tool dispatcher.",
            metadata={"error": True, "blocked": True})

    from tool.framework.registry import get_tool as registry_tool
    from agent.extensions import transient_operation

    def get_tool(tool_id):
        return lookup.get(tool_id) if lookup is not None else registry_tool(tool_id)

    async def run_one(inv: Invocation) -> str:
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
                return f"[{inv.tool}] Error: {rejection}"
            hooks = getattr(ctx._authorize_tool, "__self__", None)
            if not isinstance(hooks, ToolHooks):
                hooks = ToolHooks(session_id=ctx.session_id, user_id=ctx.user_id)
                if ctx._authorize_tool is not None:
                    hooks.authorize_tool = ctx._authorize_tool
            try:
                result = await hooks.wrap_execute(inv.tool, tool.execute, inv.parameters, child,
                    part_id=child.part_id, tool_info=tool, requested_recorded=True)
                return f"[{inv.tool}] {result.title}\n{result.output}"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                from agent.driver import LeaseLostError
                from agent.extensions import stops_tool_call
                from question.runtime import RunRevoked
                # A refusal that stops the call (a Task hold, an exhausted turn
                # budget) stops the run; it is not this child's error text.
                if isinstance(e, (RunRevoked, LeaseLostError)) or stops_tool_call(e):
                    raise
                return f"[{inv.tool}] Error: {e}"

    # Old tool definitions did not declare parallel safety. Keep them usable
    # in Batch, while overlapping only tools that explicitly opt in.
    async def run_parallel(group):
        tasks = [asyncio.create_task(run_one(inv)) for inv in group]
        try:
            return await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

    results = []
    pending = []
    for inv in args.invocations:
        tool = get_tool(inv.tool)
        if tool is not None and tool.parallel_safe is True:
            pending.append(inv)
            continue
        if pending:
            results.extend(await run_parallel(pending))
            pending.clear()
        results.append(await run_one(inv))
    if pending:
        results.extend(await run_parallel(pending))

    from question.runtime import RunRevoked
    for result in results:
        if isinstance(result, RunRevoked):
            raise result
    output_parts = []
    for i, result in enumerate(results):
        if isinstance(result, Exception):
            output_parts.append(f"[{args.invocations[i].tool}] Error: {result}")
        else:
            output_parts.append(str(result))

    return ToolResult(
        title=f"Batch: {len(args.invocations)} tools executed",
        output="\n\n---\n\n".join(output_parts),
    )


BATCH_DESCRIPTION = """\
Run 1-25 independent tool calls concurrently. Ordering is not guaranteed;
failures are independent. Unmarked tools run serially.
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
