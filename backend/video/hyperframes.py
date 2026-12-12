"""OpenBox renderer adapter for the existing authenticated HyperFrames SSH queue."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import unquote, urlsplit
from weakref import WeakValueDictionary

from core.config import get_config
from core.oss import OssError
from video.hyperframes_compiler import HyperFramesError, Source, build_project, inspect, run_process, validate
from video.timeline import Timeline

ENGINE = "hyperframes"
_IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_FONT = {".ttf", ".otf", ".woff", ".woff2", ".ttc"}
_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
_WORKSPACE = Path(__file__).resolve().parents[2].parent


def enabled() -> bool:
    return get_config().video_compose.provider == ENGINE


async def enabled_for(session_id: str | None) -> bool:
    config = get_config().video_compose
    override = config.footage_provider
    if override is None or override == config.provider:
        return enabled()
    from billing.footage import is_footage_session

    return override == ENGINE if await is_footage_session(session_id) else enabled()


@dataclass
class RenderPlan:
    edit: Timeline
    duration_sec: float
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RenderState:
    job_id: str
    status: str
    raw_status: str
    media_url: str | None = None
    duration_sec: float | None = None
    code: str | None = None
    message: str | None = None


def compile_plan(timeline: Timeline) -> RenderPlan:
    duration = validate(timeline)
    warnings = []
    if timeline.shots[-1].transition_out:
        warnings.append("The last shot has no following shot for its transition.")
    if any(shot.transition_out and shot.transition_out.type == "perlin" for shot in timeline.shots[:-1]):
        warnings.append("HyperFrames renders the Perlin transition as a crossfade.")
    text_styles = [timeline.caption_style.style, *(text.style for text in timeline.texts)]
    if any(style.color_style for style in text_styles):
        warnings.append("HyperFrames renders styled text using its specified fill and outline colors.")
    return RenderPlan(timeline, duration, warnings)


def _oss_key(reference: str, oss) -> str:
    url = urlsplit(reference)
    if url.scheme not in {"https", "oss"} or url.netloc != (oss.bucket if url.scheme == "oss" else oss.host):
        raise HyperFramesError("HyperFrames media must come from the configured asset bucket.")
    key = unquote(url.path.lstrip("/"))
    if not key or any(part in {".", ".."} for part in key.split("/")):
        raise HyperFramesError("Invalid HyperFrames asset reference.")
    return key


async def _download(oss, key: str, path: Path) -> None:
    limit = get_config().video_generation.max_provider_output_bytes
    size = 0
    try:
        async with asyncio.timeout(180):
            with path.open("wb") as stream:
                async for chunk in oss.get_object_chunks(key):
                    size += len(chunk)
                    if size > limit:
                        raise HyperFramesError("A render input exceeds the media size limit.")
                    stream.write(chunk)
    except HyperFramesError:
        raise
    except (OSError, RuntimeError, TimeoutError, OssError) as exc:
        raise HyperFramesError("A render input could not be downloaded.") from exc
    if size == 0:
        raise HyperFramesError("A render input is empty.")


async def probe_object(oss, key: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="openbox-probe-") as temp:
        path = Path(temp) / "input"
        await _download(oss, key, path)
        info = await inspect(path)
    if not info["duration_sec"] or not info["width"]:
        raise HyperFramesError("FFprobe could not determine the video duration.")
    return info


async def resolve_open_shots(timeline: Timeline, oss) -> Timeline:
    shots = []
    lengths = {}
    for shot in timeline.shots:
        if shot.duration_sec is None:
            if shot.asset not in lengths:
                lengths[shot.asset] = (await probe_object(oss, _oss_key(shot.asset, oss)))["duration_sec"]
            length = lengths[shot.asset] - shot.in_sec
            if length <= 0:
                raise HyperFramesError("A shot begins after the source video ends.")
            shot = shot.model_copy(update={"duration_sec": length})
        shots.append(shot)
    return timeline.model_copy(update={"shots": shots})


def _queue_script() -> Path:
    configured = get_config().video_compose.hyperframes_queue_script
    queue = (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".codex/skills/hy-render/scripts/ssh_queue.py"
    )
    if not queue.is_file():
        raise HyperFramesError("Configure the HyperFrames SSH queue script on the backend.")
    return queue


def _project_assets() -> tuple[Path, Path | None]:
    cfg = get_config().video_compose
    gsap = (
        Path(cfg.hyperframes_gsap_file).expanduser()
        if cfg.hyperframes_gsap_file
        else (_WORKSPACE / "hyperframes/node_modules/gsap/dist/gsap.min.js")
    )
    font = Path(cfg.hyperframes_font_file).expanduser() if cfg.hyperframes_font_file else None
    if not gsap.is_file():
        raise HyperFramesError("Configure the HyperFrames GSAP file on the backend.")
    if font and (not font.is_file() or font.suffix.lower() not in _FONT):
        raise HyperFramesError("Configure a readable OpenBox rendering font.")
    return gsap, font


async def _queue(*parts: str, timeout: float = 25) -> str:
    cfg = get_config().video_compose
    script = _queue_script()
    command = [sys.executable, str(script)]
    if cfg.hyperframes_ssh_config:
        command += ["--config", cfg.hyperframes_ssh_config]
    if cfg.hyperframes_control_path:
        command += ["--control-path", cfg.hyperframes_control_path]
    result = await run_process([*command, *parts], timeout=timeout, label="HyperFrames SSH queue")
    return result.decode().strip()


async def _lookup(project_name: str) -> str | None:
    records = json.loads(await _queue("status"))
    for item in reversed(records):
        if item.get("project") == project_name and item.get("state") in {"queued", "running", "done"}:
            return item["id"]
    return None


async def _collect(
    plan: RenderPlan,
    oss,
    directory: Path,
    *,
    user: str,
    voice_sources: dict[int, str],
) -> tuple[dict[str, Source], dict[str, Path]]:
    sources = {}
    fonts = {}
    visuals = {shot.asset for shot in (*plan.edit.shots, *plan.edit.overlays)}
    requests = {ref: _oss_key(ref, oss) for ref in visuals}
    for index, clip in enumerate(plan.edit.audio):
        if clip.asset:
            requests[clip.asset] = _oss_key(clip.asset, oss)
        elif clip.voiceover:
            key = voice_sources.get(index)
            if not key or not key.startswith(f"assets/{user}/"):
                raise HyperFramesError("The narration audio must be prepared before rendering.")
            requests[f"voice:{index}"] = key
    for index, (ref, key) in enumerate(requests.items()):
        suffix = Path(key).suffix.lower()
        filename = directory / f"input-{index}{suffix if re.fullmatch(r'\.[a-z0-9]{1,10}', suffix) else ''}"
        await _download(oss, key, filename)
        meta = await inspect(filename)
        image = suffix in _IMAGE and ref in visuals
        if ref in visuals and (not meta["width"] or (not image and not meta["duration_sec"])):
            raise HyperFramesError("A visual input does not contain a readable image or video.")
        if ref not in visuals and not meta["has_audio"]:
            raise HyperFramesError("An audio input does not contain an audio track.")
        sources[ref] = Source(filename, meta, image)
    styles = [plan.edit.caption_style.style, *(text.style for text in plan.edit.texts)]
    for style in styles:
        url = style.font_url
        if url and url not in fonts:
            key = _oss_key(url, oss)
            suffix = Path(key).suffix.lower()
            if suffix not in _FONT or not key.startswith(f"assets/{user}/"):
                raise HyperFramesError("A custom font must be an owned font asset.")
            path = directory / f"custom-font-{len(fonts)}{suffix}"
            await _download(oss, key, path)
            fonts[url] = path
    return sources, fonts


async def submit(
    plan: RenderPlan,
    *,
    key: str,
    oss,
    user: str,
    voice_sources: dict[int, str] | None = None,
) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", key):
        raise HyperFramesError("Invalid OpenBox render key.")
    gsap, font = _project_assets()
    project_name = f"openbox-{key}"
    lock = _locks.setdefault(project_name, asyncio.Lock())
    async with lock:
        existing = await _lookup(project_name)
        if existing:
            return existing
        with tempfile.TemporaryDirectory(prefix="openbox-hyperframes-") as tmp:
            work = Path(tmp)
            project = work / project_name
            sources, fonts = await _collect(plan, oss, work, user=user, voice_sources=voice_sources or {})
            await build_project(plan.edit, project, sources, gsap_file=gsap, font_file=font, fonts=fonts)
            try:
                job = await _queue("submit", str(project), timeout=240)
            except (HyperFramesError, TimeoutError):
                job = await _lookup(project_name)
                if not job:
                    raise
    if not re.fullmatch(r"[a-f0-9]{16}", job):
        raise HyperFramesError("HyperFrames returned an invalid job ID.")
    return job


async def status(job_id: str, *, oss, output_key: str, canvas, duration_sec: float) -> RenderState:
    remote = json.loads(await _queue("status", job_id))
    current = remote.get("state")
    if remote.get("id") != job_id or current not in {"queued", "running", "failed", "done"}:
        raise HyperFramesError("HyperFrames returned an invalid render status.")
    if current == "failed":
        return RenderState(
            job_id,
            "failed",
            current,
            code="RenderFailed",
            message="HyperFrames could not render the submitted project.",
        )
    if current != "done":
        return RenderState(job_id, "in_progress", current)

    lock = _locks.setdefault(f"publish-{job_id}", asyncio.Lock())
    async with lock:
        if not await oss.head_object_info(output_key):
            with tempfile.TemporaryDirectory(prefix="openbox-rendered-") as tmp:
                path = Path(tmp) / "output.mp4"
                await _queue("fetch", job_id, "-o", str(path), timeout=180)
                if path.stat().st_size > get_config().video_generation.max_provider_output_bytes:
                    return RenderState(
                        job_id,
                        "failed",
                        "invalid_output",
                        code="MediaTooLarge",
                        message="HyperFrames exceeded the output size limit.",
                    )
                info = await inspect(path)
                actual = info["duration_sec"]
                if (
                    not actual
                    or abs(actual - duration_sec) > max(0.12, 2 / canvas.fps)
                    or (info["width"], info["height"]) != (canvas.width, canvas.height)
                    or info["codec"] != "h264"
                ):
                    return RenderState(
                        job_id,
                        "failed",
                        "invalid_output",
                        code="InvalidOutput",
                        message="HyperFrames returned a video that does not match the timeline.",
                    )
                await oss.put_object_file(output_key, path, content_type="video/mp4", forbid_overwrite=True)
                duration_sec = actual
    return RenderState(job_id, "completed", current, duration_sec=duration_sec)
