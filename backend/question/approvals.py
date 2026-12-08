"""Permission approvals as durable question cards (docs/plans/durable-approvals.md).

A tool call whose permission checks need the person files one card: a
``QuestionCheckpoint`` whose ``continuation.kind`` is ``approval`` and whose
``checks`` hold every permission plane of the call that asks. Its question
offers 「允许一次」「始终允许」「拒绝」 and is answered like any question
(``question.reply`` by option text, or ``reject``).

While the run lives, the call waits here (``authorize``): the card is read once
a second, and a ``question.replied`` in this process wakes the wait sooner. The
waiter applies the answer itself, in one transaction under the Session lock and
the run's live Driver lease: a product re-verifies the decision it bound, an
"always" writes its ``permission_rules`` rows, and the card is ``applied``. The
same call then goes on. The wait ends at ``continuation.live_deadline``
(the card ``expired``) or with the run's abort.

Once the run is dead, its recovery (or the end of its run) leaves a durable card
waiting like a question (``settle_turn_locked``); the continuation worker
answers the call with "allowed, not executed yet" (``apply_locked``) and keeps
a one-use grant on the card that the next call with the same checks in the same
turn consumes before asking. Nested calls and sub-agent and cron sessions only
wait while the run lives (``live_only``): their cards are cancelled instead.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from sqlalchemy import select

from agent import extensions as ext
from agent.driver import driver_hold_locked
from bus import bus
from bus.events import QUESTION_REJECTED, QUESTION_REPLIED
from core.identifier import generate_id
from core.log import create_logger
from db.base import get_db_session
from db.models.part import Part
from db.models.question import QuestionCheckpoint
from permission import permission as rules
from question import runtime

log = create_logger("question.approvals")

#: ``continuation["kind"]`` of an approval card (``agent.extensions.KERNEL_CONTINUATIONS``).
KIND = "approval"

#: How long a live run waits for an answer. The run holds its Driver lease and
#: a concurrency slot meanwhile; a dead run's card has no deadline.
LIVE_DEADLINE_SECONDS = 300

#: The waiter reads its card this often. A local ``question.replied`` only shortens the wait.
POLL_SECONDS = 1.0

ONCE, ALWAYS, REJECT = "once", "always", "reject"

#: The options in card order; the answer is the label, ``detail.options`` names it.
OPTIONS = ((ONCE, "允许一次"), (ALWAYS, "始终允许"), (REJECT, "拒绝"))

UNAVAILABLE_TITLE = "Permission unavailable"
UNAVAILABLE_OUTPUT = ("The original permission request is no longer valid. No approval was applied; "
                      "request fresh confirmation.")
REJECTED_TITLE = "Permission rejected"
REJECTED_OUTPUT = "The user rejected permission to use this tool."
ALLOWED_TITLE = "Permission granted"
ALLOWED_OUTPUT = ("The user allowed this call, but it has not run yet. If it is still needed, call it again "
                  "with the same arguments; that call runs without asking.")
ALWAYS_OUTPUT = ("The user always allowed calls like this one in this project and this kind of execution "
                 "space, but this call has not run yet. If it is still needed, call it again with the same "
                 "arguments.")

#: Cards waiting in this process, by id: set by a reply or cancellation published here or by another worker.
_wakers: dict[str, asyncio.Event] = {}


def _wake(event: dict) -> None:
    waker = _wakers.get(str((event.get("data") or {}).get("id") or ""))
    if waker is not None:
        waker.set()


for _event in (QUESTION_REPLIED, QUESTION_REJECTED, "question.cancelled"):
    bus.subscribe(_event, _wake)


def is_approval(row) -> bool:
    return (row.continuation or {}).get("kind") == KIND


def _distinct(values) -> list[str]:
    return list(dict.fromkeys(values))


def _scope_text(tool: str, always: list[str]) -> str:
    """What 「始终允许」 remembers, in the words the clients use (``chat:permission.alwaysScope*``)."""
    if not always:
        return "目标含通配符，始终允许只对本次生效，下次仍会询问"
    if always == ["*"]:
        return f"始终允许后，仅在当前项目的同类运行环境（沙箱或云电脑）中不再询问 {tool} 操作"
    return "始终允许只记住这些目标，仅在当前项目的同类运行环境（沙箱或云电脑）中有效：" + "、".join(always)


def card_question(tool: str, args: dict, checks: list[dict], live_deadline: datetime | None) -> dict:
    """The card's one question: the tool and its targets, and the three answers."""
    from question.question import Question, QuestionOption
    patterns = _distinct(p for check in checks for p in check["patterns"])
    always = _distinct(p for check in checks for p in check["always"])
    targets = [pattern for pattern in patterns if pattern != "*"]
    shown = "、".join(targets)
    if len(shown) > 300:
        shown = shown[:300] + "…"
    descriptions = {ONCE: "只允许这一次调用", ALWAYS: _scope_text(tool, always), REJECT: "不执行这次调用"}
    return Question(
        question=f"允许 {tool} 访问 {shown} 吗？" if targets else f"允许调用 {tool} 吗？",
        options=[QuestionOption(label=label, description=descriptions[key]) for key, label in OPTIONS],
        multiple=False, custom=False, kind=KIND,
        detail={"kind": KIND, "present": "sheet",
                "options": [{"id": ONCE}, {"id": ALWAYS}, {"id": REJECT, "role": "cancel"}],
                "tool": tool, "patterns": patterns, "always": always, "input": args,
                "live_deadline": live_deadline.isoformat() if live_deadline else None},
    ).model_dump()


def action_of(row) -> str | None:
    """``once``, ``always`` or ``reject`` for an answered or rejected card, else None."""
    if row.status == "rejected":
        return REJECT
    if row.status != "answered" or not row.answers or not row.answers[0]:
        return None
    labels = dict((label, key) for key, label in OPTIONS)
    return labels.get(row.answers[0][0])


def _granted_rules(row) -> list[rules.Rule]:
    return [rules.Rule(permission=check["permission"], pattern=pattern, action="allow")
            for check in row.continuation.get("checks") or () for pattern in check.get("always") or ()]


def _scope(row) -> tuple[str | None, str | None]:
    continuation = row.continuation or {}
    return continuation.get("project_id") or None, continuation.get("execution_space_kind") or None


def _request(row) -> rules.PermissionRequest:
    """The card as the permission trajectory facts describe a request."""
    detail = (row.questions[0].get("detail") or {}) if row.questions else {}
    return rules.PermissionRequest(
        id=row.id, user_id=row.user_id, session_id=row.session_id, tool=detail.get("tool") or "",
        input=detail.get("input") or {}, patterns=detail.get("patterns") or [],
        created_at=runtime.utc(row.created_at).isoformat())


async def _assert_live_locked(db, execution, ticket: runtime.RunTicket) -> None:
    """The run's own fences, under the Session lock: its turn, and its live Driver lease serving it."""
    reason = None
    if runtime.is_revoked(ticket.run_id):
        reason = "revoked"
    else:
        reason = runtime.start_verdict(execution.generation, await driver_hold_locked(db, ticket.session_id),
                                       ticket)
    if reason is not None:
        raise runtime.RunRevoked(ticket, reason, "approval")


async def _take_grant_locked(db, execution, checks: list[dict], part_id: str) -> bool:
    """Consume the turn's unused grant for exactly these checks, if a dead run's card left one."""
    rows = (await db.scalars(select(QuestionCheckpoint).where(
        QuestionCheckpoint.session_id == execution.session_id,
        QuestionCheckpoint.generation == execution.generation,
        QuestionCheckpoint.status == "answered", QuestionCheckpoint.applied.is_(True),
    ).order_by(QuestionCheckpoint.created_at, QuestionCheckpoint.id))).all()
    for row in rows:
        grant = (row.continuation or {}).get("grant")
        if is_approval(row) and grant and grant.get("consumed_by") is None and grant.get("checks") == checks:
            row.continuation = {**row.continuation, "grant": {**grant, "consumed_by": part_id}}
            row.updated_at = runtime.now()
            return True
    return False


async def _file_locked(db, session, execution, ticket, *, tool: str, args: dict, checks: list[dict],
                       part_id: str | None, message_id: str | None, nested: bool, project_id: str | None,
                       execution_space_kind: str | None) -> QuestionCheckpoint | None:
    """The call's card, or None when a grant this turn already answers it."""
    part = await db.get(Part, part_id) if part_id and not nested else None
    direct = (part is not None and part.session_id == session.id and part.user_id == session.user_id
              and part.message_id == message_id and part.provider_dialect != "nested")
    if direct and await _take_grant_locked(db, execution, checks, part.id):
        return None
    if direct and await db.scalar(select(QuestionCheckpoint.id).where(QuestionCheckpoint.part_id == part.id)):
        # The call's second authorization (a delegated target) asks on a card of its own.
        direct = False
    # A nested call's part is not a call the model can make again, and sub-agent and
    # cron sessions are resumed by their parent or not at all: those cards only live with the run.
    live_only = not direct or bool(session.parent_id) or session.kind == "cron"
    now = runtime.now()
    deadline = now + timedelta(seconds=LIVE_DEADLINE_SECONDS)
    from agent.recording import current
    from question.question import DraftAnswer, record_checkpoint
    # The call's trajectory identity, for the facts of an answer applied after its run died.
    trace = current()
    row = QuestionCheckpoint(
        id=generate_id(), session_id=session.id, user_id=session.user_id, generation=execution.generation,
        message_id=message_id if direct else None, part_id=part.id if direct else None, status="pending",
        questions=[card_question(tool, args, checks, deadline)],
        draft=[DraftAnswer().model_dump(exclude_none=True)], draft_revision=0,
        continuation={"kind": KIND, "checks": checks, "project_id": project_id,
                      "execution_space_kind": execution_space_kind, "run_id": ticket.run_id,
                      "live_deadline": deadline.isoformat(), "live_only": live_only,
                      "trace_context": trace.to_dict() if trace is not None else None},
        applied=False, created_at=now, updated_at=now, expires_at=None,
    )
    db.add(row)
    await db.flush()
    # A product binds the card to its own state (an assistant Task: QuestionInteraction.bind_locked).
    await ext.bind_question_locked(db, session, execution, row)
    await record_checkpoint(db, row, execution, "question.asked")
    await ext.question_waiting_locked(db, session, row)
    return row


async def authorize(ctx, *, session_id: str, user_id: str, tool: str, args: dict, checks: list[dict],
                    project_id: str | None, execution_space_kind: str | None, nested: bool = False) -> None:
    """Ask the person for ``checks`` of one call on a card and wait while the run lives.

    ``checks`` are ``{"permission", "patterns", "always"}`` for every plane that
    asks. Returns when the call may run; raises ``PermissionRejectedError``,
    ``PermissionUnavailableError`` (deadline, abort, a decision no longer
    verified) or ``PermissionApprovalRequiredError`` outside a run. A run whose
    fences fail stops with ``RunRevoked``; an answer it could not apply stays
    on the card for the continuation path.
    """
    ticket = runtime.current_run.get()
    if ticket is None or ticket.session_id != session_id or ticket.user_id != user_id:
        # No run holds this session in this context: nothing could wait for the answer.
        raise rules.PermissionApprovalRequiredError(tool)
    async with runtime.transaction(session_id, user_id, fence=False) as (db, session, execution):
        await _assert_live_locked(db, execution, ticket)
        row = await _file_locked(db, session, execution, ticket, tool=tool, args=args, checks=checks,
                                 part_id=getattr(ctx, "part_id", "") or None,
                                 message_id=getattr(ctx, "message_id", "") or None, nested=nested,
                                 project_id=project_id, execution_space_kind=execution_space_kind)
        if row is None:
            return
        from question.question import _request as question_request
        row_id, asked, request = row.id, question_request(row), _request(row)
        deadline = datetime.fromisoformat(row.continuation["live_deadline"])
    bus.publish("question.asked", {**asked.model_dump(), "userId": user_id})
    trace = rules._trace_permission(request, "permission.requested", {"source_kind": "user"})
    abort = getattr(ctx, "abort", None) or asyncio.Event()
    ended = await _wait(row_id, abort, deadline)
    if ended in ("answered", "rejected"):
        action = await _apply_live(row_id, ticket, trace)
    else:
        action = await _close_live(row_id, ticket, "expired" if ended == "deadline" else "cancelled", trace)
    if action == REJECT:
        raise rules.PermissionRejectedError()
    if action not in (ONCE, ALWAYS):
        raise rules.PermissionUnavailableError()


async def _status(row_id: str) -> str | None:
    async with get_db_session() as db:
        return await db.scalar(select(QuestionCheckpoint.status).where(QuestionCheckpoint.id == row_id))


async def _wait(row_id: str, abort: asyncio.Event, deadline: datetime) -> str:
    """The card's status once it is no longer pending, or ``deadline``/``aborted``."""
    waker = _wakers.setdefault(row_id, asyncio.Event())
    try:
        while True:
            waker.clear()
            status = await _status(row_id)
            if status != "pending":
                return status or "cancelled"
            if abort.is_set():
                return "aborted"
            left = (deadline - runtime.now()).total_seconds()
            if left <= 0:
                return "deadline"
            waits = [asyncio.ensure_future(waker.wait()), asyncio.ensure_future(abort.wait())]
            try:
                await asyncio.wait(waits, timeout=min(POLL_SECONDS, left), return_when=asyncio.FIRST_COMPLETED)
            finally:
                for waiting in waits:
                    waiting.cancel()
    finally:
        _wakers.pop(row_id, None)


async def _settle_outbox_locked(db, execution) -> None:
    """``resolve_locked`` scheduled a resume; the live run took the answer, so only another answer keeps it."""
    other = await db.scalar(select(QuestionCheckpoint.id).where(
        QuestionCheckpoint.session_id == execution.session_id,
        QuestionCheckpoint.generation == execution.generation,
        QuestionCheckpoint.status.in_(("answered", "rejected")),
        QuestionCheckpoint.applied.is_(False)).limit(1))
    if other is None:
        execution.resume_pending = False
        execution.updated_at = runtime.now()


async def _apply_live(row_id: str, ticket: runtime.RunTicket, trace) -> str | None:
    """Apply an answer for the waiting run, under its fences; None when it no longer holds."""
    from question.question import QuestionGone
    granted: list[rules.Rule] = []
    async with runtime.transaction(ticket.session_id, ticket.user_id, fence=False) as (db, session, execution):
        await _assert_live_locked(db, execution, ticket)
        row = await db.get(QuestionCheckpoint, row_id, populate_existing=True)
        if row is None or row.applied or row.status not in ("answered", "rejected"):
            return None
        try:
            # A product re-verifies the decision it recorded (an assistant Task: AssistantQuestions.verify_locked).
            decisions = await ext.verify_decisions_locked(db, session, execution, row)
        except QuestionGone:
            await ext.decision_failed_locked(db, row, "QUESTION_GONE")
            row.status, row.applied, row.updated_at = "superseded", True, runtime.now()
            await ext.question_changed_locked(db, row, "question.apply_failed")
            action = None
        else:
            action = action_of(row)
            if action == ALWAYS:
                granted = await rules.record_grant_locked(db, row.user_id, _granted_rules(row), *_scope(row))
            row.applied, row.updated_at = True, runtime.now()
            await ext.decisions_applied_locked(db, row, decisions)
        await _settle_outbox_locked(db, execution)
        request = _request(row)
    if granted:
        rules.remember_grant(row.user_id, granted, *_scope(row))
    if action is not None:
        rules._trace_permission(request, "permission.resolved", {
            "decision": action, "source_kind": "user",
            "status": "denied" if action == REJECT else "completed"}, saved=trace)
    return action


async def _close_live(row_id: str, ticket: runtime.RunTicket, status: str, trace) -> str | None:
    """End the wait at its deadline (``expired``) or the run's abort (``cancelled``).

    A still pending card closes under the run's fences. An answer that won
    the race to the deadline applies; at an abort it stays for the
    continuation path, which the run's end hands it to.
    """
    from question.question import record_checkpoint
    closed = None
    try:
        async with runtime.transaction(ticket.session_id, ticket.user_id, fence=False) as (db, session, execution):
            row = await db.get(QuestionCheckpoint, row_id, populate_existing=True)
            answered = row is not None and not row.applied and row.status in ("answered", "rejected")
            if answered or (row is not None and row.status == "pending"):
                # A run that lost its turn or lease stops here; its card waits for recovery.
                await _assert_live_locked(db, execution, ticket)
            if row is not None and row.status == "pending":
                # The notice and a product's binding end with the card (QuestionInteraction.invalidated_locked).
                await ext.question_invalidated_locked(db, row)
                row.status, row.applied, row.updated_at = status, True, runtime.now()
                await record_checkpoint(db, row, execution, "question.cancelled",
                                        {"status": "cancelled", "reason": status})
                closed, request = row, _request(row)
    except LookupError:
        # The session is gone with its cards.
        return None
    if closed is not None:
        runtime.publish_invalidated([closed])
        rules._trace_permission(request, "permission.expired", {
            "status": "cancelled", "reason": "live_deadline" if status == "expired" else "run_aborted"},
            saved=trace)
        return None
    if answered and status == "expired":
        return await _apply_live(row_id, ticket, trace)
    return None


async def apply_locked(db, session, row, metadata: dict) -> dict:
    """A dead run's answered card: the result its call gets now (``question.continuation._apply``).

    The call itself never runs here. An allowed card keeps a one-use grant
    that the turn's next call with the same checks consumes
    (``_take_grant_locked``); "always" also stores its rules in this
    transaction. A card that only lived with its run grants nothing.
    """
    action = action_of(row)
    if row.continuation.get("live_only") or action is None:
        return {"title": UNAVAILABLE_TITLE, "output": UNAVAILABLE_OUTPUT,
                "metadata": {**metadata, "blocked": True, "permission_expired": True}}
    if action == REJECT:
        result = {"title": REJECTED_TITLE, "output": REJECTED_OUTPUT,
                  "metadata": {**metadata, "blocked": True, "rejected": True}}
    else:
        row.continuation = {**row.continuation,
                            "grant": {"checks": row.continuation.get("checks") or [], "consumed_by": None}}
        if action == ALWAYS:
            user_id, scope = row.user_id, _scope(row)
            granted = await rules.record_grant_locked(db, user_id, _granted_rules(row), *scope)
            runtime.after_commit(db, lambda: rules.remember_grant(user_id, granted, *scope))
        result = {"title": ALLOWED_TITLE, "output": ALWAYS_OUTPUT if action == ALWAYS else ALLOWED_OUTPUT,
                  "metadata": {**metadata, "permission": action}}
    request, saved = _request(row), row.continuation.get("trace_context")
    runtime.after_commit(db, lambda: rules._trace_permission(request, "permission.resolved", {
        "decision": action, "source_kind": "user", "status": "denied" if action == REJECT else "completed"},
        saved=saved))
    return result


async def settle_turn_locked(db, session, execution) -> bool:
    """The turn's run ended or died: its approval cards stop waiting on it.

    Called under the Session lock in the transaction that ends the run's
    Driver lease (``question.runtime.settle_run_locked``) or recovers it
    (``recover_turn_locked``), before the turn's status is read and before
    tail repair. A durable card waits on like a question: its call's part
    waits for input, which tail repair leaves open, and its countdown goes.
    A live-only card is cancelled, and its call gets "Permission unavailable".
    Returns whether a card changed.
    """
    from question.question import record_checkpoint
    from session import transcript_writer
    rows = [row for row in (await db.scalars(select(QuestionCheckpoint).where(
        QuestionCheckpoint.session_id == execution.session_id,
        QuestionCheckpoint.generation == execution.generation,
        QuestionCheckpoint.applied.is_(False),
        QuestionCheckpoint.status.in_(("pending", "answered", "rejected")),
    ).order_by(QuestionCheckpoint.created_at, QuestionCheckpoint.id))).all() if is_approval(row)]
    if not rows:
        return False
    # Changing a card's call appends to the log before its card changes.
    await transcript_writer.prepare(db, session)
    cancelled = []
    for row in rows:
        part = await db.get(Part, row.part_id) if row.part_id else None
        if part is not None and part.session_id != session.id:
            part = None
        status = (part.data or {}).get("status") if part is not None else None
        metadata = dict((part.data or {}).get("metadata") or {}) if part is not None else {}
        if row.continuation.get("live_only"):
            if row.status != "pending":
                await ext.decision_failed_locked(db, row, "PERMISSION_UNAVAILABLE")
            # The notice and a product's binding end with the card (QuestionInteraction.invalidated_locked).
            await ext.question_invalidated_locked(db, row)
            row.status, row.applied, row.updated_at = "cancelled", True, runtime.now()
            await record_checkpoint(db, row, execution, "question.cancelled",
                                    {"status": "cancelled", "reason": "run_ended"})
            cancelled.append(row)
            if part is not None and status in ("pending", "running", "waiting_input"):
                await transcript_writer.append(db, session, transcript_writer.PartUpdated(part, {
                    **part.data, "status": "error", "title": UNAVAILABLE_TITLE, "error": UNAVAILABLE_OUTPUT,
                    "metadata": {**metadata, "blocked": True, "permission_expired": True,
                                 "question_id": row.id, "question_status": "cancelled"}}, announce=True))
            continue
        if row.continuation.get("live_deadline") is not None:
            questions = [dict(question) for question in row.questions]
            questions[0]["detail"] = {**(questions[0].get("detail") or {}), "live_deadline": None}
            row.questions = questions
            row.continuation = {**row.continuation, "live_deadline": None}
            row.updated_at = runtime.now()
            # A product's binding hashes the card it shows (AssistantQuestions.deadline_changed).
            ext.question_deadline_changed(row)
        if part is not None and status in ("pending", "running"):
            await transcript_writer.append(db, session, transcript_writer.PartUpdated(part, {
                **part.data, "status": "waiting_input", "title": "Waiting for your answer",
                "metadata": {**metadata, "question_id": row.id, "question_status": row.status,
                             "questions": [question["question"] for question in row.questions]}},
                announce=True))
    if cancelled and not any(row.status in ("answered", "rejected") and not row.applied for row in rows):
        # The answer ``resolve_locked`` scheduled went with its card.
        await _settle_outbox_locked(db, execution)
    ended = [(_request(row), row.continuation.get("trace_context")) for row in cancelled]

    def announce():
        runtime.publish_invalidated(cancelled)
        for request, saved in ended:
            rules._trace_permission(request, "permission.expired", {"status": "cancelled", "reason": "run_ended"},
                                    saved=saved)
    runtime.after_commit(db, announce)
    return True
