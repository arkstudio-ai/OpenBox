"""B5: one override rule for same-name Skills (skill/precedence.py).

The legacy registry order (nearest scope, then rank) let the backend's
built-ins beat user copies only by giving them a project scope and by the
provider id sorting first. The unified rule states the layers: built-in names
are reserved, then project > user > host-global.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import core.config as config_mod
from core.config import AgentTuningConfig, OpenBoxConfig
from skill.precedence import merge_listing, precedence_for
from skill.provider import ScopeKey, SkillCandidate, SkillDefinition, SkillProviderSnapshot, SkillRegistry
from tool.skill_tool import build_skill_tools_with_listing

ALICE = ScopeKey(user_id="alice", project_id="p1", workdir="/workspace/p1")


class Provider:
    """A registry provider with the default registry's id, rank, layer and candidate scope."""

    def __init__(self, provider_id, rank, layer, scope, names):
        self.id, self.rank, self.layer = provider_id, rank, layer
        self._scope, self._names = scope, names
        self.generation = 1

    def _candidates(self, scope):
        candidate_scope = self._scope(scope)
        return tuple(SkillCandidate(name=name, description=f"{name} from {self.id}", source=self.id,
                                    scope=candidate_scope, locator=name, stable_id=f"{self.id}:{name}")
                     for name in self._names)

    async def revision(self, scope):
        return f"r{self.generation}"

    async def observe(self, scope):
        return SkillProviderSnapshot(self._candidates(scope), True, f"r{self.generation}")

    async def list(self, scope):
        return self._candidates(scope)

    async def load(self, scope, candidate, *, revision):
        return SkillDefinition(name=candidate.name, description=candidate.description,
                               source=candidate.source, content=f"body from {self.id}")

    def invalidate(self, scope=None):
        self.generation += 1

    async def dispose(self):
        return None


def _registry(shared=("shared",)):
    registry = SkillRegistry(ttl_seconds=60)
    names = {
        "host-project": shared + ("project-only",),
        "host-builtin": shared + ("builtin-and-user", "builtin-and-global"),
        "personal-user-library": shared + ("builtin-and-user", "library-and-container"),
        "wuying-scoped": shared + ("builtin-and-user", "library-and-container", "container-and-global"),
        "host-global": shared + ("builtin-and-global", "container-and-global"),
    }
    registry.register(Provider("host-project", 100, "project", lambda scope: scope, names["host-project"]))
    registry.register(Provider("host-builtin", 200, "platform", lambda scope: scope.project_scope(),
                               names["host-builtin"]))
    registry.register(Provider("personal-user-library", 200, "user", lambda scope: scope.user_scope(),
                               names["personal-user-library"]))
    registry.register(Provider("wuying-scoped", 400, "user", lambda scope: scope.user_scope(),
                               names["wuying-scoped"]))
    registry.register(Provider("host-global", 600, "global", lambda scope: ScopeKey(), names["host-global"]))
    return registry


def _winners(snapshot):
    return {skill.name: skill.provider_id for skill in snapshot.skills}


@pytest.mark.asyncio
async def test_unified_rule_reserves_built_in_names_and_otherwise_keeps_the_legacy_winner():
    registry = _registry()
    legacy = _winners(await registry.snapshot(ALICE))
    unified_snapshot = await registry.snapshot(ALICE, precedence="unified")
    unified = _winners(unified_snapshot)

    # The only disagreement: a project directory Skill named like a built-in.
    assert legacy["shared"] == "host-project"
    assert unified["shared"] == "host-builtin"
    for name in ("builtin-and-user", "builtin-and-global"):
        assert legacy[name] == unified[name] == "host-builtin"
    assert legacy["library-and-container"] == unified["library-and-container"] == "personal-user-library"
    assert legacy["container-and-global"] == unified["container-and-global"] == "wuying-scoped"
    assert legacy["project-only"] == unified["project-only"] == "host-project"
    messages = [d.message for d in unified_snapshot.diagnostics if d.code == "skill_conflict" and d.skill == "shared"]
    assert any("'host-project'" in m and "reserved built-in name" in m for m in messages)


@pytest.mark.asyncio
async def test_without_a_project_the_rule_no_longer_hangs_on_provider_id_order():
    # Same rank (200) and user scope: legacy picked the built-in only because
    # "host-builtin" sorts before "personal-user-library".
    registry = SkillRegistry(ttl_seconds=60)
    registry.register(Provider("zz-builtin", 200, "platform", lambda scope: scope.project_scope(), ("dup",)))
    registry.register(Provider("aa-library", 200, "user", lambda scope: scope.user_scope(), ("dup",)))
    scope = ScopeKey(user_id="alice")
    assert _winners(await registry.snapshot(scope))["dup"] == "aa-library"
    assert _winners(await registry.snapshot(scope, precedence="unified"))["dup"] == "zz-builtin"


@pytest.mark.asyncio
async def test_each_rule_keeps_its_own_cache_and_last_known_good():
    registry = _registry()
    first = await registry.snapshot(ALICE, precedence="unified")
    legacy = await registry.snapshot(ALICE)
    again = await registry.snapshot(ALICE, precedence="unified")
    assert again is first
    assert _winners(legacy)["shared"] == "host-project"
    assert set(registry._lkg) == {ALICE, (ALICE, "unified")}
    registry._invalidate_local(ALICE, drop_lkg=True)
    assert not registry._lkg


@pytest.mark.asyncio
async def test_providers_without_a_layer_keep_the_nearest_scope_order():
    registry = SkillRegistry(ttl_seconds=60)
    near = Provider("near", 500, None, lambda scope: scope, ("x",))
    far = Provider("far", 1, None, lambda scope: ScopeKey(), ("x",))
    registry.register(near)
    registry.register(far)
    assert _winners(await registry.snapshot(ALICE, precedence="unified"))["x"] == "near"


@pytest.mark.asyncio
async def test_unknown_rule_is_refused():
    with pytest.raises(ValueError):
        await _registry().snapshot(ALICE, precedence="newest")


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        monkeypatch.setattr(config_mod, "_config", OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields)))

    return install


def test_the_switch_selects_the_rule_per_workspace(tuning):
    tuning()
    assert precedence_for("ws") == "legacy"
    tuning(unified_skill_registry=True, workspaces=["ws_internal"])
    assert precedence_for("ws_internal") == "unified"
    assert precedence_for("ws_customer") == "legacy"
    assert precedence_for(None) == "legacy"


@pytest.mark.asyncio
@pytest.mark.parametrize("switch, winner", [(False, "host-project"), (True, "host-builtin")])
async def test_the_skill_tool_lists_and_loads_the_selected_copy(tuning, switch, winner):
    tuning(unified_skill_registry=switch)
    registry = _registry()
    loader, _search = await build_skill_tools_with_listing(
        None, [], scope_key=ALICE, registry=registry, workspace_id="ws")
    assert f"shared from {winner}" in loader.description
    other = "host-builtin" if winner == "host-project" else "host-project"
    assert f"shared from {other}" not in loader.description


def test_the_app_listing_follows_the_same_rule():
    container = [
        {"name": "dev-browser", "description": "user copy", "source": "container", "install_dir": "dev-browser"},
        {"name": "mine", "description": "mine", "source": "container"},
    ]
    host = [
        SimpleNamespace(name="dev-browser", description="built-in", source="project"),
        SimpleNamespace(name="mine", description="operator copy", source="global"),
        SimpleNamespace(name="ops", description="operator only", source="global"),
    ]
    legacy = merge_listing(container, host, precedence="legacy")
    assert [(row["name"], row["description"]) for row in legacy] == [
        ("dev-browser", "user copy"), ("mine", "mine"), ("ops", "operator only")]
    unified = merge_listing(container, host, precedence="unified")
    assert [(row["name"], row["description"], row.get("shadowed_by")) for row in unified] == [
        ("dev-browser", "built-in", None), ("mine", "mine", None), ("ops", "operator only", None),
        ("dev-browser", "user copy", "builtin")]


@pytest.mark.parametrize("enabled_for, expected", [
    (None, [("dev-browser", "user copy", None), ("ops", "operator only", None)]),
    (["ws_other"], [("dev-browser", "user copy", None), ("ops", "operator only", None)]),
    (["ws_1"], [("dev-browser", "built-in", None), ("ops", "operator only", None),
                ("dev-browser", "user copy", "builtin")]),
])
async def test_the_skill_page_uses_the_unified_rule_only_where_the_switch_is_on(
        tuning, monkeypatch, enabled_for, expected):
    """api/metadata.list_skills: the container row wins unless unified_skill_registry is on for the workspace."""
    from unittest.mock import AsyncMock

    from api import metadata
    if enabled_for is None:
        tuning()
    else:
        tuning(unified_skill_registry=True, workspaces=enabled_for)
    client = SimpleNamespace(list_skills=AsyncMock(return_value=[
        {"name": "dev-browser", "description": "user copy", "source": "container"}]))
    monkeypatch.setattr("light.video_templates.legacy_skill_names", AsyncMock(return_value=set()))
    monkeypatch.setattr("skill.user_library.list_owned_skills", AsyncMock(side_effect=RuntimeError("no db")))
    monkeypatch.setattr("sandbox.manager.sandbox_manager.get_client_any", AsyncMock(return_value=client))
    monkeypatch.setattr("skill.skill.list_skills", AsyncMock(return_value=[
        SimpleNamespace(name="dev-browser", description="built-in", source="project"),
        SimpleNamespace(name="ops", description="operator only", source="global")]))
    listed = await metadata.list_skills({"user_id": "u1", "workspace_id": "ws_1"}, surface="workspace")
    assert [(row["name"], row["description"], row.get("shadowed_by")) for row in listed] == expected
