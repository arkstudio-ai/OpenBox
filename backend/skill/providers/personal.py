"""Owner-filtered personal Skills backed by the sandbox catalogue."""
from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from skill.invocation import catalogue_policy
from skill.ownership import PackageOwners
from skill.providers.sandbox import SandboxCatalogueSkillProvider
from skill.registry import (
    ScopeKey, SkillCandidate, SkillDefinition, SkillProviderSnapshot, SkillScopeMismatch,
    SkillSnapshotStale, _digest, _MAX_PROVIDER_CANDIDATES,
)


class PersonalLibrarySkillProvider:
    """Owner-filtered durable personal library projected through the sandbox."""

    #: The user's own library (skill/precedence.py).
    layer = "user"
    owner = "personal"
    max_scope_specificity = 1  # All candidates use scope.user_scope().

    def __init__(
        self,
        sandbox_provider: SandboxCatalogueSkillProvider,
        *,
        provider_id: str = "personal-user-library",
        rank: int = 200,
        list_owned: Callable[[str], Awaitable[Sequence[Mapping[str, Any]]]] | None = None,
    ) -> None:
        self.id = provider_id
        self.rank = rank
        self._sandbox_provider = sandbox_provider
        self._list_owned = list_owned
        self._epoch = 0
        self._disposed = False

    async def _owned(self, scope: ScopeKey) -> tuple[str, tuple[Mapping[str, Any], ...]]:
        if not scope.user_id:
            raise SkillScopeMismatch("Personal Skill provider requires user_id")
        loader = self._list_owned
        if loader is None:
            from skill.user_library import list_owned_skills

            rows = await list_owned_skills(scope.user_id, catalogue_only=True)
        else:
            rows = await loader(scope.user_id)
        if len(rows) > _MAX_PROVIDER_CANDIDATES:
            raise ValueError("Personal Skill library exceeds the candidate limit")
        detached = tuple(
            {
                "id": str(row.get("id") or "")[:128],
                "name": str(row.get("name") or "")[:129],
                "install_dir": str(row.get("install_dir") or "")[:129],
                "version": row.get("version"),
                "lifecycle_generation": row.get("lifecycle_generation"),
                **catalogue_policy(row),
                "updated_at": str(row.get("updated_at") or "")[:128],
                "store_claimed": row.get("store_claimed") is True,
            }
            for row in rows[:_MAX_PROVIDER_CANDIDATES + 1]
            if isinstance(row, Mapping)
        )
        revision = _digest(
            [
                (
                    row.get("id"),
                    row.get("name"),
                    row.get("install_dir"),
                    row.get("version"),
                    row.get("lifecycle_generation"),
                    row.get("updated_at"),
                    row["model_invocable"], row["user_invocable"],
                    row["store_claimed"],
                )
                for row in detached
            ]
        )
        return f"{revision}:{self._epoch}", detached

    async def catalogue_revision(self, scope: ScopeKey) -> tuple[str, bool]:
        if self._disposed:
            raise RuntimeError(f"Skill provider {self.id!r} is disposed")
        owned_revision, _rows = await self._owned(scope)
        remote_revision, complete = await self._sandbox_provider.catalogue_revision(scope)
        return f"{owned_revision}|{remote_revision}", complete

    async def revision(self, scope: ScopeKey) -> str:
        revision, _ = await self.catalogue_revision(scope)
        return revision

    async def observe(self, scope: ScopeKey) -> SkillProviderSnapshot:
        owned_revision, owned = await self._owned(scope)
        remote = await self._sandbox_provider.observe_all(scope)
        revision = f"{owned_revision}|{remote.revision}"
        # A library row whose directory a store install also records stands
        # for that store install (skill/ownership.py).
        owners = PackageOwners(personal=[row for row in owned if not row["store_claimed"]],
                               store=[row for row in owned if row["store_claimed"]])
        candidates: list[SkillCandidate] = []
        for candidate in remote.candidates:
            locator = candidate.locator if isinstance(candidate.locator, Mapping) else {}
            owned_row = owners.personal(name=candidate.name, install_dir=str(locator.get("install_dir") or ""),
                                        source=candidate.source)
            if owned_row is None:
                continue
            candidates.append(
                replace(
                    candidate,
                    source="personal",
                    model_invocable=candidate.model_invocable and owned_row["model_invocable"],
                    user_invocable=candidate.user_invocable and owned_row["user_invocable"],
                    scope=scope.user_scope(),
                    stable_id=f"{owned_row.get('id', '')}|{candidate.stable_id}",
                    metadata={**dict(candidate.metadata), "library_id": owned_row.get("id")},
                )
            )
        return SkillProviderSnapshot(
            candidates=tuple(candidates),
            complete=remote.complete,
            revision=revision,
            diagnostics=remote.diagnostics,
            available=remote.available,
        )

    async def list(self, scope: ScopeKey) -> Sequence[SkillCandidate]:
        return (await self.observe(scope)).candidates

    async def load(
        self,
        scope: ScopeKey,
        candidate: SkillCandidate,
        *,
        revision: str,
    ) -> SkillDefinition | None:
        current = await self.revision(scope)
        if current != revision:
            raise SkillSnapshotStale("Personal Skill library changed after selection")
        remote_revision = revision.rsplit("|", 1)[-1]
        return await self._sandbox_provider.load(
            scope, candidate, revision=remote_revision
        )

    def invalidate(self, scope: ScopeKey | None = None) -> None:
        # Every revision embeds the epoch, so a bump retires all of them.
        self._epoch += 1

    async def dispose(self) -> None:
        self._disposed = True
