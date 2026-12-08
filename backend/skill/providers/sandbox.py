"""Skill catalogues reported by a scoped sandbox client."""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from core.markdown import clip_description
from skill.invocation import catalogue_policy
from skill.registry import (
    ScopeKey, SkillCandidate, SkillDefinition, SkillDiagnostic, SkillProviderSnapshot,
    SkillScopeMismatch, SkillSnapshotStale, _catalogue_observation, _digest, _MAX_PROVIDER_CANDIDATES,
    _validate_candidate,
)

#: Rows reported individually when a desktop carries malformed packages; the
#: registry bounds each provider's diagnostics.
_MAX_REJECTED_ROW_DIAGNOSTICS = 32
_EXPERIENCE_PACKAGE = re.compile(r"experience-[0-9a-z]{20}")


def experience_skill_name(experience_id: str) -> str:
    """The personal Skill name an enabled experience is published under."""
    return "experience-" + experience_id[-20:].lower()


def is_experience_package(row: Mapping[str, Any]) -> bool:
    """Whether a desktop row is an experience copy (see experience_skill_name).

    Only the personal library can prove that the experience is still enabled
    and its evidence current, so the plain desktop provider never lists these
    rows. A copy left behind by a retired or forgotten experience therefore
    cannot come back as an ordinary user Skill.
    """
    return any(_EXPERIENCE_PACKAGE.fullmatch(str(row.get(key) or "")) for key in ("install_dir", "name"))


@dataclass(frozen=True, slots=True)
class _RemoteState:
    revision: str
    skills: tuple[Mapping[str, Any], ...]
    complete: bool
    available: bool
    diagnostic: SkillDiagnostic | None = None


def _remote_candidate_metadata(row: Mapping[str, Any]) -> dict[str, Any]:
    """Retain a bounded allowlist from an untrusted remote catalogue row."""
    requires_mcp = row.get("requires_mcp")
    if not isinstance(requires_mcp, list):
        requires_mcp = []
    return {
        "icon": str(row.get("icon") or "")[:16],
        "homepage": str(row.get("homepage") or "")[:2_048],
        "requires_mcp": [
            str(item)[:128] for item in requires_mcp[:32]
        ],
        "install_dir": str(row.get("install_dir") or "")[:128],
        "package_digest": str(row.get("package_digest") or "")[:128],
    }


def _remote_catalogue_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Detach only bounded, body-free fields into the provider's LKG.

    Identity fields are cut one character past their valid length, so an
    oversized name is rejected by validation instead of renamed by truncation.
    """
    requires_mcp = row.get("requires_mcp")
    if not isinstance(requires_mcp, list):
        requires_mcp = []
    return {
        **catalogue_policy(row),
        "name": str(row.get("name") or "")[:501],
        "description": clip_description(row.get("description", "")),
        "source": str(row.get("source") or "container")[:129],
        # A directory name is at most 255 bytes, so this never renames one.
        "install_dir": str(row.get("install_dir") or "")[:256],
        "package_digest": str(row.get("package_digest") or "")[:129],
        "icon": str(row.get("icon") or "")[:16],
        "homepage": str(row.get("homepage") or "")[:2_048],
        "requires_mcp": [str(item)[:128] for item in requires_mcp[:32]],
    }


def _candidate(row: Mapping[str, Any], scope: ScopeKey) -> SkillCandidate:
    name = str(row.get("name") or "")
    install_dir = str(row.get("install_dir") or "")
    package_digest = str(row.get("package_digest") or "")
    return SkillCandidate(
        name=name,
        description=clip_description(row.get("description", "")),
        source=str(row.get("source") or "container"),
        scope=scope.user_scope(),
        locator={"name": name, "install_dir": install_dir, "package_digest": package_digest},
        stable_id="|".join((name, install_dir, package_digest)),
        metadata=_remote_candidate_metadata(row),
        model_invocable=row["model_invocable"],
        user_invocable=row["user_invocable"],
    )


def _rejected_row(provider_id: str, row: Mapping[str, Any], error: Exception) -> SkillDiagnostic:
    package = str(row.get("install_dir") or row.get("name") or "")
    return SkillDiagnostic(
        code="sandbox_skill_rejected",
        provider_id=provider_id,
        skill=package[:128] if package.isprintable() else "",
        message=f"Skipped desktop Skill package {package[:128]!r}: {error}"[:1_000],
    )


class SandboxCatalogueSkillProvider:
    """Tenant-scoped WUYING/Action-Server Skill catalogue provider."""

    #: The user's container Skills (skill/precedence.py).
    layer = "user"
    owner = "desktop"
    max_scope_specificity = 1  # All candidates use scope.user_scope().

    def __init__(self, sandbox, *, provider_id: str = "wuying-scoped", rank: int = 400):
        self.id = provider_id
        self.rank = rank
        self._sandbox = sandbox
        self._states: dict[ScopeKey, _RemoteState] = {}
        self._epoch = 0
        self._disposed = False
        self._bound_user_id: str | None = None

    def _check_scope(self, scope: ScopeKey) -> None:
        if not scope.user_id:
            raise SkillScopeMismatch("Sandbox Skill provider requires user_id")
        actual = str(getattr(self._sandbox, "user_scope", "") or "")
        if actual:
            from project.workspace import user_scope_for_identity

            if actual != user_scope_for_identity(scope.user_id):
                raise SkillScopeMismatch("Sandbox Skill provider belongs to another tenant")
        elif self._bound_user_id is None:
            # Legacy/test clients do not expose the pseudonymous execution
            # scope. Bind the provider instance to its first explicit tenant
            # so reusing that object can never turn into cross-user discovery.
            self._bound_user_id = scope.user_id
        elif self._bound_user_id != scope.user_id:
            raise SkillScopeMismatch("Legacy sandbox Skill provider is tenant-bound")

    async def _read(self, scope: ScopeKey) -> _RemoteState:
        self._check_scope(scope)
        get_state = getattr(self._sandbox, "get_catalogue_projection_state", None)
        observed = _catalogue_observation.get()
        if observed is not None and observed[0] is not self._sandbox:
            observed = None
        if observed is not None or callable(get_state):
            if observed is not None:
                _, availability, payload = observed
            else:
                state = await get_state()
                if getattr(state, "access_denied", False) is True:
                    self._states.pop(scope.user_scope(), None)
                    raise SkillScopeMismatch("Desktop refused access to its Skill catalogue")
                availability = getattr(state, "availability", "unavailable")
                if getattr(state, "skills_confirmed", False) is True:
                    availability = "available"
                payload = getattr(state, "snapshot", None)
            if availability not in {"available", "stale"} or not isinstance(payload, dict):
                previous = self._states.get(scope.user_scope())
                if previous is not None:
                    return replace(
                        previous,
                        complete=False,
                        diagnostic=SkillDiagnostic(
                            code="sandbox_catalogue_stale",
                            provider_id=self.id,
                            message="Using the sandbox Skill catalogue last-known-good view",
                        ),
                    )
                return _RemoteState(
                    revision=f"unavailable:{self._epoch}",
                    skills=(),
                    complete=False,
                    available=False,
                    diagnostic=SkillDiagnostic(
                        code="sandbox_catalogue_unavailable",
                        provider_id=self.id,
                        severity="error",
                        message="Sandbox Skill catalogue is unavailable",
                    ),
                )
            rows = payload.get("skills")
            if not isinstance(rows, list):
                raise ValueError("Sandbox Skill catalogue has malformed skills")
            safe_rows = tuple(
                _remote_catalogue_row(row)
                for row in rows[:_MAX_PROVIDER_CANDIDATES + 1]
                if isinstance(row, Mapping)
            )
            generation = str(
                payload.get("skills_generation")
                or payload.get("generation")
                or f"legacy:{_digest(safe_rows)}"
            )
            provider_revision = f"{generation}:{self._epoch}"
            remote = _RemoteState(
                revision=provider_revision,
                skills=safe_rows,
                complete=availability == "available",
                available=True,
                diagnostic=(
                    None
                    if availability == "available"
                    else SkillDiagnostic(
                        code="sandbox_catalogue_stale",
                        provider_id=self.id,
                        message="Using the sandbox Skill catalogue last-known-good view",
                    )
                ),
            )
            self._states[scope.user_scope()] = remote
            return remote

        rows = await self._sandbox.list_skills()
        if not isinstance(rows, list):
            raise ValueError("Legacy sandbox Skill catalogue is malformed")
        safe_rows = tuple(
            _remote_catalogue_row(row)
            for row in rows[:_MAX_PROVIDER_CANDIDATES + 1]
            if isinstance(row, Mapping)
        )
        revision = _digest(safe_rows)
        remote = _RemoteState(
            revision=f"legacy:{revision}:{self._epoch}",
            skills=safe_rows,
            # A body/list legacy endpoint cannot prove an aggregate ETag but
            # this provider's single Skill list is a complete observation.
            complete=True,
            available=True,
        )
        self._states[scope.user_scope()] = remote
        return remote

    async def catalogue_revision(self, scope: ScopeKey) -> tuple[str, bool]:
        if self._disposed:
            raise RuntimeError(f"Skill provider {self.id!r} is disposed")
        state = await self._read(scope)
        return state.revision, state.complete

    async def revision(self, scope: ScopeKey) -> str:
        revision, _ = await self.catalogue_revision(scope)
        return revision

    async def observe(self, scope: ScopeKey) -> SkillProviderSnapshot:
        return await self._observe(scope, library=False)

    async def observe_all(self, scope: ScopeKey) -> SkillProviderSnapshot:
        """Every well-formed desktop row, for the personal library to narrow by ownership.

        Experience copies are included: that ownership join is the only way
        they reach the agent. Malformed rows are reported once, by this
        provider's own observation.
        """
        return await self._observe(scope, library=True)

    async def _observe(self, scope: ScopeKey, *, library: bool) -> SkillProviderSnapshot:
        state = await self._read(scope)
        candidates: list[SkillCandidate] = []
        rejected: list[SkillDiagnostic] = []
        for row in state.skills:
            if not library and is_experience_package(row):
                continue
            candidate = _candidate(row, scope)
            try:
                # The registry rejects a whole snapshot that breaks the
                # provider contract. One user's malformed SKILL.md must cost
                # only its own row, so the same check runs here per row.
                _validate_candidate(candidate, self.id)
            except (TypeError, ValueError) as exc:
                rejected.append(_rejected_row(self.id, row, exc))
                continue
            candidates.append(candidate)
        diagnostics = [state.diagnostic] if state.diagnostic else []
        if not library:
            diagnostics.extend(rejected[:_MAX_REJECTED_ROW_DIAGNOSTICS])
            if len(rejected) > _MAX_REJECTED_ROW_DIAGNOSTICS:
                diagnostics.append(SkillDiagnostic(
                    code="sandbox_skill_rejected",
                    provider_id=self.id,
                    message=f"Skipped {len(rejected) - _MAX_REJECTED_ROW_DIAGNOSTICS} more malformed desktop Skill packages",
                ))
        return SkillProviderSnapshot(
            candidates=tuple(candidates),
            complete=state.complete,
            revision=state.revision,
            diagnostics=tuple(diagnostics),
            available=state.available,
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
        self._check_scope(scope)
        current = await self._read(scope)
        if not current.complete or current.revision != revision:
            raise SkillSnapshotStale("Sandbox Skill catalogue changed after selection")
        locator = candidate.locator if isinstance(candidate.locator, Mapping) else {}
        requested = str(locator.get("install_dir") or locator.get("name") or candidate.name)
        payload = await self._sandbox.get_skill(requested)
        if not isinstance(payload, Mapping):
            raise ValueError("Sandbox Skill body is malformed")
        loaded_name = str(payload.get("name") or candidate.name)
        loaded_dir = str(payload.get("install_dir") or "")
        expected_dir = str(locator.get("install_dir") or "")
        if loaded_name != candidate.name or (expected_dir and loaded_dir and loaded_dir != expected_dir):
            raise SkillSnapshotStale("Sandbox Skill identity changed after selection")
        detail_digest = payload.get("package_digest")
        if detail_digest and locator.get("package_digest") and locator["package_digest"] != detail_digest:
            raise SkillSnapshotStale("Sandbox Skill package changed while loading")
        current = await self._read(scope)
        if not current.complete or current.revision != revision:
            raise SkillSnapshotStale("Sandbox Skill catalogue changed while loading")
        metadata = dict(payload)
        members = metadata.get("package_members")
        if (not detail_digest or locator.get("package_digest") != detail_digest or not isinstance(members, dict)
                or not all(isinstance(path, str) and len(path) == 64 and isinstance(digest, str) and len(digest) == 64
                           for path, digest in members.items())):
            metadata.pop("package_members", None)
        content = str(payload.get("content") or "")
        return SkillDefinition(
            name=loaded_name,
            description=clip_description(payload.get("description", candidate.description)),
            source=str(payload.get("source") or candidate.source),
            content=content,
            base_dir=str(payload.get("base_dir") or ""),
            files=tuple(str(item) for item in (payload.get("files") or [])[:50]),
            metadata=metadata,
            resource_base=str(payload.get("base_dir") or "")[:4_096],
            **catalogue_policy(payload),
        )

    def invalidate(self, scope: ScopeKey | None = None) -> None:
        self._epoch += 1
        if scope is None:
            self._states.clear()
        else:
            self._states.pop(scope.user_scope(), None)

    async def dispose(self) -> None:
        self._disposed = True
        self._states.clear()
        self._bound_user_id = None
