"""Check dialogue after a motion take has been delivered, without adding an agent turn."""
from __future__ import annotations

import asyncio
import contextvars
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import JSON, and_, or_, select, type_coerce, update

from core.log import create_logger
from db.base import get_db_session
from db.models.file_asset import FileAsset
from db.models.message import Message
from db.models.part import Part
from db.models.session import Session
from db.models.video_job import VideoJob
from models.message import TextPart
from session.internal_parts import begin_session_write
from session.policy import active_membership
from tool.tool import ToolContext
from video.minimax_h3 import _words, dialogue

log = create_logger("video.motion_dialogue")
KEY = "motion_dialogue"
READ_TIMEOUT = 120
STALE_AFTER = timedelta(seconds=READ_TIMEOUT + 60)
LOOKBACK = timedelta(days=7)
POLL_SECONDS = 15
BATCH_SIZE = 4
_worker: asyncio.Task | None = None

_NOTES = {
    "zh-CN": {
        "mismatch": "这条成片的对白可能与确认内容不一致。请听一下成片，如需重做，可以用同一模板新做一条，调整改编后再确认。",
        "unavailable": "这条成片的自动对白核对未完成。可以播放成片，手动确认台词。",
    },
    "en-US": {
        "mismatch": "The dialogue in this video may differ from what you confirmed. Please listen to it. To redo it, start a new video with the same template, revise the adaptation, and confirm it again.",
        "unavailable": "The automatic dialogue check did not finish. You can play the video to check the dialogue yourself.",
    },
    "vi-VN": {
        "mismatch": "Lời thoại trong video có thể khác với nội dung bạn đã xác nhận. Hãy nghe lại video. Để làm lại, hãy tạo video mới bằng cùng mẫu, chỉnh kịch bản rồi xác nhận lại.",
        "unavailable": "Quá trình kiểm tra lời thoại tự động chưa hoàn tất. Bạn có thể phát video để tự kiểm tra lời thoại.",
    },
}


def _state():
    return type_coerce(VideoJob.result_data, JSON)[KEY]


def _attached():
    part = type_coerce(Part.data, JSON)
    job_id = part["relation"]["metadata"]["job_id"].as_string()
    return select(Part.id).where(
        Part.type == "file", Part.message_id == VideoJob.attached_message_id, Part.session_id == VideoJob.session_id,
        Part.user_id == VideoJob.user_id, part["asset_id"].as_string() == VideoJob.output_asset_id,
        part["relation"]["role"].as_string() == "final", part["relation"]["kind"].as_string() == "video_final",
        or_(job_id.is_(None), job_id == VideoJob.id),
    ).exists()


def _delivered():
    request = type_coerce(VideoJob.request_data, JSON)
    result = type_coerce(VideoJob.result_data, JSON)
    return select(VideoJob).join(Session, Session.id == VideoJob.session_id).join(
        FileAsset, FileAsset.id == VideoJob.output_asset_id,
    ).join(Message, Message.id == VideoJob.attached_message_id).where(
        or_(and_(VideoJob.kind == "segment", request["motion_batch"].as_string().is_(None)),
            and_(VideoJob.kind == "render", request["motion_batch"].as_string().is_not(None))),
        VideoJob.status == "completed", request["motion_approval_hash"].as_string().is_not(None),
        or_(request["motion_dialogue_check"].as_boolean().is_(True),
            result["soundtrack_fallback"].as_boolean().is_(True)),
        Session.user_id == VideoJob.user_id, Session.light_entry == "video", Session.is_deleted.is_(False),
        active_membership(VideoJob.user_id, Session.workspace_id),
        Message.session_id == VideoJob.session_id, Message.user_id == VideoJob.user_id, Message.role == "assistant",
        FileAsset.session_id == VideoJob.session_id, FileAsset.user_id == VideoJob.user_id,
        FileAsset.workspace_id == Session.workspace_id, FileAsset.status == "ready", FileAsset.is_deleted.is_(False),
        _attached(),
    )


async def _claim(job_id: str, now: datetime) -> tuple[VideoJob, FileAsset, str] | None:
    claim = uuid4().hex
    async with get_db_session() as db:
        await begin_session_write(db)
        job = await db.scalar(_delivered().where(VideoJob.id == job_id, _state()["state"].as_string().is_(None))
                              .with_for_update(of=VideoJob, skip_locked=True))
        if not job:
            return None
        asset = await db.get(FileAsset, job.output_asset_id)
        result = await db.execute(update(VideoJob).where(VideoJob.id == job_id, _state()["state"].as_string().is_(None))
                                  .values(result_data={**(job.result_data or {}), KEY: {
                                      "state": "checking", "claim": claim, "started_at": now.isoformat(), "asset_id": asset.id,
                                  }}))
        if result.rowcount != 1:
            return None
        return job, asset, claim


def _expected(job: VideoJob) -> list[str]:
    # The stored provider prompt and spoken_line belong to the confirmed take.
    # Never use the session's editable adaptation after delivery.
    if (job.result_data or {}).get("soundtrack_fallback"):
        return []
    request = job.request_data or {}
    if job.kind == "render":
        return request["motion_spoken_lines"]
    spoken = request.get("spoken_line")
    return dialogue(job.prompt or "") or ([spoken] if spoken else [])


def _verdict(lines: list[str], heard: str) -> tuple[str, int]:
    expected = [_words(line) for line in lines]
    transcript = _words(heard)
    count, offset = 0, 0
    for line in expected:
        if not transcript.startswith(line, offset):
            break
        count += 1
        offset += len(line)
    return ("matched" if count == len(expected) and offset == len(transcript) else "mismatch"), count


async def _read(job: VideoJob, asset: FileAsset) -> tuple[str, str, str]:
    from agent.trajectory import service_scope
    from core.config import get_config
    from core.oss import get_oss
    from light.video_language import recognition_hint
    from tool.video_production import _configured_transcription_target, _provider_transcribe

    target = _configured_transcription_target()
    settings = get_config().video_generation
    url = get_oss().presign_get(asset.oss_key, expires_sec=settings.provider_input_url_ttl_seconds)
    language = recognition_hint((job.request_data or {}).get("output_language") or "") or "auto"
    ctx = ToolContext(user_id=job.user_id, workspace_id=asset.workspace_id, session_id=job.session_id or "")
    async with service_scope(ctx, job=job, asset_urls={url: asset.id}):
        # This is a product QA check. The confirmed video quote already covers
        # the merchant's request, and there is no additional merchant debit.
        transcript = await asyncio.wait_for(_provider_transcribe(target, url, language), READ_TIMEOUT)
    heard = transcript.get("text")
    if not isinstance(heard, str):
        raise ValueError("Missing transcription text")
    return heard, target.engine, target.model


async def _finish(job: VideoJob, claim: str, report: dict) -> None:
    async with get_db_session() as db:
        await begin_session_write(db)
        current = await db.get(VideoJob, job.id, with_for_update=True)
        state = ((current.result_data or {}).get(KEY) or {}) if current else {}
        if state.get("state") == "checking" and state.get("claim") == claim and current.output_asset_id == job.output_asset_id:
            current.result_data = {**current.result_data, KEY: {
                **state, **report, "finished_at": datetime.now(timezone.utc).isoformat(),
            }}


async def _expire(job_id: str, now: datetime) -> None:
    # An expired claim may already have sent the provider request. Preserve it
    # as unavailable rather than risking a duplicate transcription.
    async with get_db_session() as db:
        await begin_session_write(db)
        row = await db.scalar(select(VideoJob).where(VideoJob.id == job_id, _state()["state"].as_string() == "checking",
                              _state()["started_at"].as_string() <= (now - STALE_AFTER).isoformat())
                              .with_for_update(skip_locked=True))
        if row:
            row.result_data = {**row.result_data, KEY: {**row.result_data[KEY], "state": "unavailable",
                               "reason": "interrupted", "finished_at": now.isoformat()}}


async def _publish_notice(job_id: str) -> None:
    from core.ui_language import ui_language_for
    from session.session import save_part

    async with get_db_session() as db:
        job = await db.scalar(_delivered().where(VideoJob.id == job_id, Message.finish.is_not(None)))
        state = ((job.result_data or {}).get(KEY) or {}) if job else {}
        if not job or state.get("notice_sent") or state.get("state") not in {"mismatch", "unavailable"}:
            return
        part_id = "part_dialogue_" + sha256(f"{job.id}:{job.output_asset_id}".encode()).hexdigest()[:40]
        existing = await db.get(Part, part_id)
    if not existing:
        locale = await ui_language_for(job.user_id)
        text = _NOTES.get(locale, _NOTES["zh-CN"])[state["state"]]
        await save_part(TextPart(id=part_id, text=text, channel="final", session_id=job.session_id,
                                 message_id=job.attached_message_id), is_new=True, user_id=job.user_id)
    elif existing.session_id != job.session_id or existing.message_id != job.attached_message_id or existing.user_id != job.user_id:
        raise ValueError("Dialogue notice identity conflict")
    async with get_db_session() as db:
        await begin_session_write(db)
        current = await db.get(VideoJob, job.id, with_for_update=True)
        verdict = ((current.result_data or {}).get(KEY) or {}) if current else {}
        if (current and current.output_asset_id == job.output_asset_id and verdict.get("state") == state["state"]
                and not verdict.get("notice_sent")):
            current.result_data = {**current.result_data, KEY: {**verdict, "notice_sent": True}}


async def _process(job_id: str, now: datetime) -> None:
    try:
        claimed = await _claim(job_id, now)
        if claimed:
            job, asset, claim = claimed
            try:
                lines = _expected(job)
                heard, engine, model = await _read(job, asset)
                state, matched = _verdict(lines, heard)
                report = {"state": state, "expected_lines": len(lines), "matched_lines": matched,
                          "asr_engine": engine, "asr_model": model}
            except Exception as exc:
                log.warning("Motion dialogue review %s unavailable (%s)", job.id, type(exc).__name__)
                report = {"state": "unavailable", "reason": "transcription_unavailable"}
            await _finish(job, claim, report)
        else:
            await _expire(job_id, now)
        await _publish_notice(job_id)
    except Exception as exc:
        log.warning("Motion dialogue review %s could not persist (%s)", job_id, type(exc).__name__)


async def sweep() -> int:
    now = datetime.now(timezone.utc)
    state = _state()
    async with get_db_session() as db:
        ids = (await db.scalars(_delivered().with_only_columns(VideoJob.id).where(
            VideoJob.completed_at >= now - LOOKBACK,
            or_(state["state"].as_string().is_(None), and_(state["state"].as_string() == "checking",
                   state["started_at"].as_string() <= (now - STALE_AFTER).isoformat()),
                and_(state["state"].as_string().in_(("mismatch", "unavailable")),
                     state["notice_sent"].as_boolean().is_not(True), Message.finish.is_not(None))),
        ).order_by(VideoJob.completed_at, VideoJob.id).limit(BATCH_SIZE))).all()
    await asyncio.gather(*(_process(job_id, now) for job_id in ids))
    return len(ids)


async def _run() -> None:
    while True:
        try:
            await sweep()
        except Exception as exc:
            log.warning("Motion dialogue review queue unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)


def start() -> None:
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_run(), name="motion-dialogue-review", context=contextvars.Context())


async def stop() -> None:
    global _worker
    if _worker is not None:
        _worker.cancel()
        await asyncio.gather(_worker, return_exceptions=True)
    _worker = None
