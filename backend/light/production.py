"""Guided production state, saved on the same row as the Agent conversation."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import JSON, func, or_, select, type_coerce, update

from agent.inbox import accept_inbox_item_locked, schedule_inbox_wake
from agent.vision import supports_vision
from assistant.commands import _authority, accept_task_command, task_command_transaction
from assistant.identities import inbox_key
from assistant.policy import lock_actor
from assets.service import owned_ready_query
from bus import bus
from bus.events import SESSION_TITLE
from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_TIER, PRODUCT_CHAT_VARIANT
from db.base import get_db_session
from db.models.agent_inbox import AgentInboxItem
from db.models.assistant import AssistantTask
from db.models.file_asset import FileAsset
from db.models.light_example import LightExample
from db.models.message import Message
from db.models.part import Part
from db.models.question import QuestionCheckpoint
from db.models.session import Session
from db.models.video_job import VideoJob
from light import media_templates, media_video_spec, motion_adaptation, motion_admissions, production_form as forms, video_templates
from light import commercial_plan, examples, h3_recipes, product_story_plan, production_music, remake_case, shortcut_plan, shot_editor, silk_road, video_language, video_tiers, wan_story
from light.mode import LightError
from light.production_title import production_title
from session.agent_event_log import prepare_agent_event_write
from session.internal_parts import _lock_fenced
from tool.video_template import GALLERY_WISHES, GALLERY_WISHES_VERSION

_IN_FLIGHT = {"waiting_dispatch", "queued", "submitting", "in_progress", "generating", "finalizing", "transfer_failed"}
_COMPOSITIONS = {"compose", "render"}
_BUSY = {"working", "blocked"}
_ENTRY_IDS = tuple(forms.TEMPLATES)
_DRAFT = "_mobile_draft"
_DRAFT_SESSION_FIELDS = ("title", "light_example_id", "model", "variant", "video_model", "video_resolution")


def _owned(user_id: str, workspace_id: str, *, include_legacy: bool = False):
    query = select(Session).where(
        Session.user_id == user_id, Session.workspace_id == workspace_id, Session.is_deleted.is_(False),
        Session.kind == "normal", Session.light_entry.in_(_ENTRY_IDS),
    )
    return query if include_legacy else query.where(Session.light_production.is_not(None))


def _not_found():
    return LightError("LIGHT_PRODUCTION_NOT_FOUND", "Production not found", 404)


async def _lock(db, session_id: str, user_id: str, workspace_id: str, *, run_fence=None, write_started=False):
    try:
        row = await prepare_agent_event_write(
            db, session_id=session_id, user_id=user_id, run_fence=run_fence,
            **({"write_started": True} if write_started else {}),
        )
    except LookupError as exc:
        raise _not_found() from exc
    return _require_form(row, workspace_id)


def _require_form(row: Session, workspace_id: str) -> Session:
    if row.workspace_id != workspace_id or not row.light_production or row.is_deleted:
        raise _not_found()
    return row


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _form(row: Session) -> dict:
    form = row.light_production or forms.initial_form(row.light_entry, "", "")
    if row.light_entry == "video":
        form = forms.promote_legacy_gallery_copy(form)
        if not form.get("run") and ("perfect_film" not in form or "output_language" not in form):
            form = {"perfect_film": False, "output_language": "", **form}
        if "voice_id" in form:
            return {key: value for key, value in form.items() if key != "voice_id"}
    return form


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def _start_form(user_id: str, workspace_id: str, body: forms.StartForm, lang: str | None, *, save: bool):
    from auth.quota import check_session_quota
    from core.config import get_config
    from light.entries import light_entries
    from light.mode import _workspace_facts, availability
    from store.service import get_store, preview_shop_name

    entry = light_entries(lang).entry(body.entry_id)
    if entry is None:
        raise _not_found()
    state = availability(entry, await _workspace_facts(workspace_id))
    if state != "ok":
        raise LightError("LIGHT_ENTRY_UNAVAILABLE", "Production is unavailable", 409, availability=state)
    config = get_config()
    if save:
        await check_session_quota(user_id, config)
        name = ((await get_store(workspace_id, user_id)) or {}).get("name") or ""
    else:
        name = await preview_shop_name(workspace_id, user_id)
    form = forms.with_template_first(forms.initial_form(body.entry_id, name[:80], body.brief), body)
    template = form["template"]
    tiers = video_tiers.available_tiers(config) if body.entry_id in {"video", "footage_edit"} else []
    if tiers:
        form["video_tier"], resolution = video_tiers.default_selection(config, tiers, template=template)
        if resolution:
            form["video_resolution"] = resolution
    return form, body.brief or entry.title, tiers


async def preview(user_id: str, workspace_id: str, body: forms.StartForm, lang: str | None) -> dict:
    from core.config import get_config

    form, title, tiers = await _start_form(user_id, workspace_id, body, lang, save=False)
    return {**form, "entry_id": body.entry_id, "title": title, "status": "draft", "available_video_tiers": tiers,
            "chat_model": PRODUCT_CHAT_MODEL, "chat_model_source": "platform",
            "chat_tier": PRODUCT_CHAT_TIER, "chat_vision_supported": supports_vision(PRODUCT_CHAT_MODEL),
            **video_tiers.option_rows(get_config(), tiers, template=form["template"]),
            **({"gallery_wishes_available": bool(tiers) if get_config().model_tiers.product_video
                else video_tiers.comfyui_fast_available(get_config())}
               if body.entry_id == "video" else {})}


async def create(user_id: str, workspace_id: str, body: forms.StartForm, lang: str | None, *,
                 trial: dict | None = None, on_created=None, draft_token: str | None = None) -> dict:
    from agent.agent import default_agent_name
    from session.session import create_session

    if motion_adaptation.pinned({"media_template": trial}):
        motion_admissions.require_open()
    form, title, _ = await _start_form(user_id, workspace_id, body, lang, save=True)
    if draft_token:
        form[_DRAFT] = {"token": draft_token, "new": True}
        if body.entry_id == "video":
            form["video_duration"] = 0
    from core.config import get_config

    async def initialize(db, session):
        if form.get("video_resolution"):
            session.video_model, session.video_resolution = video_tiers.resolve_tier(
                form["video_tier"], form["video_resolution"], config=get_config())
        if on_created is not None:
            await on_created(db, session)
    if trial:
        form.update(media_template=trial, media_template_trial=True)
        title = trial["title"]
    session = await create_session(
        model=PRODUCT_CHAT_MODEL, variant=PRODUCT_CHAT_VARIANT,
        agent=default_agent_name(), title=title, user_id=user_id,
        workspace_id=workspace_id, light_entry=body.entry_id,
        light_production=form,
        on_created=initialize if form.get("video_resolution") or (trial and on_created) else None,
        **({"visibility": "private"} if trial else {}),
    )
    return await get(user_id, workspace_id, session.id)


def _media_matches(entry: str, mime: str) -> bool:
    return mime.startswith("image/") if entry in forms.IMAGE_ENTRIES else mime.startswith(("image/", "video/"))


async def _require_reference(db, entry_id: str, example_id: str):
    if example_id.startswith(media_templates.PREFIX):
        return (await media_templates.public_edition(db, entry_id, example_id))[0]
    if entry_id == "video" and example_id.startswith(media_templates.BUILTIN_PREFIX):
        media_templates.builtin_card(example_id.removeprefix(media_templates.BUILTIN_PREFIX))
        return None
    if entry_id == "video" and example_id.startswith(video_templates.PREFIX):
        return await video_templates.resolve(db, example_id)
    if not examples.is_production_reference(await db.get(LightExample, example_id), entry_id):
        raise LightError("LIGHT_PRODUCTION_EXAMPLE_UNAVAILABLE", "This reference example is unavailable.", 409)


async def _validate_fields(db, row: Session, changes: dict, *, checked_recording: dict | None = None) -> None:
    if motion_adaptation.pinned(row.light_production) or motion_adaptation.pinned(changes):
        motion_admissions.require_open()
    if row.light_production.get("media_template_trial") and {"template", "reference_example_id"} & changes.keys():
        raise LightError("MEDIA_TEMPLATE_STATE", "试做必须使用已选定的模板版本。", 409)
    if {"perfect_film", "video_duration"} & changes.keys() and row.light_entry != "video":
        raise LightError("LIGHT_PRODUCTION_STATE", "These settings apply to generated video.", 422)
    if "replace_same_dishes" in changes and row.light_entry != "menu":
        raise LightError("LIGHT_PRODUCTION_DISHES", "Same-name import settings apply to menus.", 422)
    if "template" in changes:
        template = changes["template"]
        if template not in forms.TEMPLATES[row.light_entry]:
            raise LightError("LIGHT_PRODUCTION_TEMPLATE", "Invalid template for this production")
        if (row.light_entry == "video" and template in forms.RETIRED_VIDEO_TEMPLATES
                and template != _form(row)["template"]):
            raise LightError("LIGHT_PRODUCTION_TEMPLATE_RETIRED", "This template is no longer offered.", 409)
    if {"video_tier", "video_resolution"} & changes.keys():
        from core.config import get_config

        config = get_config()
        form = _form(row)
        motion_edition = motion_adaptation.after_edit(form, changes)
        if motion_edition:
            motion_adaptation.settings(config, motion_edition, changes.get("video_resolution"))
        else:
            template = changes.get("template", form["template"])
            selected, _ = video_tiers.saved_selection(config, form, row.video_model, row.video_resolution)
            tier = changes.get("video_tier", selected)
            if (row.light_entry != "footage_edit"
                    and (row.light_entry != "video" or (not config.model_tiers.product_video
                                                         and template not in forms.VIDEO_TIER_TEMPLATES))):
                raise LightError("LIGHT_VIDEO_TIER_UNAVAILABLE", "The selected video model is unavailable.", 409)
            if (config.model_tiers.product_video or template in video_tiers.COMFYUI_INCOMPATIBLE_TEMPLATES
                    ) and tier not in video_tiers.available_tiers(config, template=template):
                raise LightError("LIGHT_VIDEO_TIER_UNAVAILABLE", "The selected video model is unavailable for this template.", 409)
            if config.model_tiers.product_video:
                video_tiers.resolve_tier(tier, changes.get("video_resolution"), config=config, template=template)
    if {"poster_title", "poster_subtitle"} & changes.keys() and row.light_entry != "poster":
        raise LightError("LIGHT_PRODUCTION_POSTER", "Only posters have a headline field")
    if (len(changes.get("reference_copy") or "") > forms.REFERENCE_COPY_LIMIT
            and changes.get("template", _form(row)["template"]) != GALLERY_WISHES):
        raise LightError("LIGHT_PRODUCTION_COPY", f"Keep the reference copy within {forms.REFERENCE_COPY_LIMIT} characters.", 422)
    if "promotion_brief" in changes and row.light_entry not in {"video", "footage_edit"}:
        raise LightError("LIGHT_PRODUCTION_PROMOTION", "Promotion details are available for video productions.")
    if "redo_narration" in changes and row.light_entry != "footage_edit":
        raise LightError("PRODUCTION_NARRATION_STATE", "Narration replacement requires original footage.")
    if "music_style" in changes and row.light_entry != "video":
        raise LightError("PRODUCTION_MUSIC_STATE", "This music setting requires an AI video.")
    if "voice_id" in changes:
        selected = changes["voice_id"]
        if row.light_entry != "footage_edit" or (
                selected and selected != "none" and not selected.startswith(("system:", "voice:"))):
            raise LightError("PRODUCTION_VOICE_UNAVAILABLE", "Choose an available voice.")
    if "dishes" in changes and row.light_entry != "menu":
        raise LightError("LIGHT_PRODUCTION_DISHES", "Only menus have dish rows")
    if "creative_effects" in changes and row.light_entry != "footage_edit":
        raise LightError("LIGHT_PRODUCTION_STATE", "Creative inserts are only available for footage edits")
    if "asset_ids" in changes:
        assets = (await db.scalars(owned_ready_query(row.user_id, row.workspace_id)
                                   .where(FileAsset.id.in_(changes["asset_ids"])))).all()
        voice_assets = [asset for asset in assets if asset.mime.startswith("audio/")]
        if voice_assets and row.light_entry == "video" and motion_adaptation.after_edit(_form(row), changes):
            from light import motion_voice

            if len(voice_assets) != 1 or voice_assets[0].source != "user":
                raise LightError("LIGHT_PRODUCTION_VOICE_OWNER", "请在本次制作里选择一份自己上传的录音。", 422)
            recording = voice_assets[0]
            if checked_recording:
                current = await db.get(FileAsset, recording.id, with_for_update=True, populate_existing=True)
                if (not current or current.is_deleted or current.status != "ready" or current.source != "user"
                        or (current.user_id, current.workspace_id) != (row.user_id, row.workspace_id)):
                    raise LightError("LIGHT_PRODUCTION_VOICE_OWNER", "请在本次制作里选择一份自己上传的录音。", 422)
                motion_voice.save_merchant_facts(current, checked_recording)
            elif (recording.id not in _form(row).get("asset_ids", [])
                  and not motion_voice.merchant_facts(recording)):
                raise LightError("LIGHT_PRODUCTION_VOICE_OWNER", "请在本次制作里选择一份自己上传的录音。", 422)
            assets = [asset for asset in assets if asset not in voice_assets]
        else:
            voice_assets = []
        if len(assets) + len(voice_assets) != len(changes["asset_ids"]) or any(
            not _media_matches(row.light_entry, asset.mime) for asset in assets
        ):
            raise LightError("LIGHT_PRODUCTION_ASSET", "A material is missing or unsupported")


def _apply(row: Session, changes: dict, *, from_agent: bool = False) -> None:
    form = dict(_form(row))
    changes = {key: value for key, value in changes.items()
               if key not in ("chat_model", "chat_tier", "chat_model_override", "_resolved_chat_choice")}
    video_selection = None
    if {"video_tier", "video_resolution"} & changes.keys():
        from core.config import get_config

        config = get_config()
        motion_edition = motion_adaptation.after_edit(form, changes)
        if motion_edition:
            model, resolution, _ = motion_adaptation.settings(config, motion_edition, changes.get("video_resolution"))
            video_selection = (model, resolution)
            changes = {**changes, "video_tier": motion_adaptation.TIER, "video_resolution": resolution}
        elif config.model_tiers.product_video:
            selected, _ = video_tiers.saved_selection(config, form, row.video_model, row.video_resolution)
            tier = changes.get("video_tier", selected)
            video_selection = video_tiers.resolve_tier(tier, changes.get("video_resolution"), config=config,
                                                       template=changes.get("template", form["template"]))
            changes = {**changes, "video_tier": tier, "video_resolution": video_selection[1]}
    actual = {key: value for key, value in changes.items()
              if key != "reference_example_id" and form.get(key) != value}
    if video_selection and video_selection != (row.video_model, row.video_resolution):
        actual.update(video_tier=changes["video_tier"], video_resolution=changes["video_resolution"])
    reference_id = row.light_example_id
    if "reference_example_id" in changes:
        reference_id = changes["reference_example_id"] or None
    elif "template" in changes:
        reference_id = None
    if "template" in actual or "video_tier" in actual:
        form.pop("agent_recipe", None)
    reference_changed = reference_id != row.light_example_id
    if reference_changed:
        form.pop("media_template", None)
        if "template_ref" not in actual:
            form.pop("agent_recipe", None)
            form.pop("template_ref", None)
            form.pop("template_recipe", None)
        if motion_adaptation.pinned(actual) and "video_resolution" not in actual:
            form.pop("video_resolution", None)
    if not actual and not reference_changed:
        return
    form.pop("motion_adaptation", None)
    row.light_example_id = reference_id
    form.update(actual)
    if reference_changed or {"template", "output_language", "video_duration"} & actual.keys():
        form["remake_prepared_for"] = None
        form.pop("remake_adaptation", None)
    if row.light_entry == "poster" and form["page"] == "materials" and {"poster_title", "script"} & actual.keys():
        form.pop("poster_brief", None)
    if {"asset_ids", "shop", "template", "keep_original", "promotion_brief", "output_language"}.intersection(actual):
        form.pop("narration_draft", None)
        form.pop("narration_preview", None)
    elif {"voice_id", "redo_narration"}.intersection(actual):
        form.pop("narration_preview", None)
    if {"video_tier", "video_resolution"} & actual.keys():
        row.video_model, row.video_resolution = video_selection or video_tiers.resolve_tier(form["video_tier"])
        if (form["template"] == silk_road.TEMPLATE
                and not (form.get("remake_adaptation") or {}).get("world")):
            form["remake_prepared_for"] = None
    form["revision"] += 1
    if reference_changed or any(key != "page" for key in actual):
        form["edited_at"] = _now().isoformat()
    if from_agent:
        form["agent_revision"] = form["revision"]
    row.light_production = form
    row.updated_at = _now()


def _check_revision(form: dict, revision: int):
    if form["revision"] != revision:
        raise LightError("LIGHT_PRODUCTION_CHANGED", "The production changed. Reload its latest draft.", 409)


def _shot_progress(run, jobs, phase):
    prefix = run.get("job_prefix")
    plan = run.get("remake_adaptation") or {}
    if (run.get("action") != "render" or not prefix or not isinstance(plan, dict)
            or plan.get("format") not in {"shot-list-v2", silk_road.FORMAT, *product_story_plan.FORMATS}
            or phase not in {"wan_shots", "wan_edit", "compose"}):
        return None
    total = wan_story.shot_count(run)
    indices = range(1, total + 1)
    reviewed = {cut["shot"] for cut in run.get("wan_cuts") or [] if cut.get("shot") in indices}
    if plan.get("format") == commercial_plan.FORMAT:
        decisions = run.get("director_decisions") or {}
        replaced = {item["replaces_review"] for item in decisions.values() if item.get("replaces_review")}
        for key, decision in decisions.items():
            take = decision.get("cut") or {}
            if key not in replaced and decision.get("ok") and take.get("review_board") and take.get("shot") in indices:
                reviewed.add(take["shot"])
    filmed = set(reviewed)
    retaking = set()
    detail = "wan_quality" if phase == "wan_edit" and run.get("wan_quality") else phase
    final_key = run.get("wan_final_key")
    for job in jobs:
        key = job.idempotency_key or ""
        if not key.startswith(prefix + ":"):
            continue
        if (phase == "compose" and job.kind in _COMPOSITIONS and job.status == "completed" and job.output_asset_id
                and final_key and (key == final_key or key.startswith(final_key + ":retry:"))):
            detail = "wan_delivery"
        if job.kind != "segment":
            continue
        index = (job.request_data or {}).get("shot")
        if index not in indices:
            continue
        revision = product_story_plan.repair_for(run, index).get("revision")
        if revision and not key.startswith(f"{prefix}:shot{index}:repair:{revision}:") and key != f"{prefix}:shot{index}:repair:{revision}":
            continue
        if job.status == "completed" and job.output_asset_id:
            filmed.add(index)
        elif job.status in _IN_FLIGHT:
            take = key.rsplit(":", 1)[-1]
            commercial_retake = (plan.get("format") == commercial_plan.FORMAT and take.isdecimal()
                                 and (int(take) > 1 or index in reviewed))
            if commercial_retake or revision or key.startswith((f"{prefix}:shot{index}:retake:", f"{prefix}:quality-")):
                retaking.add(index)
    return {"total": total, "filmed": len(filmed), "reviewed": len(reviewed), "retaking": len(retaking), "phase": detail}


def _work_view(row: Session, receipt, jobs: list, output, question: bool) -> dict:
    form = _form(row)
    run = form.get("run") or {}
    action = run.get("action")
    active_states = _IN_FLIGHT.intersection(job.status for job in jobs)
    waiting_dispatch = "waiting_dispatch" in active_states
    # Existing mobile builds poll working and translate the agent phase locally.
    if active_states == {"waiting_dispatch"}:
        return {"status": "working", "phase": "agent", "queue_status": "queued"}
    active = bool(active_states)
    # Deferred media receipts may briefly wake the chat after the guide has
    # delivered its pinned IMS result. Keep that result playable in the App.
    if (output and (form.get("template_ref") or form.get("builtin_h3") or form.get("agent_recipe")) and action == "render" and receipt and receipt.state == "settled"
            and not active and not question and not form.get("proposal")):
        return {"status": "completed"}
    # A settled director cannot advance a grouped take. Retry rejoins its original provider job.
    if run.get("remake_version") in wan_story.VERSIONS and receipt and receipt.state == "settled":
        active = waiting_dispatch
    if row.status in {"busy", "compacting", "retry", "queued"} or active or (receipt and receipt.state in {"accepted", "claimed"}):
        if action == "prepare" and receipt and receipt.state in {"accepted", "claimed"}:
            phase = "recognize" if row.light_entry == "menu" else "copy"
        elif (stage := (form.get("run") or {}).get("remake_stage")):
            phase = stage
        elif any(job.kind in _COMPOSITIONS for job in jobs):
            phase = "compose" if row.light_entry == "video" else "edit"
        elif action == "render" or active:
            phase = {"video": "video", "footage_edit": "edit", "menu": "menu", "poster": "poster"}[row.light_entry]
        else:
            phase = "agent"
        progress = _shot_progress(run, jobs, phase)
        return {"status": "working", "phase": phase, **({"shot_progress": progress} if progress else {}),
                **({"queue_status": "queued"} if waiting_dispatch else {})}
    if any(((job.result_data or {}).get("submit_error") or {}).get("submission_outcome") == "ambiguous"
           for job in jobs):
        return {"status": "blocked", "phase": "compose"}
    if form.get("proposal") or question:
        return {"status": "review", "phase": "proposal" if form.get("proposal") else "question"}
    if output:
        return {"status": "completed"}
    if action == "render":
        feedback = run.get("brand_feedback") or {}
        return {"status": "failed", "phase": "render",
                **({"review_feedback": {key: feedback[key] for key in ("shot", "reason", "correction")}}
                   if feedback else {})}
    prepared = (form.get("agent_revision") or 0) > (form.get("run") or {}).get("revision", 0)
    if action == "prepare" and not prepared:
        return {"status": "draft", "phase": "prepare_failed"}
    return {"status": "draft"}


def _asset_view(asset, oss) -> dict:
    thumbnail = None
    if oss:
        if asset.mime.startswith("image/"):
            thumbnail = oss.presign_get(asset.oss_key)
        elif asset.mime.startswith("video/"):
            from tool.footage_analyze import snapshot_url
            thumbnail = snapshot_url(oss, asset.oss_key, 0.0, width=480)
    meta = getattr(asset, "meta", None) or {}
    return {"id": asset.id, "name": asset.name, "mime": asset.mime, "thumbnail": thumbnail,
            **({"width": meta["width"], "height": meta["height"]} if meta.get("width") and meta.get("height") else {}),
            **({"subtitles_srt": meta["subtitles_srt"]} if meta.get("subtitles_srt") else {})}


def _output_candidates(row: Session, jobs: list, files: list, *, advanced_messages=frozenset()) -> list[str]:
    form = _form(row)
    run = form.get("run") or {}
    if motion_adaptation.pinned(form) and run.get("job_prefix"):
        from light import motion_batch

        batch = motion_batch.is_batch(motion_adaptation.pinned(form))
        key = motion_batch.final_key(run["job_prefix"]) if batch else run["job_prefix"] + motion_adaptation.SUFFIX
        kind = "render" if batch else "segment"
        return [job.output_asset_id for job in jobs if job.kind == kind and job.status == "completed"
                and job.idempotency_key == key and job.output_asset_id]
    expected = "image/" if row.light_entry in forms.IMAGE_ENTRIES else "video/"
    edited_at = form.get("edited_at")
    since = datetime.fromisoformat(edited_at) if edited_at else _utc(row.created_at)
    if (form.get("template_ref") or form.get("builtin_h3") or form.get("agent_recipe")) and run.get("action") == "render":
        prefix = run["job_prefix"] + ":"
        completed = [job for job in jobs if job.kind == "compose" and job.status == "completed" and job.output_asset_id]
        finals = [job.output_asset_id for job in completed if job.idempotency_key == prefix + "final"]
        # A guided render may correct the soundtrack after its canonical master exists.
        # Match the original render and visual cut before selecting a newer delivered file.
        cards = [p for p in files if _utc(p.created_at) >= since
                 and (p.data.get("relation") or {}).get("role") == "final"]
        delivered = {p.data.get("asset_id") for p in cards}
        advanced = {p.data.get("asset_id") for p in cards if p.message_id in advanced_messages}
        if delivered:
            segments = {job.output_asset_id for job in jobs if job.kind == "segment" and job.status == "completed"
                        and job.output_asset_id and (job.idempotency_key or "").startswith(prefix)}
            master = next((job for job in completed if job.output_asset_id in finals), None)
            # An owner may patch a finished film by cutting the master around a
            # replacement shot, including the stills used in that master.
            allowed = segments.copy()
            if master:
                allowed.add(master.output_asset_id)
                allowed.update(shot_editor.picture_assets(master))
            candidates = [job for job in completed if job.output_asset_id in finals]
            for job in sorted(completed, key=lambda j: _utc(j.completed_at or j.updated_at)):
                if job.output_asset_id in finals or job.output_asset_id not in delivered:
                    continue
                if not shot_editor.uses_only_picture_assets(job, allowed):
                    continue
                if job.output_asset_id in advanced or (
                    master and (job.idempotency_key or "").startswith(prefix)
                    and shot_editor.same_render_cut(master, job)
                    and _utc(job.completed_at or job.updated_at) > _utc(master.completed_at or master.updated_at)
                ):
                    candidates.append(job)
                    allowed.add(job.output_asset_id)
            finals = [job.output_asset_id for job in sorted(candidates, key=lambda j: _utc(j.completed_at or j.updated_at),
                                                            reverse=True)]
        edits = shot_editor.output_keys(form, jobs, finals) if any(shot_editor.is_edit_job(j) for j in jobs) else []
        return [j.output_asset_id for j in edits] + finals
    guided_music = row.light_entry == "video" and run.get("music_style") not in {None, "off"}
    needs_render = run.get("action") == "render" and (
        row.light_entry == "footage_edit" or (row.light_entry == "video" and form["template"]) or guided_music
        or run.get("target_duration")
    )
    results = [
        (_utc(part.created_at), part.data["asset_id"]) for part in files
        if (not needs_render or getattr(part, "message_id", None) in advanced_messages)
        and _utc(part.created_at) >= since and str(part.data.get("mime_type", "")).startswith(expected)
        and part.data.get("asset_id") and (part.data.get("relation") or {}).get("role") in {"final", "result"}
    ]
    results.extend((_utc(job.completed_at or job.updated_at), job.output_asset_id) for job in jobs
                   if row.light_entry not in forms.IMAGE_ENTRIES and job.kind in _COMPOSITIONS and job.status == "completed" and job.output_asset_id
                   and (not run.get("target_duration") or job.idempotency_key == run["job_prefix"] + ":final")
                   and (wan_story.is_complete_cut(run, job) if run.get("remake_version") in wan_story.VERSIONS else
                        (not run.get("remake_version") or job.idempotency_key.startswith(run["job_prefix"] + ":final"))))
    if row.light_entry == "video" and any(shot_editor.is_edit_job(job) for job in jobs):
        seen = [asset_id for _, asset_id in sorted(results, reverse=True)]
        results.extend((_utc(job.completed_at or job.updated_at), job.output_asset_id)
                       for job in shot_editor.output_keys(form, jobs, seen))
    return list(dict.fromkeys(asset_id for _, asset_id in sorted(results, reverse=True)))


async def _views(db, rows: list[Session], *, include_shots: bool = False, include_advanced_trial_output: bool = False,
                 delivered_only: bool = False) -> list[dict]:
    if not rows:
        return []
    from core.oss import OssNotConfigured, get_oss

    ids = [row.id for row in rows]
    active_run_ids = [row.light_production["run"]["id"] for row in rows
                      if row.light_production and row.light_production.get("run")]
    receipts = {item.id: item for item in (await db.scalars(select(AgentInboxItem)
                .where(AgentInboxItem.id.in_(active_run_ids)))).all()} if active_run_ids else {}
    questions = set((await db.scalars(select(QuestionCheckpoint.session_id).where(
        QuestionCheckpoint.session_id.in_(ids), QuestionCheckpoint.status == "pending",
    ))).all())
    jobs_by_session, files_by_session = defaultdict(list), defaultdict(list)
    for job in (await db.scalars(select(VideoJob).where(VideoJob.session_id.in_(ids),
                                                        VideoJob.kind.in_({"segment"} | _COMPOSITIONS)))).all():
        jobs_by_session[job.session_id].append(job)
    for part in (await db.scalars(select(Part).where(Part.session_id.in_(ids), Part.type == "file"))).all():
        files_by_session[part.session_id].append(part)

    from light.production_outputs import advanced_result_messages, guided_evidence
    advanced_messages = await advanced_result_messages(db, rows, files_by_session, receipts)

    saved_assets = set()
    output_ids, relevant_jobs = {}, {}
    for row in rows:
        form = _form(row)
        stamp = form.get("edited_at")
        since = datetime.fromisoformat(stamp) if stamp else _utc(row.created_at)
        jobs = [job for job in jobs_by_session[row.id] if job.user_id == row.user_id and _utc(job.created_at) >= since]
        relevant_jobs[row.id] = jobs
        files = files_by_session[row.id]
        if form.get("media_template_trial") and not include_advanced_trial_output:
            # The trial page and confirmation must resolve the same guided render.
            receipt = receipts.get((form.get("run") or {}).get("id"))
            files, jobs = await guided_evidence(db, receipt, form, files, jobs)
        output_ids[row.id] = _output_candidates(row, jobs, files, advanced_messages=advanced_messages)
        saved_assets.update(output_ids[row.id])
        saved_assets.update(form.get("asset_ids", ()))
    assets = {a.id: a for a in (await db.scalars(owned_ready_query(rows[0].user_id, rows[0].workspace_id)
                                                .where(FileAsset.id.in_(saved_assets)))).all()} if saved_assets else {}
    try:
        oss = get_oss() if assets and not delivered_only else None
    except OssNotConfigured:
        oss = None
    media = {asset_id: _asset_view(asset, oss) for asset_id, asset in assets.items()}
    from core.config import get_config

    config = get_config()
    tiers = video_tiers.available_tiers(config) if include_shots and any(
        row.light_entry in {"video", "footage_edit"} for row in rows) else []
    result = []
    for row in rows:
        form = _form(row)
        if include_shots and row.light_entry == "video":
            form = await media_templates.restore_pin(db, form)
        spec = (form.get("media_template") or {}).get("video_spec") or {}
        constrained = include_shots and form["template"] in video_tiers.COMFYUI_INCOMPATIBLE_TEMPLATES
        offered = video_tiers.available_tiers(config, template=form["template"]) if constrained else tiers
        product_settings = {}
        if config.model_tiers.product_video and include_shots and row.light_entry in {"video", "footage_edit"}:
            selected, resolution = video_tiers.saved_selection(config, form, row.video_model, row.video_resolution)
            product_settings = {**video_tiers.option_rows(config, offered, template=form["template"]),
                                "video_tier": selected if selected in offered else None,
                                "video_resolution": resolution if selected in offered else None}
        if include_shots and (edition := motion_adaptation.pinned(form)):
            product_settings = motion_adaptation.options(config, form, edition)
        output = next((media[key] for key in output_ids[row.id] if key in media), None)
        if delivered_only and output and not any(
            part.data.get("asset_id") == output["id"]
            and (part.data.get("relation") or {}).get("role") in {"final", "result"}
            for part in files_by_session[row.id]
        ):
            output = None
        jobs = relevant_jobs[row.id]
        guide_jobs = [job for job in jobs if not shot_editor.is_edit_job(job)]
        editor = await shot_editor.project(
            db, row, jobs, [key for key in output_ids[row.id] if key in media], oss,
            advanced_turns=advanced_messages,
        ) if include_shots else None
        reference_fields = {}
        media_pin = form.get("media_template")
        if include_shots and media_pin:
            reference_fields = {"reference_example_id": media_pin["id"], "reference_example_title": media_pin["title"]}
        elif include_shots and row.light_production and row.light_example_id:
            pin = form.get("template_ref")
            builtin = row.light_example_id.startswith(media_templates.BUILTIN_PREFIX)
            reference = None if pin or builtin else await db.get(LightExample, row.light_example_id)
            title = (form["template_recipe"]["title"] if pin else
                     media_templates.builtin_card(row.light_example_id.removeprefix(media_templates.BUILTIN_PREFIX))["title"]
                     if builtin else reference.title if reference else "")
            reference_fields = {
                "reference_example_id": row.light_example_id,
                "reference_example_title": title,
                "reference_example_title_translations": examples.title_translations(reference),
            }
        result.append({
            **{key: value for key, value in form.items() if key not in {
                "run", "edited_at", "template_recipe", "remake_adaptation", "remake_prepared_for", "shot_edit_request",
                "shot_frame_drafts", "shot_frame_inputs", "shot_title_edits", "motion_adaptation",
                "narration_preview", "narration_draft", "media_template", "review_legacy_template_script", _DRAFT, "poster_brief",
            }},
            **_work_view(row, receipts.get((form.get("run") or {}).get("id")), guide_jobs, output,
                         row.id in questions),
            "assembly_retry_available": row.light_entry == "video" and _assembly_retry_available(form, guide_jobs),
            **({"template_duration": forms.template_duration(form, has_reference=bool(row.light_example_id)),
                "duration_source": forms.duration_source(form, has_template=bool(form.get("template") or row.light_example_id)),
                "template_duration_locked": forms.duration_locked(form),
                **({"music_style": production_music.preference(form)} if spec else {}),
                **({"template_mode": "motion"} if spec.get("mode") == "motion" else {}),
                **({"template_uses_original_soundtrack": True}
                   if (media_pin or {}).get("motion_spec", {}).get("use_original_soundtrack") else {}),
                "template_aspect_ratio": spec.get("aspect_ratio"),
                "template_requires_original": spec.get("mode") == "replace",
                "template_script_review": _review_old_script(form)}
               if include_shots and row.light_entry == "video" else {}),
            **({"shot_editor": editor} if editor else {}),
            **({"available_video_tiers": offered} if include_shots and row.light_entry in {"video", "footage_edit"} else {}),
            **({"video_tier": offered[0] if offered else None}
               if constrained and form.get("video_tier") and form["video_tier"] not in offered else {}),
            **product_settings,
            **({"gallery_wishes_available": bool(tiers) if config.model_tiers.product_video
                else video_tiers.comfyui_fast_available(config)}
               if include_shots and row.light_entry == "video" else {}),
            **({"chat_tier": PRODUCT_CHAT_TIER, "chat_model": PRODUCT_CHAT_MODEL,
                "chat_model_source": "platform", "chat_vision_supported": supports_vision(PRODUCT_CHAT_MODEL)}
               if include_shots else {}),
            "session_id": row.id, "entry_id": row.light_entry, "title": production_title(row), "legacy": not row.light_production,
            "updated_at": _utc(row.updated_at).isoformat(), "output": output,
            "materials": [media[key] for key in form["asset_ids"] if key in media],
            **reference_fields,
            **({"remake_prepared": (form.get("remake_prepared_for") == remake_case.input_fingerprint(form))}
               if form.get("builtin_h3") or form.get("agent_recipe") else {}),
            **({"reference_copy": remake_case.reference_copy(form),
                "remake_prepared": form.get("remake_prepared_for") == remake_case.input_fingerprint(form)}
               if remake_case.applies(row.light_entry, form) else {}),
            **({"suggested_product": (form.get("remake_adaptation") or {}).get("product", "")}
               if form.get("template") == silk_road.TEMPLATE
               and form.get("remake_prepared_for") == remake_case.input_fingerprint(form) else {}),
        })
    return result


async def get(user_id: str, workspace_id: str, session_id: str, *, include_advanced_trial_output: bool = False) -> dict:
    async with get_db_session() as db:
        row = await db.scalar(_owned(user_id, workspace_id).where(Session.id == session_id))
        if row is None:
            raise _not_found()
        return (await _views(db, [row], include_shots=True, include_advanced_trial_output=include_advanced_trial_output))[0]


async def history(user_id: str, workspace_id: str, limit: int, offset: int, *, entry_id: str | None = None) -> dict:
    form = type_coerce(Session.light_production, JSON)
    query = _owned(user_id, workspace_id, include_legacy=True).where(
        func.coalesce(form[_DRAFT]["new"].as_boolean(), False).is_(False))
    if entry_id is not None:
        query = query.where(Session.light_entry == entry_id)
    if entry_id in {None, "video"}:
        # Older clients create a session as soon as they open the video form.
        # Default values alone do not make a production record.
        query = query.where(or_(
            Session.light_entry != "video", Session.light_production.is_(None), Session.status != "idle",
            func.coalesce(form["revision"].as_integer(), 0) != 1,
            func.coalesce(form["brief"].as_string(), "") != "", Session.light_example_id.is_not(None),
            select(Message.id).where(Message.session_id == Session.id, Message.role == "user").exists(),
            select(VideoJob.id).where(VideoJob.session_id == Session.id, VideoJob.user_id == Session.user_id).exists(),
        ))
    query = query.order_by(Session.updated_at.desc(), Session.id).offset(offset).limit(limit + 1)
    async with get_db_session() as db:
        rows = list((await db.scalars(query)).all())
        return {"items": await _views(db, rows[:limit]), "has_more": len(rows) > limit}


async def _preflight_recording(user_id, workspace_id, session_id, body: forms.EditForm) -> dict | None:
    from light import motion_voice

    if not body.asset_ids:
        return None
    async with get_db_session() as db:
        row = await db.scalar(_owned(user_id, workspace_id).where(Session.id == session_id))
        if not row:
            raise _not_found()
        _check_revision(row.light_production, body.revision)
        if row.light_entry != "video":
            return None
        form = _form(row)
        changes = body.model_dump(exclude_none=True, include={"reference_example_id", "template"})
        reference = changes.get("reference_example_id") or ""
        if reference.startswith(media_templates.PREFIX):
            edition = await _require_reference(db, row.light_entry, reference)
            changes["media_template"] = await media_templates.pin(db, edition, row.light_entry)
        if not motion_adaptation.after_edit(form, changes):
            return None
        recording = await motion_voice.selected_upload(
            db, user_id=user_id, workspace_id=workspace_id, form={"asset_ids": body.asset_ids})
        if not recording or recording.id in form.get("asset_ids", []):
            return None
        checked = motion_voice.merchant_facts(recording)
    if checked:
        await motion_voice.require_merchant_source(recording, checked)
        return checked
    return await motion_voice.check_merchant_upload(recording)


async def edit(user_id: str, workspace_id: str, session_id: str, body: forms.EditForm, *,
               draft_token: str | None = None) -> dict:
    checked_recording = (None if motion_admissions.paused()
                         else await _preflight_recording(user_id, workspace_id, session_id, body))
    async with get_db_session() as db:
        row = await _lock(db, session_id, user_id, workspace_id)
        previous_title = production_title(row)
        _check_revision(row.light_production, body.revision)
        if motion_adaptation.pinned(row.light_production):
            motion_admissions.require_open()
        view = (await _views(db, [row]))[0]
        if view["status"] in _BUSY or view["status"] == "completed" or row.light_production.get("proposal"):
            raise LightError("LIGHT_PRODUCTION_STATE", "Finish the current production action before editing", 409)
        changes = body.model_dump(exclude_none=True, exclude={"revision", "chat_model", "chat_tier"})
        duration_choice = changes.pop("template_duration_choice", None)
        if body.promotion_brief is not None:
            changes["promotion_brief"] = body.promotion_brief.model_dump(exclude_defaults=True)
        if row.light_entry == "video":
            # Older mobile clients may still send their saved narration choice.
            changes.pop("voice_id", None)
            if "music_style" in changes:
                changes["beat_music"] = changes["music_style"] != "off"
            elif "beat_music" in changes:
                changes["music_style"] = "auto" if changes["beat_music"] else "off"
        form = row.light_production
        if row.light_entry == "video" and form.get("media_template") and "video_duration" in changes:
            form = await media_templates.restore_pin(db, form)
        if changes.get("promotion_brief") == {} and not form.get("promotion_brief"):
            changes.pop("promotion_brief")
        reference_id = changes.get("reference_example_id")
        previous_reference = row.light_example_id
        if reference_id or "reference_example_id" in changes:
            if form.get("media_template_trial"):
                raise LightError("MEDIA_TEMPLATE_STATE", "试做必须使用已选定的模板版本。", 409)
            if reference_id:
                edition = await _require_reference(db, row.light_entry, reference_id)
                if reference_id.startswith(media_templates.PREFIX):
                    selected = await media_templates.pin(db, edition, row.light_entry)
                    changes.update(media_template=selected)
                    if motion_adaptation.pinned(changes):
                        motion_admissions.require_open()
                    if row.light_entry == "video":
                        changes["reference_duration"] = selected["video_spec"].get("duration_sec")
                elif edition is not None:
                    changes.update(template_ref=video_templates.ref(edition), template_recipe=edition.manifest)
                elif row.light_entry == "video" and not reference_id.startswith(media_templates.BUILTIN_PREFIX):
                    reference_row = await db.get(LightExample, reference_id)
                    changes["reference_duration"] = await examples.selected_video_duration(reference_row)
                if reference_id.startswith(media_templates.BUILTIN_PREFIX):
                    changes["template"] = reference_id.removeprefix(media_templates.BUILTIN_PREFIX)
                elif row.light_entry == "video" or row.light_entry in forms.IMAGE_ENTRIES:
                    changes["template"] = ""
        if row.light_entry == "video" and {"template", "video_tier", "video_resolution"} & changes.keys():
            from core.config import get_config

            selected = changes.get("template", form["template"])
            config = get_config()
            saved_tier, saved_resolution = video_tiers.saved_selection(
                config, {**form, "template": selected}, row.video_model, row.video_resolution)
            tier = changes.get("video_tier", saved_tier or "fast")
            resolution = changes.get("video_resolution", saved_resolution if tier == saved_tier else None)
            local = tier == "fast"
            if config.model_tiers.product_video:
                preset = next((item for item in config.model_tiers.video if item.tier == tier), None)
                local = bool(preset and preset.model_for(resolution or preset.resolution) == video_tiers.COMFYUI_H3)
            if selected in h3_recipes.TEMPLATES and local and video_tiers.workbench_fast_available(config):
                changes.update(builtin_h3=True, template_recipe=h3_recipes.recipe(selected))
            elif form.get("builtin_h3"):
                changes["builtin_h3"] = False
                if "template_ref" not in changes:
                    changes["template_recipe"] = {}
        if row.light_entry == "video":
            effective_reference = (reference_id or None if "reference_example_id" in changes else
                                   None if "template" in changes else previous_reference)
            changed_template = effective_reference != previous_reference or changes.get("template", form["template"]) != form["template"]
            if changed_template:
                changes.setdefault("reference_duration", None)
            if changed_template and (effective_reference or changes.get("template")):
                candidate = {**form, **changes}
                if "template_recipe" not in changes:
                    candidate.pop("template_recipe", None)
                if "media_template" not in changes:
                    candidate.pop("media_template", None)
                seconds = forms.template_duration(candidate, has_reference=bool(effective_reference))
                custom = changes.get("video_duration", form.get("video_duration", 0))
                can_keep = not forms.duration_locked(candidate)
                comparable_duration = round(seconds) if seconds is not None and can_keep else seconds
                if custom and custom != comparable_duration and duration_choice != "template":
                    if duration_choice != "keep" or not can_keep:
                        raise LightError(
                            "LIGHT_TEMPLATE_DURATION_CONFLICT", "Choose how to handle the current video duration.", 409,
                            template_duration=round(seconds) if seconds else None, current_duration=custom, can_keep=can_keep,
                        )
                if duration_choice == "template" or not can_keep:
                    changes["video_duration"] = 0
            elif ("video_duration" in changes and changes["video_duration"] and forms.duration_locked(form)):
                raise LightError("LIGHT_TEMPLATE_DURATION_LOCKED", "This template uses its own duration.", 409)
            if form.get("template_first"):
                if {"template", "reference_example_id"} & changes.keys():
                    changes["template_selected"] = True
                if changes.get("page") in {"materials", "review"} and not changes.get("template_selected", form.get("template_selected")):
                    raise LightError("LIGHT_VIDEO_TEMPLATE_REQUIRED", "Choose a template or continue without one first.", 409)
        stays_remake = remake_case.applies(row.light_entry, {**form, **changes})
        if stays_remake and "script" in changes:
            # Older Apps wrote the editable value as script.
            changes.setdefault("reference_copy", changes.pop("script"))
        if not stays_remake and remake_case.applies(row.light_entry, form):
            changes.setdefault("reference_copy", remake_case.reference_copy(form))
            changes.setdefault("script", "")
            changes["remake_prepared_for"] = None
        await _validate_fields(db, row, changes, checked_recording=checked_recording)
        row.light_production = _draft_checkpoint(row, row.light_production, draft_token)
        _apply(row, changes)
        title = production_title(row)
        if reference_id and reference_id != previous_reference:
            await db.execute(update(LightExample).where(LightExample.id == reference_id)
                             .values(pick_count=LightExample.pick_count + 1))
    if title != previous_title:
        bus.publish(SESSION_TITLE, {"userId": user_id, "sessionId": session_id, "title": title})
    return await get(user_id, workspace_id, session_id)


def _draft_checkpoint(row: Session, form: dict, token: str | None) -> dict:
    marker = form.get(_DRAFT) or {}
    if token and marker.get("token") == token:
        return form
    baseline = {k: v for k, v in form.items() if k != _DRAFT}
    if token:
        return {**baseline, _DRAFT: {
            "token": token, "new": marker.get("new", False), "baseline": baseline,
            "session": {name: getattr(row, name) for name in _DRAFT_SESSION_FIELDS},
        }}
    return baseline


async def _stop_draft_preparation(session_id: str, user_id: str, item_id: str) -> None:
    from agent.inbox import cancel_inbox_items
    from session.abort import abort_session_turn

    canceled = await cancel_inbox_items(session_id=session_id, user_id=user_id, item_ids=[item_id])
    if canceled:
        return
    async with get_db_session() as db:
        item = await db.get(AgentInboxItem, item_id)
        if (not item or item.state != "claimed" or item.user_id != user_id
                or item.session_id != session_id or not item.run_id or not item.generation):
            return
        run_id, generation = item.run_id, item.generation
    await abort_session_turn(session_id, user_id, expected_run_id=run_id, expected_generation=generation)


async def decide_draft(user_id: str, workspace_id: str, session_id: str, body: forms.DraftDecision,
                       token: str) -> None:
    from notifications.events import cancel_event

    deleted = False
    restored_title = None
    stopped = None
    while True:
        async with get_db_session() as db:
            row = await _lock(db, session_id, user_id, workspace_id)
            form = dict(row.light_production)
            checkpoint = form.pop(_DRAFT, None)
            if not checkpoint:
                return
            if checkpoint["token"] != token:
                raise LightError("LIGHT_PRODUCTION_CHANGED", "Another editor changed this draft.", 409)
            if motion_adaptation.pinned(form) or motion_adaptation.pinned(checkpoint.get("baseline")):
                motion_admissions.require_open()
            run = form.get("run") or {}
            prepare_id = run.get("id") if run.get("action") == "prepare" else None
            prepared_by_this_edit = (prepare_id and checkpoint.get("prepare_id") == prepare_id
                                     and run.get("revision") == body.revision
                                     and form.get("agent_revision") == form["revision"])
            if not prepared_by_this_edit:
                _check_revision(form, body.revision)
            if body.save:
                row.light_production = form
                row.updated_at = _now()
                break

            view = (await _views(db, [row]))[0]
            if view["status"] != "draft":
                if (stopped or not prepare_id or checkpoint.get("prepare_id") != prepare_id
                        or view.get("phase") not in {"copy", "recognize"}):
                    raise LightError("LIGHT_PRODUCTION_STATE", "The current task is no longer a draft.", 409)
                stopped = prepare_id
            elif checkpoint["new"]:
                row.is_deleted, row.deleted_at = True, _now()
                row.light_production = form
                deleted = True
            else:
                # Restore the server's original revision, while fencing late writes from this edit.
                row.light_production = {**checkpoint["baseline"], "revision": form["revision"] + 1}
                for name in _DRAFT_SESSION_FIELDS:
                    setattr(row, name, checkpoint["session"][name])
                restored_title = row.title
            if view["status"] == "draft":
                if prepare_id and checkpoint.get("prepare_id") == prepare_id:
                    await cancel_event(db, user_id, f"production:{row.id}:review:{prepare_id}")
                row.updated_at = _now()
                break
        await _stop_draft_preparation(session_id, user_id, stopped)
    if deleted:
        bus.publish("session.deleted", {"userId": user_id, "workspaceId": workspace_id, "sessionId": session_id})
    elif restored_title is not None:
        bus.publish(SESSION_TITLE, {"userId": user_id, "sessionId": session_id, "title": restored_title})


async def check_template_copy(ctx, revision, changes, summary):
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = _form(row)
        _check_revision(form, revision)
        run = form.get("run") or {}
        receipt = await db.get(AgentInboxItem, run["id"]) if run.get("id") else None
        if (not ctx.guided_video_render or not form.get("media_template") or run.get("copy_fit") != "pending"
                or not receipt or receipt.state != "claimed" or receipt.run_id != ctx.run_id):
            raise LightError("LIGHT_PRODUCTION_STATE", "This render is not awaiting a copy check.", 409)
        if changes:
            if (set(changes) != {"script"} or not changes["script"].strip() or changes["script"] == form["script"]
                    or not summary):
                raise LightError("LIGHT_PRODUCTION_SCRIPT", "Provide a revised script and explain the timing conflict.")
            await _validate_fields(db, row, changes)
            language = run.get("copy_locale", "zh-CN").lower()
            notice = {"en": "Accept to continue generating.", "vi": "Chấp nhận để tiếp tục tạo video."}.get(
                language[:2], "采用后将继续本次生成。")
            row.light_production = {**form, "revision": revision + 1, "page": "review",
                                    "run": {**run, "copy_fit": "review"},
                                    "proposal": {"kind": "template_copy", "summary": summary + " " + notice,
                                                 "changes": changes}}
            row.updated_at = _now()
            return "The App is displaying the proposed script for confirmation. End this turn."
        row.light_production = {**form, "run": {**run, "copy_fit": "ready"}}
        return "The copy fits. Continue filming this render with the effective timeline."


async def update_from_agent(ctx, *, revision: int, changes: dict, proposal: str | None) -> int:
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        _check_revision(form, revision)
        if getattr(ctx, "guided_video_render", False) and (form.get("run") or {}).get("copy_fit") in {"pending", "review"}:
            raise LightError("LIGHT_PRODUCTION_SCRIPT", "Use check_copy for the current template render.")
        if remake_case.applies(row.light_entry, {**form, **changes}) and "script" in changes:
            changes.setdefault("reference_copy", changes.pop("script"))
        run = form.get("run") or {}
        if run.get("action") == "prepare":
            receipt = await db.get(AgentInboxItem, run["id"])
            if receipt and receipt.state == "claimed" and receipt.run_id == ctx.run_id:
                required = {"menu": ("dishes",), "poster": ("poster_title", "script")}.get(row.light_entry, ("script",))
                if proposal is not None or not all(field in changes for field in required):
                    raise LightError("LIGHT_PRODUCTION_PREPARE", f"Save the prepared {', '.join(required)} with action=update")
                fields = (*required, "poster_subtitle") if row.light_entry == "poster" else required
                changes = {field: changes.get(field, "") for field in fields}
        await _validate_fields(db, row, changes)
        if proposal is None:
            _apply(row, changes, from_agent=True)
            if (form.get("builtin_h3") or form.get("agent_recipe")) and run.get("action") == "prepare" and "script" in changes:
                current = row.light_production
                row.light_production = {**current, "remake_prepared_for": remake_case.input_fingerprint(current)}
            # A legitimate answer can leave the text or detected dishes unchanged.
            if row.light_production is form:
                row.light_production = {**form, "revision": revision + 1, "agent_revision": revision + 1}
                row.updated_at = _now()
        else:
            row.light_production = {**form, "revision": revision + 1,
                                    "proposal": {"summary": proposal, "changes": changes}}
            row.updated_at = _now()
        return row.light_production["revision"]


async def begin_remake(ctx, adaptation: remake_case.Adaptation | wan_story.Plan | wan_story.ShotPlan | silk_road.Plan | product_story_plan.BrandPlan | commercial_plan.Plan | None, *, requested_action: str | None = None):
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        receipt = await db.get(AgentInboxItem, run["id"]) if run.get("id") else None
        if (not remake_case.applies(row.light_entry, form) or not run.get("remake_version") or not ctx.run_fence
                or receipt is None or receipt.state != "claimed" or receipt.run_id != ctx.run_id
                or receipt.generation != ctx.run_generation):
            raise LightError("LIGHT_REMAKE_SCOPE", "Open the remake template in the production form to start this action.", 409)
        if error := run.get("remake_error"):
            raise LightError("LIGHT_REMAKE_STOPPED", error, 409)
        template = form.get("template")
        if template == silk_road.TEMPLATE:
            recipe, plan_type = silk_road, silk_road.Plan
        elif template == product_story_plan.TEMPLATE:
            recipe, plan_type = product_story_plan, (commercial_plan.Plan, product_story_plan.BrandPlan, product_story_plan.Plan)
        elif template == shortcut_plan.TEMPLATE:
            recipe, plan_type = wan_story, shortcut_plan.ShortcutPlan
        elif template in wan_story.TEMPLATES:
            recipe, plan_type = wan_story, (wan_story.Plan, wan_story.ShotPlan)
        else:
            recipe, plan_type = remake_case, remake_case.Adaptation
        if requested_action and (template not in wan_story.TEMPLATES or requested_action != run["action"]):
            raise LightError("LIGHT_REMAKE_SCOPE", "请按当前 App 操作调用分镜工具。", 409)
        if run["remake_version"] != remake_case.version_for(form):
            raise LightError("LIGHT_REMAKE_CHANGED", "样片已更新，请返回制作页重新生成。", 409)
        fingerprint = remake_case.input_fingerprint(form)
        if (run["action"] == "prepare" and template == product_story_plan.TEMPLATE and adaptation is None
                and form.get("remake_prepared_for") == fingerprint
                and (form.get("agent_revision") or 0) > run.get("revision", 0)
                and (form.get("remake_adaptation") or {}).get("format") == commercial_plan.FORMAT):
            return form, run, commercial_plan.Plan.model_validate(form["remake_adaptation"])
        if run["action"] == "render":
            stored = run.get("remake_adaptation")
            if stored is None and form.get("remake_prepared_for") == fingerprint:
                stored = form.get("remake_adaptation")
            if stored is not None:
                adaptation = (wan_story.parse_plan(stored, template=template) if template in wan_story.TEMPLATES
                              else plan_type.model_validate(stored))
        if template == product_story_plan.TEMPLATE and adaptation is None:
            # Release the lock while the owner-bound worker reads the uploaded images.
            # Persistence rechecks the same fence and prefers any plan already saved by this run.
            return form, run, None
        if not isinstance(adaptation, plan_type):
            raise LightError("LIGHT_REMAKE_PLAN", "当前表单需要新的分镜，请根据本次素材与文案填入 plan。", 409)
        if isinstance(adaptation, commercial_plan.Plan):
            recipe = commercial_plan
            refs = [*adaptation.product_assets, adaptation.protagonist_asset, adaptation.setting_asset]
            if not all(asset in form["asset_ids"] for asset in refs if asset):
                raise LightError("LIGHT_PRODUCTION_ASSET", "Choose product references from the current draft's materials.")
            adaptation = adaptation.model_copy(update={
                "product": form.get("product_name") or adaptation.product,
                "language": run.get("video_language", adaptation.language),
            })
        if run["action"] == "prepare":
            language = run.get("video_language", "zh")
            if isinstance(adaptation, (silk_road.Plan, remake_case.Adaptation)):
                adaptation = adaptation.localized(language)
            else:
                adaptation = adaptation.model_copy(update={"language": language})
            if isinstance(adaptation, product_story_plan.BrandPlan):
                if not set(adaptation.product_assets).issubset(form["asset_ids"]):
                    raise LightError("LIGHT_PRODUCTION_ASSET", "Choose product references from the current draft's materials.")
                if name := form.get("product_name"):
                    adaptation = adaptation.model_copy(update={"product": name})
            if isinstance(adaptation, silk_road.Plan):
                if name := form.get("product_name"):
                    adaptation = adaptation.model_copy(update={"product": name})
                else:
                    adaptation = adaptation.for_shop(form["shop"])
            changes = {"script": recipe.display_script(adaptation), "reference_copy": remake_case.reference_copy(form),
                       "remake_adaptation": adaptation.model_dump(), "remake_prepared_for": fingerprint}
            _apply(row, changes, from_agent=True)
            if row.light_production is form:
                row.light_production = {**form, "revision": form["revision"] + 1, "agent_revision": form["revision"] + 1}
                row.updated_at = _now()
        elif run["action"] == "render":
            snapshot = adaptation.model_dump()
            run = {**run, "remake_adaptation": snapshot}
            if isinstance(adaptation, commercial_plan.Plan) and stored is None:
                run["commercial_auto_staging"] = True
            if form.get("template") == wan_story.SODA_TEMPLATE and not run.get("video_model"):
                run.update(video_model=row.video_model, video_resolution=row.video_resolution)
            row.light_production = {**form, "run": run, "remake_adaptation": snapshot,
                                    "remake_prepared_for": fingerprint, "script": recipe.display_script(adaptation),
                                    "reference_copy": remake_case.reference_copy(form)}
            row.updated_at = _now()
        else:
            raise LightError("LIGHT_REMAKE_SCOPE", "This action cannot generate a remake.", 409)
        return row.light_production, run, adaptation


async def begin_gallery(ctx, proposed):
    from tool.light_gallery import Plan, source_plan

    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = _form(row)
        run = form.get("run") or {}
        receipt = await db.get(AgentInboxItem, run["id"]) if run.get("id") else None
        if (row.light_entry != "video" or form.get("template") != GALLERY_WISHES
                or run.get("action") != "render" or not ctx.run_fence or receipt is None
                or receipt.state != "claimed" or receipt.run_id != ctx.run_id
                or receipt.generation != ctx.run_generation):
            raise LightError("LIGHT_GALLERY_SCOPE", "请在 App 的画廊模板中点生成视频。", 409)
        if error := run.get("remake_error"):
            raise LightError("LIGHT_GALLERY_STOPPED", error, 409)
        if stored := run.get("gallery_plan"):
            return form, run, Plan.model_validate(stored)
        source_plan(proposed, form)
        run = {**run, "gallery_plan": proposed.model_dump()}
        row.light_production = {**form, "run": run}
        row.updated_at = _now()
        return form, run, proposed


async def remake_stage(ctx, key: str, stage: str | None = None, *, error: str | None = None, feedback=None) -> None:
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        if run.get("job_prefix") != key:
            raise LightError("LIGHT_PRODUCTION_CHANGED", "This draft has a newer version.", 409)
        update = {"remake_error": error} if error else {"remake_stage": stage}
        if feedback:
            update["brand_feedback"] = feedback
        row.light_production = {**form, "run": {**run, **update}}
        row.updated_at = _now()


async def begin_reference_edit(ctx, prefix: str, version: str) -> dict:
    """Recheck older visual decisions under a new review contract without discarding their evidence."""
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        if run.get("job_prefix") != prefix or run.get("remake_version") != wan_story.VERSION:
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The saved edit belongs to another version.", 409)
        if run.get("wan_review_version") == version:
            return run
        history = list(run.get("wan_edit_history") or [])
        if run.get("wan_cuts"):
            history.append({"version": run.get("wan_review_version", "initial"),
                            "cuts": run["wan_cuts"], "final_key": run.get("wan_final_key"),
                            **({"quality": run["wan_quality"]} if "wan_quality" in run else {})})
        run = {k: v for k, v in run.items() if k not in {"wan_final_key", "wan_quality", "wan_coverage"}}
        run.update(wan_review_version=version, wan_cuts=[], wan_edit_history=history)
        row.light_production = {**form, "run": run}
        row.updated_at = _now()
        return run


async def save_director_decision(ctx, prefix, index, key, decision):
    """Commit the director's choice before executing it; replay the winner on resume."""
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        if (run.get("job_prefix") != prefix or not run.get("wan_review_version")
                or not 1 <= index <= wan_story.shot_count(run)):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The edit belongs to another production.", 409)
        saved = dict(run.get("director_decisions") or {})
        if key not in saved:
            saved[key] = decision
            row.light_production = {**form, "run": {**run, "director_decisions": saved}}
            row.updated_at = _now()
        return saved[key]


async def save_reference_cut(ctx, prefix: str, cut: dict) -> None:
    """Checkpoint one reviewed shot even when an earlier shot is still filming."""
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        index = cut["shot"]
        if (run.get("job_prefix") != prefix or run.get("remake_version") != wan_story.VERSION
                or (run.get("remake_adaptation") or {}).get("format") not in {"shot-list-v2", silk_road.FORMAT, *product_story_plan.FORMATS}
                or not cut.get("review_version") or run.get("wan_review_version") != cut["review_version"]
                or not 1 <= index <= wan_story.shot_count(run)):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The shot belongs to another edit.", 409)
        if run["wan_review_version"] == product_story_plan.VISUAL_REVIEW:
            current = product_story_plan.repair_for(run, index).get("revision", 0)
            if cut.get("repair_revision", 0) != current:
                raise LightError("LIGHT_PRODUCTION_CHANGED", "This take has been superseded.", 409)
        cuts = {c["shot"]: c for c in run.get("wan_cuts") or []}
        if cuts.get(index) == cut:
            return
        if index in cuts or run.get("wan_quality") or run.get("wan_final_key"):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The saved shot cannot be replaced.", 409)
        cuts[index] = cut
        row.light_production = {**form, "run": {**run, "wan_cuts": [cuts[i] for i in sorted(cuts)]}}
        row.updated_at = _now()


async def reopen_brand_cut(ctx, prefix, *, cuts, target, report):
    """Persist the rejected seam and reopen only its take and dependent matches."""
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        if (run.get("job_prefix") != prefix or run.get("wan_review_version") != product_story_plan.VISUAL_REVIEW
                or run.get("wan_final_key") or run.get("wan_cuts") != cuts):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The reviewed cut belongs to another edit.", 409)
        plan = product_story_plan.ContinuityPlan.model_validate(run["remake_adaptation"])
        if not 1 <= target <= len(plan.shots):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The repair target is outside the storyboard.", 409)
        repairs = run.get("brand_repairs") or []
        update = {**run, "brand_feedback": {"shot": target, "reason": report["reason"], "correction": report["correction"]}}
        if sum(repair.get("kind", "join") == "join" for repair in repairs) < product_story_plan.MAX_JOIN_REPAIRS:
            update.update(_repair_brand_shot(run, plan, target, "join", report))
        row.light_production = {**form, "run": update}
        row.updated_at = _now()
        return update


def _brand_retry(prior):
    """An explicit retry after a visual rejection gets fresh work only for that shot."""
    saved = prior.get("remake_adaptation") or {}
    feedback = prior.get("brand_feedback") or {}
    kind = feedback.get("kind") or {"wan_shots": "motion", "remake_frames": "endpoint",
                                    "wan_edit": "join"}.get(prior.get("remake_stage"))
    target = feedback.get("shot")
    if saved.get("format") == commercial_plan.FORMAT:
        if (not prior.get("remake_error") or prior.get("wan_final_key") or kind != "commercial"
                or not isinstance(target, int) or not 1 <= target <= len(commercial_plan.BEATS)):
            return {}
        repairs = list(prior.get("commercial_repairs") or [])
        revision = 1 + max((r["revision"] for r in repairs if r["target"] == target), default=0)
        return {"commercial_repairs": [*repairs, {"target": target, "revision": revision, "report": feedback}]}
    if (saved.get("format") != product_story_plan.CONTINUITY_FORMAT or not prior.get("remake_error")
            or feedback.get("reason") != prior["remake_error"] or prior.get("wan_final_key")
            or kind not in {"motion", "endpoint", "join"} or not target):
        return {}
    plan = product_story_plan.ContinuityPlan.model_validate(saved)
    if not 1 <= target <= len(plan.shots):
        return {}
    return _repair_brand_shot(prior, plan, target, kind, feedback)


def _repair_brand_shot(prior, plan, target, kind, report):
    repairs = prior.get("brand_repairs") or []
    affected = [target] if kind == "motion" else product_story_plan.repair_shots(plan, target)
    cuts = prior.get("wan_cuts") or []
    return {
        "brand_repairs": [*repairs, {"revision": len(repairs) + 1, "shots": affected,
                                     "target": target, "kind": kind, "report": report,
                                     "previous_cuts": [cut for cut in cuts if cut["shot"] in affected]}],
        "wan_cuts": [cut for cut in cuts if cut["shot"] not in affected],
    }


async def save_soda_visual_review(ctx, prefix: str, *, original: list[dict], cuts: list[dict], report: dict) -> dict:
    """Apply a single visual edit while the final composition is still unsubmitted."""
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        if (form.get("template") != wan_story.SODA_TEMPLATE or run.get("job_prefix") != prefix
                or run.get("wan_final_key") or run.get("wan_cuts") != original
                or len(original) != wan_story.shot_count(run)
                or [(c["shot"], c["source"]) for c in original] != [(c["shot"], c["source"]) for c in cuts]):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The visual edit belongs to another composition.", 409)
        if run.get("soda_visual_review"):
            return run
        run = {**run, "wan_cuts": cuts, "soda_visual_review": report}
        row.light_production = {**form, "run": run}
        row.updated_at = _now()
        return run


async def save_wan_edit(ctx, prefix: str, *, cuts: list[dict], final_key: str | None = None) -> dict:
    """Fence the edit alongside the owning receipt so retries reuse the same visual decisions."""
    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        saved = run.get("wan_cuts") or []
        if (run.get("job_prefix") != prefix or run.get("remake_version") != wan_story.VERSION
                or saved != cuts[:len(saved)] or len(cuts) > len(saved)+1
                or [cut["shot"] for cut in cuts] != list(range(1, len(cuts)+1))
                or (final_key and (len(cuts) != wan_story.shot_count(run) or run.get("wan_final_key") not in (None, final_key)))):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The saved edit belongs to another version.", 409)
        run = {**run, "wan_cuts": cuts, **({"wan_final_key": final_key} if final_key else {})}
        row.light_production = {**form, "run": run}
        row.updated_at = _now()
        return run


async def save_reference_quality(ctx, prefix: str, quality: dict) -> dict:
    """Persist automatic review evidence and resumable corrections under the same run fence."""
    from light.reference_quality import VERSION, fingerprint

    async with get_db_session() as db:
        row = await _lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = row.light_production
        run = form.get("run") or {}
        cuts = run.get("wan_cuts") or []
        if (run.get("job_prefix") != prefix or run.get("remake_version") != wan_story.VERSION
                or quality.get("version") != VERSION
                or [cut["shot"] for cut in cuts] != list(range(1, wan_story.shot_count(run) + 1))
                or quality.get("input_digest") != fingerprint(cuts)):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "The quality review belongs to another edit.", 409)
        previous = run.get("wan_quality") or {}
        if run.get("wan_final_key") and previous.get("cuts") != quality.get("cuts"):
            raise LightError("LIGHT_PRODUCTION_CHANGED", "A submitted composition cannot change its selected takes.", 409)
        run = {**run, "wan_quality": quality}
        row.light_production = {**form, "run": run}
        row.updated_at = _now()
        return run


def _review_old_script(form):
    if motion_adaptation.pinned(form):
        return False
    previous = form.get("run") or {}
    spec = (form.get("media_template") or {}).get("video_spec") or {}
    if form.get("review_legacy_template_script"):
        return True
    return bool(spec and form.get("script") and previous and "template_video_spec" not in previous
                and (previous.get("target_duration") != forms.target_duration(form) or spec.get("mode") == "replace"))


def _motion_batch_prefix(form: dict) -> str | None:
    from light import motion_batch, motion_render

    return form["run"]["job_prefix"] if motion_batch.is_batch(motion_render.current_pin(form)) else None


def _assembly_retry_available(form: dict, jobs: list[VideoJob]) -> bool:
    from light.motion_batch import final_key

    prefix = _motion_batch_prefix(form)
    return bool(prefix and any(
        job.kind == "render" and job.status == "failed" and job.idempotency_key == final_key(prefix)
        and (job.request_data or {}).get("motion_batch") == prefix
        and (job.result_data or {}).get("assembly_delivery_failure")
        for job in jobs
    ))


async def _current_motion_parent(db, row: Session, form: dict) -> VideoJob | None:
    from light import motion_batch

    if row.light_entry == "video" and (prefix := _motion_batch_prefix(form)):
        return await motion_batch.parent_for(db, row.id, row.user_id, prefix, lock=True)
    return None


async def _resume_motion_delivery(db, row: Session, form: dict) -> bool:
    from light import motion_batch

    parent = await _current_motion_parent(db, row, form)
    if parent is None:
        return False
    if parent.status == "completed" and parent.output_asset_id:
        return True
    data = parent.result_data or {}
    if ((parent.status == "failed" and data.get("assembly_delivery_failure"))
            or (parent.status == "in_progress" and (data.get("soundtrack_processing") or {}).get("asset_ids"))):
        await motion_batch.reset_delivery_retry(db, row, parent, now=_now())
        return True
    return False


async def _retry_failed_motion(db, row: Session, form: dict) -> dict:
    from light import motion_render

    run = form.get("run") or {}
    if not motion_adaptation.pinned(form) or run.get("revision") != form["revision"] or not run.get("job_prefix"):
        return form
    job = await db.scalar(select(VideoJob).where(
        VideoJob.session_id == row.id, VideoJob.user_id == row.user_id, VideoJob.kind == "segment",
        VideoJob.idempotency_key == run["job_prefix"] + motion_adaptation.SUFFIX,
    ))
    if job is None or job.status not in {"failed", "cancelled"}:
        return form
    reason = motion_render.failure_reason(job)
    if reason == "submission_unknown":
        return form
    # A failed take keeps its receipt and billing history. An explicit retry
    # gets a new key and needs approval at the current quote.
    new_revision = form["revision"] + 1
    previous = motion_adaptation.state(form)
    idea = {key: previous[key] for key in ("edition_id", "idea", "idea_id") if key in previous}
    if idea and (feedback := motion_render.failure_feedback(job)):
        idea["failure_feedback"] = feedback
    if idea and reason in {"moderation", "parameters"}:
        fingerprint = (job.request_data or {}).get("motion_approval_hash")
        if fingerprint:
            idea["rejected_request_hash"] = fingerprint
    return {**form, "revision": new_revision, "run": None,
            "motion_adaptation": {**idea, "revision": new_revision} if idea else None}


def _validate_action(row: Session, view: dict, action: str) -> None:
    if view["status"] in _BUSY or (view["status"] == "review" and action not in {"apply", "dismiss"}):
        raise LightError("LIGHT_PRODUCTION_STATE", "The production is already active or awaiting a decision", 409)
    if (view.get("shot_editor") or {}).get("active"):
        raise LightError("LIGHT_PRODUCTION_STATE", "Finish the current fragment action before continuing", 409)
    form = _form(row)
    if action in {"prepare", "render"} and form.get("template_first") and not form.get("template_selected"):
        raise LightError("LIGHT_VIDEO_TEMPLATE_REQUIRED", "Choose a template or continue without one first.", 409)
    if (action in {"prepare", "render"} and view.get("template") == silk_road.TEMPLATE
            and not view["materials"]):
        raise LightError("LIGHT_PRODUCTION_ASSET", "先选择一张菜品照片或一段能看清菜品的实拍。")
    if (action in {"prepare", "render"} and view.get("template") == product_story_plan.TEMPLATE
            and not view["materials"]):
        raise LightError("LIGHT_PRODUCTION_ASSET", "Select a photo or video that clearly shows your product.")
    if action == "render":
        if view["status"] == "completed":
            raise LightError("LIGHT_PRODUCTION_STATE", "Edit the result before generating a new version", 409)
        form = _form(row)
        if (form.get("template_ref") or form.get("builtin_h3") or form.get("agent_recipe")) and not view["materials"]:
            raise LightError("LIGHT_PRODUCTION_ASSET", "请先选择本次要宣传的商品素材。")
        if form.get("template") == GALLERY_WISHES:
            if len(view["materials"]) != 1 or not view["materials"][0]["mime"].startswith("image/"):
                raise LightError("LIGHT_PRODUCTION_ASSET", "请选择一张能看清所宣传商品的照片。")
            if not form.get("product_name", "").strip() or not form.get("shop", "").strip():
                raise LightError("LIGHT_PRODUCTION_SCRIPT", "请填写商品名和店名或品牌。")
        if (not form.get("builtin_h3") and form.get("template") == shortcut_plan.TEMPLATE
                and form.get("remake_prepared_for") != remake_case.input_fingerprint(form)):
            raise LightError("LIGHT_REMAKE_PLAN", "请先确认当前素材与文案生成的分镜。", 409)
        if (not form.get("builtin_h3") and form.get("template") == silk_road.TEMPLATE and form.get("video_tier")
                and not (form.get("remake_adaptation") or {}).get("world")):
            raise LightError("LIGHT_VIDEO_FRAME_PLAN", "Prepare the current storyboard before filming.", 409)
        if row.light_entry == "poster" and not _form(row).get("poster_title", "").strip():
            raise LightError("LIGHT_PRODUCTION_POSTER", "Confirm the headline before generating the poster")
        if row.light_entry == "menu" and not any(dish["name"] for dish in view["dishes"]):
            raise LightError("LIGHT_PRODUCTION_DISHES", "Confirm at least one dish before generating")
        if row.light_entry == "footage_edit" and not view["materials"]:
            raise LightError("LIGHT_PRODUCTION_ASSET", "Select at least one original clip or photo")
        if (row.light_entry == "video" and form["template"] != GALLERY_WISHES
                and not motion_adaptation.pinned(form)
                and not (form.get("template_ref") or form.get("builtin_h3") or form.get("agent_recipe"))
                and not remake_case.applies(row.light_entry, view) and not view["script"].strip()):
            raise LightError("LIGHT_PRODUCTION_SCRIPT", "Confirm the script before generating")


def _select_remake_model(row: Session, form: dict) -> None:
    from core.config import get_config

    config = get_config()
    if row.light_entry == "video" and (edition := motion_adaptation.pinned(form)):
        row.video_model, row.video_resolution, _ = motion_adaptation.settings(
            config, edition, form.get("video_resolution"))
        return
    if row.light_entry == "video" and (form.get("builtin_h3")
                                       or (form["template"] == GALLERY_WISHES and not config.model_tiers.product_video)):
        choice = video_tiers.comfyui_choice(config)
        if not choice:
            raise LightError("LIGHT_REMAKE_MODEL", "该模板需要启用本地视频档位。", 409)
        row.video_model, row.video_resolution = choice
        return
    if row.light_entry == "video" and config.model_tiers.product_video:
        tier, resolution = video_tiers.saved_selection(config, form, row.video_model, row.video_resolution)
        offered = video_tiers.available_tiers(config, template=form["template"])
        if tier not in offered:
            raise LightError("LIGHT_VIDEO_TIER_UNAVAILABLE", "请为这次制作选择可用的视频档位和画质。", 409)
        row.video_model, row.video_resolution = video_tiers.resolve_tier(
            tier, resolution, config=config, template=form["template"])
        return
    if row.light_entry == "video" and form["template"] in forms.VIDEO_TIER_TEMPLATES and form.get("video_tier"):
        tier = form["video_tier"]
        if form["template"] in video_tiers.COMFYUI_INCOMPATIBLE_TEMPLATES and video_tiers.comfyui_fast_available(get_config()):
            offered = video_tiers.available_tiers(template=form["template"])
            if not offered:
                raise LightError("LIGHT_VIDEO_TIER_UNAVAILABLE", "No compatible video model is available for this template.", 409)
            if tier not in offered:
                tier = form["video_tier"] = offered[0]
        row.video_model, row.video_resolution = video_tiers.resolve_tier(tier)
        return
    exact_remake = remake_case.applies(row.light_entry, form)
    if row.light_entry != "video" or not form["template"] or (row.video_model and not exact_remake):
        return
    from tool.video_model_card import default_resolution

    soda_uses_wan = form["template"] == wan_story.SODA_TEMPLATE and row.video_model == wan_story.MODEL
    if exact_remake and (form["template"] in {wan_story.TEMPLATE, silk_road.TEMPLATE} or soda_uses_wan):
        resolution = (row.video_resolution or "720p") if soda_uses_wan else wan_story.RESOLUTION
        if form["template"] == silk_road.TEMPLATE:
            resolution = silk_road.RESOLUTION
        model = next((item for item in config.video_generation.models
                      if item.id == wan_story.MODEL and item.channel == "dashscope"), None)
        if model is None or resolution not in model.resolutions:
            raise LightError("LIGHT_REMAKE_MODEL", f"Wan 3.0 {resolution} is unavailable for this template.", 409)
        row.video_model, row.video_resolution = model.id, resolution
        return
    if exact_remake:
        model = next((item for item in config.video_generation.models
                      if item.id == remake_case.MODEL and item.channel == "runninghub"), None)
        if not config.video_generation.runninghub_enabled or model is None or remake_case.RESOLUTION not in model.resolutions:
            raise LightError("LIGHT_REMAKE_MODEL", "This template needs RunningHub MiniMax H3 Turbo at 768p.", 409)
        row.video_model, row.video_resolution = model.id, remake_case.RESOLUTION
        return
    model = next((item for item in config.video_generation.models if item.id == "wan3.0-video"), None)
    if model:
        row.video_model = model.id
        row.video_resolution = "720p" if "720p" in model.resolutions else default_resolution(config, model.id)



async def _task_for_production_action(db, user_id: str, workspace_id: str, session_id: str):
    task = await db.scalar(select(AssistantTask).where(
        AssistantTask.execution_session_id == session_id,
        AssistantTask.user_id == user_id,
        AssistantTask.workspace_id == workspace_id,
        AssistantTask.archived_at.is_(None),
    ))
    if task is not None:
        # Task commands lock the actor and assistant before the execution Session.
        await lock_actor(db, user_id)
        await _authority(db, user_id=user_id, workspace_id=workspace_id, main_id=task.assistant_session_id)
        await _lock_fenced(db, task.assistant_session_id, user_id)
        await db.refresh(task)
    return task


async def action(user_id: str, workspace_id: str, session_id: str, body: forms.FormAction, lang: str | None, *,
                 draft_token: str | None = None) -> dict:
    from agent.inbox import InboxAttachmentError
    from notifications.events import cancel_event

    queued = False
    requested_action = body.action
    async with task_command_transaction() as transaction:
        db = transaction.db
        task = (await _task_for_production_action(db, user_id, workspace_id, session_id)
                if body.action in {"prepare", "render", "apply"} else None)
        try:
            row = _require_form(await _lock_fenced(db, session_id, user_id), workspace_id)
        except LookupError as exc:
            raise _not_found() from exc
        form = _form(row)
        if (form.get("run") or {}).get("client_id") == body.request_id:
            if form["run"].get("client_action", form["run"]["action"]) != requested_action:
                raise LightError("LIGHT_PRODUCTION_CHANGED", "Request already accepted for a different action", 409)
            queued = True
        else:
            _check_revision(form, body.revision)
            if body.action == "render" and await _resume_motion_delivery(db, row, form):
                # The failed page's Retry button can continue this paid batch.
                # Keep the original approval and do not enqueue a generation turn.
                return (await _views(db, [row], include_shots=True))[0]
            if motion_adaptation.pinned(form):
                motion_admissions.require_open()
            view = (await _views(db, [row], include_shots=body.action == "edit"))[0]
            _validate_action(row, view, body.action)
            if body.action == "prepare" and motion_adaptation.pinned(form):
                # A motion draft starts in the conversation even on clients with
                # the older Prepare button. Its paid step still needs the card.
                _validate_action(row, view, "render")
                body = body.model_copy(update={"action": "render"})
            if body.action == "render" and view["status"] == "failed":
                form = await _retry_failed_motion(db, row, form)
                row.light_production = form
            copy_proposal = form.get("proposal") or {}
            resume_copy = body.action == "apply" and copy_proposal.get("kind") == "template_copy"
            if resume_copy:
                await cancel_event(db, user_id, f"production:{row.id}:proposal:{form['revision']}")
                await _validate_fields(db, row, copy_proposal["changes"])
                row.light_production = {**form, "run": None, "proposal": None}
                _apply(row, copy_proposal["changes"], from_agent=True)
                form = _form(row)
                body = body.model_copy(update={"action": "render", "revision": form["revision"]})
                view = (await _views(db, [row]))[0]
                _validate_action(row, view, "render")
            run_video_spec = None
            if row.light_entry == "video" and body.action in {"prepare", "render"} and form.get("media_template"):
                form = await media_templates.restore_pin(db, form)
                spec = form["media_template"]["video_spec"]
                media_video_spec.check_inputs(spec, view["materials"], form.get("video_duration"))
                run_video_spec = spec if spec["mode"] == "motion" else media_video_spec.retime(spec, forms.target_duration(form))
                if spec["mode"] == "replace":
                    original = next(m for m in view["materials"] if m["mime"].startswith("video/"))
                    source = await db.get(FileAsset, original["id"])
                    if spec.get("requires_original_audio") and (source.meta or {}).get("has_audio") is False:
                        raise LightError("MEDIA_TEMPLATE_AUDIO_REQUIRED", "这份模板需要原片对白，请选择带原声的完整原片。", 409)
                    run_video_spec = {**spec, "original_asset_id": source.id, "original_key": source.oss_key}
                if body.action == "render" and _review_old_script(form) and not body.keep_template_script:
                    raise LightError("MEDIA_TEMPLATE_REVIEW_SCRIPT",
                                     f"目标规格已恢复为 {media_video_spec.label(spec)}。请核对旧剧本，选择保留或重新编剧。", 409)
                if body.action == "render" and form.get("run") and "template_video_spec" not in form["run"]:
                    # Old shot and export keys refer to the previous cut. Keep their history intact.
                    form = {**form, "revision": form["revision"] + 1}
                if form.get("review_legacy_template_script"):
                    form = {**form, "review_legacy_template_script": False}
                row.light_production = form
            if body.action != "prepare":
                form = _draft_checkpoint(row, form, None)
                row.light_production = form
            else:
                form = _draft_checkpoint(row, form, draft_token)
                if row.light_entry == "poster" and "poster_brief" not in form:
                    form = {**form, "poster_brief": {"subject": form.get("poster_title", ""), "facts": form["script"]}}
            current_run = form.get("run") or {}
            if body.action in {"render", "edit", "apply", "dismiss"} and current_run.get("action") == "prepare":
                await cancel_event(db, user_id, f"production:{row.id}:review:{current_run['id']}")
            if body.action == "render" and row.light_entry == "footage_edit":
                from light.production_narration import check_confirmation

                check_confirmation(form, body.narration_preview_id, lang or "zh-CN")
            if body.action == "edit":
                page = "style" if row.light_entry == "footage_edit" else "review"
                if row.light_entry == "video" and form.get("media_template"):
                    form = await media_templates.restore_pin(db, form)
                    form = {**form, "review_legacy_template_script": _review_old_script(form)}
                row.light_production = {**form, "revision": form["revision"] + 1, "page": page, "run": None,
                                        "edited_at": _now().isoformat()}
            elif body.action in {"apply", "dismiss"}:
                proposal = form.get("proposal")
                if not proposal:
                    raise LightError("LIGHT_PRODUCTION_STATE", "There is no pending proposal", 409)
                await cancel_event(db, user_id, f"production:{row.id}:proposal:{form['revision']}")
                row.light_production = {**form, "revision": form["revision"] + 1, "proposal": None,
                                        **({"run": None, "page": "review"} if proposal.get("kind") == "template_copy" else {})}
                if body.action == "apply":
                    await _validate_fields(db, row, proposal["changes"])
                    _apply(row, proposal["changes"], from_agent=True)
            else:
                from core.config import get_config

                previous = form.get("run") or {}
                resuming_edition = (form.get("template_ref") and body.action == "render"
                                    and previous.get("revision") == form["revision"] and previous.get("action") == "render")
                if row.light_example_id and not resuming_edition and not form.get("media_template"):
                    await _require_reference(db, row.light_entry, row.light_example_id)
                config = get_config()
                same_render = body.action == "render" and previous.get("action") == "render" and previous.get("revision") == form["revision"]
                creative_motion = False
                if body.action == "render":
                    resuming_render = (previous.get("revision") == form["revision"] and previous.get("action") == "render"
                                       and previous.get("video_model"))
                    if config.model_tiers.product_video and resuming_render and not motion_adaptation.pinned(form):
                        row.video_model, row.video_resolution = previous["video_model"], previous.get("video_resolution")
                        creative_motion = previous.get("creative_motion") is True
                    else:
                        _select_remake_model(row, form)
                        if row.light_entry == "footage_edit" and form.get("creative_effects") is True:
                            video_tier, resolution = video_tiers.saved_selection(config, form, row.video_model, row.video_resolution)
                            if not config.model_tiers.product_video:
                                video_tier = video_tier or "fast"
                            creative_motion = video_tier in video_tiers.available_tiers(config)
                            if creative_motion:
                                row.video_model, row.video_resolution = video_tiers.resolve_tier(video_tier, resolution, config=config)
                            elif config.model_tiers.product_video:
                                raise LightError("LIGHT_VIDEO_TIER_UNAVAILABLE", "请选择可用的视频档位和画质。", 409)
                prefix = f"light:{row.id}:{form['revision']}"
                # A new App render uses the saved mode for all video templates, including older directors.
                # Keep the model chosen above and use the same authored template as creative input.
                target_duration = forms.target_duration(form, has_reference=bool(row.light_example_id)) if row.light_entry == "video" else None
                if (row.light_entry == "video" and not form.get("builtin_h3") and not form.get("template_ref")
                        and not (previous.get("action") == "render" and previous.get("revision") == form["revision"])
                        and (remake_case.applies("video", form) or form["template"] == GALLERY_WISHES)
                        and (target_duration or config.model_tiers.product_video or "perfect_film" in form or "output_language" in form)):
                    selected = form["template"]
                    recipe = (forms.gallery_recipe() if selected == GALLERY_WISHES else
                              h3_recipes.recipe(selected) if selected in h3_recipes.TEMPLATES else
                              {"title": selected, "direction": forms.TEMPLATES["video"][selected]})
                    form = {**form, "agent_recipe": True, "template_recipe": recipe}
                exact_remake = remake_case.applies(row.light_entry, form)
                gallery_remake = row.light_entry == "video" and form["template"] == GALLERY_WISHES and not form.get("agent_recipe")
                version = remake_case.version_for(form) if exact_remake else None
                if exact_remake:
                    prefix = f"{prefix}:{version}"
                elif gallery_remake:
                    prefix = f"{prefix}:{GALLERY_WISHES_VERSION}"
                if same_render and previous.get("job_prefix"):
                    prefix = previous["job_prefix"]
                prior = form.get("run") or {}
                preserved = prior.get("remake_adaptation") if prior.get("job_prefix") == prefix else None
                prepared = form.get("remake_adaptation")
                if exact_remake and form.get("template") == product_story_plan.TEMPLATE:
                    if form.get("remake_prepared_for") != remake_case.input_fingerprint(form):
                        prepared = None
                saved_plan = preserved or prepared
                output_language = video_language.output_name(form, lang)
                legacy_language = (video_language.for_form(form, lang)
                                   if row.light_entry in {"video", "footage_edit"} else None)
                if prior.get("job_prefix") == prefix and prior.get("action") == body.action:
                    output_language = prior.get("output_language") or output_language
                jobs = (await db.scalars(select(VideoJob).where(
                    VideoJob.session_id == row.id, VideoJob.idempotency_key.startswith(prefix + ":"),
                ))).all()
                existing = [{"id": j.id, "kind": j.kind, "key": j.idempotency_key, "status": j.status,
                             "asset_id": j.output_asset_id} for j in jobs]
                retry_rejected = []
                if row.light_entry == "video" and same_render:
                    from tool.video_providers import retryable_safety_refusal

                    retry_rejected = [j.id for j in jobs if retryable_safety_refusal(j)]
                artwork = []
                if (form.get("template_ref") or form.get("builtin_h3") or form.get("agent_recipe")) and body.action == "render" and prior.get("job_prefix") == prefix:
                    # Reuse only artwork from this revision in this buyer's session.
                    created_since = datetime.fromisoformat(form["edited_at"]) if form.get("edited_at") else row.created_at
                    images = await db.scalars(owned_ready_query(user_id, workspace_id).where(
                        FileAsset.session_id == row.id, FileAsset.source == "agent", FileAsset.mime.like("image/%"),
                        FileAsset.transient.is_(False), FileAsset.created_at >= created_since,
                    ).order_by(FileAsset.created_at.desc()).limit(18))
                    artwork = [{"asset_id": image.id, "name": image.name} for image in images]
                if (exact_remake or gallery_remake) and body.action == "render":
                    from tool.tool import ToolContext
                    from tool.video_production import remaining_daily_submits

                    existing_shots = {job["key"].removeprefix(prefix + ":").partition(":")[0] for job in existing
                                      if job["kind"] == "segment" and job["key"].startswith(prefix + ":shot")
                                      and job["status"] not in {"failed", "cancelled"}}
                    if gallery_remake:
                        total = len(forms.gallery_recipe()["shots"])
                    elif form.get("template") == product_story_plan.TEMPLATE and not saved_plan:
                        total = len(commercial_plan.BEATS)
                    elif version == wan_story.VERSION:
                        total = wan_story.shot_count({"remake_adaptation": saved_plan})
                    else:
                        total = len(remake_case.manifest()["shots"])
                    required = max(0, total - len(existing_shots))
                    remaining = await remaining_daily_submits(ToolContext(user_id=user_id))
                    if remaining is not None and remaining < required:
                        raise LightError("LIGHT_REMAKE_VIDEO_LIMIT",
                                         f"The remake needs {required} video submissions; {remaining} remain in 24 hours.",
                                         429, needed=required, remaining=remaining)
                reference = remake_case.reference_copy(form) if exact_remake or form.get("agent_recipe") else ""
                prompt = forms.prompt_label(row.light_entry, body.action, lang, bool(form["script"]))
                if reference:
                    prompt += "\n\n" + reference
                client_id = f"light:{body.request_id}"
                try:
                    if task is None:
                        receipt = await accept_inbox_item_locked(
                            db, row, delivery="followup", prompt=prompt, attachments=form["asset_ids"],
                            client_id=client_id, agent=row.agent,
                            model=PRODUCT_CHAT_MODEL, variant=PRODUCT_CHAT_VARIANT,
                            video_model=row.video_model, video_resolution=row.video_resolution,
                            origin="human", origin_ref={"actor_user_id": user_id, "entrypoint": "light_production",
                                                        "action": body.action},
                        )
                        inbox_id = receipt.id
                    else:
                        task_receipt = await accept_task_command(
                            user_id=user_id, workspace_id=workspace_id, main_id=task.assistant_session_id,
                            task_id=task.id, expected_revision=task.control_revision,
                            idempotency_key=inbox_key("assistant-production", session_id, body.request_id),
                            client_message_id=client_id, prompt=prompt, attachments=form["asset_ids"],
                            model=PRODUCT_CHAT_MODEL, variant=PRODUCT_CHAT_VARIANT, variant_explicit=True,
                            video_model=row.video_model, video_resolution=row.video_resolution,
                            transaction=transaction, production_action=body.action,
                        )
                        inbox_id = task_receipt["inbox_id"]
                except InboxAttachmentError as exc:
                    raise LightError("LIGHT_PRODUCTION_ASSET", "A selected material is no longer available") from exc
                if body.action == "prepare" and draft_token:
                    form = {**form, _DRAFT: {**form[_DRAFT], "prepare_id": inbox_id}}
                row.light_production = {**form, "run": {"id": inbox_id, "action": body.action,
                                        "client_id": body.request_id, "revision": form["revision"], "job_prefix": prefix,
                                        **({"client_action": requested_action} if body.action != requested_action else {}),
                                        **({"copy_fit": "ready" if resume_copy or (same_render and existing) else "pending",
                                            "copy_locale": lang or "zh-CN"}
                                           if run_video_spec and run_video_spec["mode"] == "remake" and body.action == "render" else {}),
                                        "chat_model": PRODUCT_CHAT_MODEL, "chat_variant": PRODUCT_CHAT_VARIANT,
                                        **({"retry_rejected_jobs": retry_rejected} if retry_rejected else {}),
                                        "existing": existing,
                                        **({"artwork": artwork} if artwork else {}),
                                        **({"gallery_plan": prior["gallery_plan"]}
                                           if (form["template"] == GALLERY_WISHES and body.action == "render"
                                               and prior.get("job_prefix") == prefix and prior.get("gallery_plan"))
                                           else {}),
                                        **({"output_language": output_language}
                                           if row.light_entry == "video" or "output_language" in form else {}),
                                        **({"perfect_film": form.get("perfect_film") is True,
                                            "target_duration": target_duration,
                                            **({"template_video_spec": run_video_spec} if run_video_spec else {})}
                                           if row.light_entry == "video" else {}),
                                        **({"video_language": legacy_language} if legacy_language else {}),
                                        **({"artwork_language": forms.artwork_language(form, lang)}
                                           if row.light_entry in forms.IMAGE_ENTRIES else {}),
                                        **({"confirmed_narration": {"shots": form["narration_draft"]["shots"],
                                                                     "preview": form["narration_preview"]}}
                                           if (body.action == "render" and row.light_entry == "footage_edit"
                                               and form.get("redo_narration")) else {}),
                                        **({"creative_motion": True, "video_model": row.video_model,
                                            "video_resolution": row.video_resolution} if creative_motion else {}),
                                        **({"video_model": row.video_model, "video_resolution": row.video_resolution,
                                            "music_style": "off" if motion_adaptation.pinned(form) else production_music.preference(form),
                                            "music_template": form["template"]}
                                           if body.action == "render" and row.light_entry == "video" else {})}}
                if exact_remake:
                    if form.get("template") == silk_road.TEMPLATE and body.action == "render":
                        resuming = prior.get("action") == "render" and prior.get("job_prefix") == prefix
                        controls = prior.get("silk_controls") if resuming else {
                            "beat_music": form.get("beat_music", True),
                            "align_handoff": True,
                        }
                    else:
                        controls = None
                    row.light_production = {**row.light_production, "run": {
                        **row.light_production["run"], "remake_version": version, "remake_adaptation": preserved,
                        **({"video_language": saved_plan.get("language", "zh")}
                           if body.action == "render" and saved_plan and "output_language" not in form else {}),
                        **({"silk_controls": controls} if controls is not None else {}),
                        **({k: prior[k] for k in ("wan_cuts", "wan_final_key", "wan_review_version", "wan_edit_history", "wan_quality", "wan_coverage", "soda_visual_review", "shot_inputs", "director_decisions", "brand_repairs", "commercial_repairs", "commercial_auto_staging", "commercial_carry_calibration") if k in prior}
                           if version == wan_story.VERSION and prior.get("job_prefix") == prefix else {}),
                        **(_brand_retry(prior) if body.action == "render" and prior.get("job_prefix") == prefix else {}),
                    }}
                queued = True
            row.updated_at = _now()
    if queued:
        schedule_inbox_wake(session_id, user_id)
    return await get(user_id, workspace_id, session_id)
