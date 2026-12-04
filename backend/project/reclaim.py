"""Finish permanent deletion of directories detached by an approved project deletion."""
from __future__ import annotations

import re
import shlex

from sqlalchemy import select

from core.log import create_logger
from db.base import get_db_session
from db.models.project import Project
from project.workspace import INTERNAL_ROOT, ProjectDirectoryUnavailable

log = create_logger("project.reclaim")

# A staged name records the project and the directory's device and inode.
# Retrying can only remove the same directory, even if the slug is reused.
DELETION_ROOT = f"{INTERNAL_ROOT}/project-deletions"
_PROJECT_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_STAGED_NAME = re.compile(r"([a-zA-Z0-9_-]{1,64})\.([0-9]+-[0-9]+)")


def _safe_staging_root() -> str:
    return f"[ ! -L {shlex.quote(INTERNAL_ROOT)} ] && [ ! -L {shlex.quote(DELETION_ROOT)} ]"


async def detach(sandbox, project_id: str, directory: str) -> str | None:
    """Move the directory to its unique cleanup path. Return its name if present."""
    if not _PROJECT_ID.fullmatch(project_id):
        raise ProjectDirectoryUnavailable("Invalid project directory identity.")
    source = shlex.quote(directory)
    root = shlex.quote(DELETION_ROOT)
    # When a prior attempt's outcome is unclear, only accept the existing
    # staged directory if the source is absent. Never overwrite either path.
    command = (
        f"{_safe_staging_root()} || exit 1\n"
        "staged=\n"
        f"for entry in {root}/{project_id}.*; do\n"
        '    if [ ! -e "$entry" ] && [ ! -L "$entry" ]; then continue; fi\n'
        f'    [ -z "$staged" ] && [ -d "$entry" ] && [ ! -L "$entry" ] && '
        f"[ ! -e {source} ] && [ ! -L {source} ] || exit 1\n"
        '    staged=${entry##*/}\n'
        "done\n"
        'if [ -n "$staged" ]; then\n'
        '    printf \'%s\\n\' "$staged"\n'
        f"elif [ -d {source} ] && [ ! -L {source} ]; then\n"
        f"    identity=$(stat -c '%d-%i' -- {source}) || exit 1\n"
        f'    staged="{project_id}.$identity"\n'
        f'    mkdir -p -- {root} && mv -T -- {source} {root}/"$staged" && printf \'%s\\n\' "$staged"\n'
        f"elif [ ! -e {source} ] && [ ! -L {source} ]; then\n"
        "    printf 'missing\\n'\n"
        "else\n"
        "    exit 1\n"
        "fi"
    )
    try:
        result = await sandbox.execute(command, timeout=30)
    except Exception as exc:
        log.warning("Could not detach project %s: %s", project_id, type(exc).__name__)
        raise ProjectDirectoryUnavailable("Could not prepare the project directory for deletion.") from exc
    outcome = result.stdout.strip()
    if result.exit_code == 0:
        if outcome == "missing":
            return None
        match = _STAGED_NAME.fullmatch(outcome)
        if match and match[1] == project_id:
            return outcome
    raise ProjectDirectoryUnavailable("Could not prepare the project directory for deletion.")


async def purge(sandbox, staged_name: str) -> bool:
    """Remove the staged directory, leaving it for a later sweep on failure."""
    match = _STAGED_NAME.fullmatch(staged_name)
    if match is None:
        return False
    project_id, identity = match.groups()
    target = shlex.quote(f"{DELETION_ROOT}/{staged_name}")
    command = (
        f"{_safe_staging_root()} && [ ! -L {target} ] && "
        f"{{ [ ! -e {target} ] || {{ [ -d {target} ] && "
        f'[ "$(stat -c \'%d-%i\' -- {target})" = {identity} ] && rm -rf -- {target} && [ ! -e {target} ]; }}; }}'
    )
    try:
        result = await sandbox.execute(command, timeout=60)
        if result.exit_code == 0:
            return True
    except Exception as exc:
        log.warning("Project directory cleanup deferred for %s: %s", project_id, type(exc).__name__)
        return False
    log.warning("Project directory cleanup deferred for %s: exit %s", project_id, result.exit_code)
    return False


async def reclaim(sandbox, workspace_id: str) -> None:
    """Retry staged removals for committed project deletions on this desktop."""
    root = shlex.quote(DELETION_ROOT)
    result = await sandbox.execute(
        f"{_safe_staging_root()} || exit 1\n"
        f"for entry in {root}/*; do\n"
        '    if [ -d "$entry" ] && [ ! -L "$entry" ]; then printf \'%s\\n\' "${entry##*/}"; fi\n'
        "done",
        timeout=30,
    )
    if result.exit_code != 0:
        log.warning("Could not list staged project directories for workspace %s", workspace_id)
        return
    staged = [match for name in result.stdout.splitlines() if (match := _STAGED_NAME.fullmatch(name))]
    if not staged:
        return
    async with get_db_session() as db:
        deleted_ids = set(await db.scalars(select(Project.id).where(
            Project.id.in_({match[1] for match in staged}),
            Project.workspace_id == workspace_id, Project.is_deleted.is_(True),
        )))
    for match in staged:
        if match[1] in deleted_ids:
            await purge(sandbox, match[0])
