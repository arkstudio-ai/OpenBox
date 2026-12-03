"""Scoped Skill provider registry.

The registry in this module is deliberately an ordinary lifecycle-owned
object.  Agent/session code creates or obtains one from its sandbox client;
tests can create and dispose one without sharing process-global discovery
state.  Providers own I/O and revisions, while :class:`SkillRegistry` owns
scope shadowing, deterministic conflict resolution, LKG retention and safe
on-demand loading.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from db.read_memo import read_resource
from skill.invocation import catalogue_policy, frontmatter_policy
from core.log import create_logger
from core.markdown import MAX_DESCRIPTION_CHARS, clip_description, parse_frontmatter, valid_skill_name

log = create_logger("skill.provider")

_catalogue_observation = ContextVar("skill_catalogue_observation", default=None)


@contextmanager
def catalogue_observation(sandbox, availability, snapshot):
    """Share this resolution's already-observed directory, including an outage.

    This is not a TTL cache: a subsequent resolution or tool load obtains a
    fresh observation. The exact client identity prevents cross-tenant reuse.
    """
    token = _catalogue_observation.set((sandbox, availability, deepcopy(snapshot)))
    try:
        yield
    finally:
        _catalogue_observation.reset(token)

_PROVIDER_ID = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-"
)
_SOURCE_SCOPE = Literal["global", "user", "project", "workdir"]
_CACHE_TTL_SECONDS = 2.0
_CACHE_MAX_ENTRIES = 128
_MAX_SOURCE_CHARS = 128
_MAX_STABLE_ID_CHARS = 2_048
_MAX_PATH_CHARS = 4_096
_MAX_LOCATOR_BYTES = 4_096
_MAX_METADATA_BYTES = 8_192
_MAX_ALLOWED_TOOLS = 64
_MAX_TOOL_NAME_CHARS = 128
_MAX_PROVIDER_CANDIDATES = 2_000
_MAX_CATALOG_CANDIDATES = 5_000
_MAX_PROVIDER_DIAGNOSTICS = 128
_MAX_DIAGNOSTIC_CHARS = 1_000
_MAX_REVISION_CHARS = 512
_MAX_PROVIDERS = 128
_MAX_HOST_SKILL_FILES = 2_000


@dataclass(frozen=True, slots=True)
class ScopeKey:
    """Tenant/project/workspace identity for every Skill lookup.

    ``workdir`` is never inferred here.  Session callers must pass the
    execution-plane directory they already resolved for that session.  Empty
    trailing fields intentionally describe a less-specific scope (for example
    ``ScopeKey(user_id="u1")`` is the user layer).
    """

    user_id: str = ""
    project_id: str = ""
    workdir: str = ""

    def __post_init__(self) -> None:
        for field_name in ("user_id", "project_id", "workdir"):
            value = getattr(self, field_name)
            if not isinstance(value, str):
                raise TypeError(f"ScopeKey.{field_name} must be a string")
            if "\x00" in value:
                raise ValueError(f"ScopeKey.{field_name} cannot contain NUL")
            limit = _MAX_PATH_CHARS if field_name == "workdir" else 512
            if len(value) > limit:
                raise ValueError(f"ScopeKey.{field_name} exceeds {limit} characters")
        if self.project_id and not self.user_id:
            raise ValueError("project scope requires user_id")
        if self.workdir and not self.user_id:
            raise ValueError("workdir scope requires user_id")
        if self.workdir and not self.workdir.startswith("/"):
            raise ValueError("ScopeKey.workdir must be an absolute path")

    @property
    def level(self) -> _SOURCE_SCOPE:
        if self.workdir:
            return "workdir"
        if self.project_id:
            return "project"
        if self.user_id:
            return "user"
        return "global"

    def user_scope(self) -> "ScopeKey":
        return ScopeKey(user_id=self.user_id) if self.user_id else ScopeKey()

    def project_scope(self) -> "ScopeKey":
        if not self.project_id:
            return self.user_scope()
        return ScopeKey(user_id=self.user_id, project_id=self.project_id)


@dataclass(frozen=True, slots=True)
class SkillDiagnostic:
    code: str
    message: str
    provider_id: str = ""
    skill: str = ""
    severity: Literal["info", "warning", "error"] = "warning"


@dataclass(frozen=True, slots=True)
class SkillCandidate:
    """Body-free provider contribution retained for a later verified load."""

    name: str
    description: str
    source: str
    scope: ScopeKey
    locator: Any
    stable_id: str
    path: str = ""
    allowed_tools: tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    model_invocable: bool = True
    user_invocable: bool = True
    # Native host evidence, excluded from the public listing.
    _manifest_digest: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True)
class SkillDefinition:
    name: str
    description: str
    source: str
    content: str
    path: str = ""
    base_dir: str = ""
    files: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    provider_id: str = ""
    provider_revision: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    model_invocable: bool = True
    user_invocable: bool = True


@dataclass(frozen=True, slots=True)
class SkillProviderSnapshot:
    """One provider observation.

    ``complete=False`` is never authoritative absence.  ``available=True`` may
    accompany it when the provider is explicitly returning its own LKG.
    """

    candidates: tuple[SkillCandidate, ...]
    complete: bool
    revision: str
    diagnostics: tuple[SkillDiagnostic, ...] = ()
    available: bool = True


@runtime_checkable
class SkillProvider(Protocol):
    """Lifecycle contract implemented by every Skill source.

    A source that reuses an old directory revision can implement
    catalogue_revision(scope) -> (revision, complete) for trustworthy cache hits.
    max_scope_specificity may bound the scopes a missing source could supply.
    """

    id: str
    rank: int

    async def observe(self, scope: ScopeKey) -> SkillProviderSnapshot: ...

    async def list(self, scope: ScopeKey) -> Sequence[SkillCandidate]: ...

    async def load(
        self,
        scope: ScopeKey,
        candidate: SkillCandidate,
        *,
        revision: str,
    ) -> SkillDefinition | None: ...

    async def revision(self, scope: ScopeKey) -> str: ...

    def invalidate(self, scope: ScopeKey | None = None) -> None: ...

    async def dispose(self) -> None: ...


@dataclass(frozen=True, slots=True)
class _Selection:
    candidate: SkillCandidate
    provider_id: str
    provider_rank: int
    provider_revision: str

    def summary(self) -> SkillDefinition:
        candidate = self.candidate
        return SkillDefinition(name=candidate.name, description=candidate.description, source=candidate.source,
                               content="", path=candidate.path, allowed_tools=candidate.allowed_tools,
                               provider_id=self.provider_id, provider_revision=self.provider_revision,
                               metadata=candidate.metadata, model_invocable=candidate.model_invocable,
                               user_invocable=candidate.user_invocable)


@dataclass(frozen=True, slots=True)
class SkillCatalogSnapshot:
    """Resolved catalog plus the exact selections used for safe loading."""

    scope: ScopeKey
    skills: tuple[SkillDefinition, ...]
    complete: bool
    revision: str
    diagnostics: tuple[SkillDiagnostic, ...]
    available: bool = True
    stale: bool = False
    _selections: tuple[_Selection, ...] = field(default=(), repr=False)
    _confirmed_fallbacks: tuple[_Selection, ...] = field(default=(), repr=False)

    def for_invocation(self) -> SkillCatalogSnapshot:
        """Only proven winners can be advertised or loaded for a new invocation."""
        if not self.stale:
            return self
        verified = self._confirmed_fallbacks
        return replace(self, skills=tuple(selection.summary() for selection in verified),
                       _selections=verified, available=bool(verified))

    def selection(self, name: str) -> _Selection | None:
        return next(
            (selection for selection in self._selections if selection.candidate.name == name),
            None,
        )


class SkillCatalogueUnavailable(RuntimeError):
    """No complete or last-known-good catalog exists for this scope."""


class SkillSnapshotStale(RuntimeError):
    """The provider revision changed after a skill was selected."""


class SkillScopeMismatch(PermissionError):
    """A selected catalog was presented to another tenant/project scope."""


_load_guard = ContextVar("skill_load_guard", default=None)


@asynccontextmanager
async def _verify_load_revision(provider, scope, expected):
    # A built-in provider can also be called directly. When called through
    # the registry its whole load is already inside this exact revision check.
    # A spawned task must acquire its own check even if it inherited the context.
    guard = (id(provider), scope, expected, asyncio.current_task())
    if _load_guard.get() == guard:
        yield
        return
    if await provider.revision(scope) != expected:
        raise SkillSnapshotStale(f"Skill provider {provider.id!r} changed after selection")
    token = _load_guard.set(guard)
    try:
        yield
    finally:
        _load_guard.reset(token)
    if await provider.revision(scope) != expected:
        raise SkillSnapshotStale(f"Skill provider {provider.id!r} changed while loading")


@dataclass(slots=True)
class _CacheEntry:
    snapshot: SkillCatalogSnapshot
    expires_at: float


def _digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _provider_error(provider_id: str, phase: str, error: BaseException) -> SkillDiagnostic:
    return SkillDiagnostic(
        code=f"provider_{phase}_failed",
        provider_id=provider_id,
        severity="error",
        message=f"Skill provider {provider_id!r} {phase} failed: {type(error).__name__}",
    )


def _validate_provider(provider: SkillProvider) -> None:
    provider_id = getattr(provider, "id", None)
    if (
        not isinstance(provider_id, str)
        or not provider_id
        or len(provider_id) > 128
        or any(character not in _PROVIDER_ID for character in provider_id)
    ):
        raise ValueError("Skill provider id is invalid")
    rank = getattr(provider, "rank", None)
    if not isinstance(rank, int) or isinstance(rank, bool):
        raise ValueError(f"Skill provider {provider_id!r} rank must be an integer")
    for method in ("observe", "list", "load", "revision", "invalidate", "dispose"):
        if not callable(getattr(provider, method, None)):
            raise TypeError(f"Skill provider {provider_id!r} is missing {method}()")


def _bounded_json(value: Any, *, field_name: str, max_bytes: int) -> None:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"Skill candidate {field_name} must be finite JSON data") from exc
    if len(encoded) > max_bytes:
        raise ValueError(
            f"Skill candidate {field_name} exceeds {max_bytes} encoded bytes"
        )


def _validate_candidate(candidate: SkillCandidate, provider_id: str) -> None:
    if not valid_skill_name(candidate.name):
        raise ValueError(f"Skill provider {provider_id!r} returned an invalid name")
    if (
        not isinstance(candidate.description, str)
        or len(candidate.description) > MAX_DESCRIPTION_CHARS + 1
    ):
        raise ValueError(
            f"Skill provider {provider_id!r} returned an oversized description"
        )
    if (
        not isinstance(candidate.source, str)
        or not candidate.source
        or len(candidate.source) > _MAX_SOURCE_CHARS
    ):
        raise ValueError(f"Skill provider {provider_id!r} returned an invalid source")
    if (
        not isinstance(candidate.stable_id, str)
        or not candidate.stable_id
        or len(candidate.stable_id) > _MAX_STABLE_ID_CHARS
        or any(ord(character) < 32 or ord(character) == 127 for character in candidate.stable_id)
    ):
        raise ValueError(
            f"Skill provider {provider_id!r} returned an invalid stable id"
        )
    if not isinstance(candidate.path, str) or len(candidate.path) > _MAX_PATH_CHARS:
        raise ValueError(f"Skill provider {provider_id!r} returned an invalid path")
    if not isinstance(candidate.scope, ScopeKey):
        raise TypeError(f"Skill provider {provider_id!r} returned an invalid scope")
    if (
        not isinstance(candidate.allowed_tools, tuple)
        or len(candidate.allowed_tools) > _MAX_ALLOWED_TOOLS
        or any(
            not isinstance(tool, str)
            or not tool
            or len(tool) > _MAX_TOOL_NAME_CHARS
            or any(ord(character) < 32 or ord(character) == 127 for character in tool)
            for tool in candidate.allowed_tools
        )
    ):
        raise ValueError(
            f"Skill provider {provider_id!r} returned invalid allowed-tools metadata"
        )
    if type(candidate.model_invocable) is not bool or type(candidate.user_invocable) is not bool:
        raise ValueError(f"Skill provider {provider_id!r} returned invalid invocation flags")
    if not isinstance(candidate.metadata, Mapping):
        raise TypeError(f"Skill provider {provider_id!r} returned invalid metadata")
    _bounded_json(
        candidate.locator,
        field_name="locator",
        max_bytes=_MAX_LOCATOR_BYTES,
    )
    _bounded_json(
        dict(candidate.metadata),
        field_name="metadata",
        max_bytes=_MAX_METADATA_BYTES,
    )


def _valid_revision(value: object) -> bool:
    return bool(
        isinstance(value, str)
        and value
        and len(value) <= _MAX_REVISION_CHARS
        and not any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def _validate_provider_snapshot(
    snapshot: SkillProviderSnapshot,
    provider_id: str,
) -> None:
    if not _valid_revision(snapshot.revision):
        raise ValueError(f"Skill provider {provider_id!r} returned an invalid revision")
    if len(snapshot.candidates) > _MAX_PROVIDER_CANDIDATES:
        raise ValueError(
            f"Skill provider {provider_id!r} returned too many candidates"
        )
    if len(snapshot.diagnostics) > _MAX_PROVIDER_DIAGNOSTICS:
        raise ValueError(
            f"Skill provider {provider_id!r} returned too many diagnostics"
        )
    for diagnostic in snapshot.diagnostics:
        if (
            not isinstance(diagnostic, SkillDiagnostic)
            or len(diagnostic.code) > 128
            or len(diagnostic.provider_id) > 128
            or len(diagnostic.skill) > 128
            or len(diagnostic.message) > _MAX_DIAGNOSTIC_CHARS
        ):
            raise ValueError(
                f"Skill provider {provider_id!r} returned an invalid diagnostic"
            )


def _scope_specificity(candidate: ScopeKey, requested: ScopeKey) -> int | None:
    if candidate.user_id and candidate.user_id != requested.user_id:
        return None
    if candidate.project_id and candidate.project_id != requested.project_id:
        return None
    if candidate.workdir and os.path.normpath(candidate.workdir) != os.path.normpath(
        requested.workdir
    ):
        return None
    if candidate.workdir:
        return 3
    if candidate.project_id:
        return 2
    if candidate.user_id:
        return 1
    return 0


def _scope_allows(snapshot: ScopeKey, caller: ScopeKey) -> bool:
    """A less-specific selected scope may be consumed by its descendant only."""
    if snapshot.user_id and snapshot.user_id != caller.user_id:
        return False
    if snapshot.project_id and snapshot.project_id != caller.project_id:
        return False
    if snapshot.workdir and os.path.normpath(snapshot.workdir) != os.path.normpath(
        caller.workdir
    ):
        return False
    return True


class SkillRegistry:
    """Merge scoped providers with revision-aware cache and lifecycle control."""

    def __init__(
        self,
        *,
        ttl_seconds: float = _CACHE_TTL_SECONDS,
        max_cache_entries: int = _CACHE_MAX_ENTRIES,
        clock: Callable[[], float] | None = None,
        fallback_provider_ids: Sequence[str] = (),
    ) -> None:
        if not math.isfinite(ttl_seconds) or ttl_seconds < 0:
            raise ValueError("ttl_seconds must be a finite non-negative number")
        if not isinstance(max_cache_entries, int) or max_cache_entries < 1:
            raise ValueError("max_cache_entries must be a positive integer")
        self._providers: dict[str, SkillProvider] = {}
        self._cache: OrderedDict[tuple[Any, ...], _CacheEntry] = OrderedDict()
        # Keyed by scope (legacy rule) or (scope, rule); see _lkg_key.
        self._lkg: OrderedDict[Any, SkillCatalogSnapshot] = OrderedDict()
        self._inflight: dict[tuple[Any, ...], asyncio.Task] = {}
        self._epoch = 0
        self._ttl_seconds = ttl_seconds
        self._max_cache_entries = max_cache_entries
        self._clock = clock or time.monotonic
        self._disposal: asyncio.Task[None] | None = None
        self._retiring: set[asyncio.Task[None]] = set()
        self._fallback_provider_ids = frozenset(fallback_provider_ids)

    @property
    def provider_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._providers))

    @property
    def disposed(self) -> bool:
        return self._disposal is not None

    def register(
        self, provider: SkillProvider
    ) -> Callable[[], Awaitable[None]]:
        if self.disposed:
            raise RuntimeError("SkillRegistry is disposed")
        _validate_provider(provider)
        if provider.id in self._providers:
            raise ValueError(f"Skill provider {provider.id!r} is already registered")
        if len(self._providers) >= _MAX_PROVIDERS:
            raise ValueError("SkillRegistry provider limit reached")
        self._providers[provider.id] = provider
        self._invalidate_local(drop_lkg=True)
        active = True

        async def unregister_exact() -> None:
            nonlocal active
            if active and self._providers.get(provider.id) is provider:
                active = False
                await self.unregister(provider.id)

        return unregister_exact

    async def unregister(self, provider_id: str) -> bool:
        provider = self._providers.pop(provider_id, None)
        if provider is None:
            return False
        self._invalidate_local(drop_lkg=True)
        closing = asyncio.create_task(provider.dispose())
        self._retiring.add(closing)

        def finished(task: asyncio.Task[None]) -> None:
            self._retiring.discard(task)
            if not task.cancelled():
                task.exception()  # The caller waiting on removal may have gone away.

        closing.add_done_callback(finished)
        await asyncio.shield(closing)
        return True

    def invalidate(
        self,
        provider_id: str | None = None,
        scope: ScopeKey | None = None,
        *,
        notify_provider: bool = True,
    ) -> None:
        if self.disposed:
            return
        if provider_id is not None:
            provider = self._providers.get(provider_id)
            if provider is None:
                return
            if notify_provider:
                provider.invalidate(scope)
        elif notify_provider:
            for provider in self._providers.values():
                provider.invalidate(scope)
        self._invalidate_local(scope)

    def _invalidate_local(
        self,
        scope: ScopeKey | None = None,
        *,
        drop_lkg: bool = False,
    ) -> None:
        self._epoch += 1
        if scope is None:
            self._cache.clear()
            if drop_lkg:
                self._lkg.clear()
            return
        for key in [key for key in self._cache if key[0] == scope]:
            self._cache.pop(key, None)
        if drop_lkg:
            from skill.precedence import PRECEDENCES

            for precedence in PRECEDENCES:
                self._lkg.pop(self._lkg_key(scope, precedence), None)

    async def dispose(self) -> None:
        if self._disposal is None:
            providers = list(self._providers.values())
            self._providers.clear()
            self._cache.clear()
            self._lkg.clear()
            inflight = list(self._inflight.values())
            self._inflight.clear()
            for task in inflight:
                task.cancel()

            async def finish_disposal() -> None:
                if inflight:
                    await asyncio.gather(*inflight, return_exceptions=True)
                await asyncio.gather(*self._retiring, *(p.dispose() for p in providers), return_exceptions=True)

            self._disposal = asyncio.create_task(finish_disposal())
        # The registry owns teardown. Each caller can independently stop waiting.
        await asyncio.shield(self._disposal)

    async def _observe_once(self, key, observe):
        """Coalesce overlapping I/O and own it until registry teardown."""
        task = self._inflight.get(key)
        if task is None or task.done():
            task = asyncio.create_task(observe())
            self._inflight[key] = task

            def collected(done: asyncio.Task) -> None:
                if self._inflight.get(key) is done:
                    del self._inflight[key]
                if not done.cancelled():
                    done.exception()  # The last waiter may already have left.

            task.add_done_callback(collected)
        result = await asyncio.shield(task)
        if self.disposed:
            raise RuntimeError("SkillRegistry is disposed")
        return result

    async def _revisions(
        self, scope: ScopeKey
    ) -> tuple[tuple[tuple[str, str], ...], tuple[SkillDiagnostic, ...], bool]:
        async def read_revision(provider):
            # Last-known-good directory content retains its original revision,
            # even when it can no longer prove that the directory is complete.
            observe = getattr(provider, "catalogue_revision", None)
            if observe is not None:
                revision, complete = await observe(scope)
                if not isinstance(complete, bool):
                    raise ValueError("Invalid Skill directory freshness")
                return revision, complete
            return await provider.revision(scope), True

        providers = [(provider_id, self._providers[provider_id]) for provider_id in sorted(self._providers)]
        results = await asyncio.gather(
            *(read_revision(provider) for _, provider in providers),
            return_exceptions=True,
        )
        revisions: list[tuple[str, str]] = []
        diagnostics: list[SkillDiagnostic] = []
        complete = True
        for (provider_id, _provider), result in zip(providers, results, strict=True):
            if not isinstance(result, BaseException):
                result, fresh = result
                complete = complete and fresh
            if isinstance(result, BaseException):
                diagnostics.append(_provider_error(provider_id, "revision", result))
                revisions.append((provider_id, "<unavailable>"))
            elif not _valid_revision(result):
                diagnostics.append(
                    SkillDiagnostic(
                        code="provider_revision_invalid",
                        message=f"Skill provider {provider_id!r} returned an invalid revision",
                        provider_id=provider_id,
                        severity="error",
                    )
                )
                revisions.append((provider_id, "<invalid>"))
            else:
                revisions.append((provider_id, result))
        return tuple(revisions), tuple(diagnostics), complete and not diagnostics

    @staticmethod
    def _lkg_key(scope: ScopeKey, precedence: str) -> Any:
        # Legacy keeps its historical key; each rule keeps its own LKG because
        # the same observations select different winners.
        return scope if precedence == "legacy" else (scope, precedence)

    async def snapshot(self, scope: ScopeKey, *, precedence: str = "legacy") -> SkillCatalogSnapshot:
        """The merged catalogue for ``scope``.

        ``precedence`` is the override rule for same-name Skills
        (skill/precedence.py): "legacy", or "unified" while
        ``agent_tuning.unified_skill_registry`` is on.
        """
        if self.disposed:
            raise RuntimeError("SkillRegistry is disposed")
        if not isinstance(scope, ScopeKey):
            raise TypeError("scope must be a ScopeKey")
        from skill.precedence import PRECEDENCES

        if precedence not in PRECEDENCES:
            raise ValueError(f"unknown Skill precedence: {precedence!r}")
        epoch: int | None = None
        revisions: tuple[tuple[str, str], ...] = ()
        revision_diagnostics: tuple[SkillDiagnostic, ...] = ()
        for _attempt in range(2):
            observed_epoch = self._epoch
            # A resolution can supply its own desktop observation, including an
            # outage. Only observers sharing that input may share the revision I/O.
            observation_key = ("revision", scope, observed_epoch, id(_catalogue_observation.get()))
            revisions, revision_diagnostics, complete_revisions = await self._observe_once(
                observation_key, lambda: self._revisions(scope)
            )
            if observed_epoch == self._epoch:
                epoch = observed_epoch
                break
        if epoch is None:
            diagnostic = SkillDiagnostic(
                code="registry_revision_raced",
                message="Skill provider registry kept changing during revision observation",
            )
            lkg_key = self._lkg_key(scope, precedence)
            lkg = self._lkg.get(lkg_key)
            if lkg is not None:
                self._lkg.move_to_end(lkg_key)
                return replace(
                    lkg,
                    complete=False,
                    stale=True,
                    diagnostics=(*lkg.diagnostics, diagnostic),
                )
            return SkillCatalogSnapshot(
                scope=scope,
                skills=(),
                complete=False,
                revision=_digest({"scope": scope, "epoch": self._epoch}),
                diagnostics=(diagnostic,),
                available=False,
                stale=True,
            )

        key = (scope, epoch, revisions) if precedence == "legacy" else (scope, epoch, revisions, precedence)
        if not complete_revisions:
            key = (*key, "incomplete")
        prepared = read_resource(("skill.snapshot", self, scope, precedence), dict)
        if prepared.get("key") == key:
            return prepared["snapshot"]
        cached = self._cache.get(key)
        if cached is not None and self._clock() < cached.expires_at:
            if cached.snapshot.complete:
                prepared.update(key=key, snapshot=cached.snapshot)
            self._cache.move_to_end(key)
            return cached.snapshot

        result = await self._observe_once(
            key, lambda: self._collect(scope, revisions, revision_diagnostics, epoch, precedence)
        )
        if result.complete:
            prepared.update(key=key, snapshot=result)
        return result

    async def list(self, scope: ScopeKey, *, precedence: str = "legacy") -> list[SkillDefinition]:
        snapshot = await self.snapshot(scope, precedence=precedence)
        if not snapshot.available:
            raise SkillCatalogueUnavailable(
                "; ".join(diagnostic.message for diagnostic in snapshot.diagnostics)
                or "Skill catalog is unavailable"
            )
        return list(snapshot.skills)

    async def _collect(
        self,
        scope: ScopeKey,
        expected_revisions: tuple[tuple[str, str], ...],
        revision_diagnostics: tuple[SkillDiagnostic, ...],
        epoch: int,
        precedence: str = "legacy",
    ) -> SkillCatalogSnapshot:
        providers = [(provider_id, self._providers[provider_id]) for provider_id in sorted(self._providers)]
        results = await asyncio.gather(
            *(provider.observe(scope) for _, provider in providers),
            return_exceptions=True,
        )
        if self.disposed:
            raise RuntimeError("SkillRegistry is disposed")
        observations: list[tuple[SkillProvider, SkillProviderSnapshot]] = []
        diagnostics = list(revision_diagnostics)
        complete = not revision_diagnostics
        unavailable = bool(revision_diagnostics)
        for (provider_id, provider), result in zip(providers, results, strict=True):
            if isinstance(result, BaseException):
                diagnostics.append(_provider_error(provider_id, "observe", result))
                complete = False
                unavailable = True
                continue
            if not isinstance(result, SkillProviderSnapshot):
                diagnostics.append(
                    SkillDiagnostic(
                        code="provider_snapshot_invalid",
                        provider_id=provider_id,
                        severity="error",
                        message=f"Skill provider {provider_id!r} returned an invalid snapshot",
                    )
                )
                complete = False
                unavailable = True
                continue
            try:
                _validate_provider_snapshot(result, provider_id)
                for candidate in result.candidates:
                    if not isinstance(candidate, SkillCandidate):
                        raise TypeError("provider returned a non-candidate")
                    _validate_candidate(candidate, provider_id)
                    if _scope_specificity(candidate.scope, scope) is None:
                        raise SkillScopeMismatch(
                            "provider returned a candidate for another scope"
                        )
            except Exception as exc:
                diagnostics.append(
                    SkillDiagnostic(
                        code="provider_snapshot_rejected",
                        provider_id=provider_id,
                        severity="error",
                        message=(
                            f"Skill provider {provider_id!r} snapshot was rejected: "
                            f"{type(exc).__name__}"
                        ),
                    )
                )
                complete = False
                unavailable = True
                continue
            if result.revision != dict(expected_revisions).get(provider_id):
                diagnostics.append(
                    SkillDiagnostic(
                        code="provider_revision_raced",
                        provider_id=provider_id,
                        message=f"Skill provider {provider_id!r} changed during observation",
                    )
                )
                complete = False
            if not result.complete:
                complete = False
            if not result.available:
                unavailable = True
            diagnostics.extend(result.diagnostics)
            observations.append((provider, result))

        if epoch != self._epoch:
            complete = False
            diagnostics.append(
                SkillDiagnostic(
                    code="registry_revision_raced",
                    message="Skill provider registry changed during observation",
                )
            )

        try:
            selected, merge_diagnostics = self._merge(scope, observations, precedence=precedence)
        except Exception as exc:
            selected = {}
            merge_diagnostics = (
                SkillDiagnostic(
                    code="catalogue_merge_rejected",
                    severity="error",
                    message=f"Skill catalogue merge was rejected: {type(exc).__name__}",
                ),
            )
            complete = False
            unavailable = True
        diagnostics.extend(merge_diagnostics)
        catalog_revision = _digest(
            {
                "scope": (scope.user_id, scope.project_id, scope.workdir),
                "providers": expected_revisions,
                "epoch": epoch,
            }
        )
        fresh = self._materialize(
            scope,
            selected,
            complete=complete,
            available=not unavailable,
            stale=not complete,
            revision=catalog_revision,
            diagnostics=tuple(diagnostics),
        )

        lkg_key = self._lkg_key(scope, precedence)
        if not complete:
            # A stale remote directory does not affect a host winner that outranks
            # every possible entry from the providers we could not fully observe.
            revisions = dict(expected_revisions)
            confirmed_providers = {provider.id for provider, observation in observations
                                   if observation.available and observation.complete
                                   and observation.revision == revisions.get(provider.id)}
            confirmed = ()
            if epoch == self._epoch:
                confirmed = self._confirmed_host_winners(scope, precedence, selected, confirmed_providers)
            lkg = self._lkg.get(lkg_key)
            if lkg is not None:
                self._lkg.move_to_end(lkg_key)
                return replace(
                    lkg,
                    complete=False,
                    stale=True,
                    diagnostics=tuple([*lkg.diagnostics, *diagnostics]),
                    _confirmed_fallbacks=confirmed,
                )
            # A provider may explicitly supply its own LKG candidates.  This
            # is an available stale view, not authoritative live absence.
            if observations and not unavailable and selected:
                return replace(fresh, _confirmed_fallbacks=confirmed)
            # Main can still load host instructions while a desktop is
            # offline. Only explicitly configured, fully observed host roots
            # may supply that fallback; never expose a partial remote list or
            # turn a guessable name into an unselected live lookup.
            fallback, fallback_diagnostics = self._merge(scope, [
                (provider, observation)
                for provider, observation in observations
                if provider.id in self._fallback_provider_ids
                and observation.complete and observation.available
                and observation.revision == dict(expected_revisions).get(provider.id)
            ], precedence=precedence)
            if fallback and epoch == self._epoch:
                fallback_snapshot = self._materialize(
                    scope, fallback, complete=False, available=True, stale=True,
                    revision=catalog_revision,
                    diagnostics=(*diagnostics, *fallback_diagnostics),
                )
                return replace(fallback_snapshot, _confirmed_fallbacks=confirmed)
            return replace(fresh, skills=(), _selections=(), available=False)

        self._lkg[lkg_key] = fresh
        self._lkg.move_to_end(lkg_key)
        while len(self._lkg) > self._max_cache_entries:
            self._lkg.popitem(last=False)
        key = (scope, self._epoch, expected_revisions)
        if precedence != "legacy":
            key = (*key, precedence)
        self._cache[key] = _CacheEntry(
            snapshot=fresh,
            expires_at=self._clock() + self._ttl_seconds,
        )
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_cache_entries:
            self._cache.popitem(last=False)
        return fresh

    def _confirmed_host_winners(self, scope, precedence, selected, confirmed_providers):
        from skill.precedence import provider_layer, selection_key

        def key(provider, specificity, stable_id):
            return selection_key(precedence, layer=provider_layer(provider, specificity), specificity=specificity,
                                 rank=provider.rank, provider_id=provider.id, stable_id=stable_id)

        scope_depth = _scope_specificity(scope, scope)
        best_unknown = min((key(provider, min(scope_depth, getattr(provider, "max_scope_specificity", scope_depth)), "")
                            for provider in self._providers.values() if provider.id not in confirmed_providers),
                           default=None)
        confirmed = []
        for winner in selected.values():
            if winner.provider_id not in self._fallback_provider_ids or winner.provider_id not in confirmed_providers:
                continue
            candidate = winner.candidate
            winner_key = key(self._providers[winner.provider_id], _scope_specificity(candidate.scope, scope),
                             candidate.stable_id)
            if best_unknown is None or winner_key < best_unknown:
                confirmed.append(winner)
        return tuple(confirmed)

    def _merge(
        self,
        scope: ScopeKey,
        observations: Sequence[tuple[SkillProvider, SkillProviderSnapshot]],
        *,
        precedence: str = "legacy",
    ) -> tuple[dict[str, _Selection], tuple[SkillDiagnostic, ...]]:
        """Select one candidate per name by the override rule (skill/precedence.py)."""
        from skill.precedence import provider_layer, selection_key, shadow_reason

        by_name: dict[str, list[tuple[tuple, int, int, str, SkillCandidate, str, str]]] = {}
        diagnostics: list[SkillDiagnostic] = []
        candidate_count = 0
        for provider, observation in observations:
            for candidate in observation.candidates:
                candidate_count += 1
                if candidate_count > _MAX_CATALOG_CANDIDATES:
                    raise ValueError("Resolved Skill catalog exceeds the candidate limit")
                if not isinstance(candidate, SkillCandidate):
                    raise TypeError(f"Skill provider {provider.id!r} returned a non-candidate")
                _validate_candidate(candidate, provider.id)
                # Existing external providers may carry frontmatter in metadata.
                if candidate.metadata:
                    policy = frontmatter_policy(candidate.metadata)
                    candidate = replace(candidate,
                        model_invocable=candidate.model_invocable and policy["model_invocable"],
                        user_invocable=candidate.user_invocable and policy["user_invocable"])
                specificity = _scope_specificity(candidate.scope, scope)
                if specificity is None:
                    diagnostics.append(
                        SkillDiagnostic(
                            code="candidate_scope_rejected",
                            provider_id=provider.id,
                            skill=candidate.name,
                            severity="error",
                            message=(
                                f"Skill {candidate.name!r} from provider {provider.id!r} "
                                "does not belong to the requested scope"
                            ),
                        )
                    )
                    continue
                layer = provider_layer(provider, specificity)
                by_name.setdefault(candidate.name, []).append(
                    (
                        selection_key(
                            precedence,
                            layer=layer,
                            specificity=specificity,
                            rank=provider.rank,
                            provider_id=provider.id,
                            stable_id=candidate.stable_id,
                        ),
                        specificity,
                        provider.rank,
                        provider.id,
                        candidate,
                        observation.revision,
                        layer,
                    )
                )

        selected: dict[str, _Selection] = {}
        for name in sorted(by_name):
            contenders = sorted(by_name[name], key=lambda item: item[0])
            winner = contenders[0]
            selected[name] = _Selection(
                candidate=winner[4],
                provider_id=winner[3],
                provider_rank=winner[2],
                provider_revision=winner[5],
            )
            for loser in contenders[1:]:
                reason = shadow_reason(
                    precedence,
                    winner_layer=winner[6],
                    loser_layer=loser[6],
                    same_scope=loser[1] == winner[1],
                )
                diagnostics.append(
                    SkillDiagnostic(
                        code="skill_conflict",
                        provider_id=loser[3],
                        skill=name,
                        message=(
                            f"Skill {name!r} from provider {loser[3]!r} was shadowed "
                            f"by {winner[3]!r} ({reason})"
                        ),
                    )
                )
        return selected, tuple(diagnostics)

    @staticmethod
    def _materialize(
        scope: ScopeKey,
        selected: Mapping[str, _Selection],
        *,
        complete: bool,
        available: bool,
        stale: bool,
        revision: str,
        diagnostics: tuple[SkillDiagnostic, ...],
    ) -> SkillCatalogSnapshot:
        selections = tuple(selected[name] for name in sorted(selected))
        return SkillCatalogSnapshot(
            scope=scope,
            skills=tuple(selection.summary() for selection in selections),
            complete=complete,
            revision=revision,
            diagnostics=diagnostics,
            available=available,
            stale=stale,
            _selections=selections,
        )

    async def load(
        self,
        snapshot: SkillCatalogSnapshot,
        name: str,
        *,
        scope: ScopeKey | None = None,
    ) -> SkillDefinition | None:
        if self.disposed:
            raise RuntimeError("SkillRegistry is disposed")
        caller_scope = scope or snapshot.scope
        if not _scope_allows(snapshot.scope, caller_scope):
            raise SkillScopeMismatch("Skill snapshot belongs to another scope")
        if not snapshot.available:
            raise SkillCatalogueUnavailable("Skill catalog is unavailable")
        selection = snapshot.selection(name)
        if selection is None:
            return None
        provider = self._providers.get(selection.provider_id)
        if provider is None:
            raise SkillSnapshotStale("Selected Skill provider is no longer registered")
        try:
            async with _verify_load_revision(provider, snapshot.scope, selection.provider_revision):
                if self.disposed:
                    raise RuntimeError("SkillRegistry is disposed")
                if provider is not self._providers.get(selection.provider_id):
                    raise SkillSnapshotStale("Selected Skill provider changed after selection")
                definition = await provider.load(
                    snapshot.scope, selection.candidate, revision=selection.provider_revision,
                )
        except SkillSnapshotStale:
            self._invalidate_local(snapshot.scope)
            raise
        if self.disposed:
            raise RuntimeError("SkillRegistry is disposed")
        if provider is not self._providers.get(selection.provider_id):
            self._invalidate_local(snapshot.scope)
            raise SkillSnapshotStale("Selected Skill provider changed while loading")
        if definition is None:
            self._invalidate_local(snapshot.scope)
            return None
        if definition.name != selection.candidate.name:
            self._invalidate_local(snapshot.scope)
            raise SkillSnapshotStale("Loaded Skill identity does not match its selection")
        # Older providers may return an unparsed manifest. Native definitions
        # carry normalized flags; frontmatter itself accepts only kebab-case.
        policy = frontmatter_policy(definition.metadata)
        body_policy = catalogue_policy({"content": definition.content})
        return replace(
            definition,
            provider_id=selection.provider_id,
            provider_revision=selection.provider_revision,
            model_invocable=(selection.candidate.model_invocable and definition.model_invocable is True
                             and policy["model_invocable"] and body_policy["model_invocable"]),
            user_invocable=(selection.candidate.user_invocable and definition.user_invocable is True
                            and policy["user_invocable"] and body_policy["user_invocable"]),
        )


def _normalize_tools(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        values = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        return ()
    result: list[str] = []
    for item in values:
        if len(result) >= _MAX_ALLOWED_TOOLS:
            break
        if (
            isinstance(item, str)
            and item.strip()
            and len(item.strip()) <= _MAX_TOOL_NAME_CHARS
            and item.strip() not in result
        ):
            result.append(item.strip())
    return tuple(result)


def _file_version(stat: os.stat_result) -> tuple[int, ...]:
    return stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size


def _read_file_digest(path: Path, version: tuple[int, ...]) -> str:
    with path.open("rb") as content:
        if _file_version(os.fstat(content.fileno())) == version:
            digest = hashlib.file_digest(content, "sha256").hexdigest()
            if _file_version(os.fstat(content.fileno())) == version:
                return digest
    raise OSError(f"Skill file changed while hashing {path}")


# Shared across ephemeral host registries. Only a path, stat identity and SHA
# are retained. Selection, permissions, directory membership and bodies stay scoped.
_fixed_root_digest = lru_cache(maxsize=_MAX_HOST_SKILL_FILES)(_read_file_digest)


def host_file_digest(path: Path, stat: os.stat_result, *, fixed_root: bool = False) -> str:
    version = _file_version(stat)
    # Only advertise a cross-step hit once the file has aged past a filesystem
    # clock tick. A rapid in-place rewrite can otherwise inherit the same ctime.
    settled = 0 < stat.st_ctime_ns < time.time_ns() - 1_000_000_000
    has_file_identity = os.name == "posix" and stat.st_dev != 0 and stat.st_ino != 0
    precise_ctime = stat.st_ctime_ns % 1_000_000 != 0
    share = fixed_root and path.is_absolute() and has_file_identity and settled and precise_ctime
    reader = _fixed_root_digest if share else _read_file_digest
    return read_resource(("skill.host_digest", path, version), lambda: reader(path, version))


def _host_skill_paths(root: Path) -> Iterator[Path]:
    # Scan siblings before descending, preserving the revision order of rglob
    # on Python 3.12. Propagate directory I/O failures to the snapshot owner.
    pending = [[root]]
    while pending:
        descendants = []
        for directory in pending.pop():
            children = []
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name == "SKILL.md" or (os.name == "nt" and entry.name.lower() == "skill.md"):
                        yield directory / entry.name
                    if entry.is_dir(follow_symlinks=False):
                        children.append(directory / entry.name)
            if children:
                descendants.append(children)
        pending.extend(reversed(descendants))


def _host_fingerprint(
    roots: Sequence[Path], *, fixed_root: bool, files_by_root: list[list[tuple[Path, str]]] | None = None,
) -> tuple[str, tuple[SkillDiagnostic, ...], bool]:
    entries: list[tuple[str, int, int, str]] = []
    diagnostics: list[SkillDiagnostic] = []
    complete = True
    file_count = 0
    for root in roots:
        try:
            try:
                stat = root.stat()
            except FileNotFoundError:
                entries.append((str(root), 0, 0, ""))
                continue
            entries.append((str(root), stat.st_mtime_ns, stat.st_size, ""))
            files = []
            if files_by_root is not None:
                files_by_root.append(files)
            for md in _host_skill_paths(root):
                file_count += 1
                if file_count > _MAX_HOST_SKILL_FILES:
                    complete = False
                    diagnostics.append(
                        SkillDiagnostic(
                            code="host_catalogue_too_large",
                            provider_id="host",
                            severity="error",
                            message="Host Skill catalogue exceeds the scan limit",
                        )
                    )
                    break
                md_stat = md.stat()
                # A same-size edit or sync can preserve mtime. Bind advertised
                # definitions and subsequent loads to the actual file bytes.
                digest = host_file_digest(md, md_stat, fixed_root=fixed_root)
                if files_by_root is not None:
                    files.append((md, digest))
                entries.append((str(md), md_stat.st_mtime_ns, md_stat.st_size, digest))
        except OSError as exc:
            complete = False
            diagnostics.append(
                SkillDiagnostic(
                    code="host_scan_failed",
                    provider_id="host",
                    severity="error",
                    message=f"Could not inspect Skill root {root}: {type(exc).__name__}",
                )
            )
    fingerprint = _digest(entries)
    if not complete:
        fingerprint = f"incomplete:{fingerprint}"
    return fingerprint, tuple(diagnostics), complete


def _read_host_manifest(path: Path, digest: str) -> str:
    raw = path.read_bytes()
    # A directory scan on either side cannot see a transient replacement that
    # was restored before the closing scan. Verify the exact bytes we parse.
    if digest and hashlib.sha256(raw).hexdigest() != digest:
        raise SkillSnapshotStale(f"Host Skill {path} changed while reading")
    return raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def project_skill_roots(workdir: str) -> tuple[Path, ...]:
    return tuple(Path(workdir) / directory / "skills"
                 for directory in (".openbox", ".openagent", ".claude", ".agents", ".cursor"))


class HostFilesystemSkillProvider:
    """Filesystem provider with fixed roots or explicit session workdirs."""

    def __init__(
        self,
        provider_id: str,
        rank: int,
        *,
        roots: Sequence[Path] = (),
        project: bool = False,
        layer: str | None = None,
    ) -> None:
        self.id = provider_id
        self.rank = rank
        # Override layer under the unified rule (skill/precedence.py); None
        # lets the candidate scope decide.
        self.layer = layer
        self._roots = tuple(Path(root) for root in roots)
        self._project = project
        self._invalidations: dict[ScopeKey, int] = {}
        self._epoch = 0
        self._disposed = False

    def _scope_and_roots(self, scope: ScopeKey) -> tuple[ScopeKey, tuple[Path, ...]]:
        if not self._project:
            return ScopeKey(), self._roots
        if self._roots:
            # Application checkout workflows are authoritative in main even
            # when the session executes in a remote sandbox workdir.
            return scope.project_scope(), self._roots
        if not scope.workdir:
            return scope.project_scope(), ()
        return scope, project_skill_roots(scope.workdir)

    async def _scan(
        self, scope: ScopeKey, *, files_by_root: list[list[tuple[Path, str]]] | None = None,
    ) -> tuple[str, tuple[SkillDiagnostic, ...], bool]:
        if self._disposed:
            raise RuntimeError(f"Skill provider {self.id!r} is disposed")
        _candidate_scope, roots = self._scope_and_roots(scope)
        fingerprint, diagnostics, complete = await asyncio.to_thread(
            _host_fingerprint, roots, fixed_root=bool(self._roots), files_by_root=files_by_root,
        )
        revision = f"{fingerprint}:{self._epoch}:{self._invalidations.get(scope, 0)}"
        return revision, diagnostics, complete

    async def revision(self, scope: ScopeKey) -> str:
        revision, _, _ = await self._scan(scope)
        return revision

    async def catalogue_revision(self, scope: ScopeKey) -> tuple[str, bool]:
        files_by_root: list[list[tuple[Path, str]]] = []
        observation = await self._scan(scope, files_by_root=files_by_root)
        # Only the following collect can consume this inventory. The closing
        # scan in observe() still detects any edit made after discovery.
        prepared = read_resource(("skill.host_inventory", self, scope), dict)
        prepared["inventory"] = (files_by_root, observation)
        return observation[0], observation[2]

    async def observe(self, scope: ScopeKey) -> SkillProviderSnapshot:
        if self._disposed:
            raise RuntimeError(f"Skill provider {self.id!r} is disposed")
        candidate_scope, roots = self._scope_and_roots(scope)
        prepared = read_resource(("skill.host_inventory", self, scope), dict)
        inventory = prepared.pop("inventory", None)
        if inventory is None:
            files_by_root: list[list[tuple[Path, str]]] = []
            observation = await self._scan(scope, files_by_root=files_by_root)
        else:
            files_by_root, observation = inventory
        revision, diagnostics, complete = observation
        parsed = read_resource(("skill.host_candidates", scope, self.id, self._project, roots), dict)
        rows = parsed.get("candidates") if parsed.get("revision") == revision else None
        scan_diagnostics = list(diagnostics)
        if rows is None:
            rows, errors = await asyncio.to_thread(self._read_candidates, candidate_scope, files_by_root)
            complete = complete and not errors
            scan_diagnostics.extend(errors)
        final_revision = await self.revision(scope)
        if final_revision != revision:
            complete = False
            scan_diagnostics.append(
                SkillDiagnostic(
                    code="host_revision_raced",
                    provider_id=self.id,
                    message=f"Skill provider {self.id!r} changed while reading candidates",
                )
            )
        if complete:
            parsed.update(revision=revision, candidates=rows)
        return SkillProviderSnapshot(
            candidates=rows,
            complete=complete,
            revision=revision,
            diagnostics=tuple(scan_diagnostics),
            available=complete or bool(rows),
        )

    def _read_candidates(self, candidate_scope: ScopeKey, files_by_root: list[list[tuple[Path, str]]]):
        candidates: dict[str, SkillCandidate] = {}
        errors: list[SkillDiagnostic] = []
        for files in files_by_root:
            for skill_md, digest in sorted(files, key=lambda item: item[0].as_posix()):
                try:
                    raw = _read_host_manifest(skill_md, digest)
                    metadata, _body = parse_frontmatter(raw)
                    name = str(metadata.get("name") or skill_md.parent.name)
                    description = clip_description(metadata.get("description", ""))
                    # Main scans roots in order; later roots replace an
                    # earlier same-name workflow (for example .agents wins
                    # over .openbox). A path-sort in the registry must not
                    # reverse that established precedence.
                    candidates[name] = SkillCandidate(
                        name=name,
                        description=description,
                        source="project" if self._project else "global",
                        scope=candidate_scope,
                        locator=str(skill_md),
                        stable_id=str(skill_md),
                        _manifest_digest=digest,
                        path=str(skill_md.parent),
                        allowed_tools=_normalize_tools(
                            metadata.get("allowed-tools")
                            or metadata.get("allowed_tools")
                            or metadata.get("tools")
                        ),
                        # Arbitrary frontmatter belongs to the on-demand body,
                        # not the hot directory cache.
                        metadata={},
                        **frontmatter_policy(metadata),
                    )
                except Exception as exc:
                    errors.append(
                        SkillDiagnostic(
                            code="host_skill_invalid",
                            provider_id=self.id,
                            severity="error",
                            message=f"Could not parse {skill_md}: {type(exc).__name__}",
                        )
                    )
        return tuple(candidates.values()), errors

    async def list(self, scope: ScopeKey) -> Sequence[SkillCandidate]:
        return (await self.observe(scope)).candidates

    async def load(
        self,
        scope: ScopeKey,
        candidate: SkillCandidate,
        *,
        revision: str,
    ) -> SkillDefinition | None:
        if revision.startswith("incomplete:"):
            raise SkillSnapshotStale(f"Skill provider {self.id!r} changed")
        async with _verify_load_revision(self, scope, revision):
            return await asyncio.to_thread(self._read_candidate, scope, candidate)

    def _read_candidate(self, scope: ScopeKey, candidate: SkillCandidate) -> SkillDefinition | None:
        skill_md = Path(str(candidate.locator))
        candidate_scope, roots = self._scope_and_roots(scope)
        try:
            resolved = skill_md.resolve(strict=True)
            if not any(resolved.is_relative_to(root.resolve()) for root in roots if root.exists()):
                raise SkillScopeMismatch("Selected host Skill escaped its scoped root")
            raw = _read_host_manifest(resolved, candidate._manifest_digest)
            metadata, body = parse_frontmatter(raw)
            name = str(metadata.get("name") or resolved.parent.name)
        except FileNotFoundError:
            return None
        if name != candidate.name or candidate.scope != candidate_scope:
            raise SkillSnapshotStale("Host Skill identity changed after selection")
        return SkillDefinition(
            name=name,
            description=clip_description(metadata.get("description", "")),
            source=candidate.source,
            content=body,
            path=str(resolved.parent),
            allowed_tools=candidate.allowed_tools,
            metadata=dict(metadata),
            **frontmatter_policy(metadata),
        )

    def invalidate(self, scope: ScopeKey | None = None) -> None:
        if self._roots:
            _fixed_root_digest.cache_clear()
        self._epoch += 1
        if scope is None:
            self._invalidations.clear()
        else:
            self._invalidations[scope] = self._invalidations.get(scope, 0) + 1

    async def dispose(self) -> None:
        self._disposed = True
        self._invalidations.clear()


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
    """Detach only bounded, body-free fields into the provider's LKG."""
    requires_mcp = row.get("requires_mcp")
    if not isinstance(requires_mcp, list):
        requires_mcp = []
    return {
        **catalogue_policy(row),
        "name": str(row.get("name") or "")[:129],
        "description": clip_description(row.get("description", "")),
        "source": str(row.get("source") or "container")[:129],
        "install_dir": str(row.get("install_dir") or "")[:129],
        "package_digest": str(row.get("package_digest") or "")[:129],
        "icon": str(row.get("icon") or "")[:16],
        "homepage": str(row.get("homepage") or "")[:2_048],
        "requires_mcp": [str(item)[:128] for item in requires_mcp[:32]],
    }


class SandboxCatalogueSkillProvider:
    """Tenant-scoped WUYING/Action-Server Skill catalogue provider."""

    #: The user's container Skills (skill/precedence.py).
    layer = "user"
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
        state = await self._read(scope)
        candidates = tuple(
            SkillCandidate(
                name=str(row.get("name") or ""),
                description=clip_description(row.get("description", "")),
                source=str(row.get("source") or "container"),
                scope=scope.user_scope(),
                locator={
                    "name": str(row.get("name") or ""),
                    "install_dir": str(row.get("install_dir") or ""),
                    "package_digest": str(row.get("package_digest") or ""),
                },
                stable_id="|".join(
                    (
                        str(row.get("name") or ""),
                        str(row.get("install_dir") or ""),
                        str(row.get("package_digest") or ""),
                    )
                ),
                path=str(row.get("base_dir") or ""),
                metadata=_remote_candidate_metadata(row),
                model_invocable=row["model_invocable"],
                user_invocable=row["user_invocable"],
            )
            for row in state.skills
            if row.get("name")
        )
        return SkillProviderSnapshot(
            candidates=candidates,
            complete=state.complete,
            revision=state.revision,
            diagnostics=(state.diagnostic,) if state.diagnostic else (),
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
        current = await self._read(scope)
        if not current.complete or current.revision != revision:
            raise SkillSnapshotStale("Sandbox Skill catalogue changed while loading")
        content = str(payload.get("content") or "")
        return SkillDefinition(
            name=loaded_name,
            description=clip_description(payload.get("description", candidate.description)),
            source=str(payload.get("source") or candidate.source),
            content=content,
            base_dir=str(payload.get("base_dir") or ""),
            files=tuple(str(item) for item in (payload.get("files") or [])[:50]),
            metadata=dict(payload),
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


class PersonalLibrarySkillProvider:
    """Owner-filtered durable personal library projected through the sandbox."""

    #: The user's own library (skill/precedence.py).
    layer = "user"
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
        remote = await self._sandbox_provider.observe(scope)
        revision = f"{owned_revision}|{remote.revision}"
        by_name = {str(row.get("name") or ""): row for row in owned if row.get("name")}
        by_dir = {
            str(row.get("install_dir") or ""): row
            for row in owned
            if row.get("install_dir")
        }
        candidates: list[SkillCandidate] = []
        for candidate in remote.candidates:
            locator = candidate.locator if isinstance(candidate.locator, Mapping) else {}
            owned_row = by_name.get(candidate.name) or by_dir.get(
                str(locator.get("install_dir") or "")
            )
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
