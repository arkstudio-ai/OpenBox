"""Bind the MCP directory of the selected sandbox snapshot."""
class MCPToolCatalog:
    name = "mcp"

    def tools(self):
        return []  # Dynamic definitions come from the current sandbox.

    async def discover(self, sandbox, ruleset, *, agent_id):
        from tool.mcp_tool import create_mcp_tools
        return await create_mcp_tools(sandbox, ruleset, agent_id=agent_id)

    def resource_tool(self):
        from tool.mcp_tool import create_mcp_resource_tool
        return create_mcp_resource_tool()

    def resource_subject(self, args):
        from tool.mcp_tool import _canonical_resource_id
        return _canonical_resource_id(args.get("server"), args.get("uri"))
