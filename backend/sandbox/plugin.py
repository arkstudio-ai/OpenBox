"""The sandbox's kernel registrations (docs/kernel-refactor/tool-pipeline.md).

The tool wrapper that fences every sandbox request a tool body makes
(``sandbox.resource_operation.run_tool_resource_scope``), the outermost
wrapper around the body, as ``define_tool`` called it before; and the system
prompt's sections about the workspace (sandbox/prompt.py).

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

    def kind(self, ctx) -> str:
        """A client bound to a user's own cloud desktop, or the provider's sandbox.

        ``desktop_id`` marks the desktop client, as for the resource fence
        (``resource_operation._physical_driver``).
        """
        desktop_id = getattr(ctx.sandbox, "desktop_id", None)
        return "desktop" if isinstance(desktop_id, str) and desktop_id else "sandbox"


class SandboxPlugin:
    name = "sandbox"

    def register(self, registry) -> None:
        from sandbox.prompt import SECTIONS
        registry.set_execution_space(SandboxExecutionSpace())
        registry.add_tool_wrapper(ToolResourceScope())
        for section in SECTIONS:
            registry.add_prompt_section(section)
