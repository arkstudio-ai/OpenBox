"""What bash asks of the sandbox for one command, and what it keeps of the command's output."""
import pytest

from sandbox.client import CommandExit, OutputChunk
from tool.bash import bash_tool
from tool.builtin import bash
from tool.tool import ToolContext


class Recorder:
    """A sandbox that runs nothing and records how each command was sent."""

    def __init__(self, chunks=()):
        self.sent = []
        self.chunks = chunks

    async def execute_stream(self, **kwargs):
        self.sent.append(kwargs)
        for chunk in self.chunks:
            yield OutputChunk("stdout", chunk)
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
