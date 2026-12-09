"""Stopping a command is cleanup: sent after its run is revoked, still fenced, never silent."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from agent.resource_fence import ResourceFence
from question import runtime
from tests.support import runs
from sandbox import resource_operation
from sandbox.client import SandboxClient, refused_before_send
from tests.unit.test_bash_idle_judgment import idle, start_command, until
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_run_fencing_api import acting_as, supersede_elsewhere


def _sandbox(respond):
    client = SandboxClient("127.0.0.1", 9, "fixture-key", reuse_connections=True)
    client._transport = httpx.MockTransport(respond)
    return client


async def test_kill_reaches_the_sandbox_after_the_run_is_revoked(state, monkeypatch):
    monkeypatch.setattr(runtime, "VERIFIED_REUSE_SECONDS", 0)
    sent = []

    def respond(request):
        sent.append(request.url.path)
        return httpx.Response(200, json={"ok": True, "entries": []})

    client = _sandbox(respond)
    ticket = await runs.start_run("s1", "u1")
    await supersede_elsewhere()
    try:
        with acting_as(ticket):
            with pytest.raises(runtime.RunRevoked):
                await client.list_files("/workspace")
            await client.kill_command(4321)
    finally:
        await client.aclose()
    assert sent == ["/kill"]


async def test_kill_after_a_lost_driver_lease_is_still_sent(state):
    from agent.driver import bind_current_lease, reset_current_lease
    from agent.run_fence import LeaseLostError
    sent = []

    def respond(request):
        sent.append(request.url.path)
        return httpx.Response(200, json={"ok": True})

    lease = SimpleNamespace(session_id="s1", user_id="u1", abort=asyncio.Event(),
                            assert_current=AsyncMock(side_effect=LeaseLostError("fixture takeover")))
    client = _sandbox(respond)
    token = bind_current_lease(lease)
    try:
        await client.kill_command(4321)
    finally:
        reset_current_lease(token)
        await client.aclose()
    assert sent == ["/kill"]


async def test_a_refused_kill_raises_instead_of_passing_silently():
    client = _sandbox(lambda request: httpx.Response(403, json={"detail": "another user"}))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await client.kill_command(4321)
    finally:
        await client.aclose()


async def test_kill_carries_the_resource_fence_of_the_lost_command_and_only_to_its_sandbox(monkeypatch):
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True}, headers={
            "X-OpenBox-Remote-Operation": request.headers["X-OpenBox-Resource-Step"],
            "X-OpenBox-Resource-Journal": "a" * 32})

    async def not_dispatchable(_claim):
        raise AssertionError("a kill is not a new dispatch of the effect")

    monkeypatch.setattr(resource_operation.effects, "assert_effect_dispatchable", not_dispatchable)
    monkeypatch.setattr(resource_operation.effects, "record_effect_dispatch_progress", not_dispatchable)
    client, other = _sandbox(respond), _sandbox(respond)
    # The stream that started the command was lost and its tool call has ended.
    lost = resource_operation.BoundOperation(
        client, SimpleNamespace(effect_id="eff_fixture"), ResourceFence("desk-1", 3, "automation", "run-1"),
        journal_id="a" * 32, request_failed=True, closed=True)
    token = resource_operation._current_operation.set(lost)
    try:
        await client.kill_command(4321)
        with pytest.raises(Exception) as refused:
            await other.kill_command(4321)
    finally:
        resource_operation._current_operation.reset(token)
        await client.aclose()
        await other.aclose()
    request, = seen
    assert (request.headers["X-OpenBox-Resource"], request.headers["X-OpenBox-Resource-Epoch"]) == ("desk-1", "3")
    assert request.headers["X-OpenBox-Resource-Operation"] == "eff_fixture"
    assert refused_before_send(refused.value) == "POST /kill"


async def test_bash_shows_a_kill_that_failed_instead_of_claiming_it_happened(monkeypatch):
    sandbox, _, task = start_command(monkeypatch, AsyncMock(return_value="kill"))

    async def unreachable(pid):
        sandbox.send(0)
        raise httpx.ConnectError("fixture tunnel down")

    sandbox.kill_command.side_effect = unreachable
    sandbox.send(idle())
    result = await until(task)

    sandbox.kill_command.assert_awaited_once_with(54321)
    assert "Could not stop the idle process (ConnectError)" in result.output
    assert "killed (idle)" not in result.output
