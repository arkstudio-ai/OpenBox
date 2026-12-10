"""Browser uploads: the PUT link cannot change a confirmed asset, the storage quota holds,
few links are open at once, and what expired links leave behind is swept daily."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
from sqlalchemy import select, update
from ulid import ULID

from api import assets as asset_api
from auth import jwt, middleware
from cache.memory_cache import MemoryCache
from core.config import get_config
from cron import internal_tasks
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

    async def delete_objects(self, keys, *, internal=False):
        for key in keys:
            self.objects.pop(key, None)
        return len(keys)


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


async def test_one_person_holds_at_most_fifty_open_upload_links_in_a_workspace(uploads):
    world = uploads

    async def open_upload(**headers):
        return await world.api.post("/api/assets", json={"name": "a.bin", "size": 1}, headers=headers)

    tickets = [(await open_upload()).json() for _ in range(45)]
    # Opened at once, the last five slots go to five of ten requests.
    burst = await asyncio.gather(*(open_upload() for _ in range(10)))
    assert sorted(response.status_code for response in burst) == [200] * 5 + [429] * 5
    refused = next(response for response in burst if response.status_code == 429)
    assert refused.headers["X-Error-Code"] == "CONCURRENT_UPLOAD_QUOTA_EXCEEDED"
    assert refused.json()["detail"] | {"message": ""} == {
        "code": "CONCURRENT_UPLOAD_QUOTA_EXCEEDED", "used": 50, "limit": 50, "message": ""}

    # A confirmed upload frees its slot, and so does one whose link has expired.
    world.bucket.put(tickets[0]["putUrl"], b"x")
    assert (await world.api.post(f"/api/assets/{tickets[0]['id']}/complete")).status_code == 200
    assert (await open_upload()).status_code == 200
    assert (await open_upload()).status_code == 429
    async with get_db_session() as db:
        await db.execute(update(FileAsset).where(FileAsset.id == tickets[1]["id"]).values(
            created_at=datetime.now(timezone.utc) - timedelta(hours=7)))
    assert (await open_upload()).status_code == 200

    # A workspace peer has slots of their own.
    peer = "Bearer " + jwt.create_access_token(world.peer, "user")
    assert (await open_upload(Authorization=peer)).status_code == 200


async def _upload_row(world, hours_ago: float, *, status="pending", source="user", is_deleted=False):
    """An asset row and its two keys, created ``hours_ago`` (its id says so too)."""
    created_at = datetime.now(timezone.utc) - timedelta(hours=hours_ago)
    asset_id = f"asset_{ULID.from_datetime(created_at)}"
    folder = f"assets/{world.owner}/{asset_id}"
    async with get_db_session() as db:
        db.add(FileAsset(id=asset_id, user_id=world.owner, workspace_id=world.workspace, name="f.bin",
                         oss_key=f"{folder}/f.bin", mime="application/octet-stream", size=1, status=status,
                         source=source, is_deleted=is_deleted, created_at=created_at))
    return SimpleNamespace(id=asset_id, key=f"{folder}/f.bin", upload=f"{folder}/upload/f.bin")


async def test_the_daily_sweep_clears_what_expired_upload_links_left(uploads, monkeypatch):
    world = uploads
    objects = world.bucket.objects
    monkeypatch.setattr("core.oss.get_oss", lambda: world.bucket)
    # Thirteen hours old: the six-hour link expired seven hours ago.
    abandoned = await _upload_row(world, 13)
    objects[abandoned.upload] = b"never confirmed"
    legacy = await _upload_row(world, 13)  # uploaded before upload keys existed
    objects[legacy.key] = b"never confirmed"
    confirmed = await _upload_row(world, 13, status="ready")
    objects[confirmed.key], objects[confirmed.upload] = b"kept", b"written after /complete"
    removed = await _upload_row(world, 13, status="ready", is_deleted=True)
    objects[removed.upload] = b"written after delete"
    agent = await _upload_row(world, 13, source="agent")
    objects[agent.key] = b"the agent's"
    # Still open, and expired too recently for a PUT started just before to have finished.
    open_ = await _upload_row(world, 1)
    objects[open_.upload] = b"uploading"
    recent = await _upload_row(world, 8)
    objects[recent.upload] = b"maybe still uploading"

    monkeypatch.setattr(internal_tasks, "_tasks", {})
    monkeypatch.setattr(internal_tasks, "_not_before", {})
    internal_tasks.register_builtin_tasks()
    sweep = internal_tasks._tasks["asset_upload_sweep"]
    assert sweep.interval_sec == 24 * 60 * 60
    monkeypatch.setattr(internal_tasks, "_tasks", {sweep.name: sweep})
    await internal_tasks.tick()

    assert set(objects) == {confirmed.key, agent.key, open_.upload, recent.upload}
    async with get_db_session() as db:
        rows = {row.id: row for row in await db.scalars(select(FileAsset))}
        state ={key: (rows[item.id].status, rows[item.id].is_deleted) for key, item in {
            "abandoned": abandoned, "legacy": legacy, "confirmed": confirmed, "agent": agent,
            "open": open_, "recent": recent}.items()}
    assert state == {"abandoned": ("pending", True), "legacy": ("pending", True), "confirmed": ("ready", False),
                     "agent": ("pending", False), "open": ("pending", False), "recent": ("pending", False)}

    # A PUT that finished after the sweep is caught a day later, when the
    # still-pending uploads have expired too.
    from assets.uploads import sweep_expired_uploads
    objects[confirmed.upload] = b"a slow PUT finished"
    await sweep_expired_uploads(world.bucket, now=datetime.now(timezone.utc) + timedelta(days=1))
    assert set(objects) == {confirmed.key, agent.key}
    async with get_db_session() as db:
        assert (await db.get(FileAsset, open_.id)).is_deleted and (await db.get(FileAsset, recent.id)).is_deleted
