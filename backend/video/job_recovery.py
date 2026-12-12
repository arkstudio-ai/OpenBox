"""Recovery for stranded direct video segment jobs.

Today the inline `video_generate` tool call owns provider polling and the
download → OSS → business-table finalization. When that process exits mid-way
(deploy, crash, aborted turn) the job stays in `in_progress`/`finalizing`
forever even though the provider output is already paid for — nobody re-drives
it until the agent happens to call the tool again. This module re-drives
finalization from process startup and from the cron timer's maintenance
piggyback, using the video domain row as the sole source of truth.

Recovery only: it re-checks provider state and re-runs the tool's idempotent
finalization, and never submits new provider work. Ambiguous `submitting` rows
(no provider task id) are left for operator review, matching the tool.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

from core.log import create_logger
from light import first_video
from video import ready as video_ready

log = create_logger("video.recovery")

SWEEP_INTERVAL_MS = 60 * 1000    # piggyback cadence on the cron timer tick
STALE_AFTER_SECONDS = 120        # untouched this long → no live tool call is polling it
FINALIZING_STALE_SECONDS = 300   # matches the tool's stale-finalization threshold
LOOKBACK_DAYS = 7                # bound each sweep to recent recoverable work
MAX_JOBS_PER_SWEEP = 10

_last_sweep_at_ms: int = 0
_startup_task: asyncio.Task | None = None
_failed_once: set[str] = set()
_route_mismatch_once: set[str] = set()
_route_mismatch_overflow_warned = False
_scan_after: tuple[datetime, str] | None = None
_completion_scan_after: tuple[datetime, str] | None = None


def schedule_startup_recovery() -> None:
    """Kick one background sweep right after boot (multi-user mode only)."""
    global _startup_task
    loop = asyncio.get_event_loop()
    if loop.is_closed():
        return
    _startup_task = loop.create_task(_startup_sweep())


async def _startup_sweep() -> None:
    try:
        advanced = await sweep()
        if advanced:
            log.info(f"Startup video job recovery advanced {advanced} job(s)")
    except Exception as exc:
        log.warning(
            f"Startup video job recovery failed: {type(exc).__name__}"
        )


async def sweep_if_due() -> None:
    """Run a sweep if enough time has passed. Called from the cron timer tick."""
    global _last_sweep_at_ms
    now_ms = int(time.time() * 1000)
    if now_ms - _last_sweep_at_ms < SWEEP_INTERVAL_MS:
        return
    _last_sweep_at_ms = now_ms
    await sweep()
    try:
        from video.compose_recovery import sweep as compose_sweep

        await compose_sweep()
    except Exception as exc:  # never let the composition sweep block segment recovery
        log.warning(f"compose recovery sweep failed: {type(exc).__name__}")


async def sweep() -> int:
    """Run one recovery pass; returns how many jobs reached a new settled state."""
    global _scan_after

    from db import base as db_base

    if db_base._engine is None:  # startup/shutdown edge: no database is available
        return 0

    from sqlalchemy import and_, or_, select

    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from video.h3_queue import unmanaged

    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(seconds=STALE_AFTER_SECONDS)
    lookback_cutoff = now - timedelta(days=LOOKBACK_DAYS)

    # Queue workers own the provider lifecycle; the regular recovery loop can
    # still finish deferred uploads once the provider has reached its terminal state.
    local_transfer = VideoJob.status.in_(("finalizing", "transfer_failed"))
    conditions = [
        VideoJob.kind == "segment",
        VideoJob.status.in_(
            ("queued", "in_progress", "finalizing", "transfer_failed")
        ),
        or_(local_transfer, unmanaged(VideoJob.request_data)),
        VideoJob.provider_task_id.isnot(None),
        VideoJob.updated_at < stale_cutoff,
        VideoJob.updated_at >= lookback_cutoff,
    ]
    if _scan_after is not None:
        cursor_updated_at, cursor_id = _scan_after
        conditions.append(
            or_(
                VideoJob.updated_at > cursor_updated_at,
                and_(
                    VideoJob.updated_at == cursor_updated_at,
                    VideoJob.id > cursor_id,
                ),
            )
        )

    async with get_db_session() as db:
        rows = (
            await db.execute(
                select(VideoJob)
                .where(*conditions)
                .order_by(VideoJob.updated_at.asc(), VideoJob.id.asc())
                .limit(MAX_JOBS_PER_SWEEP)
            )
        ).scalars().all()

    # Route-mismatched rows intentionally retain their old updated_at. Advance
    # a process-local keyset cursor so ten such rows cannot permanently starve
    # newer recoverable work. A short final page wraps the next sweep back to
    # the oldest rows, allowing a restored provider route to be discovered.
    if len(rows) == MAX_JOBS_PER_SWEEP:
        _scan_after = (rows[-1].updated_at, rows[-1].id)
    else:
        _scan_after = None

    advanced = 0
    for job in rows:
        try:
            recovered = await _recover_job(job)
            # Any successful provider check is a state change for failure
            # reporting, even while the remote task is still running. A later
            # outage should therefore be visible once again.
            _failed_once.discard(job.id)
            if recovered:
                advanced += 1
        except Exception as exc:
            # A job whose provider lookup keeps failing (expired relay task,
            # revoked key) would otherwise warn every sweep. The OpenBox
            # logger itself runs at DEBUG, so logging repeats at debug level is
            # still noisy; stay silent until a successful check resets it.
            if job.id not in _failed_once:
                log.warning(
                    f"Video job recovery for {job.id} failed: "
                    f"{type(exc).__name__}"
                )
                _failed_once.add(job.id)
                if len(_failed_once) > 500:
                    _failed_once.clear()
    from light import motion_batch
    try:
        await motion_batch.recover_soundtracks()
    except Exception as exc:
        log.warning(f"Motion batch soundtrack recovery sweep failed: {type(exc).__name__}")
    try:
        from light.motion_workshop import sweep_soundtrack_samples

        await sweep_soundtrack_samples()
    except Exception as exc:
        log.warning(f"Motion workshop soundtrack recovery sweep failed: {type(exc).__name__}")
    try:
        parents = await motion_batch.recover_stale_admissions()
    except Exception as exc:
        log.warning(f"Motion batch admission recovery sweep failed: {type(exc).__name__}")
    else:
        for parent in parents:
            try:
                await resume_conversation(parent, MOTION_BATCH_RESUME_PROMPT)
            except Exception as exc:
                log.warning(f"Motion batch recovery wake for {parent.id} failed: {type(exc).__name__}")
    await resume_unattached_completions()
    try:
        await first_video.sweep_unfinished()
    except Exception as exc:  # first videos must not stall the segment sweep
        log.warning(f"First video recovery sweep failed: {type(exc).__name__}")
    return advanced


async def resume_unattached_completions() -> None:
    """Retry completion delivery independently of provider recovery.

    A finalized job is durable evidence even if the process dies before inbox
    acceptance. Once accepted, the inbox's own recovery owns delivery. Page
    past temporarily unavailable sessions so they cannot starve later jobs.
    """
    global _completion_scan_after
    from sqlalchemy import JSON, and_, func, or_, select, type_coerce

    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.assistant import AssistantTask
    from db.models.session import Session
    from db.models.video_job import VideoJob

    now = datetime.now(timezone.utc)
    conditions = [
        or_(VideoJob.kind.in_(("segment", "compose")),
            and_(VideoJob.kind == "render", type_coerce(VideoJob.request_data, JSON)["motion_batch"].as_string().is_not(None))),
        VideoJob.status.in_(("completed", "failed")),
        type_coerce(VideoJob.result_data, JSON)["completion_delivery_pending"].as_boolean().is_(True),
        or_(VideoJob.output_asset_id.isnot(None), and_(
            VideoJob.kind == "render", VideoJob.status == "failed",
            type_coerce(VideoJob.request_data, JSON)["motion_batch"].as_string().is_not(None),
        )),
        VideoJob.attached_message_id.is_(None),
        # First videos are delivered by light/first_video.py, never by waking the agent.
        ~VideoJob.idempotency_key.like(first_video.KEY_PREFIX + "%"),
        VideoJob.completed_at >= now - timedelta(days=LOOKBACK_DAYS),
        VideoJob.completed_at < now - timedelta(seconds=STALE_AFTER_SECONDS),
        Session.is_deleted.is_(False),
        or_(AssistantTask.id.is_(None), and_(
            AssistantTask.desired_state == "running", AssistantTask.archived_at.is_(None))),
        ~select(AgentInboxItem.id).where(
            AgentInboxItem.session_id == VideoJob.session_id,
            AgentInboxItem.user_id == VideoJob.user_id,
            AgentInboxItem.client_id.like(func.coalesce(
                type_coerce(VideoJob.result_data, JSON)["delivery_wake_key"].as_string(), "vjob:" + VideoJob.id,
            ) + "%"),
            # A wake closed unrun because a card owned the turn handed nothing over: it is tried again.
            or_(AgentInboxItem.outcome.is_(None), AgentInboxItem.outcome != "not_run"),
        ).exists(),
    ]
    if _completion_scan_after is not None:
        stamp, job_id = _completion_scan_after
        conditions.append(or_(VideoJob.completed_at > stamp, and_(
            VideoJob.completed_at == stamp, VideoJob.id > job_id)))
    async with get_db_session() as db:
        rows = list((await db.scalars(select(VideoJob).join(Session, and_(
            Session.id == VideoJob.session_id, Session.user_id == VideoJob.user_id,
        )).outerjoin(AssistantTask, AssistantTask.execution_session_id == Session.id)
            .where(*conditions).order_by(VideoJob.completed_at, VideoJob.id)
            .limit(MAX_JOBS_PER_SWEEP))).all())
    _completion_scan_after = ((rows[-1].completed_at, rows[-1].id)
                              if len(rows) == MAX_JOBS_PER_SWEEP else None)
    for job in rows:
        if job.kind == "compose":
            from video.compose_recovery import wake_for
            await wake_for(job)
        elif job.status == "failed":
            await resume_conversation(job, SEGMENT_FAILED_PROMPT)
        else:
            await resume_conversation(job)


async def _recover_job(job, *, wake_inbox: bool = True) -> bool:
    global _route_mismatch_overflow_warned

    from light.motion_clip_review import retry_requested
    from tool import video_production as vp
    from tool.video_providers import provider_route_mismatch
    from video.transfer import exhausted, retry_after

    if retry_after(job):
        return False
    reviewed_transfer = job.status == "transfer_failed" and retry_requested(job)
    if reviewed_transfer and exhausted(job.result_data):
        settled = await vp._stop_exhausted_transfer(job)
        return settled is not None and settled.status == "failed"

    if job.status == "finalizing":
        # A live finalization younger than the tool's own threshold may still
        # be streaming to OSS in another process; only reclaim past it.
        if _age_seconds(job.updated_at) < FINALIZING_STALE_SECONDS:
            return False

    # Route from the model the job was actually submitted with. Resolving the
    # default would poll the wrong endpoint and read the wrong response shape
    # for anything off the default model — and this sweep exists precisely to
    # rescue jobs nobody else is watching.
    target, settings = vp._configured_target(job.model or None)
    from tool.comfy_pool import owner
    target = owner(target, job.request_data)
    mismatch = provider_route_mismatch(job.request_data, target)
    if mismatch:
        # A not-found response from another provider/account says nothing about
        # the task that was actually paid for. Quarantine it for operator review
        # instead of polling the wrong endpoint forever or falsely settling it
        # as failed. This check deliberately precedes reclaiming finalization so
        # a mismatch performs no database mutation at all.
        if job.id not in _route_mismatch_once:
            if len(_route_mismatch_once) < 500:
                log.warning(f"Video job recovery skipped for {job.id}: {mismatch}")
                _route_mismatch_once.add(job.id)
            elif not _route_mismatch_overflow_warned:
                # Keep memory and logs bounded without clearing the set: a
                # clear would make the same 500 jobs warn again every minute.
                log.warning(
                    "Additional video recovery route mismatches are being suppressed"
                )
                _route_mismatch_overflow_warned = True
        return False

    if job.status == "finalizing":
        if not await _reclaim_stale_finalizing(job.id):
            return False
        job = await _load(job.id)
        if job is None or job.status != "transfer_failed":
            return False

    if job.status == "transfer_failed" and exhausted(job.result_data):
        settled = await vp._stop_exhausted_transfer(job)
        return settled is not None and settled.status == "failed"

    from agent.trajectory import service_scope
    ctx = _recovery_context(job)
    async with service_scope(ctx, job=job):
        data = await vp._job_provider_status(target, job)
    state = vp._provider_state(data, target)

    if state == "completed":
        refreshed = await vp._finalize_segment(job, data, ctx, settings, target)
        done = bool(refreshed is not None and refreshed.status in {"completed", "failed"})
        if done:
            log.info(f"Recovered stranded video job {job.id} to {refreshed.status}")
            if refreshed.status == "completed":
                if first_video.is_first_video_job(refreshed):
                    await first_video.on_job_settled(refreshed)
                else:
                    await resume_conversation(refreshed, wake_inbox=wake_inbox)
            elif first_video.is_first_video_job(refreshed):
                await first_video.on_job_settled(refreshed)
        return done

    if state in ("failed", "cancelled"):
        if reviewed_transfer:
            settled = await vp._stop_exhausted_transfer(job, review_error="provider_output_unavailable")
            return settled is not None and settled.status == "failed"
        values = vp._provider_failure(target, data, state, job)
        if state == "failed" and video_ready.managed(job):
            values["result_data"] = {**(values.get("result_data") or job.result_data or {}),
                                     "completion_delivery_pending": True}
        if not await vp._update_job(job.id, expected_statuses={"queued", "in_progress", "transfer_failed"},
                                    status=state, **values):
            return False
        await vp._mark_asset(job.output_asset_id, status="failed")
        log.info(f"Settled stranded video job {job.id} as {state}")
        if first_video.is_first_video_job(job):
            settled = await _load(job.id)
            if settled is not None:
                await first_video.on_job_settled(settled)
        elif state == "failed" and video_ready.managed(job):
            settled = await _load(job.id)
            if settled:
                await resume_conversation(settled, SEGMENT_FAILED_PROMPT, wake_inbox=wake_inbox)
        return True

    # Provider still working: refresh status/updated_at so staleness stays honest.
    await vp._update_job(job.id, expected_statuses={"queued", "in_progress"}, status=state, error=None)
    return False


RESUME_PROMPT = (
    "系统提示：视频任务 {job_id} 已在后台生成完成。请继续之前的流程：先用 video_generate(action=status，"
    "不填 job_id) 查看本对话全部镜头的实际状态，取回所有已完成镜头的结果（不只这一个）并挂到对话里"
    "（已标明 shown_in_chat=true 的不要重复挂载），再完成剩余镜头或合成，最后交付成片；若上一轮已处理完这些结果，"
    "只需简短说明现状。不要重新提交已完成或仍在生成的镜头；分镜和要求以对话中已确认的"
    "内容和这些任务记录为准，不要再向用户索要已经提供过的信息。"
)
MOTION_RESUME_PROMPT = (
    '系统提示：动作模板成片 {job_id} 已完成。调用 video_generate(action="status", job_id="{job_id}")，'
    '取回成片并自动挂到对话里，然后简短交付。'
)
MOTION_BATCH_FINAL_PROMPT = (
    '系统提示：动作模板整条成片已完成。调用 video_generate(action="status", job_id="{job_id}") '
    '挂载完整成片并简短交付。'
)
MOTION_BATCH_DELIVERY_FAILED_PROMPT = (
    '系统提示：动作模板整条成片未能交付。调用 video_generate(action="status", job_id="{job_id}") '
    '读取并告知原因。片段已保留；等商家明确要求继续时，调用 '
    'video_generate(action="retry_assembly", job_id="{job_id}") 使用原片段重新拼接。'
)
MOTION_BATCH_RESUME_PROMPT = (
    '系统提示：已确认的动作模板片段有了结果。调用 video_generate(action="await_ready", job_id="{job_id}")，'
    '服务端会交付完成的整条视频，或返回具体失败的片段。请按结果简短告知用户。'
)
MOTION_FAILED_PROMPT = (
    '系统提示：动作模板任务 {job_id} 失败。用 video_generate(action="status", job_id="{job_id}") 取回并告知失败原因。'
    '请保留旧回执。若受理状态不明，先核对旧任务。若已明确失败，新的付费生成须先换立意并重新确认改编。'
)


SEGMENT_FAILED_PROMPT = "视频任务 {job_id} 生成失败。用 video_generate(action=status, job_id='{job_id}') 取回原因，并处理这个镜头。"
REVIEW_RESUME_PROMPT = ("系统提示：本次制作已提交的镜头已结束后台验收。用 video_generate(action=status) 查看作业 ID，"
    "把尚待交付的镜头一起传给 video_generate(action=await_ready, job_ids=[...]) 取回画面、对白和字幕时间，"
    "继续本次制作。已验收片段复用回执。关联作业 {job_id}。")
FIXED_TEMPLATE_RESUME_PROMPT = (
    '系统提示：固定模板的后台镜头有了结果。调用 video_generate(action="await_ready") 读取本次制作的镜头结果。'
    '按已确认的镜头继续制作，素材齐备后用 video_compose(action="submit", template_stage="final") 导出成片。'
)

COMPOSE_RESUME_PROMPT = (
    "系统提示：合成任务 {job_id} 已在后台完成。用 video_compose(action=\"status\", job_id=\"{job_id}\") 取回成片，"
    "它会把成片挂到对话里；然后按之前的流程简短交付。不要重新提交合成，也不要再向用户索要已经提供过的信息。"
)
COMPOSE_FAILED_PROMPT = (
    "系统提示：合成任务 {job_id} 在后台失败了。用 video_compose(action=\"status\", job_id=\"{job_id}\") 看原因；"
    "能直接交付的原片就先交付，用一句白话告诉用户发生了什么，不要自行重新提交合成。"
)


async def resume_conversation(job, prompt: str = RESUME_PROMPT, *, wake_inbox: bool = True) -> bool:
    """Wake the conversation that a recovered job belongs to.

    The tool tells the model to end its run once a generation outlives the
    inline wait budget, so a job that finishes later has nobody to hand the
    result to: the chat sat there until the person typed something. Persist a
    next-turn continuation for an unattended result. Background-managed jobs
    give their active turn first claim. The inbox serializes execution and
    its reserved ``vjob:`` key makes acceptance idempotent per job.
    """
    session_id = getattr(job, "session_id", None)
    user_id = getattr(job, "user_id", None)
    if not session_id or not user_id:
        return False
    from light.remake_case import owns_job
    from light.shot_editor import is_edit_job
    from light.motion_workshop_media import owns_key as workshop_key
    if owns_job(job) or is_edit_job(job) or workshop_key(session_id, getattr(job, "idempotency_key", None)):
        # The production page owns these receipts and waits for explicit assembly.
        return False
    try:
        from agent.inbox import accept_inbox_item, wake_inbox_session
        from video.compose_recovery import _session_busy
        from light import motion_batch

        if motion_batch.is_child(job):
            job = await motion_batch.recovery_child(job)
            if job is None:
                return False
            prompt = MOTION_BATCH_RESUME_PROMPT
        elif (getattr(job, "request_data", None) or {}).get("motion_batch"):
            if job.status == "failed":
                delivery_failed = (job.result_data or {}).get("assembly_delivery_failure")
                prompt = MOTION_BATCH_DELIVERY_FAILED_PROMPT if delivery_failed else MOTION_BATCH_RESUME_PROMPT
            else:
                prompt = MOTION_BATCH_FINAL_PROMPT
        motion_render = (getattr(job, "kind", None) == "render"
                         and bool((getattr(job, "request_data", None) or {}).get("motion_batch")))
        guarded_completion = motion_render or video_ready.managed(job)
        if guarded_completion and await _session_busy(session_id):
            # An active agent consumes this receipt in await_ready. The durable
            # pending flag is swept again if that turn exits before delivery.
            return False
        if (getattr(job, "request_data", None) or {}).get("motion_approval_hash"):
            if prompt is RESUME_PROMPT:
                prompt = MOTION_RESUME_PROMPT
            elif prompt is SEGMENT_FAILED_PROMPT:
                prompt = MOTION_FAILED_PROMPT
        if prompt is RESUME_PROMPT and (getattr(job, "request_data", None) or {}).get("background_review"):
            from video.shot_review import group_complete
            if not await group_complete(job):
                return False
            prompt = REVIEW_RESUME_PROMPT
        if await _continuation_queued(job):
            # One queued continuation lists every finished shot of the
            # conversation. One per shot made the later turns repeat the
            # delivery and end with an empty, "failed" reply (2026-10-26). A
            # shot that wake leaves unshown is swept again afterwards.
            return False
        reference = await _resume_reference(job)
        if reference is MOVED_ON:
            # Made for a goal the task has since left: no turn may take it up, yet it is paid for.
            return await deliver_superseded(job) if prompt in (RESUME_PROMPT, MOTION_RESUME_PROMPT, REVIEW_RESUME_PROMPT, MOTION_BATCH_FINAL_PROMPT) else False
        if reference is None:
            return False
        instruction = prompt.format(job_id=job.id)
        if prompt == REVIEW_RESUME_PROMPT:
            group = job.request_data["background_review"]["group"]
            instruction += f" 当前制作的镜头键为 {group}:shotN，最终合成键为 {group}:final。"
        request = dict(delivery="followup", prompt=instruction,
                       client_id=await _wake_key(job), system=True, origin_ref=reference)
        if guarded_completion:
            receipt = await _accept_idle_completion(job, request)
            if receipt is None:
                return False
        else:
            receipt = await accept_inbox_item(session_id=session_id, user_id=user_id, **request)
        # Standalone workers leave accepted inbox items for the API's recovery service.
        if receipt.state == "accepted" and wake_inbox:
            await wake_inbox_session(session_id, user_id)
        return bool(receipt.created)
    except Exception as exc:
        log.warning(f"Could not resume conversation for video job {job.id}: {type(exc).__name__}: {exc}")
        return False


MOVED_ON = {"moved_on": True}  # _resume_reference: the task's goal changed after this job was submitted
DIRECT_CLAIM = "direct-delivery"
SUPERSEDED_PROMPT = "（按之前的要求生成好的一段视频，贴进对话）"
SUPERSEDED_TEXT = {
    "zh-CN": "这一段是按之前的要求生成的，已经做好了，先放在这里。后来改的要求不受影响，照新的继续。",
    "en-US": "This clip was made to the earlier request and is finished, so here it is. The later changes "
             "stand; work goes on to the new request.",
    "vi-VN": "Đoạn này được làm theo yêu cầu trước và đã xong nên gửi bạn ở đây. Các thay đổi sau vẫn giữ "
             "nguyên, công việc tiếp tục theo yêu cầu mới.",
}


def _wake_key_base(job) -> str:
    return (getattr(job, "result_data", None) or {}).get("delivery_wake_key", f"vjob:{job.id}")


async def _wake_key(job) -> str:
    """The wake's inbox key: the job's own, or a fresh one after wakes a pending card closed unrun."""
    from sqlalchemy import func, select

    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem

    key = _wake_key_base(job)
    async with get_db_session() as db:
        unrun = await db.scalar(select(func.count()).select_from(AgentInboxItem).where(
            AgentInboxItem.session_id == job.session_id, AgentInboxItem.user_id == job.user_id,
            AgentInboxItem.client_id.like(f"{key}%"), AgentInboxItem.outcome == "not_run")) or 0
    return f"{key}:{unrun}" if unrun else key


async def deliver_superseded(job) -> bool:
    """Show a finished segment made for a goal its task has since left, without an agent turn.

    light-test 2026-11-09: two 45-second clips finished after the request went back to 30 seconds; nothing
    could take them up and they stayed invisible though paid for (docs/VOICE_DISPATCH_PLAN_20261112.md §4.4).
    Only into a conversation at rest — no live run, no card waiting, nothing queued: messages written into a
    suspended turn break its transcript (2026-11-04). Otherwise it is swept again. Its own exchange, like
    video/compose_recovery.py ``deliver``; the job is claimed first so two sweeps post it once.
    """
    from sqlalchemy import select, update

    from assistant.blocking import blocked_by_locked
    from core.ui_language import ui_language_for
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.file_asset import FileAsset
    from db.models.question import SessionExecution
    from db.models.session import Session
    from db.models.video_job import VideoJob
    from light import chat
    from session import session as session_mod
    from tool import video_production as vp
    from tool.tool import ToolContext

    async with get_db_session() as db:
        session = await db.get(Session, job.session_id)
        if session is None or session.is_deleted or job.attached_message_id or not job.output_asset_id:
            return False
        execution = await db.get(SessionExecution, job.session_id)
        waiting = await db.scalar(select(AgentInboxItem.id).where(
            AgentInboxItem.session_id == job.session_id, AgentInboxItem.user_id == job.user_id,
            AgentInboxItem.state.in_(("accepted", "claimed"))).limit(1))
        if ((execution is not None and execution.run_id is not None) or waiting is not None
                or await blocked_by_locked(db, session) is not None
                or await db.get(FileAsset, job.output_asset_id) is None):
            return False
        claimed = await db.execute(update(VideoJob).where(
            VideoJob.id == job.id, VideoJob.attached_message_id.is_(None)).values(attached_message_id=DIRECT_CLAIM))
        if claimed.rowcount != 1:
            return False
    try:
        lang = await ui_language_for(job.user_id)
        user_message = await session_mod.create_user_message(
            session_id=job.session_id, text=SUPERSEDED_PROMPT, agent=session.agent, model=None,
            synthetic=True, user_id=job.user_id, origin="human",
            origin_ref={"actor_user_id": job.user_id, "entrypoint": "superseded_delivery", "job_id": job.id})
        assistant = await session_mod.create_assistant_message(
            job.session_id, user_message.id, model_id=None, agent=session.agent, user_id=job.user_id)
        ctx = ToolContext(session_id=job.session_id, user_id=job.user_id, workspace_id=session.workspace_id,
                          project_id=session.project_id or "", message_id=assistant.id)
        attached = await vp._attach_completed(job, ctx, claimed_as=DIRECT_CLAIM)
        await chat.say(job.session_id, assistant.id, job.user_id,
                       SUPERSEDED_TEXT.get(lang, SUPERSEDED_TEXT["zh-CN"]) if attached else SUPERSEDED_PROMPT)
        await chat.finish(job.session_id, assistant.id, job.user_id)
        if not attached:  # the asset went away in between: the exchange stands, the job is not posted again
            await vp._update_job(job.id, attached_message_id=assistant.id)
    except Exception:
        await vp._update_job(job.id, attached_message_id=None)  # nothing shown: swept again
        raise
    log.info(f"Delivered superseded video job {job.id} to {job.session_id} without an agent turn")
    return True


async def _continuation_queued(job) -> bool:
    """Another completion wake will still list this job: queued, or claimed after it finished."""
    from db.base import get_db_session
    async with get_db_session() as db:
        return await _covering_wake(db, job)


async def _covering_wake(db, job) -> bool:
    from sqlalchemy import and_, or_, select
    from db.models.agent_inbox import AgentInboxItem

    covering = AgentInboxItem.state == "accepted"
    if getattr(job, "completed_at", None) is not None:
        covering = or_(covering, and_(AgentInboxItem.state == "claimed",
                                      AgentInboxItem.claimed_at >= job.completed_at))
    return await db.scalar(select(AgentInboxItem.id).where(
        AgentInboxItem.session_id == job.session_id, AgentInboxItem.user_id == job.user_id,
        AgentInboxItem.client_id.like("vjob:%"), AgentInboxItem.client_id != _wake_key_base(job), covering,
    ).limit(1)) is not None


async def _accept_idle_completion(job, request):
    """Two workers settling adjacent shots must share one actionable wake."""
    from sqlalchemy import select
    from agent.inbox import accept_inbox_item_locked
    from db.base import get_db_session
    from db.models.video_job import VideoJob
    from light.fixed_template import for_form as fixed_template_for_form
    from session.agent_event_log import prepare_agent_event_write
    from video.compose_recovery import BUSY_STATUSES

    async with get_db_session() as db:
        session = await prepare_agent_event_write(db, session_id=job.session_id, user_id=job.user_id, run_fence=None)
        current = await db.get(VideoJob, job.id, with_for_update=True)
        if (session.status in BUSY_STATUSES or not current or current.attached_message_id
                or not (current.result_data or {}).get("completion_delivery_pending")):
            return None
        if current.kind == "render" and (current.request_data or {}).get("motion_batch"):
            # An operator can reopen a failed render between the sweep's read
            # and inbox acceptance. Only its current delivery can wake a turn.
            if current.status != job.status or _wake_key_base(current) != _wake_key_base(job):
                return None
        if await _covering_wake(db, current):
            return None
        scope = ((session.light_production or {}).get("run") or {}).get("job_prefix")
        reviewed = (current.request_data or {}).get("background_review")
        if reviewed and reviewed["group"] != scope:
            current.result_data = {**current.result_data, "completion_delivery_pending": False}
            return None
        if current.kind == "segment" and scope and current.idempotency_key.startswith(scope + ":"):
            delivered = await db.scalar(select(VideoJob.id).where(
                VideoJob.session_id == session.id, VideoJob.user_id == current.user_id, VideoJob.kind == "compose",
                VideoJob.idempotency_key == scope + ":final", VideoJob.status == "completed",
                VideoJob.attached_message_id.is_not(None)).limit(1))
            if not delivered:
                request["origin_ref"] = {**(request.get("origin_ref") or {}),
                                         "entrypoint": "light_video_resume", "job_prefix": scope}
                if session.light_entry == "video" and fixed_template_for_form(session.light_production):
                    request["prompt"] = FIXED_TEMPLATE_RESUME_PROMPT
            if delivered:
                current.result_data = {**current.result_data, "completion_delivery_pending": False}
                return None
        return await accept_inbox_item_locked(db, session, **request)


async def _resume_reference(job) -> dict | None:
    """Keep the submitting intent; never assign an old video to a newer goal."""
    from sqlalchemy import JSON, select, type_coerce

    from assistant.scheduling import held_task_locked
    from db.base import get_db_session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.assistant import AssistantTask
    from db.models.session import Session
    from trajectory.jobs import CONTEXT_KEY

    async with get_db_session() as db:
        session = await db.scalar(select(Session).where(
            Session.id == job.session_id, Session.user_id == job.user_id, Session.is_deleted.is_(False)))
        if session is None or await held_task_locked(db, session) is not None:
            return None
        task = await db.scalar(select(AssistantTask).where(AssistantTask.execution_session_id == session.id))
        if task is None:
            return {}
        if task.archived_at is not None:
            return None
        from assistant.blocking import blocked_by_locked
        if await blocked_by_locked(db, session) is not None:
            # A card owns the turn: a wake now would be closed unrun and the video never shown. It is swept
            # again and handed over once the card is handled.
            return None
        query = select(AgentInboxItem).where(
            AgentInboxItem.session_id == session.id, AgentInboxItem.user_id == job.user_id,
            AgentInboxItem.state.in_(("claimed", "settled")),
            AgentInboxItem.claimed_at <= job.created_at,
            type_coerce(AgentInboxItem.origin_ref, JSON)["task_id"].as_string() == task.id,
            type_coerce(AgentInboxItem.origin_ref, JSON)["intent_revision"].as_integer() > 0,
        )
        trace = (job.request_data or {}).get(CONTEXT_KEY) or {}
        if trace.get("run_id") and trace.get("generation"):
            query = query.where(AgentInboxItem.run_id == trace["run_id"],
                                AgentInboxItem.generation == trace["generation"])
        source = await db.scalar(query.order_by(
            AgentInboxItem.claimed_at.desc(), AgentInboxItem.id.desc()).limit(1))
        ref = source.origin_ref if source is not None else {}
        if ref.get("intent_revision") != task.intent_revision:
            return MOVED_ON if source is not None else None
        return {"task_id": task.id, "intent_revision": ref["intent_revision"],
                "source_refs": ref.get("source_refs", []), "video_job_id": job.id}


async def _reclaim_stale_finalizing(job_id: str) -> bool:
    from sqlalchemy import update

    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        result = await db.execute(
            update(VideoJob)
            .where(VideoJob.id == job_id, VideoJob.status == "finalizing")
            .values(
                status="transfer_failed",
                error="recovering a stale OSS finalization",
                updated_at=datetime.now(timezone.utc),
            )
        )
        if result.rowcount == 1:
            from trajectory.jobs import record_job_in_tx
            job = await db.get(VideoJob, job_id, populate_existing=True)
            await record_job_in_tx(db, job)
    return result.rowcount == 1


async def _load(job_id: str):
    from db.base import get_db_session
    from db.models.video_job import VideoJob

    async with get_db_session() as db:
        return await db.get(VideoJob, job_id)


def _recovery_context(job):
    # No message_id: finalization completes OSS and business tables, while chat
    # attachment still happens on the next tool call that sees the job.
    from tool.tool import ToolContext

    from trajectory import TraceContext
    from trajectory.jobs import CONTEXT_KEY
    saved = (job.request_data or {}).get(CONTEXT_KEY)
    trace = TraceContext.from_dict(saved) if saved else None
    return ToolContext(session_id=job.session_id or "", user_id=job.user_id,
                       workspace_id=trace.workspace_id or "" if trace else "", trace_context=trace)


def _age_seconds(dt: datetime | None) -> float:
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds()
