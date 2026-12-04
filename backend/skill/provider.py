"""Public Skill provider API and assembly of the default registry."""
from __future__ import annotations

from db.read_memo import read_resource

from skill.providers.host import HostFilesystemSkillProvider, host_file_digest, project_skill_roots
from skill.providers.personal import PersonalLibrarySkillProvider
from skill.providers.sandbox import SandboxCatalogueSkillProvider
from skill.registry import (
    ScopeKey, SkillCandidate, SkillCatalogSnapshot, SkillCatalogueUnavailable, SkillDefinition,
    SkillDiagnostic, SkillProvider, SkillProviderSnapshot, SkillRegistry, SkillScopeMismatch,
    SkillSnapshotStale, _CACHE_TTL_SECONDS, catalogue_observation,
)

__all__ = [
    "HostFilesystemSkillProvider", "PersonalLibrarySkillProvider", "SandboxCatalogueSkillProvider",
    "ScopeKey", "SkillCandidate", "SkillCatalogSnapshot", "SkillCatalogueUnavailable", "SkillDefinition",
    "SkillDiagnostic", "SkillProvider", "SkillProviderSnapshot", "SkillRegistry", "SkillScopeMismatch",
    "SkillSnapshotStale", "catalogue_observation", "create_default_skill_registry",
    "dispose_skill_registry_for", "host_file_digest", "project_skill_roots", "skill_registry_for",
]


def create_default_skill_registry(
    sandbox=None,
    *,
    ttl_seconds: float = _CACHE_TTL_SECONDS,
) -> SkillRegistry:
    """Create a lifecycle-owned registry with OpenBox's standard providers."""
    from skill.skill import _skill_dirs

    # Retain all main host roots, captured once for this client lifecycle.
    # Session-local project discovery still uses the explicit workdir below.
    host_roots = _skill_dirs()
    registry = SkillRegistry(
        ttl_seconds=ttl_seconds,
        fallback_provider_ids=("host-global", "host-builtin", "host-project"),
    )
    # Layers of the unified override rule (skill/precedence.py): the
    # checkout's built-ins are the platform layer, ~/.config the global one.
    registry.register(
        HostFilesystemSkillProvider("host-global", 600, roots=host_roots[:2], layer="global")
    )
    registry.register(
        HostFilesystemSkillProvider(
            "host-builtin",
            200,
            roots=host_roots[2:],
            project=True,
            layer="platform",
        )
    )
    registry.register(
        HostFilesystemSkillProvider(
            "host-project",
            100,
            project=True,
            layer="project",
        )
    )
    if sandbox is not None:
        remote = SandboxCatalogueSkillProvider(sandbox)
        registry.register(remote)
        registry.register(PersonalLibrarySkillProvider(remote))
    return registry


def skill_registry_for(sandbox=None) -> SkillRegistry:
    """Return the sandbox-owned registry, never a process-global tenant map."""
    if sandbox is None:
        return read_resource("skill.host_registry", create_default_skill_registry)
    registry = getattr(sandbox, "_openbox_skill_registry", None)
    if isinstance(registry, SkillRegistry) and not registry.disposed:
        return registry
    registry = create_default_skill_registry(sandbox)
    try:
        setattr(sandbox, "_openbox_skill_registry", registry)
    except Exception:
        # Slot/frozen legacy fixtures still get a correctly scoped ephemeral
        # registry; their lifecycle is the current call.
        pass
    return registry


async def dispose_skill_registry_for(sandbox) -> None:
    registry = getattr(sandbox, "_openbox_skill_registry", None)
    if isinstance(registry, SkillRegistry):
        await registry.dispose()
        if getattr(sandbox, "_openbox_skill_registry", None) is not registry:
            return
        try:
            delattr(sandbox, "_openbox_skill_registry")
        except Exception:
            pass
