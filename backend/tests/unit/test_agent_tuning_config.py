"""Rollout switches for the step-1 prompt and skill-loading changes."""

import json

import pytest
from pydantic import ValidationError

import core.config as config_mod
from core.config import AGENT_TUNING_SWITCHES, AgentTuningConfig, OpenBoxConfig, agent_tuning_enabled


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        cfg = OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields))
        monkeypatch.setattr(config_mod, "_config", cfg)
        return cfg

    return install


def test_every_switch_defaults_off(tuning):
    tuning()
    assert AGENT_TUNING_SWITCHES == set(AgentTuningConfig.model_fields) - {"workspaces", "rollout"}
    for name in AGENT_TUNING_SWITCHES:
        assert agent_tuning_enabled(name, "ws_any") is False


def test_switch_on_for_whole_deployment(tuning):
    tuning(relaxed_prompt=True)
    assert agent_tuning_enabled("relaxed_prompt", "ws_any") is True
    assert agent_tuning_enabled("relaxed_prompt", None) is True
    assert agent_tuning_enabled("tool_name_listing", "ws_any") is False


def test_workspace_list_narrows_enabled_switches(tuning):
    tuning(relaxed_prompt=True, workspaces=["ws_internal"])
    assert agent_tuning_enabled("relaxed_prompt", "ws_internal") is True
    assert agent_tuning_enabled("relaxed_prompt", "ws_customer") is False
    assert agent_tuning_enabled("relaxed_prompt", None) is False
    assert agent_tuning_enabled("relaxed_prompt", "") is False


def test_unknown_switch_fails_loudly(tuning):
    tuning()
    with pytest.raises(KeyError):
        agent_tuning_enabled("relaxed_promt", "ws")
    with pytest.raises(KeyError):
        agent_tuning_enabled("workspaces", "ws")
    with pytest.raises(KeyError):
        agent_tuning_enabled("rollout", "ws")


def test_environment_overrides(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_RELAXED_PROMPT", "true")
    monkeypatch.setenv("AGENT_TUNING_WORKSPACES", "ws_a, ws_b")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {"relaxed_prompt": True, "workspaces": ["ws_a", "ws_b"]}


#: Round 2 prompt-structure switches (B1, B2, B6 in docs/KERNEL_DSH_COMPARISON_20261128.md section 21).
PROMPT_STRUCTURE_SWITCHES = ("unified_base_prompt", "browser_prompt_on_demand")


def test_prompt_structure_switches_exist_and_default_off(tuning):
    tuning()
    for name in PROMPT_STRUCTURE_SWITCHES:
        assert AgentTuningConfig.model_fields[name].default is False
        assert agent_tuning_enabled(name, "ws_any") is False
        assert agent_tuning_enabled(name, None) is False


@pytest.mark.parametrize("name", PROMPT_STRUCTURE_SWITCHES)
def test_prompt_structure_switches_are_independent_and_follow_the_workspace_list(tuning, name):
    tuning(**{name: True})
    assert agent_tuning_enabled(name, "ws_any") is True
    for other in PROMPT_STRUCTURE_SWITCHES:
        if other != name:
            assert agent_tuning_enabled(other, "ws_any") is False
    tuning(**{name: True}, workspaces=["ws_internal"])
    assert agent_tuning_enabled(name, "ws_internal") is True
    assert agent_tuning_enabled(name, "ws_customer") is False
    assert agent_tuning_enabled(name, None) is False


def test_prompt_structure_switches_have_environment_overrides(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_UNIFIED_BASE_PROMPT", "true")
    monkeypatch.setenv("AGENT_TUNING_BROWSER_PROMPT_ON_DEMAND", "false")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {"unified_base_prompt": True, "browser_prompt_on_demand": False}


def test_environment_override_rejects_non_boolean(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_RELAXED_PROMPT", "yes")
    with pytest.raises(ValueError):
        config_mod._apply_env_overrides({})


# Round 2 (docs/KERNEL_DSH_COMPARISON_20261128.md section 21, table B: B3-B5).
ROUND_TWO_SWITCHES = ("batch_tool_fetch", "resident_tool_promotion", "unified_skill_registry")


def test_round_two_tool_exposure_and_skill_switches_exist_and_default_off(tuning):
    tuning()
    for name in ROUND_TWO_SWITCHES:
        assert name in AgentTuningConfig.model_fields
        assert agent_tuning_enabled(name, "ws_any") is False


@pytest.mark.parametrize("name", ROUND_TWO_SWITCHES)
def test_round_two_switches_follow_the_workspace_list(tuning, name):
    tuning(**{name: True}, workspaces=["ws_internal"])
    assert agent_tuning_enabled(name, "ws_internal") is True
    assert agent_tuning_enabled(name, "ws_customer") is False
    assert agent_tuning_enabled(name, None) is False


def test_round_two_switch_environment_override(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_UNIFIED_SKILL_REGISTRY", "true")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {"unified_skill_registry": True}


# Round 2 wave 2 cleanup (4bb0d546:docs/kernel-refactor/cleanup-round2.md).
CLEANUP_SWITCHES = ("tool_output_overflow_in_sandbox", "unified_model_channel_rules")


@pytest.mark.parametrize("name", CLEANUP_SWITCHES)
def test_cleanup_switches_default_off_and_follow_the_workspace_list(tuning, name):
    tuning()
    assert AgentTuningConfig.model_fields[name].default is False
    assert agent_tuning_enabled(name, "ws_any") is False
    tuning(**{name: True})
    assert agent_tuning_enabled(name, "ws_any") is True
    tuning(**{name: True}, workspaces=["ws_internal"])
    assert agent_tuning_enabled(name, "ws_internal") is True
    assert agent_tuning_enabled(name, "ws_customer") is False
    assert agent_tuning_enabled(name, None) is False


@pytest.mark.parametrize("name", CLEANUP_SWITCHES)
def test_cleanup_switches_have_environment_overrides(monkeypatch, name):
    monkeypatch.setenv(f"AGENT_TUNING_{name.upper()}", "true")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {name: True}


# Per-switch rollout lists: one switch at a time, in place of the shared ``workspaces``.

#: The remaining switches from gw2's internal profile in release 19702f65.
PRODUCTION_SWITCHES = (
    "relaxed_prompt", "consistent_prompt_rules", "tool_name_listing",
    "skill_reload_dedupe", "prune_stale_skill_copies",
    "unified_base_prompt", "batch_tool_fetch",
    "resident_tool_promotion", "unified_skill_registry",
)
INTERNAL = ["ws_internal_1", "ws_internal_2", "ws_internal_3", "ws_internal_4"]


def test_production_config_without_rollout_keeps_the_shared_workspace_list(config_files):
    config_files.project_file.write_text(json.dumps(
        {"agent_tuning": {**{name: True for name in PRODUCTION_SWITCHES}, "workspaces": INTERNAL}}))
    assert config_mod.get_config().agent_tuning.rollout == {}
    for name in AGENT_TUNING_SWITCHES:
        on = name in PRODUCTION_SWITCHES
        assert [agent_tuning_enabled(name, workspace) for workspace in INTERNAL] == [on] * 4
        assert agent_tuning_enabled(name, "ws_customer") is False
        assert agent_tuning_enabled(name, None) is False


@pytest.mark.parametrize("retired", ["domain_intent_packs", "stable_prompt_prefix", "accepted_time_outside_system_prompt",
                                    "resident_skill_catalogue", "skill_mention_rule"])
@pytest.mark.parametrize("legacy_value", [False, True])
def test_config_load_discards_retired_settings(config_files, monkeypatch, legacy_value, retired):
    config_files.project_file.write_text(json.dumps({"agent_tuning": {
        retired: legacy_value, "relaxed_prompt": True, "batch_tool_fetch": True,
        "workspaces": ["shared"], "rollout": {retired: ["old"], "batch_tool_fetch": ["pilot"]},
    }}))
    if legacy_value:
        monkeypatch.setenv(f"AGENT_TUNING_{retired.upper()}", "false")
        monkeypatch.setenv(f"AGENT_TUNING_ROLLOUT_{retired.upper()}", "all")

    tuning = config_mod.get_config().agent_tuning
    assert retired not in tuning.model_dump()
    assert tuning.rollout == {"batch_tool_fetch": ["pilot"]}
    assert agent_tuning_enabled("relaxed_prompt", "shared")
    assert not agent_tuning_enabled("relaxed_prompt", "pilot")
    assert agent_tuning_enabled("batch_tool_fetch", "pilot")
    assert not agent_tuning_enabled("batch_tool_fetch", "shared")
    with pytest.raises(KeyError, match=retired):
        agent_tuning_enabled(retired, "old")


def test_rollout_list_gives_one_switch_its_own_workspaces(tuning):
    tuning(relaxed_prompt=True, batch_tool_fetch=True, workspaces=["ws_internal"],
           rollout={"batch_tool_fetch": ["ws_pilot", "ws_customer"]})
    assert agent_tuning_enabled("batch_tool_fetch", "ws_pilot") is True
    assert agent_tuning_enabled("batch_tool_fetch", "ws_customer") is True
    assert agent_tuning_enabled("batch_tool_fetch", "ws_internal") is False  # its own list, not added to the shared one
    assert agent_tuning_enabled("batch_tool_fetch", None) is False
    assert agent_tuning_enabled("relaxed_prompt", "ws_internal") is True  # no entry: the shared list
    assert agent_tuning_enabled("relaxed_prompt", "ws_pilot") is False


def test_rollout_list_narrows_a_switch_of_a_deployment_wide_config(tuning):
    tuning(relaxed_prompt=True, batch_tool_fetch=True, rollout={"batch_tool_fetch": ["ws_pilot"]})
    assert agent_tuning_enabled("batch_tool_fetch", "ws_pilot") is True
    assert agent_tuning_enabled("batch_tool_fetch", "ws_customer") is False
    assert agent_tuning_enabled("relaxed_prompt", "ws_customer") is True
    assert agent_tuning_enabled("relaxed_prompt", None) is True


def test_rollout_all_opens_one_switch_everywhere(tuning):
    tuning(relaxed_prompt=True, batch_tool_fetch=True, workspaces=["ws_internal"],
           rollout={"batch_tool_fetch": "all"})
    assert agent_tuning_enabled("batch_tool_fetch", "ws_customer") is True
    assert agent_tuning_enabled("batch_tool_fetch", None) is True
    assert agent_tuning_enabled("relaxed_prompt", "ws_customer") is False


def test_a_rollout_entry_does_not_turn_its_switch_on(tuning):
    tuning(workspaces=["ws_internal"], rollout={"batch_tool_fetch": "all", "relaxed_prompt": ["ws_internal"]})
    assert agent_tuning_enabled("batch_tool_fetch", "ws_any") is False
    assert agent_tuning_enabled("relaxed_prompt", "ws_internal") is False


@pytest.mark.parametrize("rollout", [{"relaxed_promt": "all"}, {"workspaces": "all"}, {"rollout": ["ws_a"]}])
def test_rollout_of_an_unknown_switch_fails_at_load(config_files, rollout):
    config_files.project_file.write_text(json.dumps({"agent_tuning": {
        "relaxed_prompt": True, "rollout": {"domain_intent_packs": "all", **rollout}}}))
    with pytest.raises(ValidationError, match="unknown switches: " + next(iter(rollout))):
        config_mod.get_config()


@pytest.mark.parametrize("scope", [[], "ALL", "ws_a", None, {"ws_a": True}])
def test_rollout_scope_is_a_nonempty_list_or_all(scope):
    with pytest.raises(ValidationError):
        AgentTuningConfig(batch_tool_fetch=True, rollout={"batch_tool_fetch": scope})


def test_rollout_environment_overrides_replace_one_entry_each(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_BATCH_TOOL_FETCH", "ws_a, ws_b")
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_STABLE_PROMPT_PREFIX", "all")
    data = config_mod._apply_env_overrides({"agent_tuning": {"batch_tool_fetch": True, "rollout": {
        "batch_tool_fetch": ["ws_file"], "unified_base_prompt": "all"}}})
    assert data["agent_tuning"] == {"batch_tool_fetch": True, "rollout": {
        "batch_tool_fetch": ["ws_a", "ws_b"], "unified_base_prompt": "all", "stable_prompt_prefix": "all"}}
    assert OpenBoxConfig(**data).agent_tuning.rollout["batch_tool_fetch"] == ["ws_a", "ws_b"]


def test_rollout_environment_override_of_an_unknown_switch_fails_at_load(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_RELAXED_PROMT", "all")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {"rollout": {"relaxed_promt": "all"}}
    with pytest.raises(ValidationError, match="unknown switches: relaxed_promt"):
        OpenBoxConfig(**data)


@pytest.mark.parametrize("value", ["", " , "])
def test_rollout_environment_override_without_workspaces_fails_at_load(monkeypatch, value):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_BATCH_TOOL_FETCH", value)
    with pytest.raises(ValidationError, match="lists no workspace for batch_tool_fetch"):
        OpenBoxConfig(**config_mod._apply_env_overrides({}))


@pytest.mark.parametrize("value", ["", " , "])
def test_empty_global_environment_scope_fails_before_opening_file_rollout(monkeypatch, value):
    monkeypatch.setenv("AGENT_TUNING_WORKSPACES", value)
    with pytest.raises(ValueError, match="AGENT_TUNING_WORKSPACES"):
        config_mod._apply_env_overrides({"agent_tuning": {"workspaces": ["ws_internal"]}})


def test_all_environment_rollout_accepts_case_and_whitespace(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_BATCH_TOOL_FETCH", " ALL ")
    assert config_mod._apply_env_overrides({})["agent_tuning"]["rollout"]["batch_tool_fetch"] == "all"


def test_the_whole_rollout_mapping_is_not_read_from_one_variable(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT", '{"batch_tool_fetch": "all"}')
    with pytest.raises(ValueError, match="AGENT_TUNING_ROLLOUT_<SWITCH>"):
        config_mod._apply_env_overrides({})
