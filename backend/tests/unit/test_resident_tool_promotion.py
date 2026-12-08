"""B4: keep the most-used deferred built-ins resident while the budget allows.

agent_tuning.resident_tool_promotion. Candidates are declared by the tool packs
(tool/domain_packs.py); the budgeter keeps them only while the resident
definitions, the A3 listing and the promoted tools fit resident_hard_chars,
after every other selection, and never past the active hard gate.
"""
import pytest
from pydantic import BaseModel, Field

import core.config as config_mod
from agent.extensions import KernelExtensions, use
from agent.tools.intent_packs import IntentToolPack, ResidentCandidate, registered_resident_candidates
from agent.tools.exposure import ExposureSignals, build_eligible_catalog, portable_plan
from agent.tools.exposure_budget import ExposureBudgets, apply_exposure_budget
from core.config import AgentTuningConfig, OpenBoxConfig
from tool.tool import ToolInfo, ToolResult


class _Args(BaseModel):
    query: str = Field(description="marker")


async def _execute(args, ctx):
    return ToolResult(title="ok", output="ok")


def _tool(tool_id: str, *, padding: int = 0, **kwargs) -> ToolInfo:
    return ToolInfo(id=tool_id, description=f"Use {tool_id}." + "x" * padding, parameters=_Args,
                    execute=_execute, **kwargs)


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        monkeypatch.setattr(config_mod, "_config", OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields)))

    return install


def _registry(*candidates):
    return KernelExtensions(tool_packs=(IntentToolPack("test", resident=tuple(candidates)),))


def _catalog(**padding):
    tools = {"capability_search": _tool("capability_search"), "bash": _tool("bash", padding=padding.pop("bash", 0))}
    tools.update({name: _tool(name, padding=size) for name, size in padding.items()})
    return build_eligible_catalog(tools)


def test_production_declares_the_most_used_web_tools_first():
    assert registered_resident_candidates()[:3] == ("web_search", "web_fetch", "cron")


def test_switch_off_promotes_nothing(tuning):
    tuning()
    with use(_registry(ResidentCandidate("web_search", 1))):
        plan = portable_plan(_catalog(web_search=0), agent_name="build")
    assert "web_search" in plan.deferred_ids


def test_promotion_fills_the_resident_budget_in_rank_order(tuning):
    tuning(resident_tool_promotion=True)
    catalog = _catalog(bash=0, web_search=400, web_fetch=400, cron=400)
    resident = sum(catalog.entries[name].schema_chars for name in ("bash", "capability_search"))
    room = catalog.entries["web_search"].schema_chars + catalog.entries["cron"].schema_chars
    budgets = ExposureBudgets(resident_soft_chars=resident + room, resident_hard_chars=resident + room)
    with use(_registry(ResidentCandidate("web_fetch", 20), ResidentCandidate("web_search", 10),
                       ResidentCandidate("cron", 15))):
        plan = portable_plan(catalog, agent_name="build")
        result = apply_exposure_budget(catalog, plan, budgets=budgets)
    assert plan.reasons["web_search"] == "promoted:1"
    assert {"web_search", "cron"} <= set(result.plan.direct_ids)
    assert result.deferred_reasons["web_fetch"] == "promoted_resident_limit"
    assert result.resident_chars == resident
    assert result.promoted_chars == room
    assert not any(warning.startswith("resident_") for warning in result.warnings)


def test_the_listing_is_counted_before_promotion(tuning):
    tuning(resident_tool_promotion=True)
    catalog = _catalog(web_search=0)
    resident = sum(catalog.entries[name].schema_chars for name in ("bash", "capability_search"))
    budgets = ExposureBudgets(resident_soft_chars=resident + 600, resident_hard_chars=resident + 600)
    with use(_registry(ResidentCandidate("web_search", 1))):
        plan = portable_plan(catalog, agent_name="build")
        fits = apply_exposure_budget(catalog, plan, budgets=budgets)
        crowded = apply_exposure_budget(catalog, plan, budgets=budgets, resident_prompt_chars=600)
    assert "web_search" in fits.plan.direct_ids
    assert crowded.deferred_reasons["web_search"] == "promoted_resident_limit"


def test_a_resident_set_already_over_budget_promotes_nothing(tuning):
    # Production with memory on: the resident definitions alone are ~25.3K > 24K.
    tuning(resident_tool_promotion=True)
    catalog = _catalog(bash=24_000, web_search=0)
    with use(_registry(ResidentCandidate("web_search", 1))):
        result = apply_exposure_budget(catalog, portable_plan(catalog, agent_name="build"))
    assert "web_search" not in result.plan.direct_ids
    assert result.promoted_chars == 0


def test_promotion_never_displaces_another_selection(tuning):
    from tool.catalogs.domain_packs import AUTOMATION

    tuning(resident_tool_promotion=True)
    catalog = _catalog(web_search=0, cron=300)
    resident = sum(catalog.entries[name].schema_chars for name in ("bash", "capability_search"))
    cron = catalog.entries["cron"].schema_chars
    budgets = ExposureBudgets(visible_soft_chars=resident + cron, visible_hard_chars=resident + cron)
    registry = _registry(ResidentCandidate("web_search", 1))
    registry.add_tool_pack(IntentToolPack("platform.automation", AUTOMATION))
    with use(registry):
        plan = portable_plan(catalog, agent_name="build",
                             signals=ExposureSignals(user_task_text="每天提醒我"))
        result = apply_exposure_budget(catalog, plan, budgets=budgets)
    assert "cron" in result.plan.direct_ids
    assert result.deferred_reasons["web_search"] == "promoted_resident_limit"


def test_only_platform_builtins_of_an_agent_with_discovery_are_promoted(tuning):
    tuning(resident_tool_promotion=True)
    tools = {
        "capability_search": _tool("capability_search"),
        "custom_tool": _tool("custom_tool", source="custom"),
        "mcp_tool": _tool("mcp_tool", source="mcp", plane="sandbox"),
    }
    candidates = (ResidentCandidate("custom_tool", 1), ResidentCandidate("mcp_tool", 2),
                  ResidentCandidate("web_search", 3))
    with use(_registry(*candidates)):
        plan = portable_plan(build_eligible_catalog(tools), agent_name="build")
        no_discovery = portable_plan(build_eligible_catalog({"web_search": _tool("web_search")}),
                                     agent_name="build")
    assert not {"custom_tool", "mcp_tool"} & set(plan.direct_ids)
    assert "web_search" not in no_discovery.direct_ids
