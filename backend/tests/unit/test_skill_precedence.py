"""B5: one override rule for same-name Skills (skill/precedence.py).

The former registry order (nearest scope, then rank) let the backend's
built-ins beat user copies only by giving them a project scope and by the
provider id sorting first. The rule states the layers: built-in names are
reserved, then project > user > host-global.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from skill.provider import ScopeKey, SkillCandidate, SkillDefinition, SkillProviderSnapshot, SkillRegistry
from skill.skill_tool import build_skill_tools_with_listing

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
                                    scope=candidate_scope, locator=f"{self.id}:{name}", stable_id=f"{self.id}:{name}")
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
        "project-layer": shared + ("project-only",),
        "host-builtin": shared + ("builtin-and-user", "builtin-and-global"),
        "personal-user-library": shared + ("builtin-and-user", "library-and-container"),
        "wuying-scoped": shared + ("builtin-and-user", "library-and-container", "container-and-global"),
        "host-global": shared + ("builtin-and-global", "container-and-global"),
    }
    registry.register(Provider("project-layer", 100, "project", lambda scope: scope, names["project-layer"]))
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
async def test_built_in_names_are_reserved_and_otherwise_the_nearest_layer_wins():
    snapshot = await _registry().snapshot(ALICE)
    winners = _winners(snapshot)

    # A project directory Skill named like a built-in does not replace it.
    assert winners["shared"] == "host-builtin"
    for name in ("builtin-and-user", "builtin-and-global"):
        assert winners[name] == "host-builtin"
    assert winners["library-and-container"] == "personal-user-library"
    assert winners["container-and-global"] == "wuying-scoped"
    assert winners["project-only"] == "project-layer"
    messages = [d.message for d in snapshot.diagnostics if d.code == "skill_conflict" and d.skill == "shared"]
    assert any("'project-layer'" in m and "reserved built-in name" in m for m in messages)


@pytest.mark.asyncio
async def test_without_a_project_the_rule_does_not_hang_on_provider_id_order():
    # Same rank (200) and user scope: the former order picked the built-in only
    # because "host-builtin" sorts before "personal-user-library".
    registry = SkillRegistry(ttl_seconds=60)
    registry.register(Provider("zz-builtin", 200, "platform", lambda scope: scope.project_scope(), ("dup",)))
    registry.register(Provider("aa-library", 200, "user", lambda scope: scope.user_scope(), ("dup",)))
    assert _winners(await registry.snapshot(ScopeKey(user_id="alice")))["dup"] == "zz-builtin"


@pytest.mark.asyncio
async def test_the_snapshot_is_cached_and_kept_as_last_known_good_per_scope():
    registry = _registry()
    first = await registry.snapshot(ALICE)
    assert await registry.snapshot(ALICE) is first
    assert set(registry._lkg) == {ALICE}
    registry._invalidate_local(ALICE, drop_lkg=True)
    assert not registry._lkg


@pytest.mark.asyncio
async def test_providers_without_a_layer_keep_the_nearest_scope_order():
    registry = SkillRegistry(ttl_seconds=60)
    near = Provider("near", 500, None, lambda scope: scope, ("x",))
    far = Provider("far", 1, None, lambda scope: ScopeKey(), ("x",))
    registry.register(near)
    registry.register(far)
    assert _winners(await registry.snapshot(ALICE))["x"] == "near"


@pytest.mark.asyncio
async def test_the_skill_tool_lists_and_loads_the_selected_copy():
    loader, _search = await build_skill_tools_with_listing(None, [], scope_key=ALICE, registry=_registry())
    assert "shared from host-builtin" in loader.description
    assert "shared from project-layer" not in loader.description


async def test_the_skill_page_lists_the_built_in_and_the_shadowed_package(tmp_path, monkeypatch):
    """api/metadata.list_skills: the agent's winner first, then the packages it shadows.

    A desktop package a built-in shadows stays listed so the user can remove
    it; an operator copy that loses is not listed (it is not the user's).
    """
    from unittest.mock import AsyncMock

    from api import metadata

    def write(root, name, description):
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\nbody")

    checkout, operator = tmp_path / "checkout", tmp_path / "operator"
    write(checkout, "dev-browser", "built-in")
    write(operator, "ops", "operator only")
    write(operator, "mine", "operator copy")
    client = SimpleNamespace(list_skills=AsyncMock(return_value=[
        {"name": "dev-browser", "description": "user copy", "source": "container", "install_dir": "dev-browser"},
        {"name": "mine", "description": "mine", "source": "container", "install_dir": "mine"}]))
    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((operator,), (checkout,)))
    monkeypatch.setattr("light.video_templates.legacy_skill_names", AsyncMock(return_value=set()))
    monkeypatch.setattr("skill.user_library.list_owned_skills", AsyncMock(return_value=[]))
    monkeypatch.setattr("skill.user_library.annotate_installed_skills",
                        AsyncMock(side_effect=lambda _user, rows, _workspace: rows))
    monkeypatch.setattr("sandbox.manager.sandbox_manager.get_client_any", AsyncMock(return_value=client))
    listed = await metadata.list_skills({"user_id": "u1", "workspace_id": "ws_1"}, surface="workspace")
    assert [(row["name"], row["description"], row["provider"], row.get("shadowed_by")) for row in listed] == [
        ("dev-browser", "built-in", "host-builtin", None),
        ("dev-browser", "user copy", "wuying-scoped", "builtin"),
        ("mine", "mine", "wuying-scoped", None),
        ("ops", "operator only", "host-global", None)]
    # Reading the page never writes to the desktop.
    assert not hasattr(client, "install_skill_archive") or not client.install_skill_archive.await_count


@pytest.mark.asyncio
async def test_the_management_view_lists_every_package_once_with_its_owner():
    """The Skill page and status reports read the same snapshot as the agent, shadowed copies included."""
    from dataclasses import replace

    registry = _registry()
    # The personal library relabels a desktop row: one package, two providers.
    personal, desktop = registry._providers["personal-user-library"], registry._providers["wuying-scoped"]
    for provider in (personal, desktop):
        original = provider._candidates

        def same_package(scope, original=original):
            return tuple(replace(row, locator={"install_dir": row.name}, model_invocable=row.name != "shared")
                         for row in original(scope))
        provider._candidates = same_package
    personal.owner, desktop.owner = "personal", "desktop"
    snapshot = await registry.snapshot(ALICE)
    rows = [(row.skill.name, row.skill.provider_id, row.owner, row.shadowed_by, row.reserved)
            for row in snapshot.for_management()]
    assert rows == [
        ("builtin-and-global", "host-builtin", "platform", "", True),
        ("builtin-and-global", "host-global", "operator", "host-builtin", True),
        ("builtin-and-user", "host-builtin", "platform", "", True),
        ("builtin-and-user", "personal-user-library", "personal", "host-builtin", True),
        ("container-and-global", "wuying-scoped", "desktop", "", False),
        ("container-and-global", "host-global", "operator", "wuying-scoped", False),
        ("library-and-container", "personal-user-library", "personal", "", False),
        ("project-only", "project-layer", "desktop", "", False),
        ("shared", "host-builtin", "platform", "", True),
        ("shared", "project-layer", "desktop", "host-builtin", True),
        ("shared", "personal-user-library", "personal", "host-builtin", True),
        ("shared", "host-global", "operator", "host-builtin", True),
    ]
    # Rows neither surface may invoke stay listed for management.
    shared = next(row for row in snapshot.for_management()
                  if row.skill.provider_id == "personal-user-library" and row.skill.name == "shared")
    assert not shared.skill.model_invocable
    # Shadowed copies are not selections: the agent still loads only winners.
    assert snapshot.selection("shared").provider_id == "host-builtin"
