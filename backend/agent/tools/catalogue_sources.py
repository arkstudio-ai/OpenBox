"""Find the installed catalogues by what they implement, never by name."""
from agent.extensions import extensions


def catalogues_with(member: str) -> list:
    """The installed catalogues that implement ``member``, in registration order."""
    return [item for item in extensions().tool_catalogs if getattr(item, member, None) is not None]


class StepWorkflow:
    """Default for installations with no product workflow for this turn."""

    active = False
    compact_generated = False
    # An explicitly bound workflow may narrow the history and initial tool catalogue.
    read_scope = None
    initial_tool_ids = None
    # Tools the workflow's trusted state needs this step: placed directly, and
    # the step is refused before any provider request when one is unavailable.
    required_tool_ids = frozenset()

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


def use_asset_references(session, origin_ref) -> bool:
    """Product delivery preferences never grant access to the referenced asset."""
    for catalog in extensions().tool_catalogs:
        decide = getattr(catalog, "use_asset_references", None)
        if decide and decide(session, origin_ref):
            return True
    return False
