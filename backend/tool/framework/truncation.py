"""Output truncation for tool results.

Truncates tool output to MAX_LINES/MAX_BYTES, keeping the beginning and the
end, and saves the full output to a file on the backend host for operators.
The model is not told about that file: its file tools run in the sandbox and
cannot reach the backend host. ``bound_tool_output`` is the one entry point
the kernel uses; with ``agent_tuning.tool_output_overflow_in_sandbox`` it also
writes the full output into the session's sandbox and names that file.
Includes periodic cleanup of old files on the backend host and, with that
switch, of this feature's own expired files in a session's sandbox directory.
"""
import asyncio
import os
import re
import time
from dataclasses import dataclass

from core.log import create_logger

log = create_logger("truncation")

MAX_LINES = 2000
MAX_BYTES = 50 * 1024  # 50KB
RETENTION_MS = 7 * 24 * 3600 * 1000  # 7 days in ms
CLEANUP_INTERVAL_S = 3600  # 1 hour

# Storage directory for truncated output files
_data_dir: str | None = None
_cleanup_task: asyncio.Task | None = None


def _get_data_dir() -> str:
    """Get or create the data directory for truncated output."""
    global _data_dir
    if _data_dir is None:
        data_home = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
        _data_dir = os.path.join(data_home, "openbox", "tool-output")
        os.makedirs(_data_dir, exist_ok=True)
    return _data_dir


@dataclass
class TruncateResult:
    content: str
    truncated: bool = False
    #: The full output on the backend host, for operators; the model cannot read it.
    output_path: str | None = None
    #: The full output in the session's sandbox, named in ``content`` (overflow switch on).
    sandbox_path: str | None = None


# Share of the line and byte budget kept from the end of the output when both
# ends are kept. The end usually carries the result (errors, exit status,
# totals); the beginning carries the context that explains it.
TAIL_SHARE = 0.2

# The full output is stored on the backend host, which the model's file tools
# (they run in the sandbox) cannot reach, so a note never points there.
#: What a cut result says by default. It suggests nothing: calling the tool
#: again would repeat what it did (a second bash command, a new paid Task
#: child), and bash already says when not to rerun a command.
OMITTED_NOTE = (
    "[... {lines} lines ({bytes} bytes) omitted from the middle of this output. "
    "The omitted part is not available to you. ...]"
)
#: For a read-only tool that takes a range or filter (``define_tool``'s
#: ``narrowable_output``: read, grep, glob), calling it again narrower is safe.
NARROWING_NOTE = (
    "[... {lines} lines ({bytes} bytes) omitted from the middle of this output. "
    "The omitted part is not available to you; if you need it, call this tool "
    "again with a narrower range or filter (offset/limit, a more specific "
    "pattern or path). ...]"
)


def _char_end_within_bytes(text: str, max_bytes: int) -> int:
    """Largest character index whose UTF-8 prefix fits in ``max_bytes``."""
    if max_bytes <= 0:
        return 0
    prefix = text[:max_bytes].encode("utf-8")[:max_bytes]
    return len(prefix.decode("utf-8", errors="ignore"))


def _char_start_within_bytes(text: str, max_bytes: int) -> int:
    """Smallest character index whose UTF-8 suffix fits in ``max_bytes``."""
    if max_bytes <= 0:
        return len(text)
    suffix = text[-max_bytes:].encode("utf-8")
    if len(suffix) > max_bytes:
        suffix = suffix[-max_bytes:]
    return len(text) - len(suffix.decode("utf-8", errors="ignore"))


def _head_end(text: str, max_lines: int, max_bytes: int) -> int:
    """End (exclusive) of the head kept within the line and byte budgets."""
    if max_lines <= 0 or max_bytes <= 0:
        return 0
    line_end = -1
    for _ in range(max_lines):
        line_end = text.find("\n", line_end + 1)
        if line_end == -1:
            line_end = len(text)
            break
    end = min(line_end, _char_end_within_bytes(text, max_bytes))
    if end < line_end:
        # Cut by bytes: end on a line boundary unless no whole line fits.
        boundary = text.rfind("\n", 0, end)
        if boundary > 0:
            end = boundary
    return end


def _tail_start(text: str, max_lines: int, max_bytes: int, floor: int) -> int:
    """Start of the tail kept within the budgets, never before ``floor``."""
    if max_lines <= 0 or max_bytes <= 0:
        return len(text)
    line_start = len(text)
    newline = len(text)
    for _ in range(max_lines):
        newline = text.rfind("\n", floor, newline)
        if newline == -1:
            line_start = floor
            break
        line_start = newline + 1
    start = max(line_start, _char_start_within_bytes(text, max_bytes), floor)
    if start > line_start:
        # Cut by bytes: start on a line boundary unless no whole line fits.
        boundary = text.find("\n", start)
        if boundary != -1 and boundary + 1 < len(text):
            start = boundary + 1
    return start


def head_within(text: str, max_lines: int, max_bytes: int) -> str:
    """The longest beginning of ``text`` within ``max_lines`` and ``max_bytes`` (UTF-8).

    It ends on a line boundary unless not even the first line fits. A tool
    that bounds its own output to a head this way, within MAX_LINES and
    MAX_BYTES, is never cut again by ``bound_tool_output``.
    """
    return text[:_head_end(text, max_lines, max_bytes)]


def save_full_output(text: str) -> str | None:
    """Keep an operator-readable copy in the standard tool output archive."""
    try:
        from core.identifier import ascending
        filepath = os.path.join(_get_data_dir(), ascending("tool"))
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(text)
        return filepath
    except Exception as e:
        log.warning(f"Failed to save truncated output: {e}")
        return None


async def truncate_output(
    text: str,
    max_lines: int = MAX_LINES,
    max_bytes: int = MAX_BYTES,
    direction: str = "both",
    note: str = OMITTED_NOTE,
) -> TruncateResult:
    """Truncate tool output to stay within limits.

    ``direction`` is ``"both"`` (keep the beginning and the end, the default),
    ``"head"`` or ``"tail"``; ``note`` (``OMITTED_NOTE`` or ``NARROWING_NOTE``)
    goes where the omitted part was. The full output is still saved on the
    backend host, but the model is not pointed at it: none of its tools can
    read that location.
    """
    if not text:
        return TruncateResult(content="", truncated=False)
    cut = _cut(text, max_lines, max_bytes, direction, note)
    if cut is None:
        return TruncateResult(content=text, truncated=False)
    return TruncateResult(
        content=_join(cut, note),
        truncated=True,
        output_path=save_full_output(text),
    )


@dataclass(frozen=True)
class _Cut:
    head: str
    tail: str
    omitted_lines: int
    omitted_bytes: int


def _within(text: str, max_lines: int, max_bytes: int) -> bool:
    return text.count("\n") + 1 <= max_lines and len(text.encode("utf-8")) <= max_bytes


def _cut(text: str, max_lines: int, max_bytes: int, direction: str, note: str, **fields) -> _Cut | None:
    """The kept beginning and end of ``text``; None when it is within the limits.

    The kept text leaves room for ``note`` (formatted with ``fields``) and the
    blank lines around it, so the joined result is itself within the limits:
    a later pass over it (``define_tool`` bounds what a Task result already
    bounded) leaves it, and the count in its note, unchanged.
    """
    total_lines = text.count("\n") + 1
    total_bytes = len(text.encode("utf-8"))
    if total_lines <= max_lines and total_bytes <= max_bytes:
        return None

    # The note is one line, joined to each kept side by a blank line. Its
    # counts never exceed the totals, so this is the most it can take.
    sides = 2 if direction not in ("head", "tail") else 1
    note_lines = 1 + sides
    note_bytes = len(note.format(lines=total_lines, bytes=total_bytes, **fields).encode("utf-8")) + 2 * sides
    if direction == "head":
        tail_lines = tail_bytes = 0
    elif direction == "tail":
        tail_lines, tail_bytes = max_lines - note_lines, max_bytes - note_bytes
    else:
        tail_lines = int(max_lines * TAIL_SHARE)
        tail_bytes = int(max_bytes * TAIL_SHARE)
    head_end = _head_end(text, max_lines - note_lines - tail_lines, max_bytes - note_bytes - tail_bytes)
    tail_start = _tail_start(text, tail_lines, tail_bytes, head_end)
    head = text[:head_end]
    tail = text[tail_start:]
    if tail.startswith("\n"):
        tail = tail[1:]

    kept_lines = (head.count("\n") + 1 if head else 0) + (tail.count("\n") + 1 if tail else 0)
    return _Cut(
        head=head,
        tail=tail,
        omitted_lines=max(total_lines - kept_lines, 0),
        omitted_bytes=total_bytes - len(head.encode("utf-8")) - len(tail.encode("utf-8")),
    )


def _join(cut: _Cut, note_template: str, **fields) -> str:
    note = note_template.format(lines=cut.omitted_lines, bytes=cut.omitted_bytes, **fields)
    return "\n\n".join(part for part in (cut.head, note, cut.tail) if part)


#: Where the full output goes in the session's sandbox (agent_tuning
#: ``tool_output_overflow_in_sandbox``): one directory per session,
#: ``<this>/<session id>/tool_<ULID>.txt``, since a desktop can be shared by
#: the members of a workspace and the Action Server reads any absolute path.
#: ``/tmp`` keeps it out of the user's project; the read and grep tools accept
#: absolute paths there. The Action Server's write API takes no file mode, so
#: a file has the desktop's default permissions. A file older than
#: ``SANDBOX_OVERFLOW_RETENTION_S`` is deleted by ``_prune_overflow``, also
#: after its session has stopped writing.
SANDBOX_OVERFLOW_DIR = "/tmp/openbox-tool-output"
#: A session id that is one plain path component; any other gets no overflow file.
_SESSION_DIR = re.compile(r"[A-Za-z0-9_-]{1,128}")


def overflow_dir(session_id: str) -> str | None:
    """The session's own overflow directory in its sandbox, or None for an id unsafe as a path component."""
    return f"{SANDBOX_OVERFLOW_DIR}/{session_id}" if _SESSION_DIR.fullmatch(session_id or "") else None


#: A sandbox that does not take the file within this long gets today's note.
SANDBOX_WRITE_TIMEOUT_S = 15.0
SANDBOX_NOTE = (
    "[... {lines} lines ({bytes} bytes) omitted from the middle of this output. "
    "The full output is saved in the sandbox at {path}: read a range of it with "
    "the read tool (offset/limit), or search it with grep. ...]"
)


async def bound_tool_output(text: str, ctx=None, *, narrowable: bool = False,
                            runs_in_sandbox: bool = False) -> TruncateResult:
    """Bound a tool result to what the model is shown; the one entry point for it.

    The dispatcher (``ToolHooks``, or ``define_tool`` for a direct call)
    passes the call's ``ToolContext``, and ``runs_in_sandbox`` for a tool that
    runs in the sandbox (its ``sandbox_required``). The two
    outbox projections of a child's result (``agent.task_handoff``,
    ``agent.subagent_runtime``) pass no context: they run inside a database
    transaction and must not reach a sandbox.

    ``narrowable`` (a read-only tool that takes a range or filter) chooses
    ``NARROWING_NOTE``; every other result gets ``OMITTED_NOTE``, which
    suggests no second call.

    With ``agent_tuning.tool_output_overflow_in_sandbox`` on for the call's
    workspace, the result of a tool that runs in the sandbox, when over the
    limits, is also written to the call's file system (``ctx.files``, the
    sandbox unless an execution space chose another), in the session's own
    directory (``overflow_dir``), and the note names that path, so the model
    can read the omitted part. A tool that does not run there (web_fetch,
    memory and history reads) never writes to it. Without a context, a
    session id, a file system or a working sandbox the result is truncated
    exactly as before. The copy on the backend host is kept either way.
    """
    if ctx is not None and runs_in_sandbox and text and not _within(text, MAX_LINES, MAX_BYTES):
        directory = overflow_dir(str(getattr(ctx, "session_id", "") or ""))
        files = _overflow_files(ctx) if directory is not None else None
        if files is not None:
            path = await _write_overflow(files, text, directory)
            if path is not None:
                await _prune_overflow(ctx, files, directory)
                cut = _cut(text, MAX_LINES, MAX_BYTES, "both", SANDBOX_NOTE, path=path)
                return TruncateResult(
                    content=_join(cut, SANDBOX_NOTE, path=path),
                    truncated=True,
                    output_path=save_full_output(text),
                    sandbox_path=path,
                )
    return await (truncate_output(text, note=NARROWING_NOTE) if narrowable else truncate_output(text))


#: An overflow file older than this is deleted from its session's directory:
#: the retention of the backend host's copy (RETENTION_MS). Only names
#: ``_write_overflow`` creates, directly in a session's overflow directory,
#: are ever deleted (an authorization boundary, backend/AGENTS.md).
SANDBOX_OVERFLOW_RETENTION_S = RETENTION_MS / 1000
#: A session's directory is pruned at most this often per process, after a write there.
SANDBOX_PRUNE_INTERVAL_S = CLEANUP_INTERVAL_S
#: At most this many files go in one deletion; any others wait for the next prune.
SANDBOX_PRUNE_MAX_FILES = 100
#: A prune then visits at most this many other session directories in the
#: same sandbox: those unchanged for the retention, the oldest first. A session
#: that no longer runs writes nothing there, so only another one's prune
#: reaches its expired files.
SANDBOX_PRUNE_MAX_OTHER_DIRS = 10
#: A prune (list, delete, list again) that takes longer is abandoned as uncertain.
SANDBOX_PRUNE_TIMEOUT_S = 30.0
#: The only names a prune deletes: ``tool_<ULID>.txt``, as ``_write_overflow`` names a file.
_OVERFLOW_FILE = re.compile(r"tool_([0-9A-HJKMNP-TV-Z]{26})\.txt")
_overflow_pruned: dict[str, float] = {}
#: Directories whose last prune failed or left its result uncertain: this
#: process does not delete in them again.
_overflow_prune_stopped: set[str] = set()


async def _prune_overflow(ctx, files, directory: str) -> None:
    """Delete this feature's expired files from the session's overflow directory, then from finished sessions'.

    Runs after a write to ``directory`` (agent_tuning
    ``tool_output_overflow_in_sandbox`` on), at most once per
    ``SANDBOX_PRUNE_INTERVAL_S``, and only when the call's file system and
    process runner are the same sandbox. After its own directory it prunes
    up to ``SANDBOX_PRUNE_MAX_OTHER_DIRS`` other session directories of that
    sandbox that have not changed for the retention, each by the same rules.
    It never fails the tool call. An error, a timeout or a file left behind
    is logged and stops deletion in that directory for this process: nothing
    is retried.
    """
    if directory in _overflow_prune_stopped:
        return
    now = time.monotonic()
    if now - _overflow_pruned.get(directory, float("-inf")) < SANDBOX_PRUNE_INTERVAL_S:
        return
    if len(_overflow_pruned) > 10_000:
        _overflow_pruned.clear()
    _overflow_pruned[directory] = now
    try:
        processes = ctx.processes
    except Exception:
        return
    # The deletion runs as commands: only where the listing was made, the same
    # space behind both services (agent.execution_space.space_of).
    from agent.execution_space import space_of
    if space_of(processes) is not space_of(files) or getattr(processes, "execute", None) is None:
        return
    current = directory

    async def prune() -> bool:
        nonlocal current
        if not await _delete_expired_overflow(files, processes, directory):
            return False
        current = SANDBOX_OVERFLOW_DIR
        for other in await _finished_overflow_dirs(files, directory, now):
            current = other
            _overflow_pruned[other] = now
            if not await _delete_expired_overflow(files, processes, other):
                return False
        return True
    try:
        complete = await asyncio.wait_for(prune(), SANDBOX_PRUNE_TIMEOUT_S)
    except Exception as exc:
        from agent.run_fence import LeaseLostError
        from agent.extensions import stops_tool_call
        from agent.run_fence import RunRevoked
        if isinstance(exc, (RunRevoked, LeaseLostError)) or stops_tool_call(exc):
            raise
        log.warning(f"Tool output overflow cleanup in {current} stopped, result unknown: {type(exc).__name__}")
        complete = False
    if not complete:
        _overflow_prune_stopped.add(current)


async def _finished_overflow_dirs(files, directory: str, now: float) -> list[str]:
    """Other session directories under ``SANDBOX_OVERFLOW_DIR`` unchanged for the retention, oldest first.

    Not those this process pruned within the interval or stopped in. An
    unchanged directory had no file added or deleted since, so every file in
    it is at least that old.
    """
    if SANDBOX_OVERFLOW_DIR in _overflow_prune_stopped:
        return []
    from datetime import datetime
    cutoff = time.time() - SANDBOX_OVERFLOW_RETENTION_S
    found = []
    for entry in await files.list_files(SANDBOX_OVERFLOW_DIR):
        if not isinstance(entry, dict) or entry.get("is_dir") is not True:
            continue
        name = str(entry.get("name") or "")
        path = f"{SANDBOX_OVERFLOW_DIR}/{name}"
        if (not _SESSION_DIR.fullmatch(name) or path == directory or path in _overflow_prune_stopped
                or now - _overflow_pruned.get(path, float("-inf")) < SANDBOX_PRUNE_INTERVAL_S):
            continue
        try:
            modified = datetime.fromisoformat(str(entry.get("modified"))).timestamp()
        except (TypeError, ValueError):
            continue
        if modified < cutoff:
            found.append((modified, path))
    return [path for _, path in sorted(found)[:SANDBOX_PRUNE_MAX_OTHER_DIRS]]


def _expired_overflow(entry, cutoff: float) -> bool:
    """A regular file named as ``_write_overflow`` names one, created and last modified before ``cutoff``."""
    if not isinstance(entry, dict) or entry.get("is_dir") is not False:
        return False
    match = _OVERFLOW_FILE.fullmatch(str(entry.get("name") or ""))
    if match is None:
        return False
    from datetime import datetime
    from ulid import ULID
    try:
        created = ULID.from_str(match.group(1)).timestamp
        modified = datetime.fromisoformat(str(entry.get("modified"))).timestamp()
    except (TypeError, ValueError):
        return False
    return created < cutoff and modified < cutoff


async def _delete_expired_overflow(files, processes, directory: str) -> bool:
    """Freeze the exact expired paths, delete them in one command, then list again to check.

    The command deletes nothing unless ``directory`` resolves to itself, so a
    symlink cannot point the deletion at another directory; ``rm -f --``
    takes only the frozen full paths. True when every frozen path is gone
    (or there was none).
    """
    import shlex
    cutoff = time.time() - SANDBOX_OVERFLOW_RETENTION_S
    targets = sorted(f"{directory}/{entry['name']}" for entry in await files.list_files(directory)
                     if _expired_overflow(entry, cutoff))[:SANDBOX_PRUNE_MAX_FILES]
    if not targets:
        return True
    quoted = shlex.quote(directory)
    result = await processes.execute(
        f'[ "$(realpath -e -- {quoted})" = {quoted} ] && rm -f -- ' + " ".join(shlex.quote(p) for p in targets),
        timeout=15, workdir="/")
    present = {f"{directory}/{entry.get('name')}" for entry in await files.list_files(directory)
               if isinstance(entry, dict)}
    remaining = [path for path in targets if path in present]
    if result.exit_code != 0 or remaining:
        log.warning(f"Tool output overflow cleanup in {directory}: {len(remaining)} of {len(targets)} "
                    f"expired files remain (exit code {result.exit_code}); not retried")
        return False
    log.info(f"Deleted {len(targets)} expired tool output overflow files from {directory}")
    return True


def _overflow_files(ctx):
    """The call's file system when the switch is on and a sandbox is usable, else None."""
    from core.config import agent_tuning_enabled
    try:
        enabled = agent_tuning_enabled("tool_output_overflow_in_sandbox", getattr(ctx, "workspace_id", None) or None)
    except Exception:
        # A configuration that cannot be read must not fail the tool call.
        enabled = False
    if not enabled:
        return None
    try:
        files = ctx.files
    except Exception:
        return None
    from agent.execution_space import space_of
    if getattr(ctx, "sandbox_error", None) and space_of(files) is ctx.sandbox:
        return None
    return files if getattr(files, "write_file", None) is not None else None


async def _write_overflow(files, text: str, directory: str) -> str | None:
    """Write ``text`` to a new overflow file in ``directory``; its path, or None when the sandbox did not take it."""
    from core.identifier import ascending
    path = f"{directory}/{ascending('tool')}.txt"
    try:
        await asyncio.wait_for(files.write_file(path, text), SANDBOX_WRITE_TIMEOUT_S)
    except Exception as exc:
        from agent.run_fence import LeaseLostError
        from agent.extensions import stops_tool_call
        from agent.run_fence import RunRevoked
        if isinstance(exc, (RunRevoked, LeaseLostError)) or stops_tool_call(exc):
            raise
        log.warning(f"Could not write the tool output overflow to the sandbox: {type(exc).__name__}")
        return None
    return path


async def cleanup_old_outputs() -> int:
    """Delete truncated output files older than RETENTION_MS.

    Returns the number of files deleted.
    """
    data_dir = _get_data_dir()
    deleted = 0
    cutoff_ms = time.time() * 1000 - RETENTION_MS

    try:
        for filename in os.listdir(data_dir):
            filepath = os.path.join(data_dir, filename)
            if not os.path.isfile(filepath):
                continue
            try:
                mtime_ms = os.path.getmtime(filepath) * 1000
                if mtime_ms < cutoff_ms:
                    os.remove(filepath)
                    deleted += 1
            except OSError:
                continue
    except Exception as e:
        log.warning(f"Cleanup error: {e}")

    if deleted > 0:
        log.info(f"Cleaned up {deleted} old truncated output files")

    return deleted


async def _cleanup_loop():
    """Periodic cleanup loop, runs every CLEANUP_INTERVAL_S."""
    while True:
        await asyncio.sleep(CLEANUP_INTERVAL_S)
        try:
            await cleanup_old_outputs()
        except Exception as e:
            log.warning(f"Cleanup loop error: {e}")


def start_cleanup_task():
    """Start the periodic cleanup task."""
    global _cleanup_task
    if _cleanup_task is None or _cleanup_task.done():
        _cleanup_task = asyncio.create_task(_cleanup_loop())
        log.info("Started truncation cleanup task")
