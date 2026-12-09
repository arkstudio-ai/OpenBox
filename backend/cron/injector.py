"""Result injection — inject cron results into the main session.

Handles overflow checking, compaction before injection, and BUSY queueing.
"""
from __future__ import annotations

from datetime import datetime, timezone
from contextlib import asynccontextmanager
from contextvars import ContextVar

_injection_run: ContextVar[str | None] = ContextVar("cron_injection_run", default=None)

from core.log import create_logger

log = create_logger("cron.injector")


async def try_inject_result(run_id: str, job: dict, result_text: str) -> bool:
    """Try to inject a cron result into the main session.

    While a turn is open (a run holds the session, or a card waits for its
    answer or to resume it), the result stays in cron_runs with
    injected=False. The run that closes the turn appends it before the
    session goes idle (flush_pending_cron_results, ``turn.stopping``).

    Returns True if injected immediately, False if queued.
    """
    session_id = job["session_id"]
    user_id = job["user_id"]

    # Check session status
    from session.session import get_session
    session = await get_session(session_id, user_id=user_id)
    if not session:
        log.warning(f"Cannot inject cron result: session {session_id} not found")
        return False
    if getattr(session, "kind", None) == "assistant" or getattr(session, "memory_policy", None) == "assistant_isolated":
        return False

    status = session.status if isinstance(session.status, str) else session.status.value
    # A hint that spares an open turn the compaction an injection may run
    # first; the injection's own transaction decides (_commit_injection).
    if status not in ("idle", "error"):
        log.info(f"Session {session_id} is {status}, queueing cron result {run_id}")
        return False

    async with _result_trace(run_id, session_id, user_id):
        return await _do_inject(run_id, job, result_text, session_id, user_id)


async def flush_pending_cron_results(session_id: str, user_id: str) -> int:
    """Flush all pending cron results into the session.

    Called by the run holding the session after its last step, before the
    session goes idle (cron/plugin.py, ``turn.stopping``). A run that ends
    waiting for an answer leaves them queued: the run that closes its turn
    appends them. Returns number of results injected.
    """
    from db.base import get_db_session
    from db.models.cron import CronRun, CronJob
    from sqlalchemy import select
    from db.models.session import Session
    from question.runtime import admission_blocked_locked

    async with get_db_session() as db:
        target = await db.get(Session, session_id)
        if target is not None and (target.kind == "assistant" or target.memory_policy == "assistant_isolated"):
            return 0
        result = await db.execute(
            select(CronRun)
            .where(
                CronRun.session_id == session_id,
                CronRun.assistant_task_id.is_(None),
                CronRun.status == "ok",
                CronRun.injected == False,
            )
            .order_by(CronRun.started_at.asc())
        )
        pending = result.scalars().all()
        # A hint that spares an open turn the compaction below; each
        # injection's own transaction decides (_commit_injection).
        if pending and await admission_blocked_locked(db, session_id):
            return 0

    if not pending:
        return 0

    log.info(f"Flushing {len(pending)} pending cron result(s) for session {session_id}")

    injected_count = 0
    from cron.i18n import is_silent

    for run in pending:
        try:
            # A silent result (NO_REPLY / empty) stays in run history only;
            # mark it consumed so it stops matching this query.
            if is_silent(run.summary_text):
                await _mark_injected(run.id)
                continue

            # Get job info for the name
            async with get_db_session() as db:
                job_result = await db.execute(
                    select(CronJob).where(CronJob.id == run.job_id)
                )
                job = job_result.scalar_one_or_none()

            job_name = job.name if job else "unknown"
            summary = run.summary_text

            async with _result_trace(run.id, session_id, user_id):
                # Check overflow before injection
                await _check_and_compact_if_needed(session_id, user_id, job_name, summary)

                if not await _inject_messages(session_id, user_id, run.job_id, job_name,
                                              run.task_prompt or "", summary):
                    # A turn opened since: the rest wait for it to close, in order.
                    break

                # Mark as injected
                await _mark_injected(run.id)
                injected_count += 1

                # Publish injection event
                from bus import bus
                from bus.events import CRON_JOB_INJECTED
                bus.publish(CRON_JOB_INJECTED, {
                    "userId": user_id,
                    "sessionId": session_id,
                    "jobId": run.job_id,
                    "runId": run.id,
                    "jobName": job_name,
                })

        except Exception as e:
            from question.runtime import RunRevoked
            if isinstance(e, RunRevoked):
                raise
            log.error(f"Failed to inject cron result {run.id}: {e}")

    return injected_count


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

async def _do_inject(run_id: str, job: dict, result_text: str, session_id: str, user_id: str) -> bool:
    """Actually inject the result messages into the session."""
    job_name = job.get("name", "unnamed")
    task_prompt = job.get("task_prompt", "")

    try:
        # Check overflow
        await _check_and_compact_if_needed(session_id, user_id, job_name, result_text)

        if not await _inject_messages(session_id, user_id, job["id"], job_name, task_prompt, result_text):
            log.info(f"Session {session_id} has an open turn, queueing cron result {run_id}")
            return False

        # Mark as injected
        await _mark_injected(run_id)

        # Publish event
        from bus import bus
        from bus.events import CRON_JOB_INJECTED
        bus.publish(CRON_JOB_INJECTED, {
            "userId": user_id,
            "sessionId": session_id,
            "jobId": job["id"],
            "runId": run_id,
            "jobName": job_name,
        })

        log.info(f"Injected cron result {run_id} into session {session_id}")
        return True

    except Exception as e:
        from question.runtime import RunRevoked
        if isinstance(e, RunRevoked):
            raise
        log.error(f"Failed to inject cron result {run_id}: {e}")
        return False


async def _check_and_compact_if_needed(
    session_id: str, user_id: str, job_name: str, result_text: str
) -> None:
    """Check if injecting would overflow context, compact if needed."""
    from session.session import get_session
    from agent.context.budget import RequestPrefix
    from agent.context.compaction import get_model_context_limit
    from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT

    session = await get_session(session_id, user_id=user_id)
    if not session or not session.token_usage:
        return

    from billing.partner import follows_partner_route, resolve_partner_turn

    model_id, variant = PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT
    if await follows_partner_route(session):
        from core.config import get_config

        model_id, variant = resolve_partner_turn(session.model, session.variant, get_config())

    # Rough estimate: 1 token ≈ 4 chars
    inject_tokens = (len(job_name) + len(result_text)) // 4 + 100
    current_context = session.token_usage.context or 0
    limit = get_model_context_limit(model_id)

    # If injection would push past 90% of limit, compact first
    if current_context + inject_tokens > limit * 0.9:
        log.info(f"Compacting session {session_id} before cron injection (context={current_context}, inject~{inject_tokens}, limit={limit})")
        try:
            from agent.context.compaction import create_compaction, process_compaction
            from session.session import get_messages
            await create_compaction(session_id, model_id=model_id, auto=True, user_id=user_id)
            messages = await get_messages(session_id, user_id=user_id)
            await process_compaction(session_id, messages, model_id, auto=True, user_id=user_id,
                                     prefix=RequestPrefix(variant=variant))
        except Exception as e:
            from question.runtime import RunRevoked
            if isinstance(e, RunRevoked):
                raise
            log.warning(f"Pre-injection compaction failed: {e}")


async def _inject_messages(
    session_id: str, user_id: str, job_id: str,
    job_name: str, task_prompt: str, result_text: str
) -> bool:
    """Create the synthetic user + assistant message pair in the session; False while a turn is open."""
    from cron.i18n import resolve_locale

    locale = await resolve_locale(user_id)
    return await _commit_injection(session_id, user_id, job_id, job_name, task_prompt, result_text, locale)


async def _mark_injected(run_id: str) -> None:
    """Mark a cron_runs entry as injected."""
    from db.base import get_db_session
    from db.models.cron import CronRun
    from sqlalchemy import update

    now = datetime.now(timezone.utc)

    async with get_db_session() as db:
        run = await db.get(CronRun, run_id)
        if run is None or run.injected:
            return
        run.injected = True
        run.injected_at = now
        from trajectory import TraceContext, record
        context = TraceContext.parse(run.trace_context) if run.trace_context else None
        if context is not None:
            await record("job.progress", {"job_id": run_id, "stage": "result_injected", "callback_index": 1},
                context=context, db=db, event_id=f"cron:{run_id}:injected")


@asynccontextmanager
async def _result_trace(run_id: str, session_id: str, user_id: str):
    """A queued callback always restores its persisted owner/turn, not its caller's."""
    from trajectory import TraceContext, bind, enabled
    from trajectory.producers import baseline_candidate_in_tx, session_context
    from db.base import get_db_session
    from db.models.cron import CronRun
    trace = None
    if enabled(user_id):
        with bind(None):
            async with get_db_session() as db:
                run = await db.get(CronRun, run_id)
                # A callback whose identity does not match is not recorded; the
                # injection itself rechecks the run's owner and session.
                if run is not None and run.user_id == user_id and run.session_id == session_id:
                    if run.trace_context:
                        saved = TraceContext.parse(run.trace_context)
                        if saved is not None and saved.user_id == user_id and saved.session_id == session_id:
                            trace = saved.derive(source_session_id=session_id, run_id=None, generation=None,
                                                 step_id=None, request_id=None, call_id=None, part_id=None,
                                                 message_id=None)
                    else:
                        trace = await session_context(db, user_id, session_id)
                        if trace is not None:
                            trace = trace.derive(turn_id=run_id)
                            await baseline_candidate_in_tx(db, user_id=user_id, session_id=session_id,
                                                           context=trace)
                            run.trace_context = trace.to_dict()
    with bind(trace):
        token = _injection_run.set(run_id)
        try:
            yield trace
        finally:
            _injection_run.reset(token)


async def _commit_injection(session_id, user_id, job_id, job_name, task_prompt, result_text, locale) -> bool:
    """Commit callback consumption, both chat messages and facts atomically; False while a turn is open.

    One transaction whether recording is on or off: a failure leaves no half
    pair behind, and the session fence refuses a revoked run's in-run flush.
    The pair is appended only once no turn is open, decided under the same
    Session lock: appended after a waiting card, it became the newest User of
    the turn the answer resumes, and that continuation failed in tail repair.
    """
    from cron.i18n import text
    from core.identifier import ascending
    from question import runtime
    from db.models.cron import CronRun
    from models.message import TextPart, MessageWithParts, id_to_iso
    from session.session import record_projection_in_tx
    from trajectory import current, record
    from bus import bus
    from bus.events import MESSAGE_CREATED

    run_id = _injection_run.get()
    stamp = datetime.now(timezone.utc)
    user_text = f"[{text(locale, 'scheduled_task')}: {job_name} | job_id: {job_id} | {stamp:%Y-%m-%d %H:%M UTC}]\n{task_prompt}"
    user_message_id = ascending("message")
    assistant_message_id = ascending("message")
    user_part = TextPart(text=user_text, synthetic=True, session_id=session_id, message_id=user_message_id)
    answer_part = TextPart(text=result_text, channel="final", session_id=session_id, message_id=assistant_message_id)
    async with runtime.transaction(session_id, user_id) as (db, owner, execution):
        run = await db.get(CronRun, run_id) if run_id else None
        from db.models.cron import CronJob
        job = await db.get(CronJob, job_id)
        if (owner.kind == "assistant" or owner.memory_policy == "assistant_isolated"
                or job is not None and job.assistant_session_id is not None
                or run is not None and run.assistant_task_id is not None):
            raise ValueError("ASSISTANT_SCHEDULE_COMMAND_REQUIRED: private results use the TaskResult outbox")
        if run_id and (run is None or run.user_id != user_id or run.session_id != session_id):
            raise ValueError("Cron callback owner changed")
        if run is not None and run.injected:
            return True
        from agent.driver import assert_run_fence_locked, current_run_fence
        from session import transcript_writer
        fence = current_run_fence()
        flushing = fence if fence and fence[0] == session_id else None
        # runtime.transaction already owns the Session write transaction and
        # holds the owned Session row: validate a flushing Agent's fence in it,
        # without starting another transaction or locking the Session again.
        await assert_run_fence_locked(db, flushing, session_id=session_id, user_id=user_id, session_locked=True)
        if not await runtime.turn_closed_locked(db, execution, own_run=flushing is not None):
            return False
        # A callback is its own completed synthetic exchange, independent of
        # the human turn whose finally block may be flushing it (no run fence).
        # Its facts follow input.injected below; it is announced after commit.
        await transcript_writer.append(db, owner, transcript_writer.MessageCreated(
            id=user_message_id, role="user", summary=False,
            client_message_id=f"cron:{run_id}" if run_id else None, created_at=stamp,
            parts=(transcript_writer.PartCreated(user_part.model_dump()),),
        ))
        answer_row = await transcript_writer.append(db, owner, transcript_writer.MessageCreated(
            id=assistant_message_id, role="assistant", summary=False, parent_id=user_message_id,
            agent="cron", created_at=stamp, parts=(transcript_writer.PartCreated(answer_part.model_dump()),),
        ))
        await transcript_writer.append(db, owner, transcript_writer.MessageUpdated(answer_row, {"finish": "stop"}))
        await record("input.injected", {"text": user_text, "synthetic": True, "source": "cron",
            "job_id": run_id}, context=current(), db=db, message_id=user_message_id, part_id=user_part.id,
            event_id=f"cron:{run_id}:input" if run_id else None)
        for message_id, role, parent_id, part in ((user_message_id, "user", None, user_part),
                (assistant_message_id, "assistant", user_message_id, answer_part)):
            await record_projection_in_tx(db, session_id, user_id, "message.committed", {"message": {
                "id": message_id, "role": role, "parent_id": parent_id, "finish": "stop" if role == "assistant" else None},
                "operation": "created"}, message_id=message_id)
            await record_projection_in_tx(db, session_id, user_id, "part.committed", {
                "part": part.model_dump(), "operation": "created"}, message_id=message_id, part_id=part.id)
        if run is not None:
            run.injected = True
            run.injected_at = stamp
            await record("job.progress", {"job_id": run_id, "stage": "result_injected", "callback_index": 1,
                "message_id": assistant_message_id}, context=current(), db=db, event_id=f"cron:{run_id}:injected")
    for message_id, role, parent_id, part in ((user_message_id, "user", None, user_part),
            (assistant_message_id, "assistant", user_message_id, answer_part)):
        message = MessageWithParts(id=message_id, session_id=session_id, role=role, parts=[part],
            created_at=id_to_iso(message_id), parent_id=parent_id, agent="cron" if role == "assistant" else None,
            finish="stop" if role == "assistant" else None)
        bus.publish(MESSAGE_CREATED, {"userId": user_id, "sessionId": session_id, "message": message.model_dump()})
    return True
