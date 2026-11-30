"""Prompt structure, round 2: B1 (unified_base_prompt), B2 (browser_prompt_on_demand), B6 (stable_prompt_prefix).

docs/KERNEL_DSH_COMPARISON_20261128.md sections 4, 20 and 21;
4bb0d546:docs/kernel-refactor/prompt-structure.md. With every switch off the prompts
are byte-identical (also checked by test_agent_tuning_prompts.py and
tests/replay); these tests check that each switch's on-state is sensible.
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import core.config as config_mod
from agent import extensions as ext
from agent.agent import AGENTS, AgentDef, get_agent
from agent.llm import build_litellm_messages
from agent.prompt_visibility import build_tool_visibility_fragment
from agent.prompts import base as B
from agent.prompts import layout as L
from agent.prompts import sections as SEC
from agent.prompts import system as S
from agent.tool_resolution import strip_denied
from core.config import AgentTuningConfig, OpenBoxConfig
from light import persona
from tests.unit.test_agent_tuning_prompts import FAMILY_MODEL, MODELS, referenced_tools
from tool import registry

MODEL = "openai/qwen3.8-max"


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        cfg = OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields))
        monkeypatch.setattr(config_mod, "_config", cfg)
        return cfg

    install()
    return install


@pytest.fixture
def builtins(monkeypatch):
    monkeypatch.setattr(registry, "_tools", {})
    registry.register_builtin_tools(load_custom=False)
    return registry


@pytest.fixture
def eligible(builtins):
    def for_agent(name):
        agent = AGENTS[name]
        return frozenset(strip_denied(builtins.get_tools_for_agent(agent.tools), [], agent))

    return {name: for_agent(name) for name in ("build", "plan")}


@pytest.fixture
def offline_prompt(monkeypatch):
    """_build_system_prompt without instruction files, account settings or the database."""
    monkeypatch.setattr("session.instruction.instruction_system_with_config", AsyncMock(return_value=[]))
    monkeypatch.setattr("assistant.profile.settings_section", AsyncMock(return_value=""))
    monkeypatch.setattr("assistant.profile.user_section", AsyncMock(return_value=""))
    monkeypatch.setattr("light.prompt.assistant_section", AsyncMock(return_value="界面模式：专业。"))

    def ui(mode):
        monkeypatch.setattr("light.mode.ui_mode", AsyncMock(return_value=mode))

    return ui


async def _system(agent: str, *, tools=None, kind="normal", user_id="user_1", workspace_id="ws_1") -> list[str]:
    from agent.loop import _build_system_prompt
    from assistant.plugin import AssistantPlugin
    # The assistant plugin owns the assistant agent and its prompt (assistant/session_kind.py).
    with ext.use(ext.KernelExtensions().add(AssistantPlugin()).add(persona.LightPromptPlugin())):
        return await _build_system_prompt(get_agent(agent), MODEL, user_id=user_id, workspace_id=workspace_id,
                                          session_kind=kind, prompt_tool_ids=tools)


# --- B1: one base prompt -----------------------------------------------------

def test_unified_prompt_is_the_same_for_every_model_family(tuning, eligible):
    tuning(unified_base_prompt=True)
    for tools in (eligible["build"], eligible["plan"], None):
        texts = {S.get_system_prompt(model, workspace_id="ws", tool_ids=tools) for model in MODELS}
        assert len(texts) == 1
        assert next(iter(texts)).startswith(B.BASE_PROMPT)


def test_unified_prompt_drops_the_coding_persona_and_the_command_line_rules(tuning, eligible):
    tuning(unified_base_prompt=True, browser_prompt_on_demand=True)
    text = S.get_system_prompt(MODEL, tool_ids=eligible["build"])
    for gone in ("AI coding agent", "best coding agent", "software engineering tasks", "fewer than 4 lines",
                 "Minimize output tokens", "Use exactly one tool per assistant message", "Never use relative paths",
                 "## Verbosity Examples", "DO NOT ADD ***ANY*** COMMENTS", "file_path:line_number"):
        assert gone not in text, gone
    for kept in ("Confirmations that a tool or skill requires", "never guess one", "Never expose, log or commit secrets",
                 "Refuse to write or explain code meant for malicious use", "relative to the working directory"):
        assert kept in text, kept


#: Rules each family variant had in some form and the unified prompt must keep for every
#: persona (the 2026-11-29 review rendered the six families, switch off vs on): narration
#: before tool calls and commands, scope, asking only without a safe default, asking before
#: destructive, production, billing or security changes, security practice and review,
#: and no commit, amend, push or revert unless asked.
SHARED_RULES = (
    "Before you call tools or run a command, tell the user in one short sentence what you are about to do and why",
    "cannot safely pick a reasonable default",
    "do not surprise the user with large changes they did not ask for",
    "Do not run destructive or irreversible commands, touch production systems, or change billing or security "
    "settings unless the user asked for that operation; when you cannot tell whether they did, ask first.",
    "Follow security best practices in what you build",
    "check your changes for security problems before you deliver them",
    "Never commit, amend or push unless the user asks, and do not revert changes unless asked",
)


@pytest.mark.parametrize("family", sorted(FAMILY_MODEL))
@pytest.mark.parametrize("on_demand", [False, True])
def test_unified_prompt_keeps_the_rules_every_family_shared(eligible, family, on_demand):
    for agent in ("build", "plan"):
        text = S.compose_system_prompt(FAMILY_MODEL[family], unified=True, browser_on_demand=on_demand,
                                       tool_ids=eligible[agent])
        for rule in SHARED_RULES:
            assert rule in text, (family, agent, rule)


async def test_every_persona_gets_the_shared_rules(tuning, offline_prompt, eligible):
    """The commit and revert rules were only in the professional persona: Light accounts had none."""
    tuning(unified_base_prompt=True)
    for mode, wanted in (("light", persona.CREATION), ("pro", persona.PRO)):
        offline_prompt(mode)
        parts = await _system("build", tools=eligible["build"])
        assert wanted in parts
        text = "\n\n".join(parts)
        for rule in SHARED_RULES:
            assert rule in text, (mode, rule)
    assert "never commit" not in persona.PRO.lower()  # said once, in the base prompt


async def test_persona_falls_back_to_the_professional_one_when_the_mode_cannot_be_read(
        tuning, offline_prompt, eligible, monkeypatch):
    tuning(unified_base_prompt=True)
    offline_prompt("light")
    monkeypatch.setattr("light.mode.ui_mode", AsyncMock(side_effect=RuntimeError("preference row unreadable")))
    parts = await _system("build", tools=eligible["build"])
    assert parts.count(persona.PRO) == 1 and persona.CREATION not in parts
    section = persona.ProductPersona()
    request = ext.PromptRequest(agent_name="build", model_id=MODEL, user_id="user_1", session_kind="normal")
    assert await section.render(request) == persona.PRO


def test_unified_prompt_keeps_the_validated_one_tool_patch(tuning, monkeypatch):
    tuning(unified_base_prompt=True)
    monkeypatch.setattr(S, "ONE_TOOL_PER_MESSAGE_MODELS", ("kimi",))
    kept = S.get_system_prompt("moonshot/kimi-k2")
    assert B.ONE_TOOL_LINE in kept and B.PARALLEL_LINE not in kept
    assert B.PARALLEL_LINE in S.get_system_prompt(MODEL)


def test_unified_prompt_ignores_the_family_switches(tuning, eligible):
    tuning(unified_base_prompt=True)
    plain = S.get_system_prompt(MODEL, tool_ids=eligible["build"])
    tuning(unified_base_prompt=True, relaxed_prompt=True, consistent_prompt_rules=True)
    assert S.get_system_prompt(MODEL, tool_ids=eligible["build"]) == plain


@pytest.mark.parametrize("agent", ["build", "plan"])
@pytest.mark.parametrize("on_demand", [False, True])
def test_every_tool_the_unified_prompt_names_is_eligible(builtins, eligible, agent, on_demand):
    text = S.compose_system_prompt(MODEL, unified=True, browser_on_demand=on_demand, tool_ids=eligible[agent])
    assert referenced_tools(text, set(builtins._tools)) <= eligible[agent]


SECTION_MARKERS = {
    "skills": ("skill", "load it with `skill`"),
    "delegation": ("task", "`task` to keep your own context small"),
    "task_list": ("todo_write", "keep a task list with `todo_write`"),
    "questions": ("question", "ask with `question`"),
    "scheduling": ("cron", "use `cron`"),
    "desktop": ("computer", "Use `computer` for what lives outside a web page"),
}


@pytest.mark.parametrize("section", sorted(SECTION_MARKERS))
def test_a_tool_section_appears_only_when_its_tool_is_eligible(builtins, eligible, section):
    tool_id, marker = SECTION_MARKERS[section]
    with_tool = S.compose_system_prompt(MODEL, unified=True, browser_on_demand=True, tool_ids=eligible["build"])
    without = S.compose_system_prompt(MODEL, unified=True, browser_on_demand=True,
                                      tool_ids=eligible["build"] - {tool_id})
    assert marker in with_tool
    assert marker not in without
    assert referenced_tools(without, set(builtins._tools)) <= eligible["build"] - {tool_id}


def test_file_tool_section_names_only_the_eligible_file_tools():
    text = SEC.render_tool_sections(frozenset({"read", "grep"}), browser_on_demand=True,
                                    legacy_browser=S._internet_and_browser)
    assert "`read` instead of cat" in text and "`grep` to search" in text
    assert "`edit`" not in text and "`bash`" not in text and "`write`" not in text
    assert S.compose_system_prompt(MODEL, unified=True, browser_on_demand=True, tool_ids=frozenset()) == B.BASE_PROMPT


async def test_persona_follows_the_product_form(tuning, offline_prompt, eligible):
    tuning(unified_base_prompt=True, browser_prompt_on_demand=True)
    offline_prompt("light")
    creation = await _system("build", tools=eligible["build"])
    offline_prompt("pro")
    pro = await _system("build", tools=eligible["build"])
    plan = await _system("plan", tools=eligible["plan"])
    for parts, wanted, other in ((creation, persona.CREATION, persona.PRO), (pro, persona.PRO, persona.CREATION),
                                 (plan, persona.PRO, persona.CREATION)):
        assert parts[0].startswith(B.BASE_PROMPT)  # the base prompt is the head, the persona a section after it
        assert parts.count(wanted) == 1 and other not in parts
        assert "AI coding agent" not in "\n\n".join(parts)
    # The base prompt is byte-identical across product forms, so it is a shared prefix.
    assert creation[0] == pro[0]


async def test_personal_assistant_keeps_its_own_prompt(tuning, offline_prompt):
    from assistant.runtime import ASSISTANT_PROMPT
    tuning(unified_base_prompt=True, browser_prompt_on_demand=True, stable_prompt_prefix=True)
    offline_prompt("light")
    parts = await _system("assistant", kind="assistant")
    text = "\n\n".join(parts)
    assert parts[0] == ASSISTANT_PROMPT and "personal assistant (个人助理)" in text
    assert B.BASE_PROMPT not in text and persona.CREATION not in text and persona.PRO not in text


async def test_no_persona_while_the_switch_is_off_or_for_other_agents(tuning, offline_prompt, eligible):
    offline_prompt("light")
    tuning(browser_prompt_on_demand=True, stable_prompt_prefix=True)
    off = "\n\n".join(await _system("build", tools=eligible["build"]))
    assert persona.CREATION not in off and persona.PRO not in off
    tuning(unified_base_prompt=True)
    explore = "\n\n".join(await _system("explore"))
    assert persona.CREATION not in explore and persona.PRO not in explore


async def test_a_task_preset_keeps_its_own_persona(tuning, offline_prompt, monkeypatch):
    tuning(unified_base_prompt=True)
    offline_prompt("pro")
    monkeypatch.setattr("agent.subagent_authority.current_frozen_subagent_agent",
                        lambda name: SimpleNamespace(prompt="Preset prompt."))
    section = persona.ProductPersona()
    request = ext.PromptRequest(agent_name="build", model_id=MODEL, user_id="user_1", session_kind="normal")
    assert await section.render(request) is None


async def test_switches_off_the_persona_plugin_changes_nothing(tuning, offline_prompt, eligible):
    from agent.loop import _build_system_prompt
    offline_prompt("light")
    with_plugin = await _system("build", tools=eligible["build"])
    with ext.use(ext.KernelExtensions()):
        without = await _build_system_prompt(get_agent("build"), MODEL, user_id="user_1", workspace_id="ws_1",
                                             session_kind="normal", prompt_tool_ids=eligible["build"])
    assert with_plugin == without
    assert with_plugin[0] == S.PROMPT_QWEN


def test_the_entry_point_registers_the_persona_section():
    import main
    registry = main._build_kernel_extensions(None)
    sections = [(section.name, section.order) for section in registry.prompt_sections]
    assert ("light.persona", 10) in sections
    assert persona.ProductPersona.order < ext.PROMPT_ORDER_PROJECT_BRIEF


# --- B2: the browser manual on demand ----------------------------------------

BROWSER_WORDS = ("dev-browser", "# Browser", "browser_action", "desktop_takeover", "open_browser",
                 "verify you are human", "Captcha", "captcha", "Which browser you are driving")


@pytest.mark.parametrize("unified", [False, True])
@pytest.mark.parametrize("family", sorted(FAMILY_MODEL))
def test_browser_manual_leaves_the_prompt(eligible, unified, family):
    text = S.compose_system_prompt(FAMILY_MODEL[family], unified=unified, browser_on_demand=True,
                                   tool_ids=eligible["build"])
    assert S._INTERNET_AND_BROWSER not in text
    assert "## Which browser you are driving" not in text and "remote-debugging port" not in text
    if family != "trinity" or unified:  # trinity never had the manual
        assert "# Browser" in text
        assert "call `desktop_takeover`" in text and "is the user's to pass" in text


@pytest.mark.parametrize("unified", [False, True])
@pytest.mark.parametrize("tools", ["plan", "web_only", "baseline", "none"])
def test_no_browser_text_without_a_browser_tool(eligible, unified, tools):
    tool_ids = {"plan": eligible["plan"], "web_only": S.PROMPT_BASELINE_TOOLS | {"web_search", "web_fetch"},
                "baseline": S.PROMPT_BASELINE_TOOLS, "none": frozenset()}[tools]
    assert not SEC.has_browser_tools(tool_ids)
    for family_model in FAMILY_MODEL.values():
        text = S.compose_system_prompt(family_model, unified=unified, browser_on_demand=True, tool_ids=tool_ids)
        for word in BROWSER_WORDS:
            assert word not in text, (family_model, word)


@pytest.mark.parametrize("family", sorted(FAMILY_MODEL))
@pytest.mark.parametrize("agent", ["build", "plan"])
def test_browser_on_demand_with_consistent_rules_names_only_eligible_tools(builtins, eligible, family, agent):
    text = S.compose_system_prompt(FAMILY_MODEL[family], relaxed=True, consistent=True, browser_on_demand=True,
                                   tool_ids=eligible[agent])
    assert referenced_tools(text, set(builtins._tools)) <= eligible[agent]
    assert S._INTERNET_AND_BROWSER not in text


def test_browser_section_routes_follow_the_eligible_tools():
    full = SEC.browser_section(frozenset({"browser_action", "bash", "view_image", "skill", "computer",
                                          "desktop_takeover", "capability_search"}))
    assert "use `browser_action`, or load `skill(\"dev-browser\")`" in full
    assert "reveal it with `capability_search`" in full and 'action "open_browser"' in full
    action_only = SEC.browser_section(frozenset({"browser_action", "bash", "view_image"}))
    assert "use `browser_action`." in action_only and "dev-browser" not in action_only
    assert "`computer`" not in action_only and "desktop_takeover" not in action_only
    assert "ask the user to complete it themselves" in action_only
    desktop_only = SEC.browser_section(frozenset({"computer", "desktop_takeover"}))
    assert "dev-browser" not in desktop_only and "browser_action" not in desktop_only
    assert "call `desktop_takeover` so the user can finish it" in desktop_only
    # browser_action without the shell and image tools it needs is not a route
    assert SEC.browser_section(frozenset({"browser_action"})) == ""


def test_browser_on_demand_saves_the_manual(eligible):
    for agent, saved in (("build", 2_500), ("plan", 3_500)):
        before = S.compose_system_prompt(MODEL, tool_ids=eligible[agent])
        after = S.compose_system_prompt(MODEL, browser_on_demand=True, tool_ids=eligible[agent])
        assert len(before) - len(after) >= saved, agent


def test_browser_switch_off_keeps_the_manual_in_the_unified_prompt(eligible):
    text = S.compose_system_prompt(MODEL, unified=True, tool_ids=eligible["build"])
    assert S._INTERNET_AND_BROWSER in text


def test_the_dev_browser_skill_carries_what_left_the_prompt():
    skill = (Path(__file__).resolve().parents[3] / "container" / "dev-browser" / "SKILL.md").read_text(encoding="utf-8")
    for topic in ('action: "open_browser"', "remote-debugging port", "hand off to `computer`",
                  "When a site challenges you (captcha / risk control): hand off to the user", "desktop_takeover",
                  "Two browsers, and why it matters", "not through\nscreenshots and coordinate clicks",
                  "stop and ask whether\nto connect their own browser"):
        assert topic in skill, topic


# --- B6: a byte-stable prefix across steps -------------------------------------

def _report_only(result_id: str) -> str:
    # The loop's report_only fragment (agent/loop.py), for two different bound results.
    return ("This turn is report_only for result_id=" + result_id + "; task_id=task_1. The input already contains "
            "the task facts and the task session's final reply. Report directly and concisely.")


def _guided_steps():
    from light import production_form as forms
    from light.prompt import output_language_line
    form = forms.initial_form("menu", "Bếp Nhà", "")
    form.update(template="bilingual_table")
    form["run"] = {"artwork_language": forms.artwork_language(form, "zh-CN")}
    first = SimpleNamespace(light_entry="menu", light_production=form, id="sess_1")
    saved = {**form, "revision": form["revision"] + 1, "dishes": [{"name": "Bánh mì", "price": "32.000 ₫"}]}
    second = SimpleNamespace(light_entry="menu", light_production=saved, id="sess_1")
    # light_mode_fragment(step_parts=...) keeps the language line and hands over the form part.
    return output_language_line("zh-CN"), (
        [forms.system_fragment(first), forms.turn_instruction(first, "prepare")],
        [forms.system_fragment(second), forms.turn_instruction(second, "render")],
    )


def _states():
    from assistant import review_repair, task_recovery
    language, guided = _guided_steps()
    return {
        "guided_production": ("build", [language], guided),
        "review_repair": ("build", [], ([], [review_repair.instruction("correct")])),
        "repair_exhausted": ("build", [], ([review_repair.instruction("correct")], [review_repair.instruction("reply")])),
        "task_recovery": ("build", [], (
            [task_recovery.instruction(SimpleNamespace(stopped=False, task_id="task_1"))],
            [task_recovery.instruction(SimpleNamespace(stopped=True, task_id="task_1"))])),
        "assistant_report": ("assistant", [], ([_report_only("result_1")], [_report_only("result_2")])),
        "sandbox_notice": ("build", [], (["Sandbox availability: the desktop is starting."], [])),
    }


HISTORY = [{"role": "user", "content": "做一份菜单"}]
STEP = [{"role": "assistant", "content": "", "tool_calls": [{"id": "call_1", "type": "function", "function": {
            "name": "read", "arguments": "{\"path\": \"menu.txt\"}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "Bánh mì 32.000 ₫"}]


async def _requests(state, *, enabled, eligible):
    agent, light_parts, (first, second) = _states()[state]
    stable = await _system(agent, tools=eligible["build"] if agent == "build" else None,
                           kind="assistant" if agent == "assistant" else "normal")
    tail = [build_tool_visibility_fragment(["read", "capability_search"], strategy="portable", deferred_count=3)]
    requests = []
    for history, fragments in ((HISTORY, first), (HISTORY + STEP, second)):
        layout = L.place_step_fragments([*stable, *light_parts], fragments, tail, enabled=enabled)
        requests.append((layout, build_litellm_messages(
            layout.system, L.with_step_context(list(history), layout.step_context), MODEL)))
    return requests


@pytest.mark.parametrize("state", sorted(_states()))
async def test_system_prompt_and_history_stay_byte_stable_across_steps(tuning, offline_prompt, eligible, state):
    tuning(unified_base_prompt=True, browser_prompt_on_demand=True, stable_prompt_prefix=True)
    offline_prompt("light")
    (first, sent_first), (second, sent_second) = await _requests(state, enabled=True, eligible=eligible)
    assert first.system == second.system
    assert sent_first[0] == sent_second[0] and sent_first[0]["role"] == "system"
    # Everything the first step sent, except its own platform context, is a prefix of the second step.
    head = sent_first[:-1] if first.step_context else sent_first
    assert sent_second[:len(head)] == head
    for layout, sent in ((first, sent_first), (second, sent_second)):
        if layout.step_context:
            assert sent[-1] == {"role": "user", "content": layout.step_context}
            assert layout.step_context.startswith(L.STEP_CONTEXT_OPEN)
            assert layout.step_context not in sent[0]["content"]
        else:
            assert sent[-1]["role"] != "user" or sent[-1]["content"] == HISTORY[-1]["content"]


@pytest.mark.parametrize("state", sorted(_states()))
async def test_without_the_switch_the_state_rewrites_the_system_prompt(tuning, offline_prompt, eligible, state):
    offline_prompt("light")
    (first, sent_first), (second, sent_second) = await _requests(state, enabled=False, eligible=eligible)
    assert first.step_context is None and second.step_context is None
    assert sent_first[0] != sent_second[0]  # the cache stops at the system message
    assert sent_second[1:len(HISTORY) + 1] == HISTORY


def test_switch_off_layout_is_todays_order():
    system, fragments, tail = ["base", "env"], ["guided", "", "repair"], ["visibility", "structured"]
    assert L.place_step_fragments(system, fragments, tail, enabled=False) == L.PromptLayout(
        ["base", "env", "guided", "", "repair", "visibility", "structured"], None)
    on = L.place_step_fragments(system, fragments, tail, enabled=True)
    # The block's rules go in front of the tail; the visibility fragment stays at -2/-1.
    assert on.system == ["base", "env", L.STEP_CONTEXT_RULES, "visibility", "structured"]
    assert on.step_context == "\n".join([L.STEP_CONTEXT_OPEN, L.STEP_CONTEXT_HEADER, "", "guided\n\nrepair",
                                         L.STEP_CONTEXT_CLOSE])


def test_layout_follows_the_switch_and_its_workspace_list(tuning):
    tuning(stable_prompt_prefix=True, workspaces=["ws_internal"])
    assert L.place_step_fragments(["a"], ["b"], workspace_id="ws_internal").system == ["a", L.STEP_CONTEXT_RULES]
    assert L.place_step_fragments(["a"], ["b"], workspace_id="ws_customer").system == ["a", "b"]


def test_step_context_message_needs_a_fragment_and_a_user_message():
    assert L.render_step_context(["", "  "]) == ""
    assert L.with_step_context(HISTORY, "") == HISTORY
    assistant_only = [{"role": "assistant", "content": "hi"}]
    assert L.with_step_context(assistant_only, "<platform_context>x</platform_context>") == assistant_only
    extended = L.with_step_context(HISTORY, "ctx")
    assert extended[:-1] == HISTORY and extended[-1] == {"role": "user", "content": "ctx"}


async def test_light_fragment_hands_the_guided_form_to_the_step_context(monkeypatch):
    from light import prompt as light_prompt
    from light import production_form as forms
    form = forms.initial_form("menu", "Bếp Nhà", "")
    session = SimpleNamespace(kind="normal", light_entry="menu", light_production=form, id="sess_1",
                              workspace_id="ws_1", light_example_id=None)
    monkeypatch.setattr(light_prompt, "ui_mode", AsyncMock(return_value="light"))
    monkeypatch.setattr("light.production_outputs.current_result_context", AsyncMock(return_value=""))
    whole = await light_prompt.light_mode_fragment("user_1", session, lang="zh-CN")
    parts: list[str] = []
    stable = await light_prompt.light_mode_fragment("user_1", session, lang="zh-CN", step_parts=parts)
    assert stable == light_prompt.output_language_line("zh-CN")
    assert parts == [forms.system_fragment(session)]
    assert whole == stable + "\n" + parts[0]


async def test_unified_system_prompt_is_identical_between_steps(tuning, offline_prompt, eligible):
    tuning(unified_base_prompt=True, browser_prompt_on_demand=True, stable_prompt_prefix=True,
           accepted_time_outside_system_prompt=True)
    offline_prompt("light")
    assert await _system("build", tools=eligible["build"]) == await _system("build", tools=eligible["build"])
