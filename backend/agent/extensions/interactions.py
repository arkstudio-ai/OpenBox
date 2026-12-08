"""Dispatch question, approval and run-participant transactions."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from core.log import create_logger
from .contracts import (
    AnswerExtra, AnswerInterpreter, ContinuationHandler, QuestionInteraction, RecordedDecision,
    RunContinuation,
)
from .validation import _defining, _label
from .registry import dispatcher, extensions, require_installed

log = create_logger("agent.extensions")


# ---------------------------------------------------------------------------
# Question continuations: lookups (question/continuation.py, question/cards.py)
# ---------------------------------------------------------------------------


@dispatcher("propagate")
def question_continuation(kind: str | None) -> ContinuationHandler | None:
    return extensions().question_continuations.get(kind or "")


@dispatcher("propagate")
def continuation_asked_from(tool: str | None) -> str | None:
    """The kind a question filed from this tool's own call resumes: ``question`` for a registered
    question tool, the registered kind whose ``tools`` name it, or None."""
    registry = extensions()
    if tool in registry.question_tools:
        return "question"
    for kind, handler in registry.question_continuations.items():
        if tool in getattr(handler, "tools", ()):
            return kind
    return None


@dispatcher("propagate")
def answer_interpreters() -> tuple[AnswerInterpreter, ...]:
    return extensions().answer_interpreters


@dispatcher("propagate")
def card_kinds() -> Mapping[str, Any]:
    return extensions().card_kinds


@dispatcher("propagate")
async def check_answer_gates(session_id: str, questions: list, answers: list) -> None:
    for gate in extensions().answer_gates:
        await gate.check(session_id, questions, answers)


@dispatcher("propagate")
def accept_answer_locked(session, questions: list, answers: list) -> None:
    for gate in extensions().answer_gates:
        gate.accepted_locked(session, questions, answers)


# ---------------------------------------------------------------------------
# Question and approval interaction, and run participants: the kernel's call
# points (question/, permission/, agent/driver.py). Each calls, in registration
# order, every registered interaction or participant that defines the method;
# an exception reaches the caller unchanged.
# ---------------------------------------------------------------------------


def _merge_continuation(row, changes: Mapping[str, Any] | None) -> None:
    if changes:
        row.continuation = {**row.continuation, **changes}


@dispatcher("propagate")
async def bind_question_locked(db, session, execution, row) -> None:
    """``question.ask``, right after the row is inserted (``QuestionInteraction.bind_locked``)."""
    for _item, bind in _defining(extensions().question_interactions, "bind_locked"):
        _merge_continuation(row, await bind(db, session, execution, row))


@dispatcher("propagate")
async def question_waiting_locked(db, session, row) -> None:
    for _item, waiting in _defining(extensions().question_interactions, "waiting_locked"):
        await waiting(db, session, row)


@dispatcher("propagate")
def question_deadline_changed(row) -> None:
    for _item, changed in _defining(extensions().question_interactions, "deadline_changed"):
        _merge_continuation(row, changed(row))


@dispatcher("propagate")
async def question_changed_locked(db, row, event: str) -> None:
    for _item, changed in _defining(extensions().question_interactions, "changed_locked"):
        await changed(db, row, event)


@dispatcher("propagate")
async def check_question_read(db, row) -> None:
    for _item, check in _defining(extensions().question_interactions, "check_read"):
        await check(db, row)


@dispatcher("propagate")
async def question_visible(db, row) -> bool:
    for _item, visible in _defining(extensions().question_interactions, "visible"):
        if not await visible(db, row):
            return False
    return True


@dispatcher("propagate")
async def take_question_reply(row, *, answers, attachments, **binding) -> dict | None:
    """The first receipt of an interaction that took the reply over, or None for the kernel's own reply."""
    for _item, take in _defining(extensions().question_interactions, "take_reply"):
        receipt = await take(row, answers=answers, attachments=attachments, **binding)
        if receipt is not None:
            return receipt
    return None


@dispatcher("propagate")
async def question_reply_owned_locked(db, row) -> bool:
    for _item, owns in _defining(extensions().question_interactions, "owns_reply_locked"):
        if await owns(db, row):
            return True
    return False


@dispatcher("propagate")
async def question_resolved_locked(db, row) -> None:
    for _item, resolved in _defining(extensions().question_interactions, "resolved_locked"):
        await resolved(db, row)


@dispatcher("propagate")
def detached_keeper(row, session) -> QuestionInteraction | None:
    """The interaction that keeps this decision across a new turn, or None."""
    for item, detachable in _defining(extensions().question_interactions, "detachable"):
        if detachable(row, session):
            return item
    return None


@dispatcher("propagate")
async def question_superseded_locked(db, session, execution, row) -> bool:
    """Whether an interaction kept the row a new turn supersedes (the first that did stops the rest)."""
    for _item, superseded in _defining(extensions().question_interactions, "superseded_locked"):
        if await superseded(db, session, execution, row):
            return True
    return False


@dispatcher("propagate")
async def question_invalidated_locked(db, row) -> None:
    for _item, invalidated in _defining(extensions().question_interactions, "invalidated_locked"):
        await invalidated(db, row)


@dispatcher("propagate")
async def verify_decisions_locked(db, session, execution, row) -> tuple[tuple[Any, RecordedDecision], ...]:
    """``(interaction, decision)`` for every interaction that verified a decision for this row."""
    found = []
    for item, verify in _defining(extensions().question_interactions, "verify_locked"):
        decision = await verify(db, session, execution, row)
        if decision is not None:
            found.append((item, decision))
    return tuple(found)


@dispatcher("propagate")
async def decision_failed_locked(db, row, error_code: str, *, announce: str | None = None) -> tuple[Any, ...]:
    """The interactions that had a decision for this row and settled it as failed.

    With ``announce``, each of them hears that change (``changed_locked``) right after it settled.
    """
    failed = []
    for item, fail in _defining(extensions().question_interactions, "apply_failed_locked"):
        if await fail(db, row, error_code):
            failed.append(item)
            if announce is not None:
                for _same, changed in _defining((item,), "changed_locked"):
                    await changed(db, row, announce)
    return tuple(failed)


@dispatcher("propagate")
async def decisions_applied_locked(db, row, decisions: Sequence[tuple[Any, RecordedDecision]]) -> None:
    for item, decision in decisions:
        await item.applied_locked(db, row, decision)


@dispatcher("propagate")
def inbox_resumer(session) -> QuestionInteraction | None:
    """The interaction whose sessions resume an answered turn through an Inbox input, or None."""
    for item, resumes in _defining(extensions().question_interactions, "resumes_through_inbox"):
        if resumes(session):
            return item
    return None


@dispatcher("propagate")
def answer_extras() -> tuple[AnswerExtra, ...]:
    return extensions().answer_extras


@dispatcher("propagate")
async def read_run_continuation(db, session_id: str, run_id: str, generation: int) -> RunContinuation | None:
    binding = None
    for participant, read in require_installed("Run continuation lookup").continuation_readers():
        candidate = await read(db, session_id, run_id, generation)
        if candidate is not None:
            if binding is not None:
                raise RuntimeError(f"Multiple run participants own the continuation for {run_id} "
                                   f"generation {generation} (also {participant.name})")
            binding = candidate
    return binding


@dispatcher("propagate")
async def run_reserved_locked(db, session, state, claims=()) -> None:
    for _item, reserved in _defining(extensions().run_participants, "reserved_locked"):
        await reserved(db, session, state, tuple(claims))


@dispatcher("propagate")
async def run_recovered_locked(db, session, state, record) -> None:
    for _item, recovered in _defining(extensions().run_participants, "recovered_locked"):
        await recovered(db, session, state, record)


@dispatcher("propagate")
async def run_released_locked(db, session, ending_run: Mapping[str, Any]) -> None:
    for _item, released in _defining(extensions().run_participants, "released_locked"):
        await released(db, session, ending_run)


@dispatcher("propagate")
async def run_cancel_requested_locked(db, session, *, expected_run_id: str | None) -> str | None:
    """Every participant hears the stop; the first run id one of them closed itself, or None."""
    closed = None
    for _item, cancel in _defining(extensions().run_participants, "cancel_requested_locked"):
        run_id = await cancel(db, session, expected_run_id=expected_run_id)
        if closed is None:
            closed = run_id
    return closed


@dispatcher("open")
async def run_finished(ticket, *, failed: bool) -> None:
    """After a run's end committed: each participant's failure is logged, never raised.

    The run's outcome is already durable; a notice that cannot be sent must not
    turn a finished turn into a failed one.
    """
    for item, finished in _defining(extensions().run_participants, "finished"):
        try:
            await finished(ticket, failed=failed)
        except Exception:
            log.exception("Run participant failed after the run ended participant=%s session=%s",
                          _label(item), ticket.session_id)


@dispatcher("propagate")
async def register_approval(request):
    """The request to wait on after every interaction registered it."""
    for _item, register in _defining(extensions().approval_interactions, "register"):
        registered = await register(request)
        if registered is not None:
            request = registered
    return request


@dispatcher("propagate")
async def approval_waiting(request, ticket) -> None:
    for _item, waiting in _defining(extensions().approval_interactions, "waiting"):
        await waiting(request, ticket)


@dispatcher("propagate")
async def approval_resolved(request_id: str, user_id: str) -> None:
    for _item, resolved in _defining(extensions().approval_interactions, "resolved"):
        await resolved(request_id, user_id)


@dispatcher("propagate")
async def take_approval_reply(request_id: str, action: str, message: str | None, user_id: str,
                              **binding) -> dict | None:
    for _item, take in _defining(extensions().approval_interactions, "take_reply"):
        receipt = await take(request_id, action, message, user_id, **binding)
        if receipt is not None:
            return receipt
    return None


@dispatcher("propagate")
async def refuse_approval_reply(request) -> None:
    for _item, refuse in _defining(extensions().approval_interactions, "refuse_reply"):
        await refuse(request)


@dispatcher("propagate")
async def consume_approval(request) -> dict | None:
    for _item, consume in _defining(extensions().approval_interactions, "consume"):
        decision = await consume(request)
        if decision is not None:
            return decision
    return None


@dispatcher("propagate")
async def approval_application_failed(request) -> None:
    for _item, failed in _defining(extensions().approval_interactions, "application_failed"):
        await failed(request)


@dispatcher("propagate")
async def close_approval(request) -> None:
    for _item, close in _defining(extensions().approval_interactions, "close"):
        await close(request)
