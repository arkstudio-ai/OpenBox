"""Session revert: undo file changes by restoring snapshots.

Uses the snapshot system to find step-start snapshots in the message
history and restore the sandbox to that state. The pre-revert snapshot is
kept in the project's snapshot store (``snapshot.save_revert_point``), so an
undo works after a restart and from any backend worker.
"""
from contextlib import asynccontextmanager

from session.session import get_messages, save_part
from snapshot import snapshot
from core.log import create_logger
import time

log = create_logger("session.revert")


class RevertBusyError(RuntimeError):
    """A run of a session that works in these files is live or awaits recovery; the files must not move under it."""


class RevertSupersededError(RuntimeError):
    """The conversation moved on after the revert: its undo would remove what the later turns did."""

    code = "REVERT_SUPERSEDED"


#: PostgreSQL's lock_not_available, raised by a ``NOWAIT`` lock on a row another transaction holds.
_LOCK_NOT_AVAILABLE = "55P03"


@asynccontextmanager
async def _files_at_rest(session_id: str):
    """Hold off every run of the sessions sharing this session's files until the block ends.

    A project's sessions work in one directory, and a subagent in its root
    session's, so a restore moves files under all of them. Starting or taking
    over a run locks its Session row first (``agent.driver``), so these rows
    are locked ``FOR UPDATE`` before the check and stay locked through the
    restore: a run that starts meanwhile waits for it instead of slipping in
    between the check and the restore. The lock does not wait (``NOWAIT``): a
    row another transaction holds is a run starting or writing, which is busy
    as well, and a revert that never waits while holding rows cannot deadlock
    with a run's writes; a second revert of the project is refused the same
    way. A non-idle Driver whose lease expired is an interrupted run that
    recovery may still resume, so it blocks a restore as much as a live one
    does; a subagent at work may not have reserved its Driver yet.

    The transaction only reads; it ends without a commit. Callers open the
    execution space before entering, so no sandbox work waits on these locks.
    """
    from sqlalchemy import or_, select
    from sqlalchemy.exc import DBAPIError
    from db.base import get_db_session
    from db.models.agent_driver import AgentDriverState
    from db.models.session import Session
    from db.models.subagent import SubagentDescriptor
    async with get_db_session(read_only=True) as db:
        project_id = await db.scalar(select(Session.project_id).where(Session.id == session_id))
        root = await db.scalar(select(SubagentDescriptor.root_session_id).where(
            SubagentDescriptor.child_session_id == session_id)) or session_id
        children = select(SubagentDescriptor.child_session_id).where(SubagentDescriptor.root_session_id == root)
        sharing = select(Session.id).where(
            or_(Session.project_id == project_id, Session.id == root, Session.id.in_(children)),
            Session.is_deleted.is_(False))
        try:
            await db.execute(sharing.with_for_update(nowait=True))
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) != _LOCK_NOT_AVAILABLE:
                raise
            raise RevertBusyError("Wait for the current conversation turn to finish") from exc
        running = await db.scalar(select(AgentDriverState.session_id).where(
            AgentDriverState.session_id.in_(sharing), AgentDriverState.phase != "idle").limit(1))
        at_work = running or await db.scalar(select(SubagentDescriptor.id).where(
            or_(SubagentDescriptor.root_session_id.in_(sharing), SubagentDescriptor.child_session_id.in_(sharing)),
            SubagentDescriptor.state == "active",
            SubagentDescriptor.active_activation_id.is_not(None),
        ).limit(1))
        if at_work is not None:
            raise RevertBusyError("Wait for the current conversation turn to finish")
        yield


async def _last_message_id(session_id: str, user_id: str) -> str | None:
    newest = await get_messages(session_id, user_id=user_id, latest=True, limit=1)
    return newest[-1].id if newest else None


async def _sandbox(session_id: str, user_id: str):
    from agent.extensions import open_execution_space
    return await open_execution_space(session_id, user_id)


async def _begin_restore(session_id: str, user_id: str, *, operation: str,
                         from_snapshot: str | None, to_snapshot: str,
                         message_id: str | None = None):
    """Report a restore before it runs; the recording markers are left to session writes.

    An unrecorded session gets a baseline candidate and a disabled owner a pause
    report (SPEC §5.6). The restore itself never waits on, or fails with, recording.
    """
    from db.base import _engine, get_db_session
    from agent.recording import baseline_candidate_in_tx, enabled, record
    from agent.recording import session_identity as session_context
    if _engine is None:
        return None, None
    recording = enabled(user_id)
    async with get_db_session() as db:
        context = await session_context(db, user_id, session_id) if recording else None
        await baseline_candidate_in_tx(db, user_id=user_id, session_id=session_id,
                                       context=context, pause=not recording)
    if context is None:
        return None, None
    from core.identifier import ascending
    data = {"operation_id": ascending("restore"), "operation": operation,
            "from_snapshot": from_snapshot, "to_snapshot": to_snapshot,
            "from_message_id": message_id, "capture_level": "snapshot_reference"}
    await record("history.reverted", {**data, "status": "requested"}, context=context,
                 event_id=f"{data['operation_id']}:requested")
    return context, data


async def _finish_restore(context, data, success: bool, started: float):
    if context is None:
        return
    from agent.recording import record
    await record("history.reverted", {**data, "status": "completed" if success else "failed",
                 "duration_ms": (time.monotonic() - started) * 1000,
                 "timing_source": "producer_monotonic"}, context=context,
                 event_id=f"{data['operation_id']}:finished")


async def revert_to_message(session_id: str, message_id: str, *, user_id: str) -> bool:
    """Revert file changes to the state before a message was processed.

    Finds the step-start snapshot for the target message and restores
    the sandbox to that state. Saves the current state for unrevert.
    Raises ``RevertBusyError`` while a run of a session working in the same
    files is live (``_files_at_rest``).
    """
    try:
        msgs = await get_messages(session_id, user_id=user_id)
        if not msgs:
            log.warning(f"No messages found for session {session_id}")
            return False

        # Find the target message and its step-start snapshot
        target_snapshot = None
        found_message = False

        for msg in msgs:
            if msg.id == message_id:
                found_message = True
                # Look for step-start part in this message
                target_snapshot = _find_step_start_snapshot(msg)
                break

        if not found_message:
            # Look for the step-start snapshot in the assistant message
            # that corresponds to the target user message (parentID match)
            for msg in msgs:
                role = msg.role if isinstance(msg.role, str) else msg.role.value
                if role == "assistant" and msg.parent_id == message_id:
                    target_snapshot = _find_step_start_snapshot(msg)
                    if target_snapshot:
                        break

        if not target_snapshot:
            # Fallback: find step-start snapshot just before the message
            for i, msg in enumerate(msgs):
                if msg.id == message_id or (hasattr(msg, 'parent_id') and msg.parent_id == message_id):
                    # Search backwards for the nearest step-start snapshot
                    for j in range(i - 1, -1, -1):
                        snap = _find_step_finish_snapshot(msgs[j])
                        if snap:
                            target_snapshot = snap
                            break
                    break

        if not target_snapshot:
            log.warning(f"No snapshot found for message {message_id}")
            return False

        sandbox = await _sandbox(session_id, user_id)
        async with _files_at_rest(session_id):
            # Save current state for unrevert. The restore removes only what this
            # snapshot holds, so without one there is nothing safe to revert to.
            # The newest message is read under the locks, so the point names
            # the message no run could have followed yet.
            current_snapshot = await snapshot.track(session_id, sandbox)
            last_message_id = await _last_message_id(session_id, user_id)
            if not current_snapshot or not last_message_id or not await snapshot.save_revert_point(
                    session_id, current_snapshot, sandbox, last_message_id=last_message_id):
                log.warning(f"Not reverting {session_id}: the current files cannot be saved for undo")
                return False

            # Restore to target snapshot
            context, data = await _begin_restore(session_id, user_id, operation="restore",
                                                 from_snapshot=current_snapshot,
                                                 to_snapshot=target_snapshot, message_id=message_id)
            started = time.monotonic()
            try:
                success = await snapshot.restore(target_snapshot, session_id, sandbox,
                                                 newer=current_snapshot)
            except Exception:
                await _finish_restore(context, data, False, started)
                raise
        await _finish_restore(context, data, success, started)
        if success:
            log.info(f"Reverted session {session_id} to snapshot {target_snapshot[:12]}")
        return success

    except RevertBusyError:
        raise
    except Exception as e:
        log.error(f"Failed to revert session {session_id}: {e}")
        return False


async def unrevert(session_id: str, *, user_id: str) -> bool:
    """Undo a revert by restoring the pre-revert snapshot.

    Raises ``RevertBusyError`` while a run of a session working in the same
    files is live, and ``RevertSupersededError`` once a message was added
    after the revert: the restore would remove the files the later turns made.
    The revert point is kept then; a new revert replaces it. A point saved
    before the newest message was recorded with it is refused the same way,
    since whether the conversation moved on is unknown.
    """
    try:
        sandbox = await _sandbox(session_id, user_id)
        async with _files_at_rest(session_id):
            point = await snapshot.revert_point(session_id, sandbox)
            if point is None:
                log.warning(f"No revert to undo for session {session_id}")
                return False
            if point.last_message_id is None or point.last_message_id != await _last_message_id(session_id, user_id):
                raise RevertSupersededError(
                    "The conversation continued after this revert; undoing it would remove the later changes")

            context, data = await _begin_restore(session_id, user_id, operation="undo_restore",
                                                 from_snapshot=None, to_snapshot=point.tree)
            started = time.monotonic()
            try:
                success = await snapshot.restore(point.tree, session_id, sandbox)
            except Exception:
                await _finish_restore(context, data, False, started)
                raise
            if success:
                await snapshot.clear_revert_point(session_id, point, sandbox)
        await _finish_restore(context, data, success, started)
        if success:
            log.info(f"Unreverted session {session_id} to snapshot {point.tree[:12]}")
        return success

    except (RevertBusyError, RevertSupersededError):
        raise
    except Exception as e:
        log.error(f"Failed to unrevert session {session_id}: {e}")
        return False


def _find_step_start_snapshot(msg) -> str | None:
    """Find a step-start snapshot in a message's parts."""
    for part in (msg.parts or []):
        p = part if isinstance(part, dict) else (part.model_dump() if hasattr(part, "model_dump") else {})
        if isinstance(p, dict) and p.get("type") == "step-start" and p.get("snapshot"):
            return p["snapshot"]
    return None


def _find_step_finish_snapshot(msg) -> str | None:
    """Find a step-finish snapshot in a message's parts."""
    for part in (msg.parts or []):
        p = part if isinstance(part, dict) else (part.model_dump() if hasattr(part, "model_dump") else {})
        if isinstance(p, dict) and p.get("type") == "step-finish" and p.get("snapshot"):
            return p["snapshot"]
    return None
