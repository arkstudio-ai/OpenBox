"""bash refuses commands that would cut the backend off from the sandbox, in linear time.

The guard runs on the backend's event loop before a command is sent. It used
one regular expression per rule; their backtracking made a 48K-character
``kill -a -a ...`` take seconds. The rewrite must judge every command as those
expressions did.
"""
import random
import re
import time

import pytest

from tool.builtin.bash import BashArgs, _check_protected_command, execute
from tool.framework.tool import ToolContext

#: The rules as they were written, in their order: the oracle for the verdicts.
ORIGINAL_RULES = [
    (r'\bkill\b[^|;]*\s+(-\w+\s+)*1\b', "Blocked: cannot kill PID 1 (container init process)"),
    (r'\bkill\b[^|;]*\s+-1\b', "Blocked: cannot send signals to all processes"),
    (r'\b(pkill|killall)\b[^|;]*\b(python[23]?|uvicorn|action_server)\b',
     "Blocked: killing python/uvicorn/action_server would destroy the sandbox execution interface"),
    (r'\bfuser\b[^|;]*-k[^|;]*\b8000\b', "Blocked: cannot kill processes on port 8000 (sandbox communication port)"),
    (r'\bfuser\b[^|;]*\b8000\b[^|;]*-k', "Blocked: cannot kill processes on port 8000 (sandbox communication port)"),
    (r'\blsof\b[^|]*\b8000\b.*\|\s*(xargs\s+)?kill',
     "Blocked: cannot kill processes on port 8000 (sandbox communication port)"),
    (r'\b(rm|mv)\b[^|;]*/opt/action_server', "Blocked: cannot modify /opt/action_server (sandbox execution interface)"),
    (r'\b(shutdown|poweroff|halt)\b', "Blocked: cannot shut down the container"),
]


def original_verdict(command):
    return next((message for pattern, message in ORIGINAL_RULES if re.search(pattern, command, re.IGNORECASE)), None)


EXAMPLES = [
    "kill 1", "kill -9 1", "kill -s KILL 1", "kill -9 -1", "kill -- -1", "kill 12", "kill 1234; echo 1",
    "echo kill | grep 1", "KILL -9 1", "pkill -f python3", "killall uvicorn", "pkill -f action_server",
    "pkill node", "pkill -f python3.11", "fuser -k 8000/tcp", "fuser 8000/tcp -k", "fuser -k 80000/tcp",
    "fuser -n tcp 8000; kill -k", "lsof -t -i:8000 | xargs kill -9", "lsof -ti :8000 |kill",
    "lsof -i :8000\n| xargs kill", "lsof -i :8000 | grep LISTEN | xargs kill", "lsof -i :8001 | xargs kill",
    "rm -rf /opt/action_server", "mv /opt/action_server /tmp", "cat /opt/action_server/log; rm x",
    "sudo shutdown -h now", "halt", "echo halting", "npm run build && npm test", "python -m http.server 8000",
    "kill -9 $(lsof -t -i:8000)", "ls -la", "", "kill", "kill\n1", "x | kill 1", "kill -9 1 | true",
]

TOKENS = ["kill", "pkill", "killall", "KILL", "-9", "-a", "-1", "1", "11", "-15", "--", "python", "python3",
          "uvicorn", "action_server", "fuser", "-k", "-K", "-km", "8000", "8000/tcp", "80000", ":8000", "-i:8000",
          "lsof", "-t", "xargs", "rm", "mv", "-rf", "/opt/action_server", "/opt/action_serverx", "shutdown",
          "halt", "poweroff", "|", ";", "&&", "\n", "\t", "x", "echo", "1x", "$(", ")", "'", '"', "-", "_", "s1"]


def random_commands(count, seed=6):
    rng = random.Random(seed)
    for _ in range(count):
        words = [rng.choice(TOKENS) for _ in range(rng.randint(1, 12))]
        yield "".join(word + rng.choice([" ", " ", "", "  ", "\n"]) for word in words)


@pytest.mark.parametrize("command", EXAMPLES)
def test_examples_are_judged_as_before(command):
    assert _check_protected_command(command) == original_verdict(command)


def test_random_commands_are_judged_as_before():
    differing = [command for command in random_commands(30_000)
                 if _check_protected_command(command) != original_verdict(command)]
    assert differing == []


LONG_COMMANDS = {
    "kill options": "kill " + "-a " * 16_000 + "x",
    "kills": "kill " * 10_000,
    "pkills": "pkill " * 10_000,
    "fuser options": "fuser " + "-k " * 16_000,
    "fuser ports": "fuser " + "8000 " * 10_000,
    "lsof ports": "lsof 8000 " * 1_500,
    "rms": "rm " * 16_000,
    "lsof pipes": "lsof 8000 " + "| x " * 4_000,
}


@pytest.mark.parametrize("command", LONG_COMMANDS.values(), ids=LONG_COMMANDS.keys())
def test_a_long_command_is_judged_in_linear_time(command):
    started = time.perf_counter()
    _check_protected_command(command)
    # The old expressions took 1 to 5 s on most of these; a linear pass takes milliseconds.
    assert time.perf_counter() - started < 0.25


async def test_a_blocked_command_is_never_sent():
    class Sandbox:
        def execute_stream(self, **kwargs):
            raise AssertionError("a protected command reached the sandbox")

    result = await execute(BashArgs(command="lsof -t -i:8000 | xargs kill -9"), ToolContext(sandbox=Sandbox()))
    assert result.metadata == {"exit_code": 1, "blocked": True}
    assert result.output == "Blocked: cannot kill processes on port 8000 (sandbox communication port)"
