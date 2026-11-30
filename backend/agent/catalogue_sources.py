"""Find a named catalogue installed by the application's plugin assembly."""
from agent.extensions import extensions


def tool_catalog(name):
    return next((item for item in extensions().tool_catalogs if item.name == name), None)


class StepWorkflow:
    """Default for installations with no product workflow for this turn."""

    active = False
    compact_generated = False

    def tools(self, tools, *, for_prompt=False):
        return tools

    def bind_context(self, ctx):
        pass

    async def prompt(self, **kwargs):
        return "", []

    def settlement(self, parts):
        """Return the terminal reason and optional public error, or None to keep running."""
        return None


def step_workflow(session, user_message):
    # A registered compatibility default must never preempt a specific product.
    for role in ("turn_workflow", "fallback_workflow"):
        selected = None
        owner = None
        for catalog in extensions().tool_catalogs:
            bind = getattr(catalog, role, None)
            if bind is None or (workflow := bind(session, user_message)) is None:
                continue
            if selected is not None:
                raise ValueError(f"Conflicting {role} owners: {owner}, {catalog.name}")
            selected, owner = workflow, catalog.name
        if selected is not None:
            return selected
    return StepWorkflow()


def session_display_title(session):
    for catalog in extensions().tool_catalogs:
        display = getattr(catalog, "session_title", None)
        if display is not None and (title := display(session)) is not None:
            return title
    return session.title or ""
