"""FileTime tracking: detect stale edits by recording file modification times.

When the Read tool reads a file, it records the file's mtime.
When Edit/Write tools modify a file, they check whether the mtime has changed
since the last read — indicating the file was modified externally — and warn
after writing; they never refuse.

The record lives in this process only, so with several workers a warning
depends on where the earlier read ran. It is a bounded cache: the least
recently used sessions and paths are dropped, which only costs their warning.
"""
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional

from agent.execution_space import file_modification_time

#: Sessions with a tracker in this process.
MAX_SESSIONS = 512
#: Paths recorded per session.
MAX_PATHS = 1024


@dataclass
class FileTimeTracker:
    """Per-session tracker for file read timestamps."""
    _mtimes: OrderedDict[str, float] = field(default_factory=OrderedDict)

    def record(self, file_path: str, mtime: float) -> None:
        """Record the last-known mtime for a file."""
        self._mtimes[file_path] = mtime
        self._mtimes.move_to_end(file_path)
        while len(self._mtimes) > MAX_PATHS:
            self._mtimes.popitem(last=False)

    def get(self, file_path: str) -> Optional[float]:
        """Get the recorded mtime for a file, or None if not tracked."""
        return self._mtimes.get(file_path)


_trackers: OrderedDict[str, FileTimeTracker] = OrderedDict()


def get_tracker(session_id: str) -> FileTimeTracker:
    """Get or create a FileTimeTracker for a session."""
    tracker = _trackers.get(session_id)
    if tracker is None:
        tracker = _trackers[session_id] = FileTimeTracker()
        while len(_trackers) > MAX_SESSIONS:
            _trackers.popitem(last=False)
    else:
        _trackers.move_to_end(session_id)
    return tracker


def _stops_run(error: Exception) -> bool:
    """Whether ``error`` stops the run (a revoked run, a lost lease, a hold) rather than the inspection.

    The sandbox request's fence raises these; swallowed here, the tool would
    go on to its next request as if the run were still current.
    """
    from agent.run_fence import LeaseLostError
    from agent.extensions import stops_tool_call
    from question.question import QuestionSuspended
    from agent.run_fence import RunRevoked

    return isinstance(error, (LeaseLostError, QuestionSuspended, RunRevoked)) or stops_tool_call(error)


async def modified_since_read(ctx, files, path: str) -> bool:
    if ctx.session_id not in _trackers:
        return False
    previous = get_tracker(ctx.session_id).get(path)
    if previous is None:
        return False
    try:
        current = await file_modification_time(files, path, workdir=ctx.workdir)
        return current is not None and current != previous
    except Exception as exc:
        if _stops_run(exc):
            raise
        return False  # Modification tracking is best-effort.


async def record_modification_time(ctx, files, path: str) -> None:
    try:
        current = await file_modification_time(files, path, workdir=ctx.workdir)
        if current is not None:
            get_tracker(ctx.session_id).record(path, current)
    except Exception as exc:
        if _stops_run(exc):
            raise
