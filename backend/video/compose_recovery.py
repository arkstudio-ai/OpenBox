"""Re-drive composition jobs a crashed or aborted turn left in flight.

Read worker-managed jobs from the database. Recheck directly submitted jobs
through the tool's ``poll_compose_job``.
A composition that settles here finished after its turn gave up waiting, so
nobody would ever show it: the conversation is woken with a continuation that
fetches (and thereby attaches) the result, or explains the failure. Jobs that
a pipeline drives itself (the first video's name overlay) are left alone.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from core.log import create_logger

log = create_logger("video.compose_recovery")

STALE_AFTER_SECONDS = 120
LOOKBACK_DAYS = 7
MAX_JOBS_PER_SWEEP = 10
SWEEP_TIMEOUT_SECONDS = 2
#: Workers the sweep may have running in this process at once.
MAX_RECOVERY_WATCHERS = 20
#: A watched cut is asked about this often (IMS renders a 60 s cut in 20 s–3 min).
WATCH_INTERVAL_SECONDS = 4
WATCH_LIMIT_SECONDS = 15 * 60
#: While the agent's own turn runs it may still fetch the cut itself; check again this often.
BUSY_RECHECK_SECONDS = 5
BUSY_STATUSES = frozenset({"busy", "retry", "compacting", "queued"})
_watching: dict[str, asyncio.Task] = {}
_watch_again: set[str] = set()
_recovering: set[str] = set()
#: Idempotency-key prefixes of compositions whose own driver delivers the result.
SELF_DELIVERED_PREFIXES = ("first_video_text:", "light_autopilot:")


async def sweep() -> int:
    """Discover recovery work within a bounded tick and hand it to watchers."""
    from db import base as db_base

    if db_base._engine is None:
        return 0
    from sqlalchemy import JSON, and_, or_, select, type_coerce

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from light.wan_story import VERSION
    from tool.video_compose import KIND
    from video import hyperframes_tasks

    now = datetime.now(timezone.utc)
    due = now.isoformat()
    watched_ids = [job_id for job_id, task in _watching.items() if not task.done()]
    room = MAX_RECOVERY_WATCHERS - len(_recovering.intersection(watched_ids))
    if room <= 0:
        return 0
    data = type_coerce(VideoJob.result_data, JSON)
    lease_until = data["watermark_lease_until"].as_string()
    retry_at = data["watermark_retry_at"].as_string()
    task_id = type_coerce(VideoJob.request_data, JSON)[hyperframes_tasks.TASK_ID].as_string()
    try:
        async with asyncio.timeout(SWEEP_TIMEOUT_SECONDS), get_db_session() as db:
            job_ids = (await db.scalars(select(VideoJob.id).where(
                VideoJob.kind == KIND,
                or_(and_(VideoJob.status == "in_progress", VideoJob.provider_task_id.isnot(None)),
                    and_(VideoJob.status.in_(hyperframes_tasks.ACTIVE), task_id.isnot(None))),
                VideoJob.updated_at >= now - timedelta(days=LOOKBACK_DAYS),
                VideoJob.id.not_in(watched_ids),
                or_(lease_until.is_(None), lease_until <= due),
                or_(retry_at.is_(None), retry_at <= due),
                or_(lease_until <= due, retry_at <= due,
                    VideoJob.updated_at < now - timedelta(seconds=STALE_AFTER_SECONDS)),
            ).order_by(VideoJob.updated_at.asc(), VideoJob.id).limit(MAX_JOBS_PER_SWEEP))).all()
            # A process can stop after saving the render but before attaching
            # the approved cut; revisit just that completed story pipeline.
            finished_ids = (await db.scalars(select(VideoJob.id).where(
                VideoJob.kind == KIND, VideoJob.status == "completed", VideoJob.attached_message_id.is_(None),
                VideoJob.idempotency_key.like(f"light:%:{VERSION}:final:%"),
                VideoJob.completed_at < now - timedelta(seconds=STALE_AFTER_SECONDS),
                VideoJob.completed_at >= now - timedelta(days=LOOKBACK_DAYS),
                VideoJob.id.not_in(watched_ids),
            ).order_by(VideoJob.completed_at.desc(), VideoJob.id).limit(MAX_JOBS_PER_SWEEP))).all()
    except TimeoutError:
        log.warning("Composition recovery scan timed out")
        return 0
    return sum(watch(job_id, immediate=True, recovery=True) for job_id in (*job_ids, *finished_ids)[:room])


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


def watch(job_id: str, *, immediate: bool = False, recovery: bool = False) -> bool:
    """Schedule a local worker; persisted claims fence attempts across processes.

    A `recovery` worker asks the renderer once and leaves an unfinished render
    to the next sweep, so a backlog of stuck renders is polled at the sweep's
    pace. It stays for the watermark, whose attempts are already bounded.
    """
    if job_id in _watching and not _watching[job_id].done():
        if immediate:
            # A manual retry can be queued while the previous worker is
            # still sending the failure notice for the earlier attempt.
            _watch_again.add(job_id)
        return False
    task = asyncio.create_task(_watch(job_id, immediate=immediate, recovery=recovery),
                               name=f"compose-delivery:{job_id}")
    _watching[job_id] = task
    if recovery:
        _recovering.add(job_id)
    task.add_done_callback(lambda done: _watch_finished(job_id, done))
    return True


def _watch_finished(job_id: str, task: asyncio.Task) -> None:
    if _watching.get(job_id) is not task:
        return
    _watching.pop(job_id)
    _recovering.discard(job_id)
    if job_id in _watch_again:
        _watch_again.discard(job_id)
        if not task.cancelled():
            watch(job_id, immediate=True)


async def _watch(job_id: str, *, immediate: bool = False, recovery: bool = False) -> None:
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from tool.video_compose import poll_compose_job, watermark_delay
    from video import hyperframes_tasks

    loop = asyncio.get_running_loop()
    deadline = loop.time() + WATCH_LIMIT_SECONDS
    delay = 0 if immediate else WATCH_INTERVAL_SECONDS
    try:
        while True:
            if delay:
                await asyncio.sleep(delay)
            async with get_db_session() as db:
                job = await db.get(VideoJob, job_id)
            if job is None:
                return
            active = hyperframes_tasks.ACTIVE if hyperframes_tasks.owns(job) else {"in_progress"}
            if job.status not in active:
                break
            if loop.time() >= deadline and not (getattr(job, "result_data", None) or {}).get("watermark_rendered"):
                return
            job = await poll_compose_job(job)
            if job is None:
                return
            if job.status not in active:
                break
            if recovery and not (getattr(job, "result_data", None) or {}).get("watermark_rendered"):
                return
            retry_in = watermark_delay(getattr(job, "result_data", None) or {}, datetime.now(timezone.utc))
            delay = min(retry_in, WATCH_INTERVAL_SECONDS) if retry_in else WATCH_INTERVAL_SECONDS
        # The originating turn may still attach the cut before this worker does.
        notify_deadline = max(deadline, loop.time() + BUSY_RECHECK_SECONDS)
        while loop.time() < notify_deadline and await _session_busy(job.session_id):
            await asyncio.sleep(BUSY_RECHECK_SECONDS)
        async with get_db_session() as db:
            job = await db.get(VideoJob, job_id)
        if job is not None and not job.attached_message_id:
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
    from tool import video_production as vp
    from tool.tool import ToolContext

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
    attached = await vp._attach_completed(job, ctx)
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
