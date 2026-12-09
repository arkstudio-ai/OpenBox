"""The one truncation entry point and agent_tuning.tool_output_overflow_in_sandbox.

Off (the default), ``bound_tool_output`` is ``truncate_output``: the model gets
the head, a note that the middle is not available, and the tail. On, the
result of a tool that runs in the sandbox, when over the limits, is also
written into the session's own directory in the call's sandbox and the note
names that file, so the read tool can reach what was cut. A tool that does
not run in the sandbox never writes there. Without a usable sandbox or
session id, or for the outbox projections that pass no context, nothing
changes.
"""
import re
import shlex
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from pydantic import BaseModel
from ulid import ULID

import core.config as config_mod
import tool.framework.truncation as truncation
from agent.run_fence import LeaseLostError
from core.config import AgentTuningConfig, OpenBoxConfig
from tool.framework.tool import ToolContext, ToolResult, define_tool
from tool.framework.truncation import SANDBOX_OVERFLOW_DIR, bound_tool_output, truncate_output

LONG = "\n".join(f"line {i}" for i in range(5000))


@pytest.fixture(autouse=True)
def _host_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))
    return tmp_path


@pytest.fixture
def tuning(monkeypatch):
    def install(**fields):
        monkeypatch.setattr(config_mod, "_config", OpenBoxConfig(agent_tuning=AgentTuningConfig(**fields)))
    install()
    return install


class _Files:
    def __init__(self, error: BaseException | None = None):
        self.written: dict[str, str] = {}
        self.error = error

    async def write_file(self, path: str, content: str) -> None:
        if self.error is not None:
            raise self.error
        self.written[path] = content


SESSION = "ses_overflow_test"


def _ctx(files=None, **fields):
    return ToolContext(sandbox=files, workspace_id=fields.pop("workspace_id", "ws_a"),
                       session_id=fields.pop("session_id", SESSION), **fields)


async def _bound(text, ctx):
    """What define_tool does for a tool that runs in the sandbox."""
    return await bound_tool_output(text, ctx, runs_in_sandbox=True)


async def test_off_is_truncate_output_and_touches_no_sandbox(tuning):
    files = _Files()
    result = await _bound(LONG, _ctx(files))
    expected = await truncate_output(LONG)
    assert result.content == expected.content
    assert result.truncated is True
    assert result.sandbox_path is None
    assert files.written == {}


async def test_on_writes_the_full_output_into_the_sandbox_and_names_it(tuning):
    tuning(tool_output_overflow_in_sandbox=True)
    files = _Files()
    result = await _bound(LONG, _ctx(files))

    [(path, content)] = files.written.items()
    assert content == LONG
    # In the session's own directory, under the feature's naming pattern.
    assert re.fullmatch(re.escape(f"{SANDBOX_OVERFLOW_DIR}/{SESSION}/") + r"tool_[0-9A-Z]{26}\.txt", path)
    assert result.sandbox_path == path
    assert result.truncated is True
    assert path in result.content
    assert "read tool" in result.content
    assert "not available to you" not in result.content
    # Same head and tail as today; only the note between them differs.
    today = await truncate_output(LONG)
    assert result.content.split("\n\n[...")[0] == today.content.split("\n\n[...")[0]
    assert result.content.rsplit("...]\n\n", 1)[1] == today.content.rsplit("...]\n\n", 1)[1]
    # The operators' copy on the backend host is still written.
    assert open(result.output_path, encoding="utf-8").read() == LONG


async def test_on_leaves_short_output_alone(tuning):
    tuning(tool_output_overflow_in_sandbox=True)
    files = _Files()
    result = await _bound("short", _ctx(files))
    assert (result.content, result.truncated, result.sandbox_path) == ("short", False, None)
    assert files.written == {}


@pytest.mark.parametrize("case", ["no_context", "no_sandbox", "sandbox_error", "other_workspace",
                                  "not_a_sandbox_tool", "no_session", "unsafe_session_id"])
async def test_on_falls_back_to_today_without_a_usable_sandbox(tuning, case):
    tuning(tool_output_overflow_in_sandbox=True, workspaces=["ws_a"])
    files = _Files()
    ctx = {
        "no_context": None,
        "no_sandbox": _ctx(None),
        "sandbox_error": _ctx(files, sandbox_error={"code": "DESKTOP_NOT_READY", "detail": "x"}),
        "other_workspace": _ctx(files, workspace_id="ws_b"),
        "not_a_sandbox_tool": _ctx(files),
        "no_session": _ctx(files, session_id=""),
        "unsafe_session_id": _ctx(files, session_id="../ses_other"),
    }[case]
    result = await bound_tool_output(LONG, ctx, runs_in_sandbox=case != "not_a_sandbox_tool")
    assert result.content == (await truncate_output(LONG)).content
    assert result.sandbox_path is None
    assert files.written == {}


async def test_on_falls_back_when_the_sandbox_refuses_the_file(tuning):
    tuning(tool_output_overflow_in_sandbox=True)
    result = await _bound(LONG, _ctx(_Files(OSError("disk full"))))
    assert result.content == (await truncate_output(LONG)).content
    assert result.sandbox_path is None


async def test_a_lost_lease_is_not_swallowed(tuning):
    # RunRevoked, LeaseLostError and the registered stages' control exceptions
    # stop the run; the fallback must not turn them into a truncated result.
    tuning(tool_output_overflow_in_sandbox=True)
    with pytest.raises(LeaseLostError):
        await _bound(LONG, _ctx(_Files(LeaseLostError("stale worker"))))


class _Args(BaseModel):
    value: str = ""


async def _long_body(_args, _ctx):
    return ToolResult(title="t", output=LONG, metadata={"k": 1})


@pytest.mark.parametrize("on", [False, True])
async def test_define_tool_uses_the_entry_point(tuning, on):
    tuning(tool_output_overflow_in_sandbox=on)
    files = _Files()
    tool = define_tool("long_output", description="d", parameters=_Args, execute=_long_body)
    result = await tool.execute({}, _ctx(files))
    assert result.metadata["truncated"] is True and result.metadata["k"] == 1
    if on:
        [path] = files.written
        assert path in result.output
    else:
        assert files.written == {}
        assert result.output == (await truncate_output(LONG)).content


@pytest.mark.parametrize("sandbox_required,value,writes", [
    (False, "", False),                       # web_fetch, memory and history reads
    (True, "", True),
    (lambda args: args.get("value") == "desktop", "desktop", True),
    (lambda args: args.get("value") == "desktop", "remote", False),
])
async def test_only_a_tool_that_runs_in_the_sandbox_writes_its_output_there(tuning, sandbox_required, value, writes):
    """The Action Server serves any absolute path to any caller, and a desktop can be shared."""
    tuning(tool_output_overflow_in_sandbox=True)
    files = _Files()
    tool = define_tool("long_output", description="d", parameters=_Args, execute=_long_body,
                       sandbox_required=sandbox_required)
    result = await tool.execute({"value": value}, _ctx(files))
    assert result.metadata["truncated"] is True
    if writes:
        [path] = files.written
        assert path.startswith(f"{SANDBOX_OVERFLOW_DIR}/{SESSION}/") and path in result.output
    else:
        assert files.written == {}
        assert result.output == (await truncate_output(LONG)).content


async def test_outbox_projections_never_reach_a_sandbox(tuning, monkeypatch):
    tuning(tool_output_overflow_in_sandbox=True)
    seen = []
    real = truncation.bound_tool_output

    async def spy(text, ctx=None):
        seen.append(ctx)
        return await real(text, ctx)

    monkeypatch.setattr(truncation, "bound_tool_output", spy)
    from agent import subagent_runtime

    projected = await subagent_runtime._project_result({"output": LONG, "metadata": {}})
    assert seen == [None]
    assert projected["output"] == (await truncate_output(LONG)).content
    assert projected["metadata"]["truncated"] is True


async def test_simple_namespace_contexts_fall_back(tuning):
    tuning(tool_output_overflow_in_sandbox=True)
    result = await _bound(LONG, SimpleNamespace(workspace_id="ws_a", session_id=SESSION))
    assert result.sandbox_path is None


# -- Cleanup of expired overflow files (fake sandbox only) -----------------------

class _Desktop:
    """A fake sandbox: files by absolute path with modification times; it runs only the cleanup's command."""

    COMMAND = re.compile(r'\[ "\$\(realpath -e -- (?P<dir>\S+)\)" = (?P=dir) \] && rm -f -- (?P<paths>.+)')

    def __init__(self, *, resolves: bool = True):
        self.files: dict[str, tuple[str, float]] = {}
        self.commands: list[str] = []
        self.listed: list[str] = []
        self.resolves = resolves
        #: When a deletion last changed a directory.
        self.changed: dict[str, float] = {}

    def put(self, path: str, *, age_days: float = 0.0, content: str = "x") -> None:
        self.files[path] = (content, time.time() - age_days * 86400)

    async def write_file(self, path: str, content: str) -> None:
        self.files[path] = (content, time.time())

    async def list_files(self, path: str = "/workspace") -> list[dict]:
        self.listed.append(path)
        children: dict[str, dict] = {}
        for full, (content, mtime) in self.files.items():
            if full.startswith(path + "/"):
                name, _, rest = full[len(path) + 1:].partition("/")
                if rest:  # A directory changed when an entry was last written or deleted.
                    mtime = max(mtime, children.get(name, {}).get("mtime", mtime),
                                self.changed.get(f"{path}/{name}", mtime))
                children[name] = {"name": name, "is_dir": bool(rest), "size": None if rest else len(content),
                                  "mtime": mtime,
                                  "modified": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()}
        return [{key: value for key, value in children[name].items() if key != "mtime"}
                for name in sorted(children)]

    async def execute(self, command: str, timeout: int = 120, workdir: str = "/workspace"):
        self.commands.append(command)
        match = self.COMMAND.fullmatch(command)
        assert match is not None, command
        if not self.resolves:  # the directory is, or sits under, a symlink
            return SimpleNamespace(exit_code=1, stdout="", stderr="")
        for path in shlex.split(match["paths"]):
            self.files.pop(path, None)
        self.changed[match["dir"]] = time.time()
        return SimpleNamespace(exit_code=0, stdout="", stderr="")


OURS = f"{SANDBOX_OVERFLOW_DIR}/{SESSION}"


def _name(age_days: float) -> str:
    return f"tool_{ULID.from_timestamp(time.time() - age_days * 86400)}.txt"


@pytest.fixture(autouse=True)
def _fresh_prune_state(monkeypatch):
    monkeypatch.setattr(truncation, "_overflow_pruned", {}, raising=False)
    monkeypatch.setattr(truncation, "_overflow_prune_stopped", set(), raising=False)


def _desktop_with_history(**kwargs) -> tuple[_Desktop, dict[str, str]]:
    desktop = _Desktop(**kwargs)
    paths = {
        "expired": f"{OURS}/{_name(8)}",
        "fresh": f"{OURS}/{_name(1)}",
        "old_name_touched_since": f"{OURS}/{_name(8)}",
        "user_file": f"{OURS}/notes.txt",
        "similar_name": f"{OURS}/{_name(8)}.bak",
        "other_session": f"{SANDBOX_OVERFLOW_DIR}/ses_other/{_name(8)}",
        "workspace": f"/workspace/{_name(8)}",
    }
    for key, path in paths.items():
        desktop.put(path, age_days=0.5 if key in {"fresh", "old_name_touched_since"} else 8)
    # A directory named like an overflow file is not one.
    desktop.put(f"{OURS}/{_name(9)}/inner", age_days=9)
    # The other session still writes: it prunes its own directory.
    desktop.put(f"{SANDBOX_OVERFLOW_DIR}/ses_other/{_name(1)}", age_days=1)
    return desktop, paths


async def test_cleanup_deletes_only_expired_overflow_files_of_this_session(tuning):
    tuning(tool_output_overflow_in_sandbox=True)
    desktop, paths = _desktop_with_history()
    before = set(desktop.files)
    tool = define_tool("long_output", description="d", parameters=_Args, execute=_long_body)
    result = await tool.execute({}, _ctx(desktop))

    [written] = set(desktop.files) - before
    assert written.startswith(OURS + "/") and written in result.output
    # Exactly the one expired file of ours went, by its full path, behind the symlink guard.
    assert set(before) - set(desktop.files) == {paths["expired"]}
    [command] = desktop.commands
    assert command == (f'[ "$(realpath -e -- {OURS})" = {OURS} ] && rm -f -- {paths["expired"]}')
    # This session's directory, once to freeze the targets and once to check;
    # then the sessions' parent directory, where no other one has finished.
    assert desktop.listed == [OURS, OURS, SANDBOX_OVERFLOW_DIR]


async def test_cleanup_runs_at_most_once_per_interval(tuning):
    tuning(tool_output_overflow_in_sandbox=True)
    desktop, _paths = _desktop_with_history()
    for _ in range(3):
        await _bound(LONG, _ctx(desktop))
    assert len(desktop.commands) == 1 and desktop.listed == [OURS, OURS, SANDBOX_OVERFLOW_DIR]


async def test_an_unconfirmed_cleanup_is_not_retried(tuning, monkeypatch):
    """The guard refuses (a symlinked directory) and the file stays: logged, and never tried again here."""
    tuning(tool_output_overflow_in_sandbox=True)
    monkeypatch.setattr(truncation, "SANDBOX_PRUNE_INTERVAL_S", 0)
    desktop, paths = _desktop_with_history(resolves=False)
    for _ in range(3):
        await _bound(LONG, _ctx(desktop))
    assert len(desktop.commands) == 1
    assert paths["expired"] in desktop.files


async def test_nothing_is_deleted_without_expired_files_or_with_the_switch_off(tuning):
    desktop = _Desktop()
    desktop.put(f"{OURS}/{_name(1)}", age_days=1)
    await _bound(LONG, _ctx(desktop))  # off
    assert desktop.listed == [] and desktop.commands == []
    tuning(tool_output_overflow_in_sandbox=True)
    await _bound(LONG, _ctx(desktop))
    assert desktop.listed == [OURS, SANDBOX_OVERFLOW_DIR] and desktop.commands == []


async def test_cleanup_reaches_the_expired_files_of_sessions_that_stopped_writing(tuning, monkeypatch):
    """A session that no longer runs never prunes its own directory: another session's prune does."""
    tuning(tool_output_overflow_in_sandbox=True)
    monkeypatch.setattr(truncation, "SANDBOX_PRUNE_MAX_OTHER_DIRS", 2)
    desktop = _Desktop()
    finished = {name: f"{SANDBOX_OVERFLOW_DIR}/{name}" for name in ("ses_a", "ses_b", "ses_c")}
    expired = {}
    for age, (name, directory) in zip((10, 9, 8), finished.items()):
        expired[name] = f"{directory}/{_name(age)}"
        desktop.put(expired[name], age_days=age)
        desktop.put(f"{directory}/notes.txt", age_days=age)
    # Still writing (changed a day ago), so it prunes itself: not visited.
    active = f"{SANDBOX_OVERFLOW_DIR}/ses_active/{_name(8)}"
    desktop.put(active, age_days=8)
    desktop.put(f"{SANDBOX_OVERFLOW_DIR}/ses_active/{_name(1)}", age_days=1)
    # Not a session directory, and not a directory.
    desktop.put(f"{SANDBOX_OVERFLOW_DIR}/not a session/{_name(8)}", age_days=8)
    desktop.put(f"{SANDBOX_OVERFLOW_DIR}/{_name(8)}", age_days=8)

    await _bound(LONG, _ctx(desktop))
    # The two least recently changed finished sessions, by the same rules as one's own directory.
    assert desktop.commands == [
        f'[ "$(realpath -e -- {finished[name]})" = {finished[name]} ] && rm -f -- {expired[name]}'
        for name in ("ses_a", "ses_b")]
    assert expired["ses_c"] in desktop.files and active in desktop.files
    assert f"{finished['ses_a']}/notes.txt" in desktop.files

    # The next prune, an interval later, takes the next one.
    monkeypatch.setattr(truncation, "SANDBOX_PRUNE_INTERVAL_S", 0)
    await _bound(LONG, _ctx(desktop))
    assert expired["ses_c"] not in desktop.files and active in desktop.files
    assert len(desktop.commands) == 3


async def test_cleanup_needs_the_file_systems_own_process_runner(tuning, monkeypatch):
    tuning(tool_output_overflow_in_sandbox=True)
    desktop, paths = _desktop_with_history()
    other = _Desktop()
    monkeypatch.setattr(ToolContext, "processes", property(lambda self: other))
    await _bound(LONG, _ctx(desktop))
    assert desktop.commands == other.commands == []
    assert paths["expired"] in desktop.files
