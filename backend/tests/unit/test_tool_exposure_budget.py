"""Whole-schema, priority-stable tool exposure budgeting."""

from copy import deepcopy
from dataclasses import FrozenInstanceError
from types import SimpleNamespace

import pytest

from agent.tools.exposure import CatalogEntry, EligibleCatalog, ExposurePlan
from agent.tools.exposure_budget import ExposureBudgets, apply_exposure_budget
from core.config import ToolExposureConfig


def _catalog(sizes: dict[str, int], *, order: tuple[str, ...] | None = None,
             companions: dict[str, frozenset[str]] | None = None) -> EligibleCatalog:
    from tool.builtin.browser_action import browser_action_tool

    ordered = order or tuple(sizes)
    # The production declaration, so the browser cases test what ships.
    declared = {"browser_action": browser_action_tool.companions, **(companions or {})}
    tools = {}
    entries = {}
    for tool_id in ordered:
        # The sentinel schema proves the budgeter never trims the source object.
        tools[tool_id] = SimpleNamespace(
            id=tool_id,
            description=f"description:{tool_id}",
            raw_schema={
                "type": "object",
                "properties": {f"sentinel_{tool_id}": {"type": "string"}},
            },
            companions=declared.get(tool_id, frozenset()),
        )
        entries[tool_id] = CatalogEntry(
            id=tool_id,
            provider_name=tool_id,
            discovery_hint=f"hint:{tool_id}",
            parameter_names=(f"sentinel_{tool_id}",),
            source="builtin",
            plane="platform",
            pack=None,
            schema_digest=f"digest:{tool_id}",
            schema_chars=sizes[tool_id],
        )
    return EligibleCatalog(tools=tools, entries=entries, generation="generation-1")


def _plan(
    catalog: EligibleCatalog,
    direct: tuple[str, ...],
    reasons: dict[str, str],
    *,
    strategy: str = "portable",
) -> ExposurePlan:
    deferred = tuple(tool_id for tool_id in catalog.entries if tool_id not in set(direct))
    return ExposurePlan(
        direct_ids=direct,
        deferred_ids=deferred,
        discovery_ids=deferred,
        reasons=reasons,
        strategy=strategy,
        schema_chars=sum(catalog.entries[tool_id].schema_chars for tool_id in direct),
    )


def _budgets(**overrides) -> ExposureBudgets:
    values = {
        "resident_soft_chars": 18,
        "resident_hard_chars": 24,
        "visible_soft_chars": 24,
        "visible_hard_chars": 32,
        "single_tool_soft_chars": 10,
        "single_tool_hard_chars": 20,
        "intent_pack_soft_chars": 10,
        "intent_pack_hard_chars": 16,
        "catalogue_wire_soft_chars": 80,
        "catalogue_wire_hard_chars": 100,
    }
    values.update(overrides)
    return ExposureBudgets(**values)


def test_config_adapter_keeps_resident_and_active_budgets_distinct():
    budgets = ExposureBudgets.from_config(ToolExposureConfig())

    assert budgets.resident_soft_chars == 20_000
    assert budgets.resident_hard_chars == 24_000
    assert budgets.visible_soft_chars == 28_000
    assert budgets.visible_hard_chars == 32_000
    assert budgets.visible_hard_chars == 32_000
    assert budgets.single_tool_soft_chars == 2_500
    assert budgets.single_tool_hard_chars == 5_000
    assert budgets.intent_pack_hard_chars == 12_000
    assert budgets.catalogue_wire_hard_chars == 128_000


def test_just_requested_capability_evicts_speculative_pack_before_hard_limit():
    catalog = _catalog({"core": 18, "analysis": 10, "video": 12})
    plan = _plan(catalog, tuple(catalog.entries),
        {"core": "resident", "analysis": "intent:video", "video": "requested"})
    result = apply_exposure_budget(catalog, plan, budgets=_budgets())
    assert set(result.plan.direct_ids) == {"core", "video"}
    assert result.visible_chars == 30
    assert result.visible_chars <= result.budgets.visible_hard_chars


def test_requested_capability_cannot_bypass_single_or_total_hard_limits():
    catalog = _catalog({"core": 18, "large": 21, "remaining": 15})
    plan = _plan(catalog, tuple(catalog.entries),
        {"core": "resident", "large": "requested", "remaining": "requested"})
    result = apply_exposure_budget(catalog, plan, budgets=_budgets())
    assert result.plan.direct_ids == ("core",)
    assert result.deferred_reasons["large"] == "single_tool_hard_limit"
    assert result.deferred_reasons["remaining"] == "initial_visible_hard_limit"


@pytest.mark.parametrize("revealed", [(), ("video_generate", "video_compose")])
def test_video_primary_tool_survives_real_catalogue_budget_after_discovery(monkeypatch, revealed):
    from agent.agent import get_agent
    from agent.tools.exposure import ExposureSignals, build_eligible_catalog, portable_plan
    from tool import registry

    monkeypatch.setattr(registry, "_tools", {})
    registry.register_builtin_tools(load_custom=False)
    tools = registry.get_tools_for_agent(get_agent("build").tools)
    # Memory tools are feature-gated off in the observed production/dev run.
    tools = {name: tool for name, tool in tools.items()
             if not name.startswith("memory_") and name != "current_task_state"}
    catalog = build_eligible_catalog(tools)
    plan = portable_plan(catalog, agent_name="build", editor_id="edit",
        signals=ExposureSignals(user_task_text="制作40秒双人多镜头短视频，先估价再确认"),
        revealed_ids=revealed)

    result = apply_exposure_budget(catalog, plan)

    assert {"video_generate", "video_compose", "share_file"} <= set(result.plan.direct_ids)
    assert {"autopilot_run", "desktop_publish", "hot_trends"} <= set(result.plan.deferred_ids)
    assert result.visible_chars <= result.budgets.visible_hard_chars
    assert result.pack_chars["video"] <= result.budgets.intent_pack_hard_chars


def test_ranked_video_tool_still_cannot_cross_hard_budget():
    catalog = _catalog({"core": 18, "video_generate": 15, "autopilot_run": 10})
    plan = _plan(catalog, tuple(catalog.entries), {
        "core": "resident", "video_generate": "intent:video", "autopilot_run": "intent:video",
    })
    result = apply_exposure_budget(catalog, plan, budgets=_budgets())
    assert result.deferred_reasons["video_generate"] == "initial_visible_hard_limit"
    assert result.visible_chars <= result.budgets.visible_hard_chars


def test_steered_retake_can_load_promised_video_tool_after_other_work():
    from agent.tools.exposure import portable_plan, step_requested_ids

    catalog = _catalog({"capability_search": 12, "desktop_publish": 14, "video_analyze": 16, "video_generate": 19})
    historical = frozenset({"desktop_publish", "video_generate"})
    continued = frozenset({"video_analyze"})
    requested = step_requested_ids({"video_generate", "skill:comfyui-h3"}, historical, continued)
    plan = portable_plan(catalog, agent_name="build", revealed_ids=historical, requested_ids=requested)
    result = apply_exposure_budget(catalog, plan, budgets=_budgets())
    assert requested == {"video_generate"}
    assert set(result.plan.direct_ids) == {"capability_search", "video_generate"}
    assert result.visible_chars <= result.budgets.visible_hard_chars
    assert step_requested_ids({"skill:comfyui-h3", "revoked"}, historical, continued) == continued
    assert step_requested_ids({"desktop_publish", "video_generate"}, historical) == historical


def test_storyboard_image_tool_survives_use_and_todo_bookkeeping(monkeypatch):
    from agent.agent import get_agent
    from agent.tools.exposure import (
        ExposureSignals,
        build_eligible_catalog,
        continuation_ids,
        portable_plan,
    )
    from tool import registry

    monkeypatch.setattr(registry, "_tools", {})
    registry.register_builtin_tools(load_custom=False)
    tools = {name: tool for name, tool in registry.get_tools_for_agent(get_agent("build").tools).items()
             if not name.startswith("memory_") and name != "current_task_state"}
    catalog = build_eligible_catalog(tools)
    signals = ExposureSignals(user_task_text="复刻原片，先生成身份锚图，再生成8张分镜首帧和视频",
                              has_open_todos=True, has_active_video_production=True)
    continued = continuation_ids([SimpleNamespace(tool="image_gen")], tools)
    continued = continuation_ids([SimpleNamespace(tool="todo_write")], tools, continued)
    plan = portable_plan(catalog, agent_name="build", editor_id="edit", signals=signals,
                         revealed_ids={"image_gen", "autopilot_run"}, requested_ids=continued)
    result = apply_exposure_budget(catalog, plan)
    assert "image_gen" in result.plan.direct_ids
    assert result.plan.reasons["image_gen"] == "requested"
    assert result.visible_chars <= result.budgets.visible_hard_chars

    # A rejected, unmaterialized name cannot promote itself into the next step.
    assert not continuation_ids([SimpleNamespace(tool="not_allowed")], tools)
    restricted = build_eligible_catalog({k: v for k, v in tools.items() if k != "image_gen"})
    assert "image_gen" not in portable_plan(restricted, agent_name="build", requested_ids=continued).direct_ids


def test_used_research_definition_stays_visible_until_other_tools_need_the_budget():
    from agent.tools.prompt_visibility import build_tool_visibility_fragment
    from agent.tools.exposure import ExposureSignals, portable_plan

    sizes = {"read": 7, "capability_search": 4, "web_search": 12, "web_fetch": 6, "share_file": 8}
    catalog = _catalog(sizes)
    delivery = ExposureSignals(user_task_text="导出报告")

    def step(*, requested=(), used=(), signals=delivery, current_catalog=catalog):
        plan = portable_plan(current_catalog, agent_name="build", signals=signals,
                             requested_ids=requested, used_tool_ids=used)
        return apply_exposure_budget(current_catalog, plan, budgets=_budgets()).plan

    research = step(requested={"web_fetch"})
    report = step(requested={"share_file"}, used={"web_fetch"})
    assert research.direct_ids == report.direct_ids
    assert report.reasons["web_fetch"] == "turn_reuse"
    assert build_tool_visibility_fragment(
        research.direct_ids, strategy=research.strategy, deferred_count=len(research.deferred_ids)
    ) == build_tool_visibility_fragment(
        report.direct_ids, strategy=report.strategy, deferred_count=len(report.deferred_ids)
    )
    assert "web_fetch" not in step(requested={"share_file"}).direct_ids

    with_new_request = step(requested={"web_search", "share_file"}, used={"web_fetch"})
    assert {"web_search", "share_file"} <= set(with_new_request.direct_ids)
    assert "web_fetch" in with_new_request.deferred_ids

    restricted = _catalog({tool: size for tool, size in sizes.items() if tool != "web_fetch"})
    assert "web_fetch" not in step(used={"web_fetch"}, current_catalog=restricted).direct_ids


def test_browser_reuse_requires_its_children_in_the_final_payload():
    from agent.tools.exposure import portable_plan

    sizes = {"bash": 7, "read": 3, "browser_action": 11, "view_image": 6, "capability_search": 4}
    catalog = _catalog(sizes)
    plan = portable_plan(catalog, agent_name="build", used_tool_ids={"browser_action"})
    assert {"browser_action", "bash", "view_image"} <= set(
        apply_exposure_budget(catalog, plan, budgets=_budgets()).plan.direct_ids
    )
    limited = apply_exposure_budget(catalog, plan, budgets=_budgets(visible_hard_chars=25))
    assert "browser_action" in limited.plan.deferred_ids

    revoked = _catalog({tool: size for tool, size in sizes.items() if tool != "view_image"})
    plan = portable_plan(revoked, agent_name="build", used_tool_ids={"browser_action"})
    result = apply_exposure_budget(revoked, plan, budgets=_budgets())
    assert result.deferred_reasons["browser_action"] == "companions_unavailable"


def test_priority_is_resident_then_product_then_intent_then_reveal_then_other():
    catalog = _catalog({"core": 10, "recovery": 8, "intent": 10, "revealed": 4, "other": 2})
    # Worst-first input catches implementations that slice direct_ids by position.
    plan = _plan(
        catalog,
        ("other", "revealed", "intent", "recovery", "core"),
        {
            "other": "candidate",
            "revealed": "revealed",
            "intent": "explicit_intent",
            "recovery": "product_pinned",
            "core": "core",
        },
    )

    result = apply_exposure_budget(catalog, plan, budgets=_budgets())

    assert result.plan.direct_ids == ("core", "intent", "recovery")
    assert result.trimmed_ids == ("other", "revealed")
    assert result.deferred_reasons == {
        "other": "initial_visible_soft_limit",
        "revealed": "initial_visible_soft_limit",
    }
    assert result.visible_chars == 28
    assert result.soft_limit_exceeded is True
    assert result.hard_limit_exceeded is False
    assert {"other", "revealed"}.issubset(result.plan.discovery_ids)


def test_paid_recovery_never_pushes_the_request_past_the_hard_limit():
    # Measured 2026-10-26: keeping a whole recovery pack above the boundary made
    # the payload gate abort every continuation of a paid video production.
    catalog = _catalog({"intent": 2, "recovery": 18, "core": 18})
    plan = _plan(
        catalog,
        ("intent", "recovery", "core"),
        {
            "intent": "intent:research",
            "recovery": "recovery:paid-video",
            "core": "core:build",
        },
    )

    result = apply_exposure_budget(catalog, plan, budgets=_budgets(visible_hard_chars=30))

    assert result.plan.direct_ids == ("core", "intent")
    assert result.deferred_reasons["recovery"] == "product_pinned_hard_limit"
    assert "recovery" in result.plan.discovery_ids
    assert result.visible_chars == 20
    assert result.hard_limit_exceeded is False


def test_recovery_outranks_intent_and_keeps_its_most_important_controls_first():
    catalog = _catalog({"core": 10, "video_generate": 8, "share_file": 6, "hot_trends": 6, "web_search": 4})
    plan = _plan(
        catalog,
        tuple(catalog.entries),
        {
            "core": "resident",
            "video_generate": "product:video",
            "share_file": "product:video",
            "hot_trends": "product:video",
            "web_search": "intent:research",
        },
    )

    result = apply_exposure_budget(catalog, plan, budgets=_budgets(visible_hard_chars=25))

    # Alphabetically hot_trends sorts first; the pack's importance order wins.
    assert set(result.plan.direct_ids) == {"core", "video_generate", "share_file"}
    assert result.deferred_reasons["hot_trends"] == "product_pinned_soft_limit:video"
    assert result.deferred_reasons["web_search"] == "initial_visible_hard_limit"
    assert result.visible_chars <= 25


def test_reserved_request_local_definitions_share_the_hard_limit():
    catalog = _catalog({"core": 10, "video_generate": 8})
    plan = _plan(catalog, tuple(catalog.entries), {"core": "resident", "video_generate": "product:video"})

    result = apply_exposure_budget(catalog, plan, budgets=_budgets(visible_soft_chars=20, visible_hard_chars=20),
                                   reserved_chars=5)

    assert result.plan.direct_ids == ("core",)
    assert result.deferred_reasons["video_generate"] == "product_pinned_hard_limit:video"


def test_resident_prompt_text_is_measured_with_residents_and_trims_nothing():
    catalog = _catalog({"core": 8, "editor": 8, "video_generate": 8})
    plan = _plan(catalog, tuple(catalog.entries),
                 {"core": "resident", "editor": "model_editor", "video_generate": "intent:video"})

    without = apply_exposure_budget(catalog, plan, budgets=_budgets())
    assert without == apply_exposure_budget(catalog, plan, budgets=_budgets(), resident_prompt_chars=0)
    assert without.resident_chars == 16 and without.warnings == ()

    soft = apply_exposure_budget(catalog, plan, budgets=_budgets(), resident_prompt_chars=4)
    assert soft.resident_chars == 20 and soft.warnings == ("resident_soft:20>18",)
    hard = apply_exposure_budget(catalog, plan, budgets=_budgets(), resident_prompt_chars=9)
    assert hard.resident_chars == 25 and hard.warnings == ("resident_hard:25>24",)
    # Prompt text never moves a definition: the plan and visible size are unchanged.
    for result in (soft, hard):
        assert result.plan == without.plan
        assert result.visible_chars == without.visible_chars == 24


def test_explicit_pack_is_capped_as_whole_items_not_sliced_bytes():
    catalog = _catalog({"alpha": 7, "beta": 7})
    plan = _plan(
        catalog,
        ("beta", "alpha"),
        {"alpha": "intent:video", "beta": "intent:video"},
    )

    result = apply_exposure_budget(
        catalog,
        plan,
        budgets=_budgets(intent_pack_soft_chars=8, intent_pack_hard_chars=12),
    )

    assert result.plan.direct_ids == ("alpha",)
    assert result.pack_chars == {"video": 7}
    assert result.deferred_reasons == {"beta": "intent_pack_hard_limit:video"}
    assert "beta" in result.plan.discovery_ids


def test_product_pinned_pack_is_not_sacrificed_to_the_pack_target():
    catalog = _catalog({"status": 8, "cancel": 8, "new_job": 2})
    plan = _plan(
        catalog,
        ("new_job", "status", "cancel"),
        {
            "status": "product:video",
            "cancel": "product:video",
            "new_job": "intent:video",
        },
    )

    result = apply_exposure_budget(
        catalog,
        plan,
        budgets=_budgets(intent_pack_soft_chars=10, intent_pack_hard_chars=12),
    )

    assert result.plan.direct_ids == ("cancel", "status")
    assert result.pack_chars == {"video": 16}
    assert result.deferred_reasons == {"new_job": "intent_pack_hard_limit:video"}
    assert any(warning.startswith("intent_pack_hard_kept:video:16>") for warning in result.warnings)


def test_oversized_nonrequired_item_moves_whole_to_discovery_without_source_mutation():
    catalog = _catalog({"oversized": 21, "core": 3})
    plan = _plan(
        catalog,
        ("oversized", "core"),
        {"oversized": "intent:research", "core": "resident"},
    )
    source_tool = catalog.tools["oversized"]
    source_schema = deepcopy(source_tool.raw_schema)
    source_entry = catalog.entries["oversized"]

    result = apply_exposure_budget(catalog, plan, budgets=_budgets(single_tool_hard_chars=20))

    assert result.plan.direct_ids == ("core",)
    assert result.deferred_reasons == {"oversized": "single_tool_hard_limit"}
    assert "oversized" in result.plan.discovery_ids
    assert catalog.tools["oversized"] is source_tool
    assert catalog.tools["oversized"].raw_schema == source_schema
    assert catalog.entries["oversized"] is source_entry
    assert catalog.entries["oversized"].schema_chars == 21


def test_oversized_required_item_is_kept_intact_and_reported():
    catalog = _catalog({"core": 21})
    plan = _plan(catalog, ("core",), {"core": "resident"})

    result = apply_exposure_budget(catalog, plan, budgets=_budgets(single_tool_hard_chars=20))

    assert result.plan.direct_ids == ("core",)
    assert result.trimmed_ids == ()
    assert any(
        warning.startswith("single_tool_hard_required_kept:core:21>")
        for warning in result.warnings
    )


@pytest.mark.parametrize("strategy", ["legacy_eager", "shadow"])
def test_migration_modes_warn_but_never_trim(strategy):
    catalog = _catalog({"low": 20, "core": 20})
    plan = _plan(
        catalog,
        ("low", "core"),
        {"low": "other", "core": "resident"},
        strategy=strategy,
    )

    result = apply_exposure_budget(
        catalog,
        plan,
        budgets=_budgets(visible_soft_chars=10, visible_hard_chars=12),
    )

    assert result.plan is plan
    assert result.plan.direct_ids == ("low", "core")
    assert result.trimmed_ids == ()
    assert result.hard_limit_exceeded is True
    assert any(decision.reason == "legacy_no_trim" for decision in result.decisions)


def test_native_catalogue_over_128k_equivalent_requests_portable_fallback():
    catalog = _catalog({"direct": 60, "deferred": 60})
    plan = _plan(
        catalog,
        ("direct",),
        {"direct": "resident"},
        strategy="native_auto",
    )

    result = apply_exposure_budget(
        catalog,
        plan,
        budgets=_budgets(
            visible_soft_chars=100,
            visible_hard_chars=100,
            single_tool_hard_chars=100,
        ),
    )

    assert result.catalogue_wire_chars == 120
    assert result.catalogue_decision == "fallback_portable"


def test_eager_catalogue_over_provider_ceiling_is_fail_closed_signal():
    catalog = _catalog({"one": 60, "two": 60})
    plan = _plan(
        catalog,
        ("one", "two"),
        {"one": "resident", "two": "resident"},
        strategy="legacy_eager",
    )

    result = apply_exposure_budget(catalog, plan, budgets=_budgets())

    assert result.plan is plan
    assert result.catalogue_wire_chars == 120
    assert result.catalogue_decision == "fail_closed"


def test_selection_is_stable_across_mapping_and_plan_order():
    sizes = {"core": 10, "intent": 10, "revealed": 10}
    reasons = {"core": "resident", "intent": "intent:research", "revealed": "revealed"}
    forward = _catalog(sizes, order=("core", "intent", "revealed"))
    reverse = _catalog(sizes, order=("revealed", "intent", "core"))
    plan_a = _plan(forward, ("revealed", "intent", "core"), reasons)
    plan_b = _plan(reverse, ("core", "intent", "revealed"), reasons)

    result_a = apply_exposure_budget(forward, plan_a, budgets=_budgets(visible_soft_chars=20))
    result_b = apply_exposure_budget(reverse, plan_b, budgets=_budgets(visible_soft_chars=20))

    assert result_a.plan.direct_ids == result_b.plan.direct_ids == ("core", "intent")
    assert result_a.trimmed_ids == result_b.trimmed_ids == ("revealed",)
    assert result_a.decisions == result_b.decisions


def test_result_mappings_and_records_are_immutable():
    catalog = _catalog({"core": 3, "low": 30})
    plan = _plan(catalog, ("core", "low"), {"core": "resident", "low": "other"})
    result = apply_exposure_budget(catalog, plan, budgets=_budgets())

    with pytest.raises(TypeError):
        result.deferred_reasons["new"] = "reason"
    with pytest.raises(TypeError):
        result.pack_chars["new"] = 1
    with pytest.raises(FrozenInstanceError):
        result.visible_chars = 0


def test_budgeter_rejects_a_plan_that_silently_omits_catalogue_entries():
    catalog = _catalog({"core": 3, "missing": 3})
    plan = ExposurePlan(
        direct_ids=("core",),
        deferred_ids=(),
        discovery_ids=(),
        reasons={"core": "resident"},
        strategy="portable",
        schema_chars=3,
    )

    with pytest.raises(ValueError, match="omits eligible tool ids"):
        apply_exposure_budget(catalog, plan, budgets=_budgets())


def _video_workflow_budget(sizes, requested=()):
    """The real planner and budgeter for an active video job, default 28K/32K budgets."""
    from agent.tools.exposure import ExposureSignals, portable_plan
    catalog = _catalog(sizes)
    plan = portable_plan(catalog, agent_name="build", signals=ExposureSignals(has_active_video_job=True),
                         requested_ids=requested)
    return apply_exposure_budget(catalog, plan, ToolExposureConfig())


def test_a_requested_pinned_control_that_fits_the_hard_limit_is_loaded():
    # Reproduction: 28,000 chars kept; the compose control was trimmed at the
    # soft target and kept that classification when the model requested it.
    sizes = {"capability_search": 22_000, "video_generate": 4_000, "share_file": 2_000, "video_compose": 3_000}
    before = _video_workflow_budget(sizes)
    assert "video_compose" in before.plan.discovery_ids
    assert before.deferred_reasons["video_compose"] == "product_pinned_soft_limit:video"
    after = _video_workflow_budget(sizes, requested=("video_compose",))
    assert set(after.plan.direct_ids) == set(sizes)  # nothing else gives way: 31,000 <= 32,000
    assert after.visible_chars == 31_000 and not after.hard_limit_exceeded


def test_a_request_retires_non_lead_controls_only_when_that_lets_it_fit():
    sizes = {"capability_search": 22_000, "video_generate": 4_000, "share_file": 1_000,
             "video_compose": 1_000, "report_builder": 4_800}
    result = _video_workflow_budget(sizes, requested=("report_builder",))
    assert "report_builder" in result.plan.direct_ids
    assert {"capability_search", "video_generate"} <= set(result.plan.direct_ids)
    assert result.deferred_reasons["video_compose"] == "product_pinned_soft_limit:video"
    assert "share_file" in result.plan.direct_ids  # the more important control stays
    assert result.visible_chars == 31_800 and not result.hard_limit_exceeded


def test_a_request_that_cannot_fit_never_moves_the_hard_limit():
    sizes = {"capability_search": 26_000, "video_generate": 4_000, "share_file": 1_500, "report_builder": 4_000}
    result = _video_workflow_budget(sizes, requested=("report_builder",))
    assert result.deferred_reasons["report_builder"] == "initial_visible_hard_limit"
    assert result.visible_chars <= 32_000 and not result.hard_limit_exceeded


# browser_action refuses every call unless bash and view_image are in the same
# request (tool/browser_action.py). Found on 2026-11-29 with the internal
# switches on: an active browser workflow plus a video job kept browser_action
# (the browser pack's lead) and trimmed view_image (a non-lead) at the soft target.

def _browser_workflow_budget(sizes, **overrides):
    catalog = _catalog(sizes)
    plan = _plan(
        catalog,
        tuple(sizes),
        {"bash": "resident", "filler": "resident",
         "browser_action": "product:browser", "view_image": "product:browser"},
    )
    return apply_exposure_budget(catalog, plan, budgets=_budgets(**overrides))


def test_a_pinned_browser_action_keeps_its_children_up_to_the_hard_limit():
    # 4 + 14 + 6 = 24 reaches the soft target; view_image is a non-lead control.
    result = _browser_workflow_budget({"bash": 4, "filler": 14, "browser_action": 6, "view_image": 5})
    assert {"browser_action", "view_image", "bash"} <= set(result.plan.direct_ids)


def test_a_browser_action_whose_children_cannot_fit_is_not_offered():
    result = _browser_workflow_budget({"bash": 4, "filler": 20, "browser_action": 6, "view_image": 5},
                                      visible_hard_chars=32)
    assert "view_image" not in result.plan.direct_ids
    assert "browser_action" not in result.plan.direct_ids
    assert result.deferred_reasons["browser_action"] == "companions_unavailable"
    assert "browser_action" in result.plan.discovery_ids


def test_requesting_browser_action_requests_its_children():
    from agent.tools.exposure import portable_plan

    sizes = {"bash": 7, "read": 3, "browser_action": 11, "view_image": 6, "capability_search": 4}
    catalog = _catalog(sizes)
    plan = portable_plan(catalog, agent_name="build", requested_ids={"browser_action"})
    assert plan.reasons.get("view_image") == "requested"
    direct = set(apply_exposure_budget(catalog, plan, budgets=_budgets()).plan.direct_ids)
    assert {"browser_action", "bash", "view_image"} <= direct


def test_any_tool_s_declared_companions_are_requested_kept_and_trimmed_with_it():
    from agent.tools.exposure import portable_plan

    # Residents (bash, read, capability_search) take 14; atlas needs ink and quill.
    sizes = {"bash": 7, "read": 3, "capability_search": 4, "atlas": 6, "ink": 4, "quill": 5}
    catalog = _catalog(sizes, companions={"atlas": frozenset({"ink", "quill"})})
    plan = portable_plan(catalog, agent_name="build", requested_ids={"atlas"})
    assert {plan.reasons.get(tool_id) for tool_id in ("atlas", "ink", "quill")} == {"requested"}
    assert {"atlas", "ink", "quill"} <= set(apply_exposure_budget(catalog, plan, budgets=_budgets()).plan.direct_ids)

    # 14 + atlas 6 + ink 4 fit 26, quill does not; atlas would refuse every call, so it goes too.
    result = apply_exposure_budget(catalog, plan, budgets=_budgets(visible_hard_chars=26))
    assert {"atlas", "quill"}.isdisjoint(result.plan.direct_ids)
    assert result.deferred_reasons["atlas"] == "companions_unavailable"
    assert "atlas" in result.plan.discovery_ids

    # A companion that is not eligible is not asked for, and the tool is not offered without it.
    without_quill = _catalog({tool_id: size for tool_id, size in sizes.items() if tool_id != "quill"},
                             companions={"atlas": frozenset({"ink", "quill"})})
    plan = portable_plan(without_quill, agent_name="build", requested_ids={"atlas"})
    assert "ink" not in plan.reasons
    assert "atlas" not in apply_exposure_budget(without_quill, plan, budgets=_budgets()).plan.direct_ids

    # The declaration, not the tool's name, is what pulls companions in.
    undeclared = _catalog({"bash": 7, "read": 3, "capability_search": 4, "browser_action": 11, "view_image": 6},
                          companions={"browser_action": frozenset()})
    plan = portable_plan(undeclared, agent_name="build", requested_ids={"browser_action"})
    assert "view_image" not in plan.reasons
    assert "browser_action" in apply_exposure_budget(undeclared, plan, budgets=_budgets()).plan.direct_ids


def test_the_resident_skill_catalogue_has_its_own_small_cap():
    from tool import skill_tool as st

    many = [{"name": f"skill-{index:03d}", "description": "does a thing " * 20} for index in range(200)]
    rendered = st._render_resident_catalogue(many, hard_chars=st.RESIDENT_CATALOGUE_HARD_CHARS)
    assert 0 < len(rendered) <= st.RESIDENT_CATALOGUE_HARD_CHARS
    assert rendered.endswith("</available_skills>") and "skill_search" in rendered
    # Out of room for descriptions, later Skills still get their names.
    names_only = [line for line in rendered.splitlines() if line.startswith("  - ") and ": " not in line]
    assert names_only


#: gw2's memory flags (2026-11-29); the prompt and tool switches it ran are always on now.
GW2_MEMORY = dict(v2_write=True, auto_extract=True, index_sync=True, retrieval_v2=True, route_jev=True,
                  rerank=True, wiki=True, backfill=True, semantic_recall=False, lazy_read_planning=False)


async def test_the_skill_catalogue_no_longer_takes_definition_room(monkeypatch):
    """Found 2026-11-29: the A4 catalogue sat in the resident skill definition, under the same
    32,000-char gate as every definition. With a browser workflow and a video job active about
    1,500 chars were left, and computer, desktop_publish, image_gen, cron and nine more tools could
    not be fetched (all fit with the switch off). It is prompt text now, counted with the A3
    listing in the resident budget (agent/loop.py _assemble_step_tools)."""
    from pathlib import Path

    import core.config as config_mod
    import skill.skill as sk
    from agent.agent import get_agent
    from agent.tools.prompt_visibility import (
        build_tool_visibility_fragment,
        rendered_listing_chars,
        rendered_prompt_chars,
        resident_prompt_texts,
        tool_name_listing,
    )
    from agent.tools.exposure import ExposureSignals, preferred_editor_id
    from agent.tools.resolution import resolve_step_tools
    from agent.tools.runtime import assemble_tool_runtime
    from core.config import MemoryConfig, OpenBoxConfig
    from light.production_form import restrict_guided_tools
    from tool import registry

    model, workspace = "openai/gpt-6.2-sol", "ws_internal"
    cfg = OpenBoxConfig(memory=MemoryConfig(**GW2_MEMORY))
    cfg.model = model
    monkeypatch.setattr(config_mod, "_config", cfg)
    monkeypatch.setattr(registry, "_tools", {})
    registry.register_builtin_tools(load_custom=False)
    # The shipped built-in Skills of this checkout.
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    for name, value in (("_skills", {}), ("_loaded", False), ("_fingerprint", ()), ("_last_check", 0.0)):
        monkeypatch.setattr(sk, name, value)

    resolved = await resolve_step_tools(
        get_agent("build"), None, [], user_id="u1", project_id="", workdir="/workspace", include_discovery=True,
        return_catalogue_state=True, compact_skills=True, workspace_id=workspace)
    tools = restrict_guided_tools(resolved.tools, SimpleNamespace(light_production=None), None)
    prompts = await resident_prompt_texts(tools, ruleset=[], workspace_id=workspace)
    assert [name for name, _text in prompts] == ["skill"] and "<available_skills>" in prompts[0][1]
    assert "<available_skills>" not in tools["skill"].description
    listing = tool_name_listing(tools, agent_name="build", model_id=model,
                                exposure_config=cfg.tool_exposure, prompt_chars=rendered_prompt_chars(prompts))
    resident_prompt_chars = rendered_listing_chars(listing) + rendered_prompt_chars(prompts)
    # Found 2026-12-08: 83 more chars in the edit and write descriptions pushed the resident definitions
    # and the full listing past resident_hard_chars. The listing fell back to bare names, B4 promoted
    # web_search into the freed room, and the headroom below dropped under 4,000.
    assert listing and all(purpose for _name, purpose in listing), "the A3 listing lost its purposes"
    fragment = build_tool_visibility_fragment(["capability_search", "skill"], strategy="portable",
                                              deferred_count=3, listing=listing, resident_prompts=prompts)
    assert prompts[0][1] in fragment

    signals = ExposureSignals(user_task_text="继续", browser_workflow_active=True, has_active_video_job=True)
    editor = preferred_editor_id(model, tools)
    step = assemble_tool_runtime(tools, mode="portable", agent_name="build", signals=signals, editor_id=editor,
                                 exposure_config=cfg.tool_exposure, resident_prompt_chars=resident_prompt_chars)
    assert step.budget_result.visible_chars <= cfg.tool_exposure.active_hard_chars - 4_000
    for tool_id in ("computer", "desktop_publish", "image_gen", "cron"):
        assert tool_id in step.provider_plan.discovery_ids
        # What _commit_reveals checks before it records a capability_search reveal.
        following = assemble_tool_runtime(step.eligible_catalog, mode="portable", agent_name="build",
                                          signals=signals, requested_ids={tool_id}, editor_id=editor,
                                          exposure_config=cfg.tool_exposure)
        assert tool_id in following.step_executable_ids, tool_id
