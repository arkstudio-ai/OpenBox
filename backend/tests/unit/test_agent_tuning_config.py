"""Rollout switches for changes not yet on everywhere."""

import json

import pytest
from pydantic import ValidationError

import core.config as config_mod
from core.config import AGENT_TUNING_SWITCHES, AgentTuningConfig, OpenBoxConfig, agent_tuning_enabled

#: The switches that remain after the evaluated prompt, tool-visibility and Skill switches were made permanent.
SWITCHES = ("light_finecut", "browser_prompt_on_demand", "tool_output_overflow_in_sandbox",
            "unified_model_channel_rules")

#: Switches gw2 still names in release 19702f65 that are now always on (A1-A3, A5, A6, B1, B4, B5).
RETIRED = ("relaxed_prompt", "consistent_prompt_rules", "tool_name_listing", "skill_reload_dedupe",
           "prune_stale_skill_copies", "unified_base_prompt", "batch_tool_fetch", "resident_tool_promotion",
           "unified_skill_registry")


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        cfg = OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields))
        monkeypatch.setattr(config_mod, "_config", cfg)
        return cfg

    return install


def test_every_switch_defaults_off(tuning):
    tuning()
    assert AGENT_TUNING_SWITCHES == set(SWITCHES) == set(AgentTuningConfig.model_fields) - {"workspaces", "rollout"}
    for name in AGENT_TUNING_SWITCHES:
        assert AgentTuningConfig.model_fields[name].default is False
        assert agent_tuning_enabled(name, "ws_any") is False


def test_switch_on_for_whole_deployment(tuning):
    tuning(browser_prompt_on_demand=True)
    assert agent_tuning_enabled("browser_prompt_on_demand", "ws_any") is True
    assert agent_tuning_enabled("browser_prompt_on_demand", None) is True
    assert agent_tuning_enabled("tool_output_overflow_in_sandbox", "ws_any") is False


@pytest.mark.parametrize("name", SWITCHES)
def test_switches_are_independent_and_follow_the_workspace_list(tuning, name):
    tuning(**{name: True})
    assert agent_tuning_enabled(name, "ws_any") is True
    for other in SWITCHES:
        if other != name:
            assert agent_tuning_enabled(other, "ws_any") is False
    tuning(**{name: True}, workspaces=["ws_internal"])
    assert agent_tuning_enabled(name, "ws_internal") is True
    assert agent_tuning_enabled(name, "ws_customer") is False
    assert agent_tuning_enabled(name, None) is False
    assert agent_tuning_enabled(name, "") is False


def test_unknown_switch_fails_loudly(tuning):
    tuning()
    with pytest.raises(KeyError):
        agent_tuning_enabled("browser_prompt_on_demnd", "ws")
    with pytest.raises(KeyError):
        agent_tuning_enabled("workspaces", "ws")
    with pytest.raises(KeyError):
        agent_tuning_enabled("rollout", "ws")


@pytest.mark.parametrize("name", RETIRED)
def test_retired_switches_are_gone(tuning, name):
    tuning()
    assert name not in AgentTuningConfig.model_fields
    with pytest.raises(KeyError):
        agent_tuning_enabled(name, "ws")


def test_environment_overrides(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_BROWSER_PROMPT_ON_DEMAND", "true")
    monkeypatch.setenv("AGENT_TUNING_WORKSPACES", "ws_a, ws_b")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {"browser_prompt_on_demand": True, "workspaces": ["ws_a", "ws_b"]}


@pytest.mark.parametrize("name", SWITCHES)
def test_every_switch_has_an_environment_override(monkeypatch, name):
    monkeypatch.setenv(f"AGENT_TUNING_{name.upper()}", "true")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {name: True}


def test_environment_override_rejects_non_boolean(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_BROWSER_PROMPT_ON_DEMAND", "yes")
    with pytest.raises(ValueError):
        config_mod._apply_env_overrides({})


def test_retired_switch_variables_and_fields_are_ignored(monkeypatch, config_files):
    """A deployment that still sets a retired switch keeps loading; the behaviour is on regardless."""
    monkeypatch.setenv("AGENT_TUNING_RELAXED_PROMPT", "true")
    config_files.project_file.write_text(json.dumps(
        {"agent_tuning": {**{name: True for name in RETIRED}, "light_finecut": True, "workspaces": ["ws_internal"]}}))
    tuning = config_mod.get_config().agent_tuning
    assert tuning.light_finecut is True
    assert agent_tuning_enabled("light_finecut", "ws_internal") is True
    assert agent_tuning_enabled("light_finecut", "ws_customer") is False


# Per-switch rollout lists: one switch at a time, in place of the shared ``workspaces``.

def test_rollout_list_gives_one_switch_its_own_workspaces(tuning):
    tuning(browser_prompt_on_demand=True, light_finecut=True, workspaces=["ws_internal"],
           rollout={"light_finecut": ["ws_pilot", "ws_customer"]})
    assert agent_tuning_enabled("light_finecut", "ws_pilot") is True
    assert agent_tuning_enabled("light_finecut", "ws_customer") is True
    assert agent_tuning_enabled("light_finecut", "ws_internal") is False  # its own list, not added to the shared one
    assert agent_tuning_enabled("light_finecut", None) is False
    assert agent_tuning_enabled("browser_prompt_on_demand", "ws_internal") is True  # no entry: the shared list
    assert agent_tuning_enabled("browser_prompt_on_demand", "ws_pilot") is False


def test_rollout_list_narrows_a_switch_of_a_deployment_wide_config(tuning):
    tuning(browser_prompt_on_demand=True, light_finecut=True, rollout={"light_finecut": ["ws_pilot"]})
    assert agent_tuning_enabled("light_finecut", "ws_pilot") is True
    assert agent_tuning_enabled("light_finecut", "ws_customer") is False
    assert agent_tuning_enabled("browser_prompt_on_demand", "ws_customer") is True
    assert agent_tuning_enabled("browser_prompt_on_demand", None) is True


def test_rollout_all_opens_one_switch_everywhere(tuning):
    tuning(browser_prompt_on_demand=True, light_finecut=True, workspaces=["ws_internal"],
           rollout={"light_finecut": "all"})
    assert agent_tuning_enabled("light_finecut", "ws_customer") is True
    assert agent_tuning_enabled("light_finecut", None) is True
    assert agent_tuning_enabled("browser_prompt_on_demand", "ws_customer") is False


def test_a_rollout_entry_does_not_turn_its_switch_on(tuning):
    tuning(workspaces=["ws_internal"], rollout={"light_finecut": "all", "browser_prompt_on_demand": ["ws_internal"]})
    assert agent_tuning_enabled("light_finecut", "ws_any") is False
    assert agent_tuning_enabled("browser_prompt_on_demand", "ws_internal") is False


@pytest.mark.parametrize("rollout", [
    {"browser_prompt_on_demnd": "all"}, {"workspaces": "all"}, {"rollout": ["ws_a"]},
    {"batch_tool_fetch": "all"},  # retired: remove the entry when the switch is deleted
])
def test_rollout_of_an_unknown_switch_fails_at_load(config_files, rollout):
    config_files.project_file.write_text(json.dumps({"agent_tuning": {
        "browser_prompt_on_demand": True, "rollout": rollout}}))
    with pytest.raises(ValidationError, match="unknown switches: " + next(iter(rollout))):
        config_mod.get_config()


@pytest.mark.parametrize("scope", [[], "ALL", "ws_a", None, {"ws_a": True}])
def test_rollout_scope_is_a_nonempty_list_or_all(scope):
    with pytest.raises(ValidationError):
        AgentTuningConfig(light_finecut=True, rollout={"light_finecut": scope})


def test_rollout_environment_overrides_replace_one_entry_each(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_LIGHT_FINECUT", "ws_a, ws_b")
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_UNIFIED_MODEL_CHANNEL_RULES", "all")
    data = config_mod._apply_env_overrides({"agent_tuning": {"light_finecut": True, "rollout": {
        "light_finecut": ["ws_file"], "browser_prompt_on_demand": "all"}}})
    assert data["agent_tuning"] == {"light_finecut": True, "rollout": {
        "light_finecut": ["ws_a", "ws_b"], "browser_prompt_on_demand": "all", "unified_model_channel_rules": "all"}}
    assert OpenBoxConfig(**data).agent_tuning.rollout["light_finecut"] == ["ws_a", "ws_b"]


def test_rollout_environment_override_of_an_unknown_switch_fails_at_load(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_RELAXED_PROMPT", "all")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {"rollout": {"relaxed_prompt": "all"}}
    with pytest.raises(ValidationError, match="unknown switches: relaxed_prompt"):
        OpenBoxConfig(**data)


@pytest.mark.parametrize("value", ["", " , "])
def test_rollout_environment_override_without_workspaces_fails_at_load(monkeypatch, value):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_LIGHT_FINECUT", value)
    with pytest.raises(ValidationError, match="lists no workspace for light_finecut"):
        OpenBoxConfig(**config_mod._apply_env_overrides({}))


@pytest.mark.parametrize("value", ["", " , "])
def test_empty_global_environment_scope_fails_before_opening_file_rollout(monkeypatch, value):
    monkeypatch.setenv("AGENT_TUNING_WORKSPACES", value)
    with pytest.raises(ValueError, match="AGENT_TUNING_WORKSPACES"):
        config_mod._apply_env_overrides({"agent_tuning": {"workspaces": ["ws_internal"]}})


def test_all_environment_rollout_accepts_case_and_whitespace(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT_LIGHT_FINECUT", " ALL ")
    assert config_mod._apply_env_overrides({})["agent_tuning"]["rollout"]["light_finecut"] == "all"


def test_the_whole_rollout_mapping_is_not_read_from_one_variable(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_ROLLOUT", '{"light_finecut": "all"}')
    with pytest.raises(ValueError, match="AGENT_TUNING_ROLLOUT_<SWITCH>"):
        config_mod._apply_env_overrides({})
