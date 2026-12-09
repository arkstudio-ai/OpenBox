"""Step and session diffs: only object ids reach a shell (review 7, E5)."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from snapshot import snapshot

TREE_A = "a" * 40
TREE_B = "b" * 40


async def _execute(command, *, workdir, **kwargs):
    process = await asyncio.create_subprocess_shell(
        command, cwd=workdir, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await process.communicate()
    return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode(errors="replace"),
                           stderr=stderr.decode(errors="replace"))


@pytest.mark.parametrize("bad", ["HEAD; touch /tmp/pwned #", "--output=/workspace/default/x", "abc123",
                                 "A" * 40, TREE_A + "\n", ""])
async def test_only_object_ids_reach_the_shell(bad):
    sandbox = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout="", stderr="")))
    assert await snapshot.diff(bad, TREE_B, sandbox, session_id="s") == []
    assert await snapshot.diff(TREE_A, bad, sandbox, session_id="s") == []
    assert await snapshot.diff_full(bad, TREE_B, sandbox, session_id="s") == []
    assert await snapshot.diff_full(TREE_A, bad, sandbox, session_id="s") == []
    sandbox.execute.assert_not_awaited()


async def test_the_step_diff_route_refuses_ids_that_are_not_object_names(monkeypatch):
    from api import sessions as routes
    monkeypatch.setattr(routes, "_require_session_owned", AsyncMock())
    diff_full = AsyncMock(return_value=[])
    monkeypatch.setattr(snapshot, "diff_full", diff_full)
    user = {"user_id": "u1"}

    for bad in ("HEAD; touch /tmp/pwned #", "--output=x"):
        with pytest.raises(HTTPException) as refused:
            await routes.get_step_diff("s1", bad, TREE_B, user)
        assert refused.value.status_code == 400
        with pytest.raises(HTTPException) as refused:
            await routes.get_step_diff("s1", TREE_A, bad, user)
        assert refused.value.status_code == 400
    diff_full.assert_not_awaited()

    assert await routes.get_step_diff("s1", TREE_A, TREE_B, user) == []
    diff_full.assert_awaited_once_with(TREE_A, TREE_B, session_id="s1", user_id="u1")


async def test_paths_with_shell_characters_are_quoted(tmp_path, monkeypatch):
    """The store and work tree paths reach the shell quoted, so a strange directory name stays a name."""
    workdir = tmp_path / "work dir"
    workdir.mkdir()
    store = snapshot.Store(str(tmp_path / "snap $(touch pwned) `touch pwned2`"), str(workdir))
    monkeypatch.setattr(snapshot, "_store", AsyncMock(return_value=store))
    sandbox = SimpleNamespace(execute=_execute)
    (workdir / "a.txt").write_text("one\n")
    first = await snapshot.track("s", sandbox)
    (workdir / "a.txt").write_text("two\n")
    second = await snapshot.track("s", sandbox)

    assert first and second and first != second
    assert [row.path for row in await snapshot.diff(first, second, sandbox, "s")] == ["a.txt"]
    assert await snapshot.restore(first, "s", sandbox, newer=second)
    assert (workdir / "a.txt").read_text() == "one\n"
    assert not any(path.name.startswith("pwned") for path in tmp_path.rglob("*"))
