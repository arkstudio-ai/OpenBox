"""Automatic marketing tools installed by the application."""


class AutopilotTools:
    name = "autopilot"
    insert_before = "computer"

    def register(self, registry):
        registry.add_tool_catalog(self)

    def tools(self):
        from autopilot.run_tool import autopilot_run_tool
        return [autopilot_run_tool]
