"""browser_mode: read or change which browser the agent drives.

The cloud desktop and the user's own Chrome have independent login sessions.
If the current profile lacks a required account, ask the user which browser
to use and save their preference here.
"""
from typing import Literal

from pydantic import BaseModel, Field

from core.log import create_logger
from session.browser_pref import (
    InvalidBrowserMode,
    get_browser_mode,
    relay_mode,
    set_browser_mode,
)
from tool.framework.tool import ToolResult, ToolContext, define_tool

log = create_logger("tool.browser_mode")

_DESCRIBE = {
    "auto": "prefer the user's own browser, fall back to the cloud desktop's when it is not connected",
    "local": "the cloud desktop's Chrome with its own login sessions (default)",
    "remote": "prefer the user's own Chrome via the extension, falling back to cloud Chrome if disconnected",
}


class BrowserModeArgs(BaseModel):
    action: Literal["get", "set"] = Field(
        default="get", description="Read the current setting, or change it"
    )
    mode: Literal["auto", "local", "remote"] | None = Field(
        default=None, description="Required for action=set"
    )


async def execute(args: BrowserModeArgs, ctx: ToolContext) -> ToolResult:
    from sandbox.browser import browser_status

    if args.action == "set":
        if not args.mode:
            return ToolResult(
                title="browser_mode: missing mode",
                output="action=set needs mode: auto, local or remote.",
                metadata={"error": "missing_mode"},
            )
        try:
            stored = await set_browser_mode(ctx.user_id, args.mode)
        except InvalidBrowserMode as e:
            return ToolResult(title="browser_mode: invalid", output=str(e), metadata={"error": "invalid_mode"})
        # The relay is restarted lazily on the next dev-browser use rather than
        # here: restarting it now would kill any page state the current task is
        # still holding.
        log.info(f"browser mode for {ctx.user_id} -> {stored}")
        return ToolResult(
            title=f"browser mode: {stored}",
            output=(
                f"Saved. The agent will use: {_DESCRIBE[stored]}. "
                "It takes effect the next time dev-browser starts; a relay already "
                "running keeps its current mode until then."
            ),
            metadata={"mode": stored},
        )

    mode = await get_browser_mode(ctx.user_id)
    live = " The effective browser is unknown."
    effective = None
    try:
        status = await browser_status(ctx.sandbox)
        relay = (status or {}).get("relay") or {}
        if relay:
            reported = relay.get("mode")
            effective = {"launch": "local", "local": "local", "extension": "extension"}.get(reported)
            if effective == "extension" and relay.get("extensionConnected") is False:
                effective = None
                live = " The personal browser extension is disconnected."
            elif effective:
                live = f" Effective browser is '{effective}'."
                if effective == "local" and status.get("presentation") == "headless":
                    live += " Headless cloud Chrome uses an isolated profile, separate from the graphical desktop's logins."
            else:
                live = " The relay did not report its effective mode."
        elif (status or {}).get("chrome"):
            live = " Cloud Chrome is up; the relay is not started yet."
        else:
            problem = ((status or {}).get("problems") or {}).get("chrome")
            if problem:
                live = f" Cloud Chrome is not reachable ({problem})."
    except Exception as e:
        log.info(f"browser status probe failed: {e}")

    return ToolResult(
        title=f"browser mode: {mode}",
        output=f"Setting is '{mode}' — {_DESCRIBE[mode]}.{live}",
        metadata={"mode": mode, "relay_mode": relay_mode(mode), "effective_mode": effective},
    )


BROWSER_MODE_DESCRIPTION = """\
Read or change which browser the dev-browser skill drives.

`local` (default) uses the cloud desktop Chrome profile and its login sessions.
`remote` uses the connected personal Chrome profile and its login sessions.
Both `remote` and `auto` fall back to the cloud desktop when the extension is disconnected.
Read the effective mode before using account-specific sessions.

Use `get` when a task's outcome depends on being logged in as the user. If the \
current browser cannot reach what the task needs, ask the user which they want \
(the `question` tool), then record their answer with `set` so the choice \
persists instead of being asked again next session. Do not change the mode \
without asking — it decides whose browser and whose accounts get used."""

browser_mode_tool = define_tool(
    "browser_mode",
    description=BROWSER_MODE_DESCRIPTION,
    parameters=BrowserModeArgs,
    execute=execute,
    sandbox_required=False,
)
