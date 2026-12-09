"""Light's paid helper calls hold their price, not the workspace's billing lock, while the provider works.

Review 6 measured a video submit waiting 2.0 s behind a 2.0 s voice synthesis:
``production_usage.admit`` kept the in-process workspace lock and the balance
row lock for the whole provider call. A held reservation now carries the
price through the call, and settlement books the exact price and drops the
hold in one transaction.
"""
import asyncio
import base64
import io
import wave
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from billing import footage, media
from billing.image_charges import ImageChargeRecovery
from billing.service import lock_balance
from billing.subscriptions import ensure_period_allowance
from db.base import get_db_session
from db.models.billing import CreditBalance, ImageChargeReservation, UsageEvent
from light import production_narration, production_voice
from light.mode import LightError
from light.production_usage import tts_quote
from tests.unit.test_v1_routes import default_config, seed_scope  # noqa: F401

pytestmark = pytest.mark.usefixtures("default_config")

MODEL = production_voice.MODEL
TEXT = "欢迎光临，今天的招牌菜马上出锅。"
USAGE = {"input_tokens": 16, "output_tokens": 39}


async def _session(balance: str = "1000") -> tuple[str, str, str]:
    from session import session as session_mod

    uid, wid = await seed_scope()
    created = await session_mod.create_session(model="openai/gemini-3.8-flash", agent="build", title="light",
                                               user_id=uid, workspace_id=wid)
    async with get_db_session() as db:
        row = await lock_balance(db, wid)
        await ensure_period_allowance(db, row)
        row.balance = Decimal(balance)
    return created.id, uid, wid


def _wav(seconds: float = 0.5) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as sound:
        sound.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        sound.writeframes(b"\x10\x00" * round(24000 * seconds))
    return out.getvalue()


class Oss:
    host = "oss.test"

    def __init__(self, existing=()):
        self.objects = dict.fromkeys(existing, b"")

    async def head_object_info(self, key):
        return {"size": len(self.objects[key])} if key in self.objects else None

    async def put_object(self, key, data, **_kw):
        self.objects[key] = data

    async def get_object(self, key, **_kw):
        return self.objects[key]

    def presign_get(self, key, *_args, **_kw):
        return f"https://{self.host}/{key}"


async def _state(wid: str):
    async with get_db_session() as db:
        events = list(await db.scalars(select(UsageEvent).where(UsageEvent.workspace_id == wid)))
        holds = list(await db.scalars(select(ImageChargeReservation).where(ImageChargeReservation.workspace_id == wid)))
        balance = (await db.get(CreditBalance, (wid, "video"))).balance
        room = await media.workspace_in_flight(db, wid)
    return events, holds, balance, room


async def _submit_video(sid: str) -> None:
    async with media.hold_for_submit(sid, credits=Decimal("1"), step="视频生成"):
        pass


def _clip(oss, uid, wid, sid):
    return production_voice.render_clip(user=uid, workspace=wid, session=sid, model=MODEL, voice="voice",
                                        text=TEXT, locale="zh-CN")


async def test_a_voice_call_in_flight_holds_its_estimate_without_blocking_other_paid_submits(monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "enforce")
    sid, uid, wid = await _session()
    oss, started, release = Oss(), asyncio.Event(), asyncio.Event()

    async def provider(path, model, data, *, receipt=False):
        started.set()
        await release.wait()
        return {"request_id": "tts-req-1", "usage": USAGE,
                "output": {"audio": {"data": base64.b64encode(_wav()).decode()}}}

    monkeypatch.setattr(production_voice, "_call", provider)
    monkeypatch.setattr(production_voice, "get_oss", lambda: oss)
    call = asyncio.create_task(_clip(oss, uid, wid, sid))
    try:
        await asyncio.wait_for(started.wait(), 5)
        # Another paid admission of the workspace goes ahead while the provider is still working.
        await asyncio.wait_for(_submit_video(sid), 1)
        assert not call.done()
        estimate = tts_quote(MODEL, {"input_tokens": len(TEXT) * 3, "output_tokens": 32 * len(TEXT)})
        _, holds, _, room = await _state(wid)
        assert room == estimate.credits and [hold.credits for hold in holds] == [estimate.credits]
    finally:
        release.set()
        await asyncio.wait([call])
    key = call.result()

    events, holds, balance, room = await _state(wid)
    price = tts_quote(MODEL, USAGE)
    [event] = events
    assert (event.idempotency_key, event.status, event.credits) == ("voice_synthesis:tts-req-1", "charged", price.credits)
    assert balance == Decimal(1000) - price.credits
    assert holds == [] and room == 0 and key in oss.objects


@pytest.mark.parametrize("failure", ["refused", "timeout"])
async def test_a_failed_or_timed_out_voice_call_charges_nothing_and_releases_its_hold(monkeypatch, failure):
    monkeypatch.setenv("BILLING_MODE", "enforce")
    monkeypatch.setenv("OPENBOX_TTS_API_KEY", "test-only")
    sid, uid, wid = await _session()
    sent = []

    async def post(self, url, **kwargs):
        sent.append(url)
        if failure == "timeout":
            raise httpx.ReadTimeout("no answer", request=httpx.Request("POST", url))
        return httpx.Response(400, json={"code": "InvalidParameter", "message": "bad voice"},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(production_voice, "get_oss", lambda: Oss())
    with pytest.raises(LightError) as raised:
        await _clip(None, uid, wid, sid)
    assert raised.value.code == "PRODUCTION_VOICE_PROVIDER" and len(sent) == 1

    events, holds, balance, room = await _state(wid)
    assert events == [] and holds == [] and room == 0 and balance == Decimal(1000)
    await asyncio.wait_for(_submit_video(sid), 1)


async def test_footage_analysis_settles_its_quote_once_and_frees_the_room(monkeypatch):
    monkeypatch.setenv("BILLING_MODE", "enforce")
    sid, uid, wid = await _session()
    rows = [SimpleNamespace(id="clip-1", mime="video/mp4"), SimpleNamespace(id="clip-2", mime="video/mp4")]
    started, release = asyncio.Event(), asyncio.Event()

    async def read(row, user, model):
        started.set()
        await release.wait()
        return {"duration": 50, "speech": row.id == "clip-1", "transcript": ""}

    monkeypatch.setattr("video.media_probe.ensure_meta", AsyncMock(return_value={"duration_sec": 50}))
    monkeypatch.setattr(production_narration, "_read", read)
    reading = asyncio.create_task(production_narration._read_all(rows, uid, wid, sid, "model"))
    price = footage.quote_analysis(100)
    try:
        await asyncio.wait_for(started.wait(), 5)
        await asyncio.wait_for(_submit_video(sid), 1)
        assert (await _state(wid))[3] == price.credits
    finally:
        release.set()
        await asyncio.wait([reading])
    reading.result()
    await production_narration._read_all(rows, uid, wid, sid, "model")  # the metered batch is not charged again

    events, holds, balance, room = await _state(wid)
    [event] = events
    assert (event.kind, event.status, event.credits) == ("footage_analyze", "charged", price.credits)
    assert balance == Decimal(1000) - price.credits and holds == [] and room == 0


def _preview_form():
    form = {"redo_narration": True, "voice_id": "system:documentary", "asset_ids": ["clip-1"]}
    form["narration_draft"] = {"id": "draft-1", "locale": "zh-CN", "materials": production_narration.fingerprint(form),
                               "shots": [{"text": "蔬菜入锅", "asset_id": "clip-1", "start": 0, "end": 10}]}
    return form


async def test_a_preview_that_timed_out_is_charged_once_when_its_render_is_found(monkeypatch):
    """The IMS poll times out: nothing is charged and the room is freed; the retry finds the render and settles it once."""
    from video import ims_client

    monkeypatch.setenv("BILLING_MODE", "enforce")
    sid, uid, wid = await _session()
    oss = Oss(existing=["assets/voice.wav"])
    monkeypatch.setattr(production_narration, "_snapshot", AsyncMock(return_value=(
        _preview_form(), "model", [SimpleNamespace(id="clip-1", oss_key="assets/clip-1.mp4")])))
    monkeypatch.setattr(production_narration, "get_oss", lambda: oss)
    monkeypatch.setattr(production_narration.production_voice, "resolve", AsyncMock(return_value=("tts", "voice")))
    monkeypatch.setattr(production_narration.production_voice, "render_clip", AsyncMock(return_value="assets/voice.wav"))
    monkeypatch.setattr(production_narration, "_voice_track", lambda *_: (b"track", []))
    monkeypatch.setattr(production_narration, "_timeline", lambda *_a, **_k: SimpleNamespace(
        canvas=SimpleNamespace(width=720, height=1280), duration_sec=10.0))
    monkeypatch.setattr(production_narration, "compile_ims", lambda *_a, **_k: SimpleNamespace(
        timeline={}, output_media_config={}, client_token="token"))
    monkeypatch.setattr(production_narration, "_save", AsyncMock())
    submitted = []

    async def submit(**kwargs):
        submitted.append(kwargs)
        return "ims-job-1"

    async def poll(job):
        raise TimeoutError("IMS status read timed out")

    monkeypatch.setattr(ims_client, "submit_media_producing_job", submit)
    monkeypatch.setattr(ims_client, "get_media_producing_job", poll)
    request = production_narration.PreviewRequest(revision=1, lines=["蔬菜入锅"])
    price = media.quote_compose(720, 1280, 10.0)
    assert price.credits

    with pytest.raises(LightError, match="preview could not be rendered"):
        await production_narration.preview(uid, wid, sid, request, "zh-CN")
    events, holds, balance, room = await _state(wid)
    assert len(submitted) == 1 and events == [] and holds == [] and room == 0 and balance == Decimal(1000)

    # IMS finished after all; the retry charges the render it finds, without a second submit.
    [track] = [key for key in oss.objects if key.startswith(f"assets/{uid}/production-narration/{sid}/")]
    oss.objects[track.replace("/voice.wav", "/preview.mp4")] = b"mp4"
    for _ in range(2):
        await production_narration.preview(uid, wid, sid, request, "zh-CN")
    events, holds, balance, room = await _state(wid)
    [event] = events
    assert len(submitted) == 1 and (event.status, event.credits) == ("charged", price.credits)
    assert balance == Decimal(1000) - price.credits and holds == [] and room == 0


async def test_a_hold_left_by_a_dead_worker_stops_counting_and_is_dropped_without_a_charge(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setenv("BILLING_MODE", "enforce")
    sid, uid, wid = await _session()
    started = asyncio.Event()

    async def provider(path, model, data, *, receipt=False):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(production_voice, "_call", provider)
    monkeypatch.setattr(production_voice, "get_oss", lambda: Oss())
    call = asyncio.create_task(_clip(None, uid, wid, sid))
    await asyncio.wait_for(started.wait(), 5)
    [hold] = (await _state(wid))[1]
    # The worker dies without running its exit path: the row remains, as after a crash.
    async with get_db_session() as db:
        db.add(ImageChargeReservation(**{column: getattr(hold, column) for column in (
            "workspace_id", "user_id", "session_id", "first_asset_id", "asset_ids", "model", "tier", "credits",
            "credits_per_cny", "price", "check_after")}, key="held:dead-worker", created_at=hold.created_at))
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    _, holds, _, room = await _state(wid)
    assert [row.key for row in holds] == ["held:dead-worker"] and room == hold.credits

    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        row = await db.get(ImageChargeReservation, "held:dead-worker")
        row.created_at = now - media.HOLD_WINDOW - timedelta(minutes=1)
        row.check_after = now - timedelta(minutes=1)
    assert (await _state(wid))[3] == 0
    await ImageChargeRecovery().recover()
    events, holds, balance, room = await _state(wid)
    assert events == [] and holds == [] and balance == Decimal(1000)
