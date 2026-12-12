"""Check a database copy's motion-template exports with the candidate image."""
import argparse
import json
from datetime import datetime
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from typing import get_args

from light.media_templates import _motion_spec
from light.mode import LightError
from light.motion_workshop import Stage
from tool.video_production import MotionTake, VideoInputRef, content_hash


def rows(directory, name):
    with (directory / f"motion-{name}.jsonl").open(encoding="utf-8") as snapshot:
        for line in snapshot:
            yield json.loads(line)


def check_workshop(row, segments, soundtrack):
    data = row["data"]
    active = data.get("active") or {}
    if active and (active.get("action") not in get_args(Stage)
                   or not active.get("key") or not active.get("request_id")):
        yield "active operation is missing its action, key or request ID"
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
    processing = result.get("soundtrack_processing")
    if request.get("motion_soundtrack") or processing or result.get("soundtrack_fallback"):
        if not soundtrack:
            yield "soundtrack job requires soundtrack support"
        elif processing and not valid_retry_dates(processing):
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
    edition_ids = set()
    errors = []
    for row in rows(args.snapshots, "editions"):
        if row["status"] in {"withdrawn", "superseded"} and row["motion_spec"] is None:
            continue
        try:
            _motion_spec(SimpleNamespace(**row))
        except LightError as exc:
            errors.append(("edition", row["id"], exc.code))
        else:
            edition_ids.add(row["id"])
    for row in rows(args.snapshots, "workshops"):
        errors.extend(("workshop", row["id"], issue) for issue in check_workshop(row, segments, soundtrack))
    for row in rows(args.snapshots, "jobs"):
        errors.extend(("job", row["id"], issue) for issue in check_job(row, edition_ids, segments, soundtrack))
    for kind, identifier, issue in errors:
        print(f"{kind} {identifier}: {issue}")
    print(f"Segment support: {segments}. Soundtrack support: {soundtrack}. Incompatible records: {len(errors)}.")
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
