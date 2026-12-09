import pytest
from pydantic import BaseModel

from agent.tools.exposure import ExposureSignals
from agent.model.tool_payload import measure_tool_definitions
from agent.tools.runtime import (
    assemble_tool_runtime,
    effective_exposure_mode,
    enforce_serialized_payload_limits,
)
from core.config import ToolExposureConfig
from tool.framework.tool import ToolInfo, ToolResult


class Args(BaseModel):
    value: str = ""


async def _execute(args, ctx):
    return ToolResult(title="ok", output="ok")


def _tool(name: str, **kwargs):
    description = kwargs.pop("description", f"Use {name}.")
    return ToolInfo(
        id=name,
        description=description,
        parameters=Args,
        execute=_execute,
        **kwargs,
    )


@pytest.mark.parametrize("dialect", ["litellm", "responses"])
def test_exposure_budget_includes_the_real_provider_envelope(dialect):
    runtime = assemble_tool_runtime(
        {name: _tool(name, description="完整说明 " * 80) for name in ("read", "question", "image_gen")},
        mode="portable", agent_name="build", signals=ExposureSignals(user_task_text="生成图片"),
    )
    actual = measure_tool_definitions(runtime.provider_tools, dialect)
    assert actual.initial_model_visible_definition_chars <= runtime.provider_plan.schema_chars


def test_legacy_runtime_keeps_provider_execution_and_eligible_equivalent():
    runtime = assemble_tool_runtime(
        {"read": _tool("read"), "image_gen": _tool("image_gen")},
        mode="legacy_eager",
        agent_name="build",
    )
    assert set(runtime.eligible_catalog.entries) == {"read", "image_gen"}
    assert set(runtime.provider_tools) == {"read", "image_gen"}
    assert set(runtime.execution_lookup) == {"read", "image_gen"}
    assert runtime.step_executable_ids == frozenset({"read", "image_gen"})


def test_portable_runtime_keeps_hidden_tool_eligible_but_not_executable():
    runtime = assemble_tool_runtime(
        {
            "read": _tool("read"),
            "capability_search": _tool("capability_search"),
            "image_gen": _tool("image_gen"),
        },
        mode="portable",
        agent_name="build",
        signals=ExposureSignals(user_task_text="fix the parser"),
    )
    assert "image_gen" in runtime.eligible_catalog.entries
    assert "image_gen" in runtime.execution_lookup
    assert "image_gen" not in runtime.provider_tools
    assert "image_gen" not in runtime.step_executable_ids
    assert runtime.canonical_id_for_provider_name("image_gen") == "image_gen"


def test_explicit_image_intent_materializes_the_pack_without_skill_loading():
    runtime = assemble_tool_runtime(
        {
            "read": _tool("read"),
            "capability_search": _tool("capability_search"),
            "image_gen": _tool("image_gen"),
        },
        mode="portable",
        agent_name="build",
        signals=ExposureSignals(user_task_text="生成一张蓝色方块图片"),
    )
    assert "image_gen" in runtime.provider_tools
    assert "image_gen" in runtime.step_executable_ids


def test_requested_tool_has_priority_but_does_not_grant_an_absent_capability():
    tools = {name: _tool(name) for name in ("read", "capability_search", "video_generate")}
    runtime = assemble_tool_runtime(tools, mode="portable", agent_name="build",
        signals=ExposureSignals(user_task_text="生成视频"),
        requested_ids={"video_generate", "revoked_tool"})
    assert runtime.provider_plan.reasons["video_generate"] == "requested"
    assert "video_generate" in runtime.step_executable_ids
    assert "revoked_tool" not in runtime.execution_lookup


def test_reveal_replanning_reuses_only_the_current_steps_catalogue(monkeypatch):
    from agent.tools import runtime as tool_runtime

    tools = {name: _tool(name) for name in ("read", "capability_search", "image_gen")}
    preliminary = assemble_tool_runtime(tools, mode="portable", agent_name="build")
    expected = assemble_tool_runtime(tools, mode="portable", agent_name="build",
        revealed_ids={"image_gen", "absent_tool"})

    def unexpected_build(_tools):
        raise AssertionError("restoring reveals must not serialize the same catalogue twice")

    monkeypatch.setattr(tool_runtime, "build_eligible_catalog", unexpected_build)
    restored = assemble_tool_runtime(preliminary.eligible_catalog, mode="portable", agent_name="build",
        revealed_ids={"image_gen", "absent_tool"})
    assert restored.eligible_catalog is preliminary.eligible_catalog
    assert restored.provider_plan == expected.provider_plan
    assert restored.provider_tools == expected.provider_tools
    assert restored.step_executable_ids == expected.step_executable_ids
    assert "image_gen" in restored.provider_tools
    assert "absent_tool" not in restored.execution_lookup

    # A later step supplies a newly resolved mapping, so it cannot take the
    # prepared-catalogue path or resurrect a capability removed by live policy.
    with pytest.raises(AssertionError, match="same catalogue"):
        assemble_tool_runtime({"read": tools["read"]}, mode="portable", agent_name="build")


def test_shadow_wire_is_eager_while_candidate_is_portable():
    runtime = assemble_tool_runtime(
        {
            "read": _tool("read"),
            "capability_search": _tool("capability_search"),
            "image_gen": _tool("image_gen"),
        },
        mode="shadow",
        agent_name="build",
    )
    assert set(runtime.provider_tools) == {"read", "image_gen"}
    assert runtime.candidate_plan is not None
    assert "capability_search" in runtime.candidate_plan.direct_ids
    assert "image_gen" in runtime.candidate_plan.discovery_ids
    assert "image_gen" in runtime.candidate_plan.deferred_ids


def test_request_local_synthetic_tool_is_direct_but_not_catalogued():
    synthetic = _tool("structured_output")
    runtime = assemble_tool_runtime(
        {"read": _tool("read")},
        mode="portable",
        agent_name="build",
        synthetic_tools={"structured_output": synthetic},
    )
    assert "structured_output" not in runtime.eligible_catalog.entries
    assert "structured_output" in runtime.provider_tools
    assert "structured_output" in runtime.execution_lookup
    assert "structured_output" in runtime.step_executable_ids
    assert synthetic.source == "synthetic"


@pytest.mark.parametrize("mode", ["legacy_eager", "portable"])
def test_provider_alias_cannot_shadow_another_canonical_id(mode):
    with pytest.raises(ValueError, match="collides with another canonical"):
        assemble_tool_runtime({
            "image_gen": _tool("image_gen", provider_name="draw"),
            "read": _tool("read", provider_name="image_gen"),
        }, mode=mode, agent_name="build")


@pytest.mark.parametrize("canonical,wire", [
    ("draw", "report"),      # synthetic canonical ID shadows a deferred wire name
    ("report", "image_gen"), # synthetic wire name shadows a deferred canonical ID
    ("report", "draw"),      # both tools would own the same wire name
])
def test_synthetic_tool_cannot_shadow_a_deferred_identity(canonical, wire):
    tools = {"image_gen": _tool("image_gen", provider_name="draw"), "read": _tool("read")}
    runtime = assemble_tool_runtime(tools, mode="portable", agent_name="build")
    assert "image_gen" not in runtime.step_executable_ids
    with pytest.raises(ValueError, match="synthetic tool identity collides"):
        assemble_tool_runtime(runtime.eligible_catalog, mode="portable", agent_name="build",
                              synthetic_tools={wire: _tool(canonical)})


def test_provider_name_maps_to_canonical_security_identity():
    mcp = _tool(
        "wire_name",
        source="mcp",
        plane="sandbox",
        canonical_id="mcp:v2:" + "a" * 52,
        provider_name="mcp_wire_name",
    )
    runtime = assemble_tool_runtime(
        {"mcp_wire_name": mcp},
        mode="legacy_eager",
        agent_name="build",
    )
    canonical = "mcp:v2:" + "a" * 52
    assert set(runtime.provider_tools) == {"mcp_wire_name"}
    assert set(runtime.execution_lookup) == {canonical}
    assert runtime.canonical_id_for_provider_name("mcp_wire_name") == canonical


def test_empty_explicit_agent_runtime_stays_completely_empty():
    runtime = assemble_tool_runtime({}, mode="portable", agent_name="custom")
    assert not runtime.eligible_catalog.entries
    assert not runtime.provider_tools
    assert not runtime.execution_lookup
    assert not runtime.step_executable_ids


def test_effective_exposure_mode_canaries_only_the_build_agent():
    for global_mode in ("legacy_eager", "shadow", "emergency_eager"):
        assert effective_exposure_mode(global_mode, "build") == global_mode
        assert effective_exposure_mode(global_mode, "custom") == global_mode

    for requested_mode in ("portable", "native_auto"):
        assert effective_exposure_mode(requested_mode, "build") == requested_mode
        for agent_name in ("plan", "explore", "general", "custom"):
            assert effective_exposure_mode(requested_mode, agent_name) == "shadow"
        assert effective_exposure_mode(
            requested_mode,
            "custom",
            portable_opt_in=True,
        ) == requested_mode


@pytest.mark.parametrize("mode", ["portable", "native_auto"])
def test_final_serialized_gate_fails_closed_when_required_tool_exceeds_hard_budget(mode):
    config = ToolExposureConfig(
        mode=mode,
        active_soft_chars=1_000,
        active_hard_chars=1_000,
    )
    runtime = assemble_tool_runtime(
        {
            "read": _tool("read", description="Required reader. " + "x" * 2_500),
            "capability_search": _tool("capability_search"),
        },
        mode=mode,
        agent_name="build",
        exposure_config=config,
    )
    assert runtime.budget_result is not None
    assert runtime.budget_result.hard_limit_exceeded is True
    metrics = measure_tool_definitions(dict(runtime.provider_tools), "responses")

    with pytest.raises(RuntimeError, match="portable hard budget"):
        enforce_serialized_payload_limits(
            exposure_mode=mode,
            catalogue_wire_chars=metrics.catalogue_wire_definition_chars,
            initial_visible_chars=metrics.initial_model_visible_definition_chars,
            native_wire_hard_chars=config.native_wire_hard_chars,
            active_hard_chars=config.active_hard_chars,
        )


@pytest.mark.parametrize("mode", ["legacy_eager", "shadow"])
def test_final_serialized_gate_keeps_migration_modes_warning_only(mode):
    enforce_serialized_payload_limits(
        exposure_mode=mode,
        catalogue_wire_chars=1_500,
        initial_visible_chars=1_500,
        native_wire_hard_chars=2_000,
        active_hard_chars=1_000,
    )


def test_final_serialized_gate_applies_provider_ceiling_to_every_mode():
    with pytest.raises(RuntimeError, match="provider ceiling"):
        enforce_serialized_payload_limits(
            exposure_mode="legacy_eager",
            catalogue_wire_chars=2_001,
            initial_visible_chars=1_500,
            native_wire_hard_chars=2_000,
            active_hard_chars=1_000,
        )


def test_frozen_step_binding_survives_changes_to_caller_owned_maps():
    from agent.tools.runtime import StepToolBinding

    lookup = {"first": object()}
    names = {"provider_first": "first"}
    ids = {"first"}
    binding = StepToolBinding(lookup, ids, names, "digest", "dialect")
    lookup.clear()
    names.clear()
    ids.clear()
    assert set(binding.execution_lookup) == binding.executable_ids == {"first"}
    assert binding.provider_to_canonical == {"provider_first": "first"}
