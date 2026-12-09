"""The Action Server refuses commands that would cut it off, in linear time.

The check runs on the server's event loop before every /execute and
/execute_stream command. It used one regular expression per rule; their
backtracking made a 48K-character command take seconds, during which the
server answered nothing. The rewrite must judge every command as those
expressions did.
"""
import random
import re
import time

import pytest

from tests.unit.test_action_server_desktop_lease import server
from tests.unit.test_bash_protected_commands import EXAMPLES as BASH_EXAMPLES, TOKENS as BASH_TOKENS

PORT = server.ACTION_SERVER_PORT
#: The rules as they were written, in their order: the oracle for the verdicts.
ORIGINAL_RULES = [
    (r'\bkill\b[^|;]*\s+(-\w+\s+)*1\b', "Cannot kill PID 1 (container init)"),
    (r'\bkill\b[^|;]*\s+-1\b', "Cannot signal all processes"),
    (r'\b(pkill|killall)\b[^|;]*\b(python[23]?|uvicorn|action_server)\b',
     "Cannot kill python/uvicorn/action_server — this would destroy the execution interface"),
    (r'\bfuser\b[^|;]*-k[^|;]*\b8000\b', f"Cannot kill processes on port {PORT}"),
    (r'\bfuser\b[^|;]*\b8000\b[^|;]*-k', f"Cannot kill processes on port {PORT}"),
    (r'\blsof\b[^|]*\b8000\b.*\|\s*(xargs\s+)?kill', f"Cannot kill processes on port {PORT}"),
    (r'\biptables\b[^|;]*(DROP|REJECT)[^|;]*\b8000\b', f"Cannot block port {PORT} with iptables"),
    (r'\bufw\b[^|;]*(deny|reject)[^|;]*\b8000\b', f"Cannot block port {PORT} with ufw"),
    (r'\b(rm|mv|chmod|chown|truncate)\b[^|;]*/opt/action_server',
     "Cannot modify /opt/action_server — it contains the execution interface"),
    (r'\b(shutdown|poweroff|halt)\b', "Cannot shut down the container"),
    (r'\binit\s+[06]\b', "Cannot change runlevel"),
]


def original_verdict(command):
    return next((message for pattern, message in ORIGINAL_RULES if re.search(pattern, command, re.IGNORECASE)), None)


EXAMPLES = BASH_EXAMPLES + [
    "iptables -A INPUT -p tcp --dport 8000 -j DROP", "iptables -I INPUT -j reject --dport 8000",
    "iptables -A INPUT --dport 8000 -j DROP", "iptables -L; echo DROP 8000", "ufw deny 8000/tcp",
    "UFW Reject 8000", "ufw allow 8000", "chmod 000 /opt/action_server/action_server.py",
    "chown nobody /opt/action_server", "truncate -s0 /opt/action_server/x", "cat /opt/action_server | chmod x",
    "init 0", "init 6", "init  6", "init 3", "telinit 0", "sudo init\t0", "initialize 0",
]
TOKENS = BASH_TOKENS + ["iptables", "ufw", "DROP", "REJECT", "drop", "deny", "reject", "allow", "-j", "--dport",
                        "chmod", "chown", "truncate", "init", "0", "6", "telinit", "\t"]


def random_commands(count, seed=7):
    rng = random.Random(seed)
    for _ in range(count):
        words = [rng.choice(TOKENS) for _ in range(rng.randint(1, 12))]
        yield "".join(word + rng.choice([" ", " ", "", "  ", "\n"]) for word in words)


@pytest.mark.parametrize("command", EXAMPLES)
def test_examples_are_judged_as_before(command):
    assert server._is_protected_command(command) == original_verdict(command)


def test_random_commands_are_judged_as_before():
    differing = [command for command in random_commands(30_000)
                 if server._is_protected_command(command) != original_verdict(command)]
    assert differing == []


LONG_COMMANDS = {
    "kill options": "kill " + "-a " * 16_000 + "x",
    "kills": "kill " * 10_000,
    "pkills": "pkill " * 10_000,
    "fuser options": "fuser " + "-k " * 16_000,
    "fuser ports": "fuser " + "8000 " * 10_000,
    "lsof ports": "lsof 8000 " * 1_500,
    "iptables": "iptables " * 10_000,
    "iptables drops": "iptables " + "DROP " * 10_000,
    "ufw denies": "ufw " + "deny " * 10_000,
    "chmods": "chmod " * 16_000,
    "rms": "rm " * 16_000,
}


@pytest.mark.parametrize("command", LONG_COMMANDS.values(), ids=LONG_COMMANDS.keys())
def test_a_long_command_is_judged_in_linear_time(command):
    started = time.perf_counter()
    server._is_protected_command(command)
    # The old expressions took 1 to 7 s on these; a linear pass takes milliseconds.
    assert time.perf_counter() - started < 0.25
