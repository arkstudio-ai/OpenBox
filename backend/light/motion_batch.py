"""Durable merchant generation for editions with more than one motion segment."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone

from sqlalchemy import select

from db.base import get_db_session
from db.models.video_job import VideoJob
from light import motion_adaptation as motion
from light import motion_voice
from light.media_motion_spec import motion_segment_prompt, whitebox_prompt_with_rhythm
from light.mode import LightError
from tool.tool import ToolResult
from video import ready

TERMINAL = ready.TERMINAL
PARENT_ID_PREFIX = "motion_batch_"


def is_batch(edition: dict | None) -> bool:
    return bool(edition and len(edition["motion_spec"]["segments"]) > 1)


def take_key(prefix: str, take: dict) -> str:
    return f"{prefix}:motion:{take['request']['shot']}:{take['attempt']}"


def final_key(prefix: str) -> str:
    return prefix + ":motion-final"


def approved_take(form: dict, key: str | None) -> dict | None:
    prefix = (form.get("run") or {}).get("job_prefix")
    approved = motion.state(form).get("approved_request") or {}
    pending = approved.get("pending", [])
    return next((take for take in approved.get("takes", [])
                 if take["request"]["shot"] in pending and take_key(prefix, take) == key), None)


async def jobs_for(db, session_id: str, user_id: str, prefix: str, takes: list[dict]) -> dict[str, VideoJob]:
    keys = [take_key(prefix, take) for take in takes]
    rows = await db.scalars(select(VideoJob).where(
        VideoJob.session_id == session_id, VideoJob.user_id == user_id, VideoJob.kind == "segment",
        VideoJob.idempotency_key.in_(keys),
    ))
    return {job.idempotency_key: job for job in rows}


async def parent_for(db, session_id: str, user_id: str, prefix: str) -> VideoJob | None:
    return await db.scalar(select(VideoJob).where(
        VideoJob.session_id == session_id, VideoJob.user_id == user_id, VideoJob.kind == "render",
        VideoJob.idempotency_key == final_key(prefix),
    ))


def is_child(job: VideoJob) -> bool:
    return getattr(job, "kind", None) == "segment" and bool((getattr(job, "request_data", None) or {}).get("motion_batch"))


def withhold_retry(job: VideoJob) -> bool:
    from light import motion_render

    return motion_render.failure_reason(job) == "submission_unknown"


async def submit(ctx, form: dict) -> ToolResult:
    from core.identifier import ascending
    from light import motion_render, production
    from tool import video_production as video

    approved = motion.state(form).get("approved_request") or {}
    takes = approved.get("takes")
    prefix = form["run"]["job_prefix"]
    if not takes:
        raise motion_render.ApprovalRequired("请先确认所有片段及合计积分。")

    async with get_db_session() as db:
        row = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        current = motion.state(row.light_production)
        if current.get("approved_request") != approved or row.light_production["run"]["job_prefix"] != prefix:
            raise motion_render.ApprovalRequired("改编已更改，请在当前会话确认后再提交。")
        parent = await parent_for(db, ctx.session_id, ctx.user_id, prefix)
        jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes)
        if parent and (parent.status == "completed" or (
            parent.status == "cancelled" and (parent.result_data or {}).get("cancelled_approval") == video.content_hash(approved)
        )):
            return _receipt(parent)
    missing = [take for take in takes if take["request"]["shot"] in approved["pending"]
               and take_key(prefix, take) not in jobs]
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

    async with get_db_session() as db:
        row = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        current = motion.state(row.light_production)
        if current.get("approved_request") != approved or row.light_production["run"]["job_prefix"] != prefix:
            raise motion_render.ApprovalRequired("改编已更改，请在当前会话确认后再提交。")
        parent = await parent_for(db, ctx.session_id, ctx.user_id, prefix)
        now = datetime.now(timezone.utc)
        if parent is None:
            parent = VideoJob(id=ascending(PARENT_ID_PREFIX.rstrip("_")), user_id=ctx.user_id, session_id=ctx.session_id,
                              project_id=ctx.project_id or None, kind="render", idempotency_key=final_key(prefix),
                              model=takes[0]["request"]["model"], status="in_progress", result_data={},
                              created_at=now, updated_at=now,
                              request_data={"motion_batch": prefix, "submit_run_id": ctx.run_id})
            db.add(parent)
        elif parent.status == "completed" or (
            parent.status == "cancelled" and (parent.result_data or {}).get("cancelled_approval") == video.content_hash(approved)
        ):
            return _receipt(parent)
        if missing:
            parent.status, parent.error, parent.completed_at = "in_progress", None, None
            parent.updated_at = now
        parent_id = parent.id

    child_ctx = replace(ctx, transient_output=True, _on_output=None)

    async def dispatch(take):
        key = take_key(prefix, take)
        result = await video.execute_generate(video.MotionTake(action="submit", idempotency_key=key, **take["request"]), child_ctx)
        return key, result.output

    errors = dict(await asyncio.gather(*(dispatch(take) for take in missing)))
    async with get_db_session() as db:
        parent = await db.get(VideoJob, parent_id, with_for_update=True)
        jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, takes)
        failures = {**(parent.result_data or {}).get("admission_errors", {}),
                    **{key: message for key, message in errors.items() if message and key not in jobs}}
        parent.result_data = {**(parent.result_data or {}), "admission_errors": failures}
        return _receipt(parent)


def _receipt(parent: VideoJob) -> ToolResult:
    from light.motion_soundtrack import fallback_notice

    fallback = (getattr(parent, "result_data", None) or {}).get("soundtrack_fallback")
    output = f"job_id={parent.id} status={parent.status}"
    if fallback:
        output += f"\n{fallback_notice()}"
    return ToolResult(title="动作模板分段生成", output=output,
                      metadata={"job_id": parent.id, "status": parent.status,
                                **({"soundtrack_fallback": True} if fallback else {})})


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


async def await_result(ctx, parent: VideoJob) -> ToolResult:
    from db.models.session import Session
    from light import motion_assembly, motion_render, motion_soundtrack, production
    from tool import video_production as video

    prefix = parent.request_data["motion_batch"]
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
        return _receipt(parent)
    if parent.status != "completed":
        active = [job.id for job in jobs.values() if job.status not in TERMINAL]
        if active:
            waited = await ready.wait_for_ready("segment", active, ctx, all_ready=True)
            if isinstance(waited, ToolResult):
                return waited
            jobs.update({job.idempotency_key: job for job in waited})

        failures = []
        ordered_assets = []
        for number, take in enumerate(takes, 1):
            key = take_key(prefix, take)
            job = jobs.get(key)
            if job and job.status == "completed":
                ordered_assets.append(job.output_asset_id)
                continue
            if job:
                reason = motion_render.failure_feedback(job) or job.error or motion_render.FAILURE_MESSAGES["submission_unknown"]
                unknown = withhold_retry(job) or job.status not in TERMINAL
            else:
                recorded = (parent.result_data or {}).get("admission_errors", {})
                reason = recorded.get(key) or "这一段尚未提交。可继续提交已确认的制作。"
                unknown = False
            failures.append({"shot": number, "reason": reason, "submission_unknown": unknown})
        if failures:
            await _finish(ctx, parent, approved, jobs, failures=failures)
            message = "\n".join(f"第 {item['shot']} 段：{item['reason']}" for item in failures)
            return ToolResult.failure("部分片段未完成", message, "motion_segments_failed", preserve_output=True,
                                      job_id=parent.id, segments=failures)
        try:
            soundtrack = {}
            if pinned["motion_spec"].get("use_original_soundtrack"):
                try:
                    async with get_db_session() as db:
                        soundtrack["soundtrack"] = await motion_soundtrack.edition_source(db, pinned["id"])
                except motion_soundtrack.UnavailableSoundtrack:
                    soundtrack["soundtrack_fallback"] = True
            asset = await motion_assembly.assemble(
                ctx, ordered_assets, identity=parent.id, duration=len(takes) * 15,
                ratio=takes[0]["request"]["ratio"], private=False, **soundtrack,
            )
        except (LightError, motion_soundtrack.SoundtrackError) as exc:
            await _finish(ctx, parent, approved, jobs, assembly_error=str(exc))
            return ToolResult.failure("成片暂未拼接完成", str(exc),
                                      getattr(exc, "code", "MOTION_ASSEMBLY_SOUNDTRACK"),
                                      job_id=parent.id, retry_assembly=True)
        parent = await _finish(ctx, parent, approved, jobs, asset=asset)
        if parent.status == "cancelled":
            return _receipt(parent)
    await video._attach_completed(parent, ctx)
    fallback = (parent.result_data or {}).get("soundtrack_fallback")
    message = "已拼接并交付整条视频。"
    if fallback:
        message += motion_soundtrack.fallback_notice()
    return ToolResult(title="动作模板成片已完成", output=message,
                      metadata={"job_id": parent.id, "asset_id": parent.output_asset_id, "delivered_as": "final",
                                **({"soundtrack_fallback": True} if fallback else {})})


async def _finish(ctx, parent, approved, jobs, *, failures=None, assembly_error=None, asset=None):
    from light import production
    from tool.video_production import content_hash

    async with get_db_session() as db:
        session = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        if motion.state(session.light_production).get("approved_request") != approved:
            raise LightError("MOTION_BATCH_STALE", "制作已变更，请继续当前制作。", 409)
        locked = await db.get(VideoJob, parent.id, with_for_update=True)
        if locked.status in {"completed", "cancelled"}:
            return locked
        now = datetime.now(timezone.utc)
        locked.updated_at = now
        locked.completed_at = now
        locked.status = "failed" if failures or assembly_error else "completed"
        locked.error = assembly_error or ("部分片段未完成。" if failures else None)
        locked.result_data = {**(locked.result_data or {}), "failed_segments": failures or []}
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
            locked.result_data = {**locked.result_data, "duration_sec": len(approved["takes"]) * 15,
                                  "completion_delivery_pending": True,
                                  **({"soundtrack_fallback": True} if (getattr(asset, "meta", None) or {}).get(
                                      "soundtrack_fallback",
                                  ) else {})}
        for job in jobs.values():
            current = await db.get(VideoJob, job.id, with_for_update=True)
            if current and (current.result_data or {}).get("completion_delivery_pending"):
                current.result_data = {**current.result_data, "completion_delivery_pending": False}
        return locked


async def control(ctx, parent: VideoJob, *, cancel: bool = False) -> ToolResult:
    """Report aggregate status or stop the current approval's remaining work."""
    from light import production
    from tool import video_production as video

    if not cancel:
        if parent.status == "completed":
            await video._attach_completed(parent, ctx)
        return _receipt(parent)

    prefix = parent.request_data["motion_batch"]
    async with get_db_session() as db:
        session = await production._lock(db, ctx.session_id, ctx.user_id, ctx.workspace_id, run_fence=ctx.run_fence)
        form = session.light_production
        approved = motion.state(form).get("approved_request") or {}
        if (form.get("run") or {}).get("job_prefix") != prefix or not approved.get("takes"):
            return ToolResult.failure("动作模板已变更", "请继续当前制作。", "motion_batch_stale")
        locked = await db.get(VideoJob, parent.id, with_for_update=True)
        if locked.status in {"completed", "cancelled"}:
            return _receipt(locked)
        jobs = await jobs_for(db, ctx.session_id, ctx.user_id, prefix, approved["takes"])
        now = datetime.now(timezone.utc)
        locked.status, locked.updated_at, locked.completed_at = "cancelled", now, now
        locked.result_data = {**(locked.result_data or {}), "cancelled_approval": video.content_hash(approved)}
        parent = locked
    for job in jobs.values():
        if job.status not in TERMINAL and (job.provider_task_id or job.status == "queued"):
            await video.execute_generate(video.VideoGenerateArgs(action="cancel", job_id=job.id), ctx, batch_cancel=True)
    return _receipt(parent)


def _segment_prompt(segment: dict, item, continuity: str, *, has_voice: bool) -> str:
    prompt = motion_segment_prompt(continuity, item.prompt)
    prompt = whitebox_prompt_with_rhythm(prompt, has_audio=segment.get("has_audio", False))
    return motion_voice.with_voice_prompt(prompt, no_speech=item.no_speech) if has_voice else prompt


async def prepare_confirmation(args, ctx, form: dict, edition: dict) -> tuple[dict, str]:
    from decimal import Decimal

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
        continuity = previous["continuity"]
    elif parent and parent.status in {"failed", "cancelled"}:
        if (not previous or not proposed or args.continuity or args.hero_image_id or args.product_image_id
                or args.images or args.voice_audio_id):
            raise motion_render.ApprovalRequired("请只修正失败的片段，沿用已确认的人物、服装、场景和参考图片。")
        takes = [dict(take) for take in previous_takes]
        pending = sorted(proposed)
        continuity = previous["continuity"]
        for number in pending:
            if not 1 <= number <= count:
                raise motion_render.ApprovalRequired("请选择失败的片段。")
            old = takes[number - 1]
            job = jobs.get(take_key(prefix, old))
            if job and (job.status not in {"failed", "cancelled"} or withhold_retry(job)):
                raise motion_render.ApprovalRequired(f"第 {number} 段已有结果或受理状态未明，无法重做。")
            item = proposed[number]
            has_voice = any(value["role"] == "reference_audio" for value in old["request"]["input_assets"])
            request = {
                **old["request"],
                "prompt": _segment_prompt(motion_render.segment(edition, number), item, continuity, has_voice=has_voice),
                "motion_mapping": item.mapping, "no_speech": item.no_speech,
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
        voice_id = await motion_voice.ensure(ctx, edition, args.voice_audio_id)
        takes = []
        for number in pending:
            item = proposed[number]
            segment = motion_render.segment(edition, number)
            whitebox_id = await motion_render.ensure_whitebox(ctx, edition, number)
            inputs = [{"asset_id": whitebox_id, "role": "reference_video"},
                      *({"asset_id": asset, "role": "reference_image"} for asset in image_roles.values())]
            if voice_id:
                inputs.append({"asset_id": voice_id, "role": "reference_audio"})
            request = video.MotionTake(
                prompt=_segment_prompt(segment, item, continuity, has_voice=bool(voice_id)), model=model, resolution=resolution,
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
            new["attempt"] > old["attempt"] and (job.status not in {"failed", "cancelled"} or withhold_retry(job))
        ):
            return False
    return True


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
