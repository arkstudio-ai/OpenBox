"""Verify delivery bytes and workspace-scoped removal through the public API."""
import hashlib
import io
import json
import shutil
import subprocess
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image, ImageChops
from pypdf import PdfReader

from api.assets import router
from auth.middleware import get_current_user, get_optional_current_user
from db.base import get_db_session
from db.models.billing import PaymentOrder
from db.models.file_asset import FileAsset
from session.session import create_session
from tests.unit.test_admin_resellers import account
from image.tools import generate as image_gen, to_pdf as image_to_pdf
from video import jobs as video_jobs
from tool.framework.tool import ToolContext


class Oss:
    host = "fixture.test"
    bucket = "fixture"

    def __init__(self):
        self.objects = {}

    async def upload(self, key, mime, data):
        self.objects[key] = data
        return len(data)

    async def get_object(self, key, **kwargs):
        return self.objects[key]

    async def head(self, key):
        return {"size": len(self.objects[key])} if key in self.objects else None

    async def get_object_chunks(self, key):
        yield self.objects[key]

    async def put_object_file(self, key, path, *, content_type):
        return await self.upload(key, content_type, path.read_bytes())

    async def head(self, key):
        value = self.objects.get(key)
        if value is not None:
            return {"size": len(value), "etag": hashlib.md5(value, usedforsecurity=False).hexdigest()}

    async def copy(self, source, target):
        self.objects[target] = self.objects[source]
        return {"size": len(self.objects[target])}

    async def delete(self, key):
        self.objects.pop(key, None)
        return True

    def presign_get(self, key, **_options):
        return f"https://{self.host}/{key}"


@pytest.fixture
def oss(monkeypatch):
    fake = Oss()
    monkeypatch.setattr("core.oss.get_oss", lambda: fake)
    monkeypatch.setattr("api.assets._oss_or_503", lambda: fake)
    monkeypatch.setattr("api.assets._updated", lambda row: None)
    async def upload(_oss, key, mime, data):
        return await fake.upload(key, mime, data)

    monkeypatch.setattr(image_gen, "_upload_bytes", upload)
    monkeypatch.setattr("image.assets.upload_bytes", upload)
    monkeypatch.setattr(image_to_pdf, "_upload", lambda _oss, key, data: fake.upload(key, "application/pdf", data))

    async def download(_oss, row, *, key=None):
        return await fake.get_object(key or row.oss_key)

    async def save_part(*_args, **_kwargs):
        pass

    monkeypatch.setattr(image_to_pdf, "_download", download)
    monkeypatch.setattr("session.session.save_part", save_part)
    return fake


async def context(user, entry=None):
    session = await create_session(user_id=user["id"], title="Delivery", light_entry=entry)
    return ToolContext(user_id=user["id"], workspace_id=user["default_workspace_id"],
                       session_id=session.id, message_id="delivery", part_id="tool")


def client_for(user):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: {"user_id": user["id"]}
    app.dependency_overrides[get_optional_current_user] = lambda: {"user_id": user["id"]}
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture.test")


async def record_payment(user, *, status="paid"):
    at = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(PaymentOrder(id=uuid4().hex, workspace_id=user["default_workspace_id"], user_id=user["id"],
                            request_key=uuid4().hex, provider="fixture", amount_fen=49_900,
                            credits=Decimal(52_500), currency="CNY", status=status, kind="subscription",
                            created_at=at, paid_at=at if status == "paid" else None))


async def asset(asset_id):
    async with get_db_session() as db:
        return await db.get(FileAsset, asset_id)


def picture():
    data = io.BytesIO()
    Image.new("RGB", (480, 640), (117, 96, 193)).save(data, format="PNG")
    return data.getvalue()


def assert_image_mark(marked, original):
    assert marked.size == original.size
    difference = ImageChops.difference(marked.convert("RGB"), original.convert("RGB")).getbbox()
    assert difference and difference[0] > original.width // 2 and difference[1] > original.height // 2


async def assert_preview_only(client, row):
    path = f"/api/assets/{row.id}"
    response = await client.get(f"{path}/url")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["url"].endswith(row.oss_key) and data["watermarked"] and not data["canRemoveWatermark"]
    assert row.watermark["original_key"] not in response.text
    direct = await client.get(f"{path}/download")
    assert direct.status_code == 307 and direct.headers["location"] == data["url"]
    listed = await client.get("/api/assets")
    assert row.watermark["original_key"] not in listed.text
    assert any(item["id"] == row.id and item["url"] == data["url"] for item in listed.json()["items"])
    denied = await client.post(f"{path}/remove-watermark")
    assert denied.status_code == 403 and denied.json()["detail"]["code"] == "WATERMARK_PAYMENT_REQUIRED"
    return data["url"]


@pytest.mark.parametrize("entry", ["poster", "menu"])
async def test_trial_poster_and_menu_are_published_with_bossip_mark(oss, entry):
    user = await account()
    await record_payment(user, status="pending")
    ctx = await context(user, entry)
    original = picture()
    result = await image_gen._store_output(ctx, oss, original, "png", f"item-{entry}", entry, "generate", 0, 1)
    row = await asset(result.asset_id)
    assert oss.objects[row.watermark["original_key"]] == original
    assert_image_mark(Image.open(io.BytesIO(oss.objects[row.oss_key])), Image.open(io.BytesIO(original)))
    async with client_for(user) as client:
        old_url = await assert_preview_only(client, row)
        marked_bytes = oss.objects[row.oss_key]
        await record_payment(user)
        assert (await client.get(f"/api/assets/{row.id}/url")).json()["canRemoveWatermark"]
        for _ in range(2):
            restored = await client.post(f"/api/assets/{row.id}/remove-watermark")
            assert restored.status_code == 200, restored.text
            assert restored.json()["url"] != old_url
        assert oss.objects[(await asset(row.id)).oss_key] == original
        assert oss.objects[row.oss_key] == marked_bytes
    outsider = await account()
    await record_payment(outsider)
    async with client_for(outsider) as client:
        assert (await client.post(f"/api/assets/{row.id}/remove-watermark")).status_code == 404
    clean = await image_gen._store_output(ctx, oss, original, "png", "paid", entry, "generate", 0, 1)
    clean_row = await asset(clean.asset_id)
    assert clean_row.watermark is None and oss.objects[clean_row.oss_key] == original


async def test_remove_watermark_recovers_a_copy_with_a_lost_response(oss, monkeypatch):
    user = await account()
    ctx = await context(user, "poster")
    original = picture()
    result = await image_gen._store_output(ctx, oss, original, "png", "poster", "poster", "generate", 1, 1)
    row = await asset(result.asset_id)
    await record_payment(user)
    copy = oss.copy

    async def copy_without_ack(source, target):
        await copy(source, target)
        return None

    monkeypatch.setattr(oss, "copy", copy_without_ack)
    async with client_for(user) as client:
        response = await client.post(f"/api/assets/{row.id}/remove-watermark")
        assert response.status_code == 200
        assert row.watermark["original_key"] not in response.text
    assert oss.objects[(await asset(row.id)).oss_key] == original


async def test_trial_menu_pdf_keeps_a_clean_print_master(oss):
    user = await account()
    ctx = await context(user, "menu")
    original = picture()
    image = await image_gen._store_output(ctx, oss, original, "png", "menu", "menu", "generate", 0, 1)
    exported = await image_to_pdf.execute(image_to_pdf.ImageToPdfArgs(asset_id=image.asset_id, paper="a4"), ctx)
    assert not exported.metadata.get("error"), exported.output
    row = await asset(exported.metadata["asset_id"])
    clean_image = PdfReader(io.BytesIO(oss.objects[row.watermark["original_key"]])).pages[0].images[0].image
    marked_image = PdfReader(io.BytesIO(oss.objects[row.oss_key])).pages[0].images[0].image
    assert all(low == high for low, high in clean_image.convert("RGB").getextrema())
    assert_image_mark(marked_image, clean_image)
    async with client_for(user) as client:
        await assert_preview_only(client, row)
        await record_payment(user)
        result = await client.post(f"/api/assets/{row.id}/remove-watermark")
        assert result.status_code == 200
    restored = await asset(row.id)
    assert oss.objects[restored.oss_key] == oss.objects[row.watermark["original_key"]]


async def test_api_key_images_and_pdfs_publish_the_original(oss):
    from db.models.session import Session

    user = await account()
    ctx = await context(user, "menu")
    async with get_db_session() as db:
        (await db.get(Session, ctx.session_id)).api_key_id = "fixture-key"
    original = picture()
    image = await image_gen._store_output(ctx, oss, original, "png", "menu", "menu", "generate", 0, 1)
    row = await asset(image.asset_id)
    assert row.watermark is None and oss.objects[row.oss_key] == original
    exported = await image_to_pdf.execute(image_to_pdf.ImageToPdfArgs(asset_id=image.asset_id, paper="a4"), ctx)
    assert not exported.metadata.get("error"), exported.output
    assert (await asset(exported.metadata["asset_id"])).watermark is None
    assert all(not key.startswith("delivery-originals/") for key in oss.objects)


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="FFmpeg is required for delivery encoding")
async def test_trial_video_publishes_marked_bytes_before_exposing_asset(oss, monkeypatch, tmp_path: Path):
    user = await account()
    ctx = await context(user, "video")
    raw = tmp_path / "fixture.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=blue:s=320x240:d=1",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(raw)], check=True, capture_output=True)
    content = raw.read_bytes()
    seen = []

    async def transfer(_url, fake, key, _limit):
        seen.append(key)
        return await fake.upload(key, "video/mp4", content)

    async def settle(*_args, **_kwargs):
        pass

    monkeypatch.setattr(video_jobs, "copy_provider_video_to_oss", transfer)
    monkeypatch.setattr("billing.media.settle_generation", settle)
    for paid in (False, True):
        if paid:
            await record_payment(user)
        job, reserved, _ = await video_jobs.create_pending_job(
            ctx=ctx, kind="segment", idempotency_key=uuid4().hex, model="fixture", prompt=None,
            request_data={}, filename="generated.mp4", request_hash=uuid4().hex,
        )
        await video_jobs.update_job(job.id, status="queued")
        result = await video_jobs.finalize_segment(
            job, {"video_url": "https://fixture.test/raw"}, ctx, SimpleNamespace(max_provider_output_bytes=1_000_000),
        )
        assert result.status == "completed", result.error
        row = await asset(reserved.id)
        assert row.status == "ready" and row.size == len(oss.objects[row.oss_key])
        if paid:
            assert row.watermark is None and seen[-1] == row.oss_key
            assert oss.objects[row.oss_key] == content
        else:
            assert seen[-1] == row.watermark["original_key"] and oss.objects[seen[-1]] == content
            preview = tmp_path / "preview.mp4"
            preview.write_bytes(oss.objects[row.oss_key])
            decoded = tmp_path / "frame.png"
            subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(preview), "-frames:v", "1", str(decoded)],
                           check=True, capture_output=True)
            frame = Image.open(decoded).convert("RGB")
            bright = frame.crop((200, 150, 320, 240)).convert("L").point(lambda pixel: 255 if pixel > 200 else 0)
            assert bright.getbbox() is not None
            async with client_for(user) as client:
                await assert_preview_only(client, row)


@pytest.mark.parametrize("reserved_before_fix", [False, True])
async def test_api_key_deliverables_skip_watermark_publication(oss, monkeypatch, reserved_before_fix):
    from api.v1.ids import internal_id
    from assets.watermark import delivery_link
    from sqlalchemy import select
    from db.models.billing import UsageEvent
    from db.models.video_job import VideoJob
    from tests.unit.test_v1_routes import client as partner_client, key_identity
    from tests.unit.test_video_compose import FakeIms, _timeline
    from video.tools import compose as video_compose
    from video.tools.receipts import tool_job_lines

    oss.host = "fixture.oss-cn-hangzhou.aliyuncs.com"
    user = await account()
    workspace = user["default_workspace_id"]
    async with partner_client(key_identity(user["id"], workspace)) as partner:
        made = await partner.post("/sessions", json={"title": "API key delivery"})
        assert made.status_code == 201, made.text
        public_session = made.json()["id"]
        ctx = ToolContext(user_id=user["id"], workspace_id=workspace,
                          session_id=internal_id(public_session, "session"), message_id="delivery", part_id="tool")

        monkeypatch.setenv("BILLING_MODE", "shadow")
        publisher = AsyncMock(side_effect=AssertionError("Partner assets must publish directly"))
        monkeypatch.setattr("assets.watermark.publish_video", publisher)
        monkeypatch.setattr(video_jobs, "attach_completed", AsyncMock(return_value=False))
        monkeypatch.setattr(video_jobs, "try_materialize", AsyncMock(return_value=None))

        async def transfer(_url, store, key, _limit):
            return await store.upload(key, "video/mp4", b"generated provider bytes")

        monkeypatch.setattr(video_jobs, "copy_provider_video_to_oss", transfer)
        segment, reservation, _ = await video_jobs.create_pending_job(
            ctx=ctx, kind="segment", idempotency_key=uuid4().hex, model="wan3.0-video", prompt=None,
            request_data={"duration": 5, "resolution": "720p"}, filename="generated.mp4", request_hash=uuid4().hex,
        )
        assert reservation.watermark is None
        if reserved_before_fix:
            async with get_db_session() as db:
                row = await db.get(FileAsset, reservation.id)
                row.watermark = delivery_link(workspace, row.id, row.oss_key)
        await video_jobs.update_job(segment.id, status="queued")
        done = await video_jobs.finalize_segment(segment, {"video_url": "https://fixture.test/raw"}, ctx,
                                                       SimpleNamespace(max_provider_output_bytes=1_000_000))
        generated = await asset(reservation.id)
        assert done.status == "completed" and generated.status == "ready"
        assert generated.watermark is None and oss.objects[generated.oss_key] == b"generated provider bytes"

        ims = FakeIms()
        monkeypatch.setattr(video_compose.ims_client, "submit_media_producing_job", ims.submit)
        monkeypatch.setattr(video_compose.ims_client, "get_media_producing_job", ims.get)
        submit = await video_compose.execute_compose(video_compose.VideoComposeArgs(
            action="submit", idempotency_key=uuid4().hex, timeline=_timeline(generated.id),
        ), ctx)
        assert submit.metadata.get("job_id"), submit.output
        async with get_db_session() as db:
            composed = await db.get(VideoJob, submit.metadata["job_id"])
            reserved = await db.get(FileAsset, composed.output_asset_id)
            assert reserved.watermark is None
            assert json.loads(ims.submits[0]["output_media_config"])["MediaURL"].endswith(reserved.oss_key)
            output_key = reserved.oss_key
            if reserved_before_fix:
                reserved.watermark = delivery_link(workspace, reserved.id, reserved.oss_key)
                output_key = reserved.watermark["original_key"]
        await oss.upload(output_key, "video/mp4", b"composed provider bytes")
        ims.finish(composed.provider_task_id)
        delivered = await video_compose.execute_compose(video_compose.VideoComposeArgs(
            action="wait", job_id=composed.id,
        ), ctx)
        output = await asset(composed.output_asset_id)
        assert output.status == "ready" and output.watermark is None
        assert oss.objects[output.oss_key] == b"composed provider bytes"
        if reserved_before_fix:
            assert output_key not in oss.objects
        publisher.assert_not_awaited()

        async with get_db_session() as db:
            assert await db.scalar(select(PaymentOrder.id).where(PaymentOrder.workspace_id == workspace)) is None
            generation, composition = [await db.scalar(select(UsageEvent).where(UsageEvent.idempotency_key == key))
                                       for key in (f"generate:{segment.id}", f"compose:{composed.id}")]
        usage = (await partner.get("/usage", params={"session_id": public_session})).json()["items"]
        reported = {entry["id"]: entry["credits"] for entry in usage}
        assert generation.credits_per_cny == composition.credits_per_cny == 300
        generate_lines = await tool_job_lines(done, ctx, generated)
        assert f"credits={reported[generation.id]}" in generate_lines
        assert f"credits={reported[composition.id]}" in delivered.output.splitlines()


async def test_video_and_image_share_watermark_pixel_bounds(tmp_path):
    from assets.watermark import _encode_video, mark_image

    dimensions = (320, 240)
    source = Image.new("RGB", dimensions, (200, 200, 200))
    frame = tmp_path / "plain.png"
    source.save(frame)
    encoded, marked, decoded = (tmp_path / name for name in ("plain.mp4", "marked.mp4", "marked.png"))
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(frame), "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    str(encoded)], check=True, capture_output=True)
    await _encode_video(encoded, marked)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(marked), "-frames:v", "1", str(decoded)],
                   check=True, capture_output=True)
    with Image.open(decoded) as video, Image.open(io.BytesIO(mark_image(frame.read_bytes(), "image/png"))) as image:
        assert video.size == image.size == dimensions
        boxes = [value.convert("L").point(lambda level: 255 if level < 145 else 0).getbbox() for value in (video, image)]
    assert all(boxes)
    assert max(abs(video_edge - image_edge) for video_edge, image_edge in zip(*boxes)) <= 2


async def test_bundled_watermark_font_is_required_for_image_and_video(monkeypatch, tmp_path):
    from assets import watermark

    buffer = io.BytesIO()
    Image.new("RGB", (100, 100)).save(buffer, format="PNG")
    monkeypatch.setattr(watermark, "_WATERMARK_FONT", tmp_path / "unavailable.ttf")
    message = "Cannot load delivery watermark font: unavailable.ttf"
    with pytest.raises(watermark.WatermarkFontUnavailable, match=message):
        watermark.mark_image(buffer.getvalue(), "image/png")
    with pytest.raises(watermark.WatermarkFontUnavailable, match=message):
        await watermark._encode_video(tmp_path / "input.mp4", tmp_path / "output.mp4")


def test_delivery_label_contains_exact_text_and_the_font_draws_both_chinese_glyphs():
    from PIL import ImageFont

    from assets.watermark import _WATERMARK_FONT, _WATERMARK_LABEL

    assert _WATERMARK_LABEL == "bossip-AI创作"
    with _WATERMARK_FONT.open("rb") as file:
        font = ImageFont.truetype(file, size=32)
    missing = bytes(font.getmask("\U0010ffff"))
    chinese_masks = [bytes(font.getmask(char)) for char in "创作"]
    assert all(any(mask) and mask != missing for mask in chinese_masks)
    assert chinese_masks[0] != chinese_masks[1]


async def test_a_watermarked_transfer_marks_ready_only_the_object_it_published():
    """A delivery re-keyed or deleted while the marked copy was published keeps its own state."""
    ids = {}
    async with get_db_session() as db:
        for name, key, deleted in (("same", "videos/marked.mp4", False), ("rekeyed", "videos/clean.mp4", False),
                                   ("deleted", "videos/marked.mp4", True)):
            row = FileAsset(id=uuid4().hex, user_id="u1", workspace_id="w1", name=f"{name}.mp4", oss_key=key,
                            mime="video/mp4", size=0, source="generated", status="pending", is_deleted=deleted,
                            created_at=datetime.now(timezone.utc))
            db.add(row)
            ids[name] = row.id
    for asset_id in ids.values():
        await video_jobs.mark_asset(asset_id, status="ready", size=5, expected_key="videos/marked.mp4")
    async with get_db_session() as db:
        rows = {name: await db.get(FileAsset, asset_id) for name, asset_id in ids.items()}
    assert (rows["same"].status, rows["same"].size) == ("ready", 5)
    assert rows["rekeyed"].status == rows["deleted"].status == "pending"
