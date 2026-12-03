"""Fit the native speech of owned template takes inside their first finished cut."""
from __future__ import annotations

from dataclasses import dataclass
from math import ceil, isfinite
from unicodedata import normalize
from urllib.parse import unquote, urlsplit

from sqlalchemy import JSON, and_, select, type_coerce

from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.session import Session
from db.models.video_job import VideoJob
from video.ims_compiler import audible_audio_windows
from video.timeline import Timeline


class DialogueCutError(ValueError):
    public_message = True


@dataclass(frozen=True)
class Take:
    asset_id: str
    line: str | None  # None is the explicit no_speech intent of a generated take.
    duration: float
    timing: dict
    has_audio: bool | None = None


def _speech_text(text):
    # Retain pronounced fillers such as Chinese 吧; they can distinguish adjacent quotes.
    return "".join(char for char in normalize("NFKC", text or "").casefold() if char.isalnum())


def _intervals(timing: dict, field: str):
    entries = []
    for item in timing.get(field) or ():
        if not isinstance(item, dict):
            continue
        start, end = item.get("from_sec"), item.get("to_sec")
        if (isinstance(start, (int, float)) and isinstance(end, (int, float))
                and isfinite(end) and 0 <= start < end and item.get("text")):
            entries.append((start, end, _speech_text(item["text"])))
    return sorted(entries)


def _job_scope(ctx):
    # STT can have run in either the source chat or this editor.
    same_session = VideoJob.session_id == ctx.session_id
    if not getattr(ctx, "workspace_id", None):
        return same_session
    return same_session | VideoJob.session_id.in_(select(Session.id).where(
        Session.user_id == ctx.user_id, Session.workspace_id == ctx.workspace_id, Session.is_deleted.is_(False)))


async def _sources(db, keys, ctx):
    # A real silent upload is valid. Missing or inaccessible footage cannot be
    # silently classified as a silent shot and skip all dialogue checks.
    assets = [FileAsset.user_id == ctx.user_id, FileAsset.oss_key.in_(keys),
              FileAsset.status == "ready", FileAsset.is_deleted.is_(False)]
    if getattr(ctx, "workspace_id", None):
        assets.append(FileAsset.workspace_id == ctx.workspace_id)
    rows = (await db.execute(select(FileAsset, VideoJob.request_data).outerjoin(VideoJob, and_(
        VideoJob.output_asset_id == FileAsset.id, VideoJob.user_id == ctx.user_id, _job_scope(ctx),
        VideoJob.kind == "segment", VideoJob.status == "completed")).where(*assets))).all()
    if set(keys) - {asset.oss_key for asset, _ in rows}:
        raise DialogueCutError("Use ready source footage owned by the current user in this workspace.")
    return [(asset, data.get("spoken_line") or None) for asset, data in rows
            if data and (data.get("spoken_line") or data.get("no_speech") is True)]


async def template_spoken_lines(keys, ctx):
    """Check the guided shot scope before disclosing a presenter's line to the model."""
    async with get_db_session() as db:
        return {asset.oss_key: line for asset, line in await _sources(db, keys, ctx) if line}


async def _takes(keys, ctx):
    """Use measured, durable evidence from the same owner's immutable source asset."""
    async with get_db_session() as db:
        spoken = await _sources(db, keys, ctx)
        if not spoken:
            return {}
        sources = {asset.id for asset, _ in spoken}
        stt = (await db.execute(select(VideoJob.request_data, VideoJob.result_data).where(
            VideoJob.user_id == ctx.user_id, _job_scope(ctx),
            VideoJob.kind == "stt", VideoJob.status == "completed",
            type_coerce(VideoJob.request_data, JSON)["source_asset_id"].as_string().in_(sources),
        ).order_by(VideoJob.completed_at.desc(), VideoJob.id.desc()))).all()
    timings = {}
    completed = {}
    for request, result in stt:
        asset_id = request["source_asset_id"]
        timing = (result or {}).get("transcript") or {}
        if isinstance(timing.get("text"), str):
            completed.setdefault(asset_id, {**timing, "speech_checked": True})
        if _intervals(timing, "words") or _intervals(timing, "sentences"):
            timings.setdefault(asset_id, timing)
    takes = {}
    for asset, line in spoken:
        meta = asset.meta or {}
        reading = meta.get("reading") or {}
        timing = timings.get(asset.id) or reading
        if not (_intervals(timing, "words") or _intervals(timing, "sentences")):
            timing = completed.get(asset.id, reading)
        if not timing and meta.get("has_audio") is False:
            timing = {"speech_checked": True, "text": ""}
        duration = float(meta.get("duration_sec") or (timing.get("duration_ms") or 0) / 1000)
        takes[asset.oss_key] = Take(asset.id, line, duration, timing, meta.get("has_audio"))
    return takes


def _approved_words(take, words, sentences):
    """Narrow the audible window only on one whole-word match in a complete transcription."""
    heard = "".join(item[2] for item in words)
    line = _speech_text(take.line)
    transcripts = [_speech_text(take.timing.get("text")), "".join(item[2] for item in sentences)]
    evidence = [value for value in transcripts if value]
    if not line or not evidence or any(value != heard for value in evidence) or heard == line:
        return None
    start = heard.find(line)
    if start < 0 or heard.find(line, start + 1) >= 0:
        return None
    boundaries = {0: 0}
    pos = 0
    for index, word in enumerate(words, 1):
        pos += len(word[2])
        boundaries[pos] = index
    left, right = boundaries.get(start), boundaries.get(start + len(line))
    if left is None or right is None:
        return None
    before = words[left - 1][1] if left else 0
    after = words[right][0] if right < len(words) else None
    matched = words[left:right]
    if before > matched[0][0] or (after is not None and after < matched[-1][1]):
        return None
    return matched, before, after


def _caption_window(text, words, line, cursor, bounds):
    text = _speech_text(text)
    if not text:
        return None
    if not cursor and text == _speech_text(line):
        return *bounds, len(words)
    # Align a partial caption only when both ends coincide with recognized word boundaries.
    for index in range(cursor, len(words)):
        start = words[index][0]
        heard = ""
        for next_index, (_, end, word) in enumerate(words[index:], index + 1):
            heard += word
            if heard == text:
                return start, end, next_index
            if not text.startswith(heard):
                break
    return None


def _ambience_problem(take, first, last, location) -> str | None:
    if take.has_audio is False:
        return None
    timing = take.timing
    words = _intervals(timing, "words")
    sentences = _intervals(timing, "sentences")
    transcript = _speech_text(timing.get("text") or timing.get("transcript"))
    measured = words if words and "".join(w[2] for w in words) == transcript else sentences
    if not measured and not transcript:
        measured = words
    if measured and any(a < last and b > first for a, b, _ in measured):
        return (f"{location}: the no_speech take contains recorded words inside this cut. "
                "Set its volume=0 or trim to a speech-free source interval.")
    if measured and (not transcript or "".join(item[2] for item in measured) == transcript):
        return  # All detected words are outside the audible cut.
    if not measured and timing.get("speech_checked") and not transcript:
        return None  # The recognizer returned a completed no-words result.
    action = ("a transcription without full timings cannot verify this cut"
              if timing.get("speech_checked") or transcript else
              f"verify its ambience with video_transcribe(action=submit, asset_id={take.asset_id}, "
              f"idempotency_key=dialogue:{take.asset_id})")
    return f"{location}: no_speech was requested. Set volume=0 or use verified speech-free audio; {action}."


def _audio_carries_line(track, timeline, start, end):
    # IMS may split a continuous audible line where the bed changes gain.
    covered = None
    for first, last in audible_audio_windows(track, timeline):
        if first <= start < last or (covered is not None and first == covered):
            covered = last
            if covered >= end:
                return True
        else:
            covered = None
    return False


def align(timeline: Timeline, takes: dict[str, Take]) -> Timeline:
    shots = list(timeline.shots)
    cues = list(timeline.captions)
    spans = timeline.shot_spans()
    errors = []
    split_edits = []
    for index, shot in enumerate(shots):
        take = takes.get(unquote(urlsplit(shot.asset).path.lstrip("/")))
        if take is None:
            continue
        duration = shot.duration_sec
        first, last = shot.in_sec, shot.in_sec + duration if duration is not None else float("inf")
        if take.line is None:
            if shot.volume and (problem := _ambience_problem(take, first, last, f"shot {index+1}")):
                errors.append(problem)
            continue
        if take.has_audio is False:
            errors.append(f"shot {index+1}: the source has no audio track for the required dialogue. Use an audible take.")
            continue
        sentences = _intervals(take.timing, "sentences")
        words = _intervals(take.timing, "words")
        approved = _approved_words(take, words, sentences)
        words = approved[0] if approved else (words or sentences)
        # Respect an intentional split edit whose separate native audio or other picture clip
        # already carries this source's full line. A silent insert need not repeat it.
        intervals = words if approved else words + sentences
        start = min((item[0] for item in intervals), default=0)
        end = max((item[1] for item in intervals), default=take.duration or float("inf"))
        if not round(shot.volume, 3) or first > start or last < end:
            if any(other.asset == shot.asset and round(other.volume, 3) and other.in_sec <= start and
                   (other.duration_sec is None or other.in_sec + other.duration_sec >= end)
                   for other_index, other in enumerate(shots) if other_index != index):
                continue
            if any(track.asset == shot.asset and _audio_carries_line(track, timeline, start, end)
                   for track in timeline.audio):
                split_edits.append((index, shot.asset, start, end))
                continue
        if not round(shot.volume, 3):
            errors.append(f"shot {index+1} mutes required dialogue. Restore its native audio.")
            continue
        if not words:
            if not first and (duration is None or (take.duration and last >= take.duration)):
                continue  # An audible full take cannot lose words to a source trim.
            if take.timing.get("speech_checked"):
                errors.append(f"shot {index+1}: transcription returned no timed speech. Keep the full audible take "
                              "or provide another measured source; repeating the same transcription will not add times.")
            else:
                errors.append(f"shot {index+1}: run video_transcribe(action=submit, asset_id={take.asset_id}, "
                              f"idempotency_key=dialogue:{take.asset_id}) for word or sentence times, or keep the full audible take.")
            continue
        if duration is not None and duration + 1e-6 < end - start:
            minimum = ceil((end - start) / shot.speed * timeline.canvas.fps - 1e-6) / timeline.canvas.fps
            errors.append(f"shot {index+1}: dialogue spans {start:g}–{end:g}s in the source. "
                          f"Allow at least {minimum:.3f}s on the timeline at speed {shot.speed:g}; "
                          "borrow time from silent shots and retain the total runtime.")
            continue
        if first > start or last < end:
            # Shift the smallest possible distance, allowing an extra video frame after speech when available.
            if first > start:
                first = max(0, start - 1 / timeline.canvas.fps)
            elif duration is not None:
                first = max(0, end - duration)
                extra = min(start - first, max(0, take.duration - end), 1 / timeline.canvas.fps)
                first += max(0, extra)
            if duration is not None:
                first = max(first, end - duration)
        if approved:
            _, before, after = approved
            # Keep the chosen duration and move as little as possible, bounded by both
            # adjacent unwanted words and the end of the physical source.
            limit = after if after is not None else take.duration or float("inf")
            low = max(before, end - duration) if duration is not None else before
            high = min(start, limit - duration) if duration is not None else start
            if high + 1e-6 < low or (duration is None and after is not None):
                maximum = limit - before
                errors.append(f"shot {index+1}: approved words run from {start:g} to {end:g}s in the source. "
                              f"Use a source cut inside {before:g}–{limit:g}s, at most {maximum:.3f}s, "
                              "and give the remaining time to a silent shot.")
                continue
            first = max(low, min(first, high))
        if first != shot.in_sec:
            shots[index] = shot.model_copy(update={"in_sec": first})
        if spans[index] is None:
            continue
        at, stop = spans[index]
        cursor = 0
        for cue_index, cue in sorted(enumerate(timeline.captions), key=lambda item: item[1].from_sec):
            if not at <= (cue.from_sec + cue.to_sec) / 2 < stop:
                continue
            window = _caption_window(cue.text, words, take.line, cursor, (start, end))
            if window:
                begin, finish, cursor = window
                a, b = (round(at + (t - first) / shot.speed, 4) for t in (begin, finish))
                if b > a:
                    cues[cue_index] = cue.model_copy(update={"from_sec": max(at, a), "to_sec": min(stop, b)})
    final = timeline.model_copy(update={"shots": shots, "captions": cues})
    for index, asset, start, end in split_edits:
        if not any(track.asset == asset and _audio_carries_line(track, final, start, end) for track in final.audio):
            errors.append(f"shot {index+1}: the final audio mix mutes required dialogue.")
    for family, clips in (("audio", timeline.audio), ("overlays", timeline.overlays)):
        for index, clip in enumerate(clips):
            if not clip.asset or not clip.volume:
                continue
            take = takes.get(unquote(urlsplit(clip.asset).path.lstrip("/")))
            if take is None or take.line is not None:
                continue
            if family == "audio":
                windows = audible_audio_windows(clip, final)
            else:
                stop = min(clip.to_sec, timeline.duration_sec or float("inf"))
                windows = [(clip.in_sec, clip.in_sec + max(0, stop - clip.from_sec))]
            for first, last in windows:
                if last > first and (problem := _ambience_problem(take, first, last, f"{family}[{index}]")):
                    errors.append(problem)
                    break
    if errors:
        raise DialogueCutError("Before composing, preserve the approved spoken lines: " + " ".join(errors))
    return final


async def protect(timeline: Timeline, ctx) -> Timeline:
    keys = {unquote(urlsplit(shot.asset).path.lstrip("/")) for shot in timeline.shots}
    for clip in [*timeline.audio, *timeline.overlays]:
        if clip.asset and clip.volume:
            key = unquote(urlsplit(clip.asset).path.lstrip("/"))
            if key.startswith(f"assets/{ctx.user_id}/"):
                keys.add(key)
    takes = await _takes(keys, ctx)
    return align(timeline, takes) if takes else timeline
