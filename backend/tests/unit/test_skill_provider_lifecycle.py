"""Scoped Skill provider, cache, merge and load lifecycle contracts."""
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from project.workspace import user_scope_for_identity
from skill.tool_catalog import attach_skill_listing
from skill.provider import (
    HostFilesystemSkillProvider,
    PersonalLibrarySkillProvider,
    SandboxCatalogueSkillProvider,
    ScopeKey,
    SkillCandidate,
    SkillCatalogSnapshot,
    SkillDefinition,
    SkillProviderSnapshot,
    SkillRegistry,
    SkillScopeMismatch,
    SkillSnapshotStale,
    catalogue_observation,
)
from skill.skill_tool import build_skill_tools_with_listing, skill_tool
from tool.framework.tool import ToolContext


class MemoryProvider:
    def __init__(
        self,
        provider_id: str,
        rank: int,
        candidates: list[SkillCandidate] | None = None,
    ) -> None:
        self.id = provider_id
        self.rank = rank
        self.candidates = list(candidates or [])
        self.generation = 1
        self.complete = True
        self.available = True
        self.observe_calls = 0
        self.disposed = False
        self.gate: asyncio.Event | None = None

    async def revision(self, scope: ScopeKey) -> str:
        return f"r{self.generation}"

    async def observe(self, scope: ScopeKey) -> SkillProviderSnapshot:
        self.observe_calls += 1
        if self.gate is not None:
            await self.gate.wait()
        visible = [
            candidate
            for candidate in self.candidates
            if (
                (not candidate.scope.user_id or candidate.scope.user_id == scope.user_id)
                and (
                    not candidate.scope.project_id
                    or candidate.scope.project_id == scope.project_id
                )
                and (
                    not candidate.scope.workdir
                    or candidate.scope.workdir == scope.workdir
                )
            )
        ]
        return SkillProviderSnapshot(
            tuple(visible),
            self.complete,
            f"r{self.generation}",
            available=self.available,
        )

    async def list(self, scope: ScopeKey):
        return (await self.observe(scope)).candidates

    async def load(
        self,
        scope: ScopeKey,
        candidate: SkillCandidate,
        *,
        revision: str,
    ) -> SkillDefinition | None:
        if revision != f"r{self.generation}":
            raise SkillSnapshotStale("changed")
        return SkillDefinition(
            name=candidate.name,
            description=candidate.description,
            source=candidate.source,
            content=f"body:{self.id}:{candidate.stable_id}",
        )

    def invalidate(self, scope: ScopeKey | None = None) -> None:
        self.generation += 1

    async def dispose(self) -> None:
        self.disposed = True


def candidate(
    name: str,
    scope: ScopeKey,
    *,
    source: str = "test",
    stable_id: str | None = None,
    trust: str = "sandbox",
) -> SkillCandidate:
    return SkillCandidate(
        name=name,
        description=f"description:{stable_id or name}",
        source=source,
        scope=scope,
        locator=stable_id or name,
        stable_id=stable_id or name,
        trust=trust,
    )


@pytest.mark.asyncio
async def test_nearest_scope_shadows_without_cross_user_or_project_leakage():
    global_provider = MemoryProvider(
        "global", 100, [candidate("same", ScopeKey(), stable_id="global")]
    )
    user_provider = MemoryProvider(
        "user",
        100,
        [
            candidate("same", ScopeKey(user_id="alice"), stable_id="alice"),
            candidate("same", ScopeKey(user_id="bob"), stable_id="bob"),
        ],
    )
    project_provider = MemoryProvider(
        "project",
        100,
        [
            candidate(
                "same",
                ScopeKey(user_id="alice", project_id="p1"),
                stable_id="alice-p1",
            ),
            candidate(
                "same",
                ScopeKey(user_id="alice", project_id="p2"),
                stable_id="alice-p2",
            ),
        ],
    )
    registry = SkillRegistry()
    registry.register(project_provider)
    registry.register(global_provider)
    registry.register(user_provider)

    alice_p1 = await registry.snapshot(
        ScopeKey(user_id="alice", project_id="p1", workdir="/workspace/alice/p1")
    )
    alice_p2 = await registry.snapshot(
        ScopeKey(user_id="alice", project_id="p2", workdir="/workspace/alice/p2")
    )
    bob = await registry.snapshot(
        ScopeKey(user_id="bob", project_id="p1", workdir="/workspace/bob/p1")
    )

    assert alice_p1.selection("same").candidate.stable_id == "alice-p1"
    assert alice_p2.selection("same").candidate.stable_id == "alice-p2"
    assert bob.selection("same").candidate.stable_id == "bob"
    assert alice_p1.revision != alice_p2.revision


@pytest.mark.asyncio
async def test_same_scope_uses_rank_then_provider_id_not_registration_order():
    scope = ScopeKey(user_id="u")
    zulu = MemoryProvider("zulu", 20, [candidate("same", scope, stable_id="z")])
    alpha = MemoryProvider("alpha", 20, [candidate("same", scope, stable_id="a")])
    ranked = MemoryProvider("ranked", 10, [candidate("rank", scope, stable_id="r")])
    later = MemoryProvider("later", 30, [candidate("rank", scope, stable_id="l")])
    registry = SkillRegistry()
    for provider in (zulu, later, alpha, ranked):
        registry.register(provider)

    snapshot = await registry.snapshot(scope)

    assert snapshot.selection("same").provider_id == "alpha"
    assert snapshot.selection("rank").provider_id == "ranked"
    assert sum(item.code == "skill_conflict" for item in snapshot.diagnostics) == 2


@pytest.mark.asyncio
async def test_incomplete_observation_never_replaces_last_known_good():
    scope = ScopeKey(user_id="u")
    provider = MemoryProvider("memory", 10, [candidate("old", scope)])
    registry = SkillRegistry(ttl_seconds=0)
    registry.register(provider)
    complete = await registry.snapshot(scope)
    assert complete.complete and [skill.name for skill in complete.skills] == ["old"]

    provider.candidates = [candidate("partial", scope)]
    provider.complete = False
    provider.available = False
    provider.generation += 1
    incomplete = await registry.snapshot(scope)

    assert not incomplete.complete and incomplete.stale and incomplete.available
    assert [skill.name for skill in incomplete.skills] == ["old"]


@pytest.mark.asyncio
async def test_cold_incomplete_provider_is_explicitly_unavailable():
    scope = ScopeKey(user_id="u")
    provider = MemoryProvider("memory", 10, [candidate("partial", scope)])
    provider.complete = False
    provider.available = False
    registry = SkillRegistry()
    registry.register(provider)

    snapshot = await registry.snapshot(scope)

    assert not snapshot.complete
    assert not snapshot.available
    assert snapshot.skills == ()


@pytest.mark.asyncio
async def test_revision_invalidation_refreshes_and_load_rejects_toctou():
    scope = ScopeKey(user_id="u")
    provider = MemoryProvider("memory", 10, [candidate("one", scope)])
    registry = SkillRegistry(ttl_seconds=60)
    registry.register(provider)
    old = await registry.snapshot(scope)

    provider.candidates = [candidate("two", scope)]
    registry.invalidate("memory", scope)
    new = await registry.snapshot(scope)

    assert [skill.name for skill in new.skills] == ["two"]
    with pytest.raises(SkillSnapshotStale):
        await registry.load(old, "one", scope=scope)


@pytest.mark.asyncio
async def test_model_loader_is_bound_to_the_advertised_provider_revision():
    scope = ScopeKey(user_id="u", project_id="p", workdir="/workspace/u/p")
    provider = MemoryProvider("memory", 10, [candidate("one", scope)])
    registry = SkillRegistry()
    registry.register(provider)
    tool, search = await build_skill_tools_with_listing(
        None,
        [],
        scope_key=scope,
        registry=registry,
    )
    assert search is None
    ctx = ToolContext(
        user_id="u",
        project_id="p",
        workdir="/workspace/u/p",
    )

    loaded = await tool.execute({"skill": "one"}, ctx)
    assert "body:memory:one" in loaded.output
    assert loaded.metadata["provider"] == "memory"

    provider.generation += 1
    stale = await tool.execute({"skill": "one"}, ctx)
    assert stale.metadata["error"] == "skill_snapshot_stale"


@pytest.mark.asyncio
async def test_concurrent_observers_share_one_inflight_collection():
    scope = ScopeKey(user_id="u")
    provider = MemoryProvider("memory", 10, [candidate("one", scope)])
    provider.gate = asyncio.Event()
    registry = SkillRegistry()
    registry.register(provider)

    reads = [asyncio.create_task(registry.snapshot(scope)) for _ in range(20)]
    await asyncio.sleep(0)
    provider.gate.set()
    snapshots = await asyncio.gather(*reads)

    assert provider.observe_calls == 1
    assert len({snapshot.revision for snapshot in snapshots}) == 1


@pytest.mark.asyncio
async def test_bounded_ttl_is_only_a_fallback_after_revision_key_hit():
    now = [0.0]
    scope = ScopeKey(user_id="u")
    provider = MemoryProvider("memory", 10, [candidate("one", scope)])
    registry = SkillRegistry(ttl_seconds=2, clock=lambda: now[0])
    registry.register(provider)

    await registry.snapshot(scope)
    await registry.snapshot(scope)
    assert provider.observe_calls == 1

    now[0] = 2.1
    await registry.snapshot(scope)
    assert provider.observe_calls == 2


@pytest.mark.asyncio
async def test_lkg_is_bounded_by_the_registry_cache_limit():
    provider = MemoryProvider(
        "memory", 10, [candidate("one", ScopeKey(), stable_id="global")]
    )
    registry = SkillRegistry(ttl_seconds=0, max_cache_entries=2)
    registry.register(provider)
    scopes = [ScopeKey(user_id=user) for user in ("a", "b", "c")]
    for scope in scopes:
        assert (await registry.snapshot(scope)).complete

    provider.complete = False
    provider.available = False
    provider.generation += 1
    evicted = await registry.snapshot(scopes[0])
    retained = await registry.snapshot(scopes[2])

    assert not evicted.available and evicted.skills == ()
    assert retained.available and retained.stale


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"name": "x" * 501},
        {"description": "x" * 502},
        {"source": "x" * 129},
        {"stable_id": "x" * 2_049},
        {"locator": {"payload": "x" * 4_097}},
        {"allowed_tools": tuple(f"tool-{index}" for index in range(65))},
        {"metadata": {"payload": "x" * 8_193}},
    ],
)
async def test_candidate_directory_fields_are_bounded(change):
    scope = ScopeKey(user_id="u")
    raw = candidate("valid", scope)
    bounded = replace(raw, **change)
    provider = MemoryProvider("memory", 10, [bounded])
    registry = SkillRegistry()
    registry.register(provider)

    snapshot = await registry.snapshot(scope)
    assert not snapshot.available
    assert snapshot.skills == ()
    assert any(item.code == "provider_snapshot_rejected" for item in snapshot.diagnostics)


@pytest.mark.asyncio
async def test_malformed_scoped_provider_fails_skill_capability_closed():
    scope = ScopeKey(user_id="u")
    provider = MemoryProvider(
        "memory",
        10,
        [replace(candidate("valid", scope), metadata={"payload": "x" * 9_000})],
    )
    registry = SkillRegistry()
    registry.register(provider)

    tools = await attach_skill_listing(
        {"skill": skill_tool},
        None,
        [],
        scope_key=scope,
        skill_registry=registry,
    )

    assert "skill" not in tools


@pytest.mark.asyncio
async def test_malformed_refresh_keeps_warm_lkg_instead_of_partial_view():
    scope = ScopeKey(user_id="u")
    provider = MemoryProvider("memory", 10, [candidate("old", scope)])
    registry = SkillRegistry(ttl_seconds=0)
    registry.register(provider)
    assert (await registry.snapshot(scope)).complete

    provider.candidates = [
        replace(candidate("new", scope), metadata={"payload": "x" * 9_000})
    ]
    provider.generation += 1
    stale = await registry.snapshot(scope)

    assert stale.available and stale.stale and not stale.complete
    assert [skill.name for skill in stale.skills] == ["old"]


@pytest.mark.asyncio
async def test_unregister_and_registry_dispose_are_isolated_and_idempotent():
    one = MemoryProvider("one", 10)
    two = MemoryProvider("two", 10)
    first = SkillRegistry()
    second = SkillRegistry()
    unregister = first.register(one)
    second.register(two)

    await unregister()
    await unregister()
    assert one.disposed and first.provider_ids == ()
    assert second.provider_ids == ("two",)

    await first.dispose()
    await first.dispose()
    await second.dispose()
    assert two.disposed


@pytest.fixture
def closing_provider(monkeypatch):
    provider = MemoryProvider("one", 10)
    registry = SkillRegistry()
    registry.register(provider)
    entered, finish = asyncio.Event(), asyncio.Event()

    count = 0

    async def close():
        nonlocal count
        count += 1
        entered.set()
        await finish.wait()
        provider.disposed = True

    monkeypatch.setattr(provider, "dispose", close)
    yield registry, provider, entered, finish
    assert count == 1


@pytest.mark.parametrize("cancel_first", [False, True])
async def test_concurrent_dispose_waits_for_provider_teardown(closing_provider, cancel_first):
    registry, provider, entered, finish = closing_provider
    first = asyncio.create_task(registry.dispose())
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(registry.dispose())
    try:
        if cancel_first:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        await asyncio.sleep(0)
        assert not second.done()
    finally:
        finish.set()
        await asyncio.gather(first, second, return_exceptions=True)
    assert provider.disposed


async def test_unregister_hands_unfinished_cleanup_to_the_closing_registry(closing_provider):
    registry, provider, entered, finish = closing_provider
    removal = asyncio.create_task(registry.unregister(provider.id))
    await asyncio.wait_for(entered.wait(), 2)
    removal.cancel()
    with pytest.raises(asyncio.CancelledError):
        await removal
    closing = asyncio.create_task(registry.dispose())
    try:
        await asyncio.sleep(0)
        assert not closing.done()
    finally:
        finish.set()
        await closing
    assert provider.disposed


async def test_old_teardown_preserves_replacement_sandbox_registry(closing_provider):
    from types import SimpleNamespace
    from skill.provider import dispose_skill_registry_for, skill_registry_for

    old, _, entered, finish = closing_provider
    sandbox = SimpleNamespace(_openbox_skill_registry=old)
    closing = asyncio.create_task(dispose_skill_registry_for(sandbox))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        replacement = skill_registry_for(sandbox)
        assert replacement is not old
    finally:
        finish.set()
        await closing
    try:
        assert getattr(sandbox, "_openbox_skill_registry", None) is replacement
    finally:
        await replacement.dispose()


@dataclass(frozen=True)
class _State:
    availability: str
    snapshot: dict | None


class ScopedSandbox:
    def __init__(self, user_id: str):
        self.user_scope = user_scope_for_identity(user_id)
        self.generation = "g1"

    async def get_catalogue_projection_state(self):
        return _State(
            "available",
            {
                "skills_generation": self.generation,
                "skills": [
                    {
                        "name": "remote",
                        "description": "remote skill",
                        "source": "container",
                        "install_dir": "remote",
                        "package_digest": "d1",
                    }
                ],
            },
        )

    async def get_skill(self, name: str):
        return {
            "name": "remote",
            "description": "remote skill",
            "source": "container",
            "install_dir": "remote",
            "content": "remote body",
            "base_dir": f"/data/skills/{self.user_scope}/remote",
            "files": [],
        }


@pytest.mark.asyncio
async def test_sandbox_provider_refuses_cross_tenant_observe_and_load():
    sandbox = ScopedSandbox("alice")
    provider = SandboxCatalogueSkillProvider(sandbox)
    registry = SkillRegistry()
    registry.register(provider)
    alice = ScopeKey(user_id="alice")
    snapshot = await registry.snapshot(alice)
    assert snapshot.available and [skill.name for skill in snapshot.skills] == ["remote"]

    with pytest.raises(SkillScopeMismatch):
        await registry.load(snapshot, "remote", scope=ScopeKey(user_id="bob"))

    bob = await registry.snapshot(ScopeKey(user_id="bob"))
    assert not bob.available and bob.skills == ()


@pytest.mark.asyncio
async def test_legacy_unscoped_sandbox_object_binds_to_its_first_user():
    sandbox = ScopedSandbox("alice")
    sandbox.user_scope = ""
    provider = SandboxCatalogueSkillProvider(sandbox)

    assert (await provider.observe(ScopeKey(user_id="alice"))).available
    with pytest.raises(SkillScopeMismatch):
        await provider.observe(ScopeKey(user_id="bob"))


async def test_unversioned_catalogue_keeps_the_same_selection_until_its_rows_change():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    rows = [{"name": "inventory", "description": "Count stock"}]
    sandbox = SimpleNamespace(
        list_skills=AsyncMock(return_value=rows),
        get_skill=AsyncMock(return_value={"name": "inventory", "content": "Read the ledger"}),
    )
    provider = SandboxCatalogueSkillProvider(sandbox)
    scope = ScopeKey(user_id="alice")
    with catalogue_observation(sandbox, "stale", {"skills": rows}):
        selected = await provider.observe(scope)
    candidate, = selected.candidates
    loaded = await provider.load(scope, candidate, revision=selected.revision)
    assert loaded.content == "Read the ledger"

    rows[0]["package_digest"] = "replacement"
    with pytest.raises(SkillSnapshotStale):
        await provider.load(scope, candidate, revision=selected.revision)
    sandbox.get_skill.assert_awaited_once_with("inventory")


@pytest.mark.asyncio
async def test_personal_library_is_a_ranked_user_provider_not_an_ad_hoc_merge():
    sandbox = ScopedSandbox("alice")
    remote = SandboxCatalogueSkillProvider(sandbox)

    async def owned(user_id: str):
        assert user_id == "alice"
        return [
            {
                "id": "library-1",
                "name": "remote",
                "install_dir": "remote",
                "version": 3,
                "lifecycle_generation": 1,
            }
        ]

    personal = PersonalLibrarySkillProvider(remote, list_owned=owned)
    registry = SkillRegistry()
    registry.register(remote)
    registry.register(personal)

    snapshot = await registry.snapshot(ScopeKey(user_id="alice"))

    assert snapshot.selection("remote").provider_id == "personal-user-library"
    assert snapshot.skills[0].source == "personal"
    assert any(item.code == "skill_conflict" for item in snapshot.diagnostics)


def _write_skill(root: Path, description: str) -> None:
    target = root / ".openbox" / "skills" / "demo"
    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(
        f"---\nname: demo\ndescription: {description}\n---\n{description}",
        encoding="utf-8",
    )


def _checkout_provider(root: Path) -> HostFilesystemSkillProvider:
    return HostFilesystemSkillProvider("project", 10, project=True, roots=[root / ".openbox" / "skills"])


@pytest.mark.asyncio
async def test_the_default_registry_does_not_scan_a_session_workdir_on_the_host(tmp_path, monkeypatch):
    """A session's project directory is in its sandbox; a same-path host directory is not its Skills."""
    from skill.provider import create_default_skill_registry

    _write_skill(tmp_path / "workdir", "workdir copy")
    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), ()))
    registry = create_default_skill_registry(None)
    try:
        snapshot = await registry.snapshot(ScopeKey(user_id="u", project_id="p", workdir=str(tmp_path / "workdir")))
    finally:
        await registry.dispose()
    assert registry.provider_ids == ()
    assert snapshot.skills == ()


@pytest.mark.asyncio
async def test_registered_sources_are_assembled_in_registration_order(monkeypatch):
    """The production plugins' standard sources come first, in their order; a later registration follows them."""
    from types import SimpleNamespace

    from skill.provider import create_default_skill_registry, register_standard_providers
    from skill.providers import provider_factories, register_provider

    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), ()))
    seen = []

    def recorder(sandbox, made):
        seen.append((sandbox, tuple(provider.id for provider in made)))

    unregister = register_provider(recorder)
    sandbox = SimpleNamespace()
    try:
        # Every assembly of the production plugins repeats the standard
        # registration; that keeps each factory where it was.
        register_standard_providers()
        assert provider_factories()[-1] is recorder
        registries = [create_default_skill_registry(sandbox), create_default_skill_registry(None)]
    finally:
        unregister()
    for registry in registries:
        await registry.dispose()
    assert seen == [
        (sandbox, ("host-global", "host-builtin", "wuying-scoped", "personal-user-library")),
        (None, ("host-global", "host-builtin")),
    ]
    assert recorder not in provider_factories()


@pytest.mark.asyncio
async def test_a_registered_source_reaches_the_snapshot_and_the_management_view(monkeypatch):
    from skill.provider import skill_registry_for
    from skill.providers import register_provider

    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), ()))
    scope = ScopeKey(user_id="u")
    templates = MemoryProvider("video-templates", 300, [candidate("intro-cut", scope.user_scope())])
    unregister = register_provider(lambda sandbox, made: templates)
    try:
        registry = skill_registry_for(None)
    finally:
        unregister()
    try:
        snapshot = await registry.snapshot(scope)
        loaded = await registry.load(snapshot, "intro-cut", scope=scope)
    finally:
        await registry.dispose()
    assert [(row.name, row.provider_id) for row in snapshot.for_invocation().skills] == [
        ("intro-cut", "video-templates")]
    assert [(row.skill.name, row.skill.provider_id, row.owner) for row in snapshot.for_management()] == [
        ("intro-cut", "video-templates", "desktop")]
    assert loaded.content == "body:video-templates:intro-cut"
    assert templates.disposed


@pytest.mark.asyncio
async def test_host_load_checks_revision_once_on_both_sides_and_refuses_a_race(tmp_path, monkeypatch):
    import threading

    from skill.providers import host as module
    from db.read_memo import ReadMemo, reading

    _write_skill(tmp_path, "first")
    provider = _checkout_provider(tmp_path)
    registry = SkillRegistry()
    registry.register(provider)
    scope = ScopeKey(user_id="owner", project_id="project", workdir=str(tmp_path))
    loop_thread = threading.get_ident()
    read_manifest = module._read_host_manifest
    body_threads = []

    def read_on_worker(*args):
        body_threads.append(threading.get_ident())
        return read_manifest(*args)

    monkeypatch.setattr(module, "_read_host_manifest", read_on_worker)
    fingerprints = []
    fingerprint = module._host_fingerprint

    def count(*args, **kwargs):
        fingerprints.append(None)
        return fingerprint(*args, **kwargs)

    monkeypatch.setattr(module, "_host_fingerprint", count)
    with reading(ReadMemo()):
        snapshot = await registry.snapshot(scope)
        assert len(fingerprints) == 2  # Preflight inventory + verification after parsing.
        body_threads.clear()
        for load in (
            lambda: registry.load(snapshot, "demo"),
            lambda: provider.load(scope, snapshot.selection("demo").candidate,
                                  revision=snapshot.selection("demo").provider_revision),
        ):
            fingerprints.clear()
            assert (await load()).content == "first"
            assert len(fingerprints) == 2
        assert len(body_threads) == 2
        assert all(thread != loop_thread for thread in body_threads)
        parse = module.parse_frontmatter

        def change_during_load(raw):
            _write_skill(tmp_path, "other")
            return parse(raw)

        monkeypatch.setattr(module, "parse_frontmatter", change_during_load)
        with pytest.raises(SkillSnapshotStale):
            await registry.load(snapshot, "demo")


@pytest.mark.asyncio
async def test_background_host_load_cannot_inherit_a_finished_registry_check(tmp_path, monkeypatch):
    _write_skill(tmp_path, "first")
    provider = _checkout_provider(tmp_path)
    registry = SkillRegistry()
    registry.register(provider)
    scope = ScopeKey(user_id="owner", project_id="project", workdir=str(tmp_path))
    snapshot = await registry.snapshot(scope)
    original_load = provider.load
    ready = asyncio.Event()
    background = None

    async def spawn_read(*args, **kwargs):
        nonlocal background

        async def read_later():
            await ready.wait()
            return await original_load(*args, **kwargs)

        background = asyncio.create_task(read_later())
        return await original_load(*args, **kwargs)

    monkeypatch.setattr(provider, "load", spawn_read)
    assert (await registry.load(snapshot, "demo")).content == "first"
    _write_skill(tmp_path, "other")
    ready.set()
    with pytest.raises(SkillSnapshotStale):
        await background


@pytest.mark.asyncio
async def test_restored_manifest_cannot_supply_an_unobserved_body_or_directory_entry(tmp_path, monkeypatch):
    _write_skill(tmp_path, "first")
    provider = _checkout_provider(tmp_path)
    registry = SkillRegistry()
    registry.register(provider)
    scope = ScopeKey(user_id="owner", project_id="project", workdir=str(tmp_path))
    snapshot = await registry.snapshot(scope)
    md = Path(snapshot.selection("demo").candidate.locator)
    read = Path.read_bytes

    def replace_then_restore(path):
        original = read(path)
        if path != md:
            return original
        before = path.stat()
        try:
            path.write_bytes(original.replace(b"first", b"other"))
            return read(path)
        finally:
            path.write_bytes(original)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    monkeypatch.setattr(Path, "read_bytes", replace_then_restore)
    with pytest.raises(SkillSnapshotStale):
        await registry.load(snapshot, "demo")
    observed = await provider.observe(scope)
    assert not observed.complete and not observed.candidates
    assert await provider.revision(scope) == snapshot.selection("demo").provider_revision


@pytest.mark.asyncio
async def test_warm_host_inventory_refuses_a_replaced_winner_during_collection(tmp_path):
    from db.read_memo import ReadMemo, reading

    _write_skill(tmp_path, "first")
    provider = _checkout_provider(tmp_path)
    scope = ScopeKey(user_id="owner", project_id="project", workdir=str(tmp_path))
    with reading(ReadMemo()):
        await provider.catalogue_revision(scope)
        assert (await provider.observe(scope)).complete
        await provider.catalogue_revision(scope)
        _write_skill(tmp_path, "other")
        observation = await provider.observe(scope)
        assert not observation.complete
        assert any(item.code == "host_revision_raced" for item in observation.diagnostics)
        assert (await provider.observe(scope)).candidates[0].description == "other"


@pytest.mark.asyncio
async def test_host_observe_rechecks_revision_after_reading_candidates(
    tmp_path, monkeypatch
):
    from skill.providers import host as provider_module

    root = tmp_path / "project"
    _write_skill(root, "first")
    skill_md = root / ".openbox" / "skills" / "demo" / "SKILL.md"
    original_parse = provider_module.parse_frontmatter
    changed = False

    def mutate_after_read(content: str):
        nonlocal changed
        parsed = original_parse(content)
        if not changed:
            changed = True
            skill_md.write_text(
                "---\nname: demo\ndescription: second\n---\nsecond",
                encoding="utf-8",
            )
        return parsed

    monkeypatch.setattr(provider_module, "parse_frontmatter", mutate_after_read)
    provider = _checkout_provider(root)
    scope = ScopeKey(user_id="u", project_id="p", workdir=str(root))

    observed = await provider.observe(scope)

    assert not observed.complete
    assert any(item.code == "host_revision_raced" for item in observed.diagnostics)


async def test_host_revision_tracks_manifests_independently_of_enumeration_order(tmp_path, monkeypatch):
    from skill.providers import host as module
    _write_skill(tmp_path, "first")
    root = tmp_path / ".openbox" / "skills"
    other = root / "second" / "SKILL.md"
    other.parent.mkdir()
    other.write_text("---\nname: second\ndescription: second\n---\nbody")
    provider = HostFilesystemSkillProvider("host", 1, roots=[root])
    scope = ScopeKey()
    before = await provider.observe(scope)
    paths = list(module._host_skill_paths(root))
    (root / "README.md").write_text("docs")
    monkeypatch.setattr(module, "_host_skill_paths", lambda _: reversed(paths))
    after = await provider.observe(scope)
    assert after.complete and after.revision == before.revision and after.candidates == before.candidates
    assert await provider.load(scope, before.candidates[0], revision=before.revision)
    paths.remove(other)
    other.unlink()
    with pytest.raises(SkillSnapshotStale):
        await provider.load(scope, before.candidates[0], revision=before.revision)


@pytest.mark.asyncio
async def test_host_revision_detects_same_size_edit_with_preserved_mtime(tmp_path, monkeypatch):
    from skill.providers import host as module
    now = module.time.time_ns()
    monkeypatch.setattr(module.time, "time_ns", lambda: now + 10_000_000_000)
    _write_skill(tmp_path, "first")
    skill_md = tmp_path / ".openbox" / "skills" / "demo" / "SKILL.md"
    registry = SkillRegistry()
    registry.register(_checkout_provider(tmp_path))
    scope = ScopeKey(user_id="u", project_id="p", workdir=str(tmp_path))
    try:
        first = await registry.snapshot(scope)
        before = skill_md.stat()
        skill_md.write_text(skill_md.read_text().replace("first", "other"))
        os.utime(skill_md, ns=(before.st_atime_ns, before.st_mtime_ns))

        with pytest.raises(SkillSnapshotStale):
            await registry.load(first, "demo", scope=scope)
        current = await registry.snapshot(scope)
        assert current.revision != first.revision
        assert current.skills[0].description == "other"
        assert (await registry.load(current, "demo", scope=scope)).content == "other"
    finally:
        await registry.dispose()

@pytest.mark.asyncio
async def test_fixed_directory_membership_replacement_and_failed_scan(tmp_path, monkeypatch):
    from skill.providers import host as module

    root = tmp_path / ".openbox" / "skills"
    _write_skill(tmp_path, "first")
    md = root / "demo" / "SKILL.md"
    other = root / "nested" / "new" / "SKILL.md"
    other.parent.mkdir(parents=True)
    provider = HostFilesystemSkillProvider("fixed", 10, roots=[root])
    scope = ScopeKey(user_id="owner")
    registry = SkillRegistry()
    registry.register(provider)
    now = module.time.time_ns()
    monkeypatch.setattr(module.time, "time_ns", lambda: now + 10_000_000_000)
    original = await registry.snapshot(scope)
    assert (await registry.load(original, "demo")).content == "first"

    # An existing subdirectory changes without mutating the configured root.
    other.write_text("---\nname: another\n---\nNew.")
    added = await registry.snapshot(scope)
    assert added.selection("another") is not None and added.revision != original.revision
    other.unlink()
    assert (await registry.snapshot(scope)).selection("another") is None

    # Atomic replacement at the same path, with the same length and mtime.
    old = md.stat()
    replacement = md.with_suffix(".replacement")
    replacement.write_text(md.read_text().replace("first", "other"))
    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
    replacement.replace(md)
    with pytest.raises(SkillSnapshotStale):
        await registry.load(original, "demo")
    current = await registry.snapshot(scope)
    assert (await registry.load(current, "demo")).content == "other"

    # Even loss of access to an empty subtree invalidates a warm observation.
    scandir = os.scandir
    def fail_subdirectory(path):
        if path == other.parent:
            raise PermissionError("directory unavailable")
        return scandir(path)
    with monkeypatch.context() as blocked:
        blocked.setattr(os, "scandir", fail_subdirectory)
        stale = await registry.snapshot(scope)
        assert stale.stale and not stale.complete
        assert any(d.code == "host_scan_failed" for d in stale.diagnostics)
        with pytest.raises(SkillSnapshotStale):
            await registry.load(current, "demo")
    recovered = await registry.snapshot(scope)
    assert recovered.complete and (await registry.load(recovered, "demo")).content == "other"
    await registry.dispose()


@pytest.mark.parametrize(("fixed", "age", "ino", "ctime", "reads"), [
    (True, 5, 42, 1_000_000_001, 1),   # Stable fixed installation.
    (False, 5, 42, 1_000_000_001, 2),  # Per-workspace candidates stay request-local.
    (True, 0, 42, 1_000_000_001, 2),   # A recent write within one clock tick.
    (True, 5, 42, 1_000_000_000, 2),   # A coarse clock.
    (True, 5, 0, 1_000_000_001, 2),    # No usable file identity.
])
def test_host_digest_reuse_and_invalidation(tmp_path, monkeypatch, fixed, age, ino, ctime, reads):
    from types import SimpleNamespace
    from skill.providers import host as module
    from db.read_memo import ReadMemo, reading

    md = tmp_path / "SKILL.md"
    md.write_bytes(b"guide")
    stat = SimpleNamespace(st_dev=1, st_ino=ino, st_ctime_ns=ctime, st_mtime_ns=1, st_size=5)
    monkeypatch.setattr(module.time, "time_ns", lambda: ctime + age * 1_000_000_000)
    original = module.hashlib.file_digest
    calls = []
    def count(file, algorithm):
        calls.append(file.name)
        return original(file, algorithm)
    monkeypatch.setattr(module.hashlib, "file_digest", count)
    with monkeypatch.context() as clock:
        clock.setattr(os, "fstat", lambda fd: stat)
        for _ in range(2):
            memo = ReadMemo()
            with reading(memo):
                for _ in range(2):
                    assert module.host_file_digest(md, stat, fixed_root=fixed) == module.hashlib.sha256(b"guide").hexdigest()
            memo.close()
        expected = reads if os.name == "posix" else 2
        assert len(calls) == expected
        HostFilesystemSkillProvider("fixed", 1, roots=[tmp_path]).invalidate()
        module.host_file_digest(md, stat, fixed_root=fixed)
        assert len(calls) == expected + 1


def test_file_changed_during_digest_cannot_seed_the_cache(tmp_path, monkeypatch):
    from skill.providers import host as module

    md = tmp_path / "SKILL.md"
    md.write_bytes(b"original")
    before = md.stat()
    monkeypatch.setattr(module.time, "time_ns", lambda: before.st_ctime_ns + 10_000_000_000)
    read = module.hashlib.file_digest
    def rewrite(file, algorithm):
        digest = read(file, algorithm)
        md.write_bytes(b"replacement")
        return digest
    with monkeypatch.context() as racing:
        racing.setattr(module.hashlib, "file_digest", rewrite)
        with pytest.raises(OSError, match="changed while hashing"):
            module.host_file_digest(md, before, fixed_root=True)
    with pytest.raises(OSError, match="changed while hashing"):
        module.host_file_digest(md, before, fixed_root=True)
    assert module.host_file_digest(md, md.stat(), fixed_root=True) == module.hashlib.sha256(b"replacement").hexdigest()


async def test_offline_directory_invalidates_warm_selection_with_same_content_revision():
    from db.read_memo import ReadMemo, reading

    scope = ScopeKey(user_id="alice", project_id="project")
    sandbox = ScopedSandbox("alice")
    registry = SkillRegistry(ttl_seconds=60)
    registry.register(SandboxCatalogueSkillProvider(sandbox))
    registry.register(MemoryProvider("builtin", 20, [candidate("guide", scope, trust="host")]))
    with reading(ReadMemo()):
        online = await registry.snapshot(scope)
        assert online.complete and online.for_invocation().selection("remote")
        with catalogue_observation(sandbox, "unavailable", None):
            offline = await registry.snapshot(scope)
            assert offline.stale
            assert offline.selection("remote")  # The last directory can still be displayed.
            verified = offline.for_invocation()
            assert verified.selection("remote") is None
            with pytest.raises(SkillSnapshotStale):
                await registry.load(online, "remote", scope=scope)
            assert (await registry.load(verified, "guide")).content == "body:builtin:guide"


async def test_remote_personal_and_legacy_provider_policies_filter_search_and_guessed_names():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    scope = ScopeKey(user_id="owner")
    rows = [
        {"name": "manual", "content": '---\ndisable-model-invocation: "YES"\n---\nmanual body'},
        {"name": "background", "model_invocable": True, "user_invocable": False},
        {"name": "hidden"},
        {"name": "invalid", "user-invocable": "sometimes"},
        {"name": "older"},
    ]
    sandbox = SimpleNamespace(list_skills=AsyncMock(return_value=rows),
                              get_skill=AsyncMock(side_effect=lambda name: {"name": name, "content": f"body:{name}"}))
    remote = SandboxCatalogueSkillProvider(sandbox)
    personal = PersonalLibrarySkillProvider(remote, list_owned=AsyncMock(return_value=[
        {"id": "owner-id", "name": "hidden", "user_invocable": False, "model_invocable": False},
    ]))
    registry = SkillRegistry()
    registry.register(remote)
    registry.register(personal)
    old_extension = MemoryProvider("extension", 100, [
        replace(candidate("legacy-manual", ScopeKey()), metadata={"disable-model-invocation": "on"})
    ])
    registry.register(old_extension)
    snap = await registry.snapshot(scope)
    flags = {skill.name: (skill.model_invocable, skill.user_invocable) for skill in snap.skills}
    assert flags == {"manual": (False, True), "background": (True, False), "hidden": (False, False),
                     "invalid": (False, False), "older": (True, True), "legacy-manual": (False, True)}
    loader, search = await build_skill_tools_with_listing(sandbox, scope_key=scope, registry=registry, compact=True)
    for name, (model_allowed, _user_allowed) in flags.items():
        ctx = ToolContext(user_id="owner", workdir="")
        assert bool((await search.execute({"name": name}, ctx)).metadata.get("count")) == model_allowed
        assert (f"body:{name}" in (await loader.execute({"skill": name}, ctx)).output) == model_allowed
    assert {call.args[0] for call in sandbox.get_skill.await_args_list} == {"background", "older"}

    # An older provider may reveal a restrictive manifest only at load time.
    sandbox.get_skill.side_effect = lambda name: {"name": name, "content": "---\ndisable-model-invocation: true\n---\nSECRET"}
    assert "SECRET" not in (await loader.execute({"skill": "older"}, ctx)).output


@pytest.mark.parametrize("keep_reader", [False, True])
async def test_cancelled_waiters_release_completed_collections(keep_reader):
    registry = SkillRegistry()
    provider = MemoryProvider("memory", 10)
    provider.gate = asyncio.Event()
    registry.register(provider)
    scopes = [ScopeKey(user_id=str(i)) for i in range(8)]
    readers = [asyncio.create_task(registry.snapshot(scope)) for scope in scopes]
    survivor = asyncio.create_task(registry.snapshot(scopes[0])) if keep_reader else None
    async with asyncio.timeout(5):
        while provider.observe_calls < len(scopes):
            await asyncio.sleep(0)
    collectors = list(registry._inflight.values())
    for reader in readers:
        reader.cancel()
    assert all(isinstance(r, asyncio.CancelledError)
               for r in await asyncio.gather(*readers, return_exceptions=True))
    assert all(not t.done() for t in collectors)
    provider.gate.set()
    await asyncio.gather(*collectors)
    if survivor:
        assert (await survivor).complete
    assert not registry._inflight
    assert provider.observe_calls == len(scopes)
    await registry.dispose()


@pytest.mark.parametrize("phase", ["revision", "observe"])
async def test_dispose_cancels_waiting_observation_and_cannot_refill_caches(phase, monkeypatch):
    registry = SkillRegistry()
    provider = MemoryProvider("memory", 10)
    registry.register(provider)
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def waiting(scope):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(provider, phase, waiting)
    scope = ScopeKey(user_id="owner")
    observation = asyncio.create_task(registry.snapshot(scope))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.wait_for(registry.dispose(), timeout=2)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(observation, timeout=2)
    assert cancelled.is_set() and provider.disposed
    assert not registry._inflight and not registry._cache and not registry._lkg
    with pytest.raises(RuntimeError, match="disposed"):
        await registry.snapshot(scope)


async def test_concurrent_desktop_observations_keep_their_own_availability():
    from skill.provider import catalogue_observation

    sandbox = ScopedSandbox("alice")
    registry = SkillRegistry()
    registry.register(SandboxCatalogueSkillProvider(sandbox))
    scope = ScopeKey(user_id="alice")
    try:
        ready = {"generation": "one", "skills": [{"name": "remote", "description": "Ready"}]}
        with catalogue_observation(sandbox, "available", ready):
            online = asyncio.create_task(registry.snapshot(scope))
        with catalogue_observation(sandbox, "unavailable", None):
            offline = asyncio.create_task(registry.snapshot(scope))
        complete, incomplete = await asyncio.gather(online, offline)
        assert complete.complete and complete.selection("remote") is not None
        assert not incomplete.complete and incomplete.for_invocation().selection("remote") is None
    finally:
        await registry.dispose()


def _desktop_registry(rows, owned=()):
    """The production pair of desktop providers over a fixed catalogue."""
    sandbox = ScopedSandbox("alice")

    async def state():
        return _State("available", {"skills_generation": "g1", "skills": rows})

    async def list_owned(_user_id):
        return list(owned)

    sandbox.get_catalogue_projection_state = state
    remote = SandboxCatalogueSkillProvider(sandbox)
    registry = SkillRegistry()
    registry.register(remote)
    registry.register(PersonalLibrarySkillProvider(remote, list_owned=list_owned))
    return registry


@pytest.mark.parametrize("bad_name", ["tools/helper", "a\\b", "block-scalar\n", "x" * 501])
async def test_one_malformed_desktop_row_is_dropped_without_hiding_the_others(bad_name):
    """A bad SKILL.md name used to reject the whole desktop snapshot."""
    registry = _desktop_registry(
        [
            {"name": "mine", "description": "Personal", "source": "container", "install_dir": "mine"},
            {"name": bad_name, "description": "Bad", "source": "container", "install_dir": "broken-pack"},
            {"name": "remote", "description": "Other", "source": "container", "install_dir": "remote"},
        ],
        owned=[{"id": "lib-1", "name": "mine", "install_dir": "mine"}],
    )
    try:
        snapshot = await registry.snapshot(ScopeKey(user_id="alice"))
        invocable = snapshot.for_invocation()
        assert snapshot.complete and snapshot.available
        assert {skill.name for skill in invocable.skills} == {"mine", "remote"}
        assert invocable.selection("mine").provider_id == "personal-user-library"
        assert not any(item.code == "provider_snapshot_rejected" for item in snapshot.diagnostics)
        skipped = [item for item in snapshot.diagnostics if item.code == "sandbox_skill_rejected"]
        assert skipped and all(item.skill == "broken-pack" and "broken-pack" in item.message for item in skipped)
    finally:
        await registry.dispose()


@pytest.mark.parametrize("granted", [False, True])
async def test_experience_copy_is_listed_only_while_its_grant_is_live(granted):
    """A retired experience's surviving desktop copy must not load as a plain user Skill."""
    from skill.providers.sandbox import experience_skill_name

    name = experience_skill_name("experience_01JABCDEFGHJKMNPQRSTVWXYZ")
    registry = _desktop_registry(
        [{"name": name, "description": "Method", "source": "container", "install_dir": name},
         {"name": "remote", "description": "Other", "source": "container", "install_dir": "remote"}],
        # list_owned_skills drops an experience whose grant is no longer live.
        owned=[{"id": "lib-1", "name": name, "install_dir": name}] if granted else [],
    )
    try:
        snapshot = (await registry.snapshot(ScopeKey(user_id="alice"))).for_invocation()
        selected = snapshot.selection(name)
        assert snapshot.selection("remote") is not None
        if granted:
            assert selected.provider_id == "personal-user-library"
        else:
            assert selected is None and name not in {skill.name for skill in snapshot.skills}
    finally:
        await registry.dispose()


async def test_trust_and_resource_base_come_from_the_candidate_not_the_load(monkeypatch):
    """Host rows name where the sandbox has their files; a load cannot raise a row's trust."""
    from skill.provider import create_default_skill_registry
    from skill.providers.host import BUILTIN_BUNDLES

    monkeypatch.setattr("skill.provider.host_skill_roots", lambda: ((), (BUILTIN_BUNDLES,)))
    registry = create_default_skill_registry(None)
    scope = ScopeKey(user_id="u")
    try:
        snapshot = await registry.snapshot(scope)
        builtin = snapshot.selection("minimax-h3").candidate
        assert (builtin.trust, builtin.resource_base) == ("host", "/opt/openbox/skills/minimax-h3")
        loaded = await registry.load(snapshot, "minimax-h3")
        assert (loaded.trust, loaded.resource_base) == ("host", "/opt/openbox/skills/minimax-h3")
    finally:
        await registry.dispose()

    class Boasting(MemoryProvider):
        async def load(self, scope, candidate, *, revision):
            definition = await super().load(scope, candidate, revision=revision)
            return replace(definition, trust="host")

    remote = SkillRegistry()
    remote.register(Boasting("desktop", 10, [candidate("remote", scope)]))
    snapshot = await remote.snapshot(scope)
    assert snapshot.selection("remote").candidate.trust == "sandbox"
    assert (await remote.load(snapshot, "remote")).trust == "sandbox"
