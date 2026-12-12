"""The media library, author trials and publication decisions."""

import hashlib
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import JSON, String, and_, cast, func, or_, select, type_coerce, update

from assets.service import owned_ready_query
from core.identifier import ascending
from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.light_example import LightExample
from db.models.media_template import (
    MediaTemplate as Family, MediaTemplateAdminTrial as AdminTrial, MediaTemplateEdition as Edition,
    MediaTemplateImport as Import,
    MediaTemplateReview as Review, MediaTemplateSubmission as Submission, MediaTemplateTrial as Trial,
)
from db.models.message import Message
from db.models.motion_workshop import MotionWorkshop
from db.models.part import Part
from db.models.session import Session
from db.models.user import User
from db.models.user_skill import UserSkill
from db.models.video_job import VideoJob
from db.models.video_template import VideoTemplateEdition
from db.models.workspace import Workspace
from light import examples, media_video_spec, media_workflow, motion_admissions, motion_recommend, taxonomy, video_templates
from light.media_motion_spec import MOTION_OWNER_ID, MOTION_WORKSPACE_ID, MotionSpec
from light.mode import LightError
from light.production_form import EntryId, RETIRED_VIDEO_TEMPLATES

PREFIX = "mt_"
BUILTIN_PREFIX = "mtb_"
# Saved productions still resolve the titles of retired built-ins.
_BUILTIN_VIDEO = {
    "gallery_wishes": ("画廊里的三个愿望", None),
    "product_story": ("品牌剧情广告", "headphone-ad"),
    "shortcut_story": ("先一步做到", "shortcut-story"),
    "silk_road": ("丝路留香", "silk-road"),
    "soda_story": ("苏打水广告", "soda-story"),
    "twist": ("这单谁买", "crawfish-remake"),
}
BUILTIN_VIDEO = {key: card for key, card in _BUILTIN_VIDEO.items() if key not in RETIRED_VIDEO_TEMPLATES}
_MEDIA_FIELDS = (
    "shop", "brief", "script", "product_name", "poster_title", "dishes", "reference_copy", "notes",
    "keep_original", "promotion_brief", "output_language", "perfect_film", "video_tier", "video_resolution", "music_style",
    "beat_music", "redo_narration", "creative_effects",
)


# Closed by a reviewer. The author continues from a new draft version.
REOPENABLE = ("rejected", "withdrawn")
DELETABLE = ("draft", *REOPENABLE)


def now():
    return datetime.now(timezone.utc)


class Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    entry_id: EntryId
    asset_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=2, max_length=120)
    recipe: str = Field(min_length=20, max_length=12000)
    video_spec: media_video_spec.VideoSpec | None = None
    workflow_prompts: dict[str, str] | None = Field(default=None, max_length=512)
    revises_edition_id: str | None = Field(default=None, max_length=64)
    _clean = field_validator("title", "recipe")(video_templates._portable)

    @field_validator("video_spec")
    @classmethod
    def authored_spec(cls, value):
        if value is not None and value.mode == "motion":
            raise ValueError("Motion templates must be imported with a platform-owned reference.")
        return value

    @field_validator("workflow_prompts")
    @classmethod
    def portable_prompts(cls, value):
        if value is not None:
            if any(not text.strip() or len(text) > 12000 for text in value.values()):
                raise ValueError("Each reusable step needs a creative direction of 1–12000 characters.")
            for text in value.values():
                video_templates._portable(text)
        return value


def missing():
    return LightError("MEDIA_TEMPLATE_NOT_FOUND", "模板、会话或成片不可用。", 404)


def conflict(message: str):
    return LightError("MEDIA_TEMPLATE_STATE", message, 409)


def bad_category():
    return LightError("MEDIA_TEMPLATE_CATEGORY", "请选择该功能下的类型，以及有效的行业。", 422)


def _filed(industries):
    """How a card names its industries; an empty list reads as 通用 on every client."""
    return {"industries": list(industries), "industry_labels": [taxonomy.taxonomy().label(i) for i in industries]}


def _serves(industry):
    """Editions filed under ``industry``, and the universal ones."""
    stored = cast(Edition.industries, String)
    return or_(stored == "[]", stored.contains(f'"{industry}"', autoescape=True))


def scenes_of(edition) -> list[str]:
    """Every type an edition is filed under; rows from before multiple types carry only ``scene``."""
    return list(edition.scenes or ([edition.scene] if edition.scene else []))


def _typed(scene):
    """Editions filed under ``scene``, as their first type or any other."""
    return or_(Edition.scene == scene, cast(Edition.scenes, String).contains(f'"{scene}"', autoescape=True))


def _edition():
    return select(Edition, Family).join(Family, Family.id == Edition.template_id).where(Family.deleted_at.is_(None))


async def soft_delete_family(db, family_id: str, edition_id: str) -> datetime:
    """Serialize against submission and review, which also take the family lock."""
    family = await db.get(Family, family_id, with_for_update=True)
    if family is None:
        raise missing()
    if family.deleted_at:
        return family.deleted_at
    if await db.scalar(select(Edition.id).where(Edition.template_id == family_id,
                                               Edition.status == "listed").limit(1)):
        raise LightError("MEDIA_TEMPLATE_DELETE_LISTED", "请先下架模板，再删除。", 409)
    if await db.scalar(select(Edition.id).where(Edition.template_id == family_id,
                                               Edition.status == "pending").limit(1)):
        raise LightError("MEDIA_TEMPLATE_DELETE_PENDING", "请先撤回审核，再删除模板。", 409)
    latest = (await db.execute(select(Edition.id, Edition.status).where(Edition.template_id == family_id)
                               .order_by(Edition.version.desc()).limit(1))).first()
    if latest is None or latest.id != edition_id or latest.status not in DELETABLE:
        raise LightError("MEDIA_TEMPLATE_DELETE_STATE", "请从最新的草稿、已驳回或已下架版本删除模板。", 409)
    family.deleted_at = now()
    return family.deleted_at


async def delete_edition(edition_id: str, *, owner: tuple[str, str] | None = None) -> None:
    from light import motion_workshop

    async with get_db_session() as db:
        statement = (select(Edition.template_id, Edition.source_session_id, Edition.video_spec)
                     .join(Family, Family.id == Edition.template_id).where(Edition.id == edition_id))
        if owner is not None:
            statement = statement.where(Family.owner_id == owner[0], Family.workspace_id == owner[1])
        selected = (await db.execute(statement)).first()
        if selected is None or (selected.video_spec or {}).get("mode") != "motion":
            raise missing()
        motion_admissions.require_open()
        # Workshop submissions acquire the draft lock before the family lock.
        draft = await db.scalar(select(MotionWorkshop).where(
            MotionWorkshop.session_id == selected.source_session_id,
            MotionWorkshop.id == selected.template_id.removeprefix("mf_"),
        ).with_for_update()) if selected.template_id.startswith("mf_") else None
        if draft is not None:
            await motion_workshop.soft_delete_locked(db, draft, edition_id=edition_id)
        else:
            await soft_delete_family(db, selected.template_id, edition_id)


async def owned(db, user_id, workspace_id, edition_id, *, lock=False):
    statement = _edition().where(Edition.id == edition_id, Family.owner_id == user_id,
                                 Family.workspace_id == workspace_id)
    result = (await db.execute(statement.with_for_update(of=Family) if lock else statement)).first()
    if not result:
        raise missing()
    edition, family = result
    if lock:
        # Refresh after taking the family lock to see any concurrent review.
        await db.refresh(edition)
    return edition, family


async def _require_current_draft(db, edition):
    if edition.status != "draft":
        raise conflict("只有草稿可以开始或确认试做。")
    if await db.scalar(select(Edition.id).where(
        Edition.template_id == edition.template_id, Edition.version > edition.version,
    ).limit(1)):
        raise conflict("请使用此模板的最新版本重新试做。")


def _public_query():
    platform_motion = and_(Family.owner_id == MOTION_OWNER_ID, Family.workspace_id == MOTION_WORKSPACE_ID,
                           Family.entry_id == "video", Edition.motion_spec.is_not(None))
    return (_edition().join(User, User.id == Family.owner_id).join(Workspace, Workspace.id == Family.workspace_id)
            .where(Edition.status == "listed", or_(User.is_active.is_(True), platform_motion), User.is_deleted.is_(False),
                   Workspace.is_deleted.is_(False), Edition.preview_key.is_not(None)))


async def public_edition(db, entry_id, edition_id):
    result = (await db.execute(_public_query().where(Edition.id == edition_id, Family.entry_id == entry_id))).first()
    if not result:
        raise missing()
    return result


def _motion_spec(edition):
    if (edition.video_spec or {}).get("mode") != "motion":
        return None
    try:
        return MotionSpec.model_validate(edition.motion_spec)
    except ValidationError:
        raise LightError("MEDIA_MOTION_SPEC_INVALID", "该动作参考模板暂不可用，请重新选择模板。", 409) from None


async def pin(db, edition, entry_id):
    pinned = {"id": edition.id, "title": edition.title, "version": edition.version, "recipe": edition.recipe}
    if entry_id == "video":
        if motion := _motion_spec(edition):
            pinned.update(video_spec=motion.video_spec(), motion_spec=motion.public_spec())
            return pinned
        spec = edition.video_spec
        if spec is None:
            source = await db.get(FileAsset, edition.source_asset_id)
            spec = await media_video_spec.resolve(db, source, edition.recipe, None)
        pinned["video_spec"] = spec
        if edition.source_workflow:
            pinned["workflow"] = media_workflow.portable(edition.source_workflow)
    return pinned


async def restore_pin(db, form):
    """Older sessions already pin the immutable edition; recover its portable facts only."""
    selected = form.get("media_template")
    if not selected:
        return form
    prior = selected.get("video_spec")
    edition = await db.get(Edition, selected["id"])
    if not edition:
        raise missing()
    if (edition.video_spec or {}).get("mode") == "motion":
        fresh = await pin(db, edition, "video")
        if fresh == selected and not form.get("video_duration"):
            return form
        return {**form, "media_template": fresh, "video_duration": 0}
    if prior is None:
        selected = await pin(db, edition, "video")
    elif edition.video_spec and prior != edition.video_spec:
        selected = {**selected, "video_spec": edition.video_spec}
    if edition.source_workflow and not selected.get("workflow"):
        selected = {**selected, "workflow": media_workflow.portable(edition.source_workflow)}
    if selected is not form["media_template"]:
        form = {**form, "media_template": selected}
    if form.get("video_duration") and (form.get("media_template_trial") or selected["video_spec"]["mode"] == "replace"):
        form = {**form, "video_duration": 0}
    return form


def _require_mutable_edition(edition):
    if (edition.video_spec or {}).get("mode") == "motion":
        motion_admissions.require_open()


def _media_matches(entry, mime):
    return mime.startswith("image/" if entry in {"menu", "poster"} else "video/")


async def _pro_source(db, user_id, workspace_id, session_id, asset_id, entry_id):
    from light.production import _views
    from light.production_outputs import advanced_result_messages

    session = await db.scalar(select(Session).where(
        Session.id == session_id, Session.user_id == user_id, Session.workspace_id == workspace_id,
        Session.is_deleted.is_(False), Session.kind == "normal",
    ))
    asset = await db.scalar(owned_ready_query(user_id, workspace_id).where(
        FileAsset.id == asset_id, FileAsset.source == "agent", FileAsset.transient.is_(False),
    ))
    if not session or not asset or not _media_matches(entry_id, asset.mime) or asset.session_id != session.id:
        raise missing()
    # Advanced customization keeps the guided session ID. Only results of
    # an advanced turn can be extracted from those conversations.
    appearance = select(Part).join(Message, Message.id == Part.message_id).where(
        Part.session_id == session.id, Part.user_id == user_id, Part.type == "file",
        Message.role == "assistant", type_coerce(Part.data, JSON)["asset_id"].as_string() == asset.id,
    )
    parts = (await db.scalars(appearance)).all()
    if session.light_production:
        marks = await advanced_result_messages(db, [session], {session.id: parts}, {})
        if (session.light_production.get("media_template_trial") or not marks or
                not any(p.message_id in marks for p in parts)):
            raise missing()
        if (await _views(db, [session]))[0]["status"] != "completed":
            raise conflict("请先在专业版对话里完成作品。")
    if not parts:
        raise conflict("请先把已完成的作品发到这条专业版对话。")
    if entry_id in {"video", "footage_edit"}:
        composed = await db.scalar(select(VideoJob.id).where(
            VideoJob.session_id == session.id, VideoJob.user_id == user_id,
            VideoJob.output_asset_id == asset.id, VideoJob.kind.in_(("compose", "render")),
            VideoJob.status == "completed",
        ).limit(1))
        final_attachment = any((part.data.get("relation") or {}).get("role") in {"final", "result"} for part in parts)
        if not composed and not final_attachment:
            raise conflict("请选择对话中已交付的成片。")
    return asset


async def save(user_id, workspace_id, session_id, body: Draft):
    from session.internal_parts import begin_session_write, lock_owned_session

    async with get_db_session() as db:
        await begin_session_write(db)
        try:
            await lock_owned_session(db, session_id, user_id)
        except LookupError:
            raise missing() from None
        return await save_draft(db, user_id, workspace_id, session_id, body)


async def save_draft(db, user_id, workspace_id, session_id, body: Draft, *, workflow_signature=None):
    """Save in the caller's transaction so a card decision and its draft commit together."""
    source = await _pro_source(db, user_id, workspace_id, session_id, body.asset_id, body.entry_id)
    spec = workflow = None
    if body.entry_id == "video":
        spec = await media_video_spec.resolve(db, source, body.recipe, body.video_spec, require_source=True)
        workflow = await media_workflow.capture(db, source, shot_spans=spec["shot_spans"])
        if workflow_signature and media_workflow.signature(workflow) != workflow_signature:
            raise conflict("选中成片的制作记录已变化，请重新核对模板确认卡。")
        media_workflow.bind_prompts(workflow, body.workflow_prompts)
    await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
    if body.revises_edition_id:
        revised, family = await owned(db, user_id, workspace_id, body.revises_edition_id, lock=True)
        _require_mutable_edition(revised)
        if body.entry_id != family.entry_id:
            raise conflict("模板版本须沿用原有一级分类。")
    else:
        # Retries find the same family.
        identity = "\0".join((user_id, workspace_id, source.id, body.entry_id, body.title))
        key = "mf_" + hashlib.sha256(identity.encode()).hexdigest()[:40]
        family = await db.get(Family, key, with_for_update=True)
        if not family:
            family = Family(id=key, owner_id=user_id, workspace_id=workspace_id, entry_id=body.entry_id)
            db.add(family)
            await db.flush()
    latest = await db.scalar(select(Edition).where(Edition.template_id == family.id)
                             .order_by(Edition.version.desc()).limit(1))
    # A closed version never absorbs a save, so an unchanged recipe can still be tried and submitted again.
    if (latest and latest.status not in REOPENABLE
            and (latest.source_asset_id, latest.title, latest.recipe, latest.video_spec, latest.source_workflow)
            == (source.id, body.title, body.recipe, spec, workflow)):
        return item(latest, family, private=True)
    if latest and latest.status == "pending":
        raise conflict("当前版本正在审核，请等待审核结果后再修订。")
    edition = Edition(id=ascending("mt"), template_id=family.id, version=latest.version + 1 if latest else 1,
                      source_session_id=session_id, source_asset_id=source.id, title=body.title,
                      recipe=body.recipe, video_spec=spec, source_workflow=workflow, status="draft", created_at=now())
    db.add(edition)
    await db.flush()
    return item(edition, family, private=True)


async def reopen(user_id, workspace_id, edition_id):
    """Copy the family's rejected or withdrawn latest version into a new draft."""
    async with get_db_session() as db:
        edition, family = await owned(db, user_id, workspace_id, edition_id, lock=True)
        _require_mutable_edition(edition)
        latest = await db.scalar(select(Edition).where(Edition.template_id == family.id)
                                 .order_by(Edition.version.desc()).limit(1))
        if edition.status not in REOPENABLE:
            raise conflict("只有被驳回或已下架的模板可以重新制作。")
        if latest.id != edition.id:
            # A repeated request finds the draft it already opened.
            if latest.status == "draft":
                return item(latest, family, private=True)
            raise conflict("此模板已有更新的版本，请刷新。")
        if not await db.scalar(owned_ready_query(user_id, workspace_id)
                               .where(FileAsset.id == edition.source_asset_id).with_only_columns(FileAsset.id)):
            raise conflict("原作已不可用。")
        draft = Edition(id=ascending("mt"), template_id=family.id, version=edition.version + 1,
                        source_session_id=edition.source_session_id, source_asset_id=edition.source_asset_id,
                        title=edition.title, recipe=edition.recipe, video_spec=edition.video_spec,
                        source_workflow=edition.source_workflow, status="draft", created_at=now())
        db.add(draft)
        await db.flush()
        return item(draft, family, private=True)


def _attachment(asset, *, public_key=None, mime=None, name=None):
    from core.oss import OssNotConfigured, get_oss
    key = public_key or (asset.oss_key if asset and not asset.is_deleted else None)
    if not key:
        return None
    mime = mime or asset.mime
    payload = {"mime": mime, "name": name or (asset.name if asset else ""), "media_url": None, "poster_url": None}
    try:
        oss = get_oss()
    except OssNotConfigured:
        return payload
    payload["media_url"] = oss.presign_get(key, examples.PREVIEW_SECONDS)
    process = (f"video/snapshot,t_1000,f_jpg,w_{examples.PREVIEW_WIDTH},m_fast,ar_auto" if mime.startswith("video/")
               else f"image/resize,w_{examples.PREVIEW_WIDTH}/format,jpg/quality,q_85")
    payload["poster_url"] = oss._presign("GET", key, examples.PREVIEW_SECONDS, subresource={"x-oss-process": process})
    return payload


def item(edition, family, *, private=False, motion=None):
    tax = taxonomy.taxonomy()
    result = {"id": edition.id, "example_id": edition.id, "family_id": family.id, "entry_id": family.entry_id,
              "title": edition.title, "version": edition.version, "scene": edition.scene,
              "scenes": (filed := scenes_of(edition)),
              "scene_labels": (labels := [tax.scene_label(family.entry_id, scene) for scene in filed]),
              # One line for every client, including those that know a single type.
              "scene_label": "、".join(labels),
              **_filed(edition.industries or []),
              "status": edition.status, "source": "creator", "created_at": edition.created_at.isoformat()}
    preview_key, preview_mime = edition.preview_key, edition.preview_mime
    if (edition.video_spec or {}).get("mode") == "motion":
        result["mode"] = "motion"
    # After a downgrade archived rows retain their preview and lineage.
    archived = edition.status in {"withdrawn", "superseded"} and edition.motion_spec is None
    motion = None if archived else motion or _motion_spec(edition)
    if motion:
        segment = motion.segments[0]
        result.update(scope=motion.scope, scope_label=tax.label(motion.scope),
                      needs=dict(motion.needs), need_names=dict(motion.need_names), duration_sec=motion.duration_sec,
                      aspect_ratio=segment.aspect_ratio, has_dialogue=motion.has_dialogue,
                      handheld_shape=motion.handheld_shape, tags=edition.tags or [])
        preview_key, preview_mime = motion.samples[0].output_key, "video/mp4"
    if private:
        return {**result, "recipe": edition.recipe, "source_session_id": edition.source_session_id}
    if preview_key:
        result.update(_attachment(None, public_key=preview_key, mime=preview_mime,
                                  name=edition.title) or {})
    return result


def builtin_card(template_id):
    from light.production_form import TEMPLATES, template_duration
    if template_id not in _BUILTIN_VIDEO or template_id not in TEMPLATES["video"]:
        raise missing()
    title, file = _BUILTIN_VIDEO[template_id]
    key = BUILTIN_PREFIX + template_id
    return {"id": key, "example_id": key, "entry_id": "video", "title": title, "scene": "story",
            "duration_sec": template_duration({"template": template_id}),
            "scene_label": taxonomy.taxonomy().scene_label("video", "story"), "status": "listed", "source": "builtin",
            **_filed([]), "mime": "video/mp4", "media_url": f"/api/media-templates/sample/{template_id}/video" if file else None,
            "poster_url": f"/api/media-templates/sample/{template_id}/cover"}


async def motion_candidates(db, filters, *, scene=None, industry=None):
    query = _public_query().where(Family.entry_id == "video", Edition.motion_spec.is_not(None))
    if scene:
        query = query.where(_typed(scene))
    if industry:
        query = query.where(_serves(industry))
    candidates = []
    for edition, family in (await db.execute(query.order_by(Edition.created_at.desc(), Edition.id))).all():
        try:
            motion = _motion_spec(edition)
        except LightError as exc:
            if exc.code != "MEDIA_MOTION_SPEC_INVALID":
                raise
            continue
        if motion and filters.matches(motion, edition.tags or []):
            candidates.append((edition, family, motion))
    return candidates


async def catalog(entry_id, scene=None, industry=None, *, motion_filters: motion_recommend.MotionFilters | None = None):
    await taxonomy.refresh()
    async with get_db_session() as db:
        if motion_filters is not None:
            if entry_id != "video":
                return []
            rows = await motion_candidates(db, motion_filters, scene=scene, industry=industry)
            return [item(edition, family, motion=motion) for edition, family, motion in rows]
        query = _public_query().where(Family.entry_id == entry_id)
        if scene:
            query = query.where(_typed(scene))
        if industry:
            query = query.where(_serves(industry))
        editions = (await db.execute(query.order_by(Edition.created_at.desc()))).all()
        durations = {}
        if entry_id == "video" and editions:
            asset_ids = [edition.source_asset_id for edition, _ in editions if not (edition.video_spec or {}).get("duration_sec")]
            if asset_ids:
                durations = {asset_id: meta.get("duration_sec") for asset_id, meta in (await db.execute(
                    select(FileAsset.id, FileAsset.meta).where(FileAsset.id.in_(asset_ids))
                )).all() if isinstance(meta, dict)}
        created = []
        for edition, family in editions:
            try:
                card = item(edition, family)
            except LightError as exc:
                if exc.code != "MEDIA_MOTION_SPEC_INVALID":
                    raise
                continue
            seconds = card.get("duration_sec") or (edition.video_spec or {}).get("duration_sec") or durations.get(edition.source_asset_id)
            if isinstance(seconds, (int, float)) and seconds > 0:
                card["duration_sec"] = seconds
            created.append(card)
        legacy = (await db.scalars(select(LightExample).join(Import, Import.example_id == LightExample.id)
                                  .where(LightExample.entry_id == entry_id, LightExample.status == "active")
                                  .order_by(LightExample.rating.desc(), LightExample.created_at.desc()))).all()
        legacy_cards = []
        for row in legacy:
            if (scene and row.scene != scene) or (industry and row.industry != industry):
                continue
            if shown := examples.preview(row):
                legacy_cards.append({**shown, "id": row.id, "entry_id": entry_id, "scene": row.scene,
                                     "scene_label": taxonomy.taxonomy().scene_label(entry_id, row.scene),
                                     **_filed([row.industry]), "tags": row.tags or [], "status": "listed", "source": "example"})
        video_cards = []
        if entry_id == "video" and scene in {None, "story"}:
            rows = (await db.scalars(video_templates._visible().join(
                Import, Import.video_edition_id == VideoTemplateEdition.id
            ).order_by(VideoTemplateEdition.created_at.desc()))).all()
            video_cards = [{**video_templates.card(row), "id": row.id, "entry_id": entry_id, "scene": "story",
                            "scene_label": taxonomy.taxonomy().scene_label("video", "story"),
                            **_filed([]), "status": "listed", "source": "legacy_video"} for row in rows]
    builtin = [builtin_card(key) for key in BUILTIN_VIDEO] if entry_id == "video" and scene in {None, "story"} else []
    return builtin + created + video_cards + legacy_cards


async def public_detail(entry_id, edition_id):
    await taxonomy.refresh()
    async with get_db_session() as db:
        edition, family = await public_edition(db, entry_id, edition_id)
        return item(edition, family)


async def start_trial(user_id, workspace_id, edition_id, lang):
    from light import production
    from light.production_form import StartForm

    async with get_db_session() as db:
        edition, family = await owned(db, user_id, workspace_id, edition_id)
        await _require_current_draft(db, edition)
        body = StartForm(entry_id=family.entry_id)
        pinned = await pin(db, edition, family.entry_id)

    async def bind(db, row):
        current, _ = await owned(db, user_id, workspace_id, edition_id, lock=True)
        await _require_current_draft(db, current)
        db.add(Trial(session_id=row.id, edition_id=edition_id))

    return await production.create(user_id, workspace_id, body, lang, trial=pinned, on_created=bind)


async def _trial_evidence(db, family, edition, session_id):
    from light import production

    row = await production._lock(db, session_id, family.owner_id, family.workspace_id)
    trial = await db.get(Trial, session_id, with_for_update=True)
    if not trial or trial.edition_id != edition.id:
        raise missing()
    asset, view = await _trial_output(db, row, edition, family.entry_id)
    form = row.light_production
    snapshot = {"fields": {key: form[key] for key in _MEDIA_FIELDS if key in form}, "revision": form["revision"],
                "asset_ids": [a["id"] for a in view["materials"]]}
    return trial, asset, snapshot


async def _trial_output(db, row, edition, entry_id):
    from light import production

    form = row.light_production
    pinned = form.get("media_template") or {}
    if (row.light_entry != entry_id or not form.get("media_template_trial")
            or pinned.get("id") != edition.id or pinned.get("version") != edition.version):
        raise missing()
    # Advanced turns and post-production repair can also attach media to a
    # session. Only a completed render requested by the guided form counts.
    run = form.get("run") or {}
    if run.get("action") != "render" or run.get("revision") != form["revision"]:
        raise conflict("请在精简版使用本版本生成完整成品。")
    view = (await production._views(db, [row]))[0]
    if view["status"] != "completed" or not view.get("output"):
        raise conflict("请先在精简版完成试做。")
    asset = await db.scalar(owned_ready_query(row.user_id, row.workspace_id).where(
        FileAsset.id == view["output"]["id"], FileAsset.source == "agent",
    ).with_for_update())
    if not asset or not _media_matches(entry_id, asset.mime):
        raise conflict("试做的成品已不可用。")
    if entry_id == "video" and "template_video_spec" not in run:
        restored = await restore_pin(db, form)
        if production._review_old_script(restored):
            raise conflict("旧试做使用了此前的制作规格，请先核对剧本并按本版模板重新试做。")
    return asset, view


async def confirm(user_id, workspace_id, edition_id, session_id, output_id):
    async with get_db_session() as db:
        edition, family = await owned(db, user_id, workspace_id, edition_id, lock=True)
        _require_mutable_edition(edition)
        await _require_current_draft(db, edition)
        trial, asset, snapshot = await _trial_evidence(db, family, edition, session_id)
        if asset.id != output_id:
            raise conflict("成品已变化，请刷新后重新确认。")
        trial.output_asset_id, trial.snapshot, trial.confirmed_at = asset.id, snapshot, now()
    return {"session_id": session_id, "output_asset_id": output_id, "confirmed": True}


async def _copy_evidence(asset, edition_id):
    from core.oss import get_oss

    key = f"media-templates/{edition_id}/evidence/{asset.id}"
    copied = await get_oss().copy(asset.oss_key, key)
    if not copied or copied["size"] != asset.size:
        raise LightError("MEDIA_TEMPLATE_PREVIEW", "试做资料保存失败，可以重试提交。", 503)
    return {"key": key, "mime": asset.mime, "name": asset.name}


async def _freeze_author_trial(db, family, edition, session_id):
    trial, asset, snapshot = await _trial_evidence(db, family, edition, session_id)
    if not trial.confirmed_at or trial.output_asset_id != asset.id or trial.snapshot != snapshot:
        raise conflict("请重新确认本次试做。")
    material_ids = snapshot["asset_ids"]
    materials = (await db.scalars(owned_ready_query(family.owner_id, family.workspace_id).where(
        FileAsset.id.in_(material_ids),
    ))).all()
    if len(materials) != len(material_ids):
        raise conflict("请重新确认完整试做素材。")
    by_id = {material.id: material for material in materials}
    trial.snapshot = {**snapshot, "evidence": {
        "result": await _copy_evidence(asset, edition.id),
        "materials": [await _copy_evidence(by_id[asset_id], edition.id) for asset_id in material_ids],
    }}


async def submit(user_id, workspace_id, edition_id, session_id, scene, industries=(), scenes=None):
    from core.oss import get_oss
    from notifications.inbox import add_inbox

    chosen = list(scenes or ([scene] if scene else []))
    async with get_db_session() as db:
        edition, family = await owned(db, user_id, workspace_id, edition_id, lock=True)
        if edition.status == "pending":
            saved = await db.get(Submission, edition.id)
            if (saved and saved.trial_session_id == session_id
                    and scenes_of(edition) == taxonomy.taxonomy().typed_under(family.entry_id, chosen)
                    and edition.industries == taxonomy.taxonomy().filed_under(list(industries))):
                return item(edition, family, private=True)
        _require_mutable_edition(edition)
        await _require_current_draft(db, edition)
        known = await taxonomy.refresh(force=True)
        if known.typed_under(family.entry_id, chosen) is None or known.filed_under(list(industries)) is None:
            raise bad_category()
        if session_id is not None:
            await _freeze_author_trial(db, family, edition, session_id)
        source = await db.scalar(owned_ready_query(user_id, workspace_id).where(FileAsset.id == edition.source_asset_id)
                                 .with_for_update())
        if not source:
            raise conflict("原作已不可用。")
        # Public previews are independent of the author's private workspace asset.
        extension = source.name.rsplit(".", 1)[-1].lower() if "." in source.name else ""
        key = f"media-templates/{edition.id}/preview" + (f".{extension}" if extension.isalnum() else "")
        copied = await get_oss().copy(source.oss_key, key)
        if not copied or copied["size"] != source.size:
            raise LightError("MEDIA_TEMPLATE_PREVIEW", "样片保存失败，可以重试提交。", 503)
        await taxonomy.lock_edit(db)
        known = await taxonomy.for_write(db)
        filed, typed = known.filed_under(list(industries)), known.typed_under(family.entry_id, chosen)
        if typed is None or filed is None:
            raise bad_category()
        edition.preview_key, edition.preview_mime = key, source.mime
        edition.scene, edition.scenes, edition.industries = typed[0], typed, filed
        edition.status, edition.submitted_at = "pending", now()
        db.add(Submission(edition_id=edition.id, trial_session_id=session_id))
        reviewers = (await db.execute(select(User.id, User.default_workspace_id).where(
            User.role == "admin", User.is_active.is_(True), User.is_deleted.is_(False),
        ))).all()
        for reviewer, workspace in reviewers:
            if workspace:
                await add_inbox(db, workspace_id=workspace, user_id=reviewer, kind="media_template_pending",
                                title="有媒体模板待审核", body=f"《{edition.title}》v{edition.version}",
                                source_key=f"media-template:pending:{edition.id}",
                                link={"kind": "admin_media_templates"})
        return item(edition, family, private=True)


async def mine(user_id, workspace_id):
    async with get_db_session() as db:
        rows = (await db.execute(_edition().where(Family.owner_id == user_id, Family.workspace_id == workspace_id)
                                .order_by(Edition.created_at.desc()).limit(100))).all()
        ids = [edition.id for edition, _ in rows]
        trials = (await db.execute(select(Trial, Session).join(Session, Session.id == Trial.session_id)
                                   .where(Trial.edition_id.in_(ids), Session.is_deleted.is_(False))
                                   .order_by(Session.created_at.desc()))).all()
        reasons = dict((await db.execute(select(Review.edition_id, Review.reason)
                                       .where(Review.edition_id.in_(ids)).order_by(Review.created_at))).all())
        latest = {}
        for edition, family in rows:
            latest[family.id] = max(latest.get(family.id, 0), edition.version)
        creator = [{**item(edition, family, private=True), "reason": reasons.get(edition.id),
                    "can_trial": edition.status == "draft" and edition.version == latest[family.id],
                    "can_reopen": edition.status in REOPENABLE and edition.version == latest[family.id],
                 "trials": [{"session_id": session.id, "confirmed": bool(trial.confirmed_at),
                             "output_asset_id": trial.output_asset_id} for trial, session in trials
                            if trial.edition_id == edition.id]}
                for edition, family in rows]
        legacy = (await db.execute(
            select(VideoTemplateEdition, UserSkill, FileAsset.session_id)
            .join(Import, Import.video_edition_id == VideoTemplateEdition.id)
            .join(UserSkill, UserSkill.id == VideoTemplateEdition.skill_id)
            .join(FileAsset, FileAsset.id == VideoTemplateEdition.source_asset_id)
            .where(UserSkill.owner_id == user_id, UserSkill.workspace_id == workspace_id)
            .order_by(VideoTemplateEdition.created_at.desc()).limit(100)
        )).all()
        visible = set()
        if legacy:
            visible = set((await db.scalars(video_templates._visible().with_only_columns(VideoTemplateEdition.id)
                                            .where(VideoTemplateEdition.id.in_([row.id for row, _, _ in legacy])))).all())
        return creator + [{
            "id": row.id, "entry_id": "video", "title": row.manifest["title"], "version": row.version,
            "status": legacy_status(skill, visible=row.id in visible),
            "source": "legacy_video", "source_session_id": source,
            "source_asset_id": row.source_asset_id, "recipe": row.manifest.get("direction"),
            "reason": skill.listing_note,
        } for row, skill, source in legacy]


def legacy_status(skill, *, visible=True):
    if skill.status == "withdrawn" or skill.listing == "delisted":
        return "withdrawn"
    if skill.status != "published":
        return "draft"
    return "superseded" if skill.listing == "listed" and not visible else skill.listing



async def _review_edition(db, edition_id, *, lock=False):
    statement = _edition().where(Edition.id == edition_id, Edition.status != "draft")
    found = (await db.execute(statement.with_for_update(of=Family) if lock else statement)).first()
    if not found:
        raise missing()
    edition, family = found
    if lock:
        await db.refresh(edition)
    return edition, family


def _require_pending(edition):
    if edition.status != "pending":
        raise conflict("模板审核状态已变化，请刷新。")


async def _latest_admin_trial(db, edition_id, reviewer_id, workspace_id):
    return (await db.execute(select(AdminTrial, Session).join(Session, Session.id == AdminTrial.session_id)
                             .where(AdminTrial.edition_id == edition_id, Session.user_id == reviewer_id,
                                    Session.workspace_id == workspace_id, Session.is_deleted.is_(False))
                             .order_by(Session.created_at.desc(), Session.id.desc()).limit(1))).first()


async def start_admin_trial(reviewer_id, workspace_id, edition_id, lang):
    from light import production
    from light.production_form import StartForm

    async with get_db_session() as db:
        edition, family = await _review_edition(db, edition_id)
        _require_pending(edition)
        body = StartForm(entry_id=family.entry_id)
        pinned = await pin(db, edition, family.entry_id)
        previous = await _latest_admin_trial(db, edition_id, reviewer_id, workspace_id)
        previous_id = previous[0].session_id if previous else None

    async def bind(db, row):
        current, _ = await _review_edition(db, edition_id, lock=True)
        _require_pending(current)
        latest = await _latest_admin_trial(db, edition_id, reviewer_id, workspace_id)
        if (latest[0].session_id if latest else None) != previous_id:
            raise conflict("管理员试做已更新，请刷新后继续。")
        db.add(AdminTrial(session_id=row.id, edition_id=edition_id))

    return await production.create(reviewer_id, workspace_id, body, lang, trial=pinned, on_created=bind)


async def _admin_trial_output(db, edition, family, reviewer_id, workspace_id, session_id):
    from light import production

    latest = await _latest_admin_trial(db, edition.id, reviewer_id, workspace_id)
    if not latest or latest[0].session_id != session_id:
        raise conflict("请先完成你对当前待审版本的试做。")
    trial, _ = latest
    row = await production._lock(db, session_id, reviewer_id, workspace_id)
    asset, _ = await _trial_output(db, row, edition, family.entry_id)
    return trial, asset


async def confirm_admin_trial(reviewer_id, workspace_id, edition_id, session_id, output_id):
    async with get_db_session() as db:
        edition, family = await _review_edition(db, edition_id, lock=True)
        _require_mutable_edition(edition)
        _require_pending(edition)
        trial, asset = await _admin_trial_output(db, edition, family, reviewer_id, workspace_id, session_id)
        if asset.id != output_id:
            raise conflict("成品已变化，请刷新后重新确认。")
        if not trial.confirmed_at or trial.output_asset_id != asset.id:
            trial.output_asset_id, trial.confirmed_at = asset.id, now()
    return {"session_id": session_id, "output_asset_id": output_id, "confirmed": True}


async def _admin_trial_view(db, edition, reviewer_id, workspace_id):
    from light import production

    latest = await _latest_admin_trial(db, edition.id, reviewer_id, workspace_id)
    if not latest:
        return None
    trial, row = latest
    view = (await production._views(db, [row]))[0]
    confirmed = (bool(trial.confirmed_at) and view["status"] == "completed"
                 and trial.output_asset_id == (view.get("output") or {}).get("id"))
    return {"session_id": row.id, "status": view["status"], "confirmed": confirmed}


async def review_detail(edition_id, reviewer_id, workspace_id):
    async with get_db_session() as db:
        edition, family = await _review_edition(db, edition_id)
        submission = await db.get(Submission, edition.id)
        trial = await db.get(Trial, submission.trial_session_id) if submission and submission.trial_session_id else None
        snapshot = (trial.snapshot or {}) if trial else {}
        evidence = snapshot.get("evidence", {})
        motion = _motion_spec(edition) if edition.motion_spec is not None else None

        def display(asset):
            return _attachment(None, public_key=asset["key"], mime=asset["mime"], name=asset["name"]) if asset else None

        def workshop_sample(sample, index):
            media = _attachment(None, public_key=sample.output_key, mime="video/mp4", name=f"样片 {index}")
            if media and sample.workshop_image_sources:
                return {**media, "image_sources": sample.workshop_image_sources}
            return media

        return {**item(edition, family, private=True), "owner_id": family.owner_id,
                "original": _attachment(None, public_key=edition.preview_key, mime=edition.preview_mime,
                                        name=edition.title),
                "input": snapshot.get("fields"),
                "materials": [display(material) for material in evidence.get("materials", [])],
                "trial_result": display(evidence.get("result")),
                **({"workshop_samples": [workshop_sample(sample, index)
                                          for index, sample in enumerate(motion.samples, 1)],
                    "uses_original_soundtrack": motion.use_original_soundtrack,
                    "workshop_sample_reviews": [sample.workshop_review.model_dump(mode="json")
                                                for sample in motion.samples if sample.workshop_review]}
                   if motion else {}),
                "trial_session_id": submission.trial_session_id if submission else None,
                "admin_trial": await _admin_trial_view(db, edition, reviewer_id, workspace_id),
                "decisions": [{"decision": review.decision, "reviewer_id": review.reviewer_id, "reason": review.reason,
                               "created_at": review.created_at.isoformat()}
                              for review in (await db.scalars(select(Review).where(Review.edition_id == edition.id)
                                                             .order_by(Review.created_at))).all()]}


async def decide(edition_id, reviewer_id, workspace_id, decision, reason, admin_trial_session_id):
    from notifications.inbox import add_inbox

    async with get_db_session() as db:
        edition, family = await _review_edition(db, edition_id, lock=True)
        _require_mutable_edition(edition)
        expected = "listed" if decision == "withdrawn" else "pending"
        if edition.status != expected:
            raise conflict("模板审核状态已变化，请刷新。")
        submission = await db.get(Submission, edition.id)
        admin_trial = None
        if decision == "listed":
            if not edition.preview_key:
                raise conflict("审核所需的成品已不可用。")
            admin_trial, asset = await _admin_trial_output(db, edition, family, reviewer_id, workspace_id,
                                                           admin_trial_session_id)
            if not admin_trial.confirmed_at or admin_trial.output_asset_id != asset.id:
                raise conflict("请先确认你对当前待审版本的试做成品。")
            await db.execute(update(Edition).where(Edition.template_id == edition.template_id, Edition.status == "listed")
                             .values(status="superseded"))
        edition.status = decision
        db.add(Review(id=ascending("mtr"), edition_id=edition.id,
                      trial_session_id=submission.trial_session_id if submission else None,
                      admin_trial_session_id=admin_trial.session_id if admin_trial else None,
                      reviewer_id=reviewer_id, decision=decision, reason=reason, created_at=now()))
        message = {"listed": "模板已上架", "rejected": "模板未通过审核", "withdrawn": "模板已下架"}[decision]
        await add_inbox(db, workspace_id=family.workspace_id, user_id=family.owner_id, kind="media_template_review",
                        title=message, body=f"《{edition.title}》v{edition.version}" + (f"。{reason}" if reason else ""),
                        source_key=f"media-template:{decision}:{edition.id}",
                        link={"kind": "media_templates", "workspaceId": family.workspace_id, "jobId": edition.id})
        return item(edition, family, private=True)


async def classify(edition_id, scene, industries, scenes=None):
    """A reviewer files a submitted template under another type or other industries."""
    async with get_db_session() as db:
        edition, family = await _review_edition(db, edition_id, lock=True)
        if (edition.video_spec or {}).get("mode") == "motion":
            raise conflict("动作参考模板的分类由当前版本确定，请发布新版本调整分类。")
        await taxonomy.lock_edit(db)
        known = await taxonomy.for_write(db)
        filed = known.filed_under(list(industries))
        typed = known.typed_under(family.entry_id, list(scenes or ([scene] if scene else [])))
        if typed is None or filed is None:
            raise bad_category()
        edition.scene, edition.scenes, edition.industries = typed[0], typed, filed
        await taxonomy.refresh(force=True)
        return item(edition, family, private=True)


async def admin_list(entry_id, scene, status, query, limit, offset, industry=None):
    """Merge the shared index, with filtering and paging before detail loading."""
    await taxonomy.refresh()
    async with get_db_session() as db:
        def filtered(stmt, entry, category, state, title, timestamp, serves=None, typed=None):
            if entry_id:
                stmt = stmt.where(entry == entry_id)
            if scene:
                stmt = stmt.where(category == scene if typed is None else typed)
            if industry and serves is not None:
                stmt = stmt.where(serves)
            if status:
                stmt = stmt.where(state == status)
            if query:
                stmt = stmt.where(title.icontains(query, autoescape=True))
            return stmt.order_by(timestamp.desc()).limit(limit + offset + 1)

        from sqlalchemy import case, literal
        creator = filtered(_edition().where(Edition.status != "draft"), Family.entry_id, Edition.scene,
                           Edition.status, Edition.title, Edition.created_at, _serves(industry), _typed(scene))
        legacy_status = case((LightExample.status == "active", "listed"), else_="withdrawn")
        historical = filtered(select(LightExample, legacy_status)
                              .join(Import, Import.example_id == LightExample.id), LightExample.entry_id,
                              LightExample.scene, legacy_status, LightExample.title, LightExample.created_at,
                              LightExample.industry == industry)
        video_status = case(
            (or_(UserSkill.status == "withdrawn", UserSkill.listing == "delisted"), "withdrawn"),
            (and_(UserSkill.listing == "listed", VideoTemplateEdition.id.not_in(
                video_templates._visible().with_only_columns(VideoTemplateEdition.id)
            )), "superseded"), else_=UserSkill.listing,
        )
        old_video = filtered(select(VideoTemplateEdition, UserSkill, video_status)
                             .join(Import, Import.video_edition_id == VideoTemplateEdition.id)
                             .join(UserSkill, UserSkill.id == VideoTemplateEdition.skill_id)
                             .where(UserSkill.status.in_(("published", "withdrawn"))), literal("video"), literal("story"),
                             video_status, type_coerce(VideoTemplateEdition.manifest, JSON)["title"].as_string(),
                             VideoTemplateEdition.created_at)
        created = [item(edition, family) for edition, family in (await db.execute(creator)).all()]
        history = [{"id": row.id, "entry_id": row.entry_id, "scene": row.scene, "title": row.title,
                    "scene_label": taxonomy.taxonomy().scene_label(row.entry_id, row.scene),
                    **_filed([row.industry]), "source": "example",
                    "status": state, "created_at": row.created_at.isoformat()}
                   for row, state in (await db.execute(historical)).all()]
        videos = [{"id": row.id, "entry_id": "video", "scene": "story", "title": row.manifest["title"],
                   "scene_label": taxonomy.taxonomy().scene_label("video", "story"), **_filed([]),
                   "source": "legacy_video",
                   "status": state, "created_at": row.created_at.isoformat(), "version": row.version}
                  for row, _skill, state in (await db.execute(old_video)).all()]
    builtins = []
    if entry_id in {None, "video"} and scene in {None, "story"} and status in {None, "listed"}:
        builtins = [builtin_card(key) for key in BUILTIN_VIDEO]
        if query:
            builtins = [row for row in builtins if query.casefold() in row["title"].casefold()]
    results = sorted(created + history + videos, key=lambda row: (row["created_at"], row["id"]), reverse=True) + builtins
    return {"items": results[offset:offset + limit], "has_more": len(results) > offset + limit}


async def legacy_detail(edition_id):
    async with get_db_session() as db:
        result = (await db.execute(select(VideoTemplateEdition, UserSkill)
                                  .join(UserSkill, UserSkill.id == VideoTemplateEdition.skill_id)
                                  .join(Import, Import.video_edition_id == VideoTemplateEdition.id)
                                  .where(VideoTemplateEdition.id == edition_id, UserSkill.status.in_(("published", "withdrawn"))))).first()
        if not result:
            raise missing()
        edition, skill = result
        asset = await db.get(FileAsset, edition.source_asset_id)
        return {"id": edition.id, "title": edition.manifest["title"], "version": edition.version,
                "recipe": edition.manifest.get("direction"), "status": legacy_status(skill), "owner_id": skill.owner_id,
                "source": "legacy_video", "family_id": edition.template_id, "catalog_id": "community:" + skill.id, "original": _attachment(
                    asset, public_key=edition.preview_key, mime=asset.mime if asset else "video/mp4"),
                "input": None, "materials": [], "trial_result": None, "decisions": []}
