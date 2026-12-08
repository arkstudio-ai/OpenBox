"""The platform's browser contract, applied to the desktop's dev-browser Skill.

Desktops installed from older factory images carry a dev-browser body that
starts the relay eagerly. The loader replaces that body with the managed
runtime's current one and appends the platform's startup and workflow notes
(skill/skill_tool.py). A tenant's own copy elsewhere keeps its text.
"""
from __future__ import annotations

import re

NAME = "dev-browser"
#: Where the factory image installs the bundle on a desktop.
FACTORY_BASE = "/opt/openbox/skills/dev-browser"


def applies(name: str, base_dir: str) -> bool:
    return name == NAME and base_dir == FACTORY_BASE


def current_body(content: str) -> str | None:
    """The managed runtime's body when ``content`` is an eager-start factory copy, else None."""
    if not (re.search(r"^## Setup(?:$| —)", content, re.MULTILINE) and "npm run start-relay" in content):
        return None
    # The same workflow as the backend's managed runtime installer.
    from sandbox.browser_runtime import DEV_BROWSER_SOURCES
    return (DEV_BROWSER_SOURCES / "SKILL.md").read_text(encoding="utf-8")


def platform_notes(body: str, *, unchanged: bool, ctx) -> list[str]:
    """Lines appended after the Skill block: startup contract and current tool routing."""
    notes: list[str] = []
    if "## Starting the managed browser" not in body and not unchanged:
        notes.extend(["", _STARTUP])
    if "## One action and observation per call" not in body:
        if guidance := _workflow_guidance(ctx):
            notes.append(guidance)
    return notes


def _workflow_guidance(ctx) -> str:
    """Current platform routing, independent of an older installed Skill body.

    This is guidance for already materialized tools, never a reveal or grant.
    Check both the exact-step frontier and its frozen execution definitions.
    """
    required = {"browser_action", "bash", "view_image"}
    available, lookup = ctx.available_tools, ctx._tool_execution_lookup
    if (available is None or lookup is None or not required <= available
            or any(getattr(lookup.get(name), "id", None) != name for name in required)):
        return ""
    return (
        "<browser_workflow>\n"
        "Current platform workflow: prefer browser_action for a focused browser step. "
        "It returns page state and the screenshot together; the shell examples above remain fallback references. "
        "Supply page (the persistent page name) and script (a TypeScript async function body). "
        "The tool supplies page, client and pageName; omit shell wrappers, imports, connect/disconnect "
        "and separate screenshot/view_image calls. Group known dependent actions and use targeted waits. "
        "An empty script observes an existing named page. After a failed action, inspect current state "
        "before deciding whether to retry. All existing tool permissions still apply.\n"
        "</browser_workflow>"
    )


# Installed desktop copies can still describe eager startup. This platform
# contract also reaches users who explicitly selected the Skill.
_STARTUP = (
    "<browser_setup>Reading this workflow does not open a browser. The first managed browser action or "
    "documented dev-browser shell script prepares the configured browser. Use the documented relay "
    "status command before account-dependent actions. If no relay is running, open the managed browser "
    "explicitly and check again. If it reports the cloud desktop "
    "and you need the user's own browser, ask before continuing. For a custom shell wrapper, open the "
    "managed browser explicitly before running it. Do not start or restart the relay manually.</browser_setup>"
)
