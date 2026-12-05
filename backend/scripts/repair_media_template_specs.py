"""Recover immutable video specifications and historical session pins. Defaults to a dry run."""
import argparse
import asyncio
from collections import Counter
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import JSON, select, type_coerce

from core.config import get_config
from db.base import close_engine, get_db_session, init_engine
from db.models.file_asset import FileAsset
from db.models.media_template import MediaTemplate, MediaTemplateEdition, MediaTemplateTrial
from db.models.session import Session
from light import media_video_spec, production


async def repair(db, *, apply=False, measure=False, reviewed=(), align_sources=False, reviewed_only=False):
    counts = Counter()
    users, sources, specs = set(), {}, {}
    revisions = {item["id"]: item for item in reviewed}
    if len(revisions) != len(reviewed):
        raise ValueError("Duplicate edition in reviewed recovery file")
    if reviewed_only and not revisions:
        raise ValueError("A scoped repair requires reviewed editions")
    query = (select(MediaTemplateEdition, MediaTemplate, FileAsset)
             .join(MediaTemplate, MediaTemplate.id == MediaTemplateEdition.template_id)
             .join(FileAsset, FileAsset.id == MediaTemplateEdition.source_asset_id)
             .where(MediaTemplate.entry_id == "video").order_by(MediaTemplateEdition.id))
    if reviewed_only:
        query = query.where(MediaTemplateEdition.id.in_(revisions))
    if apply:
        query = query.with_for_update(of=MediaTemplateEdition)
    for edition, family, asset in (await db.execute(query)).all():
        counts["editions_checked"] += 1
        if (asset.user_id, asset.session_id) != (family.owner_id, edition.source_session_id):
            raise ValueError(f"Source ownership mismatch for edition {edition.id}")
        spec = edition.video_spec
        review = revisions.get(edition.id)
        if review:
            if review.get("source_asset_id", asset.id) != asset.id:
                raise ValueError(f"Selected final changed for {edition.id}")
            if hashlib.sha256(edition.recipe.encode()).hexdigest() != review["recipe_sha256"]:
                raise ValueError(f"Recipe changed for {edition.id}")
            before, after = review["before"], review["after"]
            allowed = {"shot_spans", "section_ends", "needs_confirmation"}
            if review.get("correction") == "remake_mode":
                if before.get("mode") != "replace" or after != media_video_spec.as_remake(before):
                    raise ValueError("Mode review only converts an identified source edit to a remake")
            elif any(before.get(k) != after.get(k) for k in (before.keys() | after.keys()) - allowed):
                raise ValueError("Timing review only changes the cut list and source confirmation")
            media_video_spec.VideoSpec.model_validate({k: v for k, v in after.items()
                                                       if k in media_video_spec.VideoSpec.model_fields})
            if spec != before and spec != after:
                raise ValueError(f"Stored specification changed for {edition.id}")
            if spec != after:
                spec = after
                counts["editions_to_update"] += 1
                users.add(family.owner_id)
                if apply:
                    edition.video_spec = spec
        if spec is None or align_sources:
            source = asset
            if measure and not (asset.meta or {}).get("duration_sec"):
                if asset.id not in sources:
                    sources[asset.id] = await media_video_spec.probe(asset)
                metadata = {**sources[asset.id], **{k: v for k, v in (asset.meta or {}).items() if v is not None}}
                source = SimpleNamespace(id=asset.id, user_id=asset.user_id, session_id=asset.session_id,
                                         workspace_id=asset.workspace_id, oss_key=asset.oss_key, meta=metadata)
            declared = media_video_spec.VideoSpec.model_validate({
                k: v for k, v in spec.items() if k in media_video_spec.VideoSpec.model_fields
            }) if spec else None
            resolved = await media_video_spec.resolve(db, source, edition.recipe, declared, require_source=align_sources)
            if resolved != spec:
                spec = resolved
                counts["editions_to_update"] += 1
                users.add(family.owner_id)
                if apply:
                    edition.video_spec = spec
        if not spec.get("duration_sec"):
            raise ValueError(f"Missing duration for edition {edition.id}; run with --measure-sources")
        if spec.get("needs_confirmation"):
            counts["editions_with_source_conflict"] += 1
        specs[edition.id] = (spec, family)
    if revisions.keys() - specs.keys():
        raise ValueError("Unknown video edition in reviewed recovery file")
    # Include archived sessions and every public reuse. Only touch forms with a video edition pin.
    query = (select(Session).where(Session.light_entry == "video",
                                   type_coerce(Session.light_production, JSON)[("media_template", "id")].as_string().is_not(None))
             .order_by(Session.id))
    if reviewed_only:
        query = query.where(type_coerce(Session.light_production, JSON)[("media_template", "id")].as_string().in_(revisions))
    if apply:
        query = query.with_for_update()
    for row in (await db.scalars(query)).all():
        form = row.light_production
        pinned = form["media_template"]
        spec, family = specs[pinned["id"]]
        if form.get("media_template_trial"):
            trial = await db.get(MediaTemplateTrial, row.id)
            if (not trial or trial.edition_id != pinned["id"]
                    or (row.user_id, row.workspace_id) != (family.owner_id, family.workspace_id)):
                raise ValueError(f"Invalid trial binding for {row.id}")
        counts["sessions_checked"] += 1
        prior = pinned.get("video_spec")
        review = revisions.get(pinned["id"])
        if prior == spec or (prior is not None and not review and not align_sources):
            continue
        if prior is not None and not align_sources and prior != review["before"]:
            raise ValueError(f"Session specification changed for {row.id}")
        restored = {**form, "media_template": {**pinned, "video_spec": spec}}
        if form.get("video_duration") and (form.get("media_template_trial") or spec["mode"] == "replace"):
            restored["video_duration"] = 0
        previous_target = production.forms.target_duration(form)
        next_target = production.forms.target_duration(restored)
        duration_changed = abs((previous_target or 0) - (next_target or 0)) > 0.15
        if production._review_old_script(restored) or (form.get("script") and duration_changed):
            restored["review_legacy_template_script"] = True
            counts["scripts_flagged"] += 1
        if apply:
            row.light_production = restored
        counts["sessions_to_update"] += 1
        users.add(row.user_id)
    counts["users_to_update"] = len(users)
    return dict(sorted(counts.items()))


async def main(args):
    init_engine(get_config().database_url)
    try:
        async with get_db_session() as db:
            reviewed = json.loads(args.reviewed.read_text()) if args.reviewed else []
            counts = await repair(db, apply=args.apply, measure=args.measure_sources, reviewed=reviewed,
                                  align_sources=args.align_sources, reviewed_only=args.reviewed_only)
        print(json.dumps(counts, sort_keys=True))
    finally:
        await close_engine()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--align-sources", action="store_true", help="Align saved editions and pins to their selected finished media.")
    parser.add_argument("--measure-sources", action="store_true", help="Read original video headers with ffprobe.")
    parser.add_argument("--reviewed", type=Path, help="Apply reviewed legacy timing or mode corrections to matching editions and pins.")
    parser.add_argument("--reviewed-only", action="store_true", help="Limit the inspection and changes to the reviewed editions and their pins.")
    asyncio.run(main(parser.parse_args()))
