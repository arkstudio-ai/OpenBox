"""Container responses never carry the desktop's Action Server key.

Every member of a workspace reads its desktop. The key authenticates the
backend's own relays to the desktop and no client reads it.
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx

from api import containers as routes
from auth.middleware import get_current_user
from models.container import ContainerInfo
from tests.unit.test_assistant_foundation import accounts, assistant_database  # noqa: F401


async def test_member_reads_the_desktop_without_its_service_key(monkeypatch):
    from main import create_app

    _owner, member, workspace = await accounts()
    desktop = ContainerInfo(id="ecd-shared", name="d", status="running", image="i",
                            created_at=datetime.now(timezone.utc), host="127.0.0.1", port=40001,
                            api_key="ACTION-SERVER-SESSION-KEY")

    async def get_container(container_id, user_id=None):
        assert (container_id, user_id) == ("ecd-shared", workspace)
        return desktop

    async def resolve_user_container(owner, project_id=None):
        assert owner == workspace
        return desktop

    monkeypatch.setattr(routes, "provider", SimpleNamespace(
        routes_per_user=True, get_container=get_container, resolve_user_container=resolve_user_container))
    app = create_app()
    app.dependency_overrides[get_current_user] = lambda: {"user_id": member, "role": "user"}
    headers = {"X-Workspace-Id": workspace}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        one = await client.get("/api/containers/ecd-shared", headers=headers)
        listed = await client.get("/api/containers", headers=headers)
    assert one.status_code == 200, one.text
    assert listed.status_code == 200, listed.text
    assert one.json()["id"] == "ecd-shared" and one.json()["port"] == 40001
    assert listed.json()["total"] == 1 and listed.json()["containers"][0]["status"] == "running"
    for body in (one.text, listed.text):
        assert "api_key" not in body and "ACTION-SERVER-SESSION-KEY" not in body
    # The relays still read it from the object they resolve.
    assert desktop.api_key == "ACTION-SERVER-SESSION-KEY"
