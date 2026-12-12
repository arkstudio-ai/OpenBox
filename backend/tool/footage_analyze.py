"""你拍我剪: read a batch of the owner's phone clips without a desktop (F1–F3).

For each clip: the media facts (``video/media_probe``), frames sampled at even
times through OSS's own ``video/snapshot`` processing on a signed GET (no
ffmpeg; HEVC/mov and rotated clips work, measured 2026-11-02), the spoken words
with timings from the ASR engine reading the video URL directly, and one vision
call that turns the timed frames into usable segments. Clips run in parallel.

The result also lists the music library (``video/bgm_library``) by tag, so
the plan can name a track without another call.

Billing is one line for the whole batch — 素材分析, 1 credit per started minute
of footage (billing/footage.py) — charged when the analysis completes, before
the plan card, and idempotent on the batch: the same clips analysed twice in a
conversation are charged once. Vision and ASR tokens are inside that price.

Speed: a clip uploaded on a 你拍我剪 page is read as soon as its upload
completes (:func:`prepare_in_background`, from ``/api/assets/{id}/complete``),
so by the time the agent asks, the work is done or under way; the result is
kept on ``file_assets.meta["reading"]``. Within a clip, speech and picture are
read at the same time.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from typing import Any

from pydantic import BaseModel, Field, model_validator

from core.log import create_logger
from tool.tool import ToolContext, ToolResult, define_tool
from video.vision_contract import request_options, selected_model

log = create_logger("tool.footage_analyze")

MAX_CLIPS = 10
#: Bump when what a clip reading contains changes, so old cached readings are redone.
READING_VERSION = 4   # Source speech language is detected instead of assumed.
_readings: dict[tuple[str, str], asyncio.Task] = {}
MAX_TOTAL_SECONDS = 5 * 60
MAX_CLIP_SECONDS = 3 * 60
#: 480 px, not 360: a sign or a price tag has to be readable in the frame for the
#: reading to copy its characters (2026-11-05); the frames are still small images.
FRAME_WIDTH = 480
#: Three days (an hour until 2026-11-21): the frame links end up in the trajectory of the turn, and the
#: people debugging it open them long after the reading itself is done.
SNAPSHOT_LINK_SECONDS = 3 * 24 * 3600
#: A picture reading normally answers in 10–25 s, but now and then one call hangs for
#: minutes (2026-11-02: 3 min 7 s on one clip of five, with no error). So it is asked a
#: second time after HEDGE_SECONDS and the first good answer wins; an attempt is given
#: up after ATTEMPT_SECONDS.
HEDGE_SECONDS = 20
ATTEMPT_SECONDS = 45

PROMPT = """你在帮一家小店老板剪片。下面是他用手机拍的一段素材的截帧，每张标了它在素材里的秒数。
素材时长 {duration} 秒，{orientation}；{speech}（人声内容另行转写，这里只看画面。）

请按画面把这段素材切成可用的片段，并挑出最精彩的瞬间。严格只输出 JSON，不要任何解释：
{{"subject": "这段主要拍的是什么（≤15字）",
  "segments": [{{"from_sec": 0.0, "to_sec": 2.5, "shot": "画面里正在发生什么（≤20字，写动作和对象，不写形容词）", "kind": "门头|环境|产品特写|服务过程|制作过程|成果展示|前后对比|人物|人群反应|口播|价格|其他", "quality": "好|晃|暗|糊|遮挡", "usable": true, "camera": "静止|手持微晃|横移|推近|拉远|环绕|跟拍", "faces": false}}],
  "texts": [{{"text": "画面上能一字不差认出来的字，原样抄", "where": "对白字幕|门头招牌|价签|菜单|海报|屏幕|包装|其他", "at_sec": 4.0}}],
  "people": {{"count": "0|1|2-3|多", "roles": ["店员|顾客|老板对镜头说话|路人"]}},
  "beats": [{{"at_sec": 4.0, "what": "这一瞬间发生了什么（≤15字）", "why": "为什么抓人：解压|反差|冲击|有食欲|有笑点|关键动作|成果亮相"}}],
  "hook": "最适合当成片第一眼的画面（≤15字），没有就留空",
  "best": {{"from_sec": 0.0, "to_sec": 3.0, "why": "最适合放进成片的一段（≤20字）"}}}}

要求：片段首尾相接覆盖整段素材，按动作或镜头的变化来切，每段 1.5–5 秒，一段只写一件事；from_sec/to_sec 用截帧的秒数估计；
晃、暗、糊、遮挡的片段 usable=false；beats 给 1–3 个，没有就给空数组；不要编造截帧里看不到的东西。
camera 写这一段镜头本身怎么动（画面里的人动不算）；faces 只在有清楚可辨的人脸特写时为 true；
texts 原样抄录各时间点读得清的字，包括画面底部已烧入的对白字幕和有变化的广告标题；读不清的字形在对应片段的 shot 中说明。"""


class FootageFrame(BaseModel):
    asset_id: str = Field(min_length=1, max_length=64)
    at_sec: float = Field(ge=0, le=MAX_CLIP_SECONDS, allow_inf_nan=False)


class FootageAnalyzeArgs(BaseModel):
    #: The owner's uploaded clips, in the order they were shot or sent.
    asset_ids: list[str] | None = Field(default=None, min_length=1, max_length=MAX_CLIPS)
    #: Transcribe clips that have sound (default true).
    transcribe: bool = True
    word_times: bool = Field(default=False, description="Include available word timings for subtitle alignment in the same clip analysis.")
    #: Instead of analyzing a batch, save exact source frames as image assets.
    frames: list[FootageFrame] | None = Field(default=None, min_length=1, max_length=MAX_CLIPS)

    @model_validator(mode="after")
    def _operation(self):
        if (self.asset_ids is None) == (self.frames is None):
            raise ValueError("provide either asset_ids for analysis or frames for exact capture")
        return self


class FootageRefusal(Exception):
    public_message = True


def _frame_times(duration: float) -> list[float]:
    """About one frame every 1.5 s, 6–16 frames, never on the very first or last frame.

    Five frames (one every 3 s) read what a clip was about but not when the
    action happened: segments came out as 5-second blocks and the cut felt
    mechanical (2026-11-04 feedback). Twice the density lets the reading place
    a beat to within about a second; the images are small (360 px), so the
    call stays well inside the per-minute price.
    """
    count = max(6, min(16, math.ceil(duration / 1.5)))
    step = duration / count
    return [round(step * (i + 0.5), 2) for i in range(count)]


def snapshot_url(oss, key: str, at_sec: float, *, width: int = FRAME_WIDTH, exact: bool = False,
                 expires_sec: int = SNAPSHOT_LINK_SECONDS) -> str:
    """A signed GET that returns one JPEG frame of the video at ``at_sec`` (OSS video/snapshot)."""
    mode = "" if exact else ",m_fast"
    process = f"video/snapshot,t_{int(at_sec * 1000)},f_jpg,w_{width}{mode},ar_auto"
    return oss._presign("GET", key, expires_sec, subresource={"x-oss-process": process})


async def _vision(frames: list[tuple[float, str]], *, duration: float, orientation: str, speech: str, model: str) -> dict:
    """One vision call over the timed frames; its tokens are inside the per-minute price."""
    import litellm

    from agent.llm import _get_provider_kwargs
    from question.runtime import assert_current

    await assert_current("request")
    content: list[dict[str, Any]] = [{"type": "text", "text": PROMPT.format(
        duration=round(duration, 1), orientation=orientation, speech=speech)}]
    for at_sec, url in frames:
        content.append({"type": "text", "text": f"第 {at_sec:g} 秒："})
        content.append({"type": "image_url", "image_url": {"url": url}})

    async def attempt() -> dict:
        # A thinking model spends part of the budget before it writes; 4000 keeps the JSON whole.
        response = await asyncio.wait_for(litellm.acompletion(
            model=model, messages=[{"role": "user", "content": content}], temperature=0.2,
            max_tokens=4000, timeout=ATTEMPT_SECONDS,
            **request_options(model, None, _get_provider_kwargs(model))), ATTEMPT_SECONDS)
        return parse_picture(response.choices[0].message.content or "")

    return await first_answer(attempt, hedge_after=HEDGE_SECONDS)


async def first_answer(attempt, *, hedge_after: float, tries: int = 2) -> dict:
    """Run ``attempt``; when it fails, or has not answered after ``hedge_after`` seconds,
    run it again alongside, up to ``tries`` in all. The first good answer wins and the
    rest are cancelled; when every try fails the last error is reported, not guessed."""
    pending: set[asyncio.Task] = {asyncio.create_task(attempt())}
    launched, last_error = 1, None
    try:
        while pending:
            done, pending = await asyncio.wait(pending, timeout=hedge_after if launched < tries else None,
                                               return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task.exception() is None:
                    return task.result()
                last_error = task.exception()
                log.info("footage picture reading attempt failed: %s: %s", type(last_error).__name__, last_error)
            if launched < tries and (not done or not pending):
                pending.add(asyncio.create_task(attempt()))
                launched += 1
    finally:
        for task in pending:
            task.cancel()
    raise FootageRefusal(f"the picture reading returned no usable result: {last_error}")


def parse_picture(text: str) -> dict:
    """The JSON object in a model reply: fences, prose around it and trailing commas tolerated."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in the reply")
    body = text[start:end + 1]
    for candidate in (body, re.sub(r",\s*([}\]])", r"\1", body)):
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise ValueError("the JSON object in the reply does not parse")


async def read_clip(row, meta: dict, oss, *, transcribe: bool, model: str) -> dict:
    """Speech and picture of one clip, read at the same time; cached on its meta."""
    from tool.video_production import _configured_transcription_target, _provider_transcribe

    duration = float(meta["duration_sec"])
    orientation = {"portrait": "竖拍", "landscape": "横拍（成片会居中裁成竖屏）", "square": "方形"}.get(
        meta.get("orientation") or "", "方向未知")

    async def speech() -> dict[str, Any]:
        if not (transcribe and meta.get("has_audio")):
            return {}
        try:
            return await _provider_transcribe(_configured_transcription_target(),
                                              oss.presign_get(row.oss_key, expires_sec=SNAPSHOT_LINK_SECONDS), "auto")
        except Exception as exc:  # silence or noise is not a failure: the picture still counts
            log.info("footage %s: no transcript (%s)", row.id, type(exc).__name__)
            return {"error": str(exc)[:120]}

    async def picture() -> dict[str, Any]:
        frames = [(at, snapshot_url(oss, row.oss_key, at)) for at in _frame_times(duration)]
        try:
            return await _vision(frames, duration=duration, orientation=orientation, model=model,
                                 speech="有声音" if meta.get("has_audio") else "没有声音")
        except Exception as exc:
            log.warning("footage %s: picture reading failed: %s", row.id, type(exc).__name__)
            return {"subject": "", "segments": [], "error": "画面没读出来"}

    heard, seen = await asyncio.gather(speech(), picture())
    reading = {
        "v": READING_VERSION, "model": model, "transcript": str(heard.get("text") or "").strip() or None,
        "sentences": heard.get("sentences") or [], "words": heard.get("words") or [], "subject": seen.get("subject"),
        "speech_checked": meta.get("has_audio") is False or (transcribe and meta.get("has_audio") is True and not heard.get("error")),
        "segments": seen.get("segments") or [], "best": seen.get("best"),
        "beats": [b for b in (seen.get("beats") or []) if isinstance(b, dict)][:3],
        "hook": str(seen.get("hook") or "").strip() or None,
        "texts": [t for t in (seen.get("texts") or []) if isinstance(t, dict) and str(t.get("text") or "").strip()][:8],
        "people": seen.get("people") if isinstance(seen.get("people"), dict) else {},
        **({"note": seen["error"]} if seen.get("error") else {}),
    }
    if not seen.get("error"):
        from db.base import get_db_session
        from db.models.file_asset import FileAsset
        async with get_db_session() as db:
            fresh = await db.get(FileAsset, row.id)
            if fresh is not None:
                fresh.meta = {**(fresh.meta or meta), "reading": reading}
    return reading


async def _prepare(asset_id: str, user_id: str, model: str) -> dict | None:
    from core.oss import get_oss
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from video.media_probe import ensure_meta

    meta = await ensure_meta(asset_id, user_id=user_id)
    if not meta or not meta.get("duration_sec") or float(meta["duration_sec"]) > MAX_CLIP_SECONDS:
        return None
    async with get_db_session() as db:
        row = await db.get(FileAsset, asset_id)
    if row is None:
        return None
    return await read_clip(row, meta, get_oss(), transcribe=True, model=model)


def prepare_in_background(asset_id: str, user_id: str, model_id: str | None = None) -> None:
    """Upload hook on a 你拍我剪 page: read the clip now, while the owner uploads the rest."""
    model = selected_model(model_id)
    from agent.vision import supports_vision
    if not supports_vision(model):
        return
    key = (asset_id, model)
    if key in _readings and not _readings[key].done():
        return
    task = asyncio.create_task(_prepare(asset_id, user_id, model))
    _readings[key] = task
    task.add_done_callback(lambda done: _readings.pop(key, None) if _readings.get(key) is done else None)


def matches_reading(reading, model: str) -> bool:
    return isinstance(reading, dict) and reading.get("v") == READING_VERSION and reading.get("model") == model


async def _one(index: int, asset_id: str, ctx: ToolContext, oss, transcribe: bool, word_times: bool = False,
               *, precise_duration: bool = False) -> dict:
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from video.media_probe import ensure_meta

    async with get_db_session() as db:
        row = await db.get(FileAsset, asset_id)
    if row is None or row.user_id != ctx.user_id or row.is_deleted or row.status != "ready":
        raise FootageRefusal(f"clip {index + 1} ({asset_id}) is not a ready upload of yours")
    if not str(row.mime or "").startswith("video/"):
        raise FootageRefusal(f"clip {index + 1} is {row.mime}; only videos can be cut")
    model = selected_model(ctx.model_id)
    pending = _readings.get((asset_id, model))
    if pending is not None:
        # Read on upload and still running here: wait for it rather than paying twice.
        try:
            await asyncio.shield(pending)
        except Exception:
            pass
        async with get_db_session() as db:
            row = await db.get(FileAsset, asset_id)
    meta = await ensure_meta(asset_id, user_id=ctx.user_id)
    if not meta or not meta.get("duration_sec"):
        raise FootageRefusal(f"clip {index + 1}: the video could not be read")
    duration = float(meta["duration_sec"])
    if duration > MAX_CLIP_SECONDS:
        raise FootageRefusal(f"clip {index + 1} is {duration:.0f}s; one clip may be at most {MAX_CLIP_SECONDS}s")
    reading = (row.meta or {}).get("reading") if isinstance(row.meta, dict) else None
    if (not matches_reading(reading, model)
            or (transcribe and meta.get("has_audio") and not reading.get("speech_checked"))):
        reading = await read_clip(row, meta, oss, transcribe=transcribe, model=model)
    return {
        "clip": index + 1, "asset_id": asset_id, "name": row.name,
        "duration_sec": round(duration, 3 if precise_duration else 2), "orientation": meta.get("orientation"),
        "width": meta.get("width"), "height": meta.get("height"), "codec": meta.get("codec"),
        "has_audio": bool(meta.get("has_audio")), "speech_checked": reading.get("speech_checked", False),
        "transcript": reading.get("transcript"), "sentences": reading.get("sentences") or [],
        **({"words": reading.get("words") or []} if word_times and transcribe else {}),
        "subject": reading.get("subject"), "segments": reading.get("segments") or [],
        "best": reading.get("best"), "beats": reading.get("beats") or [], "hook": reading.get("hook"),
        "texts": reading.get("texts") or [], "people": reading.get("people") or {},
        **({"note": reading["note"]} if reading.get("note") else {}),
    }


async def execute(args: FootageAnalyzeArgs, ctx: ToolContext) -> ToolResult:
    if args.frames is not None:
        return await _capture_frames(args.frames, ctx)
    from agent.vision import supports_vision
    if not supports_vision(selected_model(ctx.model_id)):
        return ToolResult(title="Vision unavailable",
                          output="当前聊天模型不支持读图，请切换支持图片输入的聊天模型后再试。",
                          metadata={"status": "failed", "error": "CHAT_MODEL_VISION_REQUIRED"})
    # A guided Light page shows its example card before the clips are read and charged (light/example_gate.py).
    from light import example_gate
    held = await example_gate.before(ctx, tool="footage_analyze")
    if held is not None:
        return held
    from billing.footage import quote_analysis, settle_analysis
    from core.oss import OssNotConfigured, get_oss
    from video import shot_review

    ids = list(dict.fromkeys(args.asset_ids or ()))
    reserved = await shot_review.reserved_assets(ctx, ids)
    covered = await shot_review.owned(ctx, assets=list(reserved)) if reserved else {}
    try:
        oss = get_oss() if len(reserved) < len(ids) else None
    except OssNotConfigured:
        return ToolResult(title="Footage analysis unavailable", output="The asset bucket is not configured.")
    await ctx.update_output(f"Reading {len(ids)} clip(s)…")
    options = {"word_times": True} if args.word_times else {}
    if any(row.state in shot_review.PENDING for row in covered.values()):
        deadline = asyncio.get_running_loop().time() + shot_review.LEASE.total_seconds()
        while any(row.state in shot_review.PENDING for row in covered.values()) and asyncio.get_running_loop().time() < deadline:
            await ctx.assert_run_current()
            if ctx.abort.is_set():
                raise asyncio.CancelledError()
            await asyncio.sleep(2)
            refreshed = await shot_review.owned(ctx, assets=list(covered))
            if set(refreshed) != set(covered):
                return ToolResult(title="Footage no longer available", output="Recheck the selected assets.", metadata={"error": True})
            covered = refreshed

    async def clip_at(index, asset_id):
        if asset_id not in reserved:
            return await _one(index, asset_id, ctx, oss, args.transcribe, **options)
        if asset_id not in covered:
            raise FootageRefusal(f"Use video_generate await_ready with job {reserved[asset_id]} for its background review.")
        row = covered[asset_id]
        if row.state != "ready":
            raise FootageRefusal((row.report or {}).get("error") or "This shot is being reviewed in the background.")
        clip = {**row.report, "clip": index + 1}
        if not (args.word_times and args.transcribe):
            clip.pop("words", None)
        return clip

    results = await asyncio.gather(*(clip_at(i, asset_id) for i, asset_id in enumerate(ids)), return_exceptions=True)
    clips: list[dict] = []
    refused: list[str] = []
    for result in results:
        if isinstance(result, FootageRefusal):
            refused.append(str(result))
        elif isinstance(result, BaseException):
            from question.runtime import RunRevoked
            if isinstance(result, RunRevoked):
                raise result
            refused.append(f"{type(result).__name__}")
        else:
            clips.append(result)
    if not clips:
        return ToolResult(title="Footage analysis refused", output="\n".join(refused) or "no readable clips",
                          metadata={"error": True})
    total = sum(clip["duration_sec"] for clip in clips)
    if total > MAX_TOTAL_SECONDS:
        return ToolResult(title="Footage analysis refused",
                          output=f"the clips add up to {total:.0f}s; the limit is {MAX_TOTAL_SECONDS}s of footage per cut",
                          metadata={"error": True})

    ordinary = [clip for clip in clips if clip["asset_id"] not in reserved]
    charged = "0"
    if ordinary:
        from billing.denomination import present_tool_credits

        batch = hashlib.sha256("|".join(sorted(c["asset_id"] for c in ordinary)).encode()).hexdigest()[:16]
        seconds = sum(clip["duration_sec"] for clip in ordinary)
        usage_key = f"footage_analyze:{ctx.session_id}:{batch}"
        credits = await settle_analysis(key=usage_key, workspace_id=ctx.workspace_id,
                                        user_id=ctx.user_id, session_id=ctx.session_id, total_seconds=seconds,
                                        clips=len(ordinary))
        charged = await present_tool_credits(credits if credits is not None else quote_analysis(seconds).credits,
                                            ctx.session_id, usage_key=usage_key)
    lines = [
        f"clips={len(clips)} total_footage_sec={total:.1f} analysis_credits={charged}",
        ("Production shots reuse their background review; analysis_credits covers only other clips in this call."
         if covered else "On the plan card report the included footage analysis fee: 已含素材分析费 N 积分。"),
        *(f"refused: {item}" for item in refused),
        "clips_json=" + json.dumps(clips, ensure_ascii=False),
    ]
    from video import hyperframes
    from video.bgm_library import catalogue, tracks

    music = "" if await hyperframes.enabled_for(ctx.session_id) else catalogue(await tracks())
    if music:
        lines.append("music (name, length, library_id for audio[]; pick by type as the skill says):\n" + music)
    return ToolResult(title=f"素材分析 · {len(clips)} 段 · {total:.0f} 秒", output="\n".join(lines),
                      metadata={"clips": clips, "total_footage_sec": round(total, 2),
                                "analysis_credits": charged,
                                "refused": refused})


async def _capture_frames(frames: list[FootageFrame], ctx: ToolContext) -> ToolResult:
    """Make camera frames available to the image and video tools without a desktop transfer."""
    import httpx

    from assets.service import owned_ready_query
    from core.oss import OssNotConfigured, get_oss
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from light.remake import _reference_asset
    from models.message import FilePart, FileRelation
    from session.session import save_part
    from video.media_probe import ensure_meta

    try:
        oss = get_oss()
    except OssNotConfigured:
        return ToolResult(title="Frame capture unavailable", output="The asset bucket is not configured.")
    ids = {frame.asset_id for frame in frames}
    async with get_db_session() as db:
        sources = {row.id: row for row in (await db.scalars(
            owned_ready_query(ctx.user_id, ctx.workspace_id).where(FileAsset.id.in_(ids))
        )).all()}

    unique_frames = dict.fromkeys((frame.asset_id, round(frame.at_sec * 1000)) for frame in frames)

    video_ids = [key for key, row in sources.items() if row.mime.startswith("video/")]
    probed = await asyncio.gather(*(ensure_meta(key, user_id=ctx.user_id) for key in video_ids))
    metadata = dict(zip(video_ids, probed, strict=True))

    async def capture(client, source_id, milliseconds):
        source = sources.get(source_id)
        at = milliseconds / 1000
        info = {"source_id": source_id, "at_sec": at}
        if source is None or not source.mime.startswith("video/"):
            return {**info, "error": "Choose a ready video asset in this workspace."}
        meta = metadata.get(source_id) or {}
        duration = meta.get("duration_sec")
        if not duration:
            return {**info, "error": "Video duration is temporarily unavailable. Retry this same timestamp."}
        if at >= duration:
            return {**info, "error": "Choose a timestamp inside the source video."}
        width = min(meta.get("width") or 720, 1080)
        try:
            response = await client.get(snapshot_url(oss, source.oss_key, at, width=width, exact=True))
            response.raise_for_status()
        except httpx.HTTPError:
            return {**info, "error": "The source frame could not be decoded."}
        data = response.content
        if not response.headers.get("content-type", "").startswith("image/jpeg") or not 0 < len(data) <= 4_000_000:
            return {**info, "error": "The source did not return a usable JPEG frame."}
        name = f"footage-frame-{source_id}-{milliseconds}"
        asset_id = await _reference_asset(ctx, name, data)
        if ctx.message_id:
            await save_part(
                FilePart(session_id=ctx.session_id, message_id=ctx.message_id,
                         path=f"{name}.jpg", mime_type="image/jpeg", asset_id=asset_id,
                         oss_key=f"assets/{ctx.user_id}/{asset_id}/{name}.jpg", size=len(data),
                         transient=True, relation=FileRelation(
                             kind="inspection_image", role="evidence",
                             source_part_id=ctx.part_id or None,
                             label=f"{at:g}s · {source.name}",
                             metadata={"content_fingerprint": f"sha256:{hashlib.sha256(data).hexdigest()}"},
                         )),
                is_new=True, user_id=ctx.user_id, run_fence=ctx.run_fence,
            )
        return {**info, "asset_id": asset_id}

    await ctx.assert_run_current()
    async with httpx.AsyncClient(timeout=12) as client:
        result = await asyncio.gather(*(capture(client, source_id, milliseconds)
                                        for source_id, milliseconds in unique_frames))
    ready = sum("asset_id" in item for item in result)
    return ToolResult(
        title=f"实拍关键帧 · {ready} 张",
        output="frames_json=" + json.dumps(result, ensure_ascii=False) +
               "\nUse the returned image asset_id in image_gen input_images or video_generate frame inputs.",
        metadata={"frames": result, "error": not ready},
    )


FOOTAGE_ANALYZE_DESCRIPTION = """\
Read the owner's uploaded phone clips (你拍我剪) without a cloud desktop: for \
each clip its length, orientation (横拍 clips are centre-cropped to the 9:16 \
canvas), codec, whether it has sound, the spoken words with sentence timings, \
the usable segments with what each shows, its quality, how the camera moves and \
whether a face is in close-up, the words readable on screen (signs, price tags, \
menus) and who is in the picture. Pass every clip \
in one call (asset_ids, up to 10, at most 5 minutes in total). It charges the \
素材分析 fee once for the batch — 1 credit per started minute of footage — and \
the result says how much (analysis_credits=), which the plan card must show. \
Set word_times=true when individual spoken-word timings are needed for captions. \
Calling again with the same clips in this conversation is not charged again. \
Generated Light shots with a background review reuse their evidence, with minutes pooled per production. \
For an exact usable still, pass frames=[{asset_id, at_sec}] instead of asset_ids. \
Captures return owned JPEG asset IDs from the original footage, ready for editing or animation."""

footage_analyze_tool = define_tool(
    "footage_analyze",
    description=FOOTAGE_ANALYZE_DESCRIPTION,
    parameters=FootageAnalyzeArgs,
    execute=execute,
    sandbox_required=False,
    parallel_safe=False,
)
