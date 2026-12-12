"""Check a database copy's motion-template exports with the candidate image."""
import argparse
import json
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

from light import motion_workshop
from light.media_templates import _motion_spec
from light.media_motion_spec import MOTION_OSS_PREFIX, MotionSpec
from light.media_video_spec import VideoSpec
from light.mode import LightError
from tool.video_production import MotionTake, VideoInputRef, content_hash
from video.ready import TERMINAL


def rows(directory, name):
    with (directory / f"motion-{name}.jsonl").open(encoding="utf-8") as snapshot:
        for line in snapshot:
            yield json.loads(line)


def check_workshop(row, segments, soundtrack, voice):
    data = row["data"]
    active = data.get("active") or {}
    if active and (active.get("action") not in get_args(motion_workshop.Stage)
                   or not active.get("key") or not active.get("request_id")):
        yield "active operation is missing its action, key or request ID"
    if (active.get("dispatch_deferred") or any(part.get("dispatch_deferred") for part in active.get("parts", []))):
        if not hasattr(motion_workshop, "DRAIN_ACTIONS"):
            yield "deferred workshop operation requires pause-aware dispatch"
    if (data.get("whiteboxes") or len(data.get("segment_starts") or []) > 1
            or data.get("sample_segment_attempts") or active.get("parts")
            or (data.get("duration_sec") or 0) > 15) and not segments:
        yield "multi-segment workshop data requires segment support"
    processing = active.get("soundtrack_processing")
    if data.get("use_original_soundtrack") or processing:
        if not soundtrack:
            yield "original soundtrack draft requires soundtrack support"
        elif processing and not valid_retry_dates(processing):
            yield "soundtrack operation has invalid retry or lease dates"
    if data.get("voice_reference") and not voice:
        yield "voice selection requires voice support"


def check_pin(pin, editions):
    edition = editions.get(pin.get("id"))
    if edition is None:
        yield "pinned motion edition has no readable stored specification"
    try:
        if pin.get("video_spec") is not None and VideoSpec.model_validate(pin["video_spec"]).mode != "motion":
            yield "saved pin has the wrong video mode"
        snapshot = pin.get("motion_spec")
        if snapshot is not None:
            # The session snapshot intentionally excludes the private object keys.
            # Restore placeholders strictly for the candidate's schema checks.
            restored = {**snapshot,
                        "segments": [{"whitebox_key": f"{MOTION_OSS_PREFIX}check/whitebox-{idx}.mp4", **segment}
                                     for idx, segment in enumerate(snapshot["segments"])],
                        "samples": [{"output_key": f"{MOTION_OSS_PREFIX}check/sample-{idx}.mp4", **sample}
                                    for idx, sample in enumerate(snapshot["samples"])]}
            if edition is not None and edition.source is not None:
                restored.setdefault("source", edition.source.model_dump(mode="json"))
            MotionSpec.model_validate(restored)
    except (AttributeError, KeyError, TypeError, ValueError):
        yield "saved motion pin cannot be decoded by this image"


def check_voice_asset(row, voice):
    if not voice:
        yield "stored private voice or merchant recording requires voice support"
        return
    from light import motion_voice

    if row["id"].startswith("asset_motion_voice_"):
        key_prefix = f"assets/{row['user_id']}/{row['id']}/"
        if (row["mime"] not in motion_voice.FORMATS or not row["transient"]
                or not row["session_id"] or not row["workspace_id"] or not row["oss_key"].startswith(key_prefix)):
            yield "private voice asset has invalid scope or format"
    if row["recording"] is not None:
        try:
            asset = SimpleNamespace(**row, meta={motion_voice.MERCHANT_FACTS: row["recording"]})
            checked = motion_voice.merchant_facts(asset)
            if checked:
                kind = motion_voice.asset_format(asset)
                if checked["facts"]["mime"] != motion_voice.MIME[kind] or len(checked["sha256"]) != 64:
                    yield "merchant recording has invalid format or checksum"
        except (AttributeError, KeyError, TypeError, ValueError):
            yield "merchant recording has invalid metadata or ownership"


def valid_retry_dates(state):
    try:
        return all(datetime.fromisoformat(stamp).utcoffset() is not None
                   for key in ("next_retry_at", "lease_until") if (stamp := state.get(key)))
    except (AttributeError, TypeError, ValueError):
        return False


def valid_queue_approval(row, request, edition_ids):
    approval = request.get("motion_queue_approval") or {}
    payload = approval.get("request")
    if (approval.get("edition_id") not in edition_ids or not isinstance(payload, dict)
            or not payload or content_hash(payload) != request["motion_approval_hash"]):
        return False
    try:
        take = MotionTake.model_validate(payload)
        refs = [VideoInputRef(asset_id=asset_id, role=role) for asset_id, role in
                zip(request["input_asset_ids"], request["roles"], strict=True)]
    except (KeyError, TypeError, ValueError):
        return False
    return take.input_assets == refs and take.model == row["model"]


def check_job(row, edition_ids, segments, soundtrack):
    request, result = row["request_data"] or {}, row["result_data"] or {}
    review = result.get("clip_review") or {}
    if request.get("motion_batch") or review or result.get("motion_failure") == "clip_check_unavailable":
        if not segments:
            yield "motion batch or clip review requires segment support"
        elif (review or result.get("motion_failure") == "clip_check_unavailable") and not row["provider_task_id"]:
            yield "clip review is missing its original provider task ID"
    if row["status"] not in TERMINAL:
        # This state also stores ordinary assembly leases and delivery failures.
        processing = result.get("soundtrack_processing") or {}
        uses_soundtrack = (row.get("batch_uses_original_soundtrack") or request.get("motion_soundtrack")
                           or result.get("soundtrack_fallback") or processing.get("soundtrack_failures")
                           or processing.get("use_native"))
        if uses_soundtrack and not soundtrack:
            yield "active soundtrack job requires soundtrack support"
        elif soundtrack and processing and not valid_retry_dates(processing):
            yield "soundtrack job has invalid retry or lease dates"
    if (row["status"] == "waiting_dispatch" and request.get("motion_approval_hash")
            and not valid_queue_approval(row, request, edition_ids)):
        yield "waiting motion job is missing a valid approval snapshot"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshots", type=Path)
    args = parser.parse_args()
    segments = bool(find_spec("light.motion_batch") and find_spec("light.motion_clip_review"))
    soundtrack = bool(find_spec("light.motion_soundtrack"))
    voice = bool(find_spec("light.motion_voice") and "voice_reference" in MotionSpec.model_fields)
    editions = {}
    errors = []
    for row in rows(args.snapshots, "editions"):
        if row["status"] in {"withdrawn", "superseded"} and row["motion_spec"] is None:
            continue
        try:
            decoded = _motion_spec(SimpleNamespace(**row))
        except LightError as exc:
            errors.append(("edition", row["id"], exc.code))
        else:
            if decoded is not None:
                editions[row["id"]] = decoded
                if getattr(decoded, "voice_reference", None) and not voice:
                    errors.append(("edition", row["id"], "voice reference requires voice support"))
    for row in rows(args.snapshots, "session-pins"):
        for field in ("pin", "draft_pin"):
            if row.get(field):
                errors.extend((f"session {field}", row["id"], issue) for issue in check_pin(row[field], editions))
    for row in rows(args.snapshots, "workshops"):
        errors.extend(("workshop", row["id"], issue) for issue in check_workshop(row, segments, soundtrack, voice))
    for row in rows(args.snapshots, "jobs"):
        errors.extend(("job", row["id"], issue) for issue in check_job(row, editions, segments, soundtrack))
    for row in rows(args.snapshots, "voice-assets"):
        errors.extend(("voice asset", row["id"], issue) for issue in check_voice_asset(row, voice))
    for kind, identifier, issue in errors:
        print(f"{kind} {identifier}: {issue}")
    print(f"Voice support: {voice}. Segment support: {segments}. Soundtrack support: {soundtrack}. "
          f"Incompatible records: {len(errors)}.")
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
