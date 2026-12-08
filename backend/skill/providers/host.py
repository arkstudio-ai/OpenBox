"""Filesystem Skill discovery and revision-checked manifest loading."""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
from collections.abc import Iterator, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.markdown import clip_description, parse_frontmatter
from db.read_memo import read_resource
from skill.invocation import frontmatter_policy
from skill.registry import (
    ScopeKey, SkillCandidate, SkillDefinition, SkillDiagnostic, SkillProviderSnapshot,
    SkillScopeMismatch, SkillSnapshotStale, _digest, _MAX_ALLOWED_TOOLS, _MAX_TOOL_NAME_CHARS,
    _verify_load_revision,
)


_MAX_HOST_SKILL_FILES = 2_000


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
    entries: list[tuple[str, list[tuple[str, str]]]] = []
    diagnostics: list[SkillDiagnostic] = []
    complete = True
    file_count = 0
    for root in roots:
        try:
            manifests: list[tuple[str, str]] = []
            entries.append((str(root), manifests))
            try:
                root.stat()
            except FileNotFoundError:
                continue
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
                manifests.append((md.relative_to(root).as_posix(), digest))
            manifests.sort()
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


def host_skill_roots() -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """The operator's directories and the checkout's built-in directories, in scan order.

    Built-ins are read relative to the process directory (the backend checkout
    in production); a later root replaces an earlier same-name Skill.
    """
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")))
    cwd = Path.cwd()
    return (tuple(config_home / name / "skills" for name in ("openbox", "openagent")),
            tuple(cwd / name / "skills" for name in (".openbox", ".openagent", ".claude", ".agents")))


#: The checkout's built-in Skills. Each one's runtime files are deployed in
#: the sandbox at SANDBOX_BUNDLES/<name>.
BUILTIN_BUNDLES = Path(__file__).resolve().parents[2] / ".openbox" / "skills"
SANDBOX_BUNDLES = "/opt/openbox/skills"


def _sandbox_bundle(skill_dir: Path, name: str) -> str:
    """Where the sandbox has this host Skill's files: built-ins only, by their own name."""
    resolved = skill_dir.resolve()
    return f"{SANDBOX_BUNDLES}/{name}" if resolved.parent == BUILTIN_BUNDLES and resolved.name == name else ""


# Never worth naming: the model cannot act on them and they crowd out the files
# that matter. A single skill with a node_modules tree contributed 890 entries,
# which is what a 50-line listing gets spent on if nothing filters it.
_SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv",
              "dist", "build", ".next", ".cache"}


def bundled_files(root: Path, limit: int = 20) -> tuple[str, ...]:
    """Files bundled beside a host skill's SKILL.md, sampled.

    SKILL.md itself is excluded — its content is inlined right above the
    listing. So are dotfiles and macOS AppleDouble stubs (._foo), which appear
    whenever a skill has been zipped on a Mac.
    """
    try:
        out = []
        for f in sorted(root.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(root)
            if any(p in _SKIP_DIRS for p in rel.parts):
                continue
            if any(p.startswith(".") for p in rel.parts):
                continue
            if rel.name == "SKILL.md":
                continue
            out.append(str(rel))
            if len(out) >= limit:
                break
        return tuple(out)
    except OSError:
        return ()


def inline_references(skill_dir: Path, metadata: dict) -> tuple[str, ...]:
    """A built-in's ``inline-references``: Markdown files under ``references/``, read in order."""
    names = metadata.get("inline-references", [])
    if not names:
        return ()
    if not isinstance(names, list):
        raise ValueError("inline-references must list Markdown files under references/")
    texts = []
    for filename in names:
        if not isinstance(filename, str) or Path(filename).name != filename or not filename.endswith(".md"):
            raise ValueError("Invalid built-in Skill reference filename")
        reference = (skill_dir / "references" / filename).resolve()
        if not reference.is_relative_to(skill_dir):
            raise ValueError("Built-in Skill reference outside its bundle")
        texts.append(reference.read_text(encoding="utf-8"))
    return tuple(texts)


class HostFilesystemSkillProvider:
    """Filesystem provider over fixed roots on the backend host.

    The roots are captured when the registry is assembled. A session's
    project directory lives in its sandbox, not on this host, so no root is
    derived from a session's workdir.
    """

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
        # Application checkout workflows are authoritative in main even when
        # the session executes in a remote sandbox workdir.
        return (scope.project_scope() if self._project else ScopeKey()), self._roots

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
                        trust="host",
                        resource_base=_sandbox_bundle(skill_md.parent, name),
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
        skill_dir = resolved.parent
        return SkillDefinition(
            name=name,
            description=clip_description(metadata.get("description", "")),
            source=candidate.source,
            content=body,
            path=str(skill_dir),
            # The agent's tools cannot open these; the loader names them.
            files=bundled_files(skill_dir),
            allowed_tools=candidate.allowed_tools,
            metadata=dict(metadata),
            trust="host",
            resource_base=candidate.resource_base,
            # Only a built-in shows reference guides: its runtime copy is in
            # the sandbox, but the guides are instructions the model needs.
            references=inline_references(skill_dir, metadata) if candidate.resource_base else (),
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
