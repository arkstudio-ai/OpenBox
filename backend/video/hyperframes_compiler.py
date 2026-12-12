"""Build a seekable HyperFrames project from the validated OpenBox Timeline."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from html import escape
import json
import math
from pathlib import Path
import shutil

from video.timeline import AudioClip, Motion, TextStyle, Timeline


class HyperFramesError(ValueError):
    public_message = True


# Reuse the current production style IDs with CSS and GSAP implementations.
_TRANSITIONS = {"fade", "wiperight", "wipeleft", "perlin"}
_FILTERS = {
    "warm": "sepia(.14) saturate(1.11) brightness(1.025)",
    "m7": "sepia(.23) saturate(.92) contrast(1.05)",
    "pl3": "saturate(1.12) contrast(1.03)",
    "pj2": "sepia(.12) saturate(.93)",
    "pj3": "saturate(1.08) brightness(1.04)",
}
_FIT = {"cover": "cover", "contain": "contain", "fill": "fill"}


def validate(timeline: Timeline) -> float:
    total = timeline.duration_sec
    if not total or not math.isfinite(total):
        raise HyperFramesError("HyperFrames needs a finite, positive timeline duration.")
    if timeline.canvas.width % 2 or timeline.canvas.height % 2:
        raise HyperFramesError("The MP4 canvas width and height must both be even.")
    if any(clip.library_id for clip in timeline.audio):
        raise HyperFramesError("Choose a music track with an audio file for HyperFrames.")
    for index, shot in enumerate(timeline.shots[:-1]):
        if shot.transition_out and shot.transition_out.type not in _TRANSITIONS:
            raise HyperFramesError(f"Shot {index + 1}: unsupported transition {shot.transition_out.type!r}.")
    for color_filter in [timeline.filter, *(shot.filter for shot in timeline.shots)]:
        if color_filter and color_filter not in _FILTERS:
            raise HyperFramesError(f"Unknown HyperFrames color filter {color_filter!r}.")
    for clip in (*timeline.captions, *timeline.texts, *timeline.overlays, *timeline.audio):
        if clip.from_sec >= total:
            raise HyperFramesError("A caption, overlay or sound starts after the cut ends.")
    return total


async def run_process(
    args: list[str], *, label: str, timeout: float = 180, report_stderr: bool = False
) -> bytes:
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        raise HyperFramesError(f"{label}: executable is unavailable.") from exc
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        raise
    if process.returncode != 0:
        detail = stderr.decode(errors="replace").strip().splitlines()
        reason = f": {detail[-1][:160]}" if report_stderr and detail else "."
        raise HyperFramesError(f"{label} failed{reason}")
    return stdout


async def inspect(path: Path) -> dict:
    stdout = await run_process(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        label="Media inspection",
        timeout=45,
    )
    data = json.loads(stdout)
    streams = data.get("streams", [])
    picture = next(
        (
            s
            for s in streams
            if s["codec_type"] == "video" and not s.get("disposition", {}).get("attached_pic")
        ),
        {},
    )
    audio = next((s for s in streams if s["codec_type"] == "audio"), {})
    raw_rotation = next(
        (s["rotation"] for s in picture.get("side_data_list", []) if "rotation" in s),
        picture.get("tags", {}).get("rotate", 0),
    )
    rotation = int(float(raw_rotation)) % 360
    width, height = picture.get("width"), picture.get("height")
    if rotation in (90, 270):
        width, height = height, width
    rate = picture.get("avg_frame_rate", "0/0").split("/", 1)
    fps = float(rate[0]) / float(rate[1]) if len(rate) == 2 and float(rate[1]) else None
    format_info = data.get("format", {})
    raw_duration = picture.get("duration") or audio.get("duration") or format_info.get("duration")
    duration = float(raw_duration) if raw_duration and raw_duration != "N/A" else None
    return {
        "duration_sec": round(duration, 4) if duration and math.isfinite(duration) else None,
        "width": width,
        "height": height,
        "rotation": rotation,
        "orientation": ("portrait" if height > width else "landscape" if width > height else "square")
        if width and height
        else None,
        "codec": picture.get("codec_name"),
        "fps": fps,
        "has_audio": bool(audio),
        "format": format_info.get("format_name"),
        "source": "ffprobe",
    }


@dataclass(frozen=True)
class Source:
    path: Path
    meta: dict
    image: bool = False


def _seconds(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _timing(start: float, duration: float, track: int) -> str:
    return f'data-start="{_seconds(start)}" data-duration="{_seconds(duration)}" data-track-index="{track}"'


def _tempo(speed: float) -> str:
    if speed < 0.5:
        return f"atempo=.5,atempo={speed / 0.5}"
    if speed > 2:
        return f"atempo=2,atempo={speed / 2}"
    return f"atempo={speed}"


async def _picture(
    source: Source,
    directory: Path,
    name: str,
    *,
    offset: float,
    duration: float,
    speed: float,
    fps: int,
    has_audio: bool,
    max_width: int,
    max_height: int,
) -> tuple[str, str | None]:
    common = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-threads",
        "2",
        "-filter_threads",
        "1",
        "-protocol_whitelist",
        "file,pipe",
    ]
    picture = f"assets/{name}.png" if source.image else f"assets/{name}.mp4"
    if source.image:
        await run_process(
            common
            + [
                "-i",
                str(source.path),
                "-map",
                "0:v:0",
                "-frames:v",
                "1",
                "-threads",
                "1",
                str(directory / picture),
            ],
            label="Still image preparation",
        )
        return picture, None
    # Preserve source aspect for cover, contain and pan-and-zoom. FFmpeg applies display rotation.
    scale = f"scale=w='min(iw,{max_width})':h='min(ih,{max_height})':force_original_aspect_ratio=decrease:force_divisible_by=2"
    seek = common + ["-ss", _seconds(offset), "-i", str(source.path)]
    await run_process(
        seek
        + [
            "-map",
            "0:V:0",
            "-an",
            "-vf",
            f"setpts=(PTS-STARTPTS)/{speed},fps={fps},{scale},setsar=1",
            "-t",
            _seconds(duration),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "19",
            "-threads",
            "2",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(directory / picture),
        ],
        label="Video preparation",
    )
    sound = None
    if has_audio and source.meta["has_audio"]:
        sound = f"assets/{name}.wav"
        await run_process(
            seek
            + [
                "-map",
                "0:a:0",
                "-vn",
                "-af",
                f"atrim=duration={duration * speed},{_tempo(speed)},apad",
                "-t",
                _seconds(duration),
                "-ar",
                "48000",
                "-ac",
                "2",
                str(directory / sound),
            ],
            label="Original audio preparation",
        )
    return picture, sound


async def _audio(
    source: Source, directory: Path, name: str, item: AudioClip, duration: float, timeline: Timeline
) -> str:
    filename = f"assets/{name}.wav"
    original_span = min(duration, item.source_sec - item.in_sec) if item.source_sec else duration
    chain = (
        [f"atrim=duration={original_span}", "asetpts=PTS-STARTPTS", "aresample=48000"]
        if item.source_sec and original_span < duration
        else []
    )
    if chain:
        chain.append(f"aloop=loop=-1:size={round(original_span * 48000)}")
    if item.voiceover and item.voiceover.speech_rate:
        chain.append(_tempo(1 + item.voiceover.speech_rate / 1000))
    if item.voiceover and item.voiceover.pitch_rate:
        pitch = 1 + item.voiceover.pitch_rate / 1000
        chain.extend(("aresample=48000", f"asetrate={round(48000 * pitch)}", _tempo(1 / pitch)))
    chain.extend(("apad", f"atrim=duration={duration}"))
    intervals = [(c.from_sec, c.to_sec) for c in timeline.captions] if item.duck_under_captions else []
    if item.duck_under_voice:
        intervals.extend((other.from_sec, other.to_sec) for other in timeline.audio if other.voiceover)
    conditions = [
        f"between(t,{max(a - item.from_sec, 0):.6f},{min(b - item.from_sec, duration):.6f})"
        for a, b in intervals
        if a < item.from_sec + duration and b > item.from_sec
    ]
    if conditions:
        chain.append(f"volume='if(gt({'+'.join(conditions)},0),{item.duck_volume},{item.volume})':eval=frame")
    else:
        chain.append(f"volume={item.volume}")
    if item.fade_in_sec:
        chain.append(f"afade=t=in:d={min(item.fade_in_sec, duration / 2)}")
    if item.fade_out_sec:
        fade = min(item.fade_out_sec, duration / 2)
        chain.append(f"afade=t=out:st={duration - fade}:d={fade}")
    await run_process(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-threads",
            "2",
            "-filter_threads",
            "1",
            "-protocol_whitelist",
            "file,pipe",
            "-ss",
            _seconds(item.in_sec),
            "-i",
            str(source.path),
            "-map",
            "0:a:0",
            "-vn",
            "-af",
            ",".join(chain),
            "-t",
            _seconds(duration),
            "-ar",
            "48000",
            "-ac",
            "2",
            str(directory / filename),
        ],
        label="Soundtrack preparation",
    )
    return filename


def _css(style: TextStyle, font: str) -> str:
    return (
        f"font-family:{font},OpenBox,sans-serif;font-size:{style.size}px;color:{style.color};"
        f"-webkit-text-stroke:{style.outline}px {style.outline_color};paint-order:stroke fill"
    )


def _move_css(window, fit: str, source: Source, canvas_width: int, canvas_height: int) -> dict:
    x, y, w, h = window
    # The viewport follows the requested source region inside the aspect-fitted picture.
    sw, sh = source.meta.get("width"), source.meta.get("height")
    if sw and sh and fit != "fill":
        scale = (max if fit == "cover" else min)(canvas_width / sw, canvas_height / sh)
        x = (x + w / 2 - 0.5) * (sw * scale / canvas_width)
        y = (y + h / 2 - 0.5) * (sh * scale / canvas_height)
    else:
        x, y = x + w / 2 - 0.5, y + h / 2 - 0.5
    scale = max(1, min(8, 1 / max(w, h, 0.12)))
    return {
        "scale": round(scale, 5),
        "xPercent": round(-100 * x * scale, 4),
        "yPercent": round(-100 * y * scale, 4),
    }


def _motion(animations: list, selector: str, motion: Motion, start: float, end: float) -> None:
    if motion.in_effect:
        before = {"opacity": 0}
        if "slide_down" in motion.in_effect:
            before["y"] = -34
        elif "slide_right" in motion.in_effect:
            before["x"] = -44
        elif "slide_left" in motion.in_effect:
            before["x"] = 44
        elif "slide_up" in motion.in_effect:
            before["y"] = 34
        elif "zoom" in motion.in_effect:
            before["scale"] = 0.8
        after = {key: 1 if key in {"opacity", "scale"} else 0 for key in before}
        animations.append(
            [selector, before, after, min(motion.in_sec, (end - start) / 2), start, "power2.out"]
        )
    if motion.out_effect:
        seconds = min(motion.out_sec, (end - start) / 2)
        animations.append([selector, {"opacity": 1}, {"opacity": 0}, seconds, end - seconds, "none"])


async def build_project(
    timeline: Timeline,
    directory: Path,
    sources: dict[str, Source],
    *,
    gsap_file: Path,
    font_file: Path | None,
    fonts: dict[str, Path],
) -> None:
    total = validate(timeline)
    canvas = timeline.canvas
    assets = directory / "assets"
    assets.mkdir(parents=True)
    shutil.copyfile(gsap_file, assets / "gsap.min.js")
    times = timeline.shot_spans()
    html, animations, font_faces = [], [], []
    if font_file:
        font_name = "font" + font_file.suffix.lower()
        shutil.copyfile(font_file, assets / font_name)
        font_faces.append(
            f'@font-face{{font-family:OpenBox;src:url("assets/{font_name}");font-display:block}}'
        )
    font_names = {}
    for index, (url, path) in enumerate(fonts.items()):
        name = f"font-{index}"
        filename = name + path.suffix.lower()
        shutil.copyfile(path, assets / filename)
        font_faces.append(f'@font-face{{font-family:{name};src:url("assets/{filename}");font-display:block}}')
        font_names[url] = name

    def video_tag(filename, css, key, start, end, track):
        return f'<video id="{key}" class="clip" {_timing(start, end - start, track)} style="{css}" src="{filename}" muted playsinline></video>'

    def sound_tag(name, filename, start, end, track, volume):
        return (
            f'<audio id="{name}" {_timing(start, end - start, track)} src="{filename}" '
            f'data-volume="{volume}"></audio>'
        )

    for index, (shot, span) in enumerate(zip(timeline.shots, times, strict=True)):
        start, end = span
        track, media_id = index * 3, f"shot-{index}"
        source = sources[shot.asset]
        filename, sound = await _picture(
            source,
            directory,
            media_id,
            offset=shot.in_sec,
            duration=end - start,
            speed=shot.speed,
            fps=canvas.fps,
            has_audio=shot.volume > 0,
            max_width=max(canvas.width, canvas.height),
            max_height=max(canvas.width, canvas.height),
        )
        filter_name = shot.filter or timeline.filter
        filter_css = f"filter:{_FILTERS[filter_name]};" if filter_name else ""
        media_style = f"object-fit:{_FIT[shot.fit]};z-index:{index * 3 + 1};{filter_css}"
        if source.image:
            html.append(
                f'<img id="{media_id}" class="clip" {_timing(start, end - start, track)} style="{media_style}" src="{filename}">'
            )
        else:
            html.append(video_tag(filename, media_style, media_id, start, end, track))
        if shot.backdrop == "blur" and shot.fit == "contain":
            backdrop = f"background:#111;object-fit:cover;transform:scale(1.08);filter:blur(24px);z-index:{index * 3}"
            if source.image:
                html.append(
                    f'<img id="{media_id}-back" class="clip" {_timing(start, end - start, track + 1)} style="{backdrop}" src="{filename}">'
                )
            else:
                html.append(
                    f'<video id="{media_id}-back" class="clip" {_timing(start, end - start, track + 1)} style="{backdrop}" src="{filename}" muted playsinline></video>'
                )
        if sound:
            html.append(sound_tag(f"{media_id}-audio", sound, start, end, track + 2, shot.volume))
        if shot.move:
            origin, target = shot.move.windows()
            animations.append(
                [
                    f"#{media_id}",
                    _move_css(origin, shot.fit, source, canvas.width, canvas.height),
                    _move_css(target, shot.fit, source, canvas.width, canvas.height),
                    end - start,
                    start,
                    "none",
                ]
            )
        previous = timeline.shots[index - 1].transition_out if index else None
        if previous:
            if previous.type.startswith("wipe"):
                mask = "inset(0 100% 0 0)" if previous.type == "wiperight" else "inset(0 0 0 100%)"
                enter, final = {"clipPath": mask}, {"clipPath": "inset(0 0% 0 0%)"}
            else:
                enter, final = {"opacity": 0}, {"opacity": 1}
            selector = f"#{media_id}" + (
                f",#{media_id}-back" if shot.backdrop == "blur" and shot.fit == "contain" else ""
            )
            animations.append([selector, enter, final, previous.seconds, start, "none"])

    base_track = len(timeline.shots) * 3
    for index, overlay in enumerate(timeline.overlays):
        track = base_track + index * 2
        start, end = overlay.from_sec, min(overlay.to_sec, total)
        name = f"overlay-{index}"
        filename, sound = await _picture(
            sources[overlay.asset],
            directory,
            name,
            offset=overlay.in_sec,
            duration=end - start,
            speed=1,
            fps=canvas.fps,
            has_audio=overlay.volume > 0,
            max_width=canvas.width,
            max_height=canvas.height,
        )
        css = (
            f"left:{overlay.x * 100}%;top:{overlay.y * 100}%;width:{overlay.width * 100}%;height:{overlay.height * 100}%;"
            f"opacity:{overlay.opacity};object-fit:{_FIT[overlay.fit]};z-index:{base_track + index}"
        )
        if sources[overlay.asset].image:
            html.append(
                f'<img id="{name}" class="clip" {_timing(start, end - start, track)} style="{css}" src="{filename}">'
            )
        else:
            html.append(video_tag(filename, css, name, start, end, track))
        if sound:
            html.append(sound_tag(f"{name}-audio", sound, start, end, track + 1, overlay.volume))

    base_track += len(timeline.overlays) * 2
    for index, cue in enumerate(timeline.captions):
        start, end = cue.from_sec, min(cue.to_sec, total)
        style = timeline.caption_style
        css = f"bottom:{style.bottom_ratio * 100}%;width:{style.max_width * 100}%;z-index:{base_track + index + 2}"
        font = font_names.get(style.style.font_url, "OpenBox")
        html.append(
            f'<div id="caption-{index}" class="clip caption" {_timing(start, end - start, base_track + index)} '
            f'style="{css}"><span style="{_css(style.style, font)}">{escape(cue.text)}</span></div>'
        )
        _motion(animations, f"#caption-{index} span", style.motion, start, end)

    base_track += len(timeline.captions)
    positions = {
        "left": "left:{x}%;text-align:left",
        "right": "right:{right}%;text-align:right",
        "center": "left:50%;transform:translateX(-50%);text-align:center",
    }
    for index, text in enumerate(timeline.texts):
        start, end = text.from_sec, min(text.to_sec, total)
        placement = positions[text.align].format(x=text.x * 100, right=(1 - text.x) * 100)
        css = f"top:{text.y * 100}%;max-width:{text.max_width * 100}%;z-index:{base_track + index + 3};{placement}"
        font = font_names.get(text.style.font_url, "OpenBox")
        html.append(
            f'<div id="title-{index}" class="clip title" {_timing(start, end - start, base_track + index)} '
            f'style="{css}"><span style="{_css(text.style, font)}">{escape(text.text)}</span></div>'
        )
        _motion(animations, f"#title-{index} span", text.motion, start, end)

    base_track += len(timeline.texts)
    for index, item in enumerate(timeline.audio):
        start, end = item.from_sec, min(item.to_sec or total, total)
        filename = await _audio(
            sources[item.asset or f"voice:{index}"], directory, f"audio-{index}", item, end - start, timeline
        )
        html.append(sound_tag(f"audio-{index}", filename, start, end, base_track + index, 1))

    styles = """
*{box-sizing:border-box}
html,body{margin:0;background:#08090b;overflow:hidden}
#openbox{position:relative;overflow:hidden;background:#08090b}
img,video{position:absolute;inset:0;width:100%;height:100%}
.caption,.title{position:absolute;line-height:1.27;font-weight:700;white-space:pre-wrap;overflow-wrap:anywhere}
.caption{text-align:center;left:50%;transform:translateX(-50%)}
.caption span,.title span{display:inline-block}
"""
    animation_data = json.dumps(animations, separators=(",", ":")).replace("<", "\\u003c")
    markup = "\n".join(html)
    (directory / "index.html").write_text(
        f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>OpenBox composition</title>
<script src="assets/gsap.min.js"></script><style>{styles}{"".join(font_faces)}</style></head><body>
<div id="openbox" data-composition-id="openbox" data-start="0" data-duration="{_seconds(total)}"
data-width="{canvas.width}" data-height="{canvas.height}" data-fps="{canvas.fps}"
style="width:{canvas.width}px;height:{canvas.height}px">
{markup}
</div><script>
const timeline = gsap.timeline({{paused:true}});
for (const [selector, initial, final, duration, start, ease] of {animation_data}) {{
  timeline.fromTo(selector, initial, {{...final, duration, ease, immediateRender:false}}, start);
}}
timeline.to({{}}, {{duration:{_seconds(total)}}}, 0);
window.__timelines = window.__timelines || {{}};
window.__timelines["openbox"] = timeline;
</script></body></html>
""",
        encoding="utf-8",
    )
