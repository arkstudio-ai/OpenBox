"""Browser uploads: the PUT link cannot change a confirmed asset, and the storage quota holds."""
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from api import assets as asset_api
from auth import jwt, middleware
from cache.memory_cache import MemoryCache
from core.config import get_config
from db.base import get_db_session
from db.models.file_asset import FileAsset
from tests.unit.test_assistant_foundation import accounts, assistant_database  # noqa: F401


class Bucket:
    """OSS as /api/assets uses it: presigned PUTs, head, a copy that can refuse to overwrite, delete."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def presign_put(self, key, mime, expires_sec=0):
        return f"https://oss.test/{key}?put"

    def presign_get(self, key, expires_sec=0, download_name=None):
        return f"https://oss.test/{key}?get"

    def put(self, url: str, data: bytes):
        """What a browser holding the presigned URL can do, at any time before it expires."""
        self.objects[url.removeprefix("https://oss.test/").split("?")[0]] = data

    async def head(self, key):
        return {"size": len(self.objects[key]), "etag": "e"} if key in self.objects else None

    async def copy(self, src, dest, *, forbid_overwrite=False):
        if src not in self.objects or (forbid_overwrite and dest in self.objects):
            return None
        self.objects[dest] = self.objects[src]
        return await self.head(dest)

    async def delete(self, key):
        self.objects.pop(key, None)
        return True


@pytest.fixture
async def uploads(monkeypatch):
    owner, peer, workspace = await accounts()
    bucket = Bucket()
    monkeypatch.setattr(asset_api, "_oss_or_503", lambda: bucket)
    monkeypatch.setattr(jwt, "_secret", "asset-upload-only-test-signing-key")
    monkeypatch.setattr(middleware, "_auth_enabled", True)
    monkeypatch.setattr(middleware, "_cache", MemoryCache())
    app = FastAPI()
    app.include_router(asset_api.router)
    headers = {"Authorization": "Bearer " + jwt.create_access_token(owner, "user"), "X-Workspace-Id": workspace}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test",
                                 headers=headers) as api:
        yield SimpleNamespace(api=api, bucket=bucket, owner=owner, peer=peer, workspace=workspace)


async def _ready_file(world, user_id, size, *, transient=False):
    async with get_db_session() as db:
        db.add(FileAsset(id="asset_" + uuid4().hex, user_id=user_id, workspace_id=world.workspace,
            name="old.bin", oss_key=f"assets/{user_id}/{uuid4().hex}/old.bin", mime="application/octet-stream",
            size=size, status="ready", source="user", transient=transient, is_deleted=False,
            created_at=datetime.now(timezone.utc)))


async def test_the_upload_link_cannot_change_a_confirmed_asset(uploads):
    world = uploads
    ticket = (await world.api.post("/api/assets", json={"name": "notes.txt", "mime": "text/plain",
                                                         "size": 5})).json()
    world.bucket.put(ticket["putUrl"], b"hello")
    done = await world.api.post(f"/api/assets/{ticket['id']}/complete")
    assert done.status_code == 200 and done.json()["size"] == 5
    async with get_db_session() as db:
        key = (await db.get(FileAsset, ticket["id"])).oss_key
    assert world.bucket.objects == {key: b"hello"}

    # Six hours of validity remain: the same link writes again, then /complete is replayed.
    world.bucket.put(ticket["putUrl"], b"X" * 10_000)
    again = await world.api.post(f"/api/assets/{ticket['id']}/complete")
    assert again.status_code == 200 and again.json()["size"] == 5
    assert (await world.api.get(f"/api/assets/{ticket['id']}/url")).json()["size"] == 5
    assert world.bucket.objects == {key: b"hello"}

    world.bucket.put(ticket["putUrl"], b"X" * 10_000)
    assert (await world.api.delete(f"/api/assets/{ticket['id']}")).json() == {"ok": True}
    assert world.bucket.objects == {}


async def test_storage_quota_counts_the_stored_object_not_the_declared_size(uploads, monkeypatch):
    world = uploads
    monkeypatch.setattr(get_config(), "oss_user_quota_bytes", 1000)
    await _ready_file(world, world.owner, 600)
    # Neither a workspace peer's file nor a desktop screenshot is the uploader's to delete.
    await _ready_file(world, world.peer, 900)
    await _ready_file(world, world.owner, 900, transient=True)

    early = await world.api.post("/api/assets", json={"name": "big.bin", "size": 500})
    assert early.status_code == 413
    assert early.json()["detail"] | {"message": ""} == {"code": "STORAGE_QUOTA_EXCEEDED", "used": 600,
                                                        "limit": 1000, "message": ""}

    ticket = (await world.api.post("/api/assets", json={"name": "small.bin", "size": 10})).json()
    world.bucket.put(ticket["putUrl"], b"Y" * 500)
    refused = await world.api.post(f"/api/assets/{ticket['id']}/complete")
    assert refused.status_code == 413 and refused.json()["detail"]["code"] == "STORAGE_QUOTA_EXCEEDED"
    assert (await world.api.get(f"/api/assets/{ticket['id']}/url")).status_code == 404
    assert world.bucket.objects == {}
    assert (await world.api.get("/api/assets/usage")).json() == {"used": 600, "count": 1, "quota": 1000}

    fits = (await world.api.post("/api/assets", json={"name": "fits.bin", "size": 400})).json()
    world.bucket.put(fits["putUrl"], b"Z" * 400)
    assert (await world.api.post(f"/api/assets/{fits['id']}/complete")).status_code == 200
    assert (await world.api.get("/api/assets/usage")).json() == {"used": 1000, "count": 2, "quota": 1000}
