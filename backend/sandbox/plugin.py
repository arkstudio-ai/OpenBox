"""The sandbox's kernel registrations (docs/kernel-refactor/tool-pipeline.md).

This round: the tool wrapper that fences every sandbox request a tool body
makes (``sandbox.resource_operation.run_tool_resource_scope``), the outermost
wrapper around the body, as ``define_tool`` called it before.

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


class SandboxPlugin:
    name = "sandbox"

    def register(self, registry) -> None:
        registry.add_tool_wrapper(ToolResourceScope())
