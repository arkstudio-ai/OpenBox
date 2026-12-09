"""File snapshot system using git for tracking changes in the sandbox.

Each agent step records a snapshot (git tree hash) before and after execution.
This enables:
- Computing diffs between steps
- Reverting to a specific snapshot
- Tracking file changes across the session

The git store lives *outside* the directory it snapshots — one store per
project, under /workspace/.openbox/snapshots — driven with `--git-dir` and
`--work-tree`. Initialising a repo inside the project instead would put a .git
the agent can see (and commit into) in the middle of the user's files, and
would collide with whatever repository the agent clones there itself.

Sessions in one project share a directory, so they share a store, so they share
one index file. Two concurrent `git add -A` runs against one index corrupt it;
every command here is therefore serialised per store.
"""
import asyncio
import re
import shlex
from dataclasses import dataclass

from core.log import create_logger
from core.git_path import unquote_git_path
from project.workspace import SNAPSHOT_ROOT, project_directory, slug_for

log = create_logger("snapshot")

#: Paths that must never enter a snapshot. Restoring one would take minutes and
#: the contents are reproducible from a lockfile. `git clean` also leaves
#: ignored paths alone, so this doubles as protection during a revert.
EXCLUDE = [
    "node_modules/", ".venv/", "venv/", "__pycache__/", ".mypy_cache/",
    ".pytest_cache/", ".ruff_cache/", "dist/", "build/", ".next/", ".cache/",
    "target/", "*.pyc", ".DS_Store",
    ".openbox/", "tmp/", "temp/", "renders/", "outputs/",
    "*.[mM][pP]4", "*.[mM][oO][vV]", "*.mkv", "*.webm", "*.avi", "*.m4v",
    "*.mp3", "*.wav", "*.m4a", "*.aac", "*.flac", "*.ogg",
    "*.png", "*.jpg", "*.jpeg", "*.webp", "*.gif", "*.zip", "*.tar", "*.gz",
]

#: A full SHA-1 or SHA-256 object id, as write-tree prints it. Ids are put into
#: shell commands, so nothing else is accepted.
_TREE_ID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

#: Each session's pre-revert snapshot, as a ref in its project's store, so an
#: undo survives a restart and works from any backend worker, and git keeps
#: the tree. Outside refs/openbox/, whose refs the bounded snapshot trims.
_REVERT_REFS = "refs/openbox-revert/"

#: One lock per store, so two sessions in the same project cannot run git
#: against the same index at once.
_locks: dict[str, asyncio.Lock] = {}
#: Stores already initialised this process; `git init` is idempotent but the
#: round trip to the sandbox is not free.
_ready: set[str] = set()


def is_snapshot_id(value: str | None) -> bool:
    """Whether ``value`` is a snapshot id: a full object id, nothing a shell could read otherwise."""
    return bool(value) and _TREE_ID.fullmatch(value) is not None


def _revert_ref(session_id: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id):
        return None
    return _REVERT_REFS + session_id


def _lock(gitdir: str) -> asyncio.Lock:
    lock = _locks.get(gitdir)
    if lock is None:
        lock = _locks.setdefault(gitdir, asyncio.Lock())
    return lock


@dataclass
class Store:
    """Where a session's snapshots are kept, and what they cover."""

    gitdir: str
    workdir: str

    def git(self, *args: str) -> str:
        """A git command against this store, every word quoted for the shell."""
        return shlex.join(["git", f"--git-dir={self.gitdir}", f"--work-tree={self.workdir}", *args])


async def _store(session_id: str) -> Store:
    """Resolve the snapshot store for a session's project."""
    slug = "default"
    try:
        from session.session import project_id_for
        slug = await slug_for(await project_id_for(session_id))
    except Exception as e:
        log.debug(f"Could not resolve project for {session_id}: {e}")
    return Store(gitdir=f"{SNAPSHOT_ROOT}/{slug}", workdir=project_directory(slug))


async def _open_space(session_id: str, user_id: str | None, what: str):
    """The session's execution space for a caller that has none at hand, or None (logged).

    Whose space this is has to be said, not assumed. Falling back to a
    default user here could acquire — or create — a container belonging to
    someone else. A snapshot is best effort; skipping one is strictly better
    than touching the wrong space.
    """
    from agent.extensions import open_execution_space
    try:
        if not user_id:
            log.warning("No sandbox and no user_id for snapshot; skipping")
            raise RuntimeError("snapshot needs an owner to acquire a sandbox")
        space = await open_execution_space(session_id, user_id)
        if space is None:
            raise RuntimeError("no execution space is registered")
        return space
    except Exception as e:
        log.warning(f"Cannot get sandbox for {what}: {e}")
        return None


async def _ensure_store(sandbox, store: Store) -> bool:
    """Create the store and its exclude file. Idempotent."""
    cache_key = (getattr(sandbox, "desktop_id", None) or getattr(sandbox, "base_url", None) or id(sandbox), store.gitdir)
    if cache_key in _ready:
        return True
    # Migrated desktops grant the execution user directory ACLs; an inherited
    # root-owned exclude file may only be readable. Replace the managed file
    # atomically in its directory so old snapshot objects and ACLs stay intact.
    excludes = shlex.quote("\n".join(EXCLUDE) + "\n")
    info = shlex.quote(store.gitdir + "/info")
    script = (
        f"mkdir -p {shlex.quote(store.gitdir)} {shlex.quote(store.workdir)} && "
        f"git --git-dir={shlex.quote(store.gitdir)} init -q && mkdir -p {info} && "
        f"cd {info} && if ! printf %s {excludes} | cmp -s - exclude; then "
        f'tmp=$(mktemp .openbox-exclude.XXXXXX) && '
        f'printf %s {excludes} > "$tmp" && mv -f "$tmp" exclude; fi'
    )
    try:
        result = await sandbox.execute(script, workdir=store.workdir, timeout=60)
    except Exception as e:
        log.warning(f"Could not initialise snapshot store {store.gitdir}: {e}")
        return False
    if result.exit_code != 0:
        log.warning(f"Snapshot store init failed: {result.stderr}")
        return False
    _ready.add(cache_key)
    return True


@dataclass
class FileDiff:
    path: str
    additions: int = 0
    deletions: int = 0
    status: str = "modified"  # "added", "modified", "deleted"


async def track(session_id: str, sandbox=None, user_id: str | None = None) -> str | None:
    """Create a snapshot of the current state using git write-tree.

    Returns a snapshot ID (git tree hash) or None on failure.
    Requires a SandboxClient instance to execute git commands inside the sandbox.
    """
    if sandbox is None and (sandbox := await _open_space(session_id, user_id, "snapshot")) is None:
        return None

    store = await _store(session_id)
    try:
        async with _lock(store.gitdir):
            if not await _ensure_store(sandbox, store):
                return None
            tree_hash = await _write_tree_locked(sandbox, store)

        if tree_hash:
            log.debug(f"Snapshot created: {tree_hash[:12]} for session {session_id[:8]}")
            return tree_hash

        return None

    except Exception as e:
        log.warning(f"Failed to create snapshot for session {session_id}: {e}")
        return None


async def _write_tree_locked(sandbox, store: Store) -> str | None:
    """Snapshot the work tree; the caller holds the store's lock."""
    # write-tree, not commit: the tree hash alone is enough to restore
    # from, and skipping the commit keeps the store free of a history
    # nobody reads. Keep both commands in one remote request: a tunnel
    # can spend seconds establishing a new connection. && preserves
    # the rule that failed staging must not produce a snapshot. A space
    # whose storage is managed (``bounded_snapshots``, the sandbox's managed
    # cache) keeps bounded code-only snapshots.
    from snapshot.storage import command as managed_snapshot_command
    script = (managed_snapshot_command(store.gitdir, store.workdir) if getattr(sandbox, "bounded_snapshots", False)
              else f"{store.git('add', '-A')} && {store.git('write-tree')}")
    result = await sandbox.execute(script, workdir=store.workdir)
    if result.exit_code != 0:
        log.warning(f"Snapshot staging/write-tree failed: {result.stderr}")
        return None
    return result.stdout.strip() or None


async def restore(
    snapshot_id: str,
    session_id: str,
    sandbox=None,
    user_id: str | None = None,
    *,
    newer: str | None = None,
) -> bool:
    """Restore the working directory to a snapshot state.

    ``newer`` is a snapshot of the directory as it is now; without one, a fresh
    snapshot is taken first, and the restore is refused if none can be. The
    work tree then moves from ``newer`` to the target the way a checkout
    switches branches: every file is written from the target, and only paths
    that ``newer`` holds and the target lacks are removed. A file in neither
    tree stays. Under the managed cache, bounded snapshots skip files over
    2 MiB: such a file was never recorded, so nothing could bring it back.
    Ignored paths (node_modules and friends) are in no tree and stay too,
    which is what makes a revert survivable.
    Returns True on success, False on failure.

    Note this reverts the whole project directory, not just one session's work.
    Sessions in a project share the directory by design, so a revert is scoped
    to the project the same way an `undo` in a shared checkout would be.
    """
    if not is_snapshot_id(snapshot_id) or (newer is not None and not is_snapshot_id(newer)):
        return False

    if sandbox is None and (sandbox := await _open_space(session_id, user_id, "restore")) is None:
        return False

    store = await _store(session_id)
    try:
        async with _lock(store.gitdir):
            if not await _ensure_store(sandbox, store):
                return False
            if newer is None:
                newer = await _write_tree_locked(sandbox, store)
                if newer is None:
                    log.warning(f"Not restoring {snapshot_id[:12]}: the current files have no snapshot")
                    return False

            # The index must hold ``newer`` for the two-tree switch; --reset
            # lets the switch overwrite edits made since. checkout-index then
            # forces every target file, as a plain restore always did.
            for args in (("read-tree", newer), ("read-tree", "--reset", "-u", newer, snapshot_id),
                         ("checkout-index", "-a", "-f")):
                result = await sandbox.execute(store.git(*args), workdir=store.workdir)
                if result.exit_code != 0:
                    log.warning(f"git {' '.join(args)} failed: {result.stderr}")
                    return False

        log.info(f"Restored snapshot {snapshot_id[:12]} for session {session_id[:8]}")
        return True

    except Exception as e:
        log.warning(f"Failed to restore snapshot {snapshot_id}: {e}")
        return False


#: Message ids go into a shell command too.
_MESSAGE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


@dataclass(frozen=True)
class RevertPoint:
    """The files a revert of a session replaced, and the session's newest message at the time."""

    #: What the ref names: a commit of ``tree``, or ``tree`` itself for a
    #: point saved before the message was recorded with it.
    target: str
    tree: str
    #: None for such an older point: whether the session moved on since is unknown.
    last_message_id: str | None


async def save_revert_point(session_id: str, tree: str, sandbox, *, last_message_id: str) -> bool:
    """Remember the tree a revert of this session left, for its undo.

    The ref names a commit of the tree whose message is the session's newest
    message id, so the undo can tell whether the conversation moved on, and
    both are kept or replaced together.
    """
    ref = _revert_ref(session_id)
    if ref is None or not is_snapshot_id(tree) or not _MESSAGE_ID.fullmatch(last_message_id or ""):
        return False
    store = await _store(session_id)
    async with _lock(store.gitdir):
        if not await _ensure_store(sandbox, store):
            return False
        made = await sandbox.execute(store.git(
            "-c", "user.name=OpenBox", "-c", "user.email=snapshot@openbox.invalid",
            "commit-tree", "--no-gpg-sign", tree, "-m", last_message_id), workdir=store.workdir)
        commit = (made.stdout or "").strip()
        if made.exit_code != 0 or not is_snapshot_id(commit):
            log.warning(f"Could not save the revert point of {session_id}: {made.stderr}")
            return False
        result = await sandbox.execute(store.git("update-ref", ref, commit), workdir=store.workdir)
    if result.exit_code != 0:
        log.warning(f"Could not save the revert point of {session_id}: {result.stderr}")
        return False
    return True


async def revert_point(session_id: str, sandbox) -> RevertPoint | None:
    """What the last revert of this session left, until its undo succeeds."""
    ref = _revert_ref(session_id)
    if ref is None:
        return None
    store = await _store(session_id)
    result = await sandbox.execute(store.git(
        "for-each-ref", "--format=%(objectname) %(objecttype) %(tree) %(contents:subject)", ref),
        workdir=store.workdir)
    parts = (result.stdout or "").split()
    if result.exit_code != 0 or not parts or not is_snapshot_id(parts[0]):
        return None
    if parts[1:] == ["tree"]:
        return RevertPoint(target=parts[0], tree=parts[0], last_message_id=None)
    if (len(parts) == 4 and parts[1] == "commit" and is_snapshot_id(parts[2])
            and _MESSAGE_ID.fullmatch(parts[3])):
        return RevertPoint(target=parts[0], tree=parts[2], last_message_id=parts[3])
    return None


async def clear_revert_point(session_id: str, point: RevertPoint, sandbox) -> None:
    """Forget a spent revert point; a newer revert's point is left alone."""
    ref = _revert_ref(session_id)
    if ref is None or not is_snapshot_id(point.target):
        return
    store = await _store(session_id)
    async with _lock(store.gitdir):
        await sandbox.execute(store.git("update-ref", "-d", ref, point.target), workdir=store.workdir)


async def diff(from_snapshot: str, to_snapshot: str, sandbox=None, session_id: str = "", user_id: str | None = None) -> list[FileDiff]:
    """Compute diff between two snapshots using git diff-tree.

    Returns a list of FileDiff objects describing the changes.
    """
    if not is_snapshot_id(from_snapshot) or not is_snapshot_id(to_snapshot) or from_snapshot == to_snapshot:
        return []

    if sandbox is None and (sandbox := await _open_space(session_id, user_id, "diff")) is None:
        return []

    store = await _store(session_id)
    try:
        # Get diff stats between two tree objects
        result = await sandbox.execute(
            store.git("diff-tree", "--no-renames", "--numstat", "-z", "-r", from_snapshot, to_snapshot),
            workdir=store.workdir,
        )
        if result.exit_code != 0:
            log.warning(f"git diff-tree failed: {result.stderr}")
            return []

        diffs = []
        for line in result.stdout.split("\0"):
            if not line:
                continue
            parts = line.split("\t", 2)
            if len(parts) < 3:
                continue

            additions_str, deletions_str, path = parts
            additions = int(additions_str) if additions_str != "-" else 0
            deletions = int(deletions_str) if deletions_str != "-" else 0

            # Determine status
            if additions > 0 and deletions == 0:
                status = "added"
            elif additions == 0 and deletions > 0:
                status = "deleted"
            else:
                status = "modified"

            diffs.append(FileDiff(
                path=path,
                additions=additions,
                deletions=deletions,
                status=status,
            ))

        # Also get file status (A/M/D) for more accurate status info
        status_result = await sandbox.execute(
            store.git("diff-tree", "--no-renames", "--name-status", "-z", "-r", from_snapshot, to_snapshot),
            workdir=store.workdir,
        )
        if status_result.exit_code == 0:
            status_map = {}
            fields = status_result.stdout.split("\0")
            for index in range(0, len(fields) - 1, 2):
                status_char, path = fields[index:index + 2]
                status_map[path] = ("added" if status_char.startswith("A") else
                                    "deleted" if status_char.startswith("D") else "modified")

            for d in diffs:
                if d.path in status_map:
                    d.status = status_map[d.path]

        return diffs

    except Exception as e:
        log.warning(f"Failed to compute diff: {e}")
        return []


async def diff_full(from_snapshot: str, to_snapshot: str, sandbox=None, session_id: str = "", user_id: str | None = None) -> list[dict]:
    """Compute full diff with hunks between two snapshots.

    Returns a list of DiffEntry-compatible dicts including hunks.
    """
    if not is_snapshot_id(from_snapshot) or not is_snapshot_id(to_snapshot) or from_snapshot == to_snapshot:
        return []

    if sandbox is None and (sandbox := await _open_space(session_id, user_id, "diff_full")) is None:
        return []

    store = await _store(session_id)
    try:
        # Get unified diff
        result = await sandbox.execute(
            store.git("diff", "--no-renames", "--unified=3", from_snapshot, to_snapshot),
            workdir=store.workdir,
        )
        if result.exit_code != 0:
            # Fallback to basic diff
            basic = await diff(from_snapshot, to_snapshot, sandbox, session_id)
            return [
                {"path": d.path, "additions": d.additions,
                 "deletions": d.deletions, "status": d.status, "hunks": []}
                for d in basic
            ]

        return _parse_unified_diff(result.stdout)

    except Exception as e:
        log.warning(f"Failed to compute full diff: {e}")
        return []


def _parse_unified_diff(diff_text: str) -> list[dict]:
    """Parse unified diff output into DiffEntry-compatible dicts."""
    import re

    entries = []
    current_entry = None
    current_hunk = None

    for line in diff_text.split("\n"):
        # New file diff header
        if line.startswith("diff --git"):
            if current_entry:
                if current_hunk:
                    current_entry["hunks"].append(current_hunk)
                entries.append(current_entry)
            current_entry = {
                "path": "", "additions": 0, "deletions": 0,
                "status": "modified", "hunks": [],
            }
            current_hunk = None
            continue

        if not current_entry:
            continue

        # File path from --- / +++ lines
        if current_hunk is None and line.startswith(("--- ", "+++ ")):
            # Git may append a tab separator after a path containing spaces;
            # an actual tab in the filename itself is C-quoted as \\t.
            marker, encoded = line[:3], line[4:].removesuffix("\t")
            path = unquote_git_path(encoded)
            if path == "/dev/null":
                current_entry["status"] = "added" if marker == "---" else "deleted"
            elif path.startswith(("a/", "b/")):
                if marker == "+++" or not current_entry["path"]:
                    current_entry["path"] = path[2:]
            continue

        # Hunk header
        hunk_match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if hunk_match:
            if current_hunk:
                current_entry["hunks"].append(current_hunk)
            current_hunk = {
                "old_start": int(hunk_match.group(1)),
                "old_count": int(hunk_match.group(2) or 1),
                "new_start": int(hunk_match.group(3)),
                "new_count": int(hunk_match.group(4) or 1),
                "lines": [],
            }
            continue

        if current_hunk is None:
            continue

        # Diff lines
        if line.startswith("+"):
            current_hunk["lines"].append({
                "type": "add", "content": line[1:],
                "old_line": None,
                "new_line": current_hunk["new_start"] + sum(
                    1 for l in current_hunk["lines"] if l["type"] in ("add", "context")
                ),
            })
            current_entry["additions"] += 1
        elif line.startswith("-"):
            current_hunk["lines"].append({
                "type": "del", "content": line[1:],
                "old_line": current_hunk["old_start"] + sum(
                    1 for l in current_hunk["lines"] if l["type"] in ("del", "context")
                ),
                "new_line": None,
            })
            current_entry["deletions"] += 1
        elif line.startswith(" "):
            old_line = current_hunk["old_start"] + sum(
                1 for l in current_hunk["lines"] if l["type"] in ("del", "context")
            )
            new_line = current_hunk["new_start"] + sum(
                1 for l in current_hunk["lines"] if l["type"] in ("add", "context")
            )
            current_hunk["lines"].append({
                "type": "context", "content": line[1:],
                "old_line": old_line, "new_line": new_line,
            })

    # Don't forget the last entry
    if current_entry:
        if current_hunk:
            current_entry["hunks"].append(current_hunk)
        entries.append(current_entry)

    return entries
