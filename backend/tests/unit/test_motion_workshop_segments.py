"""A multi-segment workshop take uses the same assets throughout and recovers each segment separately."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import light
from db.base import get_db_session
from db.models.media_template import MediaTemplateEdition
from db.models.motion_workshop import MotionWorkshop
from light import media_templates, motion_admissions, motion_voice, motion_workshop, motion_workshop_media as media
from light.mode import LightError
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


async def test_short_legacy_draft_survives_but_new_custom_duration_is_rejected(client, scenario, monkeypatch):
    draft, _ = await setup(client, scenario, monkeypatch)
    route = f"{BASE}/{draft['id']}"
    rejected = await client.patch(route, json={"revision": draft["revision"], "duration_sec": 12})
    assert rejected.status_code == 422
    async with get_db_session() as db:
        row = await db.get(MotionWorkshop, draft["id"])
        row.data = {**row.data, "duration_sec": 12}
    legacy = await client_get(client, draft)
    assert (await patch(client, legacy, duration_sec=12, title="旧模板"))["duration_sec"] == 12
    invalid_starts = await client.patch(route, json={"revision": legacy["revision"] + 1, "duration_sec": 30,
                                                    "segment_starts": [0, 0]})
    assert invalid_starts.status_code == 422


async def test_each_whitebox_gets_its_own_cut_and_approval_and_sample_retries_only_failed_segment(client, scenario, monkeypatch):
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
    monkeypatch.setattr(media, "start_whitebox", start)
    monkeypatch.setattr(media, "inspect_whitebox", AsyncMock(
        side_effect=lambda *_args, retain_source_audio: {**FACTS, "has_audio": retain_source_audio},
    ))
    monkeypatch.setattr(media, "transcribe", AsyncMock(return_value={"status": "completed", "text": "看我进店。"}))
    assembly = AsyncMock(side_effect=[SimpleNamespace(id=joined), SimpleNamespace(id=other_joined)])
    monkeypatch.setattr(light, "motion_assembly", SimpleNamespace(assemble=assembly), raising=False)
    draft = await patch(client, draft, source_asset_id=original, whitebox_prompt="保密白模提示词",
                        scene="story", duration_sec=30, start_sec=2, segment_starts=[2, 18.7], retain_source_audio=True,
                        voice_reference={"kind": "upload", "asset_id": voice})
    await act(client, draft, "start_whitebox", expected=422)
    draft = await act(client, draft, "start_whitebox", segment=1)
    draft = await act(client, draft, "review_whitebox", segment=1, approved=True)
    await act(client, draft, "draft_rules", expected=409)
    draft = await act(client, draft, "start_whitebox", segment=2)
    draft = await act(client, draft, "review_whitebox", segment=2, approved=True)
    assert [entry["asset_id"] for entry in draft["whiteboxes"]] == [box_a, box_b]
    assert [call.kwargs["start_sec"] for call in start.await_args_list] == [2, 18.7]
    assert [call.args[3] for call in start.await_args_list] == [15, 15]
    assert all(call.kwargs["retain_source_audio"] is True for call in start.await_args_list)
    assert all(call.args[2] == [2, 18.7] for call in source.await_args_list)

    def plan(sample_id, idea):
        return {"id": sample_id, "idea": idea, "hero_image_id": hero, "product_image_id": product,
                "continuity": "Same person in denim, same red shop.", "segments": [
                    {"prompt": "Enter the shop.", "mapping": {"carried": "basket"},
                     "spoken_lines": [{"speaker": "hero", "text": "看我进店。"}]},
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
        assert voice_asset_id == (voice if segment == 1 else None)
        assert spec.segments[segment - 1].has_audio is True
        started.append(segment)
        submitted[f"job-{len(started)}"] = segment
        assert len(peers) == 1 and peers[0] != key
        assert whitebox == [box_a, box_b][segment - 1]
        assert spec.segments[segment - 1].duration_sec == 15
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
    draft = await act(client, retry, "start_sample", sample_id="one")
    assert started == [1, 2, 2]
    assert draft["samples"][0]["asset_id"] == joined
    assert assembly.await_args.args[1] == [first, second]
    assert assembly.await_args.kwargs["private"] and assembly.await_args.kwargs["duration"] == 30
    draft = await act(client, draft, "transcribe_sample", sample_id="one")
    draft = await act(client, draft, "review_sample", sample_id="one", approved=True)
    draft = await act(client, draft, "start_sample", sample_id="two")
    draft = await act(client, draft, "transcribe_sample", sample_id="two")
    draft = await act(client, draft, "review_sample", sample_id="two", approved=True)
    pending = await act(client, draft, "submit")
    async with get_db_session() as db:
        edition = await db.get(MediaTemplateEdition, pending["edition_id"])
        assert edition.video_spec["duration_sec"] == 30
        assert edition.video_spec["shot_spans"] == [[0.0, 15.0], [15.0, 30.0]]
        assert edition.motion_spec["source"]["segment_starts"] == [2, 18.7]
        assert len({segment["whitebox_key"] for segment in edition.motion_spec["segments"]}) == 2
        pin = await media_templates.pin(db, edition, "video")
        assert pin["motion_spec"]["segments"][1]["action"] == "放下物品"
        assert all(part["has_audio"] is True for part in pin["motion_spec"]["segments"])
        assert edition.motion_spec["voice_reference"]["duration_sec"] == 3
        assert "<d>[Chinese]" in pin["motion_spec"]["samples"][0]["segments"][0]["prompt"]
        assert pin["motion_spec"]["samples"][0]["continuity"] == "Same person in denim, same red shop."
        assert all(secret not in repr(pin) for secret in ("whitebox_key", "segment_starts", "voice_reference", "保密白模提示词"))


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
