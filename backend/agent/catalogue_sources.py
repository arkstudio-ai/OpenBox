"""Find a named catalogue installed by the application's plugin assembly."""
from agent.extensions import extensions


def tool_catalog(name):
    return next((item for item in extensions().tool_catalogs if item.name == name), None)
