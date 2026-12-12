"""Durable merchant generation for editions with more than one motion segment."""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import JSON, and_, or_, select, type_coerce

from agent.driver import LeaseLostError
from core.log import create_logger
from db.base import get_db_session
from db.models.video_job import VideoJob
from light import motion_adaptation as motion
from light import motion_voice
from light.media_motion_spec import MAX_SEGMENTS, motion_segment_prompt, whitebox_prompt_with_rhythm
from light.mode import LightError
from question.runtime import RunRevoked
from tool.tool import ToolContext, ToolResult
from video import ready

TERMINAL = ready.TERMINAL
PARENT_ID_PREFIX = "motion_batch_"
_DISPATCH_STALE_AFTER = timedelta(minutes=3)
_NOT_DISPATCHED = "此片段未发送到视频服务。请确认后只重做这一段。"
log = create_logger(__name__)
_admissions_scan_after: tuple[datetime, str] | None = None
_ADMISSIONS_PER_SWEEP = 10
_SOUNDTRACK_RECOVERY_LIMIT = 2
_soundtrack_recoveries: dict[str, asyncio.Task] = {}
_soundtrack_scan_after: tuple[str, str] | None = None
_pending_delivery_writes: dict[str, tuple[str, str]] = {}
_assembly_lease_releases: set[asyncio.Task] = set()
_ASSEMBLY_CONTROL = (RunRevoked, LeaseLostError, asyncio.CancelledError)
_ASSEMBLY_RETRY_SECONDS = (120, 300)


def _take_seconds(takes: list[dict]) -> list[int]:
    # Batches approved before takes could be shorter recorded no other length.
    return [int(take["request"].get("duration") or 15) for take in takes]
_ASSEMBLY_SLOW_INTERVAL = timedelta(hours=1)
_ASSEMBLY_SLOW_WINDOW = timedelta(hours=24)
_ASSEMBLY_INTERRUPTED = "MOTION_ASSEMBLY_UNAVAILABLE"
_DELIVERY_FAILED = "已生成的片段已保留。你可以要求继续拼接原片段，不需要重新付费生成。"


def is_batch(edition: dict | None) -> bool:
    return bool(edition and len(edition["motion_spec"]["segments"]) > 1)


def take_key(prefix: str, take: dict) -> str:
    return f"{prefix}:motion:{take['request']['shot']}:{take['attempt']}"


def final_key(prefix: str) -> str:
    return prefix + ":motion-final"


def _wake_key(parent_id: str, attempt: str) -> str:
    # Inbox client IDs are limited to 64 characters, including any retry suffix.
    return f"vjob:{parent_id}:{attempt[-12:]}"


def approved_take(form: dict, key: str | None) -> dict | None:
    prefix = (form.get("run") or {}).get("job_prefix")
    approved = motion.state(form).get("approved_request") or {}
    pending = approved.get("pending", [])
    return next((take for take in approved.get("takes", [])
                 if take["request"]["shot"] in pending and take_key(prefix, take) == key), None)


async def jobs_for(db, session_id: str, user_id: str, prefix: str, takes: list[dict], *, lock: bool = False) -> dict[str, VideoJob]:
    keys = [take_key(prefix, take) for take in takes]
    query = select(VideoJob).where(
        VideoJob.session_id == session_id, VideoJob.user_id == user_id, VideoJob.kind == "segment",
        VideoJob.idempotency_key.in_(keys),
    ).order_by(VideoJob.id)
    rows = await db.scalars(query.with_for_update() if lock else query)
    return {job.idempotency_key: job for job in rows}


async def parent_for(db, session_id: str, user_id: str, prefix: str, *, lock: bool = False) -> VideoJob | None:
    query = select(VideoJob).where(
        VideoJob.session_id == session_id, VideoJob.user_id == user_id, VideoJob.kind == "render",
        VideoJob.idempotency_key == final_key(prefix),
    )
    return await db.scalar(query.with_for_update() if lock else query)


def is_child(job: VideoJob) -> bool:
    return getattr(job, "kind", None) == "segment" and bool((getattr(job, "request_data", None) or {}).get("motion_batch"))


def withhold_retry(job: VideoJob) -> bool:
    from light import motion_render

    return motion_render.failure_reason(job) in {"submission_unknown", "clip_check_unavailable"}


def _missing_takes(approved: dict, prefix: str, jobs: dict, parent: VideoJob | None) -> list[dict]:
    errors = (parent.result_data or {}).get("admission_errors", {}) if parent else {}
    return [take for take in approved["takes"] if take["request"]["shot"] in approved["pending"]
            and take_key(prefix, take) not in jobs and take_key(prefix, take) not in errors]


def _set_holds(parent: VideoJob, amounts: dict[str, str]) -> None:
    from billing.denomination import video_ratio

    prior = parent.request_data or {}
    basis = ((prior.get("billing_quote") or {}).get("snapshot") or {}).get("credits_per_cny") if prior.get("motion_balance_holds") else None
    total = str(sum(map(Decimal, amounts.values()), Decimal(0)))
    parent.request_data = {
        **prior, "motion_balance_holds": amounts, "balance_hold": total,
        "billing_quote": {"credits": total, "snapshot": {"credits_per_cny": basis or str(video_ratio())}},
    }


def take_reserved_hold(parent: VideoJob, key: str, credits: str | None) -> bool:
    from light.motion_render import prices_equal

    amounts = dict(parent.request_data.get("motion_balance_holds") or {})
    if key not in amounts or not prices_equal(amounts[key], credits):
        return False
    amounts.pop(key)
    _set_holds(parent, amounts)
    return True


def definitely_not_sent(job: VideoJob) -> bool:
    return bool(
        job.status == "submitting" and not job.provider_task_id
        and (job.request_data or {}).get("motion_dispatch_fence") is True
        and not (job.result_data or {}).get("provider_send_started")
    )


async def claim_child_dispatch(ctx, job: VideoJob, *, waiting_task_id: str | None = None) -> bool:
    """Fence the provider send with the same lock order as batch cancellation."""
    from light import motion_render, production
    from trajectory.jobs import record_job_in_tx
    from video import h3_queue

    prefix = job.request_data["motion_batch"]
    async with get_db_session() as db:
        try:
            session = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        except LightError as exc:
            if waiting_task_id is None or exc.code != "LIGHT_PRODUCTION_NOT_FOUND":
                raise
            session = None
        parent = await parent_for(db, ctx.session_id, ctx.user_id, prefix, lock=True)
        child = await db.get(VideoJob, job.id, with_for_update=True)
        if child is None:
            return False
        request = child.request_data or {}
        approved = (
            session is not None and parent is not None and parent.status == "in_progress"
            and motion_render.approval_matches(
                session.light_production, child.idempotency_key, request.get("motion_approval_hash"),
                (request.get("billing_quote") or {}).get("credits"),
            )
        )
        if waiting_task_id is not None:
            if not h3_queue.is_waiting_task(child, waiting_task_id):
                return False
            if not approved:
                await h3_queue.cancel_waiting_in_tx(db, child, ctx.workspace_id)
                return False
            child.status, child.error = "submitting", None
        elif not approved or not definitely_not_sent(child):
            return False
        child.result_data = {**(child.result_data or {}), "provider_send_started": True}
        child.updated_at = datetime.now(timezone.utc)
        if waiting_task_id is not None:
            await record_job_in_tx(db, child)
        return True


def _complete(takes: list[dict], jobs: dict) -> bool:
    return len(jobs) == len(takes) and all(job.status == "completed" for job in jobs.values())


async def submit(ctx, form: dict) -> ToolResult:
    from billing.media import InsufficientMediaCredits, hold_for_submit
    from core.identifier import ascending
    from light import motion_admissions, motion_render, production
    from tool import video_production as video

    approved = motion.state(form).get("approved_request") or {}
    takes = approved.get("takes")
    prefix = form["run"]["job_prefix"]
    if not takes:
        raise motion_render.ApprovalRequired("请先确认所有片段及合计积分。")

    def paused_receipt(parent, shots, *, partially_sent=False):
        prior = _receipt(parent) if parent else None
        numbers = "、".join(map(str, shots))
        output = f"{motion_admissions.MESSAGE}\n本次未发送片段 {numbers}。暂停期间无需重试。"
        if prior:
            output += f"\n已有批次 {prior.output}"
        return ToolResult.failure(
            "动作模板暂时暂停", output, motion_admissions.CODE, paused_shots=shots,
            submission_outcome="partial" if partially_sent else "not_sent", do_not_resubmit=True,
            **(prior.metadata if prior else {}),
        )

    def prior_or_paused_receipt(parent, missing):
        if parent and (not missing or parent.status == "completed" or (
            parent.status == "cancelled" and (parent.result_data or {}).get("cancelled_approval") == video.content_hash(approved)
        )):
            return _receipt(parent)
        if motion_admissions.paused():
            return paused_receipt(parent, [take["request"]["shot"] for take in missing])
        if parent and (parent.result_data or {}).get("dispatching"):
            return _receipt(parent)
        return None

    async with get_db_session() as db:
        row = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        current = motion.state(row.light_production)
        if current.get("approved_request") != approved or row.light_production["run"]["job_prefix"] != prefix:
            raise motion_render.ApprovalRequired("改编已更改，请在当前会话确认后再提交。")
        parent = await parent_for(db, ctx.session_id, ctx.user_id, prefix)
        jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes)
        missing = _missing_takes(approved, prefix, jobs, parent)
        if receipt := prior_or_paused_receipt(parent, missing):
            return receipt
    # The remaining budget applies to the whole fan-out, not each parallel observer.
    remaining = await video.remaining_daily_submits(ctx) if missing else None
    if remaining is not None and len(missing) > remaining:
        return ToolResult.failure("今日视频额度不足", f"本次需生成 {len(missing)} 段，今日剩余 {remaining} 次。",
                                  "motion_daily_limit")
    # Check the whole unsubmitted portion before dispatching any part of it.
    for take in missing:
        validated = await video.validate_motion(video.MotionTake(**take["request"]), ctx)
        if not (validated.metadata or {}).get("valid"):
            return validated
        price = (validated.metadata["quote"] or {}).get("credits")
        if not motion_render.prices_equal(price, take["credits"]):
            raise motion_render.QuoteChanged("分段报价已更新，请重新确认本次要生成的片段。")

    async def new_cost(db):
        if motion_admissions.paused():
            return Decimal(0)
        current_parent = await parent_for(db, ctx.session_id, ctx.user_id, prefix)
        if current_parent and ((current_parent.result_data or {}).get("dispatching") or current_parent.status == "completed"):
            return Decimal(0)
        current_jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes)
        return sum((Decimal(take["credits"]) for take in _missing_takes(approved, prefix, current_jobs, current_parent)),
                   Decimal(0))

    try:
        # Reuse the ordinary workspace lock, but persist a hold for the entire
        # batch before any worker can send. Child creation transfers its slice
        # to the child row in one transaction, so other submissions see it once.
        async with hold_for_submit(ctx.session_id, credits=new_cost, step="分段视频生成",
                                   already_admitted=not missing) as balance_db:
            async with (nullcontext(balance_db) if balance_db is not None else get_db_session()) as db:
                row = await production._lock(
                    db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence,
                    write_started=balance_db is not None,
                )
                current = motion.state(row.light_production)
                if current.get("approved_request") != approved or row.light_production["run"]["job_prefix"] != prefix:
                    raise motion_render.ApprovalRequired("改编已更改，请在当前会话确认后再提交。")
                parent = await parent_for(db, ctx.session_id, ctx.user_id, prefix, lock=True)
                current_jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes)
                missing = _missing_takes(approved, prefix, current_jobs, parent)
                if receipt := prior_or_paused_receipt(parent, missing):
                    return receipt
                now = datetime.now(timezone.utc)
                if parent is None:
                    parent = VideoJob(id=ascending(PARENT_ID_PREFIX.rstrip("_")), user_id=ctx.user_id, session_id=ctx.session_id,
                                      project_id=ctx.project_id or None, kind="render", idempotency_key=final_key(prefix),
                                      model=takes[0]["request"]["model"], status="in_progress", result_data={},
                                      created_at=now, updated_at=now,
                                      request_data={"motion_batch": prefix, "submit_run_id": ctx.run_id})
                    db.add(parent)
                if not missing:
                    return _receipt(parent)
                _set_holds(parent, {take_key(prefix, take): take["credits"] for take in missing})
                parent.status, parent.error, parent.completed_at = "in_progress", None, None
                parent.updated_at = now
                dispatch_id = ascending("motion_dispatch")
                parent.result_data = {**(parent.result_data or {}), "dispatching": dispatch_id,
                                      "delivery_wake_key": _wake_key(parent.id, dispatch_id)}
                parent_id = parent.id
                concurrent = db.bind.dialect.name != "sqlite"
    except InsufficientMediaCredits as exc:
        return ToolResult.failure("积分不足，分段视频未提交", str(exc), exc.code,
                                  submission_outcome="not_sent", required_credits=str(exc.required),
                                  available_credits=str(exc.available))

    child_ctx = replace(ctx, transient_output=True, _on_output=None)

    async def dispatch(take):
        return await video.execute_generate(
            video.MotionTake(action="submit", idempotency_key=take_key(prefix, take), **take["request"]), child_ctx,
        )

    # SQLite test and desktop builds can share a single writer (or connection).
    # The production PostgreSQL path sends the independent clips concurrently.
    results = (await asyncio.gather(*(dispatch(take) for take in missing)) if concurrent
               else [await dispatch(take) for take in missing])
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id, with_for_update=True)
        if (parent.result_data or {}).get("dispatching") != dispatch_id:
            return _receipt(parent)
        jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes)
        failures = dict((parent.result_data or {}).get("admission_errors", {}))
        paused_shots = []
        for take, result in zip(missing, results, strict=True):
            key = take_key(prefix, take)
            if key not in jobs:
                if result.metadata.get("failure_code") == motion_admissions.CODE:
                    # The existing approval still authorizes this take once admissions resume.
                    paused_shots.append(take["request"]["shot"])
                elif result.output:
                    failures[key] = result.output
        parent.result_data = {**(parent.result_data or {}), "admission_errors": failures, "dispatching": False}
        _set_holds(parent, {})
        if paused_shots:
            return paused_receipt(parent, paused_shots,
                                  partially_sent=any(take_key(prefix, take) in jobs for take in missing))
        return _receipt(parent)


def _receipt(parent: VideoJob) -> ToolResult:
    from light.motion_soundtrack import fallback_notice

    result = getattr(parent, "result_data", None) or {}
    if parent.status == "failed" and (failure := result.get("assembly_delivery_failure")):
        return ToolResult.failure("整条成片暂未交付", parent.error or _DELIVERY_FAILED, failure["code"],
                                  job_id=parent.id, status=parent.status, preserve_output=True)
    fallback = result.get("soundtrack_fallback")
    output = f"job_id={parent.id} status={parent.status}"
    if fallback:
        output += f"\n{fallback_notice()}"
    return ToolResult(title="动作模板分段生成", output=output,
                      metadata={"job_id": parent.id, "status": parent.status,
                                **({"soundtrack_fallback": True} if fallback else {})})


def _assembly_attempts(parent, asset_ids: list[str]) -> dict:
    processing = (parent.result_data or {}).get("soundtrack_processing") or {}
    return dict(processing) if processing.get("asset_ids") == asset_ids else {"asset_ids": asset_ids}


def _save_assembly_attempts(parent, attempts: dict) -> None:
    parent.result_data = {**(parent.result_data or {}), "soundtrack_processing": attempts}
    parent.updated_at = datetime.now(timezone.utc)


def _delivery_exhausted(attempts: dict) -> bool:
    return bool(attempts.get("delivery_exhausted_at"))


def _start_slow_delivery_retries(attempts: dict, now: datetime) -> None:
    attempts["delivery_retry_deadline"] = (now + _ASSEMBLY_SLOW_WINDOW).isoformat()
    attempts["next_retry_at"] = (now + _ASSEMBLY_SLOW_INTERVAL).isoformat()


def _schedule_delivery_failure(attempts: dict, code: str, now: datetime) -> None:
    if _delivery_exhausted(attempts):
        # A failed terminal write retries only the receipt, with no new render.
        attempts["next_retry_at"] = (now + timedelta(seconds=_ASSEMBLY_RETRY_SECONDS[0])).isoformat()
        return
    failures = attempts.get("delivery_failures", 0) + 1
    attempts["delivery_failures"], attempts["delivery_error"] = failures, code
    if failures <= len(_ASSEMBLY_RETRY_SECONDS):
        attempts["next_retry_at"] = (now + timedelta(seconds=_ASSEMBLY_RETRY_SECONDS[failures - 1])).isoformat()
    elif not (deadline := attempts.get("delivery_retry_deadline")):
        _start_slow_delivery_retries(attempts, now)
    elif now < (end := datetime.fromisoformat(deadline)):
        attempts["next_retry_at"] = min(now + _ASSEMBLY_SLOW_INTERVAL, end).isoformat()
    else:
        # Only an observed failure after the full slow window can end it.
        attempts["delivery_exhausted_at"] = now.isoformat()
        attempts["next_retry_at"] = (now + timedelta(seconds=_ASSEMBLY_RETRY_SECONDS[0])).isoformat()


async def _cancel_old_delivery_wake(db, session, key: str, now: datetime) -> None:
    from db.models.agent_inbox import AgentInboxItem
    from session.agent_event_log import append_agent_event_locked, ensure_surface_seed_locked

    wakes = (await db.scalars(select(AgentInboxItem).where(
        AgentInboxItem.session_id == session.id, AgentInboxItem.user_id == session.user_id,
        AgentInboxItem.state == "accepted", AgentInboxItem.origin == "system_recovery",
        or_(AgentInboxItem.client_id == key, AgentInboxItem.client_id.startswith(key + ":", autoescape=True)),
    ).order_by(AgentInboxItem.id).with_for_update())).all()
    if not wakes:
        return
    await ensure_surface_seed_locked(db, session)
    reason = "The same motion batch was reopened for assembly."
    for wake in wakes:
        wake.state = wake.outcome = "canceled"
        wake.error = {"message": reason}
        wake.canceled_at = wake.updated_at = now
        await append_agent_event_locked(db, session, kind="inbox.canceled",
                                        payload={"item_id": wake.id, "state": "canceled", "reason": reason},
                                        idempotency_key=f"inbox:{wake.id}:canceled")


async def reset_delivery_retry(db, session, parent: VideoJob, *, now: datetime) -> bool:
    """Schedule assembly of the same clips under the caller's Session → batch locks."""
    from light import motion_assembly, motion_clip_review
    from session.policy import active_membership
    from tool.video_production import content_hash

    unavailable = LightError("MOTION_BATCH_RETRY_UNAVAILABLE", "当前制作没有可继续拼接的完整片段。", 409)
    form = session.light_production or {}
    approved = motion.state(form).get("approved_request") or {}
    takes = approved.get("takes") or []
    prefix = (form.get("run") or {}).get("job_prefix")
    request, result = parent.request_data or {}, dict(parent.result_data or {})
    if (not prefix or not 2 <= len(takes) <= MAX_SEGMENTS or not is_batch(motion.pinned(form)) or session.is_deleted
            or parent.session_id != session.id or parent.user_id != session.user_id or parent.kind != "render"
            or request.get("motion_batch") != prefix or parent.idempotency_key != final_key(prefix)
            or not await db.scalar(select(active_membership(session.user_id, session.workspace_id)))):
        raise unavailable
    if parent.status == "completed" and parent.output_asset_id:
        return False
    terminal = parent.status == "failed" and bool(result.get("assembly_delivery_failure"))
    if (not terminal and parent.status != "in_progress" or parent.output_asset_id or parent.attached_message_id
            or result.get("dispatching") or result.get("failed_segments")):
        raise unavailable
    jobs = await jobs_for(db, session.id, session.user_id, prefix, takes, lock=True)
    if not _complete(takes, jobs):
        raise unavailable
    ordered_jobs = [jobs[take_key(prefix, take)] for take in takes]
    asset_ids = [job.output_asset_id for job in ordered_jobs]
    bad_ids = set(result.get("bad_clip_ids") or [])
    if (not all(asset_ids) or len(set(asset_ids)) != len(asset_ids) or any(
        job.id in bad_ids or (job.request_data or {}).get("motion_batch") != prefix
        or (job.request_data or {}).get("motion_approval_hash") != content_hash(take["request"])
        or (job.result_data or {}).get("motion_failure") in {"bad_segment", "clip_check_unavailable"}
        or ((job.result_data or {}).get(motion_clip_review.KEY) or {}).get("status") in {"pending", "retry_requested", "bad"}
        for job, take in zip(ordered_jobs, takes, strict=True)
    )):
        raise unavailable
    scope = ToolContext(session_id=session.id, user_id=session.user_id, workspace_id=session.workspace_id)
    try:
        sources = await motion_assembly._inputs(db, scope, asset_ids)
    except LightError as exc:
        raise unavailable from exc
    if any(not key or (size is not None and size <= 0) for key, size in sources):
        raise unavailable

    attempts = dict(result.get("soundtrack_processing") or {})
    if attempts.get("asset_ids", asset_ids) != asset_ids:
        raise unavailable
    stamp = now.isoformat()
    if not terminal:
        if (not attempts.get("delivery_failures") or (attempts.get("next_retry_at") or "") <= stamp
                or (attempts.get("lease_until") or "") > stamp):
            return False
    else:
        wake_key = result.pop("delivery_wake_key", None) or f"vjob:{parent.id}"
        await _cancel_old_delivery_wake(db, session, wake_key, now)
        result.pop("assembly_delivery_failure")
        result["completion_delivery_pending"] = False
        parent.status, parent.error, parent.completed_at = "in_progress", None, None
        for field in ("delivery_failures", "delivery_error", "delivery_retry_deadline", "delivery_exhausted_at"):
            attempts.pop(field, None)
    for field in ("lease", "lease_until", "lease_outcome"):
        attempts.pop(field, None)
    result["soundtrack_processing"] = {**attempts, "asset_ids": asset_ids, "next_retry_at": stamp}
    parent.result_data, parent.updated_at = result, now
    return True


async def _claim_assembly(ctx, parent_id, approved, asset_ids, claim):
    from light import motion_soundtrack, production

    async with get_db_session() as db:
        session = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        parent = await db.get(VideoJob, parent_id, with_for_update=True)
        result = parent.result_data or {}
        if (parent.status in {"completed", "cancelled"} or result.get("dispatching")
                or parent.status == "failed" and result.get("assembly_delivery_failure")
                or motion.state(session.light_production).get("approved_request") != approved):
            return None, parent
        attempts = _assembly_attempts(parent, asset_ids)
        now = datetime.now(timezone.utc)
        if not motion_soundtrack.retry_due(attempts, now):
            return None, parent
        # An expired claim alone says nothing about the last render outcome.
        for field in ("lease", "lease_until", "lease_outcome"):
            attempts.pop(field, None)
        if attempts.get("delivery_failures", 0) > len(_ASSEMBLY_RETRY_SECONDS) and not attempts.get("delivery_retry_deadline"):
            # Older code stopped after the fast attempts. A queued job from
            # that code receives a full slow window when it is recovered.
            _start_slow_delivery_retries(attempts, now)
            _save_assembly_attempts(parent, attempts)
            return None, parent
        attempts.update(lease=claim, lease_until=(now + motion_soundtrack.MIX_LEASE).isoformat(),
                        next_retry_at=now.isoformat())
        _save_assembly_attempts(parent, attempts)
        parent.status, parent.error, parent.completed_at = "in_progress", None, None
        return attempts, parent


async def _record_soundtrack_failure(ctx, parent_id: str, asset_ids: list[str], lease: str, error) -> bool:
    from light.motion_soundtrack import schedule_mix_retry
    from session.internal_parts import begin_session_write

    await ctx.assert_run_current()
    async with get_db_session() as db:
        await begin_session_write(db)
        parent = await db.get(VideoJob, parent_id, with_for_update=True)
        attempts = _assembly_attempts(parent, asset_ids)
        if attempts.get("lease") != lease or parent.status != "in_progress":
            raise LightError("MOTION_BATCH_STALE", "制作已变更，请继续当前制作。", 409)
        fallback = schedule_mix_retry(attempts, error, datetime.now(timezone.utc))
        _save_assembly_attempts(parent, attempts)
        return fallback


async def _retry_assembly_delivery(ctx, parent_id, lease, code):
    """Keep delivery retry accounting separate from the original-audio policy."""
    await ctx.assert_run_current()
    parent = await _write_delivery_failure(parent_id, lease, code)
    if parent is None:
        raise LightError("MOTION_BATCH_STALE", "制作已变更，请继续当前制作。", 409)
    return parent


async def _write_delivery_failure(parent_id, lease, code, *, release=False):
    from session.internal_parts import begin_session_write

    async with get_db_session() as db:
        await begin_session_write(db)
        parent = await db.get(VideoJob, parent_id, with_for_update=True)
        if parent is None:
            return None
        attempts = dict((parent.result_data or {}).get("soundtrack_processing") or {})
        if attempts.get("lease") != lease or parent.status != "in_progress":
            return None
        if attempts.get("lease_outcome") != "delivery" or (_delivery_exhausted(attempts) and not release):
            _schedule_delivery_failure(attempts, code, datetime.now(timezone.utc))
        if release:
            for field in ("lease", "lease_until", "lease_outcome"):
                attempts.pop(field, None)
        else:
            attempts["lease_outcome"] = "delivery"
        _save_assembly_attempts(parent, attempts)
        return parent


async def _flush_pending_delivery_writes() -> None:
    # Only an observed error writes this queue. Persist it against the same
    # claim before counting, so a restarted or superseding worker cannot guess.
    pending = list(_pending_delivery_writes.items())[:_SOUNDTRACK_RECOVERY_LIMIT]
    for parent_id, evidence in pending:
        if _pending_delivery_writes.get(parent_id) != evidence:
            continue
        try:
            await _write_delivery_failure(parent_id, *evidence, release=True)
        except _ASSEMBLY_CONTROL:
            raise
        except Exception as exc:
            if _pending_delivery_writes.get(parent_id) == evidence:
                # Rotate an unavailable row so other writes still get a turn.
                del _pending_delivery_writes[parent_id]
                _pending_delivery_writes[parent_id] = evidence
            log.warning(f"Motion batch assembly {parent_id} failure write still unavailable: {type(exc).__name__}")
        else:
            if _pending_delivery_writes.get(parent_id) == evidence:
                del _pending_delivery_writes[parent_id]


async def _require_assembly_current(ctx, parent_id, approved, lease):
    from db.models.session import Session
    from session.policy import active_membership

    async with get_db_session() as db:
        session = await db.scalar(select(Session).where(
            Session.id == ctx.session_id, Session.user_id == ctx.user_id, Session.workspace_id == ctx.workspace_id,
            Session.is_deleted.is_(False), active_membership(Session.user_id, Session.workspace_id),
        ))
        parent = await db.get(VideoJob, parent_id)
        attempts = (parent.result_data or {}).get("soundtrack_processing") or {}
        if (not session or motion.state(session.light_production).get("approved_request") != approved
                or parent.status != "in_progress" or attempts.get("lease") != lease):
            raise LightError("MOTION_BATCH_STALE", "制作已变更，请继续当前制作。", 409)


async def _release_assembly(parent_id, lease, *, pending):
    from session.internal_parts import begin_session_write

    async with get_db_session() as db:
        await begin_session_write(db)
        parent = await db.get(VideoJob, parent_id, with_for_update=True)
        attempts = dict((parent.result_data or {}).get("soundtrack_processing") or {})
        if attempts.get("lease") == lease:
            attempts.pop("lease")
            attempts.pop("lease_until", None)
            attempts.pop("lease_outcome", None)
            if not pending:
                attempts.pop("next_retry_at", None)
            _save_assembly_attempts(parent, attempts)


async def _release_assembly_with_logging(parent_id, lease, *, pending) -> None:
    try:
        await _release_assembly(parent_id, lease, pending=pending)
    except _ASSEMBLY_CONTROL:
        raise
    except Exception as exc:
        log.warning(f"Motion batch assembly {parent_id} lease release failed: {type(exc).__name__}")


async def _release_assembly_safely(parent_id, lease, *, pending, interrupted) -> None:
    release = asyncio.create_task(_release_assembly_with_logging(parent_id, lease, pending=pending or interrupted))
    _assembly_lease_releases.add(release)
    release.add_done_callback(_assembly_lease_releases.discard)
    release.add_done_callback(_observe_recovery_task)
    try:
        await asyncio.shield(release)
    except _ASSEMBLY_CONTROL:
        # Another stop can interrupt the wait, but must not stop the CAS or
        # replace the control exception already being propagated to the caller.
        if not interrupted:
            raise


def _assembly_waiting(parent, *, retained_lease=False) -> ToolResult:
    attempts = (parent.result_data or {}).get("soundtrack_processing") or {}
    return ToolResult(title="正在处理分段成片", output="系统会自动继续处理已生成的片段。",
                      metadata={"job_id": parent.id, "still_running": True,
                                "next_retry_at": attempts.get("lease_until" if retained_lease else "next_retry_at")})


def _assembly_scope_changed(error: Exception) -> bool:
    return type(error) is LookupError or isinstance(error, LightError) and error.code in {
        "LIGHT_PRODUCTION_NOT_FOUND", "MOTION_ASSEMBLY_SCOPE", "MOTION_BATCH_STALE",
    }


async def parent_for_wait(ctx, args) -> VideoJob | None:
    from db.models.session import Session

    if not getattr(ctx, "session_id", None) or not getattr(ctx, "workspace_id", None):
        return None
    async with get_db_session() as db:
        row = await db.get(Session, ctx.session_id)
        if row is None or row.is_deleted or (row.user_id, row.workspace_id) != (ctx.user_id, ctx.workspace_id):
            return None
        form = row.light_production or {}
        prefix = (form.get("run") or {}).get("job_prefix")
        if not prefix or not is_batch(motion.pinned(form)):
            return None
        parent = await parent_for(db, ctx.session_id, ctx.user_id, prefix)
        ids = list(dict.fromkeys(args.job_ids + ([args.job_id] if args.job_id else [])))
        if not ids or (parent and ids == [parent.id]):
            return parent
        jobs = await db.scalars(select(VideoJob).where(
            VideoJob.id.in_(ids), VideoJob.session_id == ctx.session_id, VideoJob.user_id == ctx.user_id,
            VideoJob.kind == "segment", VideoJob.idempotency_key.startswith(prefix + ":motion:", autoescape=True),
        ))
        return parent if len(jobs.all()) == len(ids) else None


async def await_result(ctx, parent: VideoJob, *, background: bool = False) -> ToolResult:
    from db.models.session import Session
    from light import motion_assembly, motion_render, motion_soundtrack, production
    from tool import video_production as video

    prefix = parent.request_data["motion_batch"]
    if parent.status == "in_progress" and _stale(parent, datetime.now(timezone.utc)):
        parent = await _recover_admission(parent, datetime.now(timezone.utc))
    async with get_db_session() as db:
        row = await db.get(Session, ctx.session_id)
        form = (row.light_production or {}) if row else {}
        pinned = motion.pinned(form)
        if (form.get("run") or {}).get("job_prefix") != prefix or not is_batch(pinned):
            return ToolResult.failure("动作模板已变更", "请继续当前制作。", "motion_batch_stale")
        approved = motion.state(form).get("approved_request") or {}
        takes = approved.get("takes")
        if not takes:
            return ToolResult.failure("动作模板已变更", "请继续当前制作。", "motion_batch_stale")
        jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes)
    if parent.status == "cancelled":
        if not _complete(takes, jobs):
            return _receipt(parent)
        # Accept already paid results from older cancellations as well.
        async with get_db_session() as db:
            session = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
            parent = await db.get(VideoJob, parent.id, with_for_update=True)
            if (motion.state(session.light_production).get("approved_request") != approved
                    or not _complete(takes, await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes, lock=True))):
                return _receipt(parent)
            if parent.status == "cancelled":
                parent.status, parent.error, parent.completed_at = "in_progress", None, None
    if parent.status != "completed":
        if parent.status == "failed" and (parent.result_data or {}).get("assembly_delivery_failure"):
            if not background:
                await ready.acknowledge_failure(parent)
            return _receipt(parent)
        if (parent.result_data or {}).get("dispatching"):
            return ToolResult(title="分段视频正在提交", output="还有片段正在提交。请稍后检查此制作。",
                              metadata={"job_id": parent.id, "still_running": True})
        active = [job.id for job in jobs.values() if job.status not in TERMINAL]
        if active:
            if background:
                return _receipt(parent)
            waited = await ready.wait_for_ready("segment", active, ctx, all_ready=True)
            if isinstance(waited, ToolResult):
                return waited
            jobs.update({job.idempotency_key: job for job in waited})

        failures = []
        ordered_assets = []
        for number, take in enumerate(takes, 1):
            retry_blocked = False
            key = take_key(prefix, take)
            job = jobs.get(key)
            if job and job.status == "completed":
                if job.id not in (parent.result_data or {}).get("bad_clip_ids", []):
                    ordered_assets.append(job.output_asset_id)
                    continue
                failures.append({"shot": number, "reason": motion_render.FAILURE_MESSAGES["bad_segment"],
                                 "submission_unknown": False})
                continue
            if job:
                reason = motion_render.failure_feedback(job) or job.error or motion_render.FAILURE_MESSAGES["submission_unknown"]
                failure_reason = motion_render.failure_reason(job)
                unknown = failure_reason == "submission_unknown" or job.status not in TERMINAL
                retry_blocked = failure_reason == "clip_check_unavailable"
            else:
                recorded = (parent.result_data or {}).get("admission_errors", {})
                reason = recorded.get(key) or "这一段尚未提交。可继续提交已确认的制作。"
                unknown = False
            failures.append({"shot": number, "reason": reason, "submission_unknown": unknown,
                             **({"retry_blocked": True} if retry_blocked else {})})
        if failures:
            await _finish(ctx, parent, approved, jobs, failures=failures, notify_failure=background)
            message = "\n".join(f"第 {item['shot']} 段：{item['reason']}" for item in failures)
            return ToolResult.failure("部分片段未完成", message, "motion_segments_failed", preserve_output=True,
                                      job_id=parent.id, segments=failures)
        claim = uuid4().hex
        lease, pending, release, interrupted = None, False, True, False
        try:
            try:
                attempts, parent = await _claim_assembly(ctx, parent.id, approved, ordered_assets, claim)
                if not attempts:
                    if parent.status == "completed" and not background:
                        await video._attach_completed(parent, ctx)
                    return _receipt(parent) if parent.status in TERMINAL else _assembly_waiting(parent)
                lease, pending = attempts["lease"], True
                if _delivery_exhausted(attempts):
                    terminal = await _finish(ctx, parent, approved, jobs, assembly_error=_DELIVERY_FAILED,
                                             soundtrack_lease=lease, notify_failure=True,
                                             delivery_error_code=attempts.get("delivery_error", _ASSEMBLY_INTERRUPTED))
                    pending = False
                    return _receipt(terminal)

                async def assert_current():
                    await _require_assembly_current(ctx, parent.id, approved, lease)

                soundtrack = {"assert_current": assert_current}
                if pinned["motion_spec"].get("use_original_soundtrack"):
                    try:
                        async with get_db_session() as db:
                            soundtrack["soundtrack"] = await motion_soundtrack.edition_source(db, pinned["id"])
                    except motion_soundtrack.UnavailableSoundtrack:
                        soundtrack["soundtrack_fallback"] = True
                    else:
                        async def record_failure(error):
                            return await _record_soundtrack_failure(ctx, parent.id, ordered_assets, lease, error)

                        soundtrack["on_soundtrack_failure"] = record_failure
                        if attempts.get("use_native"):
                            soundtrack["soundtrack_fallback"] = True
                asset = await motion_assembly.assemble(
                    ctx, ordered_assets, identity=parent.id, duration=sum(_take_seconds(takes)),
                    durations=_take_seconds(takes),
                    ratio=takes[0]["request"]["ratio"], private=False, **soundtrack,
                )
            except motion_assembly.BadSegment as exc:
                pending = False
                bad = jobs[take_key(prefix, takes[exc.number - 1])]
                failure = {"shot": exc.number, "reason": str(exc), "submission_unknown": False}
                await _finish(ctx, parent, approved, jobs, failures=[failure], rejected_clip=bad.id,
                              soundtrack_lease=lease, notify_failure=background)
                return ToolResult.failure("片段视频不完整", str(exc), exc.code, job_id=parent.id, segments=[failure])
            except (LightError, motion_soundtrack.SoundtrackError) as exc:
                if not lease or _assembly_scope_changed(exc):
                    raise
                code = getattr(exc, "code", _ASSEMBLY_INTERRUPTED)
                if code == "MOTION_ASSEMBLY_SOUNDTRACK":
                    async with get_db_session() as db:
                        return _assembly_waiting(await db.get(VideoJob, parent.id))
                retryable = (isinstance(exc, motion_soundtrack.SoundtrackError)
                             or code in {"MOTION_ASSEMBLY_ASSET", "MOTION_ASSEMBLY_CONFLICT", "MOTION_ASSEMBLY_PLAN"}
                             or code.startswith("MOTION_ASSEMBLY_") and exc.status in {503, 504})
                if retryable:
                    retry = await _retry_assembly_delivery(ctx, parent.id, lease, code)
                    if not _delivery_exhausted(_assembly_attempts(retry, ordered_assets)):
                        return _assembly_waiting(retry)
                pending = False
                if retryable or background:
                    terminal = await _finish(ctx, parent, approved, jobs, assembly_error=f"{str(exc)} {_DELIVERY_FAILED}",
                                             soundtrack_lease=lease, notify_failure=True, delivery_error_code=code)
                    return _receipt(terminal)
                await _finish(ctx, parent, approved, jobs, assembly_error=str(exc), soundtrack_lease=lease)
                return ToolResult.failure("成片暂未拼接完成", str(exc),
                                          code, job_id=parent.id, retry_assembly=True)
            else:
                parent = await _finish(ctx, parent, approved, jobs, asset=asset, soundtrack_lease=lease)
                pending = False
        except _ASSEMBLY_CONTROL:
            interrupted, release = True, True
            raise
        except Exception as exc:
            if not lease or _assembly_scope_changed(exc):
                raise
            log.warning(f"Motion batch assembly {parent.id} interrupted: {type(exc).__name__}")
            release, pending = False, True
            updated = None
            try:
                updated = await _retry_assembly_delivery(ctx, parent.id, lease, _ASSEMBLY_INTERRUPTED)
                processing = _assembly_attempts(updated, ordered_assets)
                if not _delivery_exhausted(processing):
                    release = True
                    return _assembly_waiting(updated)
                terminal = await _finish(ctx, parent, approved, jobs, assembly_error=_DELIVERY_FAILED,
                                         soundtrack_lease=lease, notify_failure=True,
                                         delivery_error_code=processing.get("delivery_error", _ASSEMBLY_INTERRUPTED))
                release, pending = True, False
                return _receipt(terminal)
            except _ASSEMBLY_CONTROL:
                interrupted, release = True, True
                raise
            except Exception as recovery_error:
                if _assembly_scope_changed(recovery_error):
                    release = True
                    raise
                # A failed write is not a durable verdict. Let a later scan
                # write this observed failure while its original lease owns it.
                if updated is None:
                    _pending_delivery_writes[parent.id] = lease, _ASSEMBLY_INTERRUPTED
                log.warning(f"Motion batch assembly {parent.id} retry state unavailable: {type(recovery_error).__name__}")
                return _assembly_waiting(parent, retained_lease=True)
        finally:
            if release and (lease or interrupted):
                # A stop can arrive after the transaction commits but before
                # it returns. Only this attempt's token can release that row.
                await _release_assembly_safely(parent.id, lease or claim, pending=pending, interrupted=interrupted)
        if parent.status == "cancelled":
            return _receipt(parent)
    if not background:
        await video._attach_completed(parent, ctx)
    fallback = (parent.result_data or {}).get("soundtrack_fallback")
    message = "已拼接并交付整条视频。"
    if fallback:
        message += motion_soundtrack.fallback_notice()
    return ToolResult(title="动作模板成片已完成", output=message,
                      metadata={"job_id": parent.id, "asset_id": parent.output_asset_id, "delivered_as": "final",
                                **({"soundtrack_fallback": True} if fallback else {})})


async def _lock_bad_clip_charge(db, ctx, job_id):
    from billing.media import GENERATION_KIND
    from billing.meter import VIDEO
    from billing.service import lock_balance
    from db.models.billing import CreditLedger, UsageEvent

    debit = await db.scalar(select(CreditLedger).join(
        UsageEvent, UsageEvent.id == CreditLedger.reference_id,
    ).where(
        UsageEvent.idempotency_key == f"generate:{job_id}", UsageEvent.kind == GENERATION_KIND,
        UsageEvent.workspace_id == ctx.workspace_id, UsageEvent.user_id == ctx.user_id,
        UsageEvent.session_id == ctx.session_id, UsageEvent.status == "charged", UsageEvent.meter == VIDEO,
        CreditLedger.workspace_id == ctx.workspace_id, CreditLedger.meter == VIDEO,
        CreditLedger.idempotency_key == "usage:" + UsageEvent.id, CreditLedger.kind == "usage",
        CreditLedger.amount < 0,
    ))
    if debit is None:
        return None
    return debit, await lock_balance(db, ctx.workspace_id)


async def _reverse_bad_clip_charge(db, charge) -> bool:
    from billing.denomination import video_ratio
    from billing.service import post_ledger
    from db.models.billing import UsageEvent

    if charge is None:
        return False
    debit, account = charge
    event = await db.get(UsageEvent, debit.reference_id)
    # Another caller can reverse the charge while this one waits for the balance lock.
    if event.status != "charged":
        return False
    ratio = video_ratio()
    post_ledger(db, account, amount=-debit.amount * ratio / debit.credits_per_cny,
                kind="usage_reversal", reference_id=event.id, key=f"usage-reversal:{event.id}", ratio=ratio)
    event.status, event.credits = "reversed", Decimal(0)
    return True


async def reject_bad_clip(job, asset, *, reason: str, code: str, result: dict):
    """Settle a definitive inspection result, including a previously charged review retry."""
    from db.models.file_asset import FileAsset
    from session.internal_parts import begin_session_write
    from tool.tool import ToolContext
    from trajectory.jobs import record_job_in_tx

    scope = ToolContext(session_id=job.session_id, user_id=job.user_id, workspace_id=asset.workspace_id)
    async with get_db_session() as db:
        await begin_session_write(db)
        charge = await _lock_bad_clip_charge(db, scope, job.id)
        current = await db.get(VideoJob, job.id, with_for_update=True)
        if current is None or current.status != "finalizing":
            return current
        now = datetime.now(timezone.utc)
        current.status, current.error, current.completed_at, current.updated_at = "failed", reason, now, now
        current.result_data = {**result, "motion_failure": "bad_segment", "failure_code": code,
                               "completion_delivery_pending": True}
        if await _reverse_bad_clip_charge(db, charge):
            current.result_data = {**current.result_data, "credits": "0"}
        stored_asset = await db.get(FileAsset, current.output_asset_id)
        if stored_asset is not None:
            stored_asset.status = "failed"
        await record_job_in_tx(db, current)
        return current


async def _finish(ctx, parent, approved, jobs, *, failures=None, assembly_error=None, asset=None, rejected_clip=None,
                  soundtrack_lease=None, notify_failure=False, delivery_error_code=None):
    from light import production
    from session.internal_parts import begin_session_write
    from tool.video_production import content_hash

    async with get_db_session() as db:
        charge = None
        if rejected_clip:
            # Submission uses the same balance → session → parent lock order.
            await begin_session_write(db)
            charge = await _lock_bad_clip_charge(db, ctx, rejected_clip)
        session = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence,
                                         write_started=bool(rejected_clip))
        if motion.state(session.light_production).get("approved_request") != approved:
            raise LightError("MOTION_BATCH_STALE", "制作已变更，请继续当前制作。", 409)
        locked = await db.get(VideoJob, parent.id, with_for_update=True)
        if locked.status in {"completed", "cancelled"}:
            return locked
        attempts = (locked.result_data or {}).get("soundtrack_processing") or {}
        if soundtrack_lease and attempts.get("lease") != soundtrack_lease:
            raise LightError("MOTION_BATCH_STALE", "制作已变更，请继续当前制作。", 409)
        now = datetime.now(timezone.utc)
        locked.updated_at = now
        locked.completed_at = now
        locked.status = "failed" if failures or assembly_error else "completed"
        locked.error = assembly_error or ("部分片段未完成。" if failures else None)
        locked.result_data = {**(locked.result_data or {}), "failed_segments": failures or [],
                              "dispatching": False, "completion_delivery_pending": notify_failure}
        if notify_failure or (asset and soundtrack_lease):
            locked.result_data["delivery_wake_key"] = _wake_key(locked.id, soundtrack_lease or uuid4().hex)
        if delivery_error_code:
            locked.result_data["assembly_delivery_failure"] = {"code": delivery_error_code}
        _set_holds(locked, {})
        if rejected_clip:
            locked.result_data = {**locked.result_data, "bad_clip_ids": [rejected_clip]}
        charge_reversed = await _reverse_bad_clip_charge(db, charge)
        if asset:
            locked.output_asset_id = asset.id
            locked.request_data = {
                **locked.request_data, "motion_approval_hash": content_hash(approved),
                "motion_dialogue_check": not motion.pinned(session.light_production)["motion_spec"].get(
                    "use_original_soundtrack", False,
                ),
                "motion_spoken_lines": [line["text"] for take in approved["takes"]
                                        for line in take["request"]["spoken_lines"]],
                "output_language": (session.light_production.get("run") or {}).get("output_language"),
            }
            locked.result_data = {**locked.result_data, "duration_sec": sum(_take_seconds(approved["takes"])),
                                  "completion_delivery_pending": True,
                                  **({"soundtrack_fallback": True} if (getattr(asset, "meta", None) or {}).get(
                                      "soundtrack_fallback",
                                  ) else {})}
        for job in jobs.values():
            current = await db.get(VideoJob, job.id, with_for_update=True)
            if current:
                result = dict(current.result_data or {})
                if result.get("completion_delivery_pending"):
                    result["completion_delivery_pending"] = False
                if charge_reversed and current.id == rejected_clip:
                    result["credits"] = "0"
                if result != (current.result_data or {}):
                    current.result_data = result
        return locked


async def control(ctx, parent: VideoJob, *, cancel: bool = False) -> ToolResult:
    """Report aggregate status or stop the current approval's remaining work."""
    from light import production
    from tool import video_production as video

    if not cancel:
        if parent.status == "completed":
            await video._attach_completed(parent, ctx)
        elif parent.status == "failed" and (parent.result_data or {}).get("assembly_delivery_failure"):
            await ready.acknowledge_failure(parent)
        return _receipt(parent)

    from db.models.file_asset import FileAsset
    from video import h3_queue

    prefix = parent.request_data["motion_batch"]
    pending_cancels = []
    async with get_db_session() as db:
        session = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = session.light_production
        approved = motion.state(form).get("approved_request") or {}
        takes = approved.get("takes")
        if (form.get("run") or {}).get("job_prefix") != prefix or not takes:
            return ToolResult.failure("动作模板已变更", "请继续当前制作。", "motion_batch_stale")
        locked = await db.get(VideoJob, parent.id, with_for_update=True)
        jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes, lock=True)
        deliver = _complete(takes, jobs)
        if not deliver:
            if locked.status in {"completed", "cancelled"}:
                return _receipt(locked)
            if any(job.status == "finalizing" or (job.status == "submitting" and not job.provider_task_id
                                                  and not definitely_not_sent(job)) for job in jobs.values()):
                return ToolResult.failure("暂不能取消", "有片段的受理结果尚未确认，或正在保存已生成的视频。请稍后检查制作。",
                                          "motion_cancel_pending", job_id=locked.id)
            now = datetime.now(timezone.utc)
            locked.status, locked.updated_at, locked.completed_at = "cancelled", now, now
            locked.result_data = {**(locked.result_data or {}), "cancelled_approval": video.content_hash(approved),
                                  "dispatching": False}
            _set_holds(locked, {})
            for job in jobs.values():
                if definitely_not_sent(job):
                    job.status, job.error, job.completed_at, job.updated_at = "cancelled", _NOT_DISPATCHED, now, now
                    asset = await db.get(FileAsset, job.output_asset_id)
                    if asset:
                        asset.status = "failed"
                elif job.status == h3_queue.WAITING:
                    await h3_queue.cancel_waiting_in_tx(db, job, ctx.workspace_id)
                elif job.status not in TERMINAL and (job.provider_task_id or job.status == "queued"):
                    pending_cancels.append(job.id)
        parent = locked
    if deliver:
        return await await_result(ctx, parent)
    for job_id in pending_cancels:
        await video.execute_generate(video.VideoGenerateArgs(action="cancel", job_id=job_id), ctx, batch_cancel=True)
    return _receipt(parent)


def _segment_prompt(segment: dict, item, continuity: str, *, has_voice: bool) -> str:
    prompt = motion_segment_prompt(continuity, item.prompt)
    prompt = whitebox_prompt_with_rhythm(prompt, has_audio=segment.get("has_audio", False))
    return motion_voice.with_voice_prompt(prompt, no_speech=item.no_speech) if has_voice else prompt


async def prepare_confirmation(args, ctx, form: dict, edition: dict) -> tuple[dict, str]:
    from core.config import get_config
    from light import motion_render
    from tool import video_production as video

    previous = motion.state(form).get("approved_request")
    prefix = form["run"]["job_prefix"]
    previous_takes = previous["takes"] if previous else []
    async with get_db_session() as db:
        jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, previous_takes)
        parent = await parent_for(db, ctx.session_id, ctx.user_id, prefix)
    if parent and parent.status == "completed":
        raise motion_render.ApprovalRequired("这条成片已交付。")

    proposed = {item.shot: item for item in args.segments}
    if len(proposed) != len(args.segments):
        raise motion_render.ApprovalRequired("每段只提交一份改编。")
    count = len(edition["motion_spec"]["segments"])
    if args.action == "reprice":
        if not previous:
            raise motion_render.ApprovalRequired("请先提交各段改编。")
        takes = [dict(take) for take in previous_takes]
        pending = [take["request"]["shot"] for take in takes if take_key(prefix, take) not in jobs]
        admission_errors = (parent.result_data or {}).get("admission_errors", {}) if parent else {}
        for number in pending:
            take = takes[number - 1]
            if take_key(prefix, take) in admission_errors:
                take["attempt"] += 1
        continuity = previous["continuity"]
    elif parent and parent.status in {"failed", "cancelled"}:
        if not previous or not proposed or args.continuity or args.hero_image_id or args.product_image_id or args.images:
            raise motion_render.ApprovalRequired("请只修正失败的片段，沿用已确认的人物、服装、场景和参考图片。")
        takes = [dict(take) for take in previous_takes]
        pending = sorted(proposed)
        continuity = previous["continuity"]
        voice_id = await motion_voice.ensure(ctx, edition, no_speech=all(item.no_speech for item in proposed.values()))
        for number in pending:
            if not 1 <= number <= count:
                raise motion_render.ApprovalRequired("请选择失败的片段。")
            old = takes[number - 1]
            job = jobs.get(take_key(prefix, old))
            if job and not _can_retry(job, parent):
                raise motion_render.ApprovalRequired(f"第 {number} 段已有结果或受理状态未明，无法重做。")
            item = proposed[number]
            inputs = [value for value in old["request"]["input_assets"] if value["role"] != "reference_audio"]
            has_voice = bool(voice_id and not item.no_speech)
            if has_voice:
                inputs.append({"asset_id": voice_id, "role": "reference_audio"})
            request = {
                **old["request"],
                "prompt": _segment_prompt(motion_render.segment(edition, number), item, continuity, has_voice=has_voice),
                "motion_mapping": item.mapping, "no_speech": item.no_speech, "input_assets": inputs,
                "spoken_lines": [line.model_dump(mode="json") for line in item.spoken_lines],
            }
            if job and motion_render.failure_reason(job) in {"moderation", "parameters"} and request == old["request"]:
                raise motion_render.ApprovalRequired(f"请先根据退回原因调整第 {number} 段，再重新确认。")
            takes[number - 1] = {"attempt": old["attempt"] + 1, "request": request}
    elif not parent:
        pending = list(range(1, count + 1))
        if sorted(proposed) != pending or not args.continuity:
            raise motion_render.ApprovalRequired(f"请一次提交 {count} 段改编，以及共用的角色、服装和场景描述。")
        continuity = args.continuity
        model, resolution, _ = motion.settings(get_config(), edition, form.get("video_resolution"))
        image_roles = {role: asset for role, asset in (("hero_image", args.hero_image_id),
                                                      ("product_image", args.product_image_id), *args.images.items()) if asset}
        voice_id = await motion_voice.ensure(ctx, edition, no_speech=all(item.no_speech for item in proposed.values()))
        takes = []
        for number in pending:
            item = proposed[number]
            segment = motion_render.segment(edition, number)
            whitebox_id = await motion_render.ensure_whitebox(ctx, edition, number)
            inputs = [{"asset_id": whitebox_id, "role": "reference_video"},
                      *({"asset_id": asset, "role": "reference_image"} for asset in image_roles.values())]
            has_voice = bool(voice_id and not item.no_speech)
            if has_voice:
                inputs.append({"asset_id": voice_id, "role": "reference_audio"})
            request = video.MotionTake(
                prompt=_segment_prompt(segment, item, continuity, has_voice=has_voice), model=model, resolution=resolution,
                duration=segment["duration_sec"], ratio=segment["aspect_ratio"], generate_audio=True, shot=number,
                no_speech=item.no_speech, spoken_lines=item.spoken_lines, motion_mapping=item.mapping,
                motion_image_roles=image_roles,
                input_assets=inputs,
            )
            takes.append({"attempt": 1, "request": motion_render.request_payload(request)})
    else:
        raise motion_render.ApprovalRequired("请先检查当前片段生成结果。")

    if not pending:
        raise motion_render.ApprovalRequired("没有需要重新报价的片段。")
    total = Decimal(0)
    for number in pending:
        take = takes[number - 1]
        validated = await video.validate_motion(video.MotionTake(**take["request"]), ctx)
        price = ((validated.metadata or {}).get("quote") or {}).get("credits")
        if not (validated.metadata or {}).get("valid") or price is None:
            raise motion_render.ApprovalRequired(f"第 {number} 段：{validated.output}")
        take["credits"] = price
        total += Decimal(price)
    return {"takes": takes, "pending": pending, "continuity": continuity}, str(total)


def _can_retry(job: VideoJob, parent: VideoJob) -> bool:
    return (job.id in (parent.result_data or {}).get("bad_clip_ids", [])
            or (job.status in {"failed", "cancelled"} and not withhold_retry(job)))


async def confirmation_current(db, session, form: dict, proposed: dict) -> bool:
    prefix = form["run"]["job_prefix"]
    previous = motion.state(form).get("approved_request") or {}
    parent = await parent_for(db, session.id, session.user_id, prefix)
    if not parent:
        return True
    if parent.status == "completed":
        return False
    jobs = await jobs_for(db, session.id, session.user_id, prefix, previous["takes"])
    for number in proposed["pending"]:
        new = proposed["takes"][number - 1]
        old = previous["takes"][number - 1]
        job = jobs.get(take_key(prefix, old))
        if not job:
            continue
        if (new["attempt"] == old["attempt"] and new != old) or (
            new["attempt"] > old["attempt"] and not _can_retry(job, parent)
        ):
            return False
    return True


def _stale(job: VideoJob, now: datetime) -> bool:
    updated = job.updated_at
    if updated.tzinfo is None:
        updated = updated.replace(tzinfo=timezone.utc)
    return updated <= now - _DISPATCH_STALE_AFTER


async def _recover_admission(candidate: VideoJob, now: datetime) -> VideoJob:
    from db.models.file_asset import FileAsset
    from db.models.session import Session
    from session.internal_parts import begin_session_write

    prefix = candidate.request_data["motion_batch"]
    async with get_db_session() as db:
        await begin_session_write(db)
        session = await db.get(Session, candidate.session_id, with_for_update=True)
        parent = await db.get(VideoJob, candidate.id, with_for_update=True)
        if parent is None or parent.status != "in_progress" or not _stale(parent, now):
            return parent or candidate
        form = (session.light_production or {}) if session and not session.is_deleted else {}
        current = motion.state(form).get("approved_request") or {}
        takes = current.get("takes") or []
        if (form.get("run") or {}).get("job_prefix") != prefix or not takes:
            _set_holds(parent, {})
            parent.result_data = {**(parent.result_data or {}), "dispatching": False}
            parent.status, parent.completed_at, parent.updated_at = "failed", now, now
            return parent

        jobs = await jobs_for(db, parent.session_id, parent.user_id, prefix, takes, lock=True)
        errors = dict((parent.result_data or {}).get("admission_errors", {}))
        changed = False
        for take in takes:
            key = take_key(prefix, take)
            job = jobs.get(key)
            if job is None and key not in errors and take["request"]["shot"] in current["pending"]:
                errors[key] = _NOT_DISPATCHED
                changed = True
            elif job and _stale(job, now) and job.status == "submitting" and not job.provider_task_id:
                from light.motion_render import FAILURE_MESSAGES
                from video.h3_queue import owns as owns_h3_job

                if owns_h3_job(job):
                    continue
                reason = "not_sent" if definitely_not_sent(job) else "submission_unknown"
                job.status, job.error, job.completed_at, job.updated_at = "failed", FAILURE_MESSAGES[reason], now, now
                job.result_data = {**(job.result_data or {}), "motion_failure": reason, "completion_delivery_pending": True}
                asset = await db.get(FileAsset, job.output_asset_id)
                if asset:
                    asset.status = "failed"
                changed = True
        _set_holds(parent, {})
        parent.result_data = {**(parent.result_data or {}), "admission_errors": errors, "dispatching": False}
        parent.updated_at = now
        if changed and all(job.status in TERMINAL for job in jobs.values()):
            parent.status, parent.completed_at = "failed", now
            parent.error = "提交分段时中断，未提交的片段可重新确认。"
            parent.result_data = {**parent.result_data, "completion_delivery_pending": True}
        return parent


async def recover_stale_admissions() -> list[VideoJob]:
    """Recover whole batches even when a restart left no child receipt to wake from."""
    global _admissions_scan_after

    from sqlalchemy import and_, or_

    now = datetime.now(timezone.utc)
    conditions = [
        VideoJob.kind == "render", VideoJob.status == "in_progress",
        type_coerce(VideoJob.request_data, JSON)["motion_batch"].as_string().is_not(None),
        VideoJob.updated_at < now - _DISPATCH_STALE_AFTER,
    ]
    if _admissions_scan_after is not None:
        updated_at, job_id = _admissions_scan_after
        conditions.append(or_(VideoJob.updated_at > updated_at,
                              and_(VideoJob.updated_at == updated_at, VideoJob.id > job_id)))
    async with get_db_session() as db:
        candidates = list(await db.scalars(select(VideoJob).where(
            *conditions,
        ).order_by(VideoJob.updated_at, VideoJob.id).limit(_ADMISSIONS_PER_SWEEP)))
    # Even if every row on this page fails, the next sweep reaches newer rows.
    _admissions_scan_after = ((candidates[-1].updated_at, candidates[-1].id)
                              if len(candidates) == _ADMISSIONS_PER_SWEEP else None)
    ready_to_notify = []
    for candidate in candidates:
        try:
            repaired = await _recover_admission(candidate, now)
        except Exception as exc:
            log.warning(f"Motion batch admission recovery for {candidate.id} failed: {type(exc).__name__}")
            continue
        if repaired.status == "failed" and (repaired.result_data or {}).get("completion_delivery_pending"):
            ready_to_notify.append(repaired)
    return ready_to_notify


async def _resume_soundtrack(parent: VideoJob, workspace_id: str) -> None:
    try:
        ctx = ToolContext(session_id=parent.session_id, user_id=parent.user_id, workspace_id=workspace_id)
        await await_result(ctx, parent, background=True)
    except _ASSEMBLY_CONTROL:
        raise
    except Exception as exc:
        if _assembly_scope_changed(exc):
            return
        log.warning(f"Motion batch soundtrack recovery for {parent.id} failed: {type(exc).__name__}")
        try:
            await _defer_unclaimed_recovery(parent)
        except _ASSEMBLY_CONTROL:
            raise
        except Exception as persistence_error:
            log.warning(f"Motion batch recovery {parent.id} retry state unavailable: {type(persistence_error).__name__}")
    finally:
        _soundtrack_recoveries.pop(parent.id, None)


def _observe_recovery_task(task: asyncio.Task) -> None:
    # Control exceptions remain on the task for callers that await it.
    if not task.cancelled():
        task.exception()


async def _defer_unclaimed_recovery(candidate: VideoJob) -> None:
    """Pace failures before claim without touching another worker's lease."""
    from light.motion_soundtrack import retry_due
    from session.internal_parts import begin_session_write

    snapshot = (candidate.result_data or {}).get("soundtrack_processing") or {}
    async with get_db_session() as db:
        await begin_session_write(db)
        current = await db.get(VideoJob, candidate.id, with_for_update=True)
        if current is None or current.status != "in_progress":
            return
        attempts = dict((current.result_data or {}).get("soundtrack_processing") or {})
        now = datetime.now(timezone.utc)
        if attempts != snapshot or not attempts.get("next_retry_at") or not retry_due(attempts, now):
            return
        for field in ("lease", "lease_until", "lease_outcome"):
            attempts.pop(field, None)
        _schedule_delivery_failure(attempts, _ASSEMBLY_INTERRUPTED, now)
        _save_assembly_attempts(current, attempts)


async def recover_soundtracks() -> None:
    """Schedule due local assembly without recreating or polling provider tasks."""
    global _soundtrack_scan_after

    from db.models.session import Session
    from session.policy import active_membership

    await _flush_pending_delivery_writes()
    capacity = _SOUNDTRACK_RECOVERY_LIMIT - len(_soundtrack_recoveries)
    if capacity <= 0:
        return
    now = datetime.now(timezone.utc).isoformat()
    processing = type_coerce(VideoJob.result_data, JSON)["soundtrack_processing"]
    due, lease = processing["next_retry_at"].as_string(), processing["lease_until"].as_string()
    prefix = type_coerce(VideoJob.request_data, JSON)["motion_batch"].as_string()
    active_prefix = type_coerce(Session.light_production, JSON)["run"]["job_prefix"].as_string()
    conditions = [
        VideoJob.kind == "render", VideoJob.status == "in_progress", VideoJob.id.not_in(list(_soundtrack_recoveries)),
        due <= now, or_(lease.is_(None), lease <= now), prefix == active_prefix,
        Session.user_id == VideoJob.user_id, Session.is_deleted.is_(False),
        active_membership(Session.user_id, Session.workspace_id),
    ]
    if _soundtrack_scan_after:
        stamp, job_id = _soundtrack_scan_after
        conditions.append(or_(due > stamp, and_(due == stamp, VideoJob.id > job_id)))
    async with get_db_session() as db:
        due_jobs = (await db.execute(select(VideoJob, Session.workspace_id, due).join(
            Session, Session.id == VideoJob.session_id,
        ).where(*conditions).order_by(due, VideoJob.id).limit(capacity))).all()
    # Advance independently of worker outcome, including an early return with no state change.
    _soundtrack_scan_after = ((due_jobs[-1][2], due_jobs[-1][0].id) if len(due_jobs) == capacity else None)
    for parent, workspace_id, _ in due_jobs:
        if parent.id not in _soundtrack_recoveries:
            task = asyncio.create_task(_resume_soundtrack(parent, workspace_id))
            _soundtrack_recoveries[parent.id] = task
            task.add_done_callback(_observe_recovery_task)


async def recovery_child(trigger: VideoJob) -> VideoJob | None:
    """One settled receipt resumes the full batch if the live turn stops waiting."""
    from db.models.session import Session

    prefix = trigger.request_data["motion_batch"]
    async with get_db_session() as db:
        row = await db.get(Session, trigger.session_id)
        form = (row.light_production or {}) if row and not row.is_deleted else {}
        if (form.get("run") or {}).get("job_prefix") != prefix:
            return None
        approved = motion.state(form).get("approved_request") or {}
        takes = approved.get("takes", [])
        if not takes:
            return None
        parent = await parent_for(db, row.id, row.user_id, prefix)
        if not parent or parent.status != "in_progress":
            return None
        jobs = await jobs_for(db, row.id, row.user_id, prefix, takes)
        errors = (parent.result_data or {}).get("admission_errors", {})
        for take in takes:
            key = take_key(prefix, take)
            job = jobs.get(key)
            if job is None and key not in errors and take["request"]["shot"] in approved["pending"]:
                return None
            if job and job.status not in TERMINAL:
                if job.status != "submitting" or job.provider_task_id or not job.error:
                    return None
        settled = [job for job in jobs.values() if (job.result_data or {}).get("completion_delivery_pending")
                   and job.completed_at]
        return max(settled, key=lambda job: (job.completed_at, job.id)) if settled else None
