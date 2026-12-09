"""An edit asks the execution space which formatters it has once, not on every edit (review 6, T9).

Every sandbox request is a round trip with its own ledger writes, and a .py
edit used to send ``which black`` and ``which autopep8`` each time.
"""
import shlex
from types import SimpleNamespace

import pytest

from agent.execution_space import BoundExecutionSpace, SpaceFiles, SpaceProcesses, using_execution_space
from lsp import format as lsp_format
from tool.builtin.edit import edit_tool
from tool.framework.tool import ToolContext


class Space:
    """One execution space: its files, the programs installed in it and every command it ran."""

    def __init__(self, contents, installed):
        self.contents = dict(contents)
        self.installed = set(installed)
        self.commands = []

    async def read_text(self, path):
        return self.contents[path]

    async def write_file(self, path, content):
        self.contents[path] = content

    async def modification_time(self, path, *, workdir="/workspace"):
        return 1.0

    async def execute(self, command, timeout=120, workdir="/workspace"):
        self.commands.append(command)
        words = shlex.split(command)
        if words[0] == "which":
            return SimpleNamespace(exit_code=0 if words[1] in self.installed else 1, stdout="", stderr="")
        if words[0] in self.installed:
            return SimpleNamespace(exit_code=0, stdout="", stderr="")
        return SimpleNamespace(exit_code=127, stdout="", stderr=f"sh: 1: {words[0]}: not found")


async def edit(space, path, old, new):
    """One edit call, with the narrow adapters production hands each call."""
    before = len(space.commands)
    ctx = ToolContext(session_id="round-trips", workdir="/workspace")
    with using_execution_space(ctx, BoundExecutionSpace(SpaceFiles(space), SpaceProcesses(space))):
        result = await edit_tool.execute({"file_path": path, "old_string": old, "new_string": new}, ctx)
    assert not result.metadata.get("error"), result.output
    return space.commands[before:]


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(lsp_format.PROGRAMS, "clock", lambda: now[0])
    return now


async def test_a_space_without_formatters_is_asked_once(clock):
    space = Space({"/workspace/a.py": "x = 1\n"}, installed={"python3"})
    assert await edit(space, "a.py", "x = 1", "x = 2") == [
        "which black 2>/dev/null", "which autopep8 2>/dev/null", "python3 -m py_compile /workspace/a.py 2>&1"]
    assert await edit(space, "a.py", "x = 2", "x = 3") == ["python3 -m py_compile /workspace/a.py 2>&1"]

    other = Space({"/workspace/a.py": "x = 1\n"}, installed={"python3", "autopep8"})
    assert await edit(other, "a.py", "x = 1", "x = 2") == [
        "which black 2>/dev/null", "which autopep8 2>/dev/null", "autopep8 --in-place /workspace/a.py",
        "python3 -m py_compile /workspace/a.py 2>&1"]


async def test_an_installed_formatter_runs_without_asking_again(clock):
    space = Space({"/workspace/a.py": "x = 1\n"}, installed={"python3", "black"})
    assert (await edit(space, "a.py", "x = 1", "x = 2"))[:2] == ["which black 2>/dev/null", "black --quiet /workspace/a.py"]
    assert (await edit(space, "a.py", "x = 2", "x = 3"))[:1] == ["black --quiet /workspace/a.py"]

    space.installed.discard("black")  # Removed: its run says so, and the next formatter is tried.
    assert (await edit(space, "a.py", "x = 3", "x = 4"))[:2] == [
        "black --quiet /workspace/a.py", "which autopep8 2>/dev/null"]
    assert await edit(space, "a.py", "x = 4", "x = 5") == ["python3 -m py_compile /workspace/a.py 2>&1"]


async def test_a_formatter_installed_later_is_used_once_the_answer_expires(clock):
    space = Space({"/workspace/a.py": "x = 1\n"}, installed={"python3"})
    await edit(space, "a.py", "x = 1", "x = 2")
    space.installed.add("black")
    assert "black --quiet /workspace/a.py" not in await edit(space, "a.py", "x = 2", "x = 3")
    clock[0] += lsp_format.PROGRAMS.ttl + 1
    assert (await edit(space, "a.py", "x = 3", "x = 4"))[:2] == ["which black 2>/dev/null", "black --quiet /workspace/a.py"]


async def test_a_missing_linter_is_not_run_on_every_edit(clock):
    space = Space({"/workspace/main.go": "package main\n"}, installed=set())
    assert await edit(space, "main.go", "main", "app") == ["which gofmt 2>/dev/null", "go vet /workspace/main.go 2>&1"]
    assert await edit(space, "main.go", "app", "main") == []
