"""File read times are a bounded, best-effort cache of this process, and the tools say so."""
import asyncio
from types import SimpleNamespace

import pytest

from agent.run_fence import LeaseLostError
from agent.execution_space import BoundExecutionSpace, using_execution_space
from agent.run_fence import RunRevoked
from tool.framework import filetime
from tool.framework.tool import ToolContext


class Clock:
    def __init__(self):
        self.now = 1.0

    async def modification_time(self, path, *, workdir="/workspace"):
        return self.now


@pytest.fixture(autouse=True)
def empty_trackers(monkeypatch):
    monkeypatch.setattr(filetime, "_trackers", type(filetime._trackers)())


async def test_trackers_keep_only_recent_sessions_and_paths(monkeypatch):
    monkeypatch.setattr(filetime, "MAX_SESSIONS", 3)
    monkeypatch.setattr(filetime, "MAX_PATHS", 2)
    files = Clock()
    for session in ("a", "b", "c"):
        await filetime.record_modification_time(SimpleNamespace(session_id=session, workdir="/w"), files, "/w/x")
    a = SimpleNamespace(session_id="a", workdir="/w")
    files.now = 2.0
    assert await filetime.modified_since_read(a, files, "/w/x")  # "a" is now the most recent session.
    await filetime.record_modification_time(SimpleNamespace(session_id="d", workdir="/w"), files, "/w/x")
    assert list(filetime._trackers) == ["c", "a", "d"]
    for path in ("/w/1", "/w/2", "/w/x"):
        await filetime.record_modification_time(a, files, path)
    assert list(filetime._trackers["a"]._mtimes) == ["/w/2", "/w/x"]


async def test_a_session_that_never_read_creates_no_tracker():
    files = Clock()
    assert not await filetime.modified_since_read(SimpleNamespace(session_id="new", workdir="/w"), files, "/w/x")
    assert not filetime._trackers


async def test_edit_and_write_warn_after_writing_as_their_descriptions_say():
    from tool.builtin.edit import EDIT_DESCRIPTION, edit_tool
    from tool.builtin.multiedit import MULTIEDIT_DESCRIPTION
    from tool.builtin.write import WRITE_DESCRIPTION, write_tool
    from tests.unit.test_apply_patch import Files

    files = Files({"/workspace/a.txt": "one"})
    files.modification_time = Clock().modification_time
    ctx = ToolContext(session_id="unread", workdir="/workspace")
    with using_execution_space(ctx, BoundExecutionSpace(files, None)):
        # Never read in this session: neither tool refuses.
        assert not (await edit_tool.execute({"file_path": "a.txt", "old_string": "one", "new_string": "two"},
                                            ctx)).metadata.get("error")
        filetime._trackers["unread"].record("/workspace/a.txt", 0.5)  # An older read.
        result = await write_tool.execute({"file_path": "a.txt", "content": "three"}, ctx)
    assert "modified since last read" in result.output and files.contents["/workspace/a.txt"] == "three"
    for description in (EDIT_DESCRIPTION, WRITE_DESCRIPTION, MULTIEDIT_DESCRIPTION):
        assert "will error" not in description and "will fail if you did not read" not in description
        assert "warn" in description


def failing_files(error):
    from tests.unit.test_apply_patch import Files

    class Failing(Files):
        async def modification_time(self, path, *, workdir="/workspace"):
            raise error

    return Failing({"/workspace/a.txt": "one"})


@pytest.mark.parametrize("error", [
    RunRevoked(SimpleNamespace(run_id="run-1"), "superseded", "sandbox request"),
    LeaseLostError("lease lost"),
    asyncio.CancelledError(),
], ids=["run_revoked", "lease_lost", "cancelled"])
async def test_a_stop_signal_while_inspecting_a_file_reaches_the_caller(error):
    """T13 (review 6): the best-effort catch swallowed the fence's stop signals."""
    from tool.builtin.edit import edit_tool

    files = failing_files(error)
    ctx = ToolContext(session_id="stopped", workdir="/workspace")
    with pytest.raises(type(error)):
        await filetime.record_modification_time(ctx, files, "/workspace/a.txt")
    filetime.get_tracker("stopped").record("/workspace/a.txt", 0.5)
    with pytest.raises(type(error)):
        await filetime.modified_since_read(ctx, files, "/workspace/a.txt")
    with using_execution_space(ctx, BoundExecutionSpace(files, None)), pytest.raises(type(error)):
        await edit_tool.execute({"file_path": "a.txt", "old_string": "one", "new_string": "two"}, ctx)


async def test_a_failed_inspection_is_still_only_a_missing_warning():
    from tool.builtin.edit import edit_tool

    files = failing_files(OSError("stat failed"))
    ctx = ToolContext(session_id="flaky", workdir="/workspace")
    filetime.get_tracker("flaky").record("/workspace/a.txt", 0.5)
    assert not await filetime.modified_since_read(ctx, files, "/workspace/a.txt")
    with using_execution_space(ctx, BoundExecutionSpace(files, None)):
        result = await edit_tool.execute({"file_path": "a.txt", "old_string": "one", "new_string": "two"}, ctx)
    assert not result.metadata.get("error") and files.contents["/workspace/a.txt"] == "two"
