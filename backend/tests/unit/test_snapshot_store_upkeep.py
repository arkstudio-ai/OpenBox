"""A snapshot store heals what a killed command or a cleanup left, and prunes itself (review 7, E2/E3).

These drive real git through a local stand-in for the desktop's shell, the way
the Action Server runs a snapshot command.
"""
import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from snapshot import snapshot

DAY = 86400


async def _execute(command, *, workdir, **kwargs):
    process = await asyncio.create_subprocess_shell(
        command, cwd=workdir, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await process.communicate()
    return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode(), stderr=stderr.decode())


@pytest.fixture
def project(tmp_path, monkeypatch):
    workdir = tmp_path / "workspace" / "proj"
    workdir.mkdir(parents=True)
    gitdir = tmp_path / "workspace" / ".openbox" / "snapshots" / "proj"
    store = snapshot.Store(str(gitdir), str(workdir))
    monkeypatch.setattr(snapshot, "_store", AsyncMock(return_value=store))
    sandbox = SimpleNamespace(execute=_execute, desktop_id="ecd-test")
    return SimpleNamespace(dir=workdir, gitdir=gitdir, store=store, sandbox=sandbox)


def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then))


def _has_object(gitdir: Path, oid: str) -> bool:
    return subprocess.run(["git", f"--git-dir={gitdir}", "cat-file", "-e", oid]).returncode == 0


def _blob(gitdir: Path, text: str) -> str:
    return subprocess.run(["git", f"--git-dir={gitdir}", "hash-object", "--stdin"], input=text.encode(),
                          capture_output=True, check=True).stdout.decode().strip()


async def test_a_lock_left_by_a_killed_command_is_removed_once_it_is_stale(project):
    """SIGKILL mid `git add` leaves index.lock; every later snapshot failed, across restarts."""
    (project.dir / "main.py").write_text("print(1)\n")
    first = await snapshot.track("s1", project.sandbox)
    lock = project.gitdir / "index.lock"
    lock.write_bytes(b"")
    (project.dir / "main.py").write_text("print(2)\n")

    # A fresh lock may belong to a command still running: it stays, the snapshot is skipped.
    assert await snapshot.track("s1", project.sandbox) is None
    assert lock.exists()

    # Older than any snapshot command may run, with no git process on the store: stale.
    _age(lock, 10 * 60)
    second = await snapshot.track("s1", project.sandbox)
    assert second and second != first and not lock.exists()
    assert await snapshot.restore(first, "s1", project.sandbox)
    assert (project.dir / "main.py").read_text() == "print(1)\n"


async def test_an_old_lock_stays_while_a_git_process_still_works_on_the_store(project):
    (project.dir / "main.py").write_text("print(1)\n")
    assert await snapshot.track("s1", project.sandbox)
    lock = project.gitdir / "index.lock"
    lock.write_bytes(b"")
    _age(lock, 10 * 60)
    # A command of this store that has not finished (it waits for its input).
    live = subprocess.Popen(["git", f"--git-dir={project.gitdir}", f"--work-tree={project.dir}",
                             "hash-object", "--stdin"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    try:
        assert await snapshot.track("s1", project.sandbox) is None
        assert lock.exists()
    finally:
        live.communicate(b"")
    assert await snapshot.track("s1", project.sandbox)
    assert not lock.exists()


async def test_a_removed_store_is_created_again_without_a_restart(project):
    """The process remembered a ready store; removing /workspace/.openbox broke snapshots until restart."""
    (project.dir / "main.py").write_text("print(1)\n")
    assert await snapshot.track("s1", project.sandbox)
    shutil.rmtree(project.gitdir.parent.parent)

    again = await snapshot.track("s1", project.sandbox)
    assert again and _has_object(project.gitdir, again)
    assert (project.gitdir / "info" / "exclude").read_text().splitlines() == snapshot.EXCLUDE


async def test_the_default_store_prunes_old_snapshots_nothing_keeps(project):
    """Without refs or gc the store kept every version of every file for good."""
    file = project.dir / "results.csv"
    trees = {}
    for version in ("v1", "v2", "v3", "v4"):
        file.write_text(f"{version}\n" * 100)
        trees[version] = await snapshot.track("s1", project.sandbox)
        if version == "v1":
            # A revert point keeps its tree for the undo, however old.
            assert await snapshot.save_revert_point("s1", trees["v1"], project.sandbox, last_message_id="m1")
    for path in (project.gitdir / "objects").rglob("*"):
        _age(path, 10 * DAY)
    marker = project.gitdir / "openbox-pruned"
    marker.touch()
    _age(marker, 2 * DAY)

    # The project as it stands (v4) is the index's: the next snapshot reuses its tree.
    assert await snapshot.track("s1", project.sandbox) == trees["v4"]

    assert _has_object(project.gitdir, trees["v1"]) and _has_object(project.gitdir, _blob(project.gitdir, "v1\n" * 100))
    assert _has_object(project.gitdir, trees["v4"]) and _has_object(project.gitdir, _blob(project.gitdir, "v4\n" * 100))
    for version in ("v2", "v3"):
        assert not _has_object(project.gitdir, trees[version])
        assert not _has_object(project.gitdir, _blob(project.gitdir, f"{version}\n" * 100))
    assert await snapshot.restore(trees["v1"], "s1", project.sandbox)
    assert file.read_text() == "v1\n" * 100


async def test_pruning_runs_at_most_once_a_day_and_spares_recent_snapshots(project):
    file = project.dir / "results.csv"
    file.write_text("old\n")
    old = await snapshot.track("s1", project.sandbox)
    file.write_text("recent\n")
    recent = await snapshot.track("s1", project.sandbox)
    file.write_text("current\n")
    for path in (project.gitdir / "objects").rglob("*"):
        _age(path, 10 * DAY)
    # Pruned within the day: the marker says so, nothing goes.
    (project.gitdir / "openbox-pruned").touch()
    assert await snapshot.track("s1", project.sandbox)
    assert _has_object(project.gitdir, old)

    # Due again: only what is older than the revert window goes.
    _age(project.gitdir / "openbox-pruned", 2 * DAY)
    for path in (project.gitdir / "objects").rglob("*"):
        _age(path, (snapshot.REVERT_WINDOW_DAYS - 1) * DAY if recent[2:] in str(path) else 10 * DAY)
    assert await snapshot.track("s1", project.sandbox)
    assert not _has_object(project.gitdir, old) and _has_object(project.gitdir, recent)


@pytest.mark.parametrize("packed", [False, True], ids=["loose", "packed"])
async def test_a_snapshot_of_an_idle_project_survives_the_next_days_prune(project, packed):
    """An unchanged project reuses its tree without rewriting the object file (review 8, E1).

    After an idle week the reused tree still carried its old time, so the prune
    the day after removed the snapshot taken when the user came back: its revert
    failed and its diff came back empty. A packed tree (a gc run in the store)
    has no loose file to refresh, and the prune leaves packs alone.
    """
    app = project.dir / "src" / "app.py"
    app.parent.mkdir()
    app.write_text("print('v1')\n")
    (project.dir / "README").write_text("hello\n")
    # Last edited eleven days ago, and snapshotted then: no file is newer than the index.
    for path in project.dir.rglob("*"):
        _age(path, 11 * DAY)
    first = await snapshot.track("s1", project.sandbox)
    if packed:
        subprocess.run(["git", f"--git-dir={project.gitdir}", "repack", "-a", "-d", "-q"], check=True)
        assert not (project.gitdir / "objects" / first[:2] / first[2:]).exists()
    # Idle for ten days: the store, its objects and its prune marker age with it.
    for path in project.gitdir.rglob("*"):
        _age(path, 10 * DAY)

    # Back again: the step starts with a snapshot (it prunes, then reuses the tree) and ends with one.
    before = await snapshot.track("s1", project.sandbox)
    assert before == first
    app.write_text("print('v2')\n")
    after = await snapshot.track("s1", project.sandbox)

    # The next day's first snapshot prunes again.
    marker = project.gitdir / "openbox-pruned"
    _age(marker, DAY + 3600)
    assert await snapshot.track("s1", project.sandbox) == after
    assert marker.stat().st_mtime > time.time() - 60

    assert _has_object(project.gitdir, before)
    assert [change.path for change in await snapshot.diff(before, after, project.sandbox)] == ["src/app.py"]
    assert await snapshot.restore(before, "s1", project.sandbox)
    assert app.read_text() == "print('v1')\n"
