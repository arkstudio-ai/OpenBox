"""Re-drive composition jobs a crashed or aborted turn left in flight.

Same contract as ``job_recovery`` for generation: only re-check IMS and apply
its answer through the tool's own ``poll_compose_job``; never submit anything.
A composition that settles here finished after its turn gave up waiting, so
nobody would ever show it: the conversation is woken with a continuation that
fetches (and thereby attaches) the result, or explains the failure. Jobs that
a pipeline drives itself (the first video's name overlay) are left alone.
"""
from __future__ import annotations

from video import jobs as video_jobs

import asyncio
from datetime import datetime, timedelta, timezone

from core.log import create_logger

log = create_logger("video.compose_recovery")

STALE_AFTER_SECONDS = 120
LOOKBACK_DAYS = 7
MAX_JOBS_PER_SWEEP = 10
#: A watched cut is asked about this often (IMS renders a 60 s cut in 20 s–3 min).
WATCH_INTERVAL_SECONDS = 4
WATCH_LIMIT_SECONDS = 15 * 60
#: While the agent's own turn runs it may still fetch the cut itself; check again this often.
BUSY_RECHECK_SECONDS = 5
BUSY_STATUSES = frozenset({"busy", "retry", "compacting", "queued"})
_watching: dict[str, asyncio.Task] = {}
#: Idempotency-key prefixes of compositions whose own driver delivers the result.
SELF_DELIVERED_PREFIXES = ("first_video_text:", "light_autopilot:")


async def sweep() -> int:
    from db import base as db_base

    if db_base._engine is None:
        return 0
    from sqlalchemy import JSON, and_, func, or_, select, type_coerce

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video.tools.compose import KIND, poll_compose_job

    now = datetime.now(timezone.utc)
    from video import compose_receipts, ims_client
    request = type_coerce(VideoJob.request_data, JSON)
    result = type_coerce(VideoJob.result_data, JSON)
    cutoff = now - timedelta(seconds=STALE_AFTER_SECONDS)
    advanced = 0
    async with get_db_session() as db:
        reservations = (await db.scalars(select(VideoJob).where(
            VideoJob.kind == KIND, VideoJob.status == "dispatching", VideoJob.provider_task_id.is_(None),
            request["client_token"].as_string().is_(None), VideoJob.updated_at < cutoff,
        ).order_by(VideoJob.updated_at).limit(MAX_JOBS_PER_SWEEP))).all()
        uncertain = (await db.scalars(select(VideoJob).where(
            VideoJob.kind == KIND, VideoJob.provider_task_id.is_(None), VideoJob.updated_at < cutoff,
            func.coalesce(VideoJob.started_at, VideoJob.created_at) >= now - timedelta(days=LOOKBACK_DAYS),
            request["client_token"].as_string().is_not(None),
            or_(VideoJob.status.in_(("dispatching", "submitting")),
                and_(VideoJob.status.in_(("failed", "cancelled")), or_(
                    result["submit_error"]["submission_outcome"].as_string() == "ambiguous",
                    result["submit_error"]["submission_outcome"].as_string().is_(None)))),
        ).order_by(VideoJob.updated_at).limit(MAX_JOBS_PER_SWEEP))).all()
    for job in reservations:
        if await compose_receipts.expire_reservation(job, cutoff):
            advanced += 1
    for job in uncertain:
        # One sweep owns the lookup interval. A miss never authorizes another POST.
        claimed = await compose_receipts.transition(job, conditions=(VideoJob.updated_at == job.updated_at,))
        if claimed and video_jobs.submission_unknown(claimed):
            try:
                task_id = await ims_client.find_receipt(claimed)
                if task_id and await compose_receipts.recover_identity(claimed, task_id):
                    advanced += 1
            except Exception as exc:
                log.warning("IMS receipt lookup %s: %s", job.id, type(exc).__name__)
    async with get_db_session() as db:
        rows = (await db.execute(
            select(VideoJob).where(
                VideoJob.kind == KIND,
                or_(VideoJob.status == "in_progress",
                    result["ims_settlement_pending"].as_boolean().is_(True)),
                VideoJob.provider_task_id.isnot(None),
                VideoJob.updated_at < now - timedelta(seconds=STALE_AFTER_SECONDS),
                VideoJob.updated_at >= now - timedelta(days=LOOKBACK_DAYS),
            ).order_by(VideoJob.updated_at.asc()).limit(MAX_JOBS_PER_SWEEP)
        )).scalars().all()

    for job in rows:
        try:
            refreshed = await poll_compose_job(job)
            if job.status == "in_progress" and refreshed is not None and refreshed.status in {"completed", "failed"}:
                advanced += 1
                log.info(f"Recovered stranded composition {job.id} to {refreshed.status}")
                await wake_for(refreshed)
        except Exception as exc:
            log.debug(f"compose recovery for {job.id} failed: {type(exc).__name__}")
            await compose_receipts.transition(job, conditions=(VideoJob.updated_at == job.updated_at,))
    # A crash after IMS settled but before the grouped tool attached its output
    # leaves a completed job outside the in-progress scan. Only recover an approved full cut.
    from light.wan_story import VERSION
    async with get_db_session() as db:
        finished = (await db.scalars(select(VideoJob).where(
            VideoJob.kind == KIND, VideoJob.status == "completed", VideoJob.attached_message_id.is_(None),
            VideoJob.idempotency_key.like(f"light:%:{VERSION}:final:%"),
            VideoJob.completed_at < now - timedelta(seconds=STALE_AFTER_SECONDS),
            VideoJob.completed_at >= now - timedelta(days=LOOKBACK_DAYS),
        ).order_by(VideoJob.completed_at.desc()).limit(MAX_JOBS_PER_SWEEP))).all()
    for job in finished:
        if await _deliver_story(job):
            advanced += 1
    return advanced


async def _deliver_story(job) -> bool:
    from db.base import get_db_session
    from db.models.session import Session
    from light.wan_story import is_complete_cut
    async with get_db_session() as db:
        session = await db.get(Session, job.session_id)
        if session is None or session.user_id != job.user_id or session.is_deleted:
            return False
        run = (session.light_production or {}).get("run") or {}
    if not is_complete_cut(run, job) or await _session_busy(job.session_id):
        return False
    return await deliver(job, prompt="（完整剧情已合成）", text="两段剧情和片尾已剪好，可以播放和保存。",
                         entrypoint="light_production_delivery")


async def wake_for(job) -> bool:
    """Hand a composition that settled after its turn back to its conversation."""
    if job.attached_message_id or str(job.idempotency_key or "").startswith(SELF_DELIVERED_PREFIXES):
        return False
    from light import remake_case, shot_editor, wan_story
    if job.idempotency_key.startswith(shot_editor.KEY_PREFIX):
        return job.status == "completed" and await deliver(
            job, prompt="（新版本已合成）", text="新版成片已合成，可以在制作页和历史版本查看。",
            entrypoint="light_shot_delivery",
        )
    if remake_case.owns_job(job):
        return await _deliver_story(job) if any(f":{version}:" in job.idempotency_key for version in wan_story.VERSIONS) else False
    from video.job_recovery import COMPOSE_FAILED_PROMPT, COMPOSE_RESUME_PROMPT, resume_conversation
    if job.status == "completed":
        from billing.footage import is_footage_session
        if await is_footage_session(getattr(job, "session_id", None)):
            if await _session_busy(job.session_id):
                return False
            if await deliver(job):
                return True
        return await resume_conversation(job, COMPOSE_RESUME_PROMPT)
    if job.status == "failed":
        return await resume_conversation(job, COMPOSE_FAILED_PROMPT)
    return False


def watch(job_id: str) -> None:
    """Follow one submitted cut in this process and wake its chat the moment it settles.

    The sweep above remains the fallback (a restart drops the watcher); a cut
    the agent already attached is left alone.
    """
    if job_id in _watching and not _watching[job_id].done():
        return
    task = asyncio.create_task(_watch(job_id))
    _watching[job_id] = task
    task.add_done_callback(lambda _t: _watching.pop(job_id, None) if _watching.get(job_id) is _t else None)


async def _watch(job_id: str) -> None:
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video.tools.compose import poll_compose_job

    loop = asyncio.get_running_loop()
    deadline = loop.time() + WATCH_LIMIT_SECONDS
    job = None
    try:
        while loop.time() < deadline:
            await asyncio.sleep(WATCH_INTERVAL_SECONDS)
            async with get_db_session() as db:
                job = await db.get(VideoJob, job_id)
            if job is None:
                return
            if job.status == "in_progress":
                job = await poll_compose_job(job)
            if job is not None and job.status != "in_progress":
                break
        if job is None or job.status == "in_progress":
            return
        # Let a running turn finish first: it may fetch (and attach) the cut itself.
        while loop.time() < deadline and await _session_busy(job.session_id):
            await asyncio.sleep(BUSY_RECHECK_SECONDS)
        async with get_db_session() as db:
            job = await db.get(VideoJob, job_id)
        if job is None or job.attached_message_id:
            return
        await wake_for(job)
    except Exception as exc:  # the sweep still covers it
        log.warning(f"compose watcher for {job_id} stopped: {type(exc).__name__}: {exc}")


async def _session_busy(session_id: str | None) -> bool:
    if not session_id:
        return False
    from db.base import get_db_session
    from db.models.session import Session
    async with get_db_session() as db:
        session = await db.get(Session, session_id)
    return bool(session is not None and session.status in BUSY_STATUSES)


DELIVERED_TEXT = "剪好了，可以保存或者发到抖音；想换个开头、改字幕，直接说。"
#: The synthetic user line the delivery answers. Clients hide synthetic user
#: text; the transcript and the model see where the cut came from.
DELIVERED_PROMPT = "（你拍我剪的成片已合成，贴进对话）"


async def deliver(job, *, prompt: str = DELIVERED_PROMPT, text: str = DELIVERED_TEXT,
                  entrypoint: str = "footage_delivery") -> bool:
    """Attach a finished cut to its conversation under a fixed line; False when it cannot.

    The delivery is its own exchange: a synthetic user line (hidden by the
    clients, as the Light opening cards' are) answered by the fixed assistant
    message. Hanging the assistant message under
    the owner's last real message instead left an assistant tail outside that
    message's agent turn, and every later turn of the conversation then failed
    to load (``assistant tail has no User turn anchor``, 2026-11-04 QWH).
    """
    from db.base import get_db_session
    from db.models.session import Session
    from light import chat
    from session import session as session_mod

    from tool.framework.tool import ToolContext

    async with get_db_session() as db:
        session = await db.get(Session, job.session_id)
    if session is None:
        return False
    user_message = await session_mod.create_user_message(
        session_id=job.session_id, text=prompt, agent=session.agent, model=None,
        synthetic=True, user_id=job.user_id, origin="human",
        origin_ref={"actor_user_id": job.user_id, "entrypoint": entrypoint, "job_id": job.id},
    )
    assistant = await session_mod.create_assistant_message(job.session_id, user_message.id, model_id=None,
                                                           agent=session.agent, user_id=job.user_id)
    ctx = ToolContext(session_id=job.session_id, user_id=job.user_id, workspace_id=session.workspace_id,
                      project_id=session.project_id or "", message_id=assistant.id)
    attached = await video_jobs.attach_completed(job, ctx)
    soundtrack = (job.request_data or {}).get("soundtrack") or {}
    if attached and soundtrack.get("license_url"):
        text += (f"\n\n配乐《{soundtrack['attribution']}》。音轨已截取和混音。"
                 f"[曲目]({soundtrack['source_url']}) · [许可]({soundtrack['license_url']})")
    await chat.say(job.session_id, assistant.id, job.user_id,
                   text if attached else "成片已经在上面了。")
    await chat.finish(job.session_id, assistant.id, job.user_id)
    if attached and entrypoint in {"light_production_delivery", "light_shot_delivery"}:
        from notifications.events import production_finished

        async with get_db_session() as db:
            current = await db.get(Session, job.session_id)
            if current:
                await production_finished(db, current, delivered_asset_id=job.output_asset_id)
    log.info(f"Delivered composition {job.id} to {job.session_id} without an agent turn")
    return True
