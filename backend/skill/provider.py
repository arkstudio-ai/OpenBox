"""Public Skill provider API and assembly of the default registry."""
from __future__ import annotations

from db.read_memo import read_resource

from skill.providers import provider_factories, register_provider
from skill.providers.host import HostFilesystemSkillProvider, host_file_digest, host_skill_roots
from skill.providers.personal import PersonalLibrarySkillProvider
from skill.providers.sandbox import SandboxCatalogueSkillProvider
from skill.registry import (
    ManagedSkill, ScopeKey, SkillCandidate, SkillCatalogSnapshot, SkillCatalogueUnavailable, SkillDefinition,
    SkillDiagnostic, SkillProvider, SkillProviderSnapshot, SkillRegistry, SkillScopeMismatch,
    SkillSnapshotStale, _CACHE_TTL_SECONDS, catalogue_observation,
)

__all__ = [
    "HostFilesystemSkillProvider", "ManagedSkill", "PersonalLibrarySkillProvider", "SandboxCatalogueSkillProvider",
    "ScopeKey", "SkillCandidate", "SkillCatalogSnapshot", "SkillCatalogueUnavailable", "SkillDefinition",
    "SkillDiagnostic", "SkillProvider", "SkillProviderSnapshot", "SkillRegistry", "SkillScopeMismatch",
    "SkillSnapshotStale", "catalogue_observation", "create_default_skill_registry",
    "dispose_skill_registry_for", "host_file_digest", "register_standard_providers", "skill_registry_for",
]


def create_default_skill_registry(
    sandbox=None,
    *,
    ttl_seconds: float = _CACHE_TTL_SECONDS,
) -> SkillRegistry:
    """A lifecycle-owned registry with every registered source, in registration order (skill/providers)."""
    registry = SkillRegistry(ttl_seconds=ttl_seconds)
    made: list[SkillProvider] = []
    for create in provider_factories():
        provider = create(sandbox, tuple(made))
        if provider is not None:
            registry.register(provider)
            made.append(provider)
    return registry


# OpenBox's standard sources. Host roots are read when a registry is
# assembled and kept for its lifetime. Layers of the unified override rule
# (skill/precedence.py): the checkout's built-ins are the platform layer,
# ~/.config the global one.
def _operator_directories(sandbox, made):
    return HostFilesystemSkillProvider("host-global", 600, roots=host_skill_roots()[0], layer="global")


def _checkout_builtins(sandbox, made):
    return HostFilesystemSkillProvider(
        "host-builtin", 200, roots=host_skill_roots()[1], project=True, layer="platform")


def _sandbox_catalogue(sandbox, made):
    return SandboxCatalogueSkillProvider(sandbox) if sandbox is not None else None


def _personal_library(sandbox, made):
    # Projected through the same sandbox provider, so one catalogue read serves both.
    remote = next((provider for provider in made if isinstance(provider, SandboxCatalogueSkillProvider)), None)
    return PersonalLibrarySkillProvider(remote) if remote is not None else None


def register_standard_providers() -> None:
    """Register OpenBox's four standard sources, in their order; repeating it changes nothing."""
    for create in (_operator_directories, _checkout_builtins, _sandbox_catalogue, _personal_library):
        register_provider(create)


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
