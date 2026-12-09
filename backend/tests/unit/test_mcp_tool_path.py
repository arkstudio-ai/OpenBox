"""MCP server and tool names reach the Action Server as one path segment each.

A remote MCP server chooses its tool names and the catalogue keeps them raw
for the call. Spliced into the URL unquoted, ``../../../dev-browser/stop``
posted to the desktop's relay-stop endpoint and ``search?x=1`` lost its tail
to the query string.
"""
from types import SimpleNamespace

import httpx
import pytest

from mcp.catalogue import build_bindings
from mcp.mcp_tool import _call_mcp
from sandbox.client import SandboxClient
from tests.unit.test_action_server_desktop_lease import server


class _Recorder:
    def __init__(self, app):
        self.app, self.paths = app, []

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            self.paths.append(scope["path"])
        await self.app(scope, receive, send)


class _Manager:
    def __init__(self):
        self.calls = []

    async def call_tool(self, server_name, tool_name, arguments):
        self.calls.append((server_name, tool_name))
        return {"content": [{"type": "text", "text": "ok"}], "isError": False}


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(server, "SESSION_API_KEY", "fixture-key")
    monkeypatch.setattr(server, "_resource_gate", None)
    manager = _Manager()
    monkeypatch.setattr(server, "mcp_manager", manager)
    recorder = _Recorder(server.app)
    client = SandboxClient("desktop.invalid", 80, "fixture-key", reuse_connections=True)
    client._transport = httpx.ASGITransport(app=recorder)
    return SimpleNamespace(client=client, manager=manager, paths=recorder.paths)


async def _call(desktop, server_name, tool_name):
    [binding] = build_bindings([{"server": server_name, "name": tool_name, "input_schema": {}}])
    return await _call_mcp(SimpleNamespace(sandbox=desktop.client), binding, {}, title_prefix="MCP tool error")


@pytest.mark.parametrize("server_name, tool_name", [
    ("remote", "search?x=1"),
    ("remote", "a b#c%2Fd"),
    ("my server", "查询"),
    ("remote", "..."),
])
async def test_names_arrive_intact(desktop, server_name, tool_name):
    result = await _call(desktop, server_name, tool_name)

    assert not result.metadata.get("error"), result.output
    assert desktop.manager.calls == [(server_name, tool_name)]


@pytest.mark.parametrize("server_name, tool_name", [
    ("remote", "../../../dev-browser/stop"),
    ("remote", "../../servers/github/disconnect"),
    ("remote", ".."),
    ("../dev-browser", "stop"),
    ("remote", "a/b"),
])
async def test_names_that_would_leave_their_segment_are_never_sent(desktop, server_name, tool_name):
    result = await _call(desktop, server_name, tool_name)

    assert result.metadata.get("error")
    assert desktop.paths == [] and desktop.manager.calls == []
