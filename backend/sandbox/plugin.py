"""The sandbox's kernel registrations (docs/kernel-refactor/tool-pipeline.md).

The tool wrapper that fences every sandbox request a tool body makes
(``sandbox.resource_operation.run_tool_resource_scope``), the outermost
wrapper around the body, as ``define_tool`` called it before; the execution
space; the evidence kind its runtime operations append.

The method resolves the sandbox function when it is called, so the same
function runs with the same arguments and a test that patches it still
reaches it.
"""
from __future__ import annotations

#: The resource scope is the outermost tool wrapper: the assistant's turn
#: deadline (assistant.plugin.TURN_DEADLINE_ORDER) runs inside it.
RESOURCE_SCOPE_ORDER = 100


class ToolResourceScope:
    """Every physical sandbox request of one tool call crosses one durable send boundary."""

    name = "sandbox.resource_scope"
    order = RESOURCE_SCOPE_ORDER

    async def wrap(self, call, proceed):
        from sandbox.resource_operation import run_tool_resource_scope
        return await run_tool_resource_scope(call.ctx, call.tool_id, call.args, proceed)


class SandboxExecutionSpace:
    """File and process operations in the disposable sandbox or bound physical desktop."""

    name = "sandbox"

    def files(self, ctx):
        return ctx.sandbox

    def processes(self, ctx):
        return ctx.sandbox


class SandboxPlugin:
    name = "sandbox"

    def register(self, registry) -> None:
        registry.set_execution_space(SandboxExecutionSpace())
        registry.add_tool_wrapper(ToolResourceScope())
        # The runtime request a desktop operation recorded (sandbox/runtime_operation.py).
        registry.add_evidence_kinds({"resource.runtime_requested"})
