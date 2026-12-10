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

Every operation is one shell request to the space. A snapshot's request also
looks after the store: it creates the store (and its exclude file) when either
is missing or stale, removes an index lock a killed command left behind, and,
in the default store, prunes snapshots older than the revert window once a day.
"""
import asyncio
import re
import shlex
from dataclasses import dataclass

from core.log import create_logger
from core.git_path import unquote_git_path
from project.workspace import project_directory, slug_for, snapshot_store_directory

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

#: How long a snapshot of the default store stays restorable. Once a day a
#: snapshot prunes objects older than this that no newer object, revert point
#: or the store's index still uses. Bounded snapshots keep 7 days as well
#: (snapshot/storage.py).
REVERT_WINDOW_DAYS = 7

#: Every command here runs with this timeout, and the Action Server kills a
#: command's process group when it expires: a lock file older than that has
#: no writer left.
_COMMAND_TIMEOUT = 120
_STALE_LOCK_MINUTES = _COMMAND_TIMEOUT // 60 + 1
#: The daily prune is cut off after this; what it removed so far stays removed.
_PRUNE_SECONDS = 20

#: The full diff reads at most this much patch text from the space and keeps at
#: most this many hunk lines of one file and of all files. Counts and statuses
#: stay whole; an entry that lost lines says ``truncated``.
DIFF_BYTES = 2 * 1024 * 1024
FILE_LINES = 2000
TOTAL_LINES = 10_000
#: The line the space's filter ends a patch with when it stopped at DIFF_BYTES.
#: No line of a unified diff starts with "#".
_CUT = "#openbox-diff-truncated"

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
    return Store(gitdir=snapshot_store_directory(slug), workdir=project_directory(slug))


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


async def _run(sandbox, store: Store, script: str):
    return await sandbox.execute(script, workdir=store.workdir, timeout=_COMMAND_TIMEOUT)


def _create_script(store: Store) -> str:
    """Shell that creates the store, or replaces its exclude file, when either is missing or stale.

    It runs with every snapshot, so a store removed from the space (a disk
    cleanup, a rebuilt desktop) comes back with the next one. Migrated desktops
    grant the execution user directory ACLs; an inherited root-owned exclude
    file may only be readable. The managed file is replaced atomically in its
    directory so old snapshot objects and ACLs stay intact.
    """
    gitdir, workdir = shlex.quote(store.gitdir), shlex.quote(store.workdir)
    info = shlex.quote(store.gitdir + "/info")
    excludes = shlex.quote("\n".join(EXCLUDE) + "\n")
    current = f"[ -f {gitdir}/HEAD ] && printf %s {excludes} | cmp -s - {info}/exclude"
    create = (f"mkdir -p {gitdir} {workdir} && git --git-dir={gitdir} init -q && mkdir -p {info} && "
              f"cd {info} && tmp=$(mktemp .openbox-exclude.XXXXXX) && "
              f'printf %s {excludes} > "$tmp" && mv -f "$tmp" exclude')
    return f"if ! {{ {current}; }}; then ( {create} ) || exit 1; fi"


def _ere(text: str) -> str:
    return re.sub(r"([][.*+?^${}()|\\])", r"\\\1", text)


def _unlock_script(store: Store) -> str:
    """Shell that removes the store's index lock once no command can still hold it.

    A command killed mid-write (its timeout, a cancelled request) leaves
    index.lock, and every later snapshot of the project failed on it. The lock
    goes only when no git process runs on this store and it is older than any
    snapshot command may live; a missing pgrep keeps it.
    """
    lock = shlex.quote(store.gitdir + "/index.lock")
    live = shlex.quote(f"^([^ ]*/)?git --git-dir={_ere(store.gitdir)}( |$)")
    return (f"if [ -e {lock} ]; then pgrep -f -- {live} >/dev/null 2>&1; "
            f"if [ $? -eq 1 ]; then find {lock} -mmin +{_STALE_LOCK_MINUTES} -exec rm -f {{}} +; fi; fi")


def _prune_script(store: Store) -> str:
    """Shell that prunes the default store once a day, before a snapshot.

    The default store writes trees without refs, so nothing else ever removes
    them. ``git prune`` keeps what refs (revert points), the index (the
    project as last snapshotted) and objects newer than the window reach, and
    removes the rest once it is older than the window. An object's age is its
    file's time, which every snapshot refreshes for its tree
    (``_freshen_script``). The marker is touched first, so a prune cut off by
    its time limit is not retried until tomorrow.
    """
    marker = shlex.quote(store.gitdir + "/openbox-pruned")
    prune = shlex.join(["git", f"--git-dir={store.gitdir}", "prune", f"--expire={REVERT_WINDOW_DAYS}.days.ago"])
    return (f'if [ -z "$(find {marker} -mmin -1440 2>/dev/null)" ]; then touch {marker}; '
            f"if command -v timeout >/dev/null 2>&1; then timeout {_PRUNE_SECONDS} {prune}; else {prune}; fi "
            f">/dev/null 2>&1; fi")


def _freshen_script(store: Store) -> str:
    """Shell that marks the tree in ``$tree`` as written now, then prints it.

    write-tree takes an unchanged project's tree from the index without
    writing its object again, so after an idle week the snapshot taken on the
    user's return looked older than the window, and the next day's prune
    removed it. Touching the root tree is enough: the prune keeps whatever a
    recent object reaches. A packed tree has no loose file to touch, and the
    prune never removes packed objects. A tree whose file cannot be touched is
    still a snapshot.
    """
    objects = shlex.quote(store.gitdir + "/objects")
    return f'{{ touch -c {objects}/"${{tree%"${{tree#??}}"}}/${{tree#??}}" 2>/dev/null; printf "%s\\n" "$tree"; }}'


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
    # nobody reads. Keep every command in one remote request: a tunnel
    # can spend seconds establishing a new connection. && preserves
    # the rule that failed staging must not produce a snapshot. A space
    # whose storage is managed (``bounded_snapshots``, the sandbox's managed
    # cache) keeps bounded code-only snapshots, which trim themselves.
    from snapshot.storage import command as managed_snapshot_command
    upkeep = f"{_create_script(store)}; {_unlock_script(store)}; "
    if getattr(sandbox, "bounded_snapshots", False):
        script = upkeep + managed_snapshot_command(store.gitdir, store.workdir)
    else:
        script = (f"{upkeep}{_prune_script(store)}; {store.git('add', '-A')} && "
                  f"tree=$({store.git('write-tree')}) && {_freshen_script(store)}")
    result = await _run(sandbox, store, script)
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
            if newer is None:
                newer = await _write_tree_locked(sandbox, store)
                if newer is None:
                    log.warning(f"Not restoring {snapshot_id[:12]}: the current files have no snapshot")
                    return False

            # The index must hold ``newer`` for the two-tree switch; --reset
            # lets the switch overwrite edits made since. checkout-index then
            # forces every target file, as a plain restore always did.
            result = await _run(sandbox, store, " && ".join((
                store.git("read-tree", newer),
                store.git("read-tree", "--reset", "-u", newer, snapshot_id),
                store.git("checkout-index", "-a", "-f"))))
            if result.exit_code != 0:
                log.warning(f"Restoring {snapshot_id[:12]} failed: {result.stderr}")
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
    commit = store.git("-c", "user.name=OpenBox", "-c", "user.email=snapshot@openbox.invalid",
                       "commit-tree", "--no-gpg-sign", tree, "-m", last_message_id)
    script = f'commit=$({commit}) && {store.git("update-ref", ref)} "$commit" && printf %s "$commit"'
    async with _lock(store.gitdir):
        result = await _run(sandbox, store, script)
    if result.exit_code != 0 or not is_snapshot_id((result.stdout or "").strip()):
        log.warning(f"Could not save the revert point of {session_id}: {result.stderr}")
        return False
    return True


async def revert_point(session_id: str, sandbox) -> RevertPoint | None:
    """What the last revert of this session left, until its undo succeeds."""
    ref = _revert_ref(session_id)
    if ref is None:
        return None
    store = await _store(session_id)
    result = await _run(sandbox, store, store.git(
        "for-each-ref", "--format=%(objectname) %(objecttype) %(tree) %(contents:subject)", ref))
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
        await _run(sandbox, store, store.git("update-ref", "-d", ref, point.target))


def _changes_command(store: Store, from_snapshot: str, to_snapshot: str) -> str:
    """Every changed file's raw record (its status), then its line counts, NUL-separated."""
    return store.git("diff-tree", "-r", "-z", "--no-renames", "--raw", "--numstat", from_snapshot, to_snapshot)


def _full_diff_command(store: Store, from_snapshot: str, to_snapshot: str) -> str:
    """The changed files, an empty field, then the unified diff cut at DIFF_BYTES.

    The patch ignores the space's git configuration where it would change the
    text (colour, external diff and textconv drivers, prefixes). awk passes it
    through by whole lines and ends it with ``_CUT`` when it stopped early.
    """
    patch = store.git("diff", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
                      "--src-prefix=a/", "--dst-prefix=b/", "--unified=3", from_snapshot, to_snapshot)
    cut = shlex.quote(f'{{ n += length($0) + 1; if (n > {int(DIFF_BYTES)}) {{ print "{_CUT}"; exit }} print }}')
    return f"{_changes_command(store, from_snapshot, to_snapshot)} && printf '\\0' && {patch} | LC_ALL=C awk {cut}"


_STATUS = {"A": "added", "D": "deleted"}


def _read_changes(text: str) -> tuple[list[FileDiff], int]:
    """The files of ``diff-tree -z --raw --numstat`` output, and where that output ends.

    git prints every file's raw record (``:modes ids status``, then its path),
    then every file's counts (``added<TAB>deleted<TAB>path``; ``-`` for a binary
    file). An empty field ends the list before a patch.
    """
    statuses: dict[str, str] = {}
    changes: list[FileDiff] = []
    position = 0
    while (end := text.find("\0", position)) >= 0:
        field, position = text[position:end], end + 1
        if not field:
            break
        if field.startswith(":"):
            end = text.find("\0", position)
            if end < 0:
                break
            statuses[text[position:end]] = field.rsplit(" ", 1)[-1][:1]
            position = end + 1
            continue
        parts = field.split("\t", 2)
        if len(parts) == 3:
            added, deleted, path = parts
            changes.append(FileDiff(path=path, additions=int(added) if added != "-" else 0,
                                    deletions=int(deleted) if deleted != "-" else 0))
    for change in changes:
        change.status = _STATUS.get(statuses.get(change.path, ""), "modified")
    return changes, position


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _header_path(line: str) -> str | None:
    """The path a ``diff --git a/P b/P`` header names; without renames both sides name the same one."""
    rest = line[len("diff --git "):]
    if rest.startswith('"'):
        end = 1
        while end < len(rest) and rest[end] != '"':
            end += 2 if rest[end] == "\\" else 1
        side = unquote_git_path(rest[:end + 1])
    else:
        side = rest[:(len(rest) - 1) // 2]
        if rest[len(side) + 1:][2:] != side[2:]:
            return None
    return side[2:] if side.startswith("a/") else None


def _read_patch(patch: str, file_lines: int, total_lines: int) -> tuple[dict[str, list[dict]], set[str], str | None]:
    """The hunks of a unified diff by path, at most ``file_lines`` lines of a file and ``total_lines`` in all.

    One pass: a line's numbers come from counters the hunk header starts, and a
    hunk ends when its header's line counts are used up. Returns the hunks, the
    paths that lost lines to a budget, and the path the patch ended in.
    """
    files: dict[str, list[dict]] = {}
    short: set[str] = set()
    path: str | None = None
    hunk: dict | None = None
    old_left = new_left = old_no = new_no = kept = 0
    left = total_lines
    for line in patch.removesuffix("\n").split("\n"):
        if old_left > 0 or new_left > 0:
            kind = line[:1]
            if kind == "\\":
                continue  # "\ No newline at end of file"
            if kind == "+":
                row = {"type": "add", "content": line[1:], "old_line": None, "new_line": new_no}
                new_no, new_left = new_no + 1, new_left - 1
            elif kind == "-":
                row = {"type": "del", "content": line[1:], "old_line": old_no, "new_line": None}
                old_no, old_left = old_no + 1, old_left - 1
            elif kind == " " or not line:  # diff.suppressBlankEmpty prints a blank context line empty
                row = {"type": "context", "content": line[1:], "old_line": old_no, "new_line": new_no}
                old_no, new_no, old_left, new_left = old_no + 1, new_no + 1, old_left - 1, new_left - 1
            else:
                old_left = new_left = 0  # A short hunk: read the line as a header.
                row = None
            if row is not None:
                if hunk is not None and kept < file_lines and left > 0:
                    hunk["lines"].append(row)
                    kept, left = kept + 1, left - 1
                elif path is not None:
                    short.add(path)
                continue
        if line.startswith("diff --git "):
            path, hunk, kept = _header_path(line), None, 0
            if path is not None:
                files.setdefault(path, [])
            continue
        match = _HUNK.match(line) if path is not None else None
        if match is None:
            continue
        old_no, old_left = int(match.group(1)), int(match.group(2) or 1)
        new_no, new_left = int(match.group(3)), int(match.group(4) or 1)
        hunk = None
        if kept < file_lines and left > 0:
            hunk = {"old_start": old_no, "old_count": old_left, "new_start": new_no, "new_count": new_left,
                    "lines": []}
            files[path].append(hunk)
    return files, short, path


def _read_full_diff(text: str) -> list[dict]:
    """DiffEntry dicts from a ``_full_diff_command`` result; runs off the event loop."""
    changes, end = _read_changes(text)
    patch = text[end:]
    cut = patch.endswith(_CUT + "\n")
    hunks, short, last = _read_patch(patch[:-len(_CUT) - 1] if cut else patch, FILE_LINES, TOTAL_LINES)
    if cut and last is not None:
        short.add(last)
    return [{
        "path": change.path, "additions": change.additions, "deletions": change.deletions,
        "status": change.status, "hunks": hunks.get(change.path) or [],
        # A file the cut patch never reached lost all of its lines, if it had any.
        "truncated": change.path in short or (cut and change.path not in hunks
                                              and bool(change.additions or change.deletions)),
    } for change in changes]


async def diff(from_snapshot: str, to_snapshot: str, sandbox=None, session_id: str = "", user_id: str | None = None) -> list[FileDiff]:
    """The files changed between two snapshots, with line counts and status, in one request."""
    if not is_snapshot_id(from_snapshot) or not is_snapshot_id(to_snapshot) or from_snapshot == to_snapshot:
        return []

    if sandbox is None and (sandbox := await _open_space(session_id, user_id, "diff")) is None:
        return []

    store = await _store(session_id)
    try:
        result = await _run(sandbox, store, _changes_command(store, from_snapshot, to_snapshot))
        if result.exit_code != 0:
            log.warning(f"git diff-tree failed: {result.stderr}")
            return []
        changes, _ = await asyncio.to_thread(_read_changes, result.stdout)
        return changes

    except Exception as e:
        log.warning(f"Failed to compute diff: {e}")
        return []


async def diff_full(from_snapshot: str, to_snapshot: str, sandbox=None, session_id: str = "", user_id: str | None = None) -> list[dict]:
    """Every changed file between two snapshots with its hunks, bounded, in one request.

    Returns DiffEntry-compatible dicts. Hunk lines stop at FILE_LINES per file
    and TOTAL_LINES in all, and the patch read from the space at DIFF_BYTES; a
    file that lost lines has ``truncated`` set, its counts and status stay whole.
    """
    if not is_snapshot_id(from_snapshot) or not is_snapshot_id(to_snapshot) or from_snapshot == to_snapshot:
        return []

    if sandbox is None and (sandbox := await _open_space(session_id, user_id, "diff_full")) is None:
        return []

    store = await _store(session_id)
    try:
        result = await _run(sandbox, store, _full_diff_command(store, from_snapshot, to_snapshot))
        if result.exit_code != 0:
            log.warning(f"git diff failed: {result.stderr}")
            return []
        return await asyncio.to_thread(_read_full_diff, result.stdout)

    except Exception as e:
        log.warning(f"Failed to compute full diff: {e}")
        return []
