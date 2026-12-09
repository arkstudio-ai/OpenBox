"""The formatter and diagnostics commands quote the file path for the sandbox shell.

The path comes from the model. Joined unquoted, a space split it into two
arguments and a metacharacter ran a second command in the sandbox, outside
the bash tool's permission rules.
"""
import os
import shlex
import subprocess
from types import SimpleNamespace

import pytest

from agent.execution_space import BoundExecutionSpace, using_execution_space
from lsp.format import auto_format
from tool.builtin.edit import edit_tool
from tool.builtin.write import write_tool
from tool.framework.tool import ToolContext


class _Sandbox:
    def __init__(self):
        self.commands = []

    async def execute(self, command, timeout=None):
        self.commands.append(command)
        return SimpleNamespace(exit_code=0, stderr="")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [
    "/work/my file.py",
    "/work/a.py; rm -rf ~ #.py",
    "/work/$(touch pwned).py",
    "/work/it's.py",
])
async def test_file_path_is_one_quoted_argument(path):
    sandbox = _Sandbox()
    assert await auto_format(sandbox, path) == "black"
    run = sandbox.commands[-1]
    assert shlex.split(run) == ["black", "--quiet", path]


@pytest.mark.asyncio
async def test_plain_path_command_is_unchanged():
    sandbox = _Sandbox()
    await auto_format(sandbox, "/work/main.go")
    assert sandbox.commands == ["which gofmt 2>/dev/null", "gofmt -w /work/main.go"]


class _ShellSandbox:
    """/workspace is a local directory; commands run in /bin/sh there, as the Action Server's /execute does.

    ``python3`` is a stub that succeeds, so the diagnostics run without a real interpreter.
    """

    def __init__(self, root, stubs):
        self.root, self.stubs, self.commands = str(root), str(stubs), []

    def local(self, path):
        assert path.startswith("/workspace/")
        return os.path.join(self.root, path[len("/workspace/"):])

    async def write_file(self, path, content):
        with open(self.local(path), "w") as fh:
            fh.write(content)

    async def read_text(self, path):
        with open(self.local(path)) as fh:
            return fh.read()

    async def modification_time(self, path, *, workdir="/workspace"):
        return None

    async def execute(self, command, timeout=120, workdir="/workspace"):
        self.commands.append(command)
        proc = subprocess.run(["/bin/sh", "-c", command.replace("/workspace", self.root)], cwd=self.root,
                              capture_output=True, text=True, timeout=timeout,
                              env={"PATH": f"{self.stubs}:/usr/bin:/bin"})
        return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


@pytest.mark.parametrize("tool, args", [
    (write_tool, {"content": "print('hi')\n"}),
    (edit_tool, {"old_string": "hi", "new_string": "bye"}),
])
async def test_diagnostics_never_run_shell_syntax_from_the_path(tmp_path, tool, args):
    """T4 (review 6): write("/workspace/x$(cmd).py") ran cmd in the sandbox."""
    root, stubs = tmp_path / "workspace", tmp_path / "bin"
    root.mkdir()
    stubs.mkdir()
    (stubs / "python3").write_text("#!/bin/sh\nexit 1\n")  # Exit 1: the output is parsed as diagnostics.
    (stubs / "python3").chmod(0o755)
    name = "notes$(touch INJECTED).py"
    (root / name).write_text("print('hi')\n")
    sandbox = _ShellSandbox(root, stubs)
    ctx = ToolContext(session_id="diagnostics-quoting", workdir="/workspace")
    with using_execution_space(ctx, BoundExecutionSpace(sandbox, sandbox)):
        result = await tool.execute({"file_path": f"/workspace/{name}", **args}, ctx)
    assert not result.metadata.get("error"), result.output
    assert sorted(os.listdir(root)) == [name]  # No INJECTED beside it.
    compile_command = next(c for c in sandbox.commands if "py_compile" in c)
    assert shlex.split(compile_command)[:4] == ["python3", "-m", "py_compile", f"/workspace/{name}"]
