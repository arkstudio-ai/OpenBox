"""Compose an OpenBox timeline into a finished MP4 on Aliyun IMS.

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

from video import jobs as video_jobs
from video.tools.receipts import job_lines

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, Field, ValidationError, model_validator

from question.runtime import RunRevoked
from core.log import create_logger
from tool.framework.tool import ToolContext, ToolResult, define_tool
from video import compose_receipts, ims_client, transfer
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


class VideoComposeArgs(BaseModel):
    action: Literal["schema", "validate", "submit", "replace_music", "status", "await_ready", "wait", "cancel"]
    #: An OpenBox timeline (action="schema" returns the exact format). Shots
    #: reference assets you own by asset_id; oss:// and OSS https URLs are
    #: accepted only when they point at your own objects.
    timeline: dict[str, Any] | None = None
    music: MusicSelection | None = None
    idempotency_key: str | None = Field(default=None, min_length=3, max_length=180)
    #: Name for the finished file; sanitised, ``.mp4`` enforced.
    filename: str | None = Field(default=None, max_length=200)
    job_id: str | None = Field(default=None, max_length=96)
    wait_seconds: video_ready.WaitLimit = None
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
            if self.timeline is None:
                raise ValueError(f"{self.action} requires timeline")
            if self.action == "submit" and not self.idempotency_key:
                raise ValueError("submit requires idempotency_key to prevent duplicate billing")
            return self
        if not self.job_id and self.action != "await_ready":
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


def _owned_oss_url(ref: str, ctx: ToolContext, oss) -> str | None:
    """Return the https form of an oss:// or https OSS reference if it is the
    caller's own object in the asset bucket; None if the reference is not an
    OSS URL at all (so the caller may be naming an asset id instead)."""
    if ref.startswith("oss://"):
        bucket, _, key = ref[6:].partition("/")
    else:
        parts = urlsplit(ref)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            return None
        bucket = parts.netloc.split(".", 1)[0]
        key = parts.path.lstrip("/")
    if bucket != oss.bucket:
        raise ComposeRefusal(f"asset {ref!r} is outside the asset bucket; only your own uploaded or generated assets can be composed")
    if not key.startswith(f"assets/{ctx.user_id}/"):
        raise ComposeRefusal(f"asset {ref!r} is not owned by you")
    return f"https://{oss.host}/{key}"


async def _resolve_shot_assets(timeline: Timeline, ctx: ToolContext, oss) -> Timeline:

    async def visual(clip, field):
        fields = {}
        url = _owned_oss_url(clip.asset, ctx, oss)
        if url is None:
            row = await video_jobs.find_owned_asset(clip.asset, ctx)
            if not row:
                raise ComposeRefusal(f"{field}.asset {clip.asset!r} is not a ready asset owned by you")
            if row.mime not in _VIDEO_MIMES and not row.mime.startswith("image/"):
                raise ComposeRefusal(f"{field}.asset is {row.mime}; visual clips must be video or image")
            url = f"https://{oss.host}/{row.oss_key}"
            if isinstance(clip, Overlay):
                fields["kind"] = "image" if row.mime.startswith("image/") else "video"
        return clip.model_copy(update={**fields, "asset": url})

    shots = [await visual(shot, f"shots[{i}]") for i, shot in enumerate(timeline.shots)]
    overlays = [await visual(overlay, f"overlays[{i}]") for i, overlay in enumerate(timeline.overlays)]
    if any(item.voiceover is not None for item in timeline.audio):
        await _refuse_voiceover_over_spoken_shots(shots, timeline.audio, ctx, oss)
    audio = []
    for index, item in enumerate(timeline.audio):
        if item.voiceover is not None:
            audio.append(item)   # spoken by the renderer from text: nothing to own or resolve
            continue
        if item.library_id:
            from video.bgm_library import track

            found = await track(item.library_id)
            if found is None:
                raise ComposeRefusal(f"audio[{index}].library_id {item.library_id!r} is not in the music library")
            if item.in_sec >= found.sec:
                raise ComposeRefusal(f"audio[{index}]: the in point must be inside the library recording")
            audio.append(item.model_copy(update={"source_sec": found.sec}))
            continue
        url = _owned_oss_url(item.asset, ctx, oss)
        if url is None:
            row = await video_jobs.find_owned_asset(item.asset, ctx)
            if not row:
                raise ComposeRefusal(f"audio[{index}].asset {item.asset!r} is not a ready asset owned by you")
            if not row.mime.startswith(("audio/", "video/")):
                raise ComposeRefusal(f"audio[{index}].asset is {row.mime}; audio must be an audio or video file")
            url = f"https://{oss.host}/{row.oss_key}"
        audio.append(item.model_copy(update={"asset": url}))
    return timeline.model_copy(update={"shots": shots, "audio": audio, "overlays": overlays})


async def _spoken_lines_by_key(keys: list[str], ctx: ToolContext) -> dict[str, str]:
    """OSS key → the line the presenter was generated saying (``video_generate`` ``spoken_line``)."""
    from agent.extensions import plugin_state
    if plugin_state(ctx, "video.protect_template_dialogue"):
        from video.dialogue_cuts import template_spoken_lines
        return await template_spoken_lines(keys, ctx)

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
            .where(FileAsset.user_id == ctx.user_id, FileAsset.oss_key.in_(keys),
                   VideoJob.user_id == ctx.user_id, VideoJob.kind == "segment")
        )).all()
    return {key: str((data or {}).get("spoken_line") or "") for key, data in rows if (data or {}).get("spoken_line")}


async def _refuse_voiceover_over_spoken_shots(shots: list[Shot], audio: list, ctx: ToolContext, oss) -> None:
    """A presenter generated saying a line (2026-11-09 decision: the presenter speaks for themselves)
    is never dubbed over: the mouth follows the generated words and no narration can match it.

    light-test 2026-11-09: three news-anchor shots whose mouths moved to nothing were composed under
    an AI voiceover of a different text. Shot spans are the naive cumulative lengths (transitions
    overlap a little); a shot of unknown length runs to the end of the cut.
    """
    keys = [shot.asset.split(f"https://{oss.host}/", 1)[1] for shot in shots if shot.asset.startswith(f"https://{oss.host}/")]
    spoken = await _spoken_lines_by_key(keys, ctx)
    if not spoken:
        return
    cursor = 0.0
    for index, shot in enumerate(shots):
        key = shot.asset.split(f"https://{oss.host}/", 1)[1] if shot.asset.startswith(f"https://{oss.host}/") else ""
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


async def _render_sources(timeline: Timeline, ctx: ToolContext, oss) -> tuple[Timeline, dict[str, str]]:
    """Give IMS the clean tracks while preserving public asset references in the recipe."""
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    prefix = f"https://{oss.host}/"
    keys = {clip.asset.removeprefix(prefix) for clip in (*timeline.shots, *timeline.overlays, *timeline.audio)
            if clip.asset and clip.asset.startswith(prefix)}
    if not keys or not ctx.workspace_id:
        return timeline, {}
    async with get_db_session(read_only=True) as db:
        originals = (await db.execute(select(FileAsset.id, FileAsset.oss_key, FileAsset.watermark).where(
            FileAsset.oss_key.in_(keys), FileAsset.user_id == ctx.user_id, FileAsset.workspace_id == ctx.workspace_id,
            FileAsset.status == "ready", FileAsset.is_deleted.is_(False), FileAsset.watermark.is_not(None),
        ))).all()
    urls = {prefix + key: prefix + mark["original_key"] for _, key, mark in originals if mark}
    if not urls:
        return timeline, {}

    def replace_source(clip):
        return clip.model_copy(update={"asset": urls[clip.asset]}) if clip.asset in urls else clip

    return timeline.model_copy(update={
        "shots": [replace_source(clip) for clip in timeline.shots],
        "overlays": [replace_source(clip) for clip in timeline.overlays],
        "audio": [replace_source(clip) for clip in timeline.audio],
    }), {prefix + mark["original_key"]: asset_id for asset_id, _, mark in originals if mark}


def _compile(timeline: Timeline, *, output_url: str) -> CompiledJob:
    from core.config import get_config

    try:
        return compile_ims(timeline, output_url=output_url, bitrate_kbps=get_config().video_compose.bitrate_kbps)
    except TimelineCompileError as exc:
        raise ComposeRefusal("timeline cannot be compiled: " + "; ".join(exc.problems[:8])) from exc


# ── actions ──────────────────────────────────────────────────────────────────

async def _execute_schema() -> ToolResult:
    from video import ims_catalog as cat

    schema = Timeline.model_json_schema()
    rules = [
        'For a saved cut use only the changes, for example {"caption_times":[{"caption":1,"from_sec":0.2,"to_sec":1.5}]} '
        'or {"remove_music":true}. shot_trims uses one-based shot numbers. Omit unedited shots.',
        "units: seconds and canvas fractions (0..1); never pixels",
        "shots[].asset: an asset_id you own (from video_generate or share_file), or your own oss:// / OSS https object",
        "shots[].fit: cover (default, crops to fill) | contain (black bars) | fill (stretch); a landscape clip on a portrait canvas with cover is centre-cropped",
        "shots[].volume: the clip's own recorded sound, 1 as recorded (default), 0 muted",
        "shots[].speed: 0.25–4; in_sec/duration_sec stay source times, the shot plays duration_sec/speed on the timeline (0.5 = slow motion, 2 = twice as fast); caption and text times are on the timeline after speed",
        "shots[].move: a slow camera move — {\"preset\": zoom_in|zoom_out|pan_left|pan_right|pan_up|pan_down} or {\"start\": [x,y,w,h], \"end\": [x,y,w,h]} windows of the source frame; use on static or reveal shots, never on every shot",
        "shots[].filter / filter: a colour preset on one shot or the whole cut; shots[].backdrop=blur with fit=contain puts the same clip, blurred and filling the canvas, behind a landscape clip instead of black bars",
        "overlays[]: picture-in-picture or a logo over the main picture — asset, from_sec, to_sec, in_sec, x, y, width, height (canvas fractions), opacity, volume (muted by default); each on its own track",
        "audio[].voiceover: narration spoken by the renderer's AI voice from text — {\"text\", \"voice\", \"speech_rate\", \"pitch_rate\"}; place it with from_sec/to_sec (the voice needs about 0.3 s per character at speech_rate 0; a shorter span is warned because the line's end may be cut off), volume 1; a bed with duck_under_voice=true drops while it speaks. Lay it only over shots in which nobody is seen talking (generated with no_speech=true and generate_audio=false): a presenter whose mouth moves to a dub never matches — such a shot speaks its own video_generate spoken_line instead",
        "submit or validate: optional music={track_id, cut_after?, in_sec?, volume?}; "
        "choose track_id from music_search, and use one-based cut_after for nearby beat alignment of muted hard cuts. "
        "Do not also add a music bed to audio[]. For a music-only change call replace_music with music "
        "(no cut_after), idempotency_key, and optionally the completed same-chat job_id.\n"
        "audio[]: optional sound beds (BGM, voice-over) on their own tracks: asset or library_id (a music-library track, icepublic-…), from_sec, to_sec, in_sec, volume (default 0.3), fade_in_sec, fade_out_sec, duck_under_captions + duck_volume (lower the bed while captions show); a library track shorter than its span repeats, a longer one is cut",
        "transition_out sits on the shot it leads out of and overlaps the next shot",
        "texts[].align=center ignores x; y is the top edge of the text box",
        "captions render bottom-centred at caption_style.bottom_ratio, one track, non-overlapping",
        "canvas.fps sets the output frame rate from 1 to 60; defaults to 25",
        f"verified transitions: {sorted(cat.VERIFIED_TRANSITIONS)}; motion-in: {sorted(cat.VERIFIED_MOTION_IN)}; "
        f"motion-out: {sorted(cat.VERIFIED_MOTION_OUT)}; fonts: {sorted(cat.VERIFIED_FONTS)}; "
        f"filters: {sorted(cat.VERIFIED_FILTERS)}; moves: {sorted(cat.VERIFIED_MOVES)}; 花字 styles: {sorted(cat.VERIFIED_COLOR_STYLES)}; "
        f"voices: {sorted(cat.VERIFIED_VOICES)} (all listed voices: {', '.join(f'{k}={v}' for k, v in cat.KNOWN_VOICES.items())})",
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


async def _prepare_timeline(args: VideoComposeArgs, ctx: ToolContext, oss, *, inherited_music=None):
    timeline, details = await _scored_timeline(args, ctx, oss, inherited_music=inherited_music)
    from agent.extensions import plugin_state

    if plugin_state(ctx, "video.protect_template_dialogue") and args.action in {"validate", "submit"}:
        from video.dialogue_cuts import protect
        timeline = await protect(timeline, ctx)
        if "edit_timeline" in details:
            # Music replacement must inherit the same corrected picture and caption windows.
            edit = timeline.model_dump(mode="json")
            details["edit_timeline"] = {**details["edit_timeline"], "shots": edit["shots"], "captions": edit["captions"]}
    await _validate_source_windows(timeline, ctx)
    return timeline, details


async def _validate_source_windows(timeline: Timeline, ctx: ToolContext) -> None:
    """Inspect measured source time after all trim, music and dialogue adjustments."""
    from math import isfinite
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    windows = [(f"shots[{i}]", shot.asset, shot.in_sec, shot.duration_sec)
               for i, shot in enumerate(timeline.shots)]
    for i, overlay in enumerate(timeline.overlays):
        stop = min(overlay.to_sec, timeline.duration_sec or overlay.to_sec)
        if stop > overlay.from_sec:
            windows.append((f"overlays[{i}]", overlay.asset, overlay.in_sec, stop - overlay.from_sec))
    for i, clip in enumerate(timeline.audio):
        if not clip.asset:
            continue
        # Check the source actually consumed by IMS. Library and explicit loops
        # restart at in_sec; the renderer can also clamp a bed to the picture.
        stop = clip.to_sec if clip.to_sec is not None else timeline.duration_sec
        if stop is not None and timeline.duration_sec is not None:
            stop = min(stop, timeline.duration_sec)
        length = max(0.0, stop - clip.from_sec) if stop is not None else None
        if clip.source_sec is not None and length is not None:
            length = min(length, clip.source_sec - clip.in_sec)
        windows.append((f"audio[{i}]", clip.asset, clip.in_sec, length))
    by_key = {}
    for label, asset, start, length in windows:
        key = unquote(urlsplit(asset).path.lstrip("/"))
        by_key.setdefault(key, []).append((label, start, length))
    async with get_db_session() as db:
        sources = (await db.execute(select(FileAsset.oss_key, FileAsset.meta).where(
            FileAsset.user_id == ctx.user_id, FileAsset.workspace_id == ctx.workspace_id,
            FileAsset.oss_key.in_(by_key), (FileAsset.mime.like("video/%") | FileAsset.mime.like("audio/%")),
            FileAsset.is_deleted.is_(False),
        ))).all()
    for key, meta in sources:
        duration = (meta or {}).get("duration_sec")
        measured = isinstance(duration, (int, float)) and isfinite(duration) and duration > 0
        for label, start, length in by_key[key]:
            if measured and (start >= duration or (length is not None and start + length > duration + 0.001)):
                raise ComposeRefusal(f"{label}: source trim exceeds the measured {duration:g}s recording. "
                                    "Choose an in point and duration inside the source.")
            if label.startswith("audio[") and (meta or {}).get("has_audio") is False:
                raise ComposeRefusal(f"{label}: the selected source has no audio track.")


async def _scored_timeline(args: VideoComposeArgs, ctx: ToolContext, oss, *, inherited_music=None):
    from video import bgm_library, music_catalog, netease_music

    parent = None
    if args.timeline and args.timeline.keys() & {"shot_trims", "caption_times", "remove_music"}:
        return await _prepare_saved_cut(args, ctx)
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
        timeline = confirmed or _parse_timeline(args.timeline or {})
        if confirmed and args.music:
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
    fallback = None if track else await bgm_library.track(selection.track_id)
    if not track and not fallback:
        raise ComposeRefusal("Unknown music track; select a track returned by music_search")
    if len(timeline.audio) >= 6 or any(item.library_id for item in timeline.audio):
        raise ComposeRefusal("Leave one audio track free and pass background music only in music.track_id")
    snapped = []
    if track and selection.cut_after:

        lengths = {}
        requested = sorted(set(selection.cut_after))
        for index in requested:
            if not 1 <= index < len(timeline.shots):
                raise ComposeRefusal("cut_after uses one-based shot numbers before a cut")
            asset = timeline.shots[index - 1].asset
            if asset not in lengths and "://" not in asset:
                row = await video_jobs.find_owned_asset(asset, ctx)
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


async def _prepare_saved_cut(args: VideoComposeArgs, ctx: ToolContext):
    from agent.extensions import plugin_state
    from video.trim import SavedCutEdit

    if args.music:
        raise ComposeRefusal("Use replace_music to choose a new soundtrack")
    base = args.job_id or plugin_state(ctx, "video.edit_parent")
    if args.idempotency_key:
        existing = await video_jobs.existing_job_for_key(ctx, KIND, args.idempotency_key)
        if existing:
            original = (existing.request_data or {}).get("edit_parent_id")
            if existing.session_id != ctx.session_id or not original or (args.job_id and original != args.job_id):
                raise ComposeRefusal("This idempotency key already belongs to another edit")
            base = original
    parent = await _replacement_source(base, ctx, current_work=not base)
    try:
        patch = SavedCutEdit.model_validate(args.timeline)
        timeline = patch.apply(parent.request_data["timeline"])
    except ValueError as exc:
        raise ComposeRefusal(str(exc)) from exc
    data = {"edit_parent_id": parent.id}
    soundtrack = parent.request_data.get("soundtrack")
    if soundtrack and parent.request_data.get("edit_timeline"):
        # The scored master has one extra backend-provenanced music bed;
        # keep the corresponding unscored edit usable for future replacements.
        edit = patch.apply(parent.request_data["edit_timeline"])
        if patch.remove_music:
            return edit, data
        data.update(soundtrack=soundtrack, edit_timeline=edit.model_dump(mode="json"))
    elif patch.remove_music:
        timeline = timeline.model_copy(update={"audio": [clip for clip in timeline.audio if not clip.library_id]})
    return timeline, data


async def _replacement_source(job_id: str | None, ctx: ToolContext, *, current_work=False):
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.video_job import VideoJob

    query = select(VideoJob).where(
        VideoJob.kind == KIND, VideoJob.user_id == ctx.user_id,
        VideoJob.session_id == ctx.session_id, VideoJob.status == "completed",
    )
    if job_id:
        query = query.where(VideoJob.id == job_id)
    elif current_work:
        from db.models.session import Session
        from light import production

        async with get_db_session() as db:
            light_entry = await db.scalar(select(Session.light_entry).where(
                Session.id == ctx.session_id, Session.user_id == ctx.user_id, Session.workspace_id == ctx.workspace_id))
        if light_entry:
            work = await production.get(ctx.user_id, ctx.workspace_id, ctx.session_id)
            asset_id = (work.get("output") or {}).get("id")
            if not asset_id:
                raise ComposeRefusal("The current work has no completed composition")
            query = query.where(VideoJob.output_asset_id == asset_id)
    async with get_db_session() as db:
        job = await db.scalar(query.order_by(VideoJob.completed_at.desc(), VideoJob.id.desc()).limit(1))
    if job is None or not (job.request_data or {}).get("timeline"):
        raise ComposeRefusal("No completed editable composition in this conversation")
    return job


async def _execute_validate(args: VideoComposeArgs, ctx: ToolContext) -> ToolResult:
    try:
        oss = _oss_or_refuse()
        timeline, _music_data = await _prepare_timeline(args, ctx, oss)
        _require_target_duration(timeline, ctx)
        compiled = _compile(timeline, output_url=f"https://{oss.host}/assets/{ctx.user_id}/validate/preview.mp4")
    except Exception as exc:
        return ToolResult(title="Timeline rejected", output=_public(exc), metadata={"valid": False, "error": True})
    lines = ["valid=true", f"duration_sec={compiled.duration_sec}", f"shots={len(timeline.shots)}",
             f"captions={len(timeline.captions)}", f"texts={len(timeline.texts)}",
             f"output={timeline.canvas.width}x{timeline.canvas.height}"]
    lines += [f"warning={w}" for w in compiled.warnings]
    return ToolResult(title="Timeline valid", output="\n".join(lines),
                      metadata={"valid": True, "duration_sec": compiled.duration_sec, "warnings": compiled.warnings})


def _require_target_duration(timeline: Timeline, ctx: ToolContext) -> None:
    from agent.extensions import plugin_state

    target = plugin_state(ctx, "video.target_duration")
    if target and (timeline.duration_sec is None or abs(timeline.duration_sec - target) > 0.15):
        raise ComposeRefusal(f"The selected finished duration is {target} seconds. Set explicit shot durations so the timeline matches it.")
    spec = plugin_state(ctx, "video.template_spec") or {}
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

    from agent.extensions import plugin_state
    from db.models.video_job import VideoJob

    key = args.idempotency_key or ""
    final_key = plugin_state(ctx, "video.guided_final_key")
    if final_key and key != final_key:
        return ToolResult(title="Composition refused", output=f"Use {final_key} for this guided cut.",
                          metadata={"error": True})
    base, separator, _ = key.partition(":final:")
    legacy_key = base + ":final" if separator and base.startswith(f"light:{ctx.session_id}:") else None
    intent = args.model_dump(mode="json", include={"action", "timeline", "music", "job_id"})
    if inherited_music:
        bed, credit = inherited_music
        intent["inherited_music"] = [bed.model_dump(mode="json"), credit]
    intent_hash = video_jobs.content_hash(intent)
    try:
        from db.base import get_db_session
        async with get_db_session() as db:
            alias = await compose_receipts.alias_job(db, ctx, key, intent_hash, legacy_key=legacy_key)
        previous = alias or await video_jobs.existing_job_for_key(ctx, KIND, key)
        if previous and previous.session_id != (ctx.session_id or None):
            raise ComposeRefusal("This idempotency key is already in use in another conversation")
        if previous and not compose_receipts.expired(previous) and (alias or (previous.request_data or {}).get("intent_hash") == intent_hash):
            return await _status_result(previous, await video_jobs.job_asset(previous), ctx, is_wait=False, args=args,
                                        title="Existing composition")
        oss = _oss_or_refuse()
        timeline, music_data = await _prepare_timeline(args, ctx, oss, inherited_music=inherited_music)
        _require_target_duration(timeline, ctx)
    except Exception as exc:
        return ToolResult(title="Composition refused", output=_public(exc), metadata={"error": True})

    # The output key is only known once the asset row exists, and the compiled
    # request (hence its hash and token) includes that key. So reserve first
    # before compiling against the reserved key. Guided scoring hashes the
    # requested edit and preference so changing live search results on retry
    # cannot replace the recording already submitted.
    resolved = timeline.model_dump(mode="json")
    style = music_data.get("music_style")
    hash_input = resolved
    if style:
        hash_input = {"timeline": args.timeline, "music_style": style, "track_id": args.music.track_id if args.music else None}
    elif "edit_parent_id" in music_data:
        hash_input = {"edit_parent_id": music_data["edit_parent_id"], "timeline": resolved}
    request_hash = video_jobs.content_hash(hash_input)

    async def admit(db):
        from sqlalchemy import JSON, and_, or_, select, type_coerce
        from db.models.file_asset import FileAsset
        from billing.media import precheck_compose_in_tx

        alias = await compose_receipts.alias_job(db, ctx, key, intent_hash, legacy_key=legacy_key, request_hash=request_hash)
        if alias:
            return alias
        if final_key:
            # Older guided clients appended a retry suffix. Adopt the verified cut
            # under its official delivery key without changing its paid job or OSS object.
            legacy = (await db.scalars(select(VideoJob).where(
                VideoJob.user_id == ctx.user_id, VideoJob.session_id == ctx.session_id, VideoJob.kind == KIND,
                VideoJob.idempotency_key.startswith(final_key + ":retry:", autoescape=True),
            ))).all()
            live = [job for job in legacy if job.status in {"dispatching", "in_progress", "completed"}
                    or (job.result_data or {}).get("protected_provider_completed")
                    or video_jobs.submission_unknown(job)]
            if live:
                if len(live) != 1 or live[0].request_hash != request_hash:
                    raise ComposeRefusal("Reconcile the earlier guided cut before submitting: " +
                                         ", ".join(job.id for job in live))
                return compose_receipts.adopt_guided(db, ctx, final_key, intent_hash, live[0])
        if "edit_parent_id" in music_data:
            parent = await db.get(VideoJob, music_data["edit_parent_id"])
            if parent and _parse_timeline(parent.request_data["timeline"]) == timeline:
                asset = await db.get(FileAsset, parent.output_asset_id) if parent.output_asset_id else None
                if asset and asset.status == "ready" and not asset.is_deleted:
                    return compose_receipts.bind(db, ctx, key, intent_hash, parent)
                raise ComposeRefusal("The unchanged master is unavailable. Select a ready composition.")

        # A dispatching reservation also covers the short interval before IMS receives the POST.
        same_cut = VideoJob.request_hash == request_hash
        if args.action == "submit" and (args.timeline or {}).get("shots") and not final_key:
            # The same explicit cut can be resubmitted under a non-guided key that no
            # longer triggers automatic scoring. The user input still identifies it.
            same_cut = or_(same_cut, type_coerce(VideoJob.request_data, JSON)["intent_hash"].as_string() == intent_hash)
        # Some older clients appended a retry suffix to the authorized final key.
        if legacy_key:
            same_cut = or_(same_cut, VideoJob.idempotency_key == legacy_key)
        unresolved = and_(VideoJob.provider_task_id.is_(None),
                          VideoJob.status.in_(("dispatching", "submitting", "failed", "cancelled")))
        # Retrying a pending or stopped preview can reuse the paid receipt
        # across runs, even when the client supplies another key.
        protected_delivery = and_(VideoJob.status.in_(("in_progress", "failed")), type_coerce(
            VideoJob.result_data, JSON)["protected_provider_completed"].as_boolean().is_(True))
        match = or_(unresolved, protected_delivery)
        run_id = getattr(ctx, "run_id", None)
        if run_id or "edit_parent_id" in music_data:
            active = VideoJob.status.in_(("in_progress", "completed"))
            if "edit_parent_id" not in music_data:
                active = and_(active, type_coerce(VideoJob.request_data, JSON)["submit_run_id"].as_string() == run_id)
            match = or_(match, active)
        candidates = await db.scalars(select(VideoJob).where(
            VideoJob.user_id == ctx.user_id, VideoJob.session_id == (ctx.session_id or None), VideoJob.kind == KIND,
            same_cut, match,
        ).order_by(VideoJob.created_at.desc()))
        for candidate in candidates:
            if (legacy_key == candidate.idempotency_key and candidate.request_hash != request_hash
                    and (candidate.request_data or {}).get("intent_hash") != intent_hash):
                # An unresolved earlier POST blocks a potentially paid retry. A key suffix alone
                # cannot bind a changed edit to that receipt, even after it becomes playable.
                if candidate.status == "dispatching" or video_jobs.submission_unknown(candidate):
                    return candidate
                continue
            if final_key and candidate.idempotency_key.startswith(f"light:{ctx.session_id}:"):
                continue  # A separately approved production revision owns its own final output.
            if (candidate.status in {"dispatching", "in_progress", "completed"}
                    or (candidate.result_data or {}).get("protected_provider_completed")
                    or video_jobs.submission_unknown(candidate) or compose_receipts.expired(candidate)):
                if final_key:
                    if run_id and (candidate.request_data or {}).get("submit_run_id") == run_id:
                        return compose_receipts.adopt_guided(db, ctx, final_key, intent_hash, candidate)
                    raise ComposeRefusal(f"Reconcile the matching earlier composition before submitting: {candidate.id}")
                return compose_receipts.bind(db, ctx, key, intent_hash, candidate)
        await _check_budget(ctx, db)
        await precheck_compose_in_tx(db, ctx.session_id)
        return None

    request_data = {"timeline": resolved, **music_data, "intent_hash": intent_hash, "submit_run_id": getattr(ctx, "run_id", "")}
    try:
        job, asset, created = await video_jobs.create_pending_job(
            ctx=ctx, kind=KIND, idempotency_key=args.idempotency_key or "", model="ims",
            prompt=None, request_data=request_data, filename=args.filename or None,
            request_hash=request_hash, admit_new=admit,
        )
    except Exception as exc:
        return ToolResult(title="Composition refused", output=_public(exc), metadata={"error": True})
    if not created and compose_receipts.expired(job):
        reclaimed = await compose_receipts.transition(job, status="dispatching", asset_status="pending",
            attempt=job.attempt + 1, request_data=request_data, result_data={}, completed_at=None, error=None)
        if reclaimed:
            job, created = reclaimed, True
        else:
            job = await video_jobs.owned_job(job.id, ctx, KIND)
    if not created:
        return await _status_result(job, asset, ctx, is_wait=False, args=args,
                                    title="Existing composition")

    try:
        watermark = getattr(asset, "watermark", None)
        compiled = _compile(timeline, output_url=f"https://{oss.host}/{asset.oss_key}")
        render_timeline, private_inputs = await _render_sources(timeline, ctx, oss)
        provider_compiled = compiled
        if private_inputs or watermark:
            output_key = watermark["original_key"] if watermark else asset.oss_key
            provider_compiled = _compile(render_timeline, output_url=f"https://{oss.host}/{output_key}")
    except Exception as exc:
        await compose_receipts.transition(job, status="failed", error=_public(exc), completed_at=_now(), asset_status="failed")
        return ToolResult(title="Composition refused", output=_public(exc), metadata={"error": True})

    try:
        from autopilot import ledger as _autopilot
        from billing.partner import quote_compose_for_session as _quote_compose

        from trajectory.capture import register_owned_media_inputs, service_scope
        asset_urls = await register_owned_media_inputs(ctx, [shot.asset for shot in timeline.shots])
        asset_urls.update(private_inputs)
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
            claimed = await compose_receipts.transition(job, status="submitting", started_at=_now(), request_data={
                **request_data,
                "ims_timeline": compiled.timeline,
                "output_media_config": compiled.output_media_config,
                "client_token": provider_compiled.client_token,
                "compile_warnings": compiled.warnings,
                "duration_sec": compiled.duration_sec,
                "billing_quote": {
                    "model_id": _price.model_id, "tier": _price.tier, "quantity": _price.minutes_billed,
                    "credits": str(_price.credits) if _price.credits is not None else None,
                    "snapshot": _price.snapshot,
                },
            })
            if claimed is None:
                current = await video_jobs.owned_job(job.id, ctx, KIND)
                return await _status_result(current, asset, ctx, is_wait=False, args=args)
            job = claimed
    except asyncio.CancelledError:
        # This worker has not entered the IMS dispatch below. Even a cancellation
        # racing the reservation COMMIT is a provably unsubmitted edit.
        async def release_reservation():
            current = await video_jobs.owned_job(job.id, ctx, KIND)
            if (current and current.attempt == job.attempt and current.status in {"dispatching", "submitting"}
                    and not current.provider_task_id):
                await compose_receipts.transition(current, status="failed", completed_at=_now(), asset_status="failed",
                    error="Interrupted before IMS dispatch", result_data={"reservation_expired": True,
                        "submit_error": {"submission_outcome": "not_sent"}})
        await video_jobs.finish_paid_submission(release_reservation())
        raise
    except Exception as exc:
        await compose_receipts.transition(job, status="failed", error=_public(exc), completed_at=_now(), asset_status="failed")
        return ToolResult(title="Composition refused", output=_public(exc), metadata={"job_id": job.id, "budget_stop": True, "error": True})
    async def dispatch_and_record():
        dispatched = False
        provider_job_id = None
        try:
            async with service_scope(ctx, job=job, asset_urls=asset_urls):
                dispatched = True
                provider_job_id = await ims_client.submit_media_producing_job(
                    timeline=json.dumps(provider_compiled.timeline, ensure_ascii=False, separators=(",", ":")),
                    output_media_config=json.dumps(provider_compiled.output_media_config, separators=(",", ":")),
                    client_token=provider_compiled.client_token,
                    user_data=json.dumps({"openbox_job": job.id})[:512],
                )
            await compose_receipts.transition(job, status="in_progress", provider_task_id=provider_job_id,
                                              attempt=max(job.attempt, 1))
        except RunRevoked as exc:
            # A refused dispatch never reached IMS: close the job, keep the refusal.
            await video_jobs.close_refused_submit(job.id, exc)
            raise
        except Exception as exc:
            outcome = "not_sent"
            if dispatched:
                outcome = "rejected" if ims_client.submission_refused(exc) else "ambiguous"
            candidate = {"candidate_task_id": provider_job_id} if provider_job_id else {}
            await compose_receipts.transition(job, conditions=(VideoJob.provider_task_id.is_(None),),
                status="failed", error=_public(exc), completed_at=_now(),
                asset_status="pending" if outcome == "ambiguous" else "failed",
                result_data={"submit_error": {"submission_outcome": outcome}, **candidate})
            failed = await video_jobs.owned_job(job.id, ctx, KIND)
            return await _status_result(failed, asset, ctx, is_wait=False, args=args, title="Composition submit failed")

    refusal = await video_jobs.finish_paid_submission(dispatch_and_record())
    if refusal:
        return refusal
    job = await video_jobs.owned_job(job.id, ctx, KIND)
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

    job = await video_jobs.owned_job(args.job_id or "", ctx, KIND)
    if not job:
        return ToolResult(title="Composition job not found", output="No owned composition job has that job_id.", metadata={"error": True})
    asset = await video_jobs.job_asset(job)

    if video_jobs.submission_unknown(job):
        return await _status_result(job, asset, ctx, is_wait=False, args=args)

    if args.action == "cancel" and job.status == "dispatching":
        return ToolResult(title="Composition dispatch in progress", output=f"Keep job_id={job.id} until dispatch settles.",
                          metadata={"job_id": job.id, "status": job.status, "do_not_resubmit": True})
    if args.action == "cancel":
        if job.status in _TERMINAL:
            return ToolResult(title="Composition already finished", output="\n".join(job_lines(job, asset)),
                              metadata={"job_id": job.id, "status": job.status})
        # IMS has no cancel for producing jobs; the render may still complete
        # and land in OSS, but the job is closed and the asset stays hidden.
        cancelled = await compose_receipts.transition(job, status="cancelled", completed_at=_now(),
            error="cancelled locally; IMS cannot cancel a running composition", asset_status="failed",
            result_data={**(job.result_data or {}), "ims_settlement_pending": bool(job.provider_task_id)})
        if cancelled:
            return ToolResult(title="Composition cancelled", output="\n".join(job_lines(cancelled)))
        job = await video_jobs.owned_job(job.id, ctx, KIND)
        return await _status_result(job, await video_jobs.job_asset(job), ctx, is_wait=False, args=args)

    is_wait = args.action == "wait"
    from core.config import get_config

    interval = float(get_config().video_compose.poll_interval_seconds)
    wait_seconds = video_ready.SHORT_WAIT_SECONDS if args.wait_seconds is None else args.wait_seconds
    deadline = asyncio.get_running_loop().time() + (wait_seconds if is_wait else 0)
    version = video_jobs.job_snapshot_version(job)
    while job.status not in _TERMINAL:
        if is_wait and args.after_version and version > args.after_version:
            break
        try:
            job = await poll_compose_job(job)
        except Exception as exc:
            return ToolResult(title="Composition status unavailable", output=_public(exc),
                              metadata={"job_id": job.id, "status": job.status, "error": True})
        version = video_jobs.job_snapshot_version(job)
        if job.status in _TERMINAL or not is_wait:
            break
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        await ctx.update_output(f"Composition is {job.status}; waiting for IMS…")
        await asyncio.sleep(min(interval, remaining))
    asset = await video_jobs.job_asset(job)
    return await _status_result(job, asset, ctx, is_wait=is_wait, args=args)


_PREVIEW_TIMEOUT_SECONDS = 600


async def _load_compose(job_id):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session(read_only=True) as db:
        return await db.get(VideoJob, job_id)


async def _settle_ims(job, asset, *, completed: bool, duration_sec: float | None):
    from db.models.video_job import VideoJob

    result = job.result_data or {}
    if not result.get("ims_settlement_pending"):
        return job
    credits = None
    if completed:
        try:
            from billing.media import settle_compose

            canvas = ((job.request_data or {}).get("timeline") or {}).get("canvas") or {}
            duration = duration_sec if duration_sec is not None else job.request_data.get("duration_sec")
            credits = await settle_compose(job, asset, width=int(canvas.get("width") or 720),
                                           height=int(canvas.get("height") or 1280), duration_sec=duration)
        except Exception as exc:
            log.warning("compose %s: settlement pending: %s", job.id, type(exc).__name__)
            return job
    changed = await compose_receipts.transition(job, conditions=(VideoJob.updated_at == job.updated_at,),
        result_data={**result, "ims_settlement_pending": False,
                     "credits": _credits(credits) if credits is not None else None})
    return changed or await _load_compose(job.id)


async def _publish_protected_preview(job, asset):
    """Publish a paid result without polling or dispatching another IMS job."""
    from datetime import timedelta

    from assets.watermark import publish_video
    from core.config import get_config
    from core.oss import get_oss
    from db.models.video_job import VideoJob

    result = job.result_data
    recovery = {"transfer": result.get("preview_transfer")}
    now = _now()
    if transfer.retry_delay(recovery, now):
        return job
    if transfer.exhausted(recovery, now) or asset is None or asset.is_deleted:
        changed = await compose_receipts.transition(job, conditions=(VideoJob.updated_at == job.updated_at,),
            status="failed", asset_status="failed", completed_at=now, error=transfer.LIMIT_MESSAGE,
            result_data={**result, "completion_delivery_pending": video_ready.managed(job),
                         "preview_transfer": {**transfer.state(recovery), "stopped": True}})
        if changed:
            await _notify_footage(changed, "failed")
        return changed or await _load_compose(job.id)

    # Record the attempt and its lease before I/O, so concurrent polls and
    # restarted workers cannot produce an unlimited number of previews.
    attempt = transfer.begin(recovery, now)
    attempt["next_retry_at"] = (now + timedelta(seconds=_PREVIEW_TIMEOUT_SECONDS + 60)).isoformat()
    claimed = await compose_receipts.transition(job, conditions=(VideoJob.updated_at == job.updated_at,),
        result_data={**result, "preview_transfer": attempt})
    if claimed is None:
        return await _load_compose(job.id)

    async def publish():
        watermark = asset.watermark
        oss = get_oss()
        head = await oss.head(watermark["preview_key"])
        if head and int(head.get("size") or 0) > 0:
            return int(head["size"])
        return await publish_video(oss, watermark, get_config().video_generation.max_provider_output_bytes)

    try:
        size = await asyncio.wait_for(publish(), timeout=_PREVIEW_TIMEOUT_SECONDS)
    except Exception as exc:
        now = _now()
        failure = transfer.failed(attempt, exc, now)
        stopped = failure["stopped"]
        log.warning("compose %s: preview attempt %s failed (%s)", job.id, attempt["attempts"], type(exc).__name__)
        changed = await compose_receipts.transition(claimed, conditions=(VideoJob.updated_at == claimed.updated_at,),
            status="failed" if stopped else "in_progress", asset_status="failed" if stopped else None,
            completed_at=now if stopped else None, error=transfer.LIMIT_MESSAGE if stopped else None,
            result_data={**claimed.result_data, "preview_transfer": failure,
                         "completion_delivery_pending": stopped and video_ready.managed(job)})
        if changed and stopped:
            await _notify_footage(changed, "failed")
        return changed or await _load_compose(job.id)

    changed = await compose_receipts.transition(claimed, conditions=(VideoJob.updated_at == claimed.updated_at,),
        status="completed", completed_at=_now(), asset_status="ready", size=size,
        result_data={**claimed.result_data, "preview_transfer": {**attempt, "next_retry_at": None},
                     "completion_delivery_pending": video_ready.managed(job)})
    if changed:
        await _notify_footage(changed, "completed")
    return changed or await _load_compose(job.id)


async def poll_compose_job(job):
    """Persist provider completion, settlement, and public delivery independently."""
    from core.oss import get_oss
    from db.models.video_job import VideoJob

    job = await _load_compose(job.id)
    if not job or not job.provider_task_id:
        return job
    result = job.result_data or {}
    if job.status != "in_progress" and not result.get("ims_settlement_pending"):
        return job
    if result.get("protected_provider_completed"):
        asset = await video_jobs.job_asset(job)
        job = await _settle_ims(job, asset, completed=True, duration_sec=result["duration_sec"])
        return await _publish_protected_preview(job, asset) if job.status == "in_progress" else job

    from trajectory.capture import service_scope
    from video.job_recovery import _recovery_context

    async with service_scope(_recovery_context(job), job=job):
        state = await ims_client.get_media_producing_job(job.provider_task_id)
    job = await _load_compose(job.id)
    result = job.result_data or {}
    if result.get("protected_provider_completed") or (
            job.status != "in_progress" and not result.get("ims_settlement_pending")):
        return job
    if state.status not in {"completed", "failed"}:
        await compose_receipts.transition(job, conditions=(VideoJob.updated_at == job.updated_at,),
                                           result_data={**result, "ims_status": state.raw_status})
        return job

    asset = await video_jobs.job_asset(job)
    completed = state.status == "completed"
    watermark = getattr(asset, "watermark", None)
    if job.status == "in_progress":
        result = {**result, "media_url": None if watermark else state.media_url,
                  "duration_sec": state.duration_sec, "ims_status": state.raw_status,
                  "ims_settlement_pending": completed}
        if completed and watermark:
            changed = await compose_receipts.transition(job, conditions=(VideoJob.updated_at == job.updated_at,),
                result_data={**result, "protected_provider_completed": True})
            if changed is None:
                return await _load_compose(job.id)
            job = await _settle_ims(changed, asset, completed=True, duration_sec=state.duration_sec)
            return await _publish_protected_preview(job, asset) if job.status == "in_progress" else job
        size = None
        if completed and asset:
            try:
                head = await get_oss().head(asset.oss_key)
                size = int(head.get("size") or head.get("content_length") or 0) if head else None
            except Exception as exc:
                log.info("compose %s: head after IMS success failed: %s", job.id, type(exc).__name__)
        changed = await compose_receipts.transition(job, conditions=(VideoJob.updated_at == job.updated_at,),
            status=state.status, completed_at=_now(),
            result_data={**result, "completion_delivery_pending": video_ready.managed(job)},
            error=None if completed else f"IMS {state.code or 'Failed'}: {(state.message or '')[:300]}",
            asset_status="ready" if completed else "failed", size=size)
        if changed is None:
            return await _load_compose(job.id)
        await _notify_footage(changed, state.status)
        job = changed

    return await _settle_ims(job, asset, completed=completed, duration_sec=state.duration_sec)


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

    if video_jobs.submission_unknown(job):
        return ToolResult(title="Composition needs reconciliation",
                          output=f"job_id={job.id}\nsubmission_outcome=ambiguous\n"
                                 "IMS acceptance is unconfirmed. Keep this job for reconciliation; do not resubmit.",
                          metadata={"job_id": job.id, "status": job.status, "error": True, "outcome_unknown": True,
                                    "submission_outcome": "ambiguous", "do_not_retry": True, "do_not_resubmit": True})
    workspace_path = None
    attached = False
    if job.status == "failed":
        await video_ready.acknowledge_failure(job)
    if job.status == "completed":
        attached = await video_jobs.attach_completed(job, ctx)
        job = await video_jobs.owned_job(job.id, ctx, KIND) or job
        workspace_path = await video_jobs.try_materialize(job, ctx)
        title = title or "Composition ready"
    else:
        title = title or "Composition status"
    from core.config import get_config

    interval = round(float(get_config().video_compose.poll_interval_seconds))
    lines = job_lines(job, asset, retry_after=interval)
    duration = (job.request_data or {}).get("duration_sec")
    if duration is not None:
        lines.append(f"duration_sec={duration}")
    soundtrack = (job.request_data or {}).get("soundtrack") or {}
    if soundtrack:
        lines.append(f"soundtrack={json.dumps(soundtrack, ensure_ascii=False)}")
    if workspace_path:
        lines.append(f"workspace_path={workspace_path}")
    if job.status == "completed":
        credits = (job.result_data or {}).get("credits")
        if credits is not None:
            from billing.media import billing_status_lines

            lines.append(f"credits={credits}")
            lines += billing_status_lines()
        lines.append("handoff_instruction=deliver with the attached final-video card; to show it again later call video_generate action=attach with asset_id; never write a link")
    lines.extend(extra or [])
    version = video_jobs.job_snapshot_version(job)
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
    if job.status == "completed" and metadata["asset_id"] and (attached or job.attached_message_id):
        from agent.extensions import plugin_state
        final_key = plugin_state(ctx, "video.guided_final_key")
        if final_key and job.idempotency_key == final_key:
            metadata["guided_action_finished"] = "render"
    if job.status == "failed":
        metadata["error"] = True
    if (job.result_data or {}).get("protected_provider_completed") and job.status in {"in_progress", "failed"}:
        failed = job.status == "failed"
        metadata.update({"delivery_status": "failed" if failed else "pending", "do_not_resubmit": True})
        lines.append("The paid render is complete. Preview delivery stopped after retries."
                     if failed else "The paid render is complete. Preview delivery is pending.")
        lines.append("Keep this job ID. Do not submit another paid render for this result.")
    if polling_paused:
        metadata.update({"polling_paused": True, "next_check_after_seconds": _DEFERRED_RECHECK_SECONDS, "do_not_resubmit": True})
    return ToolResult(title=title, output="\n".join(lines), metadata=metadata)


# ── helpers ──────────────────────────────────────────────────────────────────

async def _check_budget(ctx: ToolContext, db) -> None:
    from sqlalchemy import func, select

    from core.config import get_config
    from db.models.video_job import VideoJob

    limit = int(get_config().video_compose.daily_job_limit or 0)
    if limit <= 0:
        return
    from datetime import timedelta

    since = _now() - timedelta(days=1)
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
    from video.providers.generation import public_error as _public_error

    if isinstance(exc, BillingError):
        return f"{exc.code}: {exc}"
    return _public_error(exc)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def execute_compose(args: VideoComposeArgs, ctx: ToolContext, *, inherited_music=None) -> ToolResult:
    if args.action == "schema":
        return await _execute_schema()
    if args.action == "validate":
        return await _execute_validate(args, ctx)
    if args.action in {"submit", "replace_music"}:
        return await _execute_submit(args, ctx, inherited_music=inherited_music)
    if args.action == "await_ready":
        ids = [args.job_id] if args.job_id else await video_ready.current_batch(KIND, ctx)
        if isinstance(ids, ToolResult):
            return ids
        jobs = await video_ready.wait_for_ready(KIND, ids, ctx, wait_seconds=args.wait_seconds)
        if isinstance(jobs, ToolResult):
            return jobs
        job = jobs[0]
        return await _status_result(job, await video_jobs.job_asset(job), ctx, is_wait=False, args=args)
    return await _execute_job_action(args, ctx)


async def _interrupted_compose_receipt(args, ctx, _part_id):
    key = args.get("idempotency_key")
    if args.get("action") not in {"submit", "replace_music"} or not isinstance(key, str):
        return None
    job = await video_jobs.existing_job_for_key(ctx, KIND, key)
    if job is None or job.session_id != (ctx.session_id or None) or job.project_id != (ctx.project_id or None):
        return None
    unknown = video_jobs.submission_unknown(job)
    return ToolResult(title="Existing composition", output="\n".join(job_lines(job)),
        metadata={"job_id": job.id, "status": job.status, "do_not_retry": True,
                  "error": unknown or job.status in {"failed", "cancelled"}, "outcome_unknown": unknown,
                  "pending": job.status not in _TERMINAL})


VIDEO_COMPOSE_DESCRIPTION = """Compose a finished MP4 from shots you already own — transitions, styled captions, animated banners — rendered on Aliyun IMS. validate is free; submit requires idempotency_key. \
schema gives full timeline fields and examples. To edit a saved cut send only the requested changes: timeline={shot_trims?:[{shot,in_sec?,duration_sec?,volume?}], \
caption_times?:[{caption,from_sec,to_sec}],remove_music?:bool}; numbers start at 1 on the current finished cut. \
replace_music takes music.track_id. job_id selects an earlier cut. After submission await_ready() waits for this run’s cut."""

video_compose_tool = define_tool(
    "video_compose",
    description=VIDEO_COMPOSE_DESCRIPTION,
    parameters=VideoComposeArgs,
    execute=execute_compose,
    sandbox_required=False,
    parallel_safe=True,
    body_timeout=video_ready.body_timeout,
    interrupted_receipt=_interrupted_compose_receipt,
)
