"""Projects as the unit a workspace is organised around.

A project is a named directory under /workspace that sessions run inside. Two
sessions in the same project share the directory and see each other's edits —
the same thing that happens when you open two terminals in one repository.

This mirrors how opencode, Codex and Claude Code all scope work: a project is a
directory, a session is a conversation bound to it. Where opencode *derives* the
project from a git remote, OpenBox lets the user name it, because the sandbox
starts empty and there is no repository to derive an identity from until the
agent puts one there.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import shlex
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select, text, update

from core.config import get_config
from core.identifier import generate_id
from core.log import create_logger
from db.base import get_db_session
from db.models.project import Project as ProjectORM

log = create_logger("project.workspace")

WORKSPACE_ROOT = "/workspace"
#: Everything OpenBox keeps for itself lives here, so a project directory
#: contains only the user's files. Snapshots in particular must stay outside
#: the tree they are snapshotting.
INTERNAL_ROOT = f"{WORKSPACE_ROOT}/.openbox"
CACHE_ROOT = f"{INTERNAL_ROOT}/cache"
PENDING_ROOT = f"{INTERNAL_ROOT}/pending"
SNAPSHOT_ROOT = f"{INTERNAL_ROOT}/snapshots"

#: The slug is what the sandbox uses as a directory (/workspace/default), so
#: it stays ASCII no matter what the project is called on screen.
DEFAULT_SLUG = "default"
DEFAULT_NAME = "默认空间"

#: A slug becomes a directory name, so it has to be safe as a path segment and
#: as a shell word. Leading dots are excluded to keep projects out of the same
#: namespace as .openbox.
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
RESERVED_SLUGS = {
    "", ".", "..", ".openbox", "sessions", "skills", "trash", "snapshots",
    "uploads", "exports", "generated_videos",
}


class ProjectError(Exception):
    """Something the user can fix — surfaced as a 4xx, not a 500."""


class ProjectDirectoryUnavailable(ProjectError):
    """The project directory could not be prepared for deletion."""


@dataclass
class ProjectInfo:
    id: str
    user_id: str
    workspace_id: str
    name: str
    slug: str
    description: str | None = None
    created_at: str = ""
    updated_at: str = ""
    #: Filled in by the API layer; not stored.
    session_count: int = 0

    @property
    def directory(self) -> str:
        return project_directory(self.slug)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "workspace_id": self.workspace_id,
            "name": self.name,
            "slug": self.slug,
            "description": self.description,
            "directory": self.directory,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "session_count": self.session_count,
        }


def project_directory(slug: str) -> str:
    """Where a project's files live inside the sandbox."""
    return f"{WORKSPACE_ROOT}/{slug}"


def snapshot_store_directory(slug: str) -> str:
    """Where the snapshots of a project's directory are kept inside the sandbox."""
    return f"{SNAPSHOT_ROOT}/{slug}"


def user_scope_for_identity(user_id: str) -> str:
    """Opaque identity used by catalogue adapters, independent of disk layout."""
    from sandbox.client import user_scope_for
    return user_scope_for(user_id)


def user_directory(user_id: str) -> str:
    """The existing per-user desktop is the physical isolation boundary."""
    return WORKSPACE_ROOT


def asset_sandbox_path(user_id: str, project_id: str | None, name: str,
                       asset_id: str | None = None) -> str:
    """Stable asset identity; old callers without IDs retain their legacy path."""
    import posixpath
    if not name or posixpath.basename(name) != name or name in {".", ".."} or "\\" in name or "\0" in name:
        raise ValueError("Invalid attachment filename")
    from sandbox.managed_cache import enabled
    if asset_id and enabled():
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", asset_id):
            raise ValueError("Invalid asset ID")
        return f"{CACHE_ROOT}/assets/{asset_id}/{name}"
    return f"{WORKSPACE_ROOT}/uploads/{name}"


def slugify(name: str) -> str:
    """Turn a display name into a directory-safe slug.

    Non-ASCII names (Chinese, for instance) can slugify to nothing; the caller
    is expected to fall back to a generated slug rather than write an empty
    path segment.
    """
    slug = (name or "").strip().lower()
    slug = re.sub(r"[\s_]+", "-", slug)
    slug = re.sub(r"[^a-z0-9._-]", "", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("-.")
    return slug[:64]


def validate_slug(slug: str) -> str:
    if slug in RESERVED_SLUGS:
        raise ProjectError(f"'{slug}' is reserved and cannot be used as a project name")
    if not SLUG_RE.match(slug):
        raise ProjectError(
            "Project id must start with a letter or digit and contain only "
            "lowercase letters, digits, dot, dash or underscore"
        )
    return slug


def _row_to_info(row: ProjectORM) -> ProjectInfo:
    return ProjectInfo(
        id=row.id,
        user_id=row.user_id,
        workspace_id=row.workspace_id,
        name=row.name,
        slug=row.slug or row.id,
        description=row.description,
        created_at=row.created_at.isoformat() if row.created_at else "",
        updated_at=row.updated_at.isoformat() if row.updated_at else "",
    )


# ---------------------------------------------------------------------------
# Slug cache
#
# The agent loop resolves a session's working directory on every step. That is
# one lookup per step per session, for a value that changes only when a project
# is renamed or deleted — both of which invalidate here.
# ---------------------------------------------------------------------------

_slug_cache: dict[str, str] = {}


def _cache_put(project_id: str, slug: str) -> None:
    _slug_cache[project_id] = slug


def invalidate_slug(project_id: str) -> None:
    _slug_cache.pop(project_id, None)


async def slug_for(project_id: str) -> str:
    """The directory name for a project id, defaulting to `default`.

    Never raises: a session pointing at a project that has gone away still has
    to run somewhere, and failing the whole turn over a missing directory name
    would be worse than putting it in the default project.
    """
    if not project_id:
        return DEFAULT_SLUG
    cached = _slug_cache.get(project_id)
    if cached:
        return cached
    try:
        async with get_db_session() as db:
            row = (await db.execute(
                select(ProjectORM).where(ProjectORM.id == project_id)
            )).scalar_one_or_none()
    except Exception as e:
        log.warning(f"Could not resolve project {project_id}: {e}")
        return DEFAULT_SLUG
    if not row or not row.slug:
        return DEFAULT_SLUG
    _cache_put(project_id, row.slug)
    return row.slug


async def workdir_for_session(session) -> str:
    """The directory a session's tools run in."""
    return project_directory(await slug_for(getattr(session, "project_id", "") or ""))


# ---------------------------------------------------------------------------
# CRUD
# ---------------------------------------------------------------------------

async def list_projects(workspace_id: str) -> list[ProjectInfo]:
    async with get_db_session() as db:
        rows = (await db.execute(
            select(ProjectORM).where(
                ProjectORM.workspace_id == workspace_id,
                ProjectORM.is_deleted == False,  # noqa: E712
            ).order_by(ProjectORM.created_at.desc(), ProjectORM.id.desc())
        )).scalars().all()
    out = []
    for r in rows:
        info = _row_to_info(r)
        _cache_put(info.id, info.slug)
        out.append(info)
    return out


async def get_project(
    project_id: str, user_id: str, workspace_id: str | None = None
) -> ProjectInfo | None:
    async with get_db_session() as db:
        conditions = [
            ProjectORM.id == project_id,
            ProjectORM.user_id == user_id,
            ProjectORM.is_deleted == False,  # noqa: E712
        ]
        if workspace_id:
            conditions.append(ProjectORM.workspace_id == workspace_id)
        row = (await db.execute(select(ProjectORM).where(*conditions))).scalar_one_or_none()
    return _row_to_info(row) if row else None


async def get_by_slug(
    slug: str, user_id: str, workspace_id: str | None = None
) -> ProjectInfo | None:
    async with get_db_session() as db:
        conditions = [
            ProjectORM.user_id == user_id,
            ProjectORM.slug == slug,
            ProjectORM.is_deleted == False,  # noqa: E712
        ]
        if workspace_id:
            conditions.append(ProjectORM.workspace_id == workspace_id)
        row = (await db.execute(select(ProjectORM).where(*conditions))).scalar_one_or_none()
    return _row_to_info(row) if row else None


async def get_by_workspace_slug(slug: str, workspace_id: str) -> ProjectInfo | None:
    """Find the shared project namespace entry for a workspace.

    Project mutations remain owner-scoped, but the workspace project list is
    shared.  In particular, a newly joined member must reuse the workspace's
    existing default project instead of creating a second ``default`` row
    owned by themselves.
    """
    async with get_db_session() as db:
        row = (await db.execute(
            select(ProjectORM).where(
                ProjectORM.workspace_id == workspace_id,
                ProjectORM.slug == slug,
                ProjectORM.is_deleted == False,  # noqa: E712
            ).order_by(ProjectORM.created_at.asc()).limit(1)
        )).scalar_one_or_none()
    return _row_to_info(row) if row else None


def _directory_namespace(statement, workspace_id: str):
    """Limit a project query to the projects whose slugs name directories on the same desktop."""
    config = get_config()
    if config.sandbox_provider == "wuying" and config.wuying_routing == "shared":
        return statement
    return statement.where(ProjectORM.workspace_id == workspace_id)


async def _lock_project_directory(db, slug: str) -> None:
    # Registering a slug checks the projects that hold it, deleted ones
    # included, and some desktops are shared across workspaces. Serialize
    # registration and detachment by slug.
    if db.get_bind().dialect.name == "postgresql":
        digest = hashlib.sha256(f"project-directory:{slug}".encode()).digest()
        key = int.from_bytes(digest[:8], "big", signed=True)
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    elif db.get_bind().dialect.name == "sqlite":
        from session.internal_parts import begin_session_write

        await begin_session_write(db)


async def create_project(
    user_id: str,
    workspace_id: str,
    name: str,
    slug: str | None = None,
    description: str | None = None,
) -> ProjectInfo:
    """Register a project and make sure its directory exists.

    The row is written first: a directory without a row is invisible, while a
    row without a directory is repaired on first use by ensure_directory().
    """
    name = (name or "").strip()
    if not name:
        raise ProjectError("Project name is required")
    if len(name) > 128:
        raise ProjectError("Project name is too long (max 128 characters)")

    candidate = slug.strip().lower() if slug else slugify(name)
    if not candidate:
        # A name with no ASCII letters at all — Chinese, emoji — still deserves
        # a working directory, just not one derived from its characters.
        candidate = f"project-{generate_id()[:8].lower()}"
    validate_slug(candidate)

    now = datetime.now(timezone.utc)
    project_id = generate_id()
    # A deleted project's directory name stays reserved: anything its deletion
    # left behind (a directory awaiting purge, a snapshot store that could not
    # be removed) must never surface in a new project. A name-derived slug
    # gets a short suffix instead; a slug asked for explicitly is refused.
    requested = candidate
    for _attempt in range(8):
        async with get_db_session() as db:
            await _lock_project_directory(db, candidate)
            if await db.scalar(select(ProjectORM.id).where(
                ProjectORM.slug == candidate, ProjectORM.user_id == user_id,
                ProjectORM.workspace_id == workspace_id, ProjectORM.is_deleted.is_(False),
            )):
                if candidate == requested:
                    raise ProjectError(f"A project with id '{candidate}' already exists")
            elif await db.scalar(_directory_namespace(select(ProjectORM.id).where(
                ProjectORM.slug == candidate, ProjectORM.is_deleted.is_(True),
            ), workspace_id).limit(1)) is None:
                db.add(ProjectORM(
                    id=project_id,
                    user_id=user_id,
                    workspace_id=workspace_id,
                    name=name,
                    slug=candidate,
                    description=(description or None),
                    created_at=now,
                    updated_at=now,
                ))
                break
            elif slug:
                raise ProjectError(f"'{candidate}' belonged to a deleted project and cannot be reused")
        candidate = f"{requested[:57]}-{secrets.token_hex(3)}"
    else:
        raise ProjectError("Could not choose a directory name for this project; try another name")

    _cache_put(project_id, candidate)
    info = ProjectInfo(
        id=project_id, user_id=user_id, workspace_id=workspace_id,
        name=name, slug=candidate, description=description,
        created_at=now.isoformat(), updated_at=now.isoformat(),
    )
    log.info(f"Created project {candidate} ({project_id}) for user {user_id}")
    return info


async def rename_project(
    project_id: str, user_id: str, workspace_id: str, name: str
) -> ProjectInfo:
    """Change the display name. The slug — and so the directory — is fixed.

    Moving a live directory would invalidate every path the agent has already
    seen in its own transcript, so the name is presentation only.
    """
    name = (name or "").strip()
    if not name:
        raise ProjectError("Project name is required")
    existing = await get_project(project_id, user_id, workspace_id)
    if not existing:
        raise ProjectError("Project not found")
    async with get_db_session() as db:
        await db.execute(
            update(ProjectORM)
            .where(
                ProjectORM.id == project_id,
                ProjectORM.user_id == user_id,
                ProjectORM.workspace_id == workspace_id,
            )
            .values(name=name, updated_at=datetime.now(timezone.utc))
        )
    existing.name = name
    return existing


async def delete_project(
    project_id: str, user_id: str, workspace_id: str, sandbox=None
) -> str:
    """Delete the project with its sessions and cron jobs, and permanently remove its exclusive directory.

    One transaction deletes the project, every session filed in it and its
    cron jobs, so a refusal (a session still running, the desktop offline)
    leaves all of them as they were. Runs are stopped and session bindings
    released after the commit; the exclusive directory is purged and its
    snapshot store removed last, the store on a best-effort basis.
    """
    from bus import bus
    from db.models.session import Session as SessionORM
    from project import reclaim
    from sandbox import sandbox_manager
    from session.session import delete_session_locked, finish_session_deletion

    info = await get_project(project_id, user_id, workspace_id)
    if not info:
        raise ProjectError("Project not found")
    if info.slug == DEFAULT_SLUG:
        raise ProjectError("The default project cannot be deleted")

    if sandbox is None:
        sandbox = await sandbox_manager.get_client_any(user_id=user_id, workspace_id=workspace_id)

    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        await _lock_project_directory(db, info.slug)
        project = await db.scalar(select(ProjectORM).where(
            ProjectORM.id == project_id, ProjectORM.user_id == user_id,
            ProjectORM.workspace_id == workspace_id, ProjectORM.is_deleted.is_(False),
        ).with_for_update())
        if project is None:
            raise ProjectError("Project not found")

        active = await _active_session_count(db, project_id, workspace_id)
        if active:
            raise ProjectError(
                f"{active} session(s) are still running in this project. "
                "Stop them before deleting it."
            )

        other_projects = _directory_namespace(select(ProjectORM.id).where(
            ProjectORM.id != project_id, ProjectORM.is_deleted.is_(False),
            (ProjectORM.slug == info.slug)
            | ((ProjectORM.slug.is_(None) | (ProjectORM.slug == "")) & (ProjectORM.id == info.slug)),
        ), workspace_id)
        shared_directory = info.slug in RESERVED_SLUGS or await db.scalar(other_projects.limit(1)) is not None
        if not shared_directory:
            if not SLUG_RE.fullmatch(info.slug) and info.slug != info.id:
                raise ProjectDirectoryUnavailable("Invalid project directory identity.")
            if sandbox is None or getattr(sandbox, "workspace_id", None) not in (None, workspace_id):
                raise ProjectDirectoryUnavailable("The project desktop is unavailable. Try again when it is online.")

        project.is_deleted = True
        project.deleted_at = project.updated_at = now
        # Cron jobs belong to the project; they die with it. A claim rechecks
        # is_deleted, so a timer armed for one of them fires nothing.
        from db.models.cron import CronJob
        await db.execute(
            update(CronJob)
            .where(
                CronJob.project_id == project_id,
                CronJob.workspace_id == workspace_id,
                CronJob.is_deleted == False,  # noqa: E712
            )
            .values(enabled=False, is_deleted=True, updated_at=now)
        )
        # The project lock comes first, then the session rows, as a run locks
        # a session before its execution row. On SQLite the directory lock's
        # BEGIN IMMEDIATE already fences every other writer.
        sessions = (await db.scalars(select(SessionORM).where(
            SessionORM.project_id == project_id, SessionORM.workspace_id == workspace_id,
            SessionORM.is_deleted.is_(False),
        ).order_by(SessionORM.id).with_for_update())).all()
        try:
            deleted = [await delete_session_locked(db, row, now) for row in sessions]
        except ValueError as exc:
            raise ProjectError(str(exc)) from exc
        await db.flush()
        staged_name = None if shared_directory else await reclaim.detach(sandbox, project_id, info.directory)
    invalidate_slug(project_id)
    for gone in deleted:
        # The deletion has committed: one session's cleanup failing must not stop the others'.
        try:
            await finish_session_deletion(gone)
        except Exception:
            log.exception(f"Cleanup after deleting session {gone.id} with project {project_id} failed")
        bus.publish("session.deleted", {"userId": gone.user_id, "sessionId": gone.id,
                                        "workspaceId": gone.workspace_id})
    if shared_directory:
        return "shared"
    await remove_snapshot_store(sandbox, info.slug)
    if staged_name and not await reclaim.purge(sandbox, staged_name):
        return "pending"
    return "deleted"


async def active_session_count(project_id: str, workspace_id: str) -> int:
    async with get_db_session() as db:
        return await _active_session_count(db, project_id, workspace_id)


async def _active_session_count(db, project_id: str, workspace_id: str) -> int:
    """Sessions in the project with work under way; deleting the project would delete them too."""
    from db.models.session import Session as SessionORM
    from sqlalchemy import func
    return (await db.execute(
        select(func.count()).select_from(SessionORM).where(
            SessionORM.project_id == project_id,
            SessionORM.workspace_id == workspace_id,
            SessionORM.is_deleted == False,  # noqa: E712
            SessionORM.status != "idle",
        )
    )).scalar_one()


async def session_counts(workspace_id: str, *, user_id: str) -> dict[str, int]:
    """Live session count per project, for the picker."""
    from db.models.session import Session as SessionORM
    from sqlalchemy import func
    from session.policy import readable_session
    async with get_db_session() as db:
        rows = (await db.execute(
            select(SessionORM.project_id, func.count())
            .where(
                readable_session(user_id, workspace_id),
                SessionORM.kind != "assistant",
                SessionORM.parent_id == None,  # noqa: E711
            )
            .group_by(SessionORM.project_id)
        )).all()
    return {pid: count for pid, count in rows}


async def ensure_default_project(user_id: str, workspace_id: str) -> ProjectInfo:
    """The project a session lands in when the user did not pick one."""
    existing = await get_by_workspace_slug(DEFAULT_SLUG, workspace_id)
    if existing:
        _cache_put(existing.id, existing.slug)
        return existing
    return await create_project(user_id, workspace_id, DEFAULT_NAME, slug=DEFAULT_SLUG)


async def resolve_for_session(
    project_id: str | None, user_id: str, workspace_id: str = "ws_default"
) -> str:
    """The project id a new session should be filed under.

    Accepts a real id, a slug, or nothing at all, so callers that only know the
    directory name do not have to look the id up first.
    """
    if project_id and project_id != DEFAULT_SLUG:
        if await get_project(project_id, user_id, workspace_id):
            return project_id
        by_slug = await get_by_slug(project_id, user_id, workspace_id)
        if by_slug:
            return by_slug.id
        log.warning(f"Unknown project {project_id!r}, filing session under default")
    return (await ensure_default_project(user_id, workspace_id)).id


# ---------------------------------------------------------------------------
# Sandbox side
# ---------------------------------------------------------------------------

async def ensure_directory(sandbox, slug: str) -> str:
    """Create the project directory if it is not there yet.

    Called on the path that starts a run, so a project created while the
    sandbox was down still works the first time it is used.
    """
    directory = project_directory(slug)
    if sandbox is None:
        return directory
    try:
        await sandbox.execute(f"mkdir -p {directory}", timeout=30)
    except Exception as e:
        log.warning(f"Could not create {directory}: {e}")
    return directory


async def remove_snapshot_store(sandbox, slug: str) -> bool:
    """Remove a deleted project's snapshot store from its desktop; best effort, logged when it stays.

    Only for a directory no other project shares. Its slug stays reserved
    (``create_project``), so a store left behind is never read again; it
    only takes space.
    """
    store = shlex.quote(snapshot_store_directory(slug))
    # Never follow a link out of the internal tree.
    command = (f"[ ! -L {shlex.quote(INTERNAL_ROOT)} ] && [ ! -L {shlex.quote(SNAPSHOT_ROOT)} ] && "
               f"[ ! -L {store} ] && rm -rf -- {store} && [ ! -e {store} ]")
    try:
        result = await sandbox.execute(command, timeout=60)
    except Exception as exc:
        log.warning(f"Snapshot store of deleted project {slug} kept: {type(exc).__name__}")
        return False
    if result.exit_code != 0:
        log.warning(f"Snapshot store of deleted project {slug} kept: exit {result.exit_code}")
        return False
    return True
