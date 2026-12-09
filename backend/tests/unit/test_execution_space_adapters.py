"""A check that must know where a call runs reads the space behind the call's narrow services.

A tool's file system and process runner are narrow adapters over the run's
sandbox (agent.execution_space.SpaceFiles and SpaceProcesses), never the
sandbox client itself. Each check below is given the run's own sandbox
wrapped in an adapter, which it must recognise, and another space wrapped the
same way, which it must not take for the sandbox. Compared by the wrapper's
identity, every one of them would treat the two the other way round.
"""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import core.config as config_mod
import tool.framework.truncation as truncation
from agent import execution_space as es
from core.config import AgentTuningConfig, OpenBoxConfig
from sandbox import resource_operation as rop
from sandbox.client import CommandExit, ResolvedPath, SandboxClient
from tests.unit.test_tool_output_overflow import LONG, OURS, SESSION, _desktop_with_history, _Files
from tool.framework.tool import ToolContext, ToolResult, define_tool


@contextmanager
def _bound(ctx, files=None, processes=None):
    with es.using_execution_space(ctx, es.BoundExecutionSpace(files, processes)):
        yield


def _wrapped(space):
    return es.SpaceFiles(space), es.SpaceProcesses(space)


def test_an_adapter_offers_its_protocol_and_names_its_space():
    client = SandboxClient("desktop.invalid", 80, "key")
    files, processes = _wrapped(client)
    for adapter, protocol in ((files, es.FileSystem), (processes, es.ProcessRunner)):
        offered = {name for name in dir(adapter) if not name.startswith("_")}
        assert offered == {name for name, member in vars(protocol).items()
                           if not name.startswith("_") and callable(member)}
        assert isinstance(adapter, protocol) and es.space_of(adapter) is client
    assert not hasattr(files, "upload_skill_archive") and not hasattr(processes, "desktop_lease")
    other = object()
    assert es.space_of(other) is other and es.space_of(None) is None


async def test_an_adapter_passes_each_call_through_and_keeps_the_shell_fallbacks():
    class Commands:
        def __init__(self):
            self.sent = []

        async def execute(self, command, timeout=120, workdir="/workspace"):
            self.sent.append((command, workdir))
            return SimpleNamespace(exit_code=0, stdout="12\n", stderr="")

    space = Commands()
    files, processes = _wrapped(space)
    assert await files.modification_time("/workspace/a", workdir="/workspace/p") == 12.0
    await files.remove_file("/workspace/a")
    assert (await processes.execute("true", workdir="/")).exit_code == 0
    assert [workdir for _, workdir in space.sent] == ["/workspace/p", "/workspace", "/"]


class _Args(BaseModel):
    pass


async def test_a_tool_never_runs_on_the_unavailable_sandbox_through_its_wrapper():
    """tool.framework.tool: the unavailable sandbox refuses; a space a plugin chose instead serves."""
    ran = []

    async def body(args, ctx):
        ran.append(es.space_of(ctx.files))
        return ToolResult(title="ok", output="ran")

    tool = define_tool("probe_files", description="d", parameters=_Args, execute=body,
                       execution_service="files")
    sandbox, other = object(), object()
    ctx = ToolContext(sandbox=sandbox, sandbox_error={"code": "DESKTOP_NOT_READY", "detail": "desktop unavailable"})
    with _bound(ctx, es.SpaceFiles(sandbox)):
        refused = await tool.execute({}, ctx)
    assert (refused.title, refused.output, ran) == ("Sandbox unavailable", "desktop unavailable", [])
    with _bound(ctx, es.SpaceFiles(other)):
        served = await tool.execute({}, ctx)
    assert served.output == "ran" and ran == [other]


@pytest.fixture
def overflow_on(monkeypatch, tmp_path):
    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))
    monkeypatch.setattr(config_mod, "_config",
                        OpenBoxConfig(agent_tuning=AgentTuningConfig(tool_output_overflow_in_sandbox=True)))

    def fresh_prune_state():
        monkeypatch.setattr(truncation, "_overflow_pruned", {})
        monkeypatch.setattr(truncation, "_overflow_prune_stopped", set())
    fresh_prune_state()
    return fresh_prune_state


def _overflow_ctx(sandbox, **fields):
    return ToolContext(sandbox=sandbox, workspace_id="ws_a", session_id=SESSION, **fields)


async def test_overflow_is_never_written_to_the_unavailable_sandbox_through_its_wrapper(overflow_on):
    """tool.framework.truncation._overflow_files."""
    sandbox, other = _Files(), _Files()
    ctx = _overflow_ctx(sandbox, sandbox_error={"code": "DESKTOP_NOT_READY", "detail": "x"})
    with _bound(ctx, es.SpaceFiles(sandbox)):
        refused = await truncation.bound_tool_output(LONG, ctx, runs_in_sandbox=True)
    assert refused.sandbox_path is None and sandbox.written == {}
    with _bound(ctx, es.SpaceFiles(other)):
        served = await truncation.bound_tool_output(LONG, ctx, runs_in_sandbox=True)
    assert list(other.written) == [served.sandbox_path] and sandbox.written == {}


async def test_overflow_cleanup_deletes_only_with_commands_on_the_listed_space(overflow_on):
    """tool.framework.truncation._prune_overflow: list in one namespace, delete in the same one."""
    desktop, paths = _desktop_with_history()
    ctx = _overflow_ctx(desktop)
    with _bound(ctx, *_wrapped(desktop)):
        await truncation.bound_tool_output(LONG, ctx, runs_in_sandbox=True)
    assert paths["expired"] not in desktop.files and len(desktop.commands) == 1

    overflow_on()
    desktop, paths = _desktop_with_history()
    other, _ = _desktop_with_history()
    ctx = _overflow_ctx(desktop)
    with _bound(ctx, es.SpaceFiles(desktop), es.SpaceProcesses(other)):
        await truncation.bound_tool_output(LONG, ctx, runs_in_sandbox=True)
    assert paths["expired"] in desktop.files and desktop.commands == other.commands == []
    assert desktop.listed == []


class _Shell:
    desktop_lease = AsyncMock()

    def __init__(self):
        self.commands = []

    async def execute_stream(self, **kwargs):
        self.commands.append(kwargs["command"])
        yield CommandExit(0, output_complete=True)


@pytest.mark.parametrize("runner", ["sandbox", "other"])
async def test_bash_prepares_the_browser_only_on_the_sandbox_its_runner_runs_on(runner, monkeypatch):
    """tool.builtin.bash: the browser of the desktop the command actually runs on."""
    from tool.builtin.bash import BashArgs, execute
    prepared = []

    async def prepare(client, session, mode):
        prepared.append(client)
        return {"mode": "extension"}

    monkeypatch.setattr("session.browser_pref.get_browser_mode", AsyncMock(return_value="remote"))
    monkeypatch.setattr("sandbox.browser.ensure_browser", prepare)
    sandbox, other = _Shell(), _Shell()
    target = sandbox if runner == "sandbox" else other
    ctx = ToolContext(sandbox=sandbox, session_id="session", user_id="owner")
    command = "cd /opt/openbox/skills/dev-browser && npx tsx tmp/work.ts"
    with _bound(ctx, None, es.SpaceProcesses(target)):
        result = await execute(BashArgs(command=command), ctx)
    assert not result.metadata.get("error"), result
    assert target.commands == [command]
    assert prepared == ([sandbox] if runner == "sandbox" else [])


def _desktop(desktop_id):
    client = SandboxClient("desktop.invalid", 80, "key", desktop_id=desktop_id, workspace_id="ws_a")
    client.probes = []

    async def resolve_paths(targets, **kwargs):
        client.probes.append(kwargs)
        return [ResolvedPath(canonical_path=target.path, instruction_paths=("/workspace/AGENTS.md",))
                for target in targets]

    client.resolve_paths = resolve_paths
    return client


@pytest.fixture
def scopes(monkeypatch):
    """The resource scopes a fenced call starts; each runs its body directly."""
    started = []

    async def run(scope, operation):
        started.append(scope.phase)
        return await operation()

    monkeypatch.setattr(rop, "_run_resource_scope", run)
    return started


@contextmanager
def _inside(phase, ctx, tool_id="read"):
    token = rop._current_tool_scope.set(SimpleNamespace(phase=phase, tool_id=tool_id, ctx=ctx, args={}))
    try:
        yield
    finally:
        rop._current_tool_scope.reset(token)


def _fenced_ctx(sandbox):
    return ToolContext(sandbox=sandbox, run_id="run", run_generation=1, session_id="session",
                       user_id="owner", part_id="part", message_id="message", workdir="/workspace")


async def test_the_permission_probe_runs_only_on_the_runs_own_desktop(scopes):
    """sandbox.resource_operation.resolve_permission_paths."""
    own = _desktop("d-own")
    ctx = _fenced_ctx(own)
    targets = [es.PathTarget("/workspace/a.txt")]
    with pytest.raises(ValueError, match="desktop bound to this run"):
        await rop.resolve_permission_paths(ctx, "read", {}, targets, files=es.SpaceFiles(_desktop("d-other")))
    assert scopes == []

    resolved = await rop.resolve_permission_paths(ctx, "read", {}, targets, files=es.SpaceFiles(own))
    # On the client itself: the read's probe also finds its directory's instructions.
    assert [item.canonical_path for item in resolved] == ["/workspace/a.txt"]
    assert own.probes == [{"instruction_root": "/workspace"}] and scopes == ["permission_paths"]


async def test_the_sandboxs_own_file_system_still_crosses_the_clients_fence(scopes):
    """The provider's SandboxFiles: the kernel's probe reaches the fence on the client behind it."""
    from sandbox.plugin import SandboxFiles
    own = _desktop("d-own")
    ctx = _fenced_ctx(own)
    targets = [es.PathTarget("/workspace/a.txt")]
    assert isinstance(ctx.files, SandboxFiles)
    await es.resolve_permission_paths(ctx, "read", {}, targets)
    assert own.probes == [{"instruction_root": "/workspace"}] and scopes == ["permission_paths"]
    with _bound(ctx, SandboxFiles(_desktop("d-other"))), pytest.raises(ValueError, match="desktop bound to this run"):
        await es.resolve_permission_paths(ctx, "read", {}, targets)
    assert scopes == ["permission_paths"]


async def test_an_instruction_candidate_is_probed_inside_the_reads_own_scope(scopes):
    """sandbox.resource_operation.resolve_permission_paths, inside the read's directory_instructions scope."""
    own, other = _desktop("d-own"), SimpleNamespace(resolve_paths=AsyncMock(return_value=[
        ResolvedPath(canonical_path="/workspace/AGENTS.md")]))
    ctx = _fenced_ctx(own)
    targets = [es.PathTarget("/workspace/AGENTS.md")]
    with _inside("directory_instructions", ctx):
        await rop.resolve_permission_paths(ctx, "read", {}, targets, files=es.SpaceFiles(own))
        assert scopes == [] and own.probes == [{}]
        await rop.resolve_permission_paths(ctx, "read", {}, targets, files=es.SpaceFiles(other))
    assert scopes == ["permission_paths"]


async def test_fenced_instructions_load_only_from_the_runs_own_desktop(scopes):
    """sandbox.resource_operation.load_read_instructions."""
    own = _desktop("d-own")
    ctx = _fenced_ctx(own)
    load = AsyncMock(return_value={"/workspace/AGENTS.md": "rule"})
    with _inside("tool_execute", ctx):
        assert await rop.load_read_instructions(ctx, es.SpaceFiles(_desktop("d-other")), ["/workspace/AGENTS.md"],
                                                load) == {}
        assert load.await_count == 0 and scopes == []
        loaded = await rop.load_read_instructions(ctx, es.SpaceFiles(own), ["/workspace/AGENTS.md"], load)
    assert loaded == {"/workspace/AGENTS.md": "rule"} and scopes == ["directory_instructions"]


def test_a_reads_instruction_candidates_belong_to_the_space_not_the_wrapper():
    """session.instruction._read_state: the probe remembers on the client, the read looks on ctx.files."""
    from session.instruction import _read_state, remember_instruction_paths
    own, other = object(), object()
    ctx = ToolContext(sandbox=own, part_id="part", message_id="message", workdir="/workspace")
    remember_instruction_paths(ctx, own, "/workspace/p/a.txt", "/workspace/p/a.txt", ["/workspace/AGENTS.md"])
    assert _read_state(ctx, es.SpaceFiles(own)).candidates == {
        ("part", "/workspace/p/a.txt"): ("/workspace/AGENTS.md",)}
    assert _read_state(ctx, es.SpaceFiles(other)).candidates == {}
