"""Explicit business signals and fixed bilingual lock-screen templates.

No stream text, arbitrary tool output, credentials or provider errors enter a
push. Call transactional helpers from the transaction that commits the result.
"""
from sqlalchemy import select, update

from auth.mobile import lock_mutation, lock_notification, now, utc
from db.models.agent_driver import AgentDriverState
from db.models.push import PushDelivery, PushDevice, PushMessage
from db.models.question import QuestionCheckpoint, SessionExecution
from db.models.session import Session
from light.production_title import ENTRIES as PRODUCTION_ENTRIES, production_title
from notifications.inbox import add_inbox, link_for, resolve_inbox
from notifications.store import can_receive, enqueue_notification

from notifications.templates import TEMPLATES, render_template



async def notification_language(db, user_id, device=None) -> str:
    """``user_preferences.extra.ui_language`` when set, else the push device's locale, else zh-CN."""
    from sqlalchemy import select as _select
    from core.ui_language import from_preferences
    from db.models.preference import UserPreference
    extra = await db.scalar(_select(UserPreference.extra).where(UserPreference.user_id == user_id))
    stored = from_preferences({"extra": extra} if isinstance(extra, dict) else None)
    return stored or (device.locale if device and device.locale else "zh-CN")


async def emit(db, *, user_id, workspace_id, kind, event_key, name="", session_id=None,
               action_id=None, guard=None, ttl_seconds=3600, link=None):
    # Notifications must not turn a valid business commit into an access error
    # if the initiating user left the workspace while the task was running.
    if not await can_receive(db, user_id, workspace_id, session_id):
        return None
    device = await db.get(PushDevice, user_id)
    # The interface language the App stored (extra.ui_language) wins; the device's
    # registration locale is the fallback for accounts that never set one.
    title, body = render_template(kind, name, await notification_language(db, user_id, device))
    await lock_notification(db, user_id)
    # The inbox row is the durable record; the push only points back at it.
    inbox = await add_inbox(db, user_id=user_id, workspace_id=workspace_id, kind=kind,
        title=title, body=body, source_key=event_key,
        link=link if link is not None else link_for(kind, workspace_id=workspace_id, session_id=session_id, action_id=action_id))
    return await enqueue_notification(db, user_id=user_id, workspace_id=workspace_id,
        session_id=session_id, action_id=action_id, event_key=event_key, kind=kind,
        title=title, body=body, notification_id=inbox.id,
        guard=guard, ttl_seconds=ttl_seconds)


#: A video job in one of these states has nothing left to deliver to the chat.
VIDEO_JOB_SETTLED = ("completed", "ready", "failed", "cancelled", "refused", "timeout", "transfer_failed")


async def video_delivery_pending(db, session) -> bool:
    """The session still has a video job in flight whose film will be attached later."""
    from db.models.video_job import VideoJob
    return bool(await db.scalar(select(VideoJob.id).where(
        VideoJob.session_id == session.id, VideoJob.status.not_in(VIDEO_JOB_SETTLED)).limit(1)))


async def task_finished(db, session, ticket, *, failed=False):
    if session.parent_id or session.kind in {"cron", "assistant"}:
        return
    # Linked executions emit once from their durable TaskResult settlement.
    from db.models.assistant import AssistantTask
    if await db.scalar(select(AssistantTask.id).where(AssistantTask.execution_session_id == session.id)):
        return
    if not failed and getattr(session, "light_entry", None) in PRODUCTION_ENTRIES:
        await production_finished(db, session, run_id=ticket.run_id)
        return
    if not failed and await video_delivery_pending(db, session):
        # The video tool's inline wait budget lets the model end its run while
        # the film is still rendering upstream; video.job_recovery wakes the
        # session with a followup turn once the job settles, and that turn's
        # own finish_run sends 「任务完成」 after the film is attached. A Light
        # cut likewise attaches itself later with its own footage_edit_ready /
        # first_video_ready. Sending it here would reach the owner minutes
        # before the film does.
        return
    await emit(db, user_id=ticket.user_id, workspace_id=session.workspace_id,
        session_id=session.id, kind="task_failed" if failed else "task_completed",
        event_key=f"task:{ticket.run_id}:terminal", name=production_title(session),
        guard={"kind": "terminal", "generation": ticket.generation, "failed": failed})


async def production_finished(db, session, *, run_id=None, delivered_asset_id=None):
    """Notify against the current production and its delivered output."""
    from db.models.agent_inbox import AgentInboxItem
    from light.production import _views

    if session.light_entry not in PRODUCTION_ENTRIES or session.is_deleted:
        return
    view, = await _views(db, [session], delivered_only=True)
    form = session.light_production or {}
    run = form.get("run") or {}
    link = link_for("task_completed", workspace_id=session.workspace_id, session_id=session.id,
                    production=bool(session.light_production))
    if run_id and view.get("phase") == "proposal":
        revision = form["revision"]
        await emit(db, user_id=session.user_id, workspace_id=session.workspace_id,
                   kind="approval_required", name=view["title"], session_id=session.id,
                   event_key=f"production:{session.id}:proposal:{revision}",
                   guard={"kind": "production_proposal", "revision": revision}, link=link)
    elif run.get("action") == "prepare":
        if run_id and view["page"] == "review" and view["status"] == "draft" and not view.get("phase"):
            receipt = await db.get(AgentInboxItem, run["id"])
            if receipt and receipt.run_id == run_id and receipt.state == "settled" and receipt.outcome == "succeeded":
                await emit(db, user_id=session.user_id, workspace_id=session.workspace_id,
                           kind="approval_required", name=view["title"], session_id=session.id,
                           event_key=f"production:{session.id}:review:{receipt.id}",
                           guard={"kind": "production_review", "id": receipt.id}, link=link)
    elif view["status"] == "completed":
        asset_id = view["output"]["id"]
        if delivered_asset_id and delivered_asset_id != asset_id:
            return
        await emit(db, user_id=session.user_id, workspace_id=session.workspace_id,
                   kind="task_completed", name=view["title"], session_id=session.id,
                   event_key=f"production:{session.id}:output:{asset_id}",
                   guard={"kind": "production_output", "id": asset_id}, link=link)


async def question_waiting(db, session, question):
    if session.parent_id or session.kind == "cron":
        return
    kind = "input_required" if question.continuation.get("kind") == "question" else "approval_required"
    await emit(db, user_id=question.user_id, workspace_id=session.workspace_id, session_id=session.id,
        kind=kind, event_key=f"question:{question.id}", name=production_title(session), action_id=question.id,
        guard={"kind": "question", "id": question.id})


async def cancel_event(db, user_id, event_key):
    await lock_notification(db, user_id)
    await resolve_inbox(db, user_id, event_key)
    ids = select(PushMessage.id).where(PushMessage.user_id == user_id, PushMessage.event_key == event_key)
    await db.execute(update(PushDelivery).where(PushDelivery.message_id.in_(ids),
        PushDelivery.status.in_(("pending", "sending"))).values(
        status="cancelled", error="action_resolved", lease_id=None, lease_until=None))


async def permission_waiting(request, ticket):
    from db.base import get_db_session
    if not ticket:
        return
    async with get_db_session() as db:
        session = await db.get(Session, request.session_id)
        execution = await db.get(SessionExecution, request.session_id)
        driver = await db.get(AgentDriverState, request.session_id)
        if (not session or session.parent_id or session.kind == "cron" or not execution
                or execution.generation != ticket.generation or not _serving(driver, execution)
                or driver.run_id != ticket.run_id):
            return
        await emit(db, user_id=request.user_id, workspace_id=session.workspace_id, session_id=session.id,
            kind="approval_required", event_key=f"permission:{request.id}", name=session.title,
            action_id=request.id, ttl_seconds=300,
            guard={"kind": "permission", "runId": ticket.run_id, "generation": ticket.generation})


async def permission_resolved(request_id, user_id):
    from db.base import get_db_session
    async with get_db_session() as db:
        await cancel_event(db, user_id, f"permission:{request_id}")


async def cron_result(db, job, result, *, terminal_failure=False):
    from cron.i18n import is_silent
    if (job.delivery or {}).get("notifications_enabled", True) is False:
        return
    status, run_id = result.get("status"), result.get("run_id")
    if not run_id:
        from db.models.cron import CronRun
        run_id = await db.scalar(select(CronRun.id).where(CronRun.job_id == job.id)
                                 .order_by(CronRun.started_at.desc()).limit(1))
    if not run_id:
        return
    if status == "ok":
        text = result.get("summary_text", "")
        if not text.strip() or is_silent(text):
            return
        kind = "cron_completed"
    elif status == "error" and terminal_failure:
        kind = "cron_failed"
    else:
        return
    await emit(db, user_id=job.user_id, workspace_id=job.workspace_id, session_id=job.session_id,
        kind=kind, event_key=f"cron:{run_id}:terminal", name=job.name, action_id=job.id,
        guard={"kind": "cron", "id": run_id, "jobId": job.id, "status": status})


async def publish_result(db, job):
    # Only a committed, authoritative platform result may call this helper.
    if job.status not in {"published", "failed"}:
        return
    # The desktop route currently uses "published" for list/readback or
    # review-pending, and "failed" for transport ambiguity. Neither proves a
    # platform terminal result. Do not turn those into a false push claim.
    if job.platform == "douyin_creator":
        return
    await emit(db, user_id=job.user_id, workspace_id=job.workspace_id,
        kind="publish_done" if job.status == "published" else "publish_failed",
        event_key=f"publish:{job.id}:terminal", name=job.title, action_id=job.id,
        guard={"kind": "publish", "id": job.id, "status": job.status})


async def auth_blocked(db, account, *, session_id=None, user_id=None):
    from db.models.publish_job import PublishJob
    # One account can notify several recipients in this transaction. Keep
    # the exclusive guard so recipient locks cannot be taken in reverse order.
    await lock_mutation(db)
    # A background token-maintenance sweep alone must not push to a workspace.
    if session_id and user_id:
        session = await db.get(Session, session_id)
        execution = await db.get(SessionExecution, session_id)
        driver = await db.get(AgentDriverState, session_id)
        if (session and session.user_id == user_id and session.workspace_id == account.workspace_id
                and not session.parent_id and session.kind != "cron" and execution
                and _serving(driver, execution)):
            await emit(db, user_id=user_id, workspace_id=account.workspace_id, session_id=session_id,
                kind="platform_auth_expired", event_key=f"auth:{account.id}:{driver.run_id}",
                name=account.platform, action_id=account.id,
                guard={"kind": "auth", "id": account.id, "generation": execution.generation})
    jobs = (await db.scalars(select(PublishJob).where(PublishJob.platform_account_id == account.id,
        PublishJob.status == "pending", PublishJob.expires_at > now()))).all()
    for job in jobs:
        await emit(db, user_id=job.user_id, workspace_id=job.workspace_id,
            kind="platform_auth_expired", event_key=f"auth:{account.id}:publish:{job.id}",
            name=account.platform, action_id=account.id,
            guard={"kind": "auth", "id": account.id, "publishId": job.id})


def _serving(driver, execution) -> bool:
    """A run holds the session's live Driver lease (agent.driver._is_live, on this clock) for its current turn."""
    return bool(driver is not None and driver.phase != "idle" and driver.run_id
                and driver.lease_expires_at and utc(driver.lease_expires_at) > now()
                and driver.turn_epoch == execution.generation)


async def guard_valid(db, message):
    guard = message.payload.get("guard") or {}
    kind = guard.get("kind")
    if kind == "assistant_result":
        from assistant.notifications import valid_target
        return await valid_target(db, user_id=message.user_id, workspace_id=message.workspace_id,
            link=guard.get("link"), source_key=message.event_key)
    if not kind:
        return True
    if kind == "admin_test":
        from db.models.user import User
        user = await db.get(User, message.user_id)
        return bool(user and user.role == "admin" and user.is_active and not user.is_deleted)
    if kind == "announcement":
        from db.models.notification import Announcement
        row = await db.get(Announcement, guard["id"])
        return bool(row and row.status == "published"
                    and (not row.expires_at or utc(row.expires_at) > now()))
    session_id = message.payload.get("sessionId")
    if kind == "question":
        row = await db.get(QuestionCheckpoint, guard["id"])
        execution = await db.get(SessionExecution, session_id)
        return bool(row and execution and row.status == "pending" and row.generation == execution.generation
                    and (not row.expires_at or utc(row.expires_at) > now()))
    if kind in {"production_review", "production_proposal"}:
        session = await db.get(Session, session_id)
        form = (session.light_production or {}) if session else {}
        if kind == "production_proposal":
            return bool(form.get("proposal") and form.get("revision") == guard["revision"])
        return form.get("page") == "review" and (form.get("run") or {}).get("id") == guard["id"]
    if kind == "production_output":
        from db.models.file_asset import FileAsset

        asset = await db.get(FileAsset, guard["id"])
        return bool(asset and not asset.is_deleted and asset.status == "ready"
                    and asset.user_id == message.user_id and asset.workspace_id == message.workspace_id)
    if kind in {"terminal", "permission"}:
        execution = await db.get(SessionExecution, session_id)
        if not execution or execution.generation != guard["generation"]:
            return False
        driver = await db.get(AgentDriverState, session_id)
        if kind == "permission":
            return bool(_serving(driver, execution) and driver.run_id == guard["runId"])
        session = await db.get(Session, session_id)
        return bool((driver is None or driver.phase == "idle") and not execution.resume_pending and session
                    and session.status == ("error" if guard["failed"] else "idle"))
    if kind == "cron":
        from db.models.cron import CronJob, CronRun
        row, job = await db.get(CronRun, guard["id"]), await db.get(CronJob, guard["jobId"])
        return bool(row and job and row.status == guard["status"]
                    and (job.delivery or {}).get("notifications_enabled", True) is not False)
    if kind == "publish":
        from db.models.publish_job import PublishJob
        row = await db.get(PublishJob, guard["id"])
        return bool(row and row.status == guard["status"])
    if kind == "auth":
        from db.models.platform_account import PlatformAccount
        from db.models.publish_job import PublishJob
        row = await db.get(PlatformAccount, guard["id"])
        if not row or row.deleted_at or row.status != "expired":
            return False
        if session_id:
            execution = await db.get(SessionExecution, session_id)
            return bool(execution and execution.generation == guard["generation"])
        job = await db.get(PublishJob, guard["publishId"])
        return bool(job and job.status == "pending" and utc(job.expires_at) > now())
    return False
