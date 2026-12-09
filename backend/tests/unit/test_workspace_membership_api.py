"""Workspace membership routes keep the owner a member with the owner role."""
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI

from api.workspaces import router
from auth.middleware import get_current_user
from db.base import Base, close_engine, get_db_session, init_engine
from db.models.user import User
from db.models.workspace import Workspace, WorkspaceMember


@pytest.fixture
async def client(tmp_path):
    await close_engine()
    engine = init_engine(f"sqlite+aiosqlite:///{tmp_path}/workspaces.db")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add_all([User(id=uid, username=uid, email=f"{uid}@example.test", role="user", is_active=True,
                         failed_login_count=0, created_at=now, updated_at=now) for uid in ("owner", "admin")])
        await db.flush()
        db.add(Workspace(id="w", name="team", owner_user_id="owner", kind="team", created_at=now, updated_at=now))
        await db.flush()
        db.add_all([WorkspaceMember(workspace_id="w", user_id=uid, role=uid, status="active",
                                    created_at=now, updated_at=now) for uid in ("owner", "admin")])
    app = FastAPI()
    app.include_router(router)
    actor = {"user_id": "admin"}
    app.dependency_overrides[get_current_user] = lambda: dict(actor)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local-test",
                                 headers={"X-Workspace-Id": "w"}) as http:
        yield http, actor
    await close_engine()


async def owner_row():
    async with get_db_session() as db:
        member = await db.get(WorkspaceMember, ("w", "owner"))
        return member.role, member.status


@pytest.mark.parametrize("target", ["owner", "OWNER@example.test"])
async def test_an_admin_cannot_invite_the_owner(client, target):
    http, _ = client
    response = await http.post("/api/workspaces/w/invitations", json={"target": target, "role": "member"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "WORKSPACE_OWNER_IMMUTABLE"


async def test_accepting_an_invitation_never_demotes_the_owner(client):
    http, actor = client
    # An invitation to the owner from before such invitations were refused.
    from api import workspaces
    import hashlib
    from db.models.workspace import WorkspaceInvitation
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(WorkspaceInvitation(id="inv", workspace_id="w", target="owner", role="member",
                                   token_hash=hashlib.sha256(b"token").hexdigest(),
                                   expires_at=now + workspaces.timedelta(days=1), created_by="admin", created_at=now))
    actor["user_id"] = "owner"
    assert (await http.post("/api/workspaces/invitations/token/accept")).status_code == 200
    assert await owner_row() == ("owner", "active")
    actor["user_id"] = "admin"
    response = await http.delete("/api/workspaces/w/members/owner")
    assert response.status_code == 409 and response.json()["detail"]["code"] == "WORKSPACE_OWNER_IMMUTABLE"
    assert await owner_row() == ("owner", "active")


async def test_the_owner_cannot_be_removed_or_demoted_even_with_a_stale_member_role(client):
    http, _ = client
    async with get_db_session() as db:
        (await db.get(WorkspaceMember, ("w", "owner"))).role = "member"
    response = await http.patch("/api/workspaces/w/members/owner", json={"role": "admin"})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "WORKSPACE_OWNER_IMMUTABLE"
    response = await http.delete("/api/workspaces/w/members/owner")
    assert response.status_code == 409 and response.json()["detail"]["code"] == "WORKSPACE_OWNER_IMMUTABLE"
    assert await owner_row() == ("member", "active")
