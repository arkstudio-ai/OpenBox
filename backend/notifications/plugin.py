"""Push and inbox notices for durable questions, approvals and finished runs.

The kernel used to call ``notifications.events`` itself from question/ and
permission/ (docs/kernel-refactor/assistant-interaction.md). These hooks call
the same functions at the same points, in the same transactions, so the
notification row locks (``auth.mobile.lock_notification``) are taken where
they were. Each method resolves the function when it is called.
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
    """「任务完成」/「任务失败」 when a run of the question runtime ends."""

    name = "notifications.runs"

    async def finished_locked(self, db, session, ticket, *, failed):
        from notifications.events import task_finished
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

    def register(self, registry) -> None:
        registry.add_question_interaction(QuestionNotices())
        registry.add_run_participant(RunNotices())
        registry.add_approval_interaction(ApprovalNotices())
