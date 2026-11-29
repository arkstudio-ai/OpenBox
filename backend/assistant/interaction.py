"""The personal assistant's part in durable questions, approvals and run ends.

These are the hooks question/, permission/ and question/runtime.py used to
import from the assistant (docs/kernel-refactor/assistant-interaction.md). Each
method resolves the assistant function when it is called, so the same function
runs with the same arguments, at the same point, in the same transaction and
after the same locks as before, and a test that patches the function still
reaches it. Registered by ``assistant.plugin.AssistantPlugin``.
"""
from __future__ import annotations

from sqlalchemy import select

from agent.extensions import RecordedDecision
from db.models.agent_driver import AgentDriverState
from db.models.message import Message
from db.models.part import Part
from db.models.question import QuestionCheckpoint


def _decision(command) -> RecordedDecision:
    return RecordedDecision(command_id=command.id, reply_id=command.idempotency_key,
                            origin=command.source_ref["kind"], record=command)


class AssistantQuestions:
    """Bound Task questions (``assistant.requests``), main-session decisions (``assistant.pending``),
    the Task hold over saved answers and the main session's resume through its Inbox."""

    name = "assistant.requests"

    async def bind_locked(self, db, session, execution, row):
        from assistant.requests import bind_question
        return await bind_question(db, session, execution, row)

    def deadline_changed(self, row):
        binding = (row.continuation or {}).get("assistant_request")
        if binding and binding.get("request_revision"):
            from assistant.requests import _revision
            return {"assistant_request": {**binding, "request_revision": _revision(row, binding)}}
        return None

    async def changed_locked(self, db, row, event):
        from assistant.requests import emit_question_change
        await emit_question_change(db, row, event)

    async def check_read(self, db, row):
        from assistant.requests import validate_question_read
        await validate_question_read(db, row)

    async def visible(self, db, row):
        from assistant.policy import AssistantError
        from assistant.requests import validate_question_read
        from question.question import QuestionGone
        try:
            await validate_question_read(db, row)
        except (AssistantError, QuestionGone):
            return False
        return True

    async def take_reply(self, row, *, answers, attachments, **binding):
        from assistant.requests import maybe_reply
        return await maybe_reply(row, answers=answers, attachments=attachments, **binding)

    async def owns_reply_locked(self, db, row):
        from assistant.requests import question_task
        return await question_task(db, row) is not None

    def detachable(self, row, session):
        from assistant.pending import detachable
        return detachable(row, session)

    async def finish_detached_locked(self, db, session, execution, row, *, enqueue):
        from assistant.pending import finish_locked
        await finish_locked(db, session, execution, row, enqueue=enqueue)

    async def superseded_locked(self, db, session, execution, row):
        from assistant.pending import detachable, detach_locked, finish_locked
        if not detachable(row, session):
            return False
        # Conversation generations are not task identities. Keep the exact
        # preparation/confirmation alive while a new topic gets its own run.
        if row.status in ("answered", "rejected"):
            row.detached = True
            await finish_locked(db, session, execution, row)
        else:
            await detach_locked(db, session, row)
        return True

    # The answer-time Task hold is TaskHoldCheck at HoldPoint.ANSWER_APPLY (assistant.plugin).

    async def verify_locked(self, db, session, execution, row):
        from assistant.policy import AssistantError
        from assistant.requests import apply_guard
        from question.question import QuestionGone
        try:
            command = await apply_guard(db, session, execution, row)
        except AssistantError as error:
            raise QuestionGone("unverified") from error
        return None if command is None else _decision(command)

    async def apply_failed_locked(self, db, row, error_code):
        from assistant.requests import decision_for, finish_decision
        command = await decision_for(db, row.id)
        if command is not None and command.state == "accepted":
            finish_decision(command, "failed", error_code=error_code)
            return True
        return False

    async def applied_locked(self, db, row, decision):
        from assistant.requests import emit_question_change, finish_decision
        finish_decision(decision.record, "applied")
        await emit_question_change(db, row, "question.applied")

    def resumes_through_inbox(self, session):
        # Every main turn binds exactly one claimed input (assistant.budget).
        return session.kind == "assistant"

    async def queue_resume_locked(self, db, session, execution, generation):
        from agent.inbox import accept_inbox_item_locked
        from assistant.identities import inbox_key
        from question import runtime
        voice = await voice_turn(db, session.id, session.user_id, generation)
        await accept_inbox_item_locked(db, session, delivery="followup",
            prompt="The user answered the question card above; the answer is in that tool call's result. Continue.",
            client_id=inbox_key("question-answer", session.id, generation, runtime.now().isoformat()),
            agent="assistant", model=voice.model if voice else session.model,
            variant=voice.variant if voice else session.variant, origin="system_recovery",
            origin_ref={"entrypoint": "question_answer", "actor_user_id": session.user_id, "generation": generation,
                        **({"voice": True} if voice else {})})


async def voice_turn(db, session_id: str, user_id: str, generation: int) -> Message | None:
    """The user message of a voice turn the answered card belongs to, or None.

    A voice turn runs on its own faster model (VoiceConfig.turn_model); after
    a card answered in the call it goes on with that model, so the caller
    hears the outcome as soon as a typed turn would show it. A continuation
    of such a turn is marked ``voice`` and keeps it too.
    """
    row = await db.scalar(select(QuestionCheckpoint).where(
        QuestionCheckpoint.session_id == session_id, QuestionCheckpoint.user_id == user_id,
        QuestionCheckpoint.generation == generation, QuestionCheckpoint.status.in_(("answered", "rejected")))
        .order_by(QuestionCheckpoint.updated_at.desc(), QuestionCheckpoint.id.desc()).limit(1))
    reply = await db.get(Message, row.message_id) if row is not None and row.message_id else None
    turn = await db.get(Message, reply.parent_id) if reply is not None and reply.parent_id else None
    if turn is None or turn.role != "user" or turn.session_id != session_id or not turn.model:
        return None
    part = await db.scalar(select(Part).where(Part.message_id == turn.id, Part.type == "text")
                           .order_by(Part.created_at, Part.id).limit(1))
    origin = ((part.data or {}).get("origin_ref") or {}) if part is not None else {}
    return turn if origin.get("entrypoint") == "assistant_voice" or origin.get("voice") else None


class PlacementProjectName:
    """The new project's name a placement answer may carry (``reply(..., placement_project_name=...)``)."""

    name = "placement_project_name"

    def check(self, row, value):
        from assistant.placement import KIND
        if not (row.continuation or {}).get(KIND):
            raise ValueError("A project name only belongs to a placement choice")

    def prepare(self, row, answers, value):
        from assistant.placement import KIND, new_project_option
        from assistant.project_tools import MAX_NAME, _clean
        placement = (row.continuation or {}).get(KIND)
        name = _clean(value)
        if (not placement or new_project_option(placement) is None
                or answers != [[new_project_option(placement)]] or not name or len(name) > MAX_NAME):
            raise ValueError("Invalid project name or placement option")
        return name

    def same(self, row, prepared):
        from assistant.placement import KIND
        return row.continuation[KIND].get("project_name") == prepared

    def continuation(self, row, prepared):
        from assistant.placement import KIND
        return {KIND: {**row.continuation[KIND], "project_name": prepared}}


class AssistantRuns:
    """An explicit stop of a main-session report run closes that report in the stop's transaction."""

    name = "assistant.report_stop"

    async def cancel_requested_locked(self, db, session, *, expected_run_id):
        if session.kind != "assistant":
            return None
        from assistant.report_stop import stop_report_locked
        # The driver's interactive stop names no run: the one it just asked to abort.
        target_run = expected_run_id or await db.scalar(select(AgentDriverState.run_id).where(
            AgentDriverState.session_id == session.id))
        return target_run if await stop_report_locked(db, session, expected_run_id=target_run) else None


class AssistantApprovals:
    """Durable, Task-bound permission requests (``assistant.permission_requests``)."""

    name = "assistant.permission_requests"

    async def register(self, request):
        from assistant.permission_requests import register
        return await register(request)

    async def take_reply(self, request_id, action, message, user_id, **binding):
        from assistant.permission_requests import maybe_reply
        return await maybe_reply(request_id, action, message, user_id, **binding)

    async def refuse_reply(self, request):
        # Legacy Redis-only requests cannot be retroactively bound to a Task run.
        # This also blocks a missing SQL request from falling back to cached data.
        from permission.permission import _use_db
        if not _use_db():
            return
        from db.base import get_db_session
        from db.models.assistant import AssistantTask
        async with get_db_session() as db:
            linked = await db.scalar(select(AssistantTask.id).where(
                AssistantTask.execution_session_id == request.session_id))
        if linked or request.assistant:
            from assistant.policy import AssistantError
            raise AssistantError(410, "PERMISSION_GONE", "This legacy permission needs a fresh request")

    async def consume(self, request):
        from assistant import permission_requests as durable
        from assistant.policy import AssistantError
        from permission.permission import PermissionUnavailableError
        try:
            return await durable.consume(request)
        except AssistantError as error:
            raise PermissionUnavailableError() from error

    async def application_failed(self, request):
        from assistant import permission_requests as durable
        await durable.application_failed(request)

    async def close(self, request):
        from assistant.permission_requests import close
        await close(request)


def register_interaction(registry) -> None:
    """The assistant's question, answer-extra, run and approval registrations (assistant.plugin)."""
    registry.add_question_interaction(AssistantQuestions())
    registry.add_answer_extra(PlacementProjectName())
    registry.add_run_participant(AssistantRuns())
    registry.add_approval_interaction(AssistantApprovals())
