"""Batch tool: parallel tool execution."""
from dataclasses import replace
from functools import lru_cache

from pydantic import BaseModel, Field, ValidationError

from tool.framework.argument_repair import validate

from tool.framework.tool import ToolResult, ToolContext, define_tool


class Invocation(BaseModel):
    tool: str
    parameters: dict = {}


class BatchArgs(BaseModel):
    invocations: list[Invocation] = Field(min_length=1, max_length=25, description="List of tool calls to execute in parallel (max 25)")


def _bound_name(name, wire_names):
    if not isinstance(name, str):
        return ""
    return wire_names.get(name, name) if wire_names else name


def _batch_binding(ctx):
    binding = getattr(ctx, "_step_tool_binding", None)
    if binding is not None:
        return binding.execution_lookup, binding.provider_to_canonical
    return ctx._tool_execution_lookup, {}


def _bound_invocations(arguments, lookup, wire_names):
    batch = arguments if isinstance(arguments, BatchArgs) else validate(BatchArgs, arguments, tool_id="batch")
    invocations = batch.invocations
    if wire_names:
        invocations = [inv.model_copy(update={"tool": _bound_name(inv.tool, wire_names)}) for inv in invocations]
    if lookup is None:
        from tool.framework.registry import get_tools_for_agent
        lookup = get_tools_for_agent([inv.tool for inv in invocations])
    return invocations, lookup


def _child_calls(calls, lookup):
    from tool.framework.registry import get_tool
    resolve = lookup.get if lookup is not None else get_tool
    for name, arguments in calls:
        tool = resolve(name)
        yield getattr(tool, "id", name), arguments, tool


def canonical_batch_calls(calls, lookup, wire_names=None):
    """Expand the same validated invocation list used by the deadline and dispatcher."""
    from tool.framework.registry import get_tool
    resolve = lookup.get if lookup is not None else get_tool
    for name, arguments in calls:
        bound = _bound_name(name, wire_names)
        tool = resolve(bound)
        canonical = getattr(tool, "id", bound)
        if canonical != "batch":
            yield canonical, arguments, tool
            continue
        invocations, children = _bound_invocations(arguments, lookup, wire_names)
        yield from _child_calls(((inv.tool, inv.parameters) for inv in invocations), children)


def check_response_batch(calls, lookup, wire_names=None) -> tuple[ToolResult | None, dict[int, ToolResult]]:
    """Apply aggregate limits to executable members, reporting malformed batch slots separately."""
    members = []
    invalid_calls = {}
    for index, call in enumerate(calls):
        try:
            members.extend(canonical_batch_calls((call,), lookup, wire_names))
        except ValidationError:
            invalid_calls[index] = ToolResult(
                title="Invalid input for batch",
                output="Expected 1 to 25 invocations with a tool name and an optional parameters object.",
                metadata={"error": True, "blocked": True, "failure_code": "invalid_batch_arguments"},
            )
    return _check_members(members), invalid_calls


def batch_rejection(calls, lookup, wire_names=None) -> ToolResult | None:
    """A single refusal for callers validating one indivisible batch."""
    aggregate, invalid = check_response_batch(calls, lookup, wire_names)
    return aggregate or next(iter(invalid.values()), None)


def check_batch_children(calls, lookup) -> ToolResult | None:
    """Apply the bound rules to exactly the child slots of an explicit batch."""
    return _check_members(_child_calls(calls, lookup))


def _check_members(members):
    from agent.extensions import extensions
    checks = [catalog.check_batch for catalog in extensions().tool_catalogs if hasattr(catalog, "check_batch")]
    leaves = []
    for name, arguments, tool in members:
        leaves.append((name, arguments))
        check = getattr(tool, "check_batch", None)
        if check is not None and check not in checks:
            checks.append(check)
    response = tuple(leaves)
    for check in checks:
        rejection = check(response)
        if rejection is not None:
            return rejection
    return None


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


async def execute(args: BatchArgs, ctx: ToolContext) -> ToolResult:
    """Execute multiple tool calls in parallel."""
    # A child can name its canonical ID or the provider alias from this attempt.
    # Resolve the alias before applying recursion, billing and permission checks.
    invocations, lookup = _bound_invocations(args, *_batch_binding(ctx))
    from agent.tools.nested_runtime import NestedToolRuntime

    runtime = ctx._nested_tool_runtime
    children = [(inv.tool, inv.parameters) for inv in invocations]
    if isinstance(runtime, NestedToolRuntime):
        outcome = await runtime.dispatch_batch(children)
        return outcome if isinstance(outcome, ToolResult) else _batch_result(invocations, outcome)

    rejected = check_batch_children(children, lookup)
    if rejected is not None:
        return rejected
    if runtime is None:
        # The processor installs a NestedToolRuntime for every persisted step;
        # without one the children would run with no part to record them on.
        return ToolResult(title="Batch unavailable",
            output="The current run has no durable nested tool dispatcher.",
            metadata={"error": True, "blocked": True})
    return _batch_result(invocations, await runtime.execute_batch(children))


def batch_description(guidance=()) -> str:
    extra = "".join(line + "\n" for line in guidance)
    return f"""\
Authorize all 1-25 independent tool calls before dispatch. If any child is denied,
none start. Approved tool bodies can overlap; unmarked tools run serially.
{extra}Call memory/task reads directly. No nesting, dependent calls or overlapping mutations.
`computer` is rejected; use computer(action='batch', ...) for ordered desktop actions."""

def _batch_body_timeout(args: dict, ctx: ToolContext) -> float:
    from tool.framework.tool import tool_body_timeout
    from agent.tools.scheduler import DEFAULT_TOOL_BODY_TIMEOUT_SECONDS
    try:
        invocations, lookup = _bound_invocations(args, *_batch_binding(ctx))
    except ValidationError:
        return DEFAULT_TOOL_BODY_TIMEOUT_SECONDS
    # Include serial barriers and time spent waiting for provider capacity.
    timeout = 60.0
    for inv in invocations:
        tool = lookup.get(inv.tool)
        # Nested batches are refused before dispatch.
        if getattr(tool, "id", None) == "batch":
            tool = None
        timeout += tool_body_timeout(tool, inv.parameters, ctx)
    return timeout


BATCH_DESCRIPTION = batch_description()

batch_tool = define_tool(
    "batch",
    description=BATCH_DESCRIPTION,
    parameters=BatchArgs,
    execute=execute,
    sandbox_required=False,
    body_timeout=_batch_body_timeout,
    needs_nested_runtime=True,
    persisted_metadata=frozenset({"returned_count", "completed_count", "failed_count", "pending_count",
                                  "unknown_count", "remaining_count"}),
)


@lru_cache(maxsize=16)
def batch_with_guidance(guidance: tuple[str, ...]):
    """Repeated registration of the same assembled tool must reuse its definition."""
    return replace(batch_tool, description=batch_description(guidance)) if guidance else batch_tool
