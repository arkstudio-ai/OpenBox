"""Compose an OpenBox timeline into a finished MP4.

The agent describes the cut in the schema from ``video/timeline.py`` — shots
it owns, captions, banners — and this tool does what only the backend can:
prove every asset belongs to the caller, compile the cut with the renderer's
quirks closed (``video/ims_compiler.py``), reserve a durable job so a retry
can never bill twice, submit, and turn the result into an owned asset the
chat can attach. Nothing here knows how to make a *good* cut; that stays in
the video-production skill.

Shape follows ``video_generate``: idempotency_key on submit, ``status``/``wait``
with bounded in-turn waits and ``polling_paused`` when a job outlives the turn,
``video/job_recovery.py`` re-driving whatever a crashed process left behind.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from secrets import token_hex
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, Field, ValidationError, model_validator

from assets.references import object_key, object_url, owned_assets_by_key

from question.runtime import RunRevoked
from core.log import create_logger
from tool.tool import ToolContext, ToolResult, define_tool
from video import hyperframes, hyperframes_tasks, ims_client
from video.ims_compiler import CompiledJob, TimelineCompileError, compile_ims
from video.music_catalog import MusicSelection
from video.timeline import Overlay, Shot, Timeline
from video import ready as video_ready

log = create_logger("tool.video_compose")

KIND = "compose"
_TERMINAL = {"completed", "failed", "cancelled"}
_VIDEO_MIMES = {"video/mp4", "video/quicktime", "video/webm", "video/x-m4v"}
_MAX_INLINE_WAITS = 13          # same in-turn budget as video_generate
_DEFERRED_RECHECK_SECONDS = 60
_WATERMARK_MAX_ATTEMPTS = 5
_WATERMARK_BACKOFF = (15, 30, 60, 120)
_WATERMARK_MANUAL_RETRIES = 2
_WATERMARK_TRANSIENT_FAILURE = "DELIVERY_WATERMARK_FAILED"


class VideoComposeArgs(BaseModel):
    action: Literal["schema", "validate", "submit", "replace_music", "status", "await_ready", "wait", "retry_delivery", "cancel"]
    #: An OpenBox timeline (action="schema" returns the exact format). Shots
    #: reference ready assets you own by ID, OSS URL or object key.
    timeline: dict[str, Any] | None = None
    music: MusicSelection | None = None
    idempotency_key: str | None = Field(default=None, min_length=3, max_length=180)
    template_stage: Literal["master", "final"] | None = Field(default=None, description=(
        "For a fixed template, selects the master or final export. The server sets the task key, shots and edit cuts."
    ))
    #: Name for the finished file; sanitised, ``.mp4`` enforced.
    filename: str | None = Field(default=None, max_length=200)
    job_id: str | None = Field(default=None, max_length=96)
    wait_seconds: float = Field(default=25.0, ge=0.0, le=25.0)
    after_version: int = Field(default=0, ge=0)
    #: Increment on every wait call. On polling_paused=true end the run and
    #: resume this job_id in a later turn; never resubmit.
    wait_iteration: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _required_by_action(self) -> "VideoComposeArgs":
        if self.action == "schema":
            return self
        if self.action == "replace_music":
            if not self.music or not self.idempotency_key:
                raise ValueError("replace_music requires music and an idempotency_key")
            if self.timeline is not None or self.music.cut_after:
                raise ValueError("replace_music reuses the original cuts; send only the new music")
            return self
        if self.action in ("validate", "submit"):
            if self.timeline is None and not self.template_stage:
                raise ValueError(f"{self.action} requires timeline")
            if self.action == "submit" and not (self.idempotency_key or self.template_stage):
                raise ValueError("submit requires idempotency_key to prevent duplicate billing")
            return self
        if not self.job_id and not (self.action == "await_ready" and self.template_stage):
            raise ValueError(f"{self.action} requires job_id")
        return self


# ── timeline → compiled job ──────────────────────────────────────────────────

class ComposeRefusal(Exception):
    """A reason the caller's own request cannot be composed; safe to show."""

    public_message = True


def _parse_timeline(raw: dict[str, Any]) -> Timeline:
    try:
        return Timeline.model_validate(raw)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or 'timeline'}: {err['msg']}" for err in exc.errors()[:8]
        )
        raise ComposeRefusal(f"timeline is not valid: {problems}") from exc


async def _resolve_shot_assets(timeline: Timeline, ctx: ToolContext, oss) -> Timeline:
    from db.base import get_db_session
    from tool.video_production import _find_owned_asset

    references = {clip.asset for clip in (*timeline.shots, *timeline.overlays, *timeline.audio) if clip.asset}
    raw = {ref: object_key(ref, oss) for ref in references}
    keys = {key for key in raw.values() if key is not None}
    rows = {}
    if keys:
        async with get_db_session() as db:
            rows = await owned_assets_by_key(db, keys, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                                             session_id=ctx.session_id)

    async def resolve(ref, field):
        key = raw[ref]
        if key is None and "://" in ref:
            raise ComposeRefusal("Asset URL is outside the asset bucket.")
        row = rows.get(key) if key is not None else await _find_owned_asset(ref, ctx)
        if not row:
            raise ComposeRefusal(f"{field}.asset is not a ready asset owned by you")
        return row, object_url(row.oss_key, oss)

    async def visual(clip, field):
        row, url = await resolve(clip.asset, field)
        if row.mime not in _VIDEO_MIMES and not row.mime.startswith("image/"):
            raise ComposeRefusal(f"{field}.asset is {row.mime}; visual clips must be video or image")
        fields = {"kind": "image" if row.mime.startswith("image/") else "video"} if isinstance(clip, Overlay) else {}
        return clip.model_copy(update={**fields, "asset": url})

    shots = [await visual(shot, f"shots[{i}]") for i, shot in enumerate(timeline.shots)]
    overlays = [await visual(overlay, f"overlays[{i}]") for i, overlay in enumerate(timeline.overlays)]
    if any(item.voiceover is not None for item in timeline.audio):
        await _refuse_voiceover_over_spoken_shots(shots, timeline.audio, ctx, oss)
    audio = []
    for index, item in enumerate(timeline.audio):
        if item.voiceover is not None:
            audio.append(item)   # synthesized from text, with no input file to resolve here
            continue
        if item.library_id:
            from video.bgm_library import track

            if await hyperframes.enabled_for(ctx.session_id):
                raise ComposeRefusal("Choose a soundtrack from music_search using music.track_id.")
            found = await track(item.library_id)
            if found is None:
                raise ComposeRefusal(f"audio[{index}].library_id {item.library_id!r} is not in the music library")
            audio.append(item.model_copy(update={"source_sec": found.sec}))
            continue
        row, url = await resolve(item.asset, f"audio[{index}]")
        if not row.mime.startswith(("audio/", "video/")):
            raise ComposeRefusal(f"audio[{index}].asset is {row.mime}; audio must be an audio or video file")
        audio.append(item.model_copy(update={"asset": url}))
    return timeline.model_copy(update={"shots": shots, "audio": audio, "overlays": overlays})


async def _render_sources(timeline: Timeline, ctx: ToolContext, oss) -> tuple[Timeline, dict[str, str]]:
    """Use the original bytes only inside the trusted renderer's request."""
    from sqlalchemy import or_, select
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    prefix = f"https://{oss.host}/"
    keys = {clip.asset: unquote(clip.asset[len(prefix):])
            for clip in (*timeline.shots, *timeline.overlays, *timeline.audio)
            if clip.asset and clip.asset.startswith(prefix)}
    if not keys or not ctx.workspace_id:
        return timeline, {}
    public_keys = set(keys.values())
    async with get_db_session() as db:
        assets = (await db.scalars(select(FileAsset).where(
            FileAsset.user_id == ctx.user_id, FileAsset.workspace_id == ctx.workspace_id,
            FileAsset.status == "ready", FileAsset.is_deleted.is_(False), FileAsset.watermark.is_not(None),
            or_(FileAsset.oss_key.in_(public_keys), FileAsset.watermark["preview_key"].as_string().in_(public_keys)),
        ))).all()
    originals = {}
    for asset in assets:
        if asset.watermark:
            original = object_url(asset.watermark["original_key"], oss)
            originals[asset.oss_key] = original
            originals[asset.watermark["preview_key"]] = original
    replacements = {url: originals[key] for url, key in keys.items() if key in originals}
    if not replacements:
        return timeline, {}
    return timeline.model_copy(update={
        track: [clip.model_copy(update={"asset": replacements[clip.asset]}) if clip.asset in replacements else clip
                for clip in getattr(timeline, track)]
        for track in ("shots", "overlays", "audio")
    }), replacements


async def _spoken_lines_by_key(keys: list[str], ctx: ToolContext) -> dict[str, str]:
    """OSS key → the line the presenter was generated saying (``video_generate`` ``spoken_line``)."""
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob

    if not keys:
        return {}
    async with get_db_session() as db:
        rows = (await db.execute(
            select(FileAsset.oss_key, VideoJob.request_data)
            .join(VideoJob, VideoJob.output_asset_id == FileAsset.id)
            .where(FileAsset.user_id == ctx.user_id, FileAsset.oss_key.in_(keys), VideoJob.kind == "segment")
        )).all()
    return {key: str((data or {}).get("spoken_line") or "") for key, data in rows if (data or {}).get("spoken_line")}


async def _refuse_voiceover_over_spoken_shots(shots: list[Shot], audio: list, ctx: ToolContext, oss) -> None:
    """A presenter generated saying a line (2026-11-09 decision: the presenter speaks for themselves)
    is never dubbed over: the mouth follows the generated words and no narration can match it.

    light-test 2026-11-09: three news-anchor shots whose mouths moved to nothing were composed under
    an AI voiceover of a different text. Shot spans are the naive cumulative lengths (transitions
    overlap a little); a shot of unknown length runs to the end of the cut.
    """
    keys = [object_key(shot.asset, oss) for shot in shots]
    spoken = await _spoken_lines_by_key([key for key in keys if key is not None], ctx)
    if not spoken:
        return
    cursor = 0.0
    for index, (shot, key) in enumerate(zip(shots, keys, strict=True)):
        length = shot.timeline_sec
        start, end = cursor, (cursor + length if length is not None else None)
        if key in spoken:
            for j, item in enumerate(audio):
                if item.voiceover is None:
                    continue
                v_end = item.to_sec if item.to_sec is not None else float("inf")
                overlap = min(end if end is not None else float("inf"), v_end) - max(start, item.from_sec)
                if overlap > 0.5:
                    line = spoken[key]
                    raise ComposeRefusal(
                        f"shots[{index}] is a take in which the presenter speaks 「{line[:40]}{'…' if len(line) > 40 else ''}」 "
                        f"(its video_generate spoken_line), and audio[{j}].voiceover ({item.from_sec}s–{item.to_sec}s) "
                        "would be laid over it. A voice dubbed over a talking presenter never matches the mouth. "
                        "Keep the presenter's own words: remove that voiceover span (narrate only over shots where nobody "
                        "talks), or if narration is wanted instead, regenerate the shot with no_speech=true and "
                        "generate_audio=false"
                    )
        if end is None:
            break
        cursor = end


def _compile(timeline: Timeline, *, output_url: str) -> CompiledJob:
    from core.config import get_config

    try:
        return compile_ims(timeline, output_url=output_url, bitrate_kbps=get_config().video_compose.bitrate_kbps)
    except TimelineCompileError as exc:
        raise ComposeRefusal("timeline cannot be compiled: " + "; ".join(exc.problems[:8])) from exc


# ── actions ──────────────────────────────────────────────────────────────────

async def _execute_schema(ctx: ToolContext) -> ToolResult:
    from video import ims_catalog as cat

    schema = Timeline.model_json_schema()
    uses_hyperframes = await hyperframes.enabled_for(ctx.session_id)
    voices = (
        "Use an available production voice ID from the App catalogue, or omit voice to use the configured default."
        if uses_hyperframes else
        f"Verified IMS voices: {sorted(cat.VERIFIED_VOICES)}; documented voices: "
        f"{', '.join(f'{k}={v}' for k, v in cat.KNOWN_VOICES.items())}."
    )
    rules = [
        "units: seconds and canvas fractions (0..1); never pixels",
        "shots[].asset: a ready asset you own by asset_id, OSS URL, or object key",
        "shots[].fit: cover (default, crops to fill) | contain (black bars) | fill (stretch); a landscape clip on a portrait canvas with cover is centre-cropped",
        "shots[].volume: the clip's own recorded sound, 1 as recorded (default), 0 muted",
        "shots[].speed: 0.25–4; in_sec/duration_sec stay source times, the shot plays duration_sec/speed on the timeline (0.5 = slow motion, 2 = twice as fast); caption and text times are on the timeline after speed",
        "shots[].move: a slow camera move — {\"preset\": zoom_in|zoom_out|pan_left|pan_right|pan_up|pan_down} or {\"start\": [x,y,w,h], \"end\": [x,y,w,h]} windows of the source frame; use on static or reveal shots, never on every shot",
        "shots[].filter / filter: a colour preset on one shot or the whole cut; shots[].backdrop=blur with fit=contain puts the same clip, blurred and filling the canvas, behind a landscape clip instead of black bars",
        "overlays[]: picture-in-picture or a logo over the main picture — asset, from_sec, to_sec, in_sec, x, y, width, height (canvas fractions), opacity, volume (muted by default); each on its own track",
        "audio[].voiceover: narration synthesized from text with optional voice, speech_rate and pitch_rate. "
        "Place it with from_sec/to_sec, leave time for the line and set volume 1. A bed with duck_under_voice=true "
        "drops while it speaks. Use shots without a visible speaker. " + voices,
        "submit or validate: optional music={track_id, cut_after?, in_sec?, volume?}; "
        "choose track_id from music_search, and use one-based cut_after for nearby beat alignment of muted hard cuts. "
        "Do not also add a music bed to audio[]. For a music-only change call replace_music with music "
        "(no cut_after), idempotency_key, and optionally the completed same-chat job_id.\n"
        "audio[]: optional sound beds (BGM, voice-over) on their own tracks. "
        + ("Use a ready audio asset or select music with music.track_id. " if uses_hyperframes else
           "Use asset or library_id (an icepublic-… track). ")
        + "Set from_sec, to_sec, in_sec, volume (default 0.3), fade_in_sec, fade_out_sec, "
        "duck_under_captions and duck_volume as needed.",
        "transition_out sits on the shot it leads out of and overlaps the next shot",
        "texts[].align=center ignores x; y is the top edge of the text box",
        "captions render bottom-centred at caption_style.bottom_ratio, one track, non-overlapping",
        "canvas.fps sets the output frame rate from 1 to 60; defaults to 25",
        f"verified transitions: {sorted(cat.VERIFIED_TRANSITIONS)}; motion-in: {sorted(cat.VERIFIED_MOTION_IN)}; "
        f"motion-out: {sorted(cat.VERIFIED_MOTION_OUT)}; fonts: {sorted(cat.VERIFIED_FONTS)}; "
        f"filters: {sorted(cat.VERIFIED_FILTERS)}; moves: {sorted(cat.VERIFIED_MOVES)}; 花字 styles: {sorted(cat.VERIFIED_COLOR_STYLES)}; "
        "other documented values compile with a warning; unknown values are refused before submission",
        "use action=validate before action=submit; review the timeline content and warnings, without a pricing comparison or fee card",
    ]
    return ToolResult(
        title="OpenBox timeline schema",
        output="\n".join(["rules:"] + [f"- {r}" for r in rules] + ["", "json_schema=" + json.dumps(schema, ensure_ascii=False)]),
        metadata={"schema": schema},
    )


def _oss_or_refuse():
    """The asset bucket, or a refusal that names the missing setting."""
    from core.oss import OssNotConfigured, get_oss

    try:
        return get_oss()
    except OssNotConfigured as exc:
        raise ComposeRefusal(
            "video_compose needs the OSS asset bucket and Alibaba Cloud credentials: set OSS_BUCKET and "
            f"OSS_REGION (and ALIBABA_CLOUD_ACCESS_KEY_ID/SECRET or an aliyun CLI profile) — {exc}"
        ) from exc


async def _fixed_template_timeline(raw: dict, ctx: ToolContext) -> Timeline:
    from light.fixed_template import shot_jobs
    from light.media_video_spec import ratio

    template = ctx.fixed_video_template
    jobs = await shot_jobs(ctx, template)
    pending = [f"cut-{n}" for n in template.missing_completed_slots(jobs)]
    if pending:
        raise ComposeRefusal("Wait for the confirmed template slots before assembling: " + ", ".join(pending))
    hints = {shot.get("asset"): shot for shot in raw.get("shots", []) if isinstance(shot, dict)
             and isinstance(shot.get("asset"), str)} if isinstance(raw.get("shots"), list) else {}
    workflow = template.workflow or {}
    cuts = workflow.get("steps", {}).get(workflow.get("root"), {}).get("shots", [])
    shots = []
    for index, (start, end) in enumerate(template.spans):
        following = template.spans[index + 1][0] if index + 1 < len(template.spans) else end
        overlap = round(max(0, end - following), 4)
        end = max(end, following)
        if index + 1 in jobs:
            asset = jobs[index + 1][1].output_asset_id
            allowed = {"in_sec", "speed", "fit", "volume", "move", "filter", "backdrop"}
            hint = {k: v for k, v in hints.get(asset, {}).items() if k in allowed}
            speed = hint.get("speed", 1)
            if not isinstance(speed, (int, float)):
                raise ComposeRefusal(f"The source speed for cut-{index + 1} must be a number.")
        else:
            asset = template.spec.get("original_asset_id")
            if not asset:
                raise ComposeRefusal("The selected template's original video is unavailable.")
            hint, speed = {"in_sec": start}, 1
        shot = {"asset": asset, "duration_sec": round((end - start) * speed, 4), **hint}
        if overlap:
            saved = cuts[index].get("transition_out") if len(cuts) == len(template.spans) else None
            shot["transition_out"] = {"type": (saved or {}).get("type", "fade"), "seconds": overlap}
        shots.append(shot)
    canvas = raw.get("canvas")
    aspect = template.spec.get("aspect_ratio")
    if aspect and (not isinstance(canvas, dict) or ratio(canvas.get("width"), canvas.get("height")) != aspect):
        width, height = map(int, aspect.split(":"))
        scale = max(1, 1280 // max(width, height))
        canvas = {"width": width * scale, "height": height * scale}
    return _parse_timeline({**raw, "shots": shots, **({"canvas": canvas} if canvas is not None else {})})


async def _prepare_timeline(args: VideoComposeArgs, ctx: ToolContext, oss, *, inherited_music=None):
    from video import bgm_library, music_catalog, netease_music

    parent = None
    if args.action == "replace_music":
        parent = await _replacement_source(args.job_id, ctx)
        previous = (parent.request_data or {}).get("soundtrack") or {}
        if previous.get("track_id") == args.music.track_id:
            raise ComposeRefusal("Choose another track with music_search exclude_track_ids")
        timeline = _parse_timeline(parent.request_data.get("edit_timeline") or parent.request_data["timeline"])
        if not previous:
            timeline = timeline.model_copy(update={"audio": [audio for audio in timeline.audio if not audio.library_id]})
    else:
        from light.production_narration import compose_plan

        confirmed = await compose_plan(ctx, args.idempotency_key, oss.host)
        if confirmed:
            timeline = confirmed
        elif getattr(ctx, "fixed_video_template", None):
            timeline = await _fixed_template_timeline(args.timeline or {}, ctx)
        else:
            timeline = _parse_timeline(args.timeline or {})
        if (confirmed or getattr(ctx, "fixed_video_template", None)) and args.music:
            args = args.model_copy(update={"music": args.music.model_copy(update={"cut_after": []})})

    if inherited_music is not None:
        saved_bed, credit = inherited_music
        if not timeline.audio or timeline.audio[-1] != saved_bed:
            raise ComposeRefusal("The approved soundtrack changed. Reload the edit and try again.")
        edit = timeline.model_copy(update={"audio": timeline.audio[:-1]})
        edit = await _resolve_shot_assets(edit, ctx, oss)
        return edit.model_copy(update={"audio": [*edit.audio, saved_bed]}), {
            "edit_timeline": edit.model_dump(mode="json"), "soundtrack": credit,
        }

    if args.action == "submit":
        from light import production_music

        preference = await production_music.for_composition(
            ctx, args.idempotency_key, preserve_mixed_audio=None if args.music else timeline,
        )
        if preference:
            edit = await _resolve_shot_assets(timeline, ctx, oss)
            return await production_music.mix(
                ctx, edit, *preference, oss.host, track_id=args.music.track_id if args.music else None,
            )

    if args.music is None:
        return await _resolve_shot_assets(timeline, ctx, oss), {}

    selection = args.music
    track = netease_music.prepared(selection.track_id, ctx)
    if track is None and netease_music.api_base() and selection.track_id.startswith("netease:"):
        raise ComposeRefusal("Prepare the selected live track with music_search prepare_track_id first")
    if track is None:
        track = next((item for item in music_catalog.catalogue() if item.id == selection.track_id), None)
    fallback = None if track or await hyperframes.enabled_for(ctx.session_id) else await bgm_library.track(selection.track_id)
    if not track and not fallback:
        raise ComposeRefusal("Unknown music track; select a track returned by music_search")
    if len(timeline.audio) >= 6 or any(item.library_id for item in timeline.audio):
        raise ComposeRefusal("Leave one audio track free and pass background music only in music.track_id")
    snapped = []
    if track and selection.cut_after:
        from tool.video_production import _find_owned_asset

        lengths = {}
        requested = sorted(set(selection.cut_after))
        for index in requested:
            if not 1 <= index < len(timeline.shots):
                raise ComposeRefusal("cut_after uses one-based shot numbers before a cut")
            asset = timeline.shots[index - 1].asset
            if asset not in lengths and "://" not in asset:
                row = await _find_owned_asset(asset, ctx)
                lengths[asset] = float((row.meta or {}).get("duration_sec") or 0) if row else 0
        timeline, snapped = music_catalog.snap_cuts(timeline, track, selection, lengths)

    edit = await _resolve_shot_assets(timeline, ctx, oss)
    bed = music_catalog.music_audio(selection, edit, sec=track.sec if track else fallback.sec,
                                    track=track, host=oss.host)
    soundtrack = track.credit() if track else {"track_id": fallback.id, "attribution": fallback.name}
    soundtrack.update({"in_sec": bed.in_sec, "beat_cuts": snapped})
    if parent:
        soundtrack["replaces_job_id"] = parent.id
    final = edit.model_copy(update={"audio": [*edit.audio, bed]})
    return final, {"edit_timeline": edit.model_dump(mode="json"), "soundtrack": soundtrack}


async def _replacement_source(job_id: str | None, ctx: ToolContext):
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.video_job import VideoJob

    query = select(VideoJob).where(
        VideoJob.kind == KIND, VideoJob.user_id == ctx.user_id,
        VideoJob.session_id == ctx.session_id, VideoJob.status == "completed",
    )
    if job_id:
        query = query.where(VideoJob.id == job_id)
    async with get_db_session() as db:
        job = await db.scalar(query.order_by(VideoJob.completed_at.desc(), VideoJob.id.desc()).limit(1))
    if job is None or not (job.request_data or {}).get("timeline"):
        raise ComposeRefusal("No completed editable composition in this conversation")
    return job


async def _resolve_narration(timeline: Timeline, ctx: ToolContext) -> dict[int, tuple[str, str]]:
    from light import production_voice

    return {
        index: await production_voice.resolve_timeline_voice(ctx.user_id, clip.voiceover.voice, ctx.production_output_language)
        for index, clip in enumerate(timeline.audio) if clip.voiceover
    }


async def _submit_hyperframes(job, timeline, plan, originals, narration, ctx, oss) -> str:
    from agent.trajectory import capture_service_dispatch, register_owned_media_inputs, service_scope
    from light import production_voice

    asset_urls = await register_owned_media_inputs(ctx, [shot.asset for shot in timeline.shots])
    asset_urls = {originals.get(url, url): asset_id for url, asset_id in asset_urls.items()}
    async with service_scope(ctx, job=job, asset_urls=asset_urls):
        voice_sources = {
            index: await production_voice.render_clip(
                user=ctx.user_id, workspace=ctx.workspace_id, session=ctx.session_id,
                model=model, voice=voice, text=timeline.audio[index].voiceover.text,
                locale=ctx.production_output_language,
            )
            for index, (model, voice) in narration.items()
        }
        async with capture_service_dispatch(
            purpose="media_composition", provider=hyperframes.ENGINE, model=hyperframes.ENGINE,
            operation="submit", body={"openbox_job": job.id}, profile="media_composition",
            capture_level="adapter_input",
        ) as capture:
            provider_id = await hyperframes.submit(plan, key=job.id, oss=oss, user=ctx.user_id, voice_sources=voice_sources)
            await capture.chunk({"response": {"output": {"job_id": provider_id}}})
    return provider_id


async def _enqueue_hyperframes(args, ctx, timeline, resolved, music_data, narration, request_hash) -> ToolResult:
    from autopilot import ledger
    from billing import credit_cap, media
    from billing.footage import is_footage_session
    from billing.partner import quote_compose_for_session
    from tool import video_production as vp
    from video.compose_recovery import watch

    key = args.idempotency_key or ""
    try:
        existing = await vp._existing_job_for_key(ctx, KIND, key)
        if existing is not None:
            if existing.request_hash and existing.request_hash != request_hash:
                raise vp.idempotency_conflict_error(key, existing)
            return await _status_result(existing, await vp._job_asset(existing), ctx, is_wait=False, args=args,
                                        title="Composition already submitted with this idempotency_key")

        plan = hyperframes.compile_plan(timeline)
        price = await quote_compose_for_session(ctx.session_id, timeline.canvas.width, timeline.canvas.height, plan.duration_sec)
        note = f"{plan.duration_sec}s {price.tier}"
        ledger.guard_paid_step(ctx.session_id, kind="compose", credits=price.credits or 0, note=note)
        async with media.hold_for_submit(ctx.session_id, credits=price.credits, step="视频合成"), \
                credit_cap.reserve(ctx.session_id, step="compose", credits=price.credits, note=note):
            await ctx.assert_dispatch_allowed()
            await ctx.assert_run_current()
            job, asset, created = await vp._create_pending_job(
                ctx=ctx, kind=KIND, idempotency_key=key, model=hyperframes.ENGINE, prompt=None,
                filename=args.filename or None, request_hash=request_hash, queue_hyperframes=True,
                request_data={
                    "timeline": resolved, **music_data,
                    "render_engine": hyperframes.ENGINE, "submit_run_id": ctx.run_id,
                    "compile_warnings": plan.warnings, "duration_sec": plan.duration_sec,
                    "narration_locale": ctx.production_output_language,
                    "narration_voices": {str(index): list(voice) for index, voice in narration.items()},
                    "billing_quote": {
                        "model_id": price.model_id, "tier": price.tier, "quantity": price.minutes_billed,
                        "credits": str(price.credits) if price.credits is not None else None, "snapshot": price.snapshot,
                    },
                },
            )
    except RunRevoked:
        raise
    except Exception as exc:
        return ToolResult.failure("Composition refused", _public(exc), "composition_refused")

    extra = [f"warning={warning}" for warning in plan.warnings]
    if await is_footage_session(job.session_id):
        watch(job.id, immediate=True)
        extra.append("delivery=automatic: the worker renders this cut and delivers it to the chat. End this turn.")
    elif video_ready.managed(job):
        watch(job.id, immediate=True)
        extra.append("background=true; await_ready(job_id) returns the finished cut for playback and review.")
    title = "Composition queued" if created else "Composition already submitted with this idempotency_key"
    return await _status_result(job, asset, ctx, is_wait=False, args=args, title=title, extra=extra)


async def _execute_validate(args: VideoComposeArgs, ctx: ToolContext) -> ToolResult:
    try:
        oss = _oss_or_refuse()
        timeline, _music_data = await _prepare_timeline(args, ctx, oss)
        use_hyperframes = await hyperframes.enabled_for(ctx.session_id)
        if use_hyperframes:
            timeline = await hyperframes.resolve_open_shots(timeline, oss)
        _require_target_duration(timeline, ctx)
        if use_hyperframes:
            await _resolve_narration(timeline, ctx)
            compiled = hyperframes.compile_plan(timeline)
        else:
            compiled = _compile(timeline, output_url=f"https://{oss.host}/assets/{ctx.user_id}/validate/preview.mp4")
    except Exception as exc:
        return ToolResult.failure("Timeline rejected", _public(exc), "composition_validation_failed",
                                  valid=False, validation_failed=True)
    lines = ["valid=true", f"duration_sec={compiled.duration_sec}", f"shots={len(timeline.shots)}",
             f"captions={len(timeline.captions)}", f"texts={len(timeline.texts)}",
             f"output={timeline.canvas.width}x{timeline.canvas.height}"]
    lines += [f"warning={w}" for w in compiled.warnings]
    return ToolResult(title="Timeline valid", output="\n".join(lines),
                      metadata={"valid": True, "duration_sec": compiled.duration_sec, "warnings": compiled.warnings})


def _require_target_duration(timeline: Timeline, ctx: ToolContext) -> None:
    target = getattr(ctx, "production_target_duration", None)
    if target and (timeline.duration_sec is None or abs(timeline.duration_sec - target) > 0.15):
        raise ComposeRefusal(f"The selected finished duration is {target} seconds. Set explicit shot durations so the timeline matches it.")
    spec = getattr(ctx, "production_video_spec", None) or {}
    if aspect := spec.get("aspect_ratio"):
        from light.media_video_spec import ratio

        if ratio(timeline.canvas.width, timeline.canvas.height) != aspect:
            raise ComposeRefusal(f"Use the confirmed template canvas ratio {aspect}.")
    spans = spec.get("shot_spans")
    if spans and target == spec.get("duration_sec"):
        actual = timeline.shot_spans()
        if len(actual) > len(spans) and spec.get("mode") == "remake":
            actual = timeline.picture_spans([start for start, _ in spans])
        if len(actual) != len(spans) or any(
            cut is None or max(abs(cut[0] - start), abs(cut[1] - end)) > 0.05
            for cut, (start, end) in zip(actual, spans)
        ):
            raise ComposeRefusal("Match the confirmed template shot count, order and in/out times (seconds): " + str(spans))
    if spec.get("mode") == "replace":
        original = spec.get("original_key")
        replaced = spec.get("replacement_shots")
        kept = 0
        for index, (shot, span) in enumerate(zip(timeline.shots, timeline.shot_spans()), 1):
            original_trim = bool(original and urlsplit(shot.asset).path.lstrip("/") == original and span
                                 and abs(shot.in_sec - span[0]) <= 0.05 and shot.speed == 1 and shot.volume == 1)
            if original_trim:
                kept += 1
            elif replaced is not None and index not in replaced:
                raise ComposeRefusal(f"Keep shot {index} from the selected original at its original time with its sound.")
        if replaced is None and not kept:
            raise ComposeRefusal("Select original video trims for the unchanged portions of this local replacement.")


async def _execute_submit(args: VideoComposeArgs, ctx: ToolContext, *, inherited_music=None) -> ToolResult:
    from tool import video_production as vp

    try:
        oss = _oss_or_refuse()
        await _check_budget(ctx)
        from billing.media import precheck_compose

        await precheck_compose(ctx.session_id)
        timeline, music_data = await _prepare_timeline(args, ctx, oss, inherited_music=inherited_music)
        use_hyperframes = await hyperframes.enabled_for(ctx.session_id)
        if use_hyperframes:
            timeline = await hyperframes.resolve_open_shots(timeline, oss)
        _require_target_duration(timeline, ctx)
        narration = await _resolve_narration(timeline, ctx) if use_hyperframes else {}
    except Exception as exc:
        return ToolResult.failure("Composition refused", _public(exc), "composition_refused")

    # The output key is only known once the asset row exists, and the compiled
    # request (hence its hash and token) includes that key. So reserve first
    # before compiling against the reserved key. Guided scoring hashes the
    # requested edit and preference so changing live search results on retry
    # cannot replace the recording already submitted.
    resolved = timeline.model_dump(mode="json")
    style = music_data.get("music_style")
    request_hash = vp.content_hash(
        {"timeline": music_data.get("edit_timeline", resolved) if getattr(ctx, "fixed_video_template", None) else args.timeline,
         "music_style": style, "track_id": args.music.track_id if args.music else None}
        if style else resolved
    )
    if use_hyperframes and hyperframes_tasks.enabled():
        return await _enqueue_hyperframes(args, ctx, timeline, resolved, music_data, narration, request_hash)
    try:
        job, asset, created = await vp._create_pending_job(
            ctx=ctx, kind=KIND, idempotency_key=args.idempotency_key or "", model=hyperframes.ENGINE if use_hyperframes else "ims",
            prompt=None, request_data={"timeline": resolved, **music_data}, filename=args.filename or None,
            request_hash=request_hash,
        )
    except RuntimeError as exc:
        return ToolResult.failure("Composition refused", str(exc), "composition_refused")
    if not created:
        return await _status_result(job, asset, ctx, is_wait=False, args=args,
                                    title="Composition already submitted with this idempotency_key")

    try:
        watermark = getattr(asset, "watermark", None)
        output_key = watermark["original_key"] if watermark else asset.oss_key
        render_timeline, originals = await _render_sources(timeline, ctx, oss)
        if use_hyperframes:
            compiled = hyperframes.compile_plan(render_timeline)
            engine_request = {"render_engine": hyperframes.ENGINE}
        else:
            compiled = _compile(render_timeline, output_url=f"https://{oss.host}/{output_key}")
            visible = _compile(timeline, output_url=f"https://{oss.host}/{asset.oss_key}") if watermark or originals else compiled
            engine_request = {"ims_timeline": visible.timeline, "output_media_config": visible.output_media_config,
                              "client_token": compiled.client_token}
    except Exception as exc:
        await vp._update_job(job.id, status="failed", error=_public(exc), completed_at=_now())
        await vp._mark_asset(asset.id, status="failed")
        return ToolResult.failure("Composition refused", _public(exc), "composition_refused")

    try:
        from autopilot import ledger as _autopilot
        from billing.partner import quote_compose_for_session as _quote_compose

        _price = await _quote_compose(ctx.session_id, timeline.canvas.width, timeline.canvas.height, compiled.duration_sec)
        _autopilot.guard_paid_step(ctx.session_id, kind="compose", credits=_price.credits if _price.credits is not None else 0,
                                   note=f"{compiled.duration_sec}s {_price.tier}")
        from billing import credit_cap as _credit_cap

        # The job row already exists (reserved above, before the quote was
        # known), so the cap check leaves it out and, still under the session's
        # cap lock, prices it: the next guard of this session counts it in
        # flight at this quote until settle_compose writes the usage row.
        from billing.media import hold_for_submit as _hold_for_submit

        async with _hold_for_submit(ctx.session_id, credits=_price.credits, step="视频合成",
                                    exclude_job_id=job.id), \
                _credit_cap.reserve(ctx.session_id, step="compose", credits=_price.credits,
                                    note=f"{compiled.duration_sec}s {_price.tier}", exclude_job_id=job.id):
            await vp._update_job(job.id, request_data={
                "timeline": resolved,
                "submit_run_id": getattr(ctx, "run_id", ""),
                **music_data,
                **engine_request,
                "compile_warnings": compiled.warnings,
                "duration_sec": compiled.duration_sec,
                "billing_quote": {
                    "model_id": _price.model_id, "tier": _price.tier, "quantity": _price.minutes_billed,
                    "credits": str(_price.credits) if _price.credits is not None else None,
                    "snapshot": _price.snapshot,
                },
            })
    except Exception as exc:
        await vp._update_job(job.id, status="failed", error=_public(exc), completed_at=_now())
        await vp._mark_asset(asset.id, status="failed")
        return ToolResult.failure("Composition refused", _public(exc), "composition_refused", job_id=job.id, budget_stop=True)
    try:
        if use_hyperframes:
            provider_job_id = await _submit_hyperframes(job, timeline, compiled, originals, narration, ctx, oss)
        else:
            from agent.trajectory import service_scope, register_owned_media_inputs

            asset_urls = await register_owned_media_inputs(ctx, [shot.asset for shot in timeline.shots])
            asset_urls = {originals.get(url, url): asset_id for url, asset_id in asset_urls.items()}
            async with service_scope(ctx, job=job, asset_urls=asset_urls):
                provider_job_id = await ims_client.submit_media_producing_job(
                    timeline=json.dumps(compiled.timeline, ensure_ascii=False, separators=(",", ":")),
                    output_media_config=json.dumps(compiled.output_media_config, separators=(",", ":")),
                    client_token=compiled.client_token,
                    user_data=json.dumps({"openbox_job": job.id})[:512],
                )
    except RunRevoked as exc:
        # Close a job refused by the dispatch fence.
        await vp._close_refused_submit(job.id, exc)
        raise
    except Exception as exc:
        await vp._update_job(job.id, status="failed", error=_public(exc), completed_at=_now())
        await vp._mark_asset(asset.id, status="failed")
        return ToolResult.failure("Composition submit failed", _public(exc), "composition_submit_failed", job_id=job.id)
    await vp._update_job(job.id, status="in_progress", provider_task_id=provider_job_id, started_at=_now(), attempt=1)
    job = await vp._owned_job(job.id, ctx, KIND)
    extra = [f"warning={w}" for w in compiled.warnings]
    from billing.footage import is_footage_session
    if await is_footage_session(job.session_id):
        # 你拍我剪: the cut is watched from here and lands in the chat by itself.
        from video.compose_recovery import watch
        watch(job.id)
        extra.append("delivery=automatic: this cut is watched and attaches itself to the chat when it is done; "
                     "end the turn now with one short line, do not call wait")
    elif video_ready.managed(job):
        video_ready.watch(job)
        extra.append("background=true; await_ready(job_id) returns the finished cut for playback and review.")
    return await _status_result(job, asset, ctx, is_wait=False, args=args, title="Composition submitted",
                                extra=extra)


async def _execute_job_action(args: VideoComposeArgs, ctx: ToolContext) -> ToolResult:
    from tool import video_production as vp

    job = await vp._owned_job(args.job_id or "", ctx, KIND)
    if not job:
        return ToolResult.failure("Composition job not found", "No owned composition job has that job_id.", "composition_job_not_found")
    asset = await vp._job_asset(job)

    if args.action == "retry_delivery":
        job = await retry_watermark_delivery(job.id, user_id=ctx.user_id, workspace_id=ctx.workspace_id)
        if job is None:
            return ToolResult(title="Delivery retry unavailable",
                              output="This delivery cannot be retried. Contact support or retrieve the original after payment.")
        return ToolResult(title="Delivery retry queued",
                          output="Delivery has started in the background. The conversation will be notified when it finishes.",
                          metadata={"job_id": job.id, "status": job.status})

    if args.action == "cancel":
        if job.status in _TERMINAL:
            return ToolResult(title="Composition already finished", output="\n".join(await vp._tool_job_lines(job, ctx, asset)),
                              metadata={"job_id": job.id, "status": job.status})
        if hyperframes_tasks.owns(job) and await hyperframes_tasks.cancel_waiting(job.id, ctx.user_id, ctx.workspace_id):
            job = await vp._owned_job(job.id, ctx, KIND)
            return ToolResult(title="Composition cancelled", output="\n".join(await vp._tool_job_lines(job, ctx)),
                              metadata={"job_id": job.id, "status": job.status})
        # Closing delivery is shared by the renderers even when a submitted
        # process cannot be interrupted.
        renderer = "HyperFrames queue" if job.model == hyperframes.ENGINE else "IMS"
        await vp._update_job(job.id, status="cancelled", completed_at=_now(),
                             error=f"cancelled locally; {renderer} cannot cancel a running composition")
        await vp._mark_asset(job.output_asset_id, status="failed")
        job = await vp._owned_job(job.id, ctx, KIND)
        return ToolResult(title="Composition cancelled", output="\n".join(await vp._tool_job_lines(job, ctx)))

    is_wait = args.action == "wait"
    from core.config import get_config

    interval = float(get_config().video_compose.poll_interval_seconds)
    deadline = asyncio.get_running_loop().time() + (args.wait_seconds if is_wait else 0)
    version = vp._job_snapshot_version(job)
    while job.status not in _TERMINAL:
        if is_wait and args.after_version and version > args.after_version:
            break
        try:
            job = await poll_compose_job(job)
        except Exception as exc:
            return ToolResult(title="Composition status unavailable", output=_public(exc),
                              metadata={"job_id": job.id, "status": job.status})
        version = vp._job_snapshot_version(job)
        if job.status in _TERMINAL or not is_wait:
            break
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await ctx.update_output(f"Composition is {job.status}; waiting for the renderer…")
        await asyncio.sleep(min(interval, remaining))
    asset = await vp._job_asset(job)
    return await _status_result(job, asset, ctx, is_wait=is_wait, args=args)


def watermark_delay(data: dict, at: datetime) -> float:
    due = max((datetime.fromisoformat(data[key]) for key in ("watermark_lease_until", "watermark_retry_at")
               if data.get(key)), default=at)
    return max(0, (due - at).total_seconds())


def _clear_watermark_claim(data: dict) -> None:
    data.pop("watermark_attempt", None)
    data.pop("watermark_lease_until", None)


def _can_retry_watermark(data: dict) -> bool:
    return (data.get("failure_code") == _WATERMARK_TRANSIENT_FAILURE
            and data.get("watermark_manual_retries", 0) < _WATERMARK_MANUAL_RETRIES)


async def _record_watermark_failure(db, job, data: dict, at: datetime, *,
                                    failure: tuple[str, str] | None = None) -> None:
    from db.models.file_asset import FileAsset
    from trajectory.jobs import record_job_in_tx

    attempt = data["watermark_attempts"]
    _clear_watermark_claim(data)
    data.pop("watermark_retry_at", None)
    if failure is None and attempt < _WATERMARK_MAX_ATTEMPTS:
        data["watermark_retry_at"] = (at + timedelta(seconds=_WATERMARK_BACKOFF[attempt - 1])).isoformat()
    else:
        code, message = failure or (_WATERMARK_TRANSIENT_FAILURE,
                                    f"Delivery watermark failed after {_WATERMARK_MAX_ATTEMPTS} attempts")
        job.status, job.completed_at, job.error = "failed", at, message
        data.update(failure_code=code, completion_delivery_pending=video_ready.managed(job))
        asset = await db.get(FileAsset, job.output_asset_id, with_for_update=True)
        if asset is not None and asset.status != "ready" and asset.watermark:
            asset.status = "failed"
            asset.watermark = {**asset.watermark, "delivery_failed": True}
    job.result_data, job.updated_at = data, at
    if job.status == "failed":
        await record_job_in_tx(db, job)


async def _claim_watermark(job_id: str, state, processing_seconds: float, claim: str):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id, with_for_update=True)
        if job is None or job.status != "in_progress":
            return job, False
        data = dict(job.result_data or {})
        at = _now()
        if watermark_delay(data, at) or data.get("watermark_ready"):
            return job, False
        attempt = data.get("watermark_attempts", 0)
        if data.get("watermark_lease_until") or attempt >= _WATERMARK_MAX_ATTEMPTS:
            await _record_watermark_failure(db, job, data, at)
            return job, False
        data.pop("watermark_retry_at", None)
        data.update(watermark_attempts=attempt + 1, watermark_attempt=claim, watermark_rendered=True,
                    watermark_lease_until=(at + timedelta(seconds=processing_seconds + 30)).isoformat(),
                    duration_sec=state.duration_sec)
        data["render_status" if job.model == hyperframes.ENGINE else "ims_status"] = state.raw_status
        job.result_data, job.updated_at = data, at
        return job, True


async def _release_cancelled_watermark(job_id: str, claim: str) -> None:
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id, with_for_update=True)
        data = dict(job.result_data or {}) if job else {}
        if job is None or data.get("watermark_attempt") != claim:
            return
        at = _now()
        _clear_watermark_claim(data)
        data.update(watermark_attempts=data["watermark_attempts"] - 1, watermark_retry_at=at.isoformat())
        job.result_data, job.updated_at = data, at


async def _finish_watermark(job_id: str, claim: str, *, size: int | None = None, clear: bool = False,
                            failure: tuple[str, str] | None = None):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from trajectory.artifacts import capture_asset_in_tx
    from trajectory.jobs import record_job_in_tx

    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id, with_for_update=True)
        data = dict(job.result_data or {}) if job else {}
        if not job or job.status != "in_progress" or data.get("watermark_attempt") != claim:
            return job, None
        at = _now()
        if size is None:
            await _record_watermark_failure(db, job, data, at, failure=failure)
            return job, None
        asset = await db.get(FileAsset, job.output_asset_id, with_for_update=True)
        if not asset or asset.is_deleted or not asset.watermark or asset.watermark["preview_key"] != asset.oss_key:
            return job, None
        asset.status, asset.size = "ready", size
        asset.watermark = None if clear else {key: value for key, value in asset.watermark.items() if key != "delivery_failed"}
        _clear_watermark_claim(data)
        data["watermark_ready"] = True
        job.result_data, job.updated_at = data, at
        trace = await record_job_in_tx(db, job)
        await capture_asset_in_tx(db, trace, asset)
        return job, asset


async def retry_watermark_delivery(job_id: str, *, user_id: str, workspace_id: str):
    """Queue another watermark batch for the existing render, without waiting."""
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from trajectory.jobs import record_job_in_tx
    from video.compose_recovery import watch

    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id, with_for_update=True)
        if not job or job.kind != KIND or job.user_id != user_id or job.status != "failed":
            return None
        data = dict(job.result_data or {})
        if not _can_retry_watermark(data):
            return None
        asset = await db.get(FileAsset, job.output_asset_id, with_for_update=True)
        if not asset or asset.is_deleted or not asset.watermark or asset.workspace_id != workspace_id:
            return None
        at = _now()
        _clear_watermark_claim(data)
        for key in ("failure_code", "completion_delivery_pending", "watermark_ready"):
            data.pop(key, None)
        retries = data.get("watermark_manual_retries", 0) + 1
        data.update(watermark_attempts=0, watermark_rendered=True, watermark_manual_retries=retries,
                    watermark_retry_at=at.isoformat(), delivery_wake_key=f"vjob:{job.id}:watermark:{retries}")
        job.status, job.error, job.completed_at = "in_progress", None, None
        job.result_data, job.updated_at = data, at
        await record_job_in_tx(db, job)
    watch(job.id, immediate=True)
    return job


async def _delete_original(oss, job_id: str, original: str) -> None:
    try:
        if not await oss.delete(original):
            log.warning("compose %s: original cleanup was declined", job_id)
    except Exception as exc:
        log.warning("compose %s: original cleanup failed (%s)", job_id, type(exc).__name__)


async def recover_paid_delivery(job_id: str, *, user_id: str, workspace_id: str, oss):
    """Publish a failed delivery's private original to the paid user's asset."""
    from assets.watermark import copy_original_for_removal, has_paid, is_watermarked
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from trajectory.artifacts import capture_asset_in_tx
    from trajectory.jobs import record_job_in_tx

    async with get_db_session() as db:
        job = await db.get(VideoJob, job_id, with_for_update=True)
        if not job or job.kind != KIND or job.user_id != user_id:
            return None
        asset = await db.get(FileAsset, job.output_asset_id, with_for_update=True)
        if (not asset or asset.is_deleted or asset.user_id != user_id or asset.workspace_id != workspace_id
                or not await has_paid(db, workspace_id)):
            return None
        if asset.status == "ready":
            if is_watermarked(asset):
                asset.oss_key, asset.size = await copy_original_for_removal(oss, asset)
            return job
        if (job.status not in {"failed", "in_progress"} or asset.status != "failed"
                or not (asset.watermark or {}).get("delivery_failed")):
            return None
        original = asset.watermark["original_key"]
        asset.oss_key, asset.size = await copy_original_for_removal(oss, asset)
        asset.status, asset.watermark = "ready", None
        data = dict(job.result_data or {})
        _clear_watermark_claim(data)
        for field in ("failure_code", "watermark_retry_at"):
            data.pop(field, None)
        data.update(watermark_rendered=True, watermark_ready=True, delivery_wake_key=f"vjob:{job.id}:paid-watermark")
        job.status, job.error, job.completed_at = "in_progress", None, None
        job.result_data, job.updated_at = data, _now()
        trace = await record_job_in_tx(db, job)
        await capture_asset_in_tx(db, trace, asset)
    await _delete_original(oss, job.id, original)
    return await poll_compose_job(job)


async def _publish_rendered_watermark(job, asset, state):
    from assets.watermark import InvalidWatermarkMedia, publish_video, requires_delivery_watermark
    from core.config import get_config
    from core.oss import get_oss
    from db.base import get_db_session

    if watermark_delay(job.result_data or {}, _now()):
        return job, None
    duration = state.duration_sec or (job.request_data or {}).get("duration_sec") or 0
    processing_seconds = min(1800, max(360, 180 + 2 * duration))
    current, claimed = job, False
    claim = token_hex(12)

    async def begin():
        nonlocal current, claimed
        current, claimed = await _claim_watermark(job.id, state, processing_seconds, claim)
        return claimed

    watermark = asset.watermark
    async with get_db_session() as db:
        needs_mark = await requires_delivery_watermark(db, asset.workspace_id, job.session_id)
    try:
        try:
            oss = get_oss()
            if needs_mark:
                size = await publish_video(oss, watermark, get_config().video_generation.max_provider_output_bytes,
                                           processing_seconds=processing_seconds, begin=begin)
            elif await begin():
                async with asyncio.timeout(processing_seconds):
                    copied = await oss.copy(watermark["original_key"], asset.oss_key)
                if not copied or not copied.get("size"):
                    raise RuntimeError("Composition output was not copied")
                size = copied["size"]
            else:
                return current, None
        except Exception as exc:
            log.warning("compose %s: delivery watermark failed (%s)", job.id, type(exc).__name__)
            failure = None
            # A missing font is a fault of the deployment, repaired by the
            # next image: it stays retryable. Only the media itself is final.
            if isinstance(exc, InvalidWatermarkMedia):
                failure = ("DELIVERY_WATERMARK_INVALID_MEDIA", str(exc))
            return await _finish_watermark(job.id, claim, failure=failure) if claimed else (current, None)
        if not claimed or size is None:
            return current, None
        current, delivered = await _finish_watermark(job.id, claim, size=size, clear=not needs_mark)
        if delivered is not None and not needs_mark:
            await _delete_original(oss, job.id, watermark["original_key"])
        return current, delivered
    except asyncio.CancelledError:
        await asyncio.shield(_release_cancelled_watermark(job.id, claim))
        raise


async def _update_compose_provider_state(job_id: str, state):
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.video_job import VideoJob
    from trajectory.jobs import record_job_in_tx

    async with get_db_session() as db:
        current = await db.get(VideoJob, job_id, with_for_update=True)
        if current is None or current.status != "in_progress":
            return current, False
        data = dict(current.result_data or {})
        if data.get("watermark_rendered"):
            # This status request began before a concurrent delivery worker
            # recorded the rendered result. Keep the newer claim and attempts.
            return current, False
        at = _now()
        uses_hyperframes = current.model == hyperframes.ENGINE
        data["render_status" if uses_hyperframes else "ims_status"] = state.raw_status
        failed = state.status == "failed"
        if failed:
            current.status, current.completed_at = "failed", at
            provider = "HyperFrames" if uses_hyperframes else "IMS"
            current.error = f"{provider} {state.code or 'Failed'}: {(state.message or '')[:300]}"
            data["completion_delivery_pending"] = video_ready.managed(current)
            asset = await db.get(FileAsset, current.output_asset_id, with_for_update=True)
            if asset is not None:
                asset.status = "failed"
        current.result_data, current.updated_at = data, at
        await record_job_in_tx(db, current)
        return current, failed


async def poll_compose_job(job, *, from_task_worker: bool = False):
    """Advance the renderer or delivery state. Shared with job recovery."""
    from core.oss import get_oss
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from tool import video_production as vp

    rendered = job.result_data or {}
    if hyperframes_tasks.owns(job) and not from_task_worker and not rendered.get("watermark_rendered"):
        async with get_db_session() as db:
            return await db.get(VideoJob, job.id)
    if not job.provider_task_id or job.status in _TERMINAL:
        return job
    uses_hyperframes = getattr(job, "model", None) == hyperframes.ENGINE
    state_key = "render_status" if uses_hyperframes else "ims_status"
    asset = None
    if rendered.get("watermark_rendered"):
        state = hyperframes.RenderState(job.provider_task_id, "completed",
                                        rendered.get(state_key, "Success"),
                                        duration_sec=rendered.get("duration_sec"))
    else:
        from agent.trajectory import service_scope
        from video.job_recovery import _recovery_context
        async with service_scope(_recovery_context(job), job=job):
            if uses_hyperframes:
                from video.timeline import Canvas

                asset = await vp._job_asset(job)
                if asset is None or asset.is_deleted:
                    return job
                request = job.request_data or {}
                output_key = asset.watermark["original_key"] if asset.watermark else asset.oss_key
                canvas = Canvas.model_validate(request["timeline"]["canvas"])
                state = await hyperframes.status(
                    job.provider_task_id, oss=get_oss(), output_key=output_key, canvas=canvas,
                    duration_sec=request["duration_sec"],
                )
            else:
                state = await ims_client.get_media_producing_job(job.provider_task_id)
    if state.status == "completed":
        asset = asset or await vp._job_asset(job)
        watermark = getattr(asset, "watermark", None)
        if watermark and asset.status != "ready":
            job, asset = await _publish_rendered_watermark(job, asset, state)
            if asset is None:
                if job is not None and job.status == "failed":
                    await _notify_footage(job, "failed")
                return job
        elif asset and not watermark and asset.status != "ready":
            size = None
            try:
                head = await get_oss().head(asset.oss_key)
                size = int(head.get("size") or head.get("content_length") or 0) if head else None
            except Exception as exc:
                log.info("compose %s: output metadata unavailable (%s)", job.id, type(exc).__name__)
            await vp._mark_asset(asset.id, status="ready", size=size)
        duration = state.duration_sec if state.duration_sec is not None else (job.request_data or {}).get("duration_sec")
        credits = None
        try:
            from billing.media import settle_compose
            canvas = ((job.request_data or {}).get("timeline") or {}).get("canvas") or {}
            credits = await settle_compose(job, asset, width=int(canvas.get("width") or 720),
                                           height=int(canvas.get("height") or 1280), duration_sec=duration)
        except Exception as exc:  # billing must never strand a finished video
            log.warning("compose %s: settlement failed (%s)", job.id, type(exc).__name__)
        await vp._update_job(job.id, expected_statuses={"in_progress"}, status="completed", completed_at=_now(),
                             result_data={"media_url": None if watermark or rendered.get("watermark_rendered") else state.media_url,
                                          "duration_sec": duration, state_key: state.raw_status,
                                          "completion_delivery_pending": video_ready.managed(job),
                                          "credits": _credits(credits) if credits is not None else None,
                                          **{key: val for key, val in (job.result_data or {}).items()
                                             if key in ("watermark_manual_retries", "delivery_wake_key")}})
        await _notify_footage(job, "completed")
    else:
        current, failed = await _update_compose_provider_state(job.id, state)
        if failed:
            await _notify_footage(current, "failed")
        return current
    async with get_db_session() as db:
        return await db.get(VideoJob, job.id)


async def _notify_footage(job, status: str) -> None:
    """你拍我剪 (F9): the owner hears about the cut whether or not the chat is open."""
    try:
        from billing.footage import is_footage_session
        if not await is_footage_session(job.session_id):
            return
        from db.base import get_db_session
        from db.models.session import Session
        from notifications.events import emit
        async with get_db_session() as db:
            session = await db.get(Session, job.session_id)
            if session is None:
                return
            kind = "footage_edit_ready" if status == "completed" else "footage_edit_failed"
            await emit(db, user_id=job.user_id, workspace_id=session.workspace_id, kind=kind,
                       event_key=f"{kind}:{job.id}", name=session.title or "你拍我剪",
                       session_id=job.session_id, ttl_seconds=3600)
    except Exception as exc:  # the cut is in the chat either way
        log.warning(f"compose {job.id}: footage notification not sent: {type(exc).__name__}")


async def _status_result(job, asset, ctx: ToolContext, *, is_wait: bool, args: VideoComposeArgs,
                         title: str | None = None, extra: list[str] | None = None) -> ToolResult:
    from tool import video_production as vp

    workspace_path = None
    attached = False
    if job.status == "failed":
        await video_ready.acknowledge_failure(job)
        data = job.result_data or {}
        if _can_retry_watermark(data):
            extra = [*(extra or []), 'Use action="retry_delivery" to retry watermark delivery for this job.']
        elif str(data.get("failure_code", "")).startswith("DELIVERY_WATERMARK_"):
            extra = [*(extra or []), "Contact support or retrieve the rendered original from resources after payment."]
    if job.status == "completed":
        attached = await vp._attach_completed(job, ctx)
        job = await vp._owned_job(job.id, ctx, KIND) or job
        workspace_path = await vp._try_materialize(job, ctx)
        title = title or "Composition ready"
    else:
        title = title or "Composition status"
    from core.config import get_config

    interval = round(float(get_config().video_compose.poll_interval_seconds))
    lines = await vp._tool_job_lines(job, ctx, asset, retry_after=interval)
    duration = (job.request_data or {}).get("duration_sec")
    if duration is not None:
        lines.append(f"duration_sec={duration}")
    soundtrack = (job.request_data or {}).get("soundtrack") or {}
    if soundtrack:
        lines.append(f"soundtrack={json.dumps(soundtrack, ensure_ascii=False)}")
    if workspace_path:
        lines.append(f"workspace_path={workspace_path}")
    if job.status == "completed":
        lines.append("handoff_instruction=deliver with the attached final-video card; to show it again later call video_generate action=attach with asset_id; never write a link")
    lines.extend(extra or [])
    version = vp._job_snapshot_version(job)
    still_running = job.status not in _TERMINAL
    lines.append(f"version={version}")
    polling_paused = bool(is_wait and still_running and args.wait_iteration >= _MAX_INLINE_WAITS)
    if polling_paused:
        title = "Composition still processing"
        lines.extend([
            "still_running=true", "polling_paused=true",
            f"next_check_after_seconds={_DEFERRED_RECHECK_SECONDS}",
            "instruction=stop this assistant run now and report that the composition is still processing; "
            "do not call video_compose again in this run, do not cancel, do not resubmit; resume this job_id later",
        ])
    elif still_running and video_ready.managed(job):
        lines.append("still_running=true; use await_ready once when ready for the finished cut")
    elif still_running:
        lines.extend(["still_running=true", f"next_wait_after_version={version} next_wait_iteration={args.wait_iteration + 1}"])
    metadata: dict[str, Any] = {
        "job_id": job.id, "status": job.status,
        "asset_id": asset.id if asset and asset.status == "ready" else None,
        "attached": attached, "still_running": still_running, "version": version,
        "retry_after_seconds": interval,
    }
    if polling_paused:
        metadata.update({"polling_paused": True, "next_check_after_seconds": _DEFERRED_RECHECK_SECONDS, "do_not_resubmit": True})
    if job.status in {"failed", "cancelled"}:
        code = (job.result_data or {}).get("failure_code") or "composition_failed"
        return ToolResult.failure(title, "\n".join(lines), code, **metadata)
    return ToolResult(title=title, output="\n".join(lines), metadata=metadata)


# ── helpers ──────────────────────────────────────────────────────────────────

async def _check_budget(ctx: ToolContext) -> None:
    from sqlalchemy import func, select

    from core.config import get_config
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    limit = int(get_config().video_compose.daily_job_limit or 0)
    if limit <= 0:
        return
    from datetime import timedelta

    since = _now() - timedelta(days=1)
    async with get_db_session() as db:
        used = int((await db.execute(
            select(func.count()).select_from(VideoJob).where(
                VideoJob.user_id == ctx.user_id, VideoJob.kind == KIND, VideoJob.created_at >= since)
        )).scalar_one() or 0)
    if used >= limit:
        raise ComposeRefusal(f"daily composition limit reached ({used}/{limit} in the last 24h); tell the user rather than retrying")


def _credits(value) -> str:
    """Credits for humans: 0.03, not 0.030000000000."""
    from decimal import Decimal

    return format(Decimal(value).normalize(), "f")


def _public(exc: Exception) -> str:
    from billing.service import BillingError
    from tool.video_production import _public_error

    if isinstance(exc, BillingError):
        return f"{exc.code}: {exc}"
    return _public_error(exc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def execute_compose(args: VideoComposeArgs, ctx: ToolContext, *, inherited_music=None) -> ToolResult:
    template = getattr(ctx, "fixed_video_template", None)
    stage_actions = {"validate", "submit", "await_ready"}
    if args.template_stage and (not template or args.action not in stage_actions):
        return ToolResult.failure("Template edit unavailable", "Open the current fixed-template render.", "invalid_template_stage")
    if template and args.action in stage_actions:
        from tool import video_production as vp

        await ctx.assert_run_current()
        stage = args.template_stage or ("master" if args.idempotency_key == template.compose_key("master") else "final")
        key = template.compose_key(stage)
        args = args.model_copy(update={"idempotency_key": key})
        if args.action in {"submit", "await_ready"}:
            existing = await vp._existing_job_for_key(ctx, KIND, key)
            if existing and existing.session_id != ctx.session_id:
                return ToolResult.failure("Composition key unavailable", "Resume this export in its original conversation.",
                                          "composition_key_conflict")
            if args.action == "await_ready":
                if existing is None:
                    return ToolResult.failure("Template composition not submitted", "Submit this export before waiting.",
                                              "missing_template_composition")
                args = args.model_copy(update={"job_id": existing.id})
            elif existing:
                return await _status_result(existing, await vp._job_asset(existing), ctx, is_wait=False, args=args)
    if args.action == "schema":
        return await _execute_schema(ctx)
    if args.action == "validate":
        return await _execute_validate(args, ctx)
    if args.action in {"submit", "replace_music"}:
        return await _execute_submit(args, ctx, inherited_music=inherited_music)
    if args.action == "await_ready":
        jobs = await video_ready.wait_for_ready(KIND, [args.job_id], ctx)
        if isinstance(jobs, ToolResult):
            return jobs
        job = jobs[0]
        from tool import video_production as vp
        return await _status_result(job, await vp._job_asset(job), ctx, is_wait=False, args=args)
    return await _execute_job_action(args, ctx)


VIDEO_COMPOSE_DESCRIPTION = """\
Compose a finished MP4 from shots you already own — transitions, styled \
captions, animated banners — rendered on Aliyun IMS. Pass an OpenBox timeline (action="schema" gives the \
exact format and the verified effect names) plus an idempotency_key. Set \
music={track_id, cut_after, in_sec, volume} with the ID from music_search; \
only track_id is required. Use action="replace_music" with music and an \
idempotency_key to preserve all cuts of a completed composition in this chat. \
job_id may be omitted to use the latest completed cut. Shots \
reference asset_ids from video_generate or share_file; assets never leave the \
account. Use action="validate" first: it is free and reports duration and \
warnings. Then submit and use await_ready(job_id) for the finished cut. For fixed templates use template_stage. \
Use retry_delivery(job_id) after a watermark failure to reuse the render."""

video_compose_tool = define_tool(
    "video_compose",
    description=VIDEO_COMPOSE_DESCRIPTION,
    parameters=VideoComposeArgs,
    execute=execute_compose,
    sandbox_required=False,
    parallel_safe=True,
    body_timeout=video_ready.body_timeout,
)
