"""Scoped Skill contracts, revision checks and registry lifecycle."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol, runtime_checkable

from core.markdown import MAX_DESCRIPTION_CHARS, valid_skill_name
from db.read_memo import read_resource
from skill.invocation import catalogue_policy, frontmatter_policy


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
#: Who controls a Skill's text: the backend's own files, or a desktop.
Trust = Literal["host", "sandbox"]
_TRUST = frozenset({"host", "sandbox"})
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
    #: "host" for the backend's own files. Only host rows may serve while a
    #: desktop is offline, and only they are listed in every request.
    trust: Trust = "sandbox"
    #: Where the agent's tools reach the package's files ("" when they cannot).
    resource_base: str = ""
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
    # The selected candidate's, never the provider's own claim at load time.
    trust: Trust = "sandbox"
    resource_base: str = ""
    #: Reference documents the provider read for the loader to show after the
    #: body (a built-in's ``inline-references``), in declared order.
    references: tuple[str, ...] = ()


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
    # Labels for the management view only. An approval or a pin compares the
    # selection itself, which another provider's shadowed copy does not change.
    owner: str = field(default="", compare=False)
    layer: str = field(default="", compare=False)
    shadowed: tuple[_Selection, ...] = field(default=(), compare=False, repr=False)

    def summary(self) -> SkillDefinition:
        candidate = self.candidate
        return SkillDefinition(name=candidate.name, description=candidate.description, source=candidate.source,
                               content="", path=candidate.path, allowed_tools=candidate.allowed_tools,
                               provider_id=self.provider_id, provider_revision=self.provider_revision,
                               metadata=candidate.metadata, model_invocable=candidate.model_invocable,
                               user_invocable=candidate.user_invocable, trust=candidate.trust,
                               resource_base=candidate.resource_base)


@dataclass(frozen=True, slots=True)
class ManagedSkill:
    """One package as a management surface lists it (``SkillCatalogSnapshot.for_management``)."""

    #: Body-free summary: name, flags, ``provider_id``, ``trust``, ``source``
    #: and the provider's metadata (``install_dir``; ``library_id`` for a
    #: package the personal library owns).
    skill: SkillDefinition
    #: Who the package belongs to: "platform" (reserved built-in), "operator"
    #: (the backend host's other directories), "personal" (the user's library)
    #: or "desktop" (installed on the desktop without a library record).
    owner: str
    #: Provider id of the copy the agent uses instead; "" for that copy.
    shadowed_by: str = ""
    #: The copy the agent uses is a reserved built-in.
    reserved: bool = False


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

    def for_management(self) -> tuple[ManagedSkill, ...]:
        """Every package the providers reported, for the Skill page and status reports.

        Unlike ``for_invocation``, it keeps packages neither surface may
        invoke, the copies another one shadows (right after the copy the agent
        uses) and a stale view's last rows. A package that two providers
        report (the personal library relabels a desktop row) is listed once,
        under the provider that wins. Ordered by name.
        """
        rows = []
        for winner in self._selections:
            reserved = winner.layer == "platform"
            rows.append(ManagedSkill(winner.summary(), winner.owner, reserved=reserved))
            rows.extend(ManagedSkill(copy.summary(), copy.owner, shadowed_by=winner.provider_id, reserved=reserved)
                        for copy in winner.shadowed)
        return tuple(rows)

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
    if candidate.trust not in _TRUST:
        raise ValueError(f"Skill provider {provider_id!r} returned an invalid trust")
    if not isinstance(candidate.resource_base, str) or len(candidate.resource_base) > _MAX_PATH_CHARS:
        raise ValueError(f"Skill provider {provider_id!r} returned an invalid resource base")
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


def package_owner(provider: SkillProvider, layer: str) -> str:
    """The provider's ``owner`` label, else the one its precedence layer implies."""
    owner = getattr(provider, "owner", None)
    if isinstance(owner, str) and owner:
        return owner
    return {"platform": "platform", "global": "operator"}.get(layer, "desktop")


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
    ) -> None:
        if not math.isfinite(ttl_seconds) or ttl_seconds < 0:
            raise ValueError("ttl_seconds must be a finite non-negative number")
        if not isinstance(max_cache_entries, int) or max_cache_entries < 1:
            raise ValueError("max_cache_entries must be a positive integer")
        self._providers: dict[str, SkillProvider] = {}
        self._cache: OrderedDict[tuple[Any, ...], _CacheEntry] = OrderedDict()
        self._lkg: OrderedDict[ScopeKey, SkillCatalogSnapshot] = OrderedDict()
        self._inflight: dict[tuple[Any, ...], asyncio.Task] = {}
        self._epoch = 0
        self._ttl_seconds = ttl_seconds
        self._max_cache_entries = max_cache_entries
        self._clock = clock or time.monotonic
        self._disposal: asyncio.Task[None] | None = None
        self._retiring: set[asyncio.Task[None]] = set()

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
            self._lkg.pop(scope, None)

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

    async def snapshot(self, scope: ScopeKey) -> SkillCatalogSnapshot:
        """The merged catalogue for ``scope``, one Skill per name (skill/precedence.py)."""
        if self.disposed:
            raise RuntimeError("SkillRegistry is disposed")
        if not isinstance(scope, ScopeKey):
            raise TypeError("scope must be a ScopeKey")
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
            lkg = self._lkg.get(scope)
            if lkg is not None:
                self._lkg.move_to_end(scope)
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

        key = (scope, epoch, revisions)
        if not complete_revisions:
            key = (*key, "incomplete")
        prepared = read_resource(("skill.snapshot", self, scope), dict)
        if prepared.get("key") == key:
            return prepared["snapshot"]
        cached = self._cache.get(key)
        if cached is not None and self._clock() < cached.expires_at:
            if cached.snapshot.complete:
                prepared.update(key=key, snapshot=cached.snapshot)
            self._cache.move_to_end(key)
            return cached.snapshot

        result = await self._observe_once(
            key, lambda: self._collect(scope, revisions, revision_diagnostics, epoch)
        )
        if result.complete:
            prepared.update(key=key, snapshot=result)
        return result

    async def list(self, scope: ScopeKey) -> list[SkillDefinition]:
        snapshot = await self.snapshot(scope)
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
            selected, merge_diagnostics = self._merge(scope, observations)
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

        if not complete:
            # A stale remote directory does not affect a host winner that outranks
            # every possible entry from the providers we could not fully observe.
            revisions = dict(expected_revisions)
            confirmed_providers = {provider.id for provider, observation in observations
                                   if observation.available and observation.complete
                                   and observation.revision == revisions.get(provider.id)}
            confirmed = ()
            if epoch == self._epoch:
                confirmed = self._confirmed_host_winners(scope, selected, confirmed_providers)
            lkg = self._lkg.get(scope)
            if lkg is not None:
                self._lkg.move_to_end(scope)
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
            # offline. Only host rows of fully observed providers may supply
            # that fallback; never expose a partial remote list or turn a
            # guessable name into an unselected live lookup.
            fallback, fallback_diagnostics = self._merge(scope, [
                (provider, replace(observation, candidates=tuple(
                    candidate for candidate in observation.candidates if candidate.trust == "host")))
                for provider, observation in observations
                if observation.complete and observation.available
                and observation.revision == dict(expected_revisions).get(provider.id)
            ])
            if fallback and epoch == self._epoch:
                fallback_snapshot = self._materialize(
                    scope, fallback, complete=False, available=True, stale=True,
                    revision=catalog_revision,
                    diagnostics=(*diagnostics, *fallback_diagnostics),
                )
                return replace(fallback_snapshot, _confirmed_fallbacks=confirmed)
            return replace(fresh, skills=(), _selections=(), available=False)

        self._lkg[scope] = fresh
        self._lkg.move_to_end(scope)
        while len(self._lkg) > self._max_cache_entries:
            self._lkg.popitem(last=False)
        key = (scope, self._epoch, expected_revisions)
        self._cache[key] = _CacheEntry(
            snapshot=fresh,
            expires_at=self._clock() + self._ttl_seconds,
        )
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_cache_entries:
            self._cache.popitem(last=False)
        return fresh

    def _confirmed_host_winners(self, scope, selected, confirmed_providers):
        from skill.precedence import provider_layer, selection_key

        def key(provider, specificity, stable_id):
            return selection_key(layer=provider_layer(provider, specificity), specificity=specificity,
                                 rank=provider.rank, provider_id=provider.id, stable_id=stable_id)

        scope_depth = _scope_specificity(scope, scope)
        best_unknown = min((key(provider, min(scope_depth, getattr(provider, "max_scope_specificity", scope_depth)), "")
                            for provider in self._providers.values() if provider.id not in confirmed_providers),
                           default=None)
        confirmed = []
        for winner in selected.values():
            if winner.candidate.trust != "host" or winner.provider_id not in confirmed_providers:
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
    ) -> tuple[dict[str, _Selection], tuple[SkillDiagnostic, ...]]:
        """Select one candidate per name by the override rule (skill/precedence.py)."""
        from skill.precedence import provider_layer, selection_key, shadow_reason

        by_name: dict[str, list[tuple[tuple, int, int, str, SkillCandidate, str, str, str]]] = {}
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
                        package_owner(provider, layer),
                    )
                )

        def selection(contender, shadowed=()):
            return _Selection(candidate=contender[4], provider_id=contender[3], provider_rank=contender[2],
                              provider_revision=contender[5], owner=contender[7], layer=contender[6],
                              shadowed=shadowed)

        selected: dict[str, _Selection] = {}
        for name in sorted(by_name):
            contenders = sorted(by_name[name], key=lambda item: item[0])
            winner = contenders[0]
            # One package reported by two providers is one row of the management view.
            packages = {(winner[4].trust, _digest(winner[4].locator))}
            copies = []
            for loser in contenders[1:]:
                package = (loser[4].trust, _digest(loser[4].locator))
                if package not in packages:
                    packages.add(package)
                    copies.append(selection(loser))
            selected[name] = selection(winner, tuple(copies))
            for loser in contenders[1:]:
                reason = shadow_reason(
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
            trust=selection.candidate.trust,
            resource_base=selection.candidate.resource_base or definition.resource_base,
            model_invocable=(selection.candidate.model_invocable and definition.model_invocable is True
                             and policy["model_invocable"] and body_policy["model_invocable"]),
            user_invocable=(selection.candidate.user_invocable and definition.user_invocable is True
                            and policy["user_invocable"] and body_policy["user_invocable"]),
        )
