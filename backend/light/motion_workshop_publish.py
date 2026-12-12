"""Promote verified workshop media into the existing template review queue."""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select

from core.oss import OssError, OssNotConfigured, get_oss
from db.base import get_db_session
from db.models.media_template import MediaTemplate, MediaTemplateEdition, MediaTemplateSubmission
from db.models.user import User
from light import motion_voice, motion_workshop as workshop, taxonomy
from light.mode import LightError
from light.media_motion_spec import MOTION_OSS_PREFIX, WorkshopSampleReview
from notifications.inbox import add_inbox


async def _copy(oss, asset, key):
    existing = await oss.head_object_info(key)
    stored = existing or await oss.copy(asset.oss_key, key)
    if not stored or stored["size"] != asset.size:
        raise workshop._error("工坊素材归档失败，现有版本不受影响，可以重试。", 503)
    return key


async def withdraw_pending(db, row) -> None:
    from light.media_templates import _require_pending, _review_edition

    # Serialize with the existing reviewer decision on this same family.
    edition, family = await _review_edition(db, row.edition_id, lock=True)
    if (family.id, family.owner_id, family.workspace_id) != (f"mf_{row.id}", row.owner_id, row.workspace_id):
        raise workshop._error("模板归属已变化。")
    _require_pending(edition)
    edition.status = "withdrawn"


def _submission_assets(data):
    whiteboxes = workshop.whiteboxes(data)
    if not all(record and record.get("approved") and workshop._physical_ok(record) for record in whiteboxes):
        raise workshop._error("请先通过白模过检。")
    plans = [workshop._parse(workshop.SamplePlan, value) for value in data.get("sample_plans", [])]
    sample_prompts = {plan.id: plan.check_prompt_dialogue() for plan in plans}
    samples = data.get("samples", {})
    original_soundtrack = bool(data.get("use_original_soundtrack"))
    if not 2 <= len(plans) <= 3 or any(
        not samples.get(plan.id, {}).get("approved")
        or not workshop.dialogue_passed(plan, samples[plan.id], original_soundtrack=original_soundtrack)
        for plan in plans
    ):
        raise workshop._error("提交前需有 2–3 条不同立意的样片通过台词核对和人工检查。")
    plans = [plan.model_copy(update={"prompt": samples[plan.id].get("prompt") or sample_prompts[plan.id]})
             for plan in plans]
    src_id = data.get("source_asset_id")
    whitebox_ids = [record["asset_id"] for record in whiteboxes]
    sample_ids = {plan.id: samples[plan.id]["asset_id"] for plan in plans}
    asset_ids = [src_id, *whitebox_ids, *sample_ids.values()]
    if not src_id or len(set(asset_ids)) != len(asset_ids):
        raise workshop._error("原片、白模和各条样片必须是不同的素材。")
    voice = data.get("voice_reference")
    if voice and all(plan.is_silent() for plan in plans):
        raise LightError("MOTION_WORKSHOP_VOICE_DIALOGUE_REQUIRED",
                         "所有样片都没有对白，请先移除音色参考。", 422)
    requested = {key: "video" for key in asset_ids}
    if voice:
        requested[voice["asset_id"]] = "audio"
    return plans, src_id, whitebox_ids, sample_ids, requested


async def _target(db, row, *, lock: bool = False):
    family_id = f"mf_{row.id}"
    family = await db.get(MediaTemplate, family_id, with_for_update=lock)
    if family is None:
        version = 1
    else:
        if (family.owner_id, family.workspace_id, family.entry_id) != (row.owner_id, row.workspace_id, "video"):
            raise workshop._error("模板归属已变化。")
        previous = await db.get(MediaTemplateEdition, row.edition_id)
        if not previous or previous.template_id != family.id or previous.status not in {"listed", "rejected", "withdrawn"}:
            raise workshop._error("前一个版本的审核状态已变化，请刷新。")
        version = (await db.scalar(select(func.max(MediaTemplateEdition.version)).where(
            MediaTemplateEdition.template_id == family.id))) + 1
    return family_id, family, version


def _voice_changed() -> LightError:
    return LightError("MOTION_WORKSHOP_VOICE_CHANGED", "音色参考文件已变更，请重新选择并检查样片。", 409)


async def _classification(db, data, plans):
    draft_spec = workshop.specification(data, plans)
    known = await taxonomy.for_write(db)
    scene = data.get("scene")
    # Older drafts stored a single industry in the rules' scope.
    chosen = data.get("industries") or ([] if draft_spec.scope == "general" else [draft_spec.scope])
    filed = known.filed_under(list(chosen))
    typed = known.typed_under("video", list(data.get("scenes") or ([scene] if scene else [])))
    if typed is None or filed is None:
        raise workshop._error("请选择有效的视频类型和适用行业。", 422)
    return filed, typed


async def prepare_voice_archive(user_id, workspace_id, draft_id, body) -> dict | None:
    async with get_db_session() as db:
        row = await workshop._owned(db, user_id, workspace_id, draft_id)
        data = row.data
        voice = data.get("voice_reference")
        if (not voice or body.request_id in {data.get("last_request"), (data.get("active") or {}).get("request_id")}
                or body.request_id in data.get("sample_image_attempts", {})):
            return None
        await workshop._require_editable(db, row, body.revision)
        plans, _, _, _, requested = _submission_assets(data)
        await _classification(db, data, plans)
        asset = (await workshop._assets(db, row, requested))[voice["asset_id"]]
        _, _, version = await _target(db, row)
        edition_id = f"mt_{row.id}_{version}"

    checked, audio = await motion_voice.check_workshop_voice(asset)
    if (any(voice[field] != checked[field] for field in ("duration_sec", "mime", "extension"))
            or (voice.get("sha256") and voice["sha256"] != checked["sha256"])
            or (voice.get("etag") and voice["etag"] != checked["etag"])):
        raise _voice_changed()
    key = f"{MOTION_OSS_PREFIX}{edition_id}/voice/{asset.id}-{checked['sha256']}.{checked['extension']}"
    try:
        oss = get_oss()
        # The archive contains the exact bytes that were probed. Its OSS ETag
        # may differ from the upload's multipart ETag even for identical bytes.
        etag = await oss.put_object(key, audio, content_type=checked["mime"], forbid_overwrite=True, internal=True)
        if not etag and await motion_voice.read_voice_bytes(oss, key, asset.size) != audio:
            raise _voice_changed()
    except (OssError, OssNotConfigured) as exc:
        raise LightError("MOTION_WORKSHOP_VOICE_UNAVAILABLE", motion_voice.UNAVAILABLE_ERROR, 503) from exc
    return {"asset": motion_voice.asset_signature(asset), "edition_id": edition_id, "selection": voice,
            "reference": {"key": key, "mime": checked["mime"], "duration_sec": checked["duration_sec"]}}


def _soundtrack_selection(row, asset) -> tuple:
    data = row.data
    return (row.revision, row.session_id, asset.id, asset.oss_key, asset.mime, asset.size,
            tuple(workshop.segment_starts(data)), data["duration_sec"])


async def prepare_soundtrack_check(user_id, workspace_id, draft_id, body) -> tuple | None:
    async with get_db_session() as db:
        row = await workshop._owned(db, user_id, workspace_id, draft_id)
        data = row.data
        if (not data.get("use_original_soundtrack")
                or body.request_id in {data.get("last_request"), (data.get("active") or {}).get("request_id")}
                or body.request_id in data.get("sample_image_attempts", {})):
            return None
        await workshop._require_editable(db, row, body.revision)
        await workshop._ctx(db, row)
        _, src_id, _, _, _ = _submission_assets(data)
        asset = (await workshop._assets(db, row, {src_id: "video"}))[src_id]
        checked = _soundtrack_selection(row, asset)
        oss_key = asset.oss_key
    await workshop._check_soundtrack_asset(oss_key, data)
    return checked


async def submit(db, row, data, *, voice_archive: dict | None = None,
                 soundtrack_check: tuple | None = None) -> str:
    plans, src_id, whitebox_ids, sample_ids, requested = _submission_assets(data)
    samples = data["samples"]
    original_soundtrack = bool(data.get("use_original_soundtrack"))
    if original_soundtrack:
        await workshop._ctx(db, row)
    await taxonomy.lock_edit(db)
    filed, typed = await _classification(db, data, plans)
    data = {**data, "rules": {**data["rules"], "scope": filed[0] if len(filed) == 1 else "general"}}
    owned = await workshop._assets(db, row, requested, lock=True)
    if original_soundtrack and soundtrack_check != _soundtrack_selection(row, owned[src_id]):
        raise workshop._error("原片或音轨选区已变化，请刷新草稿后再提交。", 409)
    family_id, family, version = await _target(db, row, lock=True)
    if family is None:
        db.add(MediaTemplate(id=family_id, owner_id=row.owner_id, workspace_id=row.workspace_id, entry_id="video"))

    edition_id = f"mt_{row.id}_{version}"
    prefix = f"{MOTION_OSS_PREFIX}{edition_id}"
    source = {"original_key": f"{prefix}/source/{src_id}", "whitebox_prompt": data["whitebox_prompt"],
              "whitebox_model": workshop._whitebox_model(data)}
    if len(whitebox_ids) > 1:
        source["segment_starts"] = workshop.segment_starts(data)
    keys = {"whiteboxes": [f"{prefix}/whitebox/{asset_id}.mp4" for asset_id in whitebox_ids], "source": source,
            "samples": {plan_id: f"{prefix}/samples/{asset_id}.mp4" for plan_id, asset_id in sample_ids.items()}}
    if voice := data.get("voice_reference"):
        if (not voice_archive or voice_archive["edition_id"] != edition_id or voice_archive["selection"] != voice
                or voice_archive["asset"] != motion_voice.asset_signature(owned[voice["asset_id"]])):
            raise _voice_changed()
        keys["voice_reference"] = voice_archive["reference"]
    # Validate the final public/private projection before archiving video assets.
    spec = workshop.specification(data, plans, keys=keys)
    for plan, sample in zip(plans, spec.samples, strict=True):
        record = samples[plan.id]
        sample.workshop_image_sources = record.get("image_sources", {})
        if not original_soundtrack and (override := record.get("dialogue_override")):
            sample.workshop_review = WorkshopSampleReview(
                sample_id=plan.id, idea=plan.idea, expected_dialogue=plan.expected_dialogue(),
                transcript=record["transcript"], dialogue_override=override,
            )
    oss = get_oss()
    await _copy(oss, owned[src_id], source["original_key"])
    for asset_id, key in zip(whitebox_ids, keys["whiteboxes"], strict=True):
        await _copy(oss, owned[asset_id], key)
    for plan_id, asset_id in sample_ids.items():
        await _copy(oss, owned[asset_id], keys["samples"][plan_id])

    first = plans[0]
    stamp = datetime.now(timezone.utc)
    edition = MediaTemplateEdition(
        id=edition_id, template_id=family_id, version=version, source_session_id=row.session_id,
        source_asset_id=sample_ids[first.id], title=row.title, recipe=spec.core, video_spec=spec.video_spec(),
        motion_spec=spec.model_dump(mode="json"), tags=data.get("tags", []),
        industries=filed, status="pending", scene=typed[0], scenes=typed,
        preview_key=keys["samples"][first.id], preview_mime="video/mp4", created_at=stamp, submitted_at=stamp,
    )
    db.add(edition)
    await db.flush()
    db.add(MediaTemplateSubmission(edition_id=edition_id))
    reviewers = await db.execute(select(User.id, User.default_workspace_id).where(
        User.role == "admin", User.is_active.is_(True), User.is_deleted.is_(False),
    ))
    for reviewer_id, workspace_id in reviewers:
        if workspace_id:
            await add_inbox(db, workspace_id=workspace_id, user_id=reviewer_id, kind="media_template_pending",
                            title="有媒体模板待审核", body=f"《{row.title}》v{version}",
                            source_key=f"media-template:pending:{edition_id}", link={"kind": "admin_media_templates"})
    return edition_id
