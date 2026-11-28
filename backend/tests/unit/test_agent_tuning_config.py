"""Rollout switches for the step-1 prompt and skill-loading changes."""

import pytest

import core.config as config_mod
from core.config import AgentTuningConfig, OpenBoxConfig, agent_tuning_enabled


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        cfg = OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields))
        monkeypatch.setattr(config_mod, "_config", cfg)
        return cfg

    return install


def test_every_switch_defaults_off(tuning):
    tuning()
    for name in AgentTuningConfig.model_fields:
        if name == "workspaces":
            continue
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


def test_environment_overrides(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_RELAXED_PROMPT", "true")
    monkeypatch.setenv("AGENT_TUNING_WORKSPACES", "ws_a, ws_b")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {"relaxed_prompt": True, "workspaces": ["ws_a", "ws_b"]}


#: Round 2 prompt-structure switches (B1, B2, B6 in docs/KERNEL_DSH_COMPARISON_20261128.md section 21).
PROMPT_STRUCTURE_SWITCHES = ("unified_base_prompt", "browser_prompt_on_demand", "stable_prompt_prefix")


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
    monkeypatch.setenv("AGENT_TUNING_STABLE_PROMPT_PREFIX", "true")
    data = config_mod._apply_env_overrides({})
    assert data["agent_tuning"] == {"unified_base_prompt": True, "browser_prompt_on_demand": False,
                                    "stable_prompt_prefix": True}


def test_environment_override_rejects_non_boolean(monkeypatch):
    monkeypatch.setenv("AGENT_TUNING_RELAXED_PROMPT", "yes")
    with pytest.raises(ValueError):
        config_mod._apply_env_overrides({})


# Round 2 (docs/KERNEL_DSH_COMPARISON_20261128.md section 21, table B: B3-B5).
ROUND_TWO_SWITCHES = ("domain_intent_packs", "batch_tool_fetch", "resident_tool_promotion",
                      "unified_skill_registry")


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


# Round 2 wave 2 cleanup (docs/kernel-refactor/cleanup-round2.md).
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
