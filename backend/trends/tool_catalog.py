"""Platform trends tool definition and its position in the built-in tool list."""


class TrendsTools:
    name = "trends"
    insert_before = "computer"

    def register(self, registry):
        registry.add_tool_catalog(self)

    def tools(self):
        from trends.tool import hot_trends_tool
        return [hot_trends_tool]
