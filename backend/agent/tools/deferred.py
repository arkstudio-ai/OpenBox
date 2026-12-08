"""Directory discovery that does no remote work for ordinary conversation."""
from __future__ import annotations

import asyncio
from dataclasses import replace

from tool.framework.tool import ToolResult


def deferred_tools(tools, load):
    """Keep built-ins; bind discovery/Skill calls to one scoped lazy snapshot.

    The provider response keeps its original execution allowlist. A newly
    discovered tool must still be revealed and sent on a later model step.
    No background request outlives the originating tool's ownership window.
    """
    lock = asyncio.Lock()
    resolved = None

    def wrap(tool_id, info):
        async def execute(args, ctx):
            nonlocal resolved
            if ctx.exposure.activate_catalog is None:
                return ToolResult(title="Capability discovery unavailable",
                    output="The current step cannot safely activate its directory.",
                    metadata={"blocked": True})
            await ctx.assert_run_current()
            async with lock:
                if resolved is None:
                    resolved = await load()
            await ctx.assert_run_current()
            if resolved.catalogue_availability == "unavailable":
                return ToolResult(title="Capability directory unavailable",
                    output="The capability directory could not be read. This does not mean the requested capability is absent.",
                    metadata={"blocked": True, "error_code": "catalogue_unavailable"})
            await ctx.exposure.activate_catalog(resolved, ctx)
            selected = resolved.tools.get(tool_id)
            if selected is None:
                return ToolResult(title="Capability unavailable",
                    output="This capability is not available in the current permitted directory.",
                    metadata={"blocked": True})
            return await selected.execute(args, ctx)

        description = info.description
        from agent.tools.catalogue_sources import catalogues_with
        # The catalogue that binds this tool describes it before its directory is read.
        for catalog in catalogues_with("deferred_description"):
            if tool_id in getattr(catalog, "tool_ids", ()):
                description = catalog.deferred_description(tool_id)
                break
        return replace(info, execute=execute, description=description)

    # The tools that read the step's directory (ToolInfo.exposure) wait for it.
    return {name: wrap(name, info) if getattr(info, "exposure", "default") in {"discovery", "loader"}
            else info for name, info in tools.items()}
