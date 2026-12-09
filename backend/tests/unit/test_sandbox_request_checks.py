"""What a sandbox request reads before it is sent, and how often within one tool call.

Each request reads the run's lease and turn. The session checks (task hold,
the conversation's kind, the workspace subscription) are read once per tool
call (sandbox.client.tool_call_checks), and afresh once the run is aborted.
"""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from agent.driver import bind_current_lease, reset_current_lease
from tests.unit.test_durable_questions import state  # noqa: F401  (migration-backed database)
from tests.unit.test_kernel_turn_sql_budget import (  # noqa: F401
    EchoArgs, _harness, _tool_provider, counted, settle_inbox_wake, sqlite_only)


async def test_a_tool_calls_later_requests_read_only_the_lease(counted, monkeypatch):
    from sandbox.client import SandboxClient
    from session.session import create_user_message, update_session
    from tool.framework.tool import ToolResult, define_tool

    async def answer(self, request):
        return httpx.Response(200, json={"exit_code": 0, "stdout": "", "stderr": ""}, request=request)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    harness = _harness(monkeypatch, "baseline")
    await update_session("s1", user_id="u1", title="requests", model="openai/gpt-4o")
    client = SandboxClient("sandbox.invalid", 8000, "k")
    per_request = []

    async def body(args, ctx):
        for _ in range(5):
            statements, commits, mark = counted.statements, counted.commits, len(counted.text)
            await client.execute("true", timeout=5)
            per_request.append((counted.statements - statements, counted.commits - commits, counted.text[mark:]))
        return ToolResult(title="echo", output="ok")
    harness.tools["echo"] = define_tool("echo", description="Echo.", parameters=EchoArgs, execute=body,
                                        sandbox_required=False)
    monkeypatch.setattr(harness.processor, "stream_llm", _tool_provider())
    await create_user_message("s1", "go", model="openai/gpt-4o", user_id="u1")
    assert await harness.loop.run_loop("s1", user_id="u1") is not None
    await settle_inbox_wake()

    # Each request used to cost 4 statements and 3 commits. The first now reads
    # the lease, the task hold (the Session and its Task in one statement, a
    # read that commits nothing) and the conversation's kind; the others only
    # the lease and turn.
    assert [(statements, commits) for statements, commits, _ in per_request] == [(3, 2)] + [(1, 1)] * 4
    for _, _, text in per_request[1:]:
        assert text[0].startswith("SELECT agent_driver_states.lease_expires_at")


class Lease:
    session_id, user_id, run_id, generation = "s1", "u1", "run1", 1

    def __init__(self):
        self.abort = asyncio.Event()
        self.reads = 0

    async def assert_tool_current(self):
        self.reads += 1


@pytest.fixture
def checks(monkeypatch):
    read = []

    async def runnable(session_id, user_id, *, abort=None):
        read.append("hold")

    async def shared(session_id=None):
        read.append("kind")

    async def subscription(workspace_id):
        read.append("subscription")
    monkeypatch.setattr("assistant.scheduling.require_runnable", runnable)
    monkeypatch.setattr("sandbox.privacy.require_shared_runtime", shared)
    monkeypatch.setattr("sandbox.entitlement.require_sandbox_subscription", subscription)
    lease = Lease()
    token = bind_current_lease(lease)
    try:
        yield SimpleNamespace(read=read, lease=lease)
    finally:
        reset_current_lease(token)


async def test_the_session_checks_are_read_once_per_tool_call_until_the_run_is_aborted(checks):
    from sandbox.client import SandboxClient, tool_call_checks
    client = SandboxClient("sandbox.invalid", 8000, "k", workspace_id="w1")
    request = httpx.Request("POST", "http://sandbox.invalid/execute")
    every = ["hold", "kind", "subscription"]

    await client._authorize_request(request)
    await client._authorize_request(request)
    assert checks.read == every * 2  # Outside a tool call: every request.

    checks.read.clear()
    go = asyncio.Event()

    async def detached():
        await go.wait()
        await client._authorize_request(request)
    with tool_call_checks():
        later = asyncio.create_task(detached())
        for _ in range(3):
            await client._authorize_request(request)
        assert checks.read == every
        # A pause or cancel aborts the run: from then on every request reads them again.
        checks.lease.abort.set()
        await client._authorize_request(request)
        await client._authorize_request(request)
        assert checks.read == every * 3
    assert checks.lease.reads == 2 + 5  # The lease and turn: on every request.

    # Work that outlives its call finds the call's scope closed.
    checks.read.clear()
    checks.lease.abort.clear()
    go.set()
    await later
    assert checks.read == every
