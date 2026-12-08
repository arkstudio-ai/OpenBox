"""Bind the MCP directory of the selected sandbox snapshot."""
class MCPToolCatalog:
    name = "mcp"

    def tools(self):
        return []  # Dynamic definitions come from the current sandbox.

    async def discover(self, sandbox, ruleset, *, agent_id):
        from mcp.mcp_tool import create_mcp_tools
        return await create_mcp_tools(sandbox, ruleset, agent_id=agent_id)

    def resource_tool(self):
        from mcp.mcp_tool import create_mcp_resource_tool
        return create_mcp_resource_tool()
