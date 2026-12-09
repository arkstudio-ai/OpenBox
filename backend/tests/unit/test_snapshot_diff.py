"""Session and step diffs: one bounded request, a linear parse off the event loop, and only object ids reach a shell (review 7, E1/E5)."""
import asyncio
import json
import threading
import time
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


@pytest.fixture
def project(tmp_path, monkeypatch):
    workdir = tmp_path / "project"
    workdir.mkdir()
    store = snapshot.Store(str(tmp_path / "snapshots"), str(workdir))
    monkeypatch.setattr(snapshot, "_store", AsyncMock(return_value=store))
    calls = []

    async def execute(command, *, workdir, **kwargs):
        calls.append(command)
        return await _execute(command, workdir=workdir)

    return SimpleNamespace(dir=workdir, store=store, sandbox=SimpleNamespace(execute=execute), calls=calls)


def _lines(count: int, tag: str = "row") -> str:
    return "".join(f"{tag} {index},value,{index * 7}\n" for index in range(count))


async def test_a_large_diff_is_read_in_time_and_capped_per_file_and_in_total(project):
    """32k changed lines took 10.7 s on the event loop; the parse is linear and the payload bounded."""
    (project.dir / "data.csv").write_text("")
    first = await snapshot.track("s", project.sandbox)
    (project.dir / "data.csv").write_text(_lines(40_000))
    second = await snapshot.track("s", project.sandbox)

    started = time.perf_counter()
    entries = await snapshot.diff_full(first, second, project.sandbox, "s")
    assert time.perf_counter() - started < 3

    [entry] = entries
    assert (entry["path"], entry["status"], entry["additions"], entry["deletions"]) == (
        "data.csv", "modified", 40_000, 0)
    lines = [line for hunk in entry["hunks"] for line in hunk["lines"]]
    assert len(lines) == snapshot.FILE_LINES and entry["truncated"] is True
    assert lines[0] == {"type": "add", "content": "row 0,value,0", "old_line": None, "new_line": 1}
    assert lines[-1]["new_line"] == snapshot.FILE_LINES
    assert len(json.dumps(entries)) < 300_000


async def test_the_total_budget_cuts_later_files_and_flags_each_one(project, monkeypatch):
    monkeypatch.setattr(snapshot, "FILE_LINES", 100)
    monkeypatch.setattr(snapshot, "TOTAL_LINES", 120)
    (project.dir / "kept.txt").write_text("one\ntwo\nthree\n")
    (project.dir / "gone.txt").write_text("bye\n")
    first = await snapshot.track("s", project.sandbox)
    (project.dir / "a.txt").write_text(_lines(30))
    (project.dir / "big.txt").write_text(_lines(200))
    (project.dir / "gone.txt").unlink()
    (project.dir / "kept.txt").write_text("one\n2\nthree\n")
    (project.dir / "z.bin").write_bytes(b"\0\1\2binary")
    second = await snapshot.track("s", project.sandbox)

    entries = await snapshot.diff_full(first, second, project.sandbox, "s")

    by_path = {entry["path"]: entry for entry in entries}
    assert [entry["path"] for entry in entries] == ["a.txt", "big.txt", "gone.txt", "kept.txt", "z.bin"]
    kept_lines = {path: sum(len(h["lines"]) for h in entry["hunks"]) for path, entry in by_path.items()}
    assert kept_lines == {"a.txt": 30, "big.txt": 90, "gone.txt": 0, "kept.txt": 0, "z.bin": 0}
    assert {path: entry["truncated"] for path, entry in by_path.items()} == {
        "a.txt": False, "big.txt": True, "gone.txt": True, "kept.txt": True, "z.bin": False}
    assert {path: (entry["status"], entry["additions"], entry["deletions"]) for path, entry in by_path.items()} == {
        "a.txt": ("added", 30, 0), "big.txt": ("added", 200, 0), "gone.txt": ("deleted", 0, 1),
        "kept.txt": ("modified", 1, 1), "z.bin": ("added", 0, 0)}


async def test_the_byte_cap_keeps_every_file_listed_and_flags_what_it_cut(project, monkeypatch):
    monkeypatch.setattr(snapshot, "DIFF_BYTES", 600)
    first = await snapshot.track("s", project.sandbox)
    for name in ("a.txt", "b.txt", "c.txt"):
        (project.dir / name).write_text(_lines(40, name))
    second = await snapshot.track("s", project.sandbox)

    entries = await snapshot.diff_full(first, second, project.sandbox, "s")

    assert [(entry["path"], entry["additions"]) for entry in entries] == [
        ("a.txt", 40), ("b.txt", 40), ("c.txt", 40)]
    assert all(entry["truncated"] for entry in entries)
    lines = [line["content"] for entry in entries for hunk in entry["hunks"] for line in hunk["lines"]]
    assert 0 < len(lines) < 40 and all(content.startswith("a.txt ") for content in lines)


async def test_hunk_line_numbers_follow_context_deletions_and_additions(project):
    (project.dir / "app.py").write_text("".join(f"line {n}\n" for n in range(1, 21)))
    first = await snapshot.track("s", project.sandbox)
    text = [f"line {n}\n" for n in range(1, 21)]
    text[4] = "changed 5\n"
    del text[14]
    text.insert(17, "inserted\n")
    (project.dir / "app.py").write_text("".join(text))
    second = await snapshot.track("s", project.sandbox)

    [entry] = await snapshot.diff_full(first, second, project.sandbox, "s")

    rows = [(line["type"], line["old_line"], line["new_line"], line["content"])
            for hunk in entry["hunks"] for line in hunk["lines"] if line["type"] != "context"]
    assert rows == [("del", 5, None, "line 5"), ("add", None, 5, "changed 5"),
                    ("del", 15, None, "line 15"), ("add", None, 18, "inserted")]
    assert (entry["additions"], entry["deletions"], entry["truncated"]) == (2, 2, False)
    first_hunk = entry["hunks"][0]
    assert (first_hunk["old_start"], first_hunk["new_start"]) == (2, 2)
    assert first_hunk["lines"][0] == {"type": "context", "content": "line 2", "old_line": 2, "new_line": 2}


async def test_the_full_diff_is_parsed_off_the_event_loop(project, monkeypatch):
    first = await snapshot.track("s", project.sandbox)
    (project.dir / "a.txt").write_text("a\n")
    second = await snapshot.track("s", project.sandbox)
    threads = []
    parse = snapshot._read_full_diff

    def spy(text):
        threads.append(threading.current_thread())
        return parse(text)

    monkeypatch.setattr(snapshot, "_read_full_diff", spy)
    assert [entry["path"] for entry in await snapshot.diff_full(first, second, project.sandbox, "s")] == ["a.txt"]
    assert threads and threads[0] is not threading.main_thread()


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


async def test_a_long_session_diffs_from_its_first_step_inside_the_revert_window(monkeypatch):
    """Older snapshots may be pruned; diffing from one would show nothing at all."""
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from api import sessions as routes
    from db.base import get_db_session
    from db.models.message import Message
    from db.models.part import Part
    from tests.unit.test_event_range_compaction_fork import _seed_session

    user_id, session_id = await _seed_session()
    monkeypatch.setattr(routes, "_require_session_owned", AsyncMock())
    diff_full = AsyncMock(return_value=[])
    monkeypatch.setattr(snapshot, "diff_full", diff_full)
    now = datetime.now(timezone.utc)
    window = timedelta(days=snapshot.REVERT_WINDOW_DAYS)
    steps = (("step-start", "1" * 40, now - window - timedelta(days=3)),
             ("step-finish", "2" * 40, now - window - timedelta(days=3)),
             ("step-start", "3" * 40, now - timedelta(days=2)),
             ("step-finish", "4" * 40, now - timedelta(days=2)),
             ("step-start", "5" * 40, now - timedelta(minutes=1)),
             ("step-finish", "6" * 40, now))
    async with get_db_session() as db:
        message_id = "diff-message-" + uuid4().hex
        db.add(Message(id=message_id, session_id=session_id, user_id=user_id, role="assistant",
                       created_at=now - window - timedelta(days=3)))
        await db.flush()
        for kind, tree, created_at in steps:
            db.add(Part(id="diff-part-" + uuid4().hex, message_id=message_id, session_id=session_id,
                        user_id=user_id, type=kind, data={"snapshot": tree}, created_at=created_at))

    await routes.get_diff(session_id, True, {"user_id": user_id})
    diff_full.assert_awaited_once_with("3" * 40, "6" * 40, session_id=session_id, user_id=user_id)
