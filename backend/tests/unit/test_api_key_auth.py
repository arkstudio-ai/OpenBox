"""API keys: issuance, hashing, the middleware branch, and the workspace binding."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials

from auth import api_key as keys
from auth import middleware, workspace as workspace_dep
from db.base import get_db_session
from db.models.user import User
from db.models.workspace import Workspace, WorkspaceMember


async def seed_scope(*, member: bool = True, active: bool = True) -> tuple[str, str]:
    """A user with a workspace they own; returns ``(user_id, workspace_id)``."""
    uid, wid = f"u-{uuid4().hex[:10]}", f"w-{uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(User(id=uid, username=uid, role="user", is_active=active, failed_login_count=0,
                    created_at=now, updated_at=now))
        await db.flush()
        db.add(Workspace(id=wid, name="ws", owner_user_id=uid, created_at=now, updated_at=now))
        await db.flush()
        if member:
            db.add(WorkspaceMember(workspace_id=wid, user_id=uid, role="owner", status="active",
                                   created_at=now, updated_at=now))
        await db.flush()
        user = await db.get(User, uid)
        user.default_workspace_id = wid
    return uid, wid


def test_secret_shape_and_hash_are_stable():
    secret = keys.generate_secret()
    assert secret.startswith("obx_sk_")
    assert len(secret) > 40
    assert keys.hash_secret(secret) == keys.hash_secret(secret)
    assert keys.hash_secret(secret) != keys.hash_secret(keys.generate_secret())
    assert keys.key_prefix_of(secret) == secret[:15]
    assert keys.is_api_key(secret) and not keys.is_api_key("eyJhbGciOi")


def test_policy_keeps_only_enforced_limits_and_scopes_are_validated():
    # Rows issued earlier carry permission/question/allowed_tools that nothing
    # enforced; reads no longer pass them on, and issuance refuses them.
    stored = {"permission": "auto_allow", "question": "auto_reject", "interaction_timeout_s": 300,
              "allowed_tools": [], "max_concurrent_sessions": None}
    assert keys.normalize_policy(stored) == {"interaction_timeout_s": 300, "max_concurrent_sessions": 5}
    with pytest.raises(ValueError, match="allowed_tools"):
        keys.validate_policy({"allowed_tools": ["bash"]})
    assert keys.validate_scopes(["files:read", "sessions:read", "files:read"]) == ["files:read", "sessions:read"]
    with pytest.raises(ValueError):
        keys.validate_scopes(["admin:*"])


async def test_issue_then_authenticate_returns_member_identity():
    uid, wid = await seed_scope()
    row, secret = await keys.issue_key(user_id=uid, workspace_id=wid, name="test",
                                       scopes=["sessions:read"], policy={"max_concurrent_sessions": 2},
                                       rate_limit="10/minute")
    assert row.key_hash == keys.hash_secret(secret)
    identity = await keys.authenticate(secret)
    assert identity == {
        "user_id": uid, "role": "user", "workspace_id": wid, "workspace_role": "owner",
        "auth_kind": "api_key", "api_key_id": row.id, "scopes": ["sessions:read"],
        "policy": {**keys.DEFAULT_POLICY, "max_concurrent_sessions": 2}, "rate_limit": "10/minute",
    }
    async with get_db_session() as db:
        from db.models.api_key import ApiKey
        stored = await db.get(ApiKey, row.id)
    assert stored.last_used_at is not None
    assert await keys.authenticate("obx_sk_" + "x" * 43) is None
    assert await keys.authenticate("not-a-key") is None


async def test_issue_refuses_non_members():
    uid, wid = await seed_scope(member=False)
    with pytest.raises(LookupError):
        await keys.issue_key(user_id=uid, workspace_id=wid, name="x")


async def test_issue_refuses_policy_keys_nothing_enforces():
    uid, wid = await seed_scope()
    with pytest.raises(ValueError, match="permission"):
        await keys.issue_key(user_id=uid, workspace_id=wid, name="p", policy={"permission": "auto_allow"})


async def test_revoked_expired_and_inactive_keys_fail_closed():
    uid, wid = await seed_scope()
    row, secret = await keys.issue_key(user_id=uid, workspace_id=wid, name="r")
    assert await keys.revoke_key(row.id) is True
    assert await keys.revoke_key(row.id) is False
    assert await keys.authenticate(secret) is None

    _, expired = await keys.issue_key(user_id=uid, workspace_id=wid, name="e",
                                      expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert await keys.authenticate(expired) is None

    _, live = await keys.issue_key(user_id=uid, workspace_id=wid, name="l",
                                   expires_at=datetime.now(timezone.utc) + timedelta(days=1))
    assert (await keys.authenticate(live))["api_key_id"]

    async with get_db_session() as db:
        user = await db.get(User, uid)
        user.is_active = False
    assert await keys.authenticate(live) is None


async def test_membership_loss_revokes_the_key_in_effect():
    uid, wid = await seed_scope()
    _, secret = await keys.issue_key(user_id=uid, workspace_id=wid, name="m")
    async with get_db_session() as db:
        member = await db.get(WorkspaceMember, (wid, uid))
        member.status = "removed"
    assert await keys.authenticate(secret) is None


def _request_to(*, v1: bool) -> SimpleNamespace:
    app = SimpleNamespace(state=SimpleNamespace())
    if v1:
        middleware.accept_api_keys(app)
    return SimpleNamespace(app=app)


async def test_middleware_routes_obx_prefix_to_key_auth(monkeypatch):
    monkeypatch.setattr(middleware, "_auth_enabled", True)
    uid, wid = await seed_scope()
    row, secret = await keys.issue_key(user_id=uid, workspace_id=wid, name="mw")
    creds = HTTPAuthorizationCredentials(scheme="Bearer", credentials=secret)
    identity = await middleware.get_optional_current_user(_request_to(v1=True), creds)
    assert identity["auth_kind"] == "api_key" and identity["api_key_id"] == row.id

    bad = HTTPAuthorizationCredentials(scheme="Bearer", credentials="obx_sk_nope")
    with pytest.raises(HTTPException) as exc:
        await middleware.get_optional_current_user(_request_to(v1=True), bad)
    assert exc.value.status_code == 401
    with pytest.raises(HTTPException) as exc:
        await middleware.get_optional_current_user(_request_to(v1=False), creds)
    assert exc.value.status_code == 401


async def test_a_key_is_a_credential_only_on_v1(monkeypatch):
    """Scopes, the workspace binding and the rate limit live in the /v1 layer.

    A files:read key used to list, delete and answer through every /api route
    and to mint WebSocket tickets. The web surface now refuses keys outright.
    """
    import httpx
    from api.v1 import files as files_api
    from main import create_app
    from session import session as session_mod

    monkeypatch.setattr(middleware, "_auth_enabled", True)
    monkeypatch.setattr(files_api, "_oss_or_503", lambda: SimpleNamespace())
    uid, wid = await seed_scope()
    _, secret = await keys.issue_key(user_id=uid, workspace_id=wid, name="partner", scopes=["files:read"])
    chat = await session_mod.create_session(model="m", agent="build", title="t", user_id=uid, workspace_id=wid)
    headers = {"Authorization": f"Bearer {secret}"}
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        for method, path in (("GET", "/api/agent/session"), ("DELETE", f"/api/agent/session/{chat.id}"),
                             ("GET", "/api/agent/question"), ("GET", "/api/workspaces")):
            refused = await client.request(method, path, headers=headers)
            assert refused.status_code == 401, (method, path, refused.text)
        # The same key keeps working on /v1, where its scope is enforced.
        missing = await client.get("/v1/files/fil_absent/content", headers=headers)
        assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"
        unscoped = await client.get("/v1/sessions", headers=headers)
        assert unscoped.status_code == 403 and unscoped.json()["error"]["code"] == "SCOPE_REQUIRED"
    async with get_db_session() as db:
        from db.models.session import Session as SessionRow
        assert (await db.get(SessionRow, chat.id)).is_deleted is False


async def test_workspace_dependency_ignores_header_for_keys():
    uid, wid = await seed_scope()
    row, secret = await keys.issue_key(user_id=uid, workspace_id=wid, name="ws")
    identity = await keys.authenticate(secret)
    request = SimpleNamespace(headers={"X-Workspace-Id": "someone-elses"}, state=SimpleNamespace())
    resolved = await workspace_dep.get_workspace(request, identity)
    assert resolved == {"id": wid, "role": "owner"}
    assert identity["workspace_id"] == wid
