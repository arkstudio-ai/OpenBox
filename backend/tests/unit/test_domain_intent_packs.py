"""B3: intent packs declared by the domain packages (agent/intent_packs.py).

While agent_tuning.domain_intent_packs is off the planner keeps the kernel's
legacy table; on, it reads the packs the domain tool packs declare
(tool/domain_packs.py, video/tool_pack.py). Until the legacy table is deleted
with the switch, the two must route every request identically.
"""
import pytest
from pydantic import BaseModel, Field

import core.config as config_mod
from agent.extensions import KernelExtensions, use
from agent.intent_packs import IntentPack, IntentPackTable, IntentToolPack, registered_intent_packs
from agent.tool_exposure import (
    INTENT_PACKS,
    LEGACY_INTENT_TABLE,
    ExposureSignals,
    build_eligible_catalog,
    intent_table_for,
    portable_plan,
    route_explicit_intent_packs,
    route_intent_packs,
    route_product_state_packs,
)
from agent.tool_exposure_budget import apply_exposure_budget
from core.config import AgentTuningConfig, OpenBoxConfig
from tool.tool import ToolInfo, ToolResult


class _Args(BaseModel):
    query: str = Field(description="marker")


async def _execute(args, ctx):
    return ToolResult(title="ok", output="ok")


def _tool(tool_id: str, **kwargs) -> ToolInfo:
    return ToolInfo(id=tool_id, description=f"Use {tool_id}.", parameters=_Args, execute=_execute, **kwargs)


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        monkeypatch.setattr(config_mod, "_config", OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields)))

    return install


CORPUS = [
    "",
    "修复这个 Python 函数",
    "Please generate an image of a cat",
    "生成一张蓝色方块图片",
    "生成一段视频",
    "素材传好了，帮我剪",
    "就这么剪",
    "每天上午 9 点提醒我提交日报",
    "打开浏览器点击登录",
    "请优先找他本人公开发布的完整排盘教学，用原片中的示例逐步复算。请标明出处和时间点。",
    "看看 https://example.com/docs 的最新文档",
    "制定一个分阶段计划",
    "导出报告并下载",
    "帮我创建一个技能",
    "Create a SKILL for invoices",
    "只加载并总结 video-production skill，不要制作视频",
    "/video-production",
    "do not load a skill. Create a video",
    "做一个口播视频，然后导出并创建一个技能",
    "plan the browser research and share file",
]
SIGNALS = [
    ExposureSignals(),
    ExposureSignals(has_open_todos=True),
    ExposureSignals(has_active_video_production=True),
    ExposureSignals(has_active_video_job=True),
    ExposureSignals(browser_workflow_active=True),
    ExposureSignals(deliverable_asset_ids=("asset_1",)),
    ExposureSignals(attachment_kinds=("image",)),
    ExposureSignals(attachment_kinds=("VIDEO",)),
    ExposureSignals(urls=("https://example.com",)),
]


def _every_signal():
    for text in CORPUS:
        for base in SIGNALS:
            yield ExposureSignals(**{**base.__dict__, "user_task_text": text})


def test_the_domain_declarations_are_the_legacy_table():
    table = registered_intent_packs()
    assert table.names == tuple(INTENT_PACKS)
    assert {pack.name: pack.members for pack in table.packs} == dict(INTENT_PACKS)
    assert table.precedence_order == LEGACY_INTENT_TABLE.precedence_order
    assert table.builtin_only and not LEGACY_INTENT_TABLE.builtin_only
    for name, members in INTENT_PACKS.items():
        for tool_id in (*members, "unknown"):
            assert table.rank(tool_id, name) == LEGACY_INTENT_TABLE.rank(tool_id, name)
        assert table.precedence(name) == LEGACY_INTENT_TABLE.precedence(name)


def test_the_domain_declarations_route_like_the_legacy_table():
    domain = registered_intent_packs()
    for signals in _every_signal():
        assert route_explicit_intent_packs(signals, domain) == route_explicit_intent_packs(signals), signals
        assert route_product_state_packs(signals, domain) == route_product_state_packs(signals), signals
        assert route_intent_packs(signals, domain) == route_intent_packs(signals), signals


def _build_catalog(monkeypatch):
    from agent.agent import AGENTS
    from tool import registry

    monkeypatch.setattr(registry, "_tools", {})
    registry.register_builtin_tools(load_custom=False)
    return build_eligible_catalog(registry.get_tools_for_agent(AGENTS["build"].tools))


def test_portable_plans_and_budgets_match_with_the_switch_on(monkeypatch, tuning):
    catalog = _build_catalog(monkeypatch)
    plans = {}
    for switch in (False, True):
        tuning(domain_intent_packs=switch)
        plans[switch] = []
        for signals in _every_signal():
            plan = portable_plan(catalog, agent_name="build", editor_id="edit", signals=signals)
            budget = apply_exposure_budget(catalog, plan)
            plans[switch].append((plan.direct_ids, dict(plan.reasons), budget.plan.direct_ids,
                                  dict(budget.deferred_reasons), budget.visible_chars))
    assert plans[True] == plans[False]


def test_switch_off_keeps_the_legacy_table_and_plain_plans(tuning):
    tuning()
    assert intent_table_for(ExposureSignals(workspace_id="ws")) is LEGACY_INTENT_TABLE
    catalog = build_eligible_catalog({"cron": _tool("cron")})
    plan = portable_plan(catalog, agent_name="build", signals=ExposureSignals(user_task_text="每天提醒我"))
    assert plan.reasons["cron"] == "intent:automation"
    assert plan.pack_table is None


def _custom_registry(*packs):
    return KernelExtensions(tool_packs=tuple(packs))


def test_workspace_list_selects_the_domain_table_per_workspace(tuning):
    pack = IntentPack("custom", ("cron",), when_requested=lambda request: "xyzzy" in request.text)
    tuning(domain_intent_packs=True, workspaces=["ws_internal"])
    catalog = build_eligible_catalog({"cron": _tool("cron")})
    with use(_custom_registry(IntentToolPack("custom", pack))):
        inside = portable_plan(catalog, agent_name="build",
                               signals=ExposureSignals(user_task_text="xyzzy", workspace_id="ws_internal"))
        outside = portable_plan(catalog, agent_name="build",
                                signals=ExposureSignals(user_task_text="xyzzy", workspace_id="ws_customer"))
    assert inside.reasons.get("cron") == "intent:custom"
    assert inside.pack_table is not None and inside.pack_table.names == ("custom",)
    assert "cron" not in outside.direct_ids


def test_domain_table_preloads_only_platform_builtins(tuning):
    tuning(domain_intent_packs=True)
    pack = IntentPack("mixed", ("cron", "custom_tool", "mcp_remote"), when_requested=lambda request: True)
    tools = {
        "cron": _tool("cron"),
        "custom_tool": _tool("custom_tool", source="custom"),
        "mcp_remote": _tool("mcp_remote", source="mcp", plane="sandbox"),
    }
    catalog = build_eligible_catalog(tools)
    with use(_custom_registry(IntentToolPack("mixed", pack))):
        plan = portable_plan(catalog, agent_name="build", signals=ExposureSignals(user_task_text="anything"))
    assert plan.reasons.get("cron") == "intent:mixed"
    assert "custom_tool" not in plan.direct_ids
    assert "mcp_remote" not in plan.direct_ids
    assert catalog.entries["mcp_remote"].pack is None


def test_product_state_pins_a_domain_pack(tuning):
    tuning(domain_intent_packs=True)
    catalog = build_eligible_catalog({"video_generate": _tool("video_generate"), "share_file": _tool("share_file")})
    plan = portable_plan(catalog, agent_name="build", signals=ExposureSignals(has_active_video_job=True))
    assert plan.reasons["video_generate"] == "product:video"
    assert plan.reasons["share_file"] == "product:video"
    budget = apply_exposure_budget(catalog, plan)
    assert {"video_generate", "share_file"} <= set(budget.plan.direct_ids)


def test_without_an_installed_registry_nothing_is_preloaded(tuning):
    tuning(domain_intent_packs=True)
    catalog = build_eligible_catalog({"cron": _tool("cron"), "capability_search": _tool("capability_search")})
    with use(KernelExtensions()):
        assert registered_intent_packs().packs == ()
        plan = portable_plan(catalog, agent_name="build", signals=ExposureSignals(user_task_text="每天提醒我"))
    assert "cron" in plan.deferred_ids
    assert plan.discovery_ids == ("cron",)


class _BrokenDeclaration(IntentToolPack):
    def intent_packs(self):
        raise RuntimeError("declaration failed")


def test_a_failing_declaration_or_trigger_preloads_nothing_of_its_own():
    def broken_trigger(request):
        raise ValueError("trigger failed")

    healthy = IntentPack("healthy", ("cron",), when_requested=lambda request: True)
    noisy = IntentPack("noisy", ("web_search",), when_requested=broken_trigger)
    with use(_custom_registry(_BrokenDeclaration("broken"), IntentToolPack("ok", healthy, noisy))):
        table = registered_intent_packs()
    assert table.names == ("healthy", "noisy")
    assert route_explicit_intent_packs(ExposureSignals(user_task_text="x"), table) == ("healthy",)


def test_table_order_attributes_shared_tools_to_the_later_pack_and_precedence_ranks_budget():
    early = IntentPack("early", ("shared", "a"), when_requested=lambda request: True, order=10)
    late = IntentPack("late", ("b", "shared"), when_requested=lambda request: True, order=20, precedence=0)
    table = IntentPackTable.of([late, early])
    assert table.names == ("early", "late")
    assert table.precedence_order == ("late", "early")
    assert table.rank("shared", "late") == 1 and table.rank("missing", "late") == 2
    assert table.precedence("unknown") == 2


def test_duplicate_and_malformed_packs_are_rejected():
    with pytest.raises(ValueError):
        IntentPack("Bad Name", ("cron",))
    with pytest.raises(ValueError):
        IntentPack("empty", ())
    with pytest.raises(ValueError):
        IntentPack("twice", ("cron", "cron"))
    first = IntentPack("same", ("cron",))
    table = IntentPackTable.of([first, IntentPack("same", ("web_search",))])
    assert table.members("same") == ("cron",)


async def test_collected_signals_carry_the_workspace_only_for_the_switch(monkeypatch):
    from agent import exposure_signals

    async def false(*args):
        return False

    async def no_assets(*args):
        return ()

    monkeypatch.setattr(exposure_signals, "_has_open_todos", false)
    monkeypatch.setattr(exposure_signals, "_has_video_state", false)
    monkeypatch.setattr(exposure_signals, "_deliverable_asset_ids", no_assets)
    signals = await exposure_signals.collect_exposure_signals(
        [], session_id="s1", user_id="u1", workspace_id="ws_internal")
    assert signals.workspace_id == "ws_internal"
    assert signals == ExposureSignals(workspace_id="ws_internal")
    assert (await exposure_signals.collect_exposure_signals([], session_id="s1", user_id="u1")).workspace_id == ""


def test_domain_tool_packs_add_no_tools_and_never_refuse():
    import asyncio

    from tool.domain_packs import general_tool_packs

    for pack in general_tool_packs():
        assert pack.tools() == {}
        assert pack.admit({"x": 1}, user_id="u") == {"x": 1}
        assert asyncio.run(pack.before_call("cron", {}, None)) is None
