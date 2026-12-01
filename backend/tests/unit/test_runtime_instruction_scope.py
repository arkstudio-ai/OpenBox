from types import SimpleNamespace

from session.instruction import instruction_system_with_config


async def test_remote_runtime_excludes_host_discovery_but_keeps_explicit_policy(tmp_path, monkeypatch):
    checkout = tmp_path / 'server'
    checkout.mkdir()
    (checkout / 'AGENTS.md').write_text('host repository maintenance only')
    global_dir = tmp_path / 'config' / 'openbox'
    global_dir.mkdir(parents=True)
    (global_dir / 'AGENTS.md').write_text('operator personal instructions')
    policy = tmp_path / 'policy.md'
    policy.write_text('explicit deployment authorization boundary')
    monkeypatch.chdir(checkout)
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'config'))
    config = SimpleNamespace(instructions=[str(policy)])
    remote = await instruction_system_with_config(config, discover_local=False)
    assert len(remote) == 1 and 'explicit deployment authorization boundary' in remote[0]
    local = '\n'.join(await instruction_system_with_config(config))
    assert 'host repository maintenance only' in local
    assert 'operator personal instructions' in local


async def test_read_collects_only_allowed_rules_from_this_workdir_and_message(tmp_path, monkeypatch):
    import asyncio
    from copy import copy
    from pathlib import PurePosixPath

    from agent.execution_space import BoundExecutionSpace, using_execution_space
    from tool.builtin.read import read_tool
    from tool.framework.tool import ToolContext, ToolResult

    monkeypatch.chdir(tmp_path)
    (tmp_path / "AGENTS.md").write_text("host rule")
    content = {
        "/workspace/project": "directory listing",
        "/workspace/project/src/a.txt": "document",
        "/workspace/project/src/AGENTS.md": "nested rule",
        "/workspace/project/src/CLAUDE.md": "denied rule",
        "/workspace/project/src/CONTEXT.md": "symlink rule",
        "/workspace/project/AGENTS.md": "root rule",
        "/workspace/AGENTS.md": "outer rule",
        "/workspace/project-other/a.txt": "other document",
    }

    listed = []

    class Files:
        async def resolve_paths(self, targets):
            return [SimpleNamespace(canonical_path="/workspace/private" if target.path.endswith("/CONTEXT.md")
                                    else target.path) for target in targets]

        async def read_file(self, path, **kwargs):
            return content[path]

        async def read_file_if_exists(self, path):
            await asyncio.sleep(0)
            assert content[path] not in {"symlink rule", "denied rule", "outer rule"}
            return content[path]

        async def list_files(self, path):
            listed.append(path)
            return [{"name": PurePosixPath(key).name, "is_dir": False}
                    for key in content if str(PurePosixPath(key).parent) == path]

    async def authorize(tool, args, *, check_only):
        assert check_only
        assert tool == "read"
        if args["file_path"].endswith("CLAUDE.md"):
            return ToolResult(metadata={"blocked": True})

    bound = BoundExecutionSpace(Files(), None)

    async def read(ctx, path):
        with using_execution_space(ctx, bound):
            return (await read_tool.execute({"file_path": path}, ctx)).output

    first = ToolContext(session_id="instruction-one", message_id="message", workdir="/workspace/project",
                        sandbox=object(), _authorize_tool=authorize)
    other = ToolContext(session_id="instruction-two", message_id="message", workdir=first.workdir,
                        sandbox=object(), _authorize_tool=authorize)
    reads = await asyncio.gather(read(copy(first), "src/a.txt"), read(copy(first), "src/a.txt"))
    assert all(value.startswith("document") for value in reads)
    together = "".join(reads)
    assert together.count("nested rule") == together.count("root rule") == 1
    assert all(excluded not in together for excluded in ("host rule", "denied rule", "outer rule", "symlink rule"))
    assert "root rule" in await read(other, "src/a.txt")
    assert await read(first, "src/a.txt") == "document"
    assert await read(first, first.workdir) == "directory listing"
    assert await read(other, "/workspace/project-other/a.txt") == "other document"
    assert set(listed) == {"/workspace/project/src", "/workspace/project"}

    class OtherRules(Files):
        async def read_file_if_exists(self, path):
            return "rules from second execution space"

    with using_execution_space(first, BoundExecutionSpace(OtherRules(), None)):
        second_space = await read_tool.execute({"file_path": "src/a.txt"}, first)
    assert "rules from second execution space" in second_space.output


async def test_action_server_path_probe_discovers_only_regular_ancestor_rules(tmp_path, monkeypatch):
    import asyncio
    import shlex
    from sandbox.client import PathResolveTarget, SandboxClient

    workspace = tmp_path / "workspace"
    project = workspace / "project"
    branch = project / "chapter"
    branch.mkdir(parents=True)
    document = branch / "brief.txt"
    document.write_text("the brief")
    (project / "AGENTS.md").write_text("the project rule")
    (workspace / "AGENTS.md").write_text("another scope")
    (branch / "CONTEXT.md").symlink_to(workspace / "AGENTS.md")
    (branch / "CLAUDE.md").symlink_to(branch / "missing")
    client = SandboxClient("fixture.invalid", 80, "fixture")
    commands = []

    async def local_probe(command, **kwargs):
        commands.append(command)
        process = await asyncio.create_subprocess_exec(*shlex.split(command), stdout=asyncio.subprocess.PIPE)
        stdout, _ = await process.communicate()
        return SimpleNamespace(exit_code=process.returncode, stdout=stdout.decode())

    monkeypatch.setattr(client, "execute", local_probe)
    result, = await client.resolve_paths([PathResolveTarget(str(document))], instruction_root=str(project))
    assert list(result.instruction_paths) == [str(project / "AGENTS.md")]
    assert result.canonical_path == str(document) and len(commands) == 1
