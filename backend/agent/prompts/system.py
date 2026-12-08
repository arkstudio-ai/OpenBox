"""The system prompt of the build and plan agents.

One model-agnostic base prompt (agent/prompts/base.py) with the tool
sections for the agent's eligible tools (agent/prompts/sections.py). It
replaced the six model-family prompts ported from opencode; the evaluation
that retired them is docs/KERNEL_DSH_COMPARISON_20261128.md sections 27.4 and
29.4. The full browser manual below is the section used while the short
on-demand text (``agent_tuning.browser_prompt_on_demand``) is off.
"""
from __future__ import annotations

from typing import Iterable

from agent.prompts.base import compose_base_prompt
from agent.prompts.sections import browser_challenge, has_browser_tools, on_demand_internet_and_browser

#: The agents whose prompt is this one (agent/agent.py); every other agent has its own.
BASE_PROMPT_AGENTS = frozenset({"build", "plan"})


_INTERNET_AND_BROWSER = """\
# Internet Research & Browser Use
- `web_search` — find information, look up docs, discover URLs. Best for: factual queries, finding pages, news.
- `web_fetch` — read a specific URL's content. Best for: reading docs, static pages, API references.
- `skill("dev-browser")` — control a real browser (click, fill forms, scrape JS-rendered pages, screenshots). Best for: login flows, dynamic SPAs, form submissions. Load this skill for full instructions.
- Choose the simplest tool first: `web_search` for discovery → `web_fetch` for reading → `skill("dev-browser")` only when interaction or JS rendering is required.

## Browser work goes through dev-browser, not the screen
For anything happening inside a web page, use `skill("dev-browser")` — never drive the
browser by taking screenshots and clicking coordinates with the `computer` tool. The
skill reads the page structure directly, so it costs an order of magnitude fewer tokens
and clicks the element you meant instead of a guessed pixel. Reach for `computer` only
for what lives outside the page: native desktop apps, OS dialogs, the file manager — or
as a fallback for something the page's structure genuinely cannot express, like a canvas
drawing.

One exception matters: a dialog the BROWSER draws — an app hand-off prompt, a file
picker, a print sheet — is not part of the page, so no script can dismiss it and the
run just hangs. When two script attempts in a row time out, take a screenshot with
`computer`, dismiss the dialog (Escape, or click its Cancel button), then go back to
dev-browser; the page kept its state. This works only when the browser is the cloud
desktop's own — see the skill for the details.

**No browser on the screen at all?** Call `computer` with `action: "open_browser"`
to open the managed browser explicitly. Do NOT go looking for a
browser icon in the dock, the launcher or an application menu. That search usually
fails, and when it succeeds it is worse: a Chrome started from its icon has no
remote-debugging port, so dev-browser cannot drive it and the real failure surfaces
several steps later, somewhere else. The user is free to close the browser at any
time; reopening it is one call, never a hunt.

## Which browser you are driving
dev-browser runs in one of two modes, and the user chooses in Settings:
- **local** (default) — Chrome on this cloud desktop, using the sessions signed into its profile.
- **remote** — the user's own Chrome, using the sessions signed into the connected profile.
Both `remote` and `auto` prefer the user's own browser and fall back to the cloud one when the extension
is not connected. Check the effective mode before account-dependent actions using the relay status command in the skill.

Use an authorized account already signed into the current profile. If a different profile
or a new login is needed, ask the user which browser to use before switching or signing in.

## Captcha / risk control: hand off to the user
Sites stop automation on purpose, and you are not allowed to fight that. Recognise it:
a slider or jigsaw to drag, "click the characters in order", an arithmetic or image
code to type, an SMS/email one-time code, a page saying 安全验证 / 环境异常 / 访问过于频繁
/ "verify you are human", a Cloudflare, GeeTest (极验), Aliyun (nc_) or Tencent
(tcaptcha) challenge frame, or the same action bouncing you back to a verification
page twice. `waitForPageLoad()` also reports a `challenge` field when it spots one.

Do NOT drag sliders, guess codes, click the challenge by coordinates with `computer`,
switch user agents, clear cookies, or reload in a loop. Reload the page at most once
to confirm the challenge is real, then call `desktop_takeover` (reveal it with
`capability_search` if it is not in your tool list). It suspends the run and shows the
user a card with a link that opens the cloud desktop with control switched on; when the
page is in the user's own browser the card tells them to finish it there. When the tool
returns, re-open the same dev-browser page and re-check its state before continuing,
and say in your final answer that the user completed that step."""


# ---------------------------------------------------------------------------
# The full browser section, cut to the eligible tools
# ---------------------------------------------------------------------------


def _replace_once(text: str, old: str, new: str) -> str:
    count = text.count(old)
    if count != 1:
        raise ValueError(f"prompt edit needs exactly one match, found {count}: {old[:70]!r}")
    return text.replace(old, new)



def _pieces(text: str, markers: tuple[str, ...]) -> tuple[str, ...]:
    """Split ``text`` in front of each marker; markers occur once, in order."""
    cuts = []
    for marker in markers:
        if text.count(marker) != 1:
            raise ValueError(f"prompt marker needs exactly one match: {marker[:70]!r}")
        cuts.append(text.index(marker))
    if cuts != sorted(cuts):
        raise ValueError("prompt markers are out of order")
    bounds = [0, *cuts, len(text)]
    return tuple(text[a:b] for a, b in zip(bounds, bounds[1:]))


#: Model-id substrings (lower case) whose base prompt says "use exactly one
#: tool per assistant message" instead of calling independent tools
#: together. Add one when that model is shown to emit malformed parallel
#: tool calls (section 21, risks).
ONE_TOOL_PER_MESSAGE_MODELS: tuple[str, ...] = ()


_IB_PIECES = _pieces(_INTERNET_AND_BROWSER, (
    "- `web_search` —",
    "- `web_fetch` —",
    '- `skill("dev-browser")` —',
    "- Choose the simplest tool first:",
    "\n## Browser work goes through dev-browser, not the screen\n",
    "\n**No browser on the screen at all?**",
    "\n## Which browser you are driving\n",
    "\n## Captcha / risk control: hand off to the user\n",
    "Do NOT drag sliders,",
))
_IB_FULL_TOOLS = frozenset({"web_search", "web_fetch", "skill", "computer", "desktop_takeover", "capability_search"})
_IB_CHALLENGE_FIELD = " `waitForPageLoad()` also reports a `challenge` field when it spots one."


def _captcha_action(tools: frozenset[str]) -> str:
    """The hand-off paragraph. The rule survives without the hand-off tool."""
    if {"computer", "desktop_takeover", "capability_search", "skill"} <= tools:
        return _IB_PIECES[9]
    pointer = " by coordinates with `computer`" if "computer" in tools else ""
    opening = (f"Do NOT drag sliders, guess codes, click the challenge{pointer}, switch user agents, clear "
               "cookies, or reload in a loop. Reload the page at most once to confirm the challenge is real, then ")
    if "desktop_takeover" not in tools:
        return opening + ("stop and ask the user to complete it themselves. Continue only after they say it "
                          "is done, and say in your final answer that the user completed that step.")
    reveal = " (reveal it with `capability_search` if it is not in your tool list)" if "capability_search" in tools else ""
    page = "the same dev-browser page" if "skill" in tools else "the same page"
    return opening + (f"call `desktop_takeover`{reveal}. It suspends the run and shows the user a card with a "
                      "link that opens the cloud desktop with control switched on; when the page is in the "
                      f"user's own browser the card tells them to finish it there. When the tool returns, "
                      f"re-open {page} and re-check its state before continuing, and say in your final answer "
                      "that the user completed that step.")


def _internet_and_browser(tools: frozenset[str]) -> str:
    if _IB_FULL_TOOLS <= tools:
        return _INTERNET_AND_BROWSER
    header, search, fetch, browser, choose, screen, no_browser, which, captcha, _action = _IB_PIECES
    body = [piece for piece, needs in (
        (search, {"web_search"}),
        (fetch, {"web_fetch"}),
        (browser, {"skill"}),
        (choose, {"web_search", "web_fetch", "skill"}),
        (screen, {"skill", "computer"}),
        (no_browser, {"skill", "computer"}),
        (which, {"skill"}),
    ) if needs <= tools]
    if "skill" not in tools:
        captcha = _replace_once(captcha, _IB_CHALLENGE_FIELD, "")
    return "".join([*([header] if body else []), *body, captcha, _captcha_action(tools)]).lstrip("\n")


#: Every tool a section of the base prompt or the on-demand browser text can
#: name: the eligible set assumed when the caller does not pass one, so the
#: text is then complete.
SECTION_TOOLS = frozenset({
    "bash", "read", "write", "edit", "glob", "grep", "skill", "task", "todo_write", "question", "cron",
    "web_search", "web_fetch", "computer", "browser_action", "view_image", "desktop_takeover", "capability_search",
})


def _keeps_one_tool(model_id: str) -> bool:
    return any(marker in model_id.lower() for marker in ONE_TOOL_PER_MESSAGE_MODELS)


def _browser_without_skill(tools: frozenset[str]) -> str:
    # Preserve independent browser/desktop routes and the human-verification rule.
    return on_demand_internet_and_browser(tools) if has_browser_tools(tools) else _internet_and_browser(tools)


def compose_system_prompt(
    model_id: str,
    *,
    tool_ids: frozenset[str] | None = None,
    browser_on_demand: bool = False,
    browser_skill_available: bool | None = None,
) -> str:
    """The base prompt for ``model_id`` and the agent's eligible tools.

    ``tool_ids`` is the agent's eligible tool set (visible or fetchable). It
    must come from the static whitelist after permission filtering, never
    from one step's narrowing, so the text stays stable across steps. When it
    is None every section tool is assumed. The runtime supplies
    ``browser_skill_available`` from the loader of the run's first step, before
    listing truncation, and keeps it for the run
    (``agent.tools.step_catalogue.TurnToolState.skills_for_prompt``).
    ``browser_on_demand`` (B2) swaps the browser manual for the short browser
    section.
    """
    tools = SECTION_TOOLS if tool_ids is None else frozenset(tool_ids)
    catalogue_note = ""
    use_catalogue = browser_on_demand and browser_skill_available is not None
    named_browser = browser_skill_available is not False and not use_catalogue
    if use_catalogue and {"skill", "bash"} <= tools:
        # The tool and Skill catalogues carry current availability. Keep the system
        # prefix reusable when a desktop reconnects or its workflow disappears.
        catalogue_note = ("\n\nFor browser work, consult the current Skill catalogue. If it lists a browser "
                          "workflow, load it with `skill` and follow its setup and profile instructions. "
                          "Ask before switching browser profiles or requesting a login.")
        if not has_browser_tools(tools - {"skill"}):
            catalogue_note += "\n" + browser_challenge(tools)
    # Generic Skill search/load stays eligible when this particular workflow is absent.
    browser_tools = tools - {"skill"} if not named_browser else tools
    return compose_base_prompt(
        tools,
        browser_tools=browser_tools,
        one_tool_per_message=_keeps_one_tool(model_id),
        browser_on_demand=browser_on_demand,
        legacy_browser=_browser_without_skill if not named_browser else _internet_and_browser,
    ) + catalogue_note


def get_system_prompt(
    model_id: str,
    *,
    workspace_id: str | None = None,
    tool_ids: Iterable[str] | None = None,
    model_invocable_skills: frozenset[str] | None = None,
) -> str:
    """The build and plan agents' system prompt; ``browser_prompt_on_demand`` (B2) is read for ``workspace_id``."""
    from core.config import agent_tuning_enabled

    return compose_system_prompt(
        model_id,
        tool_ids=None if tool_ids is None else frozenset(tool_ids),
        browser_skill_available=None if model_invocable_skills is None else "dev-browser" in model_invocable_skills,
        browser_on_demand=agent_tuning_enabled("browser_prompt_on_demand", workspace_id),
    )
