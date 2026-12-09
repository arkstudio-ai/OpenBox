"""A snapshot store heals what a killed command or a cleanup left (review 7, E2).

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
