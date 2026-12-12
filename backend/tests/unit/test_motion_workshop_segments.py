"""A multi-segment workshop take uses the same assets throughout and recovers each segment separately."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import light
from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.media_template import MediaTemplateEdition
from db.models.motion_workshop import MotionWorkshop
from light import (media_templates, motion_admissions, motion_soundtrack, motion_voice, motion_workshop,
                   motion_workshop_media as media, motion_workshop_publish)
from light.mode import LightError
from light.motion_soundtrack import Soundtrack
from tests.unit.test_motion_workshop import BASE, FACTS, RULES, act, client, client_get, patch, setup  # noqa: F401
from tests.unit.test_media_template_library import asset, isolated_media_db, scenario  # noqa: F401


@pytest.mark.parametrize("seconds", [15, 30, 45, 60])
async def test_source_supports_fixed_durations(client, scenario, monkeypatch, seconds):
    draft, _ = await setup(client, scenario, monkeypatch)
    saved = await patch(client, draft, duration_sec=seconds, start_sec=2)
    assert saved["duration_sec"] == seconds
    if seconds > 15:
        assert saved["segment_starts"] == list(range(2, seconds, 15))
        assert saved["whiteboxes"] == [None] * (seconds // 15)


async def test_last_segment_may_be_shorter_but_never_under_four_seconds(client, scenario, monkeypatch):
    from light.media_motion_spec import segment_durations, valid_template_duration

    assert [segment_durations(total) for total in (12, 15, 28, 30, 60, 74)] == [
        [12], [15], [15, 13], [15, 15], [15] * 4, [15, 15, 15, 15, 14]]
    assert [total for total in range(1, 80) if not valid_template_duration(total)] == [
        1, 2, 3, 16, 17, 18, 31, 32, 33, 46, 47, 48, 61, 62, 63, 76, 77, 78, 79]
    draft, _ = await setup(client, scenario, monkeypatch)
    route = f"{BASE}/{draft['id']}"
    for seconds in (17, 76):
        rejected = await client.patch(route, json={"revision": draft["revision"], "duration_sec": seconds})
        assert rejected.status_code == 422
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {**row.data, "duration_sec": 17}
    legacy = await client_get(client, draft)
    legacy = await patch(client, legacy, duration_sec=17, title="旧模板")
    assert legacy["duration_sec"] == 17
    legacy = await patch(client, legacy, duration_sec=28)
    assert legacy["duration_sec"] == 28 and legacy["segment_starts"] == [0, 15] and legacy["whiteboxes"] == [None, None]
    legacy = await patch(client, legacy, duration_sec=12)
    assert legacy["duration_sec"] == 12 and "segment_starts" not in legacy
    invalid_starts = await client.patch(route, json={"revision": legacy["revision"], "duration_sec": 30,
                                                    "segment_starts": [0, 0]})
    assert invalid_starts.status_code == 422


async def test_soundtrack_scan_advances_past_broken_draft_and_skips_unready_parts(client, scenario, monkeypatch):
    first, _ = await setup(client, scenario, monkeypatch)
    other = [await client.post(BASE, json={"title": "后台恢复样片"}) for _ in range(2)]
    assert all(response.status_code == 201 for response in other)
    ids = [first["id"], *(response.json()["id"] for response in other)]
    monkeypatch.setattr(motion_workshop, "_soundtrack_scan_after", None)
    monkeypatch.setattr(motion_workshop, "_soundtrack_workers", {})
    monkeypatch.setattr(motion_workshop, "_SOUNDTRACK_SCAN_LIMIT", 1)
    monkeypatch.setattr(motion_workshop, "_SOUNDTRACK_WORKER_LIMIT", 1)
    async with get_db_session() as db:
        for index, draft_id in enumerate(ids):
            row = await db.get(MotionWorkshop, draft_id)
            row.updated_at = datetime.now(timezone.utc) - timedelta(minutes=5 - index)
            row.data = {**row.data, "duration_sec": 30, "use_original_soundtrack": True, "active": {
                "action": "start_sample", "status": "in_progress", "key": f"fixture:{draft_id}",
                "parts": [{"status": "completed", "asset_id": "first"},
                          {"status": "in_progress" if index == 2 else "completed", "asset_id": "second"}],
            }}

    resumed = []

    async def run(_db, row, operation, *, dispatch, cancel):
        assert not dispatch and not cancel and operation["key"] == f"fixture:{row.id}"
        resumed.append(row.id)
        if row.id == ids[0]:
            raise RuntimeError("fixture: a broken draft must not stop the scan")
        row.data = {**row.data, "active": None}

    monkeypatch.setattr(motion_workshop, "_run", run)
    for draft_id in ids[:2]:
        assert await motion_workshop.sweep_soundtrack_samples() == 1
        await motion_workshop._soundtrack_workers[draft_id]
    assert await motion_workshop.sweep_soundtrack_samples() == 0
    assert resumed == ids[:2]
    assert (await client_get(client, other[0].json()))["active"] is None


@pytest.mark.parametrize("soundtrack_mode", [
    "off", "mixed", "timeout", "delivery_recovers", "delivery_exhausts",
    "revision_changed", "asset_changed", "selection_changed",
])
async def test_each_whitebox_gets_its_own_cut_and_approval_and_sample_retries_only_failed_segment(
    client, scenario, monkeypatch, soundtrack_mode,
):
    soundtrack = soundtrack_mode != "off"
    draft, session = await setup(client, scenario, monkeypatch)
    original, box_a, box_b, first, second, joined, other_a, other_b, other_joined = [
        await asset(scenario, session, "video/mp4") for _ in range(9)
    ]
    hero = await asset(scenario, session, "image/png")
    product = await asset(scenario, session, "image/png")
    voice = await asset(scenario, session, "audio/wav", source="user")
    facts = {"duration_sec": 3, "mime": "audio/wav", "extension": "wav"}
    monkeypatch.setattr(motion_voice, "_audio_facts", AsyncMock(return_value=facts))
    monkeypatch.setattr(motion_voice, "get_oss", lambda: scenario.objects)
    presign = scenario.objects.presign_get
    monkeypatch.setattr(scenario.objects, "presign_get", lambda key, **kw: presign(key))

    async def head(key):
        size = scenario.objects.keys.get(key)
        return {"size": size, "etag": "stable-voice"} if size else None

    async def chunks(key, *, internal, timeout, if_match):
        assert key == voice and internal and timeout == 12 and if_match == "stable-voice"
        yield bytes(scenario.objects.keys[key])

    async def put(key, data, *, content_type, forbid_overwrite, internal):
        assert content_type == "audio/wav" and forbid_overwrite and internal
        scenario.objects.keys[key] = len(data)
        return "voice-archive-etag"

    monkeypatch.setattr(scenario.objects, "head_object_info", head)
    monkeypatch.setattr(scenario.objects, "get_object_chunks", chunks, raising=False)
    monkeypatch.setattr(scenario.objects, "put_object", put, raising=False)
    source = AsyncMock()
    start = AsyncMock(side_effect=[
        {"status": "completed", "asset_id": box_a}, {"status": "completed", "asset_id": box_b},
    ])
    monkeypatch.setattr(media, "validate_source_segments", source)
    probe = AsyncMock()
    monkeypatch.setattr(motion_soundtrack, "validate_source", probe)
    monkeypatch.setattr(media, "start_whitebox", start)
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(
        side_effect=lambda *_args, retain_source_audio: {**FACTS, "has_audio": retain_source_audio},
    ))
    transcribe = AsyncMock(return_value={"status": "completed", "text": "看我进店。"})
    monkeypatch.setattr(media, "transcribe", transcribe)
    assembly = AsyncMock(side_effect=[SimpleNamespace(id=joined), SimpleNamespace(id=other_joined)])
    monkeypatch.setattr(light, "motion_assembly", SimpleNamespace(assemble=assembly), raising=False)
    starts = [2, 17]
    # A cut point is where one segment ends and the next begins, in whole seconds.
    wrong = await client.patch(f"{BASE}/{draft['id']}", json={
        "revision": draft["revision"], "source_asset_id": original, "duration_sec": 30,
        "start_sec": 2, "segment_starts": [2, 18.7], "use_original_soundtrack": soundtrack,
    })
    assert wrong.status_code == 422 and "整秒" in wrong.text
    probe.assert_not_awaited()
    draft = await patch(client, draft, source_asset_id=original, whitebox_prompt="保密白模提示词",
                        scene="story", duration_sec=30, start_sec=2, segment_starts=starts,
                        retain_source_audio=True, use_original_soundtrack=soundtrack,
                        voice_reference=None if soundtrack else {"kind": "upload", "asset_id": voice})
    draft = await act(client, draft, "start_whitebox", segment=1)
    draft = await act(client, draft, "review_whitebox", segment=1, approved=True)
    await act(client, draft, "draft_rules", expected=409)
    draft = await act(client, draft, "start_whitebox", segment=2)
    draft = await act(client, draft, "review_whitebox", segment=2, approved=True)
    assert [entry["asset_id"] for entry in draft["whiteboxes"]] == [box_a, box_b]
    assert [call.kwargs["start_sec"] for call in start.await_args_list] == starts
    assert [call.args[3] for call in start.await_args_list] == [15, 15]
    assert all(call.kwargs["retain_source_audio"] is True for call in start.await_args_list)
    assert all(call.args[2] == starts for call in source.await_args_list)

    def plan(sample_id, idea):
        return {"id": sample_id, "idea": idea, "hero_image_id": hero, "product_image_id": product,
                "continuity": "Same person in denim, same red shop.", "segments": [
                    {"prompt": "Enter the shop.", "mapping": {"carried": "basket"},
                     **({"no_speech": True} if soundtrack else {
                         "spoken_lines": [{"speaker": "hero", "text": "看我进店。"}],
                     })},
                    {"prompt": "Place the basket.", "mapping": {"carried": "basket", "end": "on the table"},
                     "no_speech": True},
                ]}

    draft = await patch(client, draft, rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}],
        "skeleton": [*RULES["skeleton"], {"key": "end", "fact": "末段放好", "segment": 2}],
    }, sample_plans=[plan("one", "果篮"), plan("two", "夜市")])
    first_wave = asyncio.Barrier(2)
    started = []
    submitted = {}

    async def sample(_ctx, whitebox, spec, prompt, mapping, _lines, pictures, key, *, segment, peers, voice_asset_id=None, **_kw):
        assert voice_asset_id == (voice if segment == 1 and not soundtrack else None)
        assert spec.segments[segment - 1].has_audio is True
        started.append(segment)
        submitted[f"job-{len(started)}"] = segment
        assert len(peers) == 1 and peers[0] != key
        assert whitebox == [box_a, box_b][segment - 1]
        assert spec.segments[segment - 1].duration_sec == 15
        assert spec.use_original_soundtrack is soundtrack and "soundtrack" not in _kw
        assert prompt.split("\n\n")[0].endswith("Same person in denim, same red shop.")
        assert set(mapping) == ({"carried", "end"} if segment == 2 else {"carried"})
        assert [pictures[role]["asset_id"] for role in ("hero_image", "product_image")] == [hero, product]
        job = f"job-{len(started)}"
        if len(started) <= 2:
            await asyncio.wait_for(first_wave.wait(), timeout=2)
            return {"status": "queued", "job_id": job}
        return {"status": "completed", "asset_id": {3: second, 4: other_a, 5: other_b}[len(started)]}

    async def check(_ctx, job_id):
        segment = submitted[job_id]
        if segment == 1:
            return {"status": "completed", "job_id": job_id, "asset_id": first}
        return {"status": "failed", "job_id": job_id, "error": "Stub provider rejection"}

    monkeypatch.setattr(media, "start_sample", sample)
    monkeypatch.setattr(media, "status", check)
    request = uuid4().hex
    draft = await act(client, draft, "start_sample", sample_id="one", request_id=request)
    assert started == [1, 2]
    assert len(draft["active"]["parts"]) == 2
    reloaded = await client_get(client, draft)
    assert reloaded["active"] == draft["active"]
    await act(client, reloaded, "start_sample", sample_id="one", request_id=request)
    assert started == [1, 2] and assembly.await_count == 0
    failed = await act(client, reloaded, "refresh")
    assert failed["active"] is None
    assert "第 2 段" in failed["samples"][0]["error"]
    updated_plans = failed["sample_plans"]
    updated_plans[0]["segments"][1]["prompt"] = "Set the basket beside the register."
    retry = await patch(client, failed, sample_plans=updated_plans)
    if soundtrack_mode in {"timeout", "delivery_recovers", "delivery_exhausts"}:
        monkeypatch.setattr(motion_workshop, "_soundtrack_scan_after", None)
        monkeypatch.setattr(motion_workshop, "_soundtrack_workers", {})
        mix_started, finish_mix = asyncio.Event(), asyncio.Event()

        async def process(_ctx, asset_ids, *, on_soundtrack_failure, **_kwargs):
            assert asset_ids == [first, second]
            if assembly.await_count == 2:
                mix_started.set()
                await asyncio.wait_for(finish_mix.wait(), timeout=5)
            if soundtrack_mode == "timeout":
                error = motion_soundtrack.SoundtrackError("soundtrack processing timed out")
                if not await on_soundtrack_failure(error):
                    raise LightError("MOTION_ASSEMBLY_SOUNDTRACK", str(error), 503)
                return SimpleNamespace(id=joined, meta={"soundtrack_fallback": True})
            if assembly.await_count < 3 or soundtrack_mode == "delivery_exhausts":
                raise LightError("MOTION_ASSEMBLY_STORAGE", "未能读取分段或保存成片，可以重试。", 503)
            return SimpleNamespace(id=joined)

        assembly.side_effect = process
        draft = await act(client, retry, "start_sample", sample_id="one")
        for failures in range(1, motion_soundtrack.MAX_MIX_FAILURES):
            reloaded = await client_get(client, draft)
            assert reloaded["active"]["status"] == "in_progress"
            assert await motion_workshop.sweep_soundtrack_samples() == 0
            assert assembly.await_count == failures
            async with get_db_session() as db:
                row = await db.get(MotionWorkshop, draft["id"])
                active = row.data["active"]
                processing = active["soundtrack_processing"]
                if soundtrack_mode == "timeout":
                    assert processing["soundtrack_failures"] == failures
                else:
                    assert processing["delivery_failures"] == failures and not processing.get("soundtrack_failures")
                now = datetime.now(timezone.utc)
                assert datetime.fromisoformat(processing["next_retry_at"]) - now > timedelta(
                    seconds=motion_soundtrack.MIX_RETRY_DELAYS[failures - 1] - 10,
                )
                row.data = {**row.data, "active": {**active, "soundtrack_processing": {
                    **processing, "next_retry_at": (now - timedelta(seconds=1)).isoformat(),
                }}}
            assert await motion_workshop.sweep_soundtrack_samples() == 1
            pending = motion_workshop._soundtrack_workers[draft["id"]]
            if failures == 1:
                await asyncio.wait_for(mix_started.wait(), timeout=5)
                assert await motion_workshop.sweep_soundtrack_samples() == 0
                if soundtrack_mode == "timeout":
                    current = await client_get(client, draft)
                    repeated = await act(client, current, "refresh")
                    assert repeated["active"]["status"] == "in_progress" and assembly.await_count == 2
                finish_mix.set()
            await pending
            draft = await client_get(client, draft)
        assert draft["active"] is None
        assert len({call.kwargs["identity"] for call in assembly.await_args_list}) == 1
        assert started == [1, 2, 2]
        if soundtrack_mode == "delivery_exhausts":
            assert draft["samples"][0]["status"] == "failed"
            assert draft["samples"][0]["failure_code"] == "MOTION_ASSEMBLY_STORAGE"
            assembly.side_effect = None
            assembly.return_value = SimpleNamespace(id=joined)
            assert (await act(client, draft, "start_sample", sample_id="one"))["samples"][0]["asset_id"] == joined
            assert started == [1, 2, 2]
            return
        assert bool(draft["samples"][0].get("soundtrack_fallback")) == (soundtrack_mode == "timeout")
        assert draft["samples"][0]["asset_id"] == joined and started == [1, 2, 2]
        if soundtrack_mode == "timeout":
            refused = await act(client, draft, "review_sample", sample_id="one", approved=True, expected=422)
            assert refused["detail"]["code"] == "MOTION_WORKSHOP_SOUNDTRACK_SOURCE"
        transcribe.assert_not_awaited()
        return

    draft = await act(client, retry, "start_sample", sample_id="one")
    assert started == [1, 2, 2]
    assert draft["samples"][0]["asset_id"] == joined
    assert assembly.await_args.args[1] == [first, second]
    assert assembly.await_args.kwargs["private"] and assembly.await_args.kwargs["duration"] == 30
    async with get_db_session() as db:
        source_key = (await db.get(FileAsset, original)).oss_key
    assert assembly.await_args.kwargs.get("soundtrack") == (Soundtrack(source_key, 2) if soundtrack else None)
    draft = await act(client, draft, "transcribe_sample", sample_id="one")
    draft = await act(client, draft, "review_sample", sample_id="one", approved=True)
    draft = await act(client, draft, "start_sample", sample_id="two")
    draft = await act(client, draft, "transcribe_sample", sample_id="two")
    draft = await act(client, draft, "review_sample", sample_id="two", approved=True)
    if soundtrack:
        open_preflight = False

        @asynccontextmanager
        async def read_snapshot():
            nonlocal open_preflight
            async with get_db_session() as checked_db:
                open_preflight = True
                yield checked_db
            open_preflight = False

        async def check_source(_oss, track, seconds):
            assert not open_preflight and (track, seconds) == (Soundtrack(source_key, 2), 30)
            async with get_db_session() as db:
                row = await db.get(MotionWorkshop, draft["id"], with_for_update=True)
                if soundtrack_mode == "revision_changed":
                    row.revision += 1
                if soundtrack_mode == "asset_changed":
                    (await db.get(FileAsset, original, with_for_update=True)).oss_key += ".new"
                if soundtrack_mode == "selection_changed":
                    row.data = {**row.data, "start_sec": 3, "segment_starts": [3, 18]}

        monkeypatch.setattr(motion_workshop_publish, "get_db_session", read_snapshot)
        probe.side_effect = check_source
        if soundtrack_mode.endswith("_changed"):
            await act(client, draft, "submit", expected=409)
            assert (await client_get(client, draft))["status"] == "draft"
            return
    pending = await act(client, draft, "submit")
    assert transcribe.await_count == (0 if soundtrack else 2)
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, pending["edition_id"])
        assert edition.video_spec["duration_sec"] == 30
        assert edition.video_spec["shot_spans"] == [[0.0, 15.0], [15.0, 30.0]]
        assert edition.motion_spec["source"]["segment_starts"] == starts
        assert edition.motion_spec["source"].get("soundtrack_start_sec") == (2 if soundtrack else None)
        assert len({segment["whitebox_key"] for segment in edition.motion_spec["segments"]}) == 2
        pin = await media_templates.pin(db, edition, "video")
        assert pin["motion_spec"]["segments"][1]["action"] == "放下物品"
        assert all(part["has_audio"] is True for part in pin["motion_spec"]["segments"])
        if not soundtrack:
            assert edition.motion_spec["voice_reference"]["duration_sec"] == 3
            assert "<d>[Chinese]" in pin["motion_spec"]["samples"][0]["segments"][0]["prompt"]
        assert pin["motion_spec"]["samples"][0]["continuity"] == "Same person in denim, same red shop."
        assert all(secret not in repr(pin) for secret in (
            "whitebox_key", "segment_starts", "soundtrack_start_sec", "voice_reference", "保密白模提示词",
        ))


@pytest.mark.parametrize("recover", ["assembly", "unknown"])
async def test_resuming_a_multisegment_sample_preserves_completed_clips(client, scenario, monkeypatch, recover):
    draft, session = await setup(client, scenario, monkeypatch)
    box_a, box_b, first, second, finished = [await asset(scenario, session, "video/mp4") for _ in range(5)]
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {
            **row.data, "duration_sec": 30,
            "whiteboxes": {str(number): {"approved": True, "asset_id": box, "status": "completed"}
                           for number, box in enumerate([box_a, box_b], start=1)},
        }
    draft = await patch(client, await client_get(client, draft), rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}], "needs": {},
    }, sample_plans=[{
        "id": "one", "idea": "包裹进门", "continuity": "The same courier wearing red.",
        "segments": [{"prompt": text, "mapping": {"carried": "box"}, "no_speech": True}
                     for text in ("Enter the shop.", "Put down the box.")],
    }])
    accepted = []

    async def start_sample(*_args, segment, **_kwargs):
        accepted.append(segment)
        if recover == "unknown" and accepted == [1, 2]:
            return {"status": "outcome_unknown", "error": "Unable to confirm acceptance"}
        return {"status": "completed", "asset_id": [first, second][segment - 1]}

    monkeypatch.setattr(media, "start_sample", start_sample)
    abandon = AsyncMock()
    monkeypatch.setattr(media, "abandon_unknown", abandon)
    replies = ([LightError("MOTION_ASSEMBLY_FAILED", "Stitch worker interrupted", 503)] if recover == "assembly" else [])
    assembly = AsyncMock(side_effect=[*replies, SimpleNamespace(id=finished)])
    monkeypatch.setattr(light, "motion_assembly", SimpleNamespace(assemble=assembly), raising=False)

    draft = await act(client, draft, "start_sample", sample_id="one")
    if recover == "unknown":
        assert draft["active"]["status"] == "outcome_unknown"
        assert assembly.await_count == 0
        await act(client, draft, "abandon_unknown", expected=422)
        draft = await act(client, draft, "abandon_unknown", resolution_reason="Provider found no request")
        abandon.assert_awaited_once()
        assert abandon.await_args.args[2]["segment"] == 2
    else:
        assert draft["samples"][0]["error"] == "Stitch worker interrupted"
        assert assembly.await_count == 1
    assert not draft["active"]

    draft = await act(client, draft, "start_sample", sample_id="one")
    assert draft["samples"][0]["asset_id"] == finished
    assert accepted == ([1, 2] if recover == "assembly" else [1, 2, 2])
    assert assembly.await_args.args[1] == [first, second]


@pytest.mark.parametrize("case", ["deferred", "known", "cancel", "ambiguous", "unknown", "last_gate"])
async def test_workshop_pause_defers_only_untouched_parts(client, scenario, monkeypatch, case):
    monkeypatch.setenv(motion_admissions.ENV, "0")
    draft, session = await setup(client, scenario, monkeypatch)
    box_a, box_b, first, second, finished = [await asset(scenario, session, "video/mp4") for _ in range(5)]
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {
            **row.data, "duration_sec": 30,
            "whiteboxes": {str(number): {"approved": True, "asset_id": box, "status": "completed"}
                           for number, box in enumerate([box_a, box_b], start=1)},
        }
    draft = await patch(client, await client_get(client, draft), rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}], "needs": {},
    }, sample_plans=[{
        "id": "one", "idea": "包裹进门", "continuity": "The same courier wearing red.",
        "segments": [{"prompt": text, "mapping": {"carried": "box"}, "no_speech": True}
                     for text in ("Enter the shop.", "Put down the box.")],
    }])
    draft = await act(client, draft, "start_sample", sample_id="one", advance=False)
    async with get_db_session() as db:
        key = (await db.get(MotionWorkshop, draft["id"])).data["active"]["key"]
    expected_keys = {number: f"{key}:segment-{number}" for number in (1, 2)}
    known = case in {"known", "cancel"}
    if known:
        async def existing(_ctx, request_key):
            if request_key == expected_keys[1]:
                return {"status": "in_progress", "job_id": "accepted-first"}
        monkeypatch.setattr(media, "existing", existing)
    status = AsyncMock(return_value={"status": "in_progress", "job_id": "accepted-first"})
    cancel = AsyncMock(return_value={"status": "cancelled", "job_id": "accepted-first"})
    monkeypatch.setattr(media, "status", status)
    monkeypatch.setattr(media, "cancel", cancel)
    paid_keys = []
    gate_race = case == "last_gate"

    async def start_sample(_ctx, _whitebox, _spec, _prompt, _mapping, _lines, _images, request_key, *, segment, **_kw):
        nonlocal gate_race
        if gate_race:
            gate_race = False
            monkeypatch.setenv(motion_admissions.ENV, "1")
            raise LightError(motion_admissions.CODE, motion_admissions.MESSAGE, 503)
        paid_keys.append(request_key)
        return {"status": "completed", "asset_id": [first, second][segment - 1]}

    start = AsyncMock(side_effect=start_sample)
    monkeypatch.setattr(media, "start_sample", start)
    assembly = AsyncMock(return_value=SimpleNamespace(id=finished))
    monkeypatch.setattr(light, "motion_assembly", SimpleNamespace(assemble=assembly), raising=False)
    if case != "last_gate":
        reserve = motion_workshop._advance_sample_images

        async def reserve_then_pause(*args):
            reserved = await reserve(*args)
            assert reserved["status"] == "submitting"
            monkeypatch.setenv(motion_admissions.ENV, "1")
            return reserved

        monkeypatch.setattr(motion_workshop, "_advance_sample_images", reserve_then_pause)
    draft = await act(client, draft, "refresh")
    assert not paid_keys and draft["active"]["status"] == "in_progress"
    assert not any("dispatch_deferred" in part for part in draft["active"]["parts"])
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        active = row.data["active"]
        parts = active["parts"]
        assert [part.get("dispatch_deferred", False) for part in parts] == [not known, True]
        # Even after the reservation's normal uncertainty window, only known-unsent parts can resume.
        if case == "ambiguous":
            parts = [parts[0], {field: value for field, value in parts[1].items() if field != "dispatch_deferred"}]
        elif case == "unknown":
            parts = [parts[0], {**parts[1], "status": "outcome_unknown"}]
        row.data = {**row.data, "active": {**active, "parts": parts, "reserved_at":
            (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()}}
    draft = await act(client, await client_get(client, draft), "refresh")
    assert not paid_keys and start.await_count == int(case == "last_gate")
    if case == "cancel":
        draft = await act(client, draft, "cancel")
        cancel.assert_awaited_once()
        assert cancel.await_args.args[1] == "accepted-first"
        assert draft["active"] is None and draft["samples"][0]["status"] == "cancelled"
        return
    if known:
        assert [call.args[1] for call in status.await_args_list] == ["accepted-first", "accepted-first"]
        status.return_value = {"status": "completed", "job_id": "accepted-first", "asset_id": first}
    monkeypatch.setenv(motion_admissions.ENV, "0")
    draft = await act(client, draft, "refresh")
    if case in {"ambiguous", "unknown"}:
        assert paid_keys == [expected_keys[1]]
        assert draft["active"]["status"] == "outcome_unknown"
        assembly.assert_not_awaited()
    else:
        assert sorted(paid_keys) == ([expected_keys[2]] if known else list(expected_keys.values()))
        assert draft["active"] is None and draft["samples"][0]["asset_id"] == finished
        assert assembly.await_args.args[1] == [first, second]
        repeated = await act(client, draft, "refresh")
        assert repeated["samples"][0]["asset_id"] == finished
        assembly.assert_awaited_once()


async def test_whitebox_model_defaults_to_wan_and_h3_always_carries_sound(client, scenario, monkeypatch):
    from tool.video_jusuanhub import METASO_MODEL
    from tool.video_providers import VideoRequestError

    draft, session = await setup(client, scenario, monkeypatch)
    assert draft["whitebox_model"] == media.WAN_MODEL
    source = await asset(scenario, session, "video/mp4")
    whitebox = await asset(scenario, session, "video/mp4")
    start = AsyncMock(return_value={"job_id": "box", "status": "completed", "asset_id": whitebox})
    inspect = AsyncMock(return_value=FACTS)
    monkeypatch.setattr(media, "start_whitebox", start)
    monkeypatch.setattr(media, "inspect_whitebox", inspect)
    draft = await patch(client, draft, source_asset_id=source, whitebox_prompt="跑过街道")
    unchanged = await patch(client, draft, whitebox_model=media.WAN_MODEL)
    assert unchanged["whitebox_model"] == media.WAN_MODEL
    rejected = await client.patch(f"{BASE}/{draft['id']}", json={"revision": unchanged["revision"],
                                                                  "whitebox_model": "happywan"})
    assert rejected.status_code == 422
    draft = await patch(client, unchanged, whitebox_model=METASO_MODEL)
    assert draft["whitebox_model"] == METASO_MODEL
    draft = await act(client, draft, "start_whitebox")
    assert start.await_args.kwargs["model"] == METASO_MODEL
    assert inspect.await_args.kwargs["retain_source_audio"] is True
    assert draft["whitebox"]["retain_source_audio"] is True
    # Changing the model discards the whitebox made by the other one.
    assert (await patch(client, draft, whitebox_model=media.WAN_MODEL))["whitebox"] is None

    assert media.whitebox_has_audio(media.WAN_MODEL, False) is False
    ctx = SimpleNamespace(session_id="s")
    monkeypatch.setattr(media, "_require_route", lambda *args: None)

    def take(model, audio):
        return SimpleNamespace(idempotency_key=f"{media.KEY_PREFIX}s:whitebox:1", model=model, resolution="480p",
                               generate_audio=audio, watermark=False, duration=13, ratio="16:9", soundtrack=None,
                               no_speech=True, input_assets=[SimpleNamespace(role="reference_video")])

    assert media.check_submission(ctx, take(METASO_MODEL, True), None) == (METASO_MODEL, "480p")
    assert media.check_submission(ctx, take(media.WAN_MODEL, False), None) == (media.WAN_MODEL, "480p")
    for refused in (take(METASO_MODEL, False), take("happywan", True)):
        with pytest.raises(VideoRequestError):
            media.check_submission(ctx, refused, None)


async def test_one_segment_of_a_finished_sample_can_be_made_again(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    box_a, box_b, first, second, joined, second_again, joined_again = [
        await asset(scenario, session, "video/mp4") for _ in range(7)]
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {
            **row.data, "duration_sec": 30,
            "whiteboxes": {str(number): {"approved": True, "asset_id": box, "status": "completed"}
                           for number, box in enumerate([box_a, box_b], start=1)},
        }
    plan = {"id": "one", "idea": "包裹进门", "continuity": "The same courier wearing red.",
            "segments": [{"prompt": text, "mapping": {"carried": "box"}, "no_speech": True}
                         for text in ("Enter the shop.", "Put down the box.")]}
    draft = await patch(client, await client_get(client, draft), rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}], "needs": {},
    }, sample_plans=[plan])
    outputs = {1: [first], 2: [second, second_again]}
    accepted = []

    async def start_sample(*_args, segment, **_kwargs):
        accepted.append(segment)
        return {"status": "completed", "asset_id": outputs[segment].pop(0)}

    monkeypatch.setattr(media, "start_sample", start_sample)
    assembly = AsyncMock(side_effect=[SimpleNamespace(id=joined), SimpleNamespace(id=joined_again)])
    monkeypatch.setattr(light, "motion_assembly", SimpleNamespace(assemble=assembly), raising=False)

    # Before any finished take there is nothing to keep.
    await act(client, draft, "start_sample", sample_id="one", segment=2, expected=409)
    draft = await act(client, draft, "start_sample", sample_id="one")
    assert draft["samples"][0]["asset_id"] == joined and draft["samples"][0]["segments_kept"] is True
    assert "sample_segment_results" not in draft

    draft = await act(client, draft, "start_sample", sample_id="one", segment=2)
    assert accepted == [1, 2, 2]
    assert assembly.await_args.args[1] == [first, second_again]
    assert draft["samples"][0]["asset_id"] == joined_again and not draft["active"]

    # Segment 1 changed on the form: its kept clip no longer matches, so only a whole take will do.
    plans = draft["sample_plans"]
    plans[0]["segments"][0]["prompt"] = "Run into the shop."
    draft = await patch(client, draft, sample_plans=plans)
    refused = await act(client, draft, "start_sample", sample_id="one", segment=2, expected=409)
    assert "第 1 段" in str(refused)
    assert accepted == [1, 2, 2]


async def test_a_sample_shows_what_each_segment_sent_to_the_video_model(client, scenario, monkeypatch):
    from db.models.video_job import VideoJob

    draft, session = await setup(client, scenario, monkeypatch)
    box_a, box_b, first, second, joined = [await asset(scenario, session, "video/mp4") for _ in range(5)]
    photo = await asset(scenario, session, "image/png")
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {
            **row.data, "duration_sec": 30,
            "whiteboxes": {str(number): {"approved": True, "asset_id": box, "status": "completed"}
                           for number, box in enumerate([box_a, box_b], start=1)},
        }
        stamp = datetime.now(timezone.utc)
        for number, box in ((1, box_a), (2, box_b)):
            db.add(VideoJob(id=f"video_part_{number}", user_id=session.user_id, session_id=session.id, kind="segment",
                            idempotency_key=uuid4().hex, status="completed", model="Metaso-MiniMax-H3",
                            output_asset_id=[first, second][number - 1],
                            prompt=f"<Picture 1> 商品\n第 {number} 段提示词", created_at=stamp, updated_at=stamp,
                            request_data={"roles": ["reference_video", "reference_image"], "input_asset_ids": [box, photo],
                                          "duration": 15, "resolution": "768p"}))
    draft = await patch(client, await client_get(client, draft), rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}], "needs": {},
    }, sample_plans=[{
        "id": "one", "idea": "包裹进门", "continuity": "The same courier wearing red.",
        "segments": [{"prompt": text, "mapping": {"carried": "box"}, "no_speech": True}
                     for text in ("Enter the shop.", "Put down the box.")],
    }])

    async def start_sample(*_args, segment, **_kwargs):
        return {"status": "completed", "job_id": f"video_part_{segment}", "asset_id": [first, second][segment - 1]}

    monkeypatch.setattr(media, "start_sample", start_sample)
    monkeypatch.setattr(light, "motion_assembly", SimpleNamespace(assemble=AsyncMock(return_value=SimpleNamespace(id=joined))),
                        raising=False)
    draft = await act(client, draft, "start_sample", sample_id="one")
    sent = draft["samples"][0]["submitted"]
    assert [take["segment"] for take in sent] == [1, 2]
    assert sent[1]["prompt"] == "<Picture 1> 商品\n第 2 段提示词" and sent[1]["duration"] == 15
    assert [(item["role"], item["asset_id"]) for item in sent[1]["inputs"]] == [
        ("reference_video", box_b), ("reference_image", photo)]
    assert all(item["media_url"] for item in sent[1]["inputs"])
    assert sent[0]["output_asset_id"] == first and sent[0]["output_url"]


async def test_segmented_sample_pictures_are_made_once_and_kept_for_a_single_segment(client, scenario, monkeypatch):
    from light import motion_workshop_images as images

    draft, session = await setup(client, scenario, monkeypatch)
    box_a, box_b, *clips = [await asset(scenario, session, "video/mp4") for _ in range(10)]
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {
            **row.data, "duration_sec": 30,
            "whiteboxes": {str(number): {"approved": True, "asset_id": box, "status": "completed"}
                           for number, box in enumerate([box_a, box_b], start=1)},
        }
    draft = await patch(client, await client_get(client, draft), rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}],
        "needs": {"product_image": "required"},
    }, sample_plans=[{
        "id": "one", "idea": "招牌菜", "continuity": "The same chef in white.",
        "segments": [{"prompt": text, "mapping": {"carried": "box"}, "no_speech": True}
                     for text in ("Enter the shop.", "Put down the dish.")],
    }])
    sent = []

    async def start_sample(*args, segment, **_kwargs):
        sent.append((segment, {role: image.get("asset_id") for role, image in args[6].items()}))
        return {"status": "completed", "asset_id": clips.pop(0)}

    monkeypatch.setattr(media, "start_sample", start_sample)
    monkeypatch.setattr(light, "motion_assembly", SimpleNamespace(
        assemble=AsyncMock(side_effect=lambda *_a, **_k: SimpleNamespace(id=clips.pop()))), raising=False)

    draft = await act(client, draft, "start_sample", sample_id="one")
    assert images.start_image.await_count == 1
    picture = sent[0][1]
    assert picture["product_image"]
    draft = await act(client, draft, "start_sample", sample_id="one", segment=2)
    assert not draft.get("step_error") and draft["samples"][0]["status"] == "completed"
    assert images.start_image.await_count == 1
    assert [segment for segment, _ in sent] == [1, 2, 2] and sent[2][1] == picture
    # A whole new take also reuses the picture already made for this brief.
    draft = await act(client, draft, "start_sample", sample_id="one")
    assert images.start_image.await_count == 1 and sent[-1][1] == picture


async def test_pictures_can_be_made_first_and_the_submission_previewed(client, scenario, monkeypatch):
    from light import motion_workshop_images as images

    draft, session = await setup(client, scenario, monkeypatch)
    box_a, box_b, *clips = [await asset(scenario, session, "video/mp4") for _ in range(5)]
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {
            **row.data, "duration_sec": 30,
            "whiteboxes": {str(number): {"approved": True, "asset_id": box, "status": "completed"}
                           for number, box in enumerate([box_a, box_b], start=1)},
        }
    draft = await patch(client, await client_get(client, draft), rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}],
        "needs": {"product_image": "required"},
    }, sample_plans=[{
        "id": "one", "idea": "招牌菜", "continuity": "The same chef in white.",
        "segments": [{"prompt": text, "mapping": {"carried": "box"}, "no_speech": True}
                     for text in ("Enter the shop.", "Put down the dish.")],
    }])
    monkeypatch.setattr(media, "validate_sample", AsyncMock(side_effect=lambda *a, **_k: f"FINAL {a[2]}"))
    route = f"{BASE}/{draft['id']}/samples/one/preview"

    before = (await client.get(route)).json()
    assert [take["segment"] for take in before["takes"]] == [1, 2]
    assert before["takes"][1]["prompt"].startswith("FINAL ") and "Put down the dish." in before["takes"][1]["prompt"]
    assert before["takes"][0]["inputs"][0] == {"role": "reference_video", "asset_id": box_a, "slot": "whitebox",
                                               "media_url": before["takes"][0]["inputs"][0]["media_url"]}
    assert before["takes"][0]["inputs"][1]["pending"] is True and images.start_image.await_count == 0

    started = AsyncMock()
    monkeypatch.setattr(media, "start_sample", started)
    draft = await act(client, draft, "start_sample", sample_id="one", images_only=True)
    assert images.start_image.await_count == 1 and started.await_count == 0
    assert not draft["active"] and not draft["samples"]

    after = (await client.get(route)).json()
    picture = after["takes"][0]["inputs"][1]
    assert picture["asset_id"] and picture["media_url"] and "pending" not in picture
    assert after["takes"][1]["inputs"][1]["asset_id"] == picture["asset_id"]

    async def start_sample(*args, segment, **_kwargs):
        assert args[6]["product_image"]["asset_id"] == picture["asset_id"]
        return {"status": "completed", "asset_id": clips.pop(0)}

    monkeypatch.setattr(media, "start_sample", start_sample)
    monkeypatch.setattr(light, "motion_assembly", SimpleNamespace(
        assemble=AsyncMock(return_value=SimpleNamespace(id=clips[-1]))), raising=False)
    draft = await act(client, draft, "start_sample", sample_id="one")
    assert draft["samples"][0]["status"] == "completed" and images.start_image.await_count == 1
    await act(client, draft, "start_sample", sample_id="one", segment=1, images_only=True, expected=422)


async def test_one_generated_picture_can_be_made_again_on_its_own(client, scenario, monkeypatch):
    from light import motion_workshop_images as images

    draft, session = await setup(client, scenario, monkeypatch)
    box_a, box_b = [await asset(scenario, session, "video/mp4") for _ in range(2)]
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {
            **row.data, "duration_sec": 30,
            "whiteboxes": {str(number): {"approved": True, "asset_id": box, "status": "completed"}
                           for number, box in enumerate([box_a, box_b], start=1)},
        }
    draft = await patch(client, await client_get(client, draft), rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}],
        "needs": {"product_image": "required", "hero_image": "required"},
    }, sample_plans=[{
        "id": "one", "idea": "招牌菜", "continuity": "The same chef in white.",
        "segments": [{"prompt": text, "mapping": {"carried": "box"}, "no_speech": True}
                     for text in ("Enter the shop.", "Put down the dish.")],
    }])
    monkeypatch.setattr(media, "validate_sample", AsyncMock(side_effect=lambda *a, **_k: a[2]))
    route = f"{BASE}/{draft['id']}/samples/one/preview"

    def pictures(preview):
        return {item["slot"]: item.get("asset_id") for item in preview["takes"][0]["inputs"][1:]}

    # One picture alone, before the other exists.
    draft = await act(client, draft, "start_sample", sample_id="one", images_only=True, image_role="hero_image")
    assert images.start_image.await_count == 1
    first = pictures((await client.get(route)).json())
    assert first["hero_image"] and first["product_image"] is None

    draft = await act(client, draft, "start_sample", sample_id="one", images_only=True)
    both = pictures((await client.get(route)).json())
    assert images.start_image.await_count == 2 and both["hero_image"] == first["hero_image"] and both["product_image"]

    draft = await act(client, draft, "start_sample", sample_id="one", images_only=True, image_role="product_image")
    again = pictures((await client.get(route)).json())
    assert images.start_image.await_count == 3
    assert again["hero_image"] == both["hero_image"] and again["product_image"] not in {None, both["product_image"]}

    await act(client, draft, "start_sample", sample_id="one", images_only=True, image_role="picture_9", expected=422)
    await act(client, draft, "start_sample", sample_id="one", image_role="hero_image", expected=422)


async def test_a_generated_picture_follows_its_own_prompt(client, scenario, monkeypatch):
    from light import motion_workshop_images as images

    draft, session = await setup(client, scenario, monkeypatch)
    box_a, box_b = [await asset(scenario, session, "video/mp4") for _ in range(2)]
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {
            **row.data, "duration_sec": 30,
            "whiteboxes": {str(number): {"approved": True, "asset_id": box, "status": "completed"}
                           for number, box in enumerate([box_a, box_b], start=1)},
        }
    plan = {"id": "one", "idea": "招牌菜", "continuity": "The same chef in white.",
            "segments": [{"prompt": text, "mapping": {"carried": "box"}, "no_speech": True}
                         for text in ("Enter the shop.", "Put down the dish.")]}
    draft = await patch(client, await client_get(client, draft), rules={
        **RULES, "segments": [{"action": "进店"}, {"action": "放下物品"}],
        "needs": {"product_image": "required", "hero_image": "required"},
    }, sample_plans=[plan])
    monkeypatch.setattr(media, "validate_sample", AsyncMock(side_effect=lambda *a, **_k: a[2]))
    route = f"{BASE}/{draft['id']}/samples/one/preview"

    def pictures(preview):
        return {item["slot"]: item for item in preview["takes"][0]["inputs"][1:]}

    shown = pictures((await client.get(route)).json())
    assert "The same chef in white." in shown["hero_image"]["generation_prompt"]
    assert shown["hero_image"]["generation_prompt"] == shown["hero_image"]["default_prompt"]
    draft = await act(client, draft, "start_sample", sample_id="one", images_only=True)
    made = pictures((await client.get(route)).json())
    assert images.start_image.await_count == 2

    draft = await patch(client, draft, sample_plans=[{**plan, "image_prompts": {"product_image": "A steaming wok of beef."}}])
    edited = pictures((await client.get(route)).json())
    assert edited["product_image"]["generation_prompt"] == "A steaming wok of beef." and edited["product_image"]["prompt_edited"]
    assert edited["product_image"].get("pending") and edited["hero_image"]["asset_id"] == made["hero_image"]["asset_id"]

    draft = await act(client, draft, "start_sample", sample_id="one", images_only=True)
    assert images.start_image.await_count == 3
    assert images.start_image.await_args.args[1] == "A steaming wok of beef."
    again = pictures((await client.get(route)).json())
    assert again["product_image"]["asset_id"] not in {None, made["product_image"]["asset_id"]}
    assert again["hero_image"]["asset_id"] == made["hero_image"]["asset_id"]


async def test_cut_points_set_each_segments_length_and_one_click_makes_every_whitebox(client, scenario, monkeypatch):
    draft, session = await setup(client, scenario, monkeypatch)
    original, box_a, box_b = [await asset(scenario, session, "video/mp4") for _ in range(3)]
    monkeypatch.setattr(media, "probe_source", AsyncMock(return_value={"duration_sec": 40, "aspect_ratio": "9:16"}),
                        raising=False)
    monkeypatch.setattr(media, "validate_source_segments", AsyncMock())
    jobs = []

    async def start(_ctx, _source, _prompt, seconds, _ratio, _key, *, start_sec, **_kw):
        jobs.append((start_sec, seconds))
        return {"status": "in_progress", "job_id": f"box-{len(jobs)}"}

    async def status(_ctx, job_id):
        return {"status": "completed", "job_id": job_id, "asset_id": {"box-1": box_a, "box-2": box_b}[job_id]}

    monkeypatch.setattr(media, "start_whitebox", start)
    monkeypatch.setattr(media, "status", status)
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(side_effect=lambda *_a, **_k: FACTS))

    # 19 seconds cut at 11: segment 1 is 0-11, segment 2 is 11-19.
    draft = await patch(client, draft, source_asset_id=original, whitebox_prompt="白模", duration_sec=19,
                        start_sec=0, segment_starts=[0, 11])
    for starts in ([0, 3], [0, 16], [0, 10.5]):
        refused = await client.patch(f"{BASE}/{draft['id']}", json={"revision": draft["revision"],
                                                                    "segment_starts": starts})
        assert refused.status_code == 422, starts

    draft = await act(client, draft, "start_whitebox")
    assert jobs == [(0, 11)] and draft["active"]["segment"] == 1
    draft = await act(client, draft, "refresh")
    assert jobs == [(0, 11), (11, 8)] and draft["active"]["segment"] == 2
    draft = await act(client, draft, "refresh")
    assert not draft["active"] and [box["asset_id"] for box in draft["whiteboxes"]] == [box_a, box_b]
