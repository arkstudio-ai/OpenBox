"""Desktop ports reach no browser through the app, and the Action Server's own
``/proxy`` hop keeps service headers away from the application behind it.

Only journals and loopback servers are used. There is no cloud request,
desktop process, browser, or production preview application.
"""
import asyncio
from contextlib import asynccontextmanager
import socket
from types import SimpleNamespace

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import httpx
import pytest
import uvicorn

from tests.unit.test_action_server_desktop_lease import server
from resource_gate import Fence, ResourceGate


@asynccontextmanager
async def listening(app):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    runtime = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False,
        log_level="error", ws="none"))
    task = asyncio.create_task(runtime.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(3):
            while not runtime.started:
                if task.done():
                    await task
                await asyncio.sleep(.01)
        yield port
    finally:
        runtime.should_exit = True
        await asyncio.wait_for(task, 3)
        sock.close()


def internal(name):
    return name.lower() == "x-api-key" or name.lower().startswith("x-openbox-")


def control_headers(fence, journal, *, duplicate=False):
    values = {
        "X-OpenBox-Resource": fence.resource_id,
        "X-OpenBox-Resource-Epoch": str(fence.epoch),
        "X-OpenBox-Resource-Owner": fence.owner_kind,
        "X-OpenBox-Resource-Owner-Id": fence.owner_id,
        "X-OpenBox-Resource-Journal": journal.status()["journal_id"],
        "X-OpenBox-Resource-Operation": "browser-invented-effect",
        "X-OpenBox-Resource-Step": "browser-invented-step",
        "X-OpenBox-Remote-Operation": "browser-invented-receipt",
        "X-OpenBox-Desktop-Lease": "private-lease-fixture",
        "X-OpenBox-User-Scope": "private-scope-fixture",
        "X-OpenBox-Request": "private-trace-fixture",
        "X-OpenBox-Future-Control": "reserved-namespace-fixture",
    }
    headers = list(values.items())
    if duplicate:
        headers = [(name.swapcase(), value) for name, value in headers] + [
            (name.lower(), value) for name, value in headers]
    return headers


@pytest.fixture
async def preview_chain(tmp_path, monkeypatch):
    # The production HTTP client still uses actual sockets. Keep even a
    # developer's inherited HTTP proxy out of these loopback-only fixtures.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    journal = ResourceGate(tmp_path / "preview-journal.sqlite3")
    monkeypatch.setattr(server, "_resource_gate", journal)
    monkeypatch.setattr(server, "SESSION_API_KEY", "service-key-fixture")
    monkeypatch.setattr(server, "_desktop_lease", None)
    applications, actions = [], []
    action_finished = asyncio.Event()
    application = FastAPI()

    @application.api_route("/{path:path}", methods=["GET", "POST"])
    async def echo(request: Request, path: str):
        received = {"headers": dict(request.headers), "path": path,
            "query": request.url.query, "body": (await request.body()).decode(),
            "method": request.method}
        applications.append(received)
        result = JSONResponse(received, headers={"X-App-Result": "preview-ok",
            "Set-Cookie": "preview=accepted; Path=/"})
        # An application is also not a trusted source of control responses.
        for name in ("X-API-Key", "X-OpenBox-Resource-Journal", "X-OpenBox-Remote-Operation"):
            result.raw_headers.extend([(name.encode(), b"app-forged"),
                (name.lower().encode(), b"app-forged-duplicate")])
        return result

    async def action(scope, receive, send):
        is_proxy = scope["type"] == "http" and scope["path"].startswith("/proxy/")
        if is_proxy:
            actions.append(httpx.Headers(scope["headers"]))
        try:
            await server.app(scope, receive, send)
        finally:
            if is_proxy:
                action_finished.set()

    async with listening(application) as application_port, listening(action) as action_port:
        info = SimpleNamespace(host="127.0.0.1", port=action_port, api_key="service-key-fixture")
        yield SimpleNamespace(journal=journal, info=info, application_port=application_port,
            actions=actions, applications=applications, action_finished=action_finished)


async def test_app_origin_serves_no_desktop_port_and_mints_no_preview_token(monkeypatch):
    """A desktop page on the app origin could read the victim's refresh cookie.

    The unauthenticated preview proxy served any desktop port's HTML on this
    origin; a page there fetched /api/auth/refresh with the visitor's cookie.
    No client built preview URLs, so the proxy and its token route are gone.
    """
    from api import containers as routes
    from main import create_app

    looked_up = []

    async def get_container(container_id, user_id=None):
        looked_up.append((container_id, user_id))
        raise AssertionError("no desktop may be resolved for a preview path")

    monkeypatch.setattr(routes, "provider", SimpleNamespace(get_container=get_container))
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.example") as client:
        for method, path in (("GET", "/api/containers/ecd-attacker/preview/8000/evil.html"),
                             ("GET", "/api/containers/ecd-attacker/preview/9222"),
                             ("POST", "/api/containers/ecd-attacker/preview/8000/"),
                             ("POST", "/api/containers/ecd-attacker/preview-token?port=8000")):
            response = await client.request(method, path)
            assert response.status_code == 404, (method, path, response.status_code)
            assert "text/html" not in response.headers.get("content-type", "")
    assert looked_up == []
    assert not any("/preview" in getattr(route, "path", "") and route.path.startswith("/api/containers")
                   for route in app.routes)


@pytest.mark.parametrize("configured", [False, True])
async def test_action_server_does_not_disclose_trusted_headers_to_app(preview_chain, monkeypatch, configured):
    target = preview_chain
    fence = Fence("b" * 64, 1, "automation", "fixture-workspace")
    if configured:
        target.journal.bind(fence, "server-bind", target.journal.status()["journal_id"])
    else:
        monkeypatch.setattr(server, "_resource_gate", None)
    # This isolates the second boundary: a server caller possesses the real
    # service credential. Its private headers must stop before the user app.
    headers = control_headers(fence, target.journal, duplicate=True) + [
        ("X-API-Key", "service-key-fixture"), ("x-api-key", "service-key-fixture"),
        ("Authorization", "Bearer application-token"), ("Cookie", "application=session")]
    async with httpx.AsyncClient(trust_env=False) as client:
        response = await client.get(f"http://127.0.0.1:{target.info.port}/proxy/{target.application_port}/echo",
            headers=headers)
    await asyncio.wait_for(target.action_finished.wait(), 3)
    assert response.status_code == 200, response.text
    received, = target.applications
    assert received["headers"]["authorization"] == "Bearer application-token"
    assert received["headers"]["cookie"] == "application=session"
    assert not any(internal(name) for name in received["headers"])
    assert "x-api-key" not in response.headers
    if configured:
        # The supervisor still emits its own receipt to the trusted caller,
        # replacing the forged response from the preview application.
        assert response.headers["x-openbox-remote-operation"] == "browser-invented-step"
        assert response.headers["x-openbox-resource-journal"] == target.journal.status()["journal_id"]
        assert target.journal.receipt("browser-invented-step")["state"] == "unknown"
        assert target.journal.status()["remote_exclusivity_verified"] is False
    else:
        assert "x-openbox-remote-operation" not in response.headers
        assert "x-openbox-resource-journal" not in response.headers
