"""The file and process interfaces (agent/execution_space.py) describe the sandbox client as it is."""
import base64
import dataclasses
import inspect
import json
import shlex
from types import SimpleNamespace

import pytest

from agent import extensions as ext
from agent import execution_space as es
from sandbox import client as sandbox_client
from tool.tool import ToolContext


def _parameters(function):
    return [(item.name, item.kind, item.default) for item in inspect.signature(function).parameters.values()]


@pytest.mark.parametrize("protocol", [es.FileSystem, es.ProcessRunner])
def test_the_sandbox_client_accepts_every_protocol_operation_and_argument(protocol):
    for name, member in vars(protocol).items():
        if name.startswith("_") or not callable(member):
            continue
        implementation = getattr(sandbox_client.SandboxClient, name)
        # Sandbox-only features may add optional keyword arguments, e.g. the
        # instruction_root probe on resolve_paths. Portable callers omit them.
        expected = _parameters(member)
        expected_names = {key for key, _, _ in expected}
        actual = _parameters(implementation)
        assert [parameter for parameter in actual if parameter[0] in expected_names] == expected, name
        assert all(kind == inspect.Parameter.KEYWORD_ONLY and default is not inspect.Parameter.empty
                   for key, kind, default in actual if key not in expected_names), name
        assert inspect.iscoroutinefunction(implementation) == inspect.iscoroutinefunction(member), name
        assert inspect.isasyncgenfunction(implementation) or not name.endswith("_stream"), name
    client = sandbox_client.SandboxClient("desktop.invalid", 80, "test")
    assert isinstance(client, protocol)


def test_the_result_types_conform():
    assert isinstance(sandbox_client.ExecuteResult(exit_code=0, stdout="", stderr=""), es.CommandResult)
    assert isinstance(sandbox_client.OutputChunk(type="stdout", content="x"), es.OutputChunk)
    assert isinstance(sandbox_client.IdleNotification(idle_seconds=1, total_seconds=2, pid=3), es.IdleNotification)
    assert isinstance(sandbox_client.ResolvedPath(canonical_path="/workspace/a"), es.ResolvedPath)


def test_a_path_target_carries_the_fields_of_the_clients_own_target():
    def shape(cls):
        return [(item.name, item.default) for item in dataclasses.fields(cls)]
    assert shape(es.PathTarget) == shape(sandbox_client.PathResolveTarget)


async def test_the_client_resolves_a_kernel_path_target_like_its_own(monkeypatch):
    sent = []

    async def execute(command, timeout=120, workdir="/workspace"):
        sent.append(command)
        return SimpleNamespace(exit_code=0, stderr="",
                               stdout=json.dumps([{"canonical_path": "/workspace/a", "workspace_relative": "a"}]))

    client = sandbox_client.SandboxClient("desktop.invalid", 80, "test")
    monkeypatch.setattr(client, "execute", execute)
    for target in (es.PathTarget("/workspace/a", allow_missing=True),
                   sandbox_client.PathResolveTarget("/workspace/a", allow_missing=True)):
        resolved = await client.resolve_paths([target])
        assert resolved == [sandbox_client.ResolvedPath("/workspace/a", "a")]
    assert len(sent) == 2 and sent[0] == sent[1]
    payload = json.loads(base64.b64decode(shlex.split(sent[0])[-1]))
    assert payload == [{"path": "/workspace/a", "allow_missing": True, "allow_scoped_skills": False}]


def test_a_tool_reaches_the_sandbox_through_files_and_processes():
    sandbox = object()
    ctx = ToolContext(sandbox=sandbox)
    assert ctx.files is sandbox and ctx.processes is sandbox
    assert ToolContext().files is None


async def test_only_a_physical_desktop_binds_the_model_request_and_it_cannot_skip_it():
    assert es.request_context_capture(ToolContext(sandbox=object()), images=[], run_fence=None) is None
    with pytest.raises(RuntimeError, match="request context"):
        es.request_context_capture(ToolContext(sandbox=SimpleNamespace(desktop_id="d1")), images=[], run_fence=None)
    client = sandbox_client.SandboxClient("localhost", 1, "key")
    assert isinstance(client, es.DesktopRequestContext)
    capture = es.request_context_capture(ToolContext(sandbox=client), images=None, run_fence=None)
    assert await capture(None, None) is None  # a client with no desktop binds nothing


def test_a_registered_execution_space_chooses_both_services():
    files, processes = object(), object()

    class Space:
        name = "probe"

        def files(self, ctx):
            return files

        def processes(self, ctx):
            return processes

    registry = ext.KernelExtensions()
    registry.set_execution_space(Space())
    with pytest.raises(ValueError):
        registry.set_execution_space(Space())
    with ext.use(registry):
        ctx = ToolContext(sandbox=object())
        assert ctx.files is files and ctx.processes is processes


class MemoryFiles:
    def __init__(self):
        self.contents = {"/workspace/project/a.txt": "old"}
        self.clock = 1
        self.probes = []
        self.aliases = {}

    async def resolve_paths(self, targets):
        self.probes.extend(t.path for t in targets)
        return [SimpleNamespace(canonical_path=self.aliases.get(t.path, t.path), workspace_relative=None)
                for t in targets]

    async def read_file(self, path, offset=0, limit=2000):
        return "1\t" + self.contents[path]

    async def read_text(self, path):
        if path not in self.contents:
            raise FileNotFoundError(path)
        return self.contents[path]

    async def write_file(self, path, content):
        self.contents[path] = content
        self.clock += 1

    async def remove_file(self, path):
        self.contents.pop(path, None)
        self.clock += 1

    async def modification_time(self, path, *, workdir):
        assert workdir == "/workspace/project"
        return self.clock

    async def grep(self, pattern, path, file_type=None, **kwargs):
        return "\n".join(k for k, v in self.contents.items() if k.startswith(path) and pattern in v)

    async def glob(self, pattern, path, **kwargs):
        return sorted(k for k in self.contents if k.startswith(path) and k.endswith(pattern[1:]))


class TestSpace:
    __test__ = False
    name = "alternate"

    def __init__(self, files=None, runner=None):
        self.fs, self.runner = files, runner

    def files(self, ctx):
        return self.fs

    def processes(self, ctx):
        return self.runner


async def test_real_tools_read_check_mtime_and_modify_the_selected_fs(monkeypatch):
    from collections import OrderedDict
    from tool.apply_patch import apply_patch_tool
    from tool.edit import edit_tool
    from tool.framework import filetime
    from tool.glob_tool import glob_tool
    from tool.grep import grep_tool
    from tool.multiedit import multiedit_tool
    from tool.read import read_tool
    from tool.write import write_tool

    fs = MemoryFiles()
    registry = ext.KernelExtensions()
    registry.set_execution_space(TestSpace(fs))
    ctx = ToolContext(session_id="file-space", workdir="/workspace/project",
                      sandbox=object(), sandbox_error={"detail": "desktop unavailable"})
    args = {"file_path": "a.txt"}
    monkeypatch.setattr(filetime, "_trackers", OrderedDict())
    with ext.use(registry):
        assert (await read_tool.execute(args, ctx)).output == "1\told"
        fs.clock += 1  # A change in this file system, independent of the desktop.
        result = await write_tool.execute({**args, "content": "one"}, ctx)
        assert "modified since last read" in result.output
        assert "Replaced 1" in (await edit_tool.execute({**args, "old_string": "one", "new_string": "two"}, ctx)).output
        assert "Edit 1: OK" in (await multiedit_tool.execute(
            {**args, "edits": [{"old_string": "two", "new_string": "three"}]}, ctx)).output
        assert (await glob_tool.execute({"pattern": "*.txt", "path": "."}, ctx)).output == "/workspace/project/a.txt"
        assert (await grep_tool.execute({"pattern": "three", "path": "."}, ctx)).output == "/workspace/project/a.txt"
        patch = ("*** Begin Patch\n*** Update File: a.txt\n-three\n+four\n"
                 "*** Add File: other.txt\n+new\n*** Delete File: a.txt\n*** End Patch")
        result = await apply_patch_tool.execute({"patch": patch}, ctx)
        assert result.metadata["failed_files"] == 0 and fs.contents == {"/workspace/project/other.txt": "new"}


async def test_path_approval_and_queued_body_use_the_same_selected_files(monkeypatch):
    from agent.hooks import ToolHooks
    from permission.permission import Rule
    from tool.glob_tool import glob_tool
    from unittest.mock import AsyncMock

    first, replacement = MemoryFiles(), MemoryFiles()
    space = TestSpace(first)
    registry = ext.KernelExtensions()
    registry.set_execution_space(space)
    hooks = ToolHooks("file-space", config_rules=[Rule(permission="*", pattern="*", action="allow")],
                      guard_rules=[Rule(permission="read", pattern="/restricted/*", action="deny")])
    ctx = ToolContext(workdir="/workspace/project")  # No sandbox: canonical rules still apply.
    monkeypatch.setattr("agent.tools.permission.perm_mod.ask", AsyncMock())
    args = {"path": ".", "pattern": "*.txt"}
    with ext.use(registry):
        first.aliases["/workspace/project"] = "/restricted"
        denied = await hooks.wrap_execute("glob", glob_tool.execute, args, ctx, part_id="deny")
        assert denied.metadata["blocked"] and first.probes == ["/workspace/project"]

        first.aliases.clear()
        prepared = await hooks.prepare_execute("glob", glob_tool.execute, args, ctx, part_id="allow")
        assert prepared.blocked_result is None
        space.fs = replacement
        replacement.contents = {"/workspace/project/unapproved.txt": "wrong backend"}
        result = await hooks.finalize_execute(prepared, await hooks.dispatch_execute(prepared))
        assert result.output == "/workspace/project/a.txt"
        assert first.probes == ["/workspace/project", "/workspace/project"] and not replacement.probes


@pytest.mark.parametrize("stop", ["kill", "abort"])
async def test_bash_owns_stream_idle_judgment_and_cancellation_on_the_selected_runner(monkeypatch, stop):
    import asyncio
    from tool import bash
    from tests.unit.test_bash_idle_judgment import CommandStream, until

    runner = CommandStream()
    registry = ext.KernelExtensions()
    registry.set_execution_space(TestSpace(runner=runner))
    ctx = ToolContext(sandbox=object(), sandbox_error={"detail": "desktop unavailable"})
    judging = asyncio.Event()
    killed = asyncio.Event()
    runner.kill_command.side_effect = lambda pid: killed.set()

    async def judge(**kwargs):
        judging.set()
        if stop == "abort":
            await asyncio.Event().wait()
        return "kill"

    monkeypatch.setattr(bash, "_judge_idle_command", judge)
    with ext.use(registry):
        task = asyncio.create_task(bash.bash_tool.execute({"command": "working"}, ctx))
        # A structural notification, independent of the sandbox client's concrete class.
        runner.send(SimpleNamespace(idle_seconds=61, total_seconds=61, pid=567))
        await until(judging.wait())
        if stop == "abort":
            ctx.abort.set()
        else:
            await until(killed.wait())
            runner.send(0)
        result = await until(task)
    assert runner.closed.is_set()
    if stop == "abort":
        assert result.metadata["failure_code"] == "tool_aborted"
        runner.kill_command.assert_not_awaited()
    else:
        runner.kill_command.assert_awaited_once_with(567)
        assert result.metadata["exit_code"] == 0
