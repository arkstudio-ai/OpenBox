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
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

import core.config as config_mod
import tool.truncation as truncation
from agent.driver import LeaseLostError
from core.config import AgentTuningConfig, OpenBoxConfig
from tool.tool import ToolContext, ToolResult, define_tool
from tool.truncation import SANDBOX_OVERFLOW_DIR, bound_tool_output, truncate_output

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
    from agent import subagent_runtime, task_handoff

    handoff = await task_handoff._project_result({"output": LONG, "metadata": {}})
    subagent = await subagent_runtime._project_result({"output": LONG, "metadata": {}})
    assert seen == [None, None]
    for projected in (handoff, subagent):
        assert projected["output"] == (await truncate_output(LONG)).content
        assert projected["metadata"]["truncated"] is True


async def test_simple_namespace_contexts_fall_back(tuning):
    tuning(tool_output_overflow_in_sandbox=True)
    result = await _bound(LONG, SimpleNamespace(workspace_id="ws_a", session_id=SESSION))
    assert result.sandbox_path is None
