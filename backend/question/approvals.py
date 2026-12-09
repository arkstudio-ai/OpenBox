"""Permission approvals as durable question cards (docs/plans/durable-approvals.md).

A tool call whose permission checks need the person files one card: a
``QuestionCheckpoint`` whose ``continuation.kind`` is ``approval`` and whose
``checks`` hold every permission plane of the call that asks. Its question
offers 「允许一次」「始终允许」「拒绝」 and is answered like any question
(``question.reply`` by option text, or ``reject``).

While the run lives, the call waits here (``authorize``): a ``question.replied``,
``question.rejected`` or ``question.cancelled`` for the card (from any worker on
the bus) wakes the wait to read the card, and it reads it every
``POLL_SECONDS`` in case no wake comes. The waiter applies the answer itself, in
one transaction under the Session lock and the run's live Driver lease: a
product re-verifies the decision it bound, an "always" writes its
``permission_rules`` rows, and the card is ``applied``. The same call then goes
on. The wait ends at ``continuation.live_deadline``
(the card ``expired``) or with the run's abort.

Once the run is dead, its recovery (or the end of its run) leaves a durable card
waiting like a question (``settle_turn_locked``); the continuation worker
answers the call with "allowed, not executed yet" (``apply_locked``) and keeps
a one-use grant on the card that the next call with the same tool, arguments
and checks in the same turn consumes before asking. A process shutting down
parks a durable card's call on its card (``QuestionSuspended``) instead of
cancelling it. Nested calls, sub-agent, cron and /v1 partner sessions only wait
while the run lives (``live_only``): their cards are cancelled instead.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

from sqlalchemy import select

from agent import extensions as ext
from agent.driver import driver_hold_locked
from agent.run_fence import is_revoked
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

#: The waiter reads its card when a reply or cancellation wakes it (``_wake``: published in this
#: process, or by another worker through the Redis bus), and at least this often in case a wake
#: never comes (a worker without Redis, a lost message). The row is the truth either way.
POLL_SECONDS = 5.0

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
    if is_revoked(ticket.run_id):
        reason = "revoked"
    else:
        reason = runtime.start_verdict(execution.generation, await driver_hold_locked(db, ticket.session_id),
                                       ticket)
    if reason is not None:
        raise runtime.RunRevoked(ticket, reason, "approval")


def _same_input(saved, args) -> bool:
    """The arguments a grant was given for, compared as the JSON the card stored."""
    return json.dumps(saved, sort_keys=True, default=str) == json.dumps(args, sort_keys=True, default=str)


async def _take_grant_locked(db, execution, *, tool: str, args: dict, checks: list[dict],
                             part_id: str) -> QuestionCheckpoint | None:
    """Consume the turn's unused grant for exactly this call, if a dead run's card left one.

    A grant answers the same tool with the same arguments and checks: a tool
    that declares no subjects asks as a whole (``"*"``), so its checks alone
    would let any arguments through.
    """
    rows = (await db.scalars(select(QuestionCheckpoint).where(
        QuestionCheckpoint.session_id == execution.session_id,
        QuestionCheckpoint.generation == execution.generation,
        QuestionCheckpoint.status == "answered", QuestionCheckpoint.applied.is_(True),
    ).order_by(QuestionCheckpoint.created_at, QuestionCheckpoint.id))).all()
    for row in rows:
        grant = (row.continuation or {}).get("grant")
        if (is_approval(row) and grant and grant.get("consumed_by") is None and grant.get("checks") == checks
                and grant.get("tool") == tool and _same_input(grant.get("input"), args)):
            row.continuation = {**row.continuation, "grant": {**grant, "consumed_by": part_id}}
            row.updated_at = runtime.now()
            return row
    return None


async def _file_locked(db, session, execution, ticket, *, tool: str, args: dict, checks: list[dict],
                       part_id: str | None, message_id: str | None, nested: bool, project_id: str | None,
                       execution_space_kind: str | None) -> tuple[QuestionCheckpoint | None, QuestionCheckpoint | None]:
    """The call's card, or (None, the granting card) when a grant this turn already answers it."""
    part = await db.get(Part, part_id) if part_id and not nested else None
    direct = (part is not None and part.session_id == session.id and part.user_id == session.user_id
              and part.message_id == message_id and part.provider_dialect != "nested")
    if direct:
        granted_by = await _take_grant_locked(db, execution, tool=tool, args=args, checks=checks, part_id=part.id)
        if granted_by is not None:
            return None, granted_by
    if direct and await db.scalar(select(QuestionCheckpoint.id).where(QuestionCheckpoint.part_id == part.id)):
        # The call's second authorization (a delegated target) asks on a card of its own.
        direct = False
    # A nested call's part is not a call the model can make again, and sub-agent and
    # cron sessions are resumed by their parent or not at all: those cards only live with the run.
    # A /v1 partner session's approval fails at its deadline as before: partners cannot answer cards.
    live_only = (not direct or bool(session.parent_id) or session.kind == "cron"
                 or bool(getattr(session, "api_key_id", None)))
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
    return row, None


#: Why a wait ends while its card may still be answered or ended later: each such fact has its own id,
#: so the card's own end is not a conflicting duplicate in the trace store (keep-first by event id).
_WAIT_ENDED = frozenset({"wait_cancelled", "run_revoked"})


def _trace_ended(request: rules.PermissionRequest, reason: str, saved: dict | None) -> None:
    """A card, or the wait on it, ended without a decision: the request expires in the trajectory, with why."""
    rules._trace_permission(request, "permission.expired", {"status": "cancelled", "reason": reason}, saved=saved,
                            key=reason if reason in _WAIT_ENDED else None)


def _trace_grant(granted_by, *, tool: str, args: dict, checks: list[dict], part_id: str) -> None:
    """The call a grant let through: its own request, resolved by that grant (``source_kind`` "grant")."""
    request = rules.PermissionRequest(
        id=f"{granted_by.id}:{part_id}", user_id=granted_by.user_id, session_id=granted_by.session_id, tool=tool,
        input=args, patterns=_distinct(p for check in checks for p in check["patterns"]),
        created_at=runtime.now().isoformat())
    context = rules._trace_permission(request, "permission.requested",
                                      {"source_kind": "grant", "granted_by": granted_by.id})
    rules._trace_permission(request, "permission.resolved", {
        "decision": ONCE, "source_kind": "grant", "granted_by": granted_by.id, "status": "completed"}, saved=context)


async def authorize(ctx, *, session_id: str, user_id: str, tool: str, args: dict, checks: list[dict],
                    project_id: str | None, execution_space_kind: str | None, nested: bool = False) -> None:
    """Ask the person for ``checks`` of one call on a card and wait while the run lives.

    ``checks`` are ``{"permission", "patterns", "always"}`` for every plane that
    asks. Returns when the call may run; raises ``PermissionRejectedError``,
    ``PermissionUnavailableError`` (deadline, abort, a decision no longer
    verified) or ``PermissionApprovalRequiredError`` outside a run. A run whose
    fences fail stops with ``RunRevoked``; an answer it could not apply stays
    on the card for the continuation path. When the process is shutting down
    (``session.status.shutting_down``), a durable card's wait ends with
    ``QuestionSuspended``: the card and its call wait for the answer as a dead
    run's would (``_suspend``), and the processor parks the call on its card.
    """
    from question.question import QuestionSuspended
    from session.status import shutting_down
    ticket = runtime.current_run.get()
    if ticket is None or ticket.session_id != session_id or ticket.user_id != user_id:
        # No run holds this session in this context: nothing could wait for the answer.
        raise rules.PermissionApprovalRequiredError(tool)
    async with runtime.transaction(session_id, user_id, fence=False) as (db, session, execution):
        await _assert_live_locked(db, execution, ticket)
        row, granted_by = await _file_locked(
            db, session, execution, ticket, tool=tool, args=args, checks=checks,
            part_id=getattr(ctx, "part_id", "") or None, message_id=getattr(ctx, "message_id", "") or None,
            nested=nested, project_id=project_id, execution_space_kind=execution_space_kind)
        if row is not None:
            from question.question import _request as question_request
            row_id, asked, request = row.id, question_request(row), _request(row)
            deadline = datetime.fromisoformat(row.continuation["live_deadline"])
            live_only = bool(row.continuation.get("live_only"))
    if row is None:
        _trace_grant(granted_by, tool=tool, args=args, checks=checks, part_id=getattr(ctx, "part_id", ""))
        return
    bus.publish("question.asked", {**asked.model_dump(), "userId": user_id})
    trace = rules._trace_permission(request, "permission.requested", {"source_kind": "user"})
    abort = getattr(ctx, "abort", None) or asyncio.Event()
    try:
        ended = await _wait(row_id, abort, deadline)
        if ended == "aborted" and not live_only and shutting_down() and await _suspend(row_id, ticket):
            # A deploy is not the user's stop: the card keeps waiting for the restarted process.
            raise QuestionSuspended(row_id)
        if ended in ("answered", "rejected"):
            action = await _apply_live(row_id, ticket, trace)
        else:
            action = await _close_live(row_id, ticket, "expired" if ended == "deadline" else "cancelled", trace)
    except asyncio.CancelledError:
        _trace_ended(request, "wait_cancelled", trace)
        raise
    except runtime.RunRevoked:
        _trace_ended(request, "run_revoked", trace)
        raise
    if action == REJECT:
        raise rules.PermissionRejectedError()
    if action not in (ONCE, ALWAYS):
        raise rules.PermissionUnavailableError()


async def _suspend(row_id: str, ticket: runtime.RunTicket) -> bool:
    """Leave a durable card waiting past this process, under the run's fences; False if it already ended.

    The call's part waits for input before the run's cleanup would close it
    as an unfinished call (``agent.loop._post_loop_cleanup``).
    """
    from session import transcript_writer
    async with runtime.transaction(ticket.session_id, ticket.user_id, fence=False) as (db, session, execution):
        await _assert_live_locked(db, execution, ticket)
        row = await db.get(QuestionCheckpoint, row_id, populate_existing=True)
        if row is None or row.applied or row.status not in ("pending", "answered", "rejected"):
            return False
        await transcript_writer.prepare(db, session)
        await _park_locked(db, session, row)
    return True


async def _park_locked(db, session, row) -> None:
    """A durable card outlives its run: its countdown goes (``question.updated`` once committed),
    and its running call waits for input.

    Under the Session lock, after ``transcript_writer.prepare``.
    """
    from session import transcript_writer
    if row.continuation.get("live_deadline") is not None:
        questions = [dict(question) for question in row.questions]
        questions[0]["detail"] = {**(questions[0].get("detail") or {}), "live_deadline": None}
        row.questions = questions
        row.continuation = {**row.continuation, "live_deadline": None}
        row.updated_at = runtime.now()
        if row.status == "pending":
            # Clients still showing the card drop its countdown; its options and binding stay.
            from question.question import _request
            view = _request(row)
            runtime.after_commit(db, lambda: bus.publish("question.updated",
                                                         {**view.model_dump(), "userId": view.user_id}))
    part = await db.get(Part, row.part_id) if row.part_id else None
    if part is None or part.session_id != session.id:
        return
    data = part.data or {}
    if data.get("status") in ("pending", "running"):
        await transcript_writer.append(db, session, transcript_writer.PartUpdated(part, {
            **data, "status": "waiting_input", "title": "Waiting for your answer",
            "metadata": {**(data.get("metadata") or {}), "question_id": row.id, "question_status": row.status,
                         "questions": [question["question"] for question in row.questions]}},
            announce=True))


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


async def settle_outbox_locked(db, execution) -> None:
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
            gone = _request(row)
            runtime.after_commit(db, lambda: _trace_ended(gone, "question_gone", trace))
        else:
            action = action_of(row)
            if action == ALWAYS:
                granted = await rules.record_grant_locked(db, row.user_id, _granted_rules(row), *_scope(row))
            row.applied, row.updated_at = True, runtime.now()
            await ext.decisions_applied_locked(db, row, decisions)
        await settle_outbox_locked(db, execution)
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
        _trace_ended(request, "live_deadline" if status == "expired" else "run_aborted", trace)
        return None
    if answered and status == "expired":
        return await _apply_live(row_id, ticket, trace)
    return None


async def apply_locked(db, session, row, metadata: dict) -> dict:
    """A dead run's answered card: the result its call gets now (``question.continuation._apply``).

    The call itself never runs here. An allowed card keeps a one-use grant
    that the turn's next call with the same tool, arguments and checks
    consumes (``_take_grant_locked``); "always" also stores its rules in this
    transaction. A card that only lived with its run never gets here
    (``end_live_only_locked``).
    """
    action = action_of(row)
    if action is None:
        return {"title": UNAVAILABLE_TITLE, "output": UNAVAILABLE_OUTPUT,
                "metadata": {**metadata, "blocked": True, "permission_expired": True}}
    if action == REJECT:
        result = {"title": REJECTED_TITLE, "output": REJECTED_OUTPUT,
                  "metadata": {**metadata, "blocked": True, "rejected": True}}
    else:
        detail = (row.questions[0].get("detail") or {}) if row.questions else {}
        row.continuation = {**row.continuation, "grant": {
            "checks": row.continuation.get("checks") or [], "tool": detail.get("tool"),
            "input": detail.get("input"), "consumed_by": None}}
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


async def end_live_only_locked(db, session, execution, row) -> None:
    """A card that only lived with its run outlived it: cancel it, and its call gets "Permission unavailable".

    Under the Session lock, after ``transcript_writer.prepare``. An answer the
    card already had is not applied (``PERMISSION_UNAVAILABLE`` to a product
    that bound it). The caller announces the cards (``announce_ended``).
    """
    from question.question import record_checkpoint
    from session import transcript_writer
    if row.status != "pending":
        await ext.decision_failed_locked(db, row, "PERMISSION_UNAVAILABLE")
    # The notice and a product's binding end with the card (QuestionInteraction.invalidated_locked).
    await ext.question_invalidated_locked(db, row)
    row.status, row.applied, row.updated_at = "cancelled", True, runtime.now()
    await record_checkpoint(db, row, execution, "question.cancelled", {"status": "cancelled", "reason": "run_ended"})
    part = await db.get(Part, row.part_id) if row.part_id else None
    if part is None or part.session_id != session.id:
        return
    data = part.data or {}
    if data.get("status") in ("pending", "running", "waiting_input"):
        await transcript_writer.append(db, session, transcript_writer.PartUpdated(part, {
            **data, "status": "error", "title": UNAVAILABLE_TITLE, "error": UNAVAILABLE_OUTPUT,
            "metadata": {**(data.get("metadata") or {}), "blocked": True, "permission_expired": True,
                         "question_id": row.id, "question_status": "cancelled"}}, announce=True))


def trace_ended_after_commit(db, rows: list, reason: str) -> None:
    """After commit, each approval card among ``rows`` that ended undecided expires in the trajectory."""
    ended = [(_request(row), row.continuation.get("trace_context")) for row in rows if is_approval(row)]
    if ended:
        runtime.after_commit(db, lambda: [_trace_ended(request, reason, saved) for request, saved in ended])


def announce_ended(db, rows: list, reason: str) -> None:
    """After commit: clients drop the ended cards, and each request expires in the trajectory."""
    runtime.after_commit(db, lambda: runtime.publish_invalidated(rows))
    trace_ended_after_commit(db, rows, reason)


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
        if row.continuation.get("live_only"):
            await end_live_only_locked(db, session, execution, row)
            cancelled.append(row)
        else:
            await _park_locked(db, session, row)
    if cancelled and not any(row.status in ("answered", "rejected") and not row.applied for row in rows):
        # The answer ``resolve_locked`` scheduled went with its card.
        await settle_outbox_locked(db, execution)
    announce_ended(db, cancelled, "run_ended")
    return True
