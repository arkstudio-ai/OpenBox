"""Bind the MCP directory of the selected sandbox snapshot."""
from __future__ import annotations

from core.log import create_logger

log = create_logger("mcp.tool_catalog")


async def merge_sandbox_tools(
    tools: dict,
    sandbox,
    ruleset: list | None = None,
    *,
    agent_id: str = "",
    catalogue_availability: str = "available",
) -> dict:
    """Add the MCP tools a sandbox exposes.

    Every failure here is downgraded to a debug log: a sandbox without MCP
    configured is the normal case, not an error, and a run with fewer tools is
    far better than a run that cannot start.
    """
    if not sandbox or catalogue_availability == "unavailable":
        return tools

    try:
        from mcp.mcp_tool import create_mcp_resource_tool, create_mcp_tools

        mcp_tools = await create_mcp_tools(sandbox, ruleset, agent_id=agent_id)
        meta_names = {"mcp_find_tool", "mcp_call_tool"}
        if meta_names <= mcp_tools.keys() and meta_names & tools.keys():
            # A partial meta pair is not useful and could route one half to an
            # unrelated platform tool. Preserve the platform namespace and
            # fail this MCP catalogue closed.
            log.error("MCP meta-tool namespace collides with an existing tool")
        else:
            for name, tool in mcp_tools.items():
                if name in tools:
                    log.error("MCP provider name collides with an existing tool: %s", name)
                    continue
                tools[name] = tool
        try:
            if await sandbox.list_mcp_resources():
                rt = create_mcp_resource_tool()
                if rt.id in tools:
                    log.error("MCP resource tool collides with an existing tool")
                else:
                    tools[rt.id] = rt
        except Exception as e:
            log.debug(
                "MCP resources not available error_type=%s",
                type(e).__name__,
            )
    except Exception as e:
        log.debug(
            "MCP tools not available error_type=%s",
            type(e).__name__,
        )

    return tools


class MCPToolCatalog:
    name = "mcp"
    # It adds the sandbox's tools to a step and replaces none an agent declares.
    tool_ids = frozenset()

    def tools(self):
        return []  # Dynamic definitions come from the current sandbox.

    def scope(self, scope_key, user_id, project_id, workdir):
        return None  # The directory belongs to the sandbox snapshot, not to a user scope.

    async def bind(self, tools, step):
        return await merge_sandbox_tools(tools, step.view, step.rules, agent_id=step.agent_id,
                                         catalogue_availability=step.availability)

    def resource_tool(self):
        from mcp.mcp_tool import create_mcp_resource_tool
        return create_mcp_resource_tool()
