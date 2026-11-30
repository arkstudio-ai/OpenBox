"""The product form's persona for the unified base prompt (B1, switch ``unified_base_prompt``).

docs/KERNEL_DSH_COMPARISON_20261128.md sections 20 and 21, B1: the base
prompt (agent/prompts/base.py) says only who OpenBox is and how it works;
who the user is and what they come for depends on the product form, and is
configured here, per form, not per model family:

- ``creation``: merchant creation. The account is in Light mode
  (light/mode.py ``ui_mode``), the guided home for small shop owners.
- ``pro``: the professional workspace (专业), including software work, which
  carries the coding rules the base prompt no longer has. The rules every
  form needs (commits, reverts, scope, security) are in the base prompt.
  It is also the fallback when the account's interface mode cannot be read.
- the personal assistant is the third form; its prompt is assembled by the
  assistant package (assistant/runtime.py ``ASSISTANT_PROMPT``) and never
  reaches plugin sections, so nothing is added for it here.

The section is registered by ``LightPromptPlugin`` (main.py). It renders for
the build and plan agents only while the switch is on, so with the switch
off the prompt is unchanged; the guided steps, entry and form text keep
coming from ``light.prompt.light_mode_fragment``.
"""
from __future__ import annotations

from core.config import agent_tuning_enabled
from core.log import create_logger

log = create_logger("light.persona")

#: Agents whose prompt is the unified base prompt.
PROMPT_AGENTS = frozenset({"build", "plan"})
#: Session kinds a person (or their schedule) works in; the assistant's own
#: session never renders plugin sections.
SESSION_KINDS = frozenset({"normal", "cron"})

CREATION = (
    "产品形态：商家创作。你在 OpenBox 里替小店老板做营销内容和店铺的日常运营：短视频、海报、菜单、团购图文和发布。"
    "对方不是技术人员，要的是拿来就能用的成品；按常识能替对方定的细节就定好，并用平常话说明。"
)
PRO = (
    "Product form: professional workspace. The user works with you directly on research, documents and "
    "spreadsheets, data, media, websites and software, and expects the thoroughness of a capable colleague.\n"
    "For software work: read the relevant code before you change it and follow the project's conventions; check "
    "that a library is already in use before you rely on it; keep changes focused and run the tests or checks that "
    "cover them; reference code as `path:line`."
)
PERSONAS = {"creation": CREATION, "pro": PRO}


async def product_form(user_id: str | None) -> str:
    """``creation`` for an account in Light mode, else ``pro``.

    The interface mode is a preference row read on every prompt build. When
    that read fails the form is ``pro``, the default for an account without
    one: a prompt without any persona is worse than the general one, and
    ``render_prompt_sections`` would otherwise drop the section with a warning.
    """
    if not user_id:
        return "pro"
    from light.mode import ui_mode
    try:
        mode = await ui_mode(user_id)
    except Exception as exc:
        log.warning("persona: interface mode unreadable, using the professional persona error_type=%s",
                    type(exc).__name__)
        return "pro"
    return "creation" if mode == "light" else "pro"


class ProductPersona:
    """``agent.extensions.PromptSection``: the persona of the session's product form."""

    name = "light.persona"
    # After the kernel's static parts and the account identity, before
    # memory (400) and the project brief: stable for the whole session.
    order = 10

    async def render(self, request) -> str | None:
        if request.agent_name not in PROMPT_AGENTS or request.session_kind not in SESSION_KINDS:
            return None
        try:
            enabled = agent_tuning_enabled("unified_base_prompt", request.workspace_id or None)
        except AttributeError:  # a stand-in config without agent_tuning keeps the switch off
            enabled = False
        if not enabled:
            return None
        from agent.subagent_authority import current_frozen_subagent_agent
        frozen = current_frozen_subagent_agent(request.agent_name)
        if frozen is not None and frozen.prompt:
            return None  # a Task preset carries its own accepted prompt and persona overlay
        return PERSONAS[await product_form(request.user_id)]


class LightPromptPlugin:
    """Registers the Light persona, example picker and guided production tools."""

    name = "light.prompt"

    def register(self, registry) -> None:
        from light.tool_catalog import LightToolCatalog
        from light.tools.example_pick import CARD
        registry.add_card_kind(CARD)
        registry.add_tool_catalog(LightToolCatalog())
        registry.add_prompt_section(ProductPersona())
