"""Frame/audio boundaries and the local, immutable motion delivery path."""
import asyncio
from array import array
from datetime import datetime, timezone
from shutil import which
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from agent.driver import LeaseLostError
from core.oss import OssError
from db import base
from db.base import get_db_session
from db.models.file_asset import MOTION_CLIP_ID_PREFIX, MOTION_VOICE_REFERENCE_ID_PREFIX, FileAsset
from light import motion_assembly as assembly
from light.mode import LightError
from session.session import create_session
from tests.unit.test_v1_routes import seed_scope
from tool.tool import ToolContext


class Objects:
    def __init__(self):
        self.files = {}
        self.reads = []
        self.writes = []
        self.fail_after_put = False

    async def get_object_chunks(self, key, *, internal):
        assert internal
        self.reads.append(key)
        yield self.files[key]

    async def head(self, key):
        return {"size": len(self.files[key])} if key in self.files else None

    async def put_object_file(self, key, path, *, content_type, forbid_overwrite, internal):
        assert (content_type, forbid_overwrite, internal) == ("video/mp4", True, True)
        assert key not in self.files
        self.writes.append(key)
        self.files[key] = path.read_bytes()
        if self.fail_after_put:
            self.fail_after_put = False
            raise OssError(0, "Lost response", "", "fixture")


@pytest.fixture
async def isolated_db(tmp_path):
    previous = base._engine, base._session_factory
    db = base.init_engine(f"sqlite+aiosqlite:///{tmp_path / 'assembly.sqlite3'}")
    try:
        async with db.begin() as conn:
            await conn.run_sync(base.Base.metadata.create_all)
        yield
    finally:
        await base.close_engine()
        base._engine, base._session_factory = previous


@pytest.fixture
async def motion(monkeypatch, isolated_db):
    user_id, workspace_id = await seed_scope()
    session = await create_session(user_id=user_id, workspace_id=workspace_id)
    ctx = ToolContext(session_id=session.id, user_id=user_id, workspace_id=workspace_id)
    oss = Objects()
    monkeypatch.setattr(assembly, "get_oss", lambda: oss)

    async def add(data: bytes, *, session_id=None, status="ready", prefix=""):
        asset_id = prefix + uuid4().hex
        key = f"source/{asset_id}.mp4"
        async with get_db_session() as db:
            db.add(FileAsset(id=asset_id, user_id=user_id, workspace_id=workspace_id,
                             session_id=session_id or session.id, oss_key=key, name="take.mp4", mime="video/mp4",
                             size=len(data), status=status, created_at=datetime.now(timezone.utc)))
        oss.files[key] = data
        return asset_id

    return ctx, oss, add


async def _clip(path, color, fps, frequency, delay=0, duration=15):
    sound = ["-an"]
    if frequency:
        sound = ["-itsoffset", str(delay), "-f", "lavfi", "-i", f"sine=frequency={frequency}:sample_rate=44100", "-c:a", "aac"]
    await assembly._exec(
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"color={color}:size=160x90:rate={fps}", *sound,
        "-t", str(duration), "-c:v", "libx264", "-threads", "1", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path),
    )
    return path.read_bytes()


@pytest.mark.skipif(not which("ffmpeg") or not which("ffprobe"), reason="Requires local FFmpeg and ffprobe")
@pytest.mark.parametrize("private", [True, False])
async def test_assembly_keeps_the_exact_frame_boundaries_and_audio_order(motion, tmp_path, monkeypatch, private):
    ctx, oss, add = motion
    red = await add(await _clip(tmp_path / "red.mp4", "red", 24, 220))
    green = await add(await _clip(tmp_path / "green.mp4", "lime", 25, None))
    blue = await add(await _clip(tmp_path / "blue.mp4", "blue", 30, 550, delay=0.5))
    monkeypatch.setattr(assembly.watermark, "requires_delivery_watermark", AsyncMock(return_value=True))
    result = await assembly.assemble(ctx, [red, green, blue], identity="sample", duration=45, ratio="16:9", private=private)
    assert result.status == "ready" and result.transient is private
    assert (result.watermark is None) is private
    assert result.meta["duration_sec"] == 45 and result.meta["has_audio"]
    output = tmp_path / "joined.mp4"
    output.write_bytes(oss.files[result.oss_key])
    video, _ = await assembly._streams(output)
    assert (video["width"], video["height"], video["nb_frames"], video["duration"]) == (160, 90, "1350", "45.000000")

    points = [0, 449, 450, 899, 900, 1349]
    select = "+".join(f"eq(n\\,{n})" for n in points)
    pixels = await assembly._exec("ffmpeg", "-nostdin", "-v", "error", "-i", str(output), "-an",
                                  "-vf", f"select={select},crop=2:2,scale=1:1", "-fps_mode", "passthrough",
                                  "-f", "rawvideo", "-pix_fmt", "rgb24", "-")
    assert len(pixels) == len(points) * 3
    assert [max(range(3), key=lambda c: pixels[i + c]) for i in range(0, len(pixels), 3)] == [0, 0, 1, 1, 2, 2]
    assert min(max(pixels[i:i + 3]) for i in range(0, len(pixels), 3)) > 200

    pcm = array("h", await assembly._exec("ffmpeg", "-nostdin", "-v", "error", "-i", str(output), "-vn",
                                         "-ac", "1", "-ar", "8000", "-f", "s16le", "-"))
    assert abs(len(pcm) / 8000 - 45) < 0.03

    def crossings(start):
        window = pcm[int(8000 * start): int(8000 * (start + 0.5))]
        if max(map(abs, window)) < 30:
            return 0
        return sum((left < 0 <= right) or (right < 0 <= left) for left, right in zip(window, window[1:]))

    assert 210 <= crossings(14) <= 230
    assert crossings(15.1) == crossings(29) == 0
    # The 0.5 second delay belongs to the third shot and is not pulled to the splice point.
    assert max(map(abs, pcm[int(30.05 * 8000): int(30.4 * 8000)])) < 30
    assert 535 <= crossings(31) <= 565


@pytest.mark.skipif(not which("ffmpeg") or not which("ffprobe"), reason="Requires local FFmpeg and ffprobe")
@pytest.mark.parametrize("count", [2, 4])
async def test_assembly_normalizes_the_other_joined_durations(motion, tmp_path, count):
    ctx, oss, add = motion
    clip = await _clip(tmp_path / "take.mp4", "lime", 24, None)
    assets = [await add(clip) for _ in range(count)]
    duration = 15 * count
    result = await assembly.assemble(ctx, assets, identity="sample", duration=duration, ratio="1:1", private=True)
    output = tmp_path / "square.mp4"
    output.write_bytes(oss.files[result.oss_key])
    video, has_audio = await assembly._streams(output)
    assert has_audio and video["width"] == video["height"]
    assert int(video["nb_frames"]) == 30 * duration and float(video["duration"]) == duration


@pytest.mark.skipif(not which("ffmpeg") or not which("ffprobe"), reason="Requires local FFmpeg and ffprobe")
async def test_assembly_refuses_clips_too_short_to_fill_their_take(motion, tmp_path):
    ctx, oss, add = motion
    short = await _clip(tmp_path / "short.mp4", "red", 24, None, duration=1)
    assets = [await add(short), await add(short)]
    with pytest.raises(assembly.BadSegment) as error:
        await assembly.assemble(ctx, assets, identity="short", duration=30, ratio="16:9", private=True)
    assert error.value.number == 1
    assert not oss.writes


@pytest.fixture
def stub_join(monkeypatch):
    async def join(paths, output, _ratio):
        output.write_bytes(b"|".join(path.read_bytes() for path in paths))
        return {"duration_sec": 15 * len(paths), "width": 160, "height": 90, "has_audio": True}

    stub = AsyncMock(side_effect=join)
    monkeypatch.setattr(assembly, "_join", stub)
    return stub


async def test_assembly_recovers_after_a_lost_upload_response_and_fences_the_manifest(motion, stub_join):
    ctx, oss, add = motion
    first, second = await add(b"one", prefix=MOTION_CLIP_ID_PREFIX), await add(b"two", prefix=MOTION_CLIP_ID_PREFIX)
    params = dict(identity="sample", duration=30, ratio="16:9", private=True)
    oss.fail_after_put = True
    with pytest.raises(LightError) as error:
        await assembly.assemble(ctx, [first, second], **params)
    assert error.value.code == "MOTION_ASSEMBLY_STORAGE"
    # Concurrent retries may both encode, but only the original immutable upload is kept.
    a, b = await asyncio.gather(*(assembly.assemble(ctx, [first, second], **params) for _ in range(2)))
    assert a.id == b.id and a.oss_key == b.oss_key == oss.writes[0]
    assert oss.files[a.oss_key] == b"one|two" and len(oss.writes) == 1
    earlier_calls = stub_join.await_count
    assert (await assembly.assemble(ctx, [first, second], **params)).id == a.id
    assert stub_join.await_count == earlier_calls
    with pytest.raises(LightError) as error:
        await assembly.assemble(ctx, [second, first], **params)
    assert error.value.code == "MOTION_ASSEMBLY_CONFLICT"


async def test_assembly_refuses_unready_or_cross_session_assets_and_revoked_run(motion, monkeypatch, stub_join):
    ctx, oss, add = motion
    other = await create_session(user_id=ctx.user_id, workspace_id=ctx.workspace_id)
    ready = await add(b"ready")
    for asset in (await add(b"elsewhere", session_id=other.id, prefix=MOTION_CLIP_ID_PREFIX),
                  await add(b"pending", status="pending"), await add(b"voice", prefix=MOTION_VOICE_REFERENCE_ID_PREFIX)):
        with pytest.raises(LightError) as error:
            await assembly.assemble(ctx, [ready, asset], identity="bad", duration=30, ratio="16:9", private=True)
        assert error.value.code == "MOTION_ASSEMBLY_ASSET"
    assert not oss.reads

    second = await add(b"second")
    monkeypatch.setattr(ctx, "assert_run_current", AsyncMock(side_effect=[None, LeaseLostError("fixture")]))
    with pytest.raises(LeaseLostError):
        await assembly.assemble(ctx, [ready, second], identity="revoked", duration=30, ratio="16:9", private=True)
    assert len(oss.reads) == 2 and not oss.writes


async def test_assembly_watermarks_the_merchant_final_once_and_keeps_the_clean_original(motion, monkeypatch, stub_join):
    ctx, oss, add = motion
    assets = [await add(str(i).encode()) for i in range(4)]

    async def mark(source, output):
        output.write_bytes(source.read_bytes() + b"|mark")

    encode = AsyncMock(side_effect=mark)
    monkeypatch.setattr(assembly.watermark, "_encode_video", encode)
    monkeypatch.setattr(assembly.watermark, "requires_delivery_watermark", AsyncMock(return_value=True))
    params = dict(identity="merchant", duration=60, ratio="16:9", private=False)
    result = await assembly.assemble(ctx, assets, **params)
    assert result.status == "ready" and not result.transient
    assert result.oss_key == result.watermark["preview_key"]
    assert oss.files[result.oss_key] == b"0|1|2|3|mark"
    assert oss.files[result.watermark["original_key"]] == b"0|1|2|3"
    assert (await assembly.assemble(ctx, assets, **params)).id == result.id
    assert len(oss.writes) == 2
    encode.assert_awaited_once()


@pytest.mark.skipif(not which("ffmpeg") or not which("ffprobe"), reason="Requires local FFmpeg and ffprobe")
async def test_assembly_fills_a_14_8_second_clip_and_handles_unavailable_start_time(motion, tmp_path, monkeypatch):
    ctx, oss, add = motion
    short = await add(await _clip(tmp_path / "short.mp4", "red", 25, 220, duration=14.8))
    full = await add(await _clip(tmp_path / "full.mp4", "lime", 25, 300))
    streams = assembly._streams

    async def unavailable_start_time(path):
        video, audio = await streams(path)
        if path.name == "segment-0.mp4":
            video = {**video, "start_time": "N/A", "duration": "N/A"}
        return video, audio

    monkeypatch.setattr(assembly, "_streams", unavailable_start_time)
    result = await assembly.assemble(ctx, [short, full], identity="14.8", duration=30, ratio="16:9", private=True)
    output = tmp_path / "joined.mp4"
    output.write_bytes(oss.files[result.oss_key])
    facts, _ = await streams(output)
    assert facts["nb_frames"] == "900" and facts["duration"] == "30.000000"


async def test_assembly_allows_other_session_writes_while_oss_upload_is_pending(motion, monkeypatch, stub_join):
    ctx, oss, add = motion
    assets = [await add(b"one"), await add(b"two")]
    started, release = asyncio.Event(), asyncio.Event()
    store = oss.put_object_file

    async def blocked_upload(*args, **kwargs):
        started.set()
        await release.wait()
        return await store(*args, **kwargs)

    monkeypatch.setattr(oss, "put_object_file", blocked_upload)
    task = asyncio.create_task(assembly.assemble(ctx, assets, identity="slow", duration=30, ratio="16:9", private=True))
    await asyncio.wait_for(started.wait(), 2.0)
    try:
        async def write_during_oss():
            async with get_db_session() as db:
                await assembly._session(db, ctx)

        await asyncio.wait_for(write_during_oss(), 2.0)
    finally:
        release.set()
        await task
