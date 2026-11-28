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
def test_the_sandbox_client_has_every_operation_with_the_same_arguments(protocol):
    for name, member in vars(protocol).items():
        if name.startswith("_") or not callable(member):
            continue
        implementation = getattr(sandbox_client.SandboxClient, name)
        assert _parameters(implementation) == _parameters(member), name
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
