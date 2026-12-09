"""Versioned, actor-bound decisions for existing Question checkpoints.

Questions remain the pending read model and continuation outbox. Commands own
the immutable human decision and its application receipt; neither reading a
card nor replaying a transport response grants authority to a later run.
"""
from sqlalchemy import select

from assistant.commands import _authority, command_digest, task_locked
from assistant.policy import AssistantError, lock_actor
from assistant.transactions import begin_snapshot, read_session
from core.identifier import generate_id
from db.base import get_db_session
from db.models.agent_driver import AgentDriverState
from db.models.assistant import AssistantCommand, AssistantTask
from db.models.question import QuestionCheckpoint, SessionExecution
from question import runtime
from session.internal_parts import begin_session_write


async def question_task(db, row, *, lock=False):
    task = await db.scalar(select(AssistantTask).where(AssistantTask.execution_session_id == row.session_id))
    saved = (row.continuation or {}).get("assistant_request")
    if task is None:
        if saved:
            raise AssistantError(404, "ASSISTANT_REQUEST_UNAVAILABLE", "Request is unavailable")
        return None
    if task.user_id != row.user_id:
        raise AssistantError(404, "ASSISTANT_REQUEST_UNAVAILABLE", "Request is unavailable")
    await _authority(db, user_id=row.user_id, workspace_id=task.workspace_id, main_id=task.assistant_session_id)
    task, session = await task_locked(db, user_id=row.user_id, workspace_id=task.workspace_id,
        main_id=task.assistant_session_id, task_id=task.id, lock=lock)
    if saved and (saved.get("task_id") != task.id or saved.get("assistant_session_id") != task.assistant_session_id
                  or saved.get("workspace_id") != task.workspace_id or saved.get("project_id") != task.project_id):
        raise AssistantError(404, "ASSISTANT_REQUEST_UNAVAILABLE", "Request is unavailable")
    return task, session


def _decided(questions):
    """The questions a decision is about. An approval card's countdown (``detail.live_deadline``) is the
    asking run's wait, not the request: recovery clears it when the run dies (``question.approvals``),
    and an answer given on the card before that must still apply after it."""
    return [{**question, "detail": {key: value for key, value in question["detail"].items()
                                    if key != "live_deadline"}}
            if isinstance(question.get("detail"), dict) and "live_deadline" in question["detail"] else question
            for question in questions]


def _revision(row, binding):
    revision = command_digest({"kind": "question", "id": row.id, "actor": row.user_id,
        "session": row.session_id, "turn": row.generation, "message": row.message_id, "part": row.part_id,
        "task": binding["task_id"], "main": binding["assistant_session_id"], "workspace": binding["workspace_id"],
        "run": binding["run_id"], "generation": binding["generation"], "options": _decided(row.questions),
        "continuation_kind": row.continuation.get("kind"),
        "expires": runtime.utc(row.expires_at).isoformat() if row.expires_at else None})
    if row.continuation.get("kind") == "plan_exit":
        revision = command_digest({"base": revision, "plan_part_id": row.continuation.get("plan_part_id"),
                                   "plan_digest": row.continuation.get("plan_digest")})
    return revision


async def bind_question(db, session, execution, row):
    """The binding a linked Task's question saves when asked (``{"assistant_request": ...}``), or None.

    The kernel merges it into ``row.continuation`` (QuestionInteraction.bind_locked).
    """
    linked = await question_task(db, row)
    if linked is None:
        return None
    task, _ = linked
    if row.continuation.get("kind") == "plan_exit":
        from assistant.plans import validate_review
        await validate_review(db, row, pending=True)
    driver = await db.get(AgentDriverState, session.id)
    # The asking run holds the Driver row for the current turn.
    if (driver is None or not driver.run_id or driver.phase == "idle" or driver.turn_epoch != execution.generation
            or driver.user_id != row.user_id or driver.generation < 1):
        raise AssistantError(409, "ASSISTANT_REQUEST_RUN_REQUIRED", "A current execution run must ask the question")
    binding = {"kind": "question", "task_id": task.id, "assistant_session_id": task.assistant_session_id,
        "workspace_id": task.workspace_id, "project_id": task.project_id,
        "run_id": driver.run_id, "generation": driver.generation,
        "options_hash": command_digest({"questions": row.questions})}
    binding["request_revision"] = _revision(row, binding)
    return {"assistant_request": binding}


async def validate_question_read(db, row):
    linked = await question_task(db, row)
    if linked and not row.continuation.get("assistant_request"):
        from question.question import QuestionGone
        # Legacy pending linked calls did not save a Driver identity. Never
        # attach their approval to whatever run happens to be current now.
        raise QuestionGone("unverified")
    if linked and row.continuation.get("kind") == "plan_exit":
        from assistant.plans import validate_review
        await validate_review(db, row)
    return linked


async def current_question_counts(db, user_id, tasks) -> dict[str, int]:
    """Per task execution session, its pending questions the user can still answer.

    A bare count of pending rows kept a reopened assistant showing a task as
    waiting for a card that no request list offers any more (superseded by a
    later run, cancelled, or consumed). A bound card counts only while it is
    current (``_fresh``); a question without a binding counts as before.
    """
    from question.question import QuestionGone
    tasks_by_session = {task.execution_session_id: task for task in tasks}
    if not tasks_by_session:
        return {}
    rows = (await db.execute(select(QuestionCheckpoint, SessionExecution)
        .join(SessionExecution, SessionExecution.session_id == QuestionCheckpoint.session_id)
        .where(QuestionCheckpoint.session_id.in_(list(tasks_by_session)), QuestionCheckpoint.user_id == user_id,
               QuestionCheckpoint.status == "pending",
               QuestionCheckpoint.generation == SessionExecution.generation))).all()
    counts: dict[str, int] = {}
    for row, execution in rows:
        if (row.continuation or {}).get("assistant_request"):
            try:
                await _fresh(db, row, execution, tasks_by_session[row.session_id])
            except QuestionGone:
                continue
        counts[row.session_id] = counts.get(row.session_id, 0) + 1
    return counts


async def _fresh(db, row, execution, task):
    from question.question import QuestionGone
    binding = row.continuation.get("assistant_request")
    if not binding or binding.get("request_revision") != _revision(row, binding):
        raise QuestionGone("changed")
    if row.continuation.get("kind") == "plan_exit":
        from assistant.plans import validate_review
        await validate_review(db, row, pending=True)
    if execution is None or row.generation != execution.generation:
        raise QuestionGone("superseded")
    if task.desired_state == "canceled":
        raise QuestionGone("cancelled")
    driver = await db.get(AgentDriverState, row.session_id)
    if (driver is None or driver.user_id != row.user_id or driver.generation < binding["generation"]
            or driver.run_id not in (None, binding["run_id"]) or driver.abort_requested_at is not None):
        raise QuestionGone("superseded")
    if driver.generation > binding["generation"] and await consumed_since(db, row, binding["generation"]):
        # A later generation that consumed input moved the conversation on.
        # One start_run refused (it ran nothing) leaves the card current.
        raise QuestionGone("superseded")
    return binding


async def consumed_since(db, row, generation: int) -> bool:
    """Whether a later generation advanced work, rather than settling the card's own reply."""
    from sqlalchemy import and_, func, not_, or_
    from db.models.agent_inbox import AgentInboxItem
    from db.models.message import Message
    ignored = [and_(AgentInboxItem.state == "settled", AgentInboxItem.outcome == "not_run")]
    reply = await db.get(Message, row.message_id) if row.message_id else None
    if (reply is not None and reply.session_id == row.session_id and reply.user_id == row.user_id
            and reply.role == "assistant" and reply.parent_id):
        # A crash after saving a suspended reply but before settling its input
        # is recovered under a new Driver generation. No new work was consumed.
        # Exempt only that exact input/result pair, never every recovered item.
        ignored.append(and_(AgentInboxItem.state == "settled", AgentInboxItem.outcome == "recovered",
                            AgentInboxItem.message_id == reply.parent_id,
                            AgentInboxItem.result_message_id == reply.id))
    return await db.scalar(select(AgentInboxItem.id).where(
        AgentInboxItem.session_id == row.session_id, AgentInboxItem.user_id == row.user_id,
        AgentInboxItem.generation > generation,
        not_(func.coalesce(or_(*ignored), False)),
    ).limit(1)) is not None


async def emit_question_change(db, row, event_type):
    binding = (row.continuation or {}).get("assistant_request")
    if not binding:
        return
    from db.models.session import Session
    from session.agent_event_log import append_agent_event_locked, ensure_surface_seed_locked
    session = await db.get(Session, row.session_id)
    await ensure_surface_seed_locked(db, session)
    await append_agent_event_locked(db, session, kind="assistant.request.changed",
        payload={"task_id": binding["task_id"], "request_id": row.id, "request_kind": "question"},
        idempotency_key=f"assistant-request:{row.id}:{event_type}:{row.draft_revision}")
    if event_type == "question.cancelled":
        command = await decision_for(db, row.id)
        if command is not None and command.state == "accepted":
            finish_decision(command, "failed", error_code="QUESTION_GONE")


async def decision_for(db, request_id):
    return await db.scalar(select(AssistantCommand).where(AssistantCommand.action == "request_reply",
        AssistantCommand.target_type == "question", AssistantCommand.target_id == request_id))


def finish_decision(command, state, *, error_code=None):
    command.state, command.updated_at = state, runtime.now()
    command.receipt = {**command.receipt, "state": state,
        **({"error_code": error_code} if error_code else {}),
        **({"applied_at": command.updated_at.isoformat()} if state == "applied" else {})}


async def maybe_reply(row, *, answers, attachments=None, reply_id=None,
                      expected_request_revision=None, options_hash=None, source_ref=None, message_context=None):
    """Return None only for an unrelated legacy question; no implicit fallback."""
    async with get_db_session() as db:
        linked = await question_task(db, row)
    if linked is None:
        return None
    if not reply_id or not expected_request_revision or not options_hash:
        raise AssistantError(409, "ASSISTANT_REQUEST_VERSION_REQUIRED", "Reload this question before replying")
    if (not isinstance(reply_id, str) or len(reply_id) > 64
            or not isinstance(expected_request_revision, str) or len(expected_request_revision) != 64
            or not isinstance(options_hash, str) or len(options_hash) != 64):
        raise ValueError("Invalid request reply identity")
    from assistant.request_reply import check_source, lock_context, source_for
    check_source(source_ref, message_context)
    from question import question as questions
    digest = command_digest({"request_kind": "question", "request_id": row.id, "answers": answers,
        "attachments": attachments, "expected_request_revision": expected_request_revision, "options_hash": options_hash,
        "source_ref": source_ref})
    async with get_db_session() as db:
        await begin_session_write(db)
        # Actor -> main (for a language reply) -> execution Session -> Task.
        # Never acquire the main Session while holding the execution lock.
        await lock_actor(db, row.user_id)
        await lock_context(db, message_context)
        task, session = await question_task(db, row, lock=True)
        saved = await db.get(QuestionCheckpoint, row.id, populate_existing=True)
        if saved is None or saved.user_id != row.user_id or saved.session_id != session.id:
            raise AssistantError(404, "ASSISTANT_REQUEST_UNAVAILABLE", "Request is unavailable")
        command = await db.scalar(select(AssistantCommand).where(
            AssistantCommand.actor_user_id == row.user_id, AssistantCommand.workspace_id == task.workspace_id,
            AssistantCommand.assistant_session_id == task.assistant_session_id,
            AssistantCommand.idempotency_key == reply_id))
        if command is not None:
            if (command.payload_digest != digest or command.action != "request_reply"
                    or command.target_type != "question" or command.target_id != row.id):
                raise questions.QuestionConflict("Reply ID was used for different input")
            return dict(command.receipt)
        if await decision_for(db, row.id) is not None:
            raise questions.QuestionConflict("Another reply has already been accepted")
        execution = await runtime.execution_locked(db, session.id, row.user_id)
        binding = await _fresh(db, saved, execution, task)
        if expected_request_revision != binding["request_revision"] or options_hash != binding["options_hash"]:
            raise questions.QuestionGone("changed")
        from assistant.scheduling import require_runnable_locked
        await require_runnable_locked(db, session)
        questions._check_pending(saved, execution)
        source = await source_for(db, task, "question", saved.id, source_ref, message_context,
            {"answers": answers, "attachments": attachments})
        await questions.resolve_locked(db, session, execution, saved, answers=answers, attachments=attachments)
        stamp = runtime.now()
        command_id = generate_id()
        receipt = {"ok": True, "command_id": command_id, "reply_id": reply_id, "request_id": saved.id,
            "request_kind": "question", "task_id": task.id, "session_id": session.id,
            "assistant_session_id": task.assistant_session_id, "request_revision": expected_request_revision,
            "options_hash": options_hash, "status": saved.status, "state": "accepted", "accepted_at": stamp.isoformat()}
        command = AssistantCommand(id=command_id, actor_user_id=row.user_id, workspace_id=task.workspace_id,
            assistant_session_id=task.assistant_session_id, idempotency_key=reply_id, action="request_reply",
            target_type="question", target_id=saved.id, payload_digest=digest, state="accepted", receipt=receipt,
            source_ref={**source, "actor_user_id": row.user_id, "request_id": saved.id,
                        "request_revision": expected_request_revision, "options_hash": options_hash,
                        "decision": {"answers": saved.answers, "attachments": saved.continuation.get("answer_attachments")
                                     or [[] for _ in saved.questions]}},
            created_at=stamp, updated_at=stamp)
        db.add(command)
        await db.flush()
        session_status = session.status
    from bus import bus
    bus.publish("question.rejected" if answers is None else "question.replied", questions._event(saved))
    await runtime.publish_status(session.id, row.user_id, session_status)
    return receipt


def question_version(row) -> str:
    """Identity of the exact task form shown to a voice caller."""
    drafts = row.draft or []
    return command_digest({"id": row.id, "session": row.session_id, "user": row.user_id,
        "generation": row.generation, "questions": row.questions,
        # Opening/selecting a form materializes empty draft slots. That is not
        # a new question to announce; actual attachment changes still fence answers.
        "draft_attachments": [(drafts[index].get("attachments") or []) if index < len(drafts) else []
                              for index in range(len(row.questions))],
        "kind": (row.continuation or {}).get("kind"),
        "expires": runtime.utc(row.expires_at).isoformat() if row.expires_at else None})


async def _check_shown_question(db, row, session, expected_version):
    if expected_version is None:
        return
    from question.question import QuestionConflict
    from assistant.request_answers import answerable
    if question_version(row) != expected_version or (await answerable(db, row, session))[0]:
        raise QuestionConflict("The displayed question changed; reload before answering")


async def assistant_answer(row, answers, *, answered_by: dict, attachments=None, expected_version=None) -> dict:
    """Apply the personal assistant's own answer to an ordinary question (V2 D6).

    The caller (assistant.request_answers) checked the question is one the
    assistant may answer, and its files for a file choice. A watched task's
    question goes through the same versioned command as a human reply, with an
    assistant source; any other conversation's question is resolved directly.
    Either way the answer is marked so the conversation shows "由个人助理代答".
    """
    from bus import bus
    from billing.plan_quote import gate_answer
    from question import question as questions
    # A priced plan the workspace cannot pay for is refused before anything is
    # scheduled, exactly as a click on the card is (question._resolve).
    await gate_answer(row.session_id, row.questions, answers)
    async with get_db_session() as db:
        linked = await question_task(db, row)
    if linked is None:
        async with runtime.transaction(row.session_id, row.user_id, fence=False) as (db, session, execution):
            saved = await db.get(QuestionCheckpoint, row.id, populate_existing=True)
            if saved is None or saved.user_id != row.user_id or saved.session_id != session.id:
                raise AssistantError(404, "ASSISTANT_REQUEST_UNAVAILABLE", "Question is unavailable")
            if await question_task(db, saved) is not None:
                raise questions.QuestionConflict("Question scope changed; reload before answering")
            await _check_shown_question(db, saved, session, expected_version)
            saved.continuation = {**saved.continuation, "answered_by": answered_by}
            changed = await questions.resolve_locked(db, session, execution, saved, answers=answers,
                                                     attachments=attachments, source_kind="assistant")
            session_status = session.status
        if changed:
            bus.publish("question.replied", questions._event(saved))
            await runtime.publish_status(saved.session_id, row.user_id, session_status)
        return {"ok": True, "status": saved.status, "session_id": saved.session_id}
    reply_id = f"assistant-answer:{row.id}"
    digest = command_digest({"request_kind": "question", "request_id": row.id, "answers": answers,
                             "answered_by": answered_by, **({"attachments": attachments} if attachments else {})})
    async with get_db_session() as db:
        await begin_session_write(db)
        await lock_actor(db, row.user_id)
        task, session = await question_task(db, row, lock=True)
        saved = await db.get(QuestionCheckpoint, row.id, populate_existing=True)
        if saved is None or saved.user_id != row.user_id or saved.session_id != session.id:
            raise AssistantError(404, "ASSISTANT_REQUEST_UNAVAILABLE", "Request is unavailable")
        await _check_shown_question(db, saved, session, expected_version)
        command = await db.scalar(select(AssistantCommand).where(
            AssistantCommand.actor_user_id == row.user_id, AssistantCommand.workspace_id == task.workspace_id,
            AssistantCommand.assistant_session_id == task.assistant_session_id,
            AssistantCommand.idempotency_key == reply_id))
        if command is not None:
            if command.payload_digest != digest:
                raise questions.QuestionConflict("This question was already answered differently")
            return dict(command.receipt)
        if await decision_for(db, row.id) is not None:
            raise questions.QuestionConflict("Another reply has already been accepted")
        execution = await runtime.execution_locked(db, session.id, row.user_id)
        binding = await _fresh(db, saved, execution, task)
        from assistant.scheduling import require_runnable_locked
        await require_runnable_locked(db, session)
        questions._check_pending(saved, execution)
        saved.continuation = {**saved.continuation, "answered_by": answered_by}
        await questions.resolve_locked(db, session, execution, saved, answers=answers, attachments=attachments,
                                       source_kind="assistant")
        stamp = runtime.now()
        command_id = generate_id()
        receipt = {"ok": True, "command_id": command_id, "reply_id": reply_id, "request_id": saved.id,
            "request_kind": "question", "task_id": task.id, "session_id": session.id,
            "assistant_session_id": task.assistant_session_id, "request_revision": binding["request_revision"],
            "options_hash": binding["options_hash"], "status": saved.status, "state": "accepted",
            "accepted_at": stamp.isoformat(), "answered_by": "assistant"}
        db.add(AssistantCommand(id=command_id, actor_user_id=row.user_id, workspace_id=task.workspace_id,
            assistant_session_id=task.assistant_session_id, idempotency_key=reply_id, action="request_reply",
            target_type="question", target_id=saved.id, payload_digest=digest, state="accepted", receipt=receipt,
            source_ref={**answered_by, "kind": "assistant_answer", "actor_user_id": row.user_id,
                        "request_id": saved.id, "request_revision": binding["request_revision"],
                        "options_hash": binding["options_hash"],
                        "decision": {"answers": saved.answers, "attachments": saved.continuation.get(
                            "answer_attachments") or [[] for _ in saved.questions]}},
            created_at=stamp, updated_at=stamp))
        await db.flush()
        session_status = session.status
    bus.publish("question.replied", questions._event(saved))
    await runtime.publish_status(session.id, row.user_id, session_status)
    return receipt


async def apply_guard(db, session, execution, row):
    """Recheck a saved decision before its existing SQL continuation applies."""
    linked = await question_task(db, row)
    if linked is None:
        return None
    task, _ = linked
    binding = await _fresh(db, row, execution, task)
    command = await decision_for(db, row.id)
    expected = {"answers": row.answers, "attachments": row.continuation.get("answer_attachments") or [[] for _ in row.questions]}
    # The assistant answers only ordinary questions on its own (V2 D6).
    assistant_answer = (command is not None and command.source_ref.get("kind") == "assistant_answer"
                        and row.continuation.get("kind") == "question")
    if (command is None or command.state != "accepted" or command.actor_user_id != row.user_id
            or command.workspace_id != task.workspace_id or command.assistant_session_id != task.assistant_session_id
            or (command.source_ref.get("kind") not in {"human_card", "human_message"} and not assistant_answer)
            or command.source_ref.get("decision") != expected
            or command.receipt.get("request_revision") != binding["request_revision"]):
        from question.question import QuestionGone
        raise QuestionGone("unverified")
    if assistant_answer:
        return command
    from assistant.request_reply import validate_saved_source
    try:
        await validate_saved_source(db, task, command.source_ref)
    except AssistantError as error:
        from question.question import QuestionGone
        raise QuestionGone("unverified") from error
    return command


async def list_requests(*, user_id, workspace_id, main_id, cursor=None, limit=20, db=None):
    from question import question as questions
    if not 1 <= limit <= 50:
        raise ValueError("Invalid page size")
    owns_snapshot = db is None
    async with read_session(db) as db:
        if owns_snapshot:
            await begin_snapshot(db)
        await _authority(db, user_id=user_id, workspace_id=workspace_id, main_id=main_id)
        query = select(QuestionCheckpoint).join(AssistantTask,
            AssistantTask.execution_session_id == QuestionCheckpoint.session_id).join(SessionExecution,
            SessionExecution.session_id == QuestionCheckpoint.session_id).where(
                AssistantTask.user_id == user_id, AssistantTask.workspace_id == workspace_id,
                AssistantTask.assistant_session_id == main_id, QuestionCheckpoint.user_id == user_id,
                QuestionCheckpoint.status == "pending", QuestionCheckpoint.generation == SessionExecution.generation)
        if cursor:
            query = query.where(QuestionCheckpoint.id > cursor)
        rows = list((await db.scalars(query.order_by(QuestionCheckpoint.id).limit(limit + 1))).all())
        items = []
        for row in rows[:limit]:
            try:
                task, _ = await validate_question_read(db, row)
                await _fresh(db, row, await db.get(SessionExecution, row.session_id), task)
                questions._check_pending(row, await db.get(SessionExecution, row.session_id))
            except (AssistantError, questions.QuestionGone):
                continue
            from db.models.project import Project
            project = await db.get(Project, task.project_id)
            items.append({**questions._request(row).model_dump(), "task_title": task.title, "project_name": project.name})
        receipts = []
        commands = (await db.scalars(select(AssistantCommand).where(
            AssistantCommand.actor_user_id == user_id, AssistantCommand.workspace_id == workspace_id,
            AssistantCommand.assistant_session_id == main_id, AssistantCommand.action == "request_reply",
            AssistantCommand.target_type == "question").order_by(AssistantCommand.created_at.desc()).limit(10))).all()
        for command in commands:
            row = await db.get(QuestionCheckpoint, command.target_id)
            if row is None:
                continue
            try:
                await question_task(db, row)
            except AssistantError:
                continue
            receipts.append(dict(command.receipt))
        return {"items": items, "next_cursor": rows[limit - 1].id if len(rows) > limit else None,
                "receipts": receipts}
