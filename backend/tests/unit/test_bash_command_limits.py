"""What bash asks of the sandbox for one command, and what it keeps of the command's output."""
import pytest

from sandbox.client import CommandExit, OutputChunk
from tool.builtin.bash import bash_tool
from tool.builtin import bash
from tool.framework.tool import ToolContext


class Recorder:
    """A sandbox that runs nothing and records how each command was sent."""

    def __init__(self):
        self.sent = []

    async def execute_stream(self, **kwargs):
        self.sent.append(kwargs)
        yield CommandExit(0, output_complete=True)


@pytest.mark.parametrize("arguments,timeout", [
    ({}, 120), ({"timeout": 30}, 30), ({"timeout": 600}, 600), ({"timeout": 5000}, bash.MAX_TIMEOUT),
    ({"timeout": 0}, 1), ({"timeout": -5}, 1),
])
async def test_the_command_runs_under_the_timeout_the_call_asked_for(arguments, timeout):
    sandbox = Recorder()
    await bash_tool.execute({"command": "make test", **arguments}, ToolContext(sandbox=sandbox))
    assert [sent["timeout"] for sent in sandbox.sent] == [timeout]
    assert sandbox.sent[0]["idle_timeout"] == bash.IDLE_TIMEOUT


class Flood:
    """A sandbox whose command prints ``mib`` MiB, as `yes` or `cat` of a large log would."""

    CHUNK = "y\n" * 32768  # 64 KiB, the same object every time

    def __init__(self, mib):
        self.chunks = mib * 16

    async def execute_stream(self, **kwargs):
        yield OutputChunk("stdout", "first line\n")
        for _ in range(self.chunks):
            yield OutputChunk("stdout", self.CHUNK)
        yield OutputChunk("stdout", "last line\n")
        yield CommandExit(0, output_complete=True)


async def test_a_flood_of_output_is_held_as_its_two_ends_in_bounded_memory():
    import tracemalloc
    await bash.execute(bash.BashArgs(command="yes"), ToolContext(sandbox=Flood(1)))  # imports, caches
    tracemalloc.start()
    try:
        result = await bash.execute(bash.BashArgs(command="yes"), ToolContext(sandbox=Flood(32)))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # Holding the whole output took twice its size; bash now holds its two ends.
    assert peak < 8 * 2**20
    assert result.output.startswith("first line\n") and result.output.endswith("last line\n")
    total = len("first line\n") + 32 * 16 * len(Flood.CHUNK) + len("last line\n")
    omitted = total - 2 * bash.MAX_STREAM_OUTPUT
    assert bash.OUTPUT_OMITTED.format(chars=omitted) in result.output
    assert len(result.output) == 2 * bash.MAX_STREAM_OUTPUT + len(bash.OUTPUT_OMITTED.format(chars=omitted))
    assert result.metadata["output_truncated"] is True and result.metadata["output_complete"] is False
