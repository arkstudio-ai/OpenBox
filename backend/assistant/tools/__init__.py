"""Tool definitions owned by assistant."""


class AssistantToolCatalog:
    name = "assistant"
    insert_before = "desktop_takeover"

    def tools(self):
        from assistant.tools.catalog import assistant_tools

        return list(assistant_tools)
