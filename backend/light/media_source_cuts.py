"""Read hard cuts from the selected export, including edits inside flattened clips."""
import asyncio
from bisect import bisect_left, bisect_right
from contextlib import suppress
from statistics import median
from urllib.parse import unquote, urlsplit

from sqlalchemy import select
from redis.exceptions import RedisError

from cache import get_cache
from core.oss import OssNotConfigured, get_oss
from db.models.file_asset import FileAsset
from db.models.video_job import VideoJob
from light.mode import LightError
from video.timeline import Timeline

_decoders = asyncio.Semaphore(2)


def _ordered(spans):
    return (all(a < b for a, b in spans)
            and all(a[0] < b[0] and a[1] < b[1] for a, b in zip(spans, spans[1:])))


async def scan(url):
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-rw_timeout", "12000000",
        "-threads", "2", "-filter_threads", "1", "-i", url, "-map", "0:v:0", "-an",
        "-vf", "setpts=PTS-STARTPTS,scale=320:-2,format=yuv420p,scdet,metadata=mode=print:file=-",
        "-f", "null", "-", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    frames = []
    try:
        async with asyncio.timeout(150):
            async for line in proc.stdout:
                if line.startswith(b"frame:"):
                    time = float(line.split(b"pts_time:", 1)[1])
                elif line.startswith(b"lavfi.scd.mafd="):
                    difference = float(line.split(b"=", 1)[1])
                elif line.startswith(b"lavfi.scd.score="):
                    frames.append((time, difference, float(line.split(b"=", 1)[1])))
            if await proc.wait() or not frames:
                raise ValueError("Cannot decode the selected video")
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.communicate()

    cuts = []
    for i, (time, _, score) in enumerate(frames):
        if i == 0 or score < 4:
            continue
        # A jump cut within one camera angle can score below a change of scene.
        # Compare it with movement on both sides, e.g. a continuous tracking shot.
        neighbors = frames[max(0, i - 3):i] + frames[i + 1:i + 4]
        if score >= 10 or score >= 3 * median(frame[1] for frame in neighbors):
            cuts.append(round(time, 4))
    return cuts


async def detect(asset):
    # The review card and its save can be handled by different workers.
    cache = get_cache()
    key = f"media-template:frame-cuts:v1:{asset.id}:{asset.oss_key}"
    async with _decoders:
        if cache is not None:
            with suppress(RedisError, OSError):
                cached = await cache.get(key)
                if isinstance(cached, list):
                    return cached
        cuts = await scan(get_oss().presign_get(asset.oss_key, 300, internal=True))
        if cache is not None:
            with suppress(RedisError, OSError):
                await cache.set(key, cuts, ttl=1800)
        return cuts


async def edit_spans(db, source, timeline):
    """Project nested edits through their actual source trims and playback speeds."""
    try:
        oss = get_oss()
    except OssNotConfigured:
        oss = None
    known = {}

    def object_key(ref):
        if oss is None:
            return None
        url = urlsplit(ref)
        if ((url.scheme == "oss" and url.netloc == getattr(oss, "bucket", None))
            or (url.scheme == "https" and url.netloc in (getattr(oss, "host", None),
                                                         getattr(oss, "internal_host", None)))):
            return unquote(url.path.lstrip("/"))
        return None

    async def expand(edit, lo, hi, path):
        pairs = [(shot, max(start, lo), min(end, hi), start)
                 for shot, (start, end) in zip(edit.shots, edit.shot_spans())
                 if end > lo and start < hi]
        keys = [object_key(shot.asset) for shot, *_ in pairs]
        missing = {k for k in keys if k and k not in known}
        if missing:
            known.update(dict.fromkeys(missing))
            query = (select(FileAsset.oss_key, VideoJob.request_data).join(VideoJob, VideoJob.output_asset_id == FileAsset.id)
                     .where(FileAsset.oss_key.in_(missing), FileAsset.user_id == source.user_id,
                            FileAsset.workspace_id == source.workspace_id, VideoJob.user_id == source.user_id,
                            VideoJob.session_id == FileAsset.session_id, VideoJob.kind.in_(("compose", "render")),
                            VideoJob.status == "completed").order_by(VideoJob.completed_at, VideoJob.id))
            for key, request in await db.execute(query):
                try:
                    child = Timeline.model_validate((request or {}).get("timeline"))
                except ValueError:
                    continue
                if child.duration_sec:
                    known[key] = child
        spans = []
        previous = None
        for key, (shot, start, end, at) in zip(keys, pairs):
            child = known.get(key)
            first = shot.in_sec + (start - at) * shot.speed
            last = shot.in_sec + (end - at) * shot.speed
            visible = [[start, end]]
            if child and key not in path and len(path) < 32 and last <= child.duration_sec + 0.05:
                nested = await expand(child, first, min(last, child.duration_sec), (*path, key))
                if nested:
                    projected = [[round(at + (a - shot.in_sec) / shot.speed, 4),
                                  round(at + (b - shot.in_sec) / shot.speed, 4)] for a, b in nested]
                    projected[0][0], projected[-1][1] = start, end
                    # A trim entirely inside a dissolve can leave simultaneous partial
                    # shots. Keep that composite intact if the edit cannot represent it.
                    if _ordered(projected):
                        visible = projected
            if (previous and shot.continues_picture(previous) and spans
                    and abs(spans[-1][1] - visible[0][0]) <= 0.0005):
                spans[-1][1] = visible[0][1]
                spans.extend(visible[1:])
            else:
                spans.extend(visible)
            previous = shot
            if len(spans) > 512:
                raise LightError("MEDIA_TEMPLATE_SOURCE_CUTS", "所选成片超过 512 个分镜。", 422)
        return spans

    spans = await expand(timeline, 0, timeline.duration_sec, ())
    return spans if _ordered(spans) else [list(span) for span in timeline.shot_spans()]


def split_spans(spans, cuts):
    """Keep edit-list trims and transition overlaps, splitting only their interiors."""
    spans = [list(span) for span in spans]
    for previous, current in zip(spans, spans[1:]):
        boundary = current[0]
        if previous[1] == boundary:
            candidates = cuts[bisect_left(cuts, boundary - 0.05):bisect_right(cuts, boundary + 0.05)]
            if candidates:
                nearest = min(candidates, key=lambda t: abs(t - boundary))
                if previous[0] < nearest < current[1]:
                    previous[1] = current[0] = nearest
    result = []
    for i, (start, end) in enumerate(spans):
        left = max(start, spans[i - 1][1]) if i else start
        right = min(end, spans[i + 1][0]) if i + 1 < len(spans) else end
        # Declared edit points may fall between two encoded frames.
        first = bisect_right(cuts, left + 0.05 if i else left)
        last = bisect_left(cuts, right - 0.05 if i + 1 < len(spans) else right)
        inner = cuts[first:last]
        boundaries = [start, *inner, end]
        result.extend([a, b] for a, b in zip(boundaries, boundaries[1:]))
    return result
