"""Push and inbox notices for durable questions, approvals and finished runs.

The kernel used to call ``notifications.events`` itself from question/ and
permission/ (docs/kernel-refactor/plugin-interfaces.md). These hooks call
the same functions at the same points, in the same transactions, so the
notification row locks (``auth.mobile.lock_notification``) are taken where
they were; only a run's end is told after its transaction committed. Each
method resolves the function when it is called.

Its background work: the push delivery worker (with the providers it sends
through, kept on ``app.state.push_providers`` for api/push.py) and the inbox
janitor that publishes scheduled announcements and applies their retention.
"""
from __future__ import annotations


class QuestionNotices:
    """A card waiting for input or approval, and its notice withdrawn once it was answered or invalidated."""

    name = "notifications.questions"

    async def waiting_locked(self, db, session, row):
        from notifications.events import question_waiting
        await question_waiting(db, session, row)

    async def resolved_locked(self, db, row):
        from notifications.events import cancel_event
        await cancel_event(db, row.user_id, f"question:{row.id}")

    async def invalidated_locked(self, db, row):
        from notifications.events import cancel_event
        await cancel_event(db, row.user_id, f"question:{row.id}")


class RunNotices:
    """「任务完成」/「任务失败」 once a run's end of the question runtime committed.

    Its own transaction: a notice that fails is logged by the kernel and never
    turns the finished turn into a failed one.
    """

    name = "notifications.runs"

    async def finished(self, ticket, *, failed):
        from db.base import get_db_session
        from db.models.session import Session
        from notifications.events import task_finished
        async with get_db_session() as db:
            session = await db.get(Session, ticket.session_id)
            if session is None or session.is_deleted or session.user_id != ticket.user_id:
                return
            await task_finished(db, session, ticket, failed=failed)


class ApprovalNotices:
    """A permission request waiting for approval, and its notice withdrawn when the wait ends."""

    name = "notifications.approvals"

    async def waiting(self, request, ticket):
        from notifications.events import permission_waiting
        await permission_waiting(request, ticket)

    async def resolved(self, request_id, user_id):
        from notifications.events import permission_resolved
        await permission_resolved(request_id, user_id)


class NotificationsPlugin:
    name = "notifications"
    background_services = frozenset({"push", "inbox_janitor"})

    def __init__(self) -> None:
        self._push = self._janitor = None

    def register(self, registry) -> None:
        registry.add_question_interaction(QuestionNotices())
        registry.add_run_participant(RunNotices())
        registry.add_approval_interaction(ApprovalNotices())

    async def start_background(self, app) -> None:
        from notifications.announcements import InboxJanitor
        from notifications.providers import PushProviders
        from notifications.runtime import PushWorker
        app.state.push_providers = PushProviders.from_env()
        self._push = PushWorker(app.state.push_providers)
        self._push.start()
        self._janitor = InboxJanitor()
        self._janitor.start()

    def stop_background(self, app) -> dict:
        stops = {}
        if self._push is not None:
            stops["push"] = self._push.stop()
        if self._janitor is not None:
            stops["inbox_janitor"] = self._janitor.stop()
        return stops
