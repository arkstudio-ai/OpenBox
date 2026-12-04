"""Tool and feature sections of the unified base prompt (B1) and the on-demand browser section (B2).

docs/KERNEL_DSH_COMPARISON_20261128.md sections 20 and 21, B1 and B2. Each
built-in tool carries its own few lines here, and they appear only when the
tool is eligible: in the agent's static whitelist after permission
filtering, never one step's narrowing, so the text is stable across steps.
A section names only tools in its own requirement, so every tool the prompt
mentions is one the model can see or fetch (the A2 rule).

Product tools (light_*, video_*, memory_*) are not described here; their
packages register prompt sections (agent/extensions.py).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

ToolSet = frozenset[str]


@dataclass(frozen=True, slots=True)
class ToolSection:
    """A few lines about one tool or feature, rendered only when ``applies(tools)``."""

    name: str
    applies: Callable[[ToolSet], bool]
    render: Callable[[ToolSet], str]


def _needs(*tool_ids: str) -> Callable[[ToolSet], bool]:
    required = frozenset(tool_ids)
    return lambda tools: required <= tools


def _any_of(*tool_ids: str) -> Callable[[ToolSet], bool]:
    candidates = frozenset(tool_ids)
    return lambda tools: bool(candidates & tools)


def _fixed(text: str) -> Callable[[ToolSet], str]:
    return lambda _tools: text


# --- files and shell ----------------------------------------------------------

_FILE_TOOLS = (
    ("read", "`read` instead of cat/head/tail"),
    ("edit", "`edit` instead of sed/awk"),
    ("write", "`write` instead of echo redirection or heredocs"),
    ("glob", "`glob` to find files by name"),
    ("grep", "`grep` to search file contents"),
)


def _files(tools: ToolSet) -> str:
    uses = [text for tool_id, text in _FILE_TOOLS if tool_id in tools]
    lines = []
    if uses:
        lines.append("- Use the dedicated file tools rather than shell commands: " + ", ".join(uses) + ".")
    if "bash" in tools:
        lines.append("- Use `bash` for real system commands: builds, tests, scripts, packages and version control.")
    return "\n".join(lines)


# --- web and browser (B2) -----------------------------------------------------

def _web(tools: ToolSet) -> str:
    if {"web_search", "web_fetch"} <= tools:
        return ("- Use `web_search` to find current facts, documentation and pages, and `web_fetch` to read a known "
                "URL, including any the user gives you. Do not write a scraper for what they already do.")
    if "web_search" in tools:
        return "- Use `web_search` to find current facts, documentation and pages instead of writing a scraper."
    return "- Use `web_fetch` to read a known URL, including any the user gives you, instead of writing a scraper."


#: The routes into a web page: the combined action tool (with the shell and
#: image tools it needs), the dev-browser Skill (run through the shell), and
#: the desktop, where a page and its challenges can show up on screen.
def browser_routes(tools: ToolSet) -> tuple[bool, bool, bool]:
    """(browser_action usable, dev-browser Skill usable, computer usable)."""
    return ({"browser_action", "bash", "view_image"} <= tools, {"skill", "bash"} <= tools, "computer" in tools)


def has_browser_tools(tools: ToolSet) -> bool:
    """Whether any eligible tool can drive or show a web page."""
    return any(browser_routes(tools))


def browser_section(tools: ToolSet) -> str:
    """B2: the short browser section; "" when no browser-driving tool is eligible.

    The setup, the two browsers, stuck browser dialogs and recovery are in
    the dev-browser Skill (container/dev-browser/SKILL.md). The captcha
    hand-off stays here: it is a boundary, and a page can be reached through
    ``browser_action`` or the desktop without the Skill ever being loaded.
    """
    action, skill, computer = browser_routes(tools)
    if not (action or skill or computer):
        return ""
    lines = ["# Browser"]
    if action or skill:
        if action and skill:
            route = ('use `browser_action`, or load `skill("dev-browser")`, which explains setup, the two browsers '
                     "it can drive (cloud desktop Chrome or the connected personal Chrome profile), stuck "
                     "dialogs and recovery")
        elif action:
            route = "use `browser_action`"
        else:
            route = ('load `skill("dev-browser")`, which explains setup, the two browsers it can drive (the cloud '
                     "desktop's Chrome or the connected personal Chrome profile), stuck dialogs and recovery")
        lines.append("- For anything inside a web page (clicking, filling forms, logging in, pages that need "
                     f"JavaScript), {route}. "
                     + ("Do not click a page by screenshot coordinates with `computer`, and do not launch a browser "
                        "of your own." if computer else "Do not launch a browser of your own."))
        if action:
            lines.append('- For a screenshot of one named browser tab, call `browser_action` with its page name '
                         'and an empty script. A desktop screenshot includes other windows and apps.')
        if skill:
            lines.append("- Cloud and personal Chrome profiles have separate login sessions. Check the effective "
                         "browser for account-dependent work; ask before switching profiles or requesting a login.")
    if computer:
        lines.append('- No browser open? Call `computer` with action "open_browser"; never hunt for a browser icon.')
    lines.append(browser_challenge(tools))
    return "\n".join(lines)


def browser_challenge(tools: ToolSet) -> str:
    challenge = ("- A site that challenges automation (a slider or puzzle, an image, SMS or email code, 安全验证 / "
                 '环境异常 / 访问过于频繁, "verify you are human") is the user\'s to pass. Do not drag, guess, '
                 "switch user agents, clear cookies or reload in a loop: reload once at most to confirm it, then ")
    if "desktop_takeover" in tools:
        reveal = " (reveal it with `capability_search` if it is not in your tool list)" if "capability_search" in tools else ""
        challenge += (f"call `desktop_takeover`{reveal} so the user can finish it, and continue on the same page "
                      "once it returns.")
    else:
        challenge += "ask the user to complete it themselves, and continue only after they say it is done."
    return challenge + " Say in your final answer that the user completed that step."


def on_demand_internet_and_browser(tools: ToolSet) -> str:
    """B2 for the per-family prompts: the replacement of their ``# Internet Research & Browser Use`` block."""
    blocks = []
    if {"web_search", "web_fetch"} & tools:
        blocks.append("# Internet research\n" + _web(tools))
    browser = browser_section(tools)
    if browser:
        blocks.append(browser)
    return "\n\n".join(blocks)


# --- the built-in sections, in prompt order ------------------------------------

#: Ordered; a section that does not apply adds nothing. The web and browser
#: sections are composed by ``render_tool_sections`` because B2 decides them.
BUILTIN_TOOL_SECTIONS: tuple[ToolSection, ...] = (
    ToolSection("files", _any_of("read", "edit", "write", "glob", "grep", "bash"), _files),
    ToolSection("skills", _needs("skill"), _fixed(
        "- Skills hold the procedures for specialised work. When a task matches a skill, load it with `skill` "
        "before you start, and follow it.")),
    ToolSection("delegation", _needs("task"), _fixed(
        "- Delegate broad exploration and independent sub-jobs to `task` to keep your own context small; start "
        "independent ones together.")),
    ToolSection("task_list", _needs("todo_write"), _fixed(
        "- For genuinely complex multi-step work, keep a task list with `todo_write`: mark an item in progress "
        "when you start it and completed as soon as it is done, and leave none in progress at the end. Skip it "
        "for simple requests.")),
    ToolSection("questions", _needs("question"), _fixed(
        "- When you need a decision or missing information from the user, ask with `question`: one focused "
        "question, with options where possible, after the work that does not depend on the answer.")),
    ToolSection("scheduling", _needs("cron"), _fixed(
        "- For reminders and scheduled or recurring work, use `cron`; do not write crontab entries, systemd "
        "timers or polling scripts.")),
    ToolSection("web", _any_of("web_search", "web_fetch"), _web),
    ToolSection("desktop", _needs("computer"), _fixed(
        "- Use `computer` for what lives outside a web page: native desktop apps, OS dialogs, the file manager. "
        "Do not drive the desktop with xdotool or screenshots through the shell.")),
)

TOOLS_HEADER = "# Using your tools"


def render_tool_sections(
    tools: ToolSet, *, browser_on_demand: bool, legacy_browser: Callable[[ToolSet], str],
    browser_tools: ToolSet | None = None,
) -> str:
    """The tool part of the unified base prompt for the eligible ``tools``.

    With ``browser_on_demand`` (B2) the web bullet and the short browser
    section are used; without it the original browser manual, gated on the
    eligible tools by ``legacy_browser`` (A2's ``_internet_and_browser``),
    takes the place of both, as in the per-family prompts.
    """
    bullets = []
    for section in BUILTIN_TOOL_SECTIONS:
        if section.name == "web" and not browser_on_demand:
            continue
        if section.applies(tools):
            text = section.render(tools)
            if text:
                bullets.append(text)
    blocks = [TOOLS_HEADER + "\n" + "\n".join(bullets)] if bullets else []
    routes = tools if browser_tools is None else browser_tools
    browser = browser_section(routes) if browser_on_demand else (
        legacy_browser(routes) if has_browser_tools(routes) or {"web_search", "web_fetch"} & routes else "")
    if browser:
        blocks.append(browser)
    return "\n\n".join(blocks)
