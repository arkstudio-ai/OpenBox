"""The durable boundaries a run writes: a step's finish, a failed step, the run's end.

Each is persisted under the run fence. A failed provider step still gets
one honest terminal ``StepFinishPart``; a step that changed files records a
``PatchPart`` for its change card; tool cards a run leaves pending or
running are closed as aborted; the run's terminal Session status is
published only after the atomic lease release (or the recovery marker)
committed. Moved out of ``agent/loop.py`` unchanged; the loop re-exports
these names (4bb0d546:docs/kernel-refactor/core-split.md).
"""
import asyncio
from collections.abc import Mapping
from typing import Any

from agent.turn_state import ABORTED_TOOL_ERROR
from bus import bus
from bus.events import SESSION_DIFF, SESSION_STATUS
from core.identifier import ascending
from core.log import create_logger
from models.message import PatchFile, PatchPart, SessionStatus, StepFinishPart
from session.session import save_part, update_message_info
from snapshot import snapshot

# The moved code keeps the logger it had in agent/loop.py.
log = create_logger("agent.loop")


async def _close_failed_provider_step(
    assistant_info,
    *,
    session_id: str,
    user_id: str,
    run_fence,
    step: int,
    start_snapshot: str | None,
    duration: float,
    code: str,
    message: str,
    usage: Mapping[str, Any] | None = None,
    error_details: dict | None = None,
) -> dict:
    """Persist one honest terminal boundary for a failed provider step."""
    public_error = {**(error_details or {}), "code": code, "message": message}
    assistant_info.error = public_error
    assistant_info.finish = "error"
    if usage:
        from agent.context.token_accounting import step_token_usage
        assistant_info.tokens = step_token_usage(usage)
    await update_message_info(
        assistant_info,
        user_id=user_id,
        session_tokens=assistant_info.tokens if usage else None,
        run_fence=run_fence,
    )
    await _finish_step_gateway(
        session_id=session_id,
        message_id=assistant_info.id,
        user_id=user_id,
        run_fence=run_fence,
        step=step,
        snapshot_id=start_snapshot,
        usage=usage or {},
        duration=duration,
    )
    return public_error


async def _finish_step_gateway(
    *,
    session_id: str,
    message_id: str,
    user_id: str,
    run_fence,
    step: int,
    snapshot_id: str | None,
    usage: Mapping[str, Any],
    duration: float,
) -> StepFinishPart:
    """Persist the one terminal StepPart and its Event under the run fence."""
    part = StepFinishPart(
        id=ascending("part"),
        step=step,
        input_tokens=usage.get("input", 0),
        output_tokens=usage.get("output", 0),
        cost=usage.get("cost", 0.0),
        credits=usage.get("credits"),
        duration=duration,
        session_id=session_id,
        message_id=message_id,
        snapshot=snapshot_id,
    )
    await save_part(
        part,
        is_new=True,
        user_id=user_id,
        run_fence=run_fence,
    )
    return part


def _publish_session_status(
    session_id: str,
    user_id: str,
    status: SessionStatus,
    generation: int,
) -> None:
    """Publish a status whose database transition already committed."""
    bus.publish(SESSION_STATUS, {
        "userId": user_id,
        "sessionId": session_id,
        "status": status.value,
        "generation": generation,
    })


async def _settle_run_status(
    lease,
    *,
    session_id: str,
    user_id: str,
    status: SessionStatus,
) -> None:
    """Atomically clear a live driver and publish its terminal Session state."""
    matched = await lease.release(session_status=status.value)
    if not matched:
        from agent.run_fence import LeaseLostError

        raise LeaseLostError(
            f"agent lease lost while settling {session_id} "
            f"generation {lease.generation}"
        )
    _publish_session_status(session_id, user_id, status, lease.generation)


async def _preserve_failed_run(
    lease,
    *,
    session_id: str,
    user_id: str,
    ending=None,
) -> bool:
    """Atomically expose ERROR and retain the exact run as a repair marker.

    ``ending`` (``question.runtime.RunEnd``) settles the run's turn in the
    same transaction, whose status wins and is published by the lease
    (``agent.driver.RunLease.preserve_for_recovery``); recovery then repairs
    only the transcript.

    A second cancellation must not interrupt the marker transaction halfway.
    Shielding a child task lets the settlement finish before cancellation is
    propagated back through ``run_loop``.
    """
    task = asyncio.create_task(
        lease.preserve_for_recovery(session_status=SessionStatus.ERROR.value, ending=ending),
        name=f"agent-preserve:{session_id}:{lease.generation}",
    )
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    matched = task.result()
    if matched and ending is None:
        _publish_session_status(
            session_id,
            user_id,
            SessionStatus.ERROR,
            lease.generation,
        )
    if cancelled:
        raise asyncio.CancelledError
    return matched


async def record_step_changes(
    session_id: str,
    *,
    user_id: str,
    run_fence,
    generation: int,
    message_id: str,
    sandbox,
    start_snapshot: str,
    end_snapshot: str,
) -> None:
    """Publish a step's file changes and record them as its PatchPart.

    The chat shows a per-turn change card from it; the session diff alone
    cannot say which turn made a change. Only a lost lease or revocation
    propagates; any other failure is logged.
    """
    from agent.run_fence import LeaseLostError
    from question import runtime as question_runtime
    bus.publish(SESSION_DIFF, {
        "userId": user_id,
        "sessionId": session_id,
        "generation": generation,
    })
    try:
        changed = await snapshot.diff(
            start_snapshot, end_snapshot, sandbox, session_id=session_id
        )
        if changed:
            await save_part(
                PatchPart(
                    id=ascending("part"),
                    files=[
                        PatchFile(
                            path=f.path,
                            additions=f.additions,
                            deletions=f.deletions,
                            status=f.status,
                        )
                        for f in changed
                    ],
                    session_id=session_id,
                    message_id=message_id,
                    from_snapshot=start_snapshot,
                    to_snapshot=end_snapshot,
                ),
                is_new=True,
                user_id=user_id,
                run_fence=run_fence,
            )
    except LeaseLostError:
        raise
    except Exception as e:
        if isinstance(e, question_runtime.RunRevoked):
            raise
        log.warning(f"Failed to record patch part: {e}")


async def close_dangling_tool_parts(
    session_id: str,
    *,
    user_id: str,
    run_fence,
    message_ids: set[str],
):
    """Close this run's tool cards still pending or running as aborted.

    Matching opencode's processor cleanup. Only the run's own Assistant
    messages are touched; the caller decides what a failure means. Returns
    the surface it read when it closed nothing, for the cleanup after it,
    and None after it wrote.
    """
    from session.request_checkpoint import load_canonical_model_surface

    final_surface = await load_canonical_model_surface(
        session_id,
        user_id=user_id,
        run_fence=run_fence,
    )
    final_msgs = list(final_surface.messages)
    closed = False
    for msg in final_msgs:
        msg_id = msg.get("id") if isinstance(msg, dict) else getattr(msg, "id", None)
        if msg_id not in message_ids:
            continue
        role = msg.role if isinstance(msg.role, str) else msg.role.value
        if role != "assistant":
            continue
        for part in (msg.parts or []):
            p = part if isinstance(part, dict) else (part.model_dump() if hasattr(part, "model_dump") else {})
            if isinstance(p, dict) and p.get("type") == "tool":
                status = p.get("status", "")
                if status in ("pending", "running"):
                    part_id = p.get("id", "")
                    if part_id:
                        from session.session import update_part_data
                        p["status"] = "error"
                        p["error"] = ABORTED_TOOL_ERROR
                        p["metadata"] = {**(p.get("metadata") or {}),
                            "execution_outcome": "unknown" if status == "running" else "not_started"}
                        # Publish: the stop button's whole point is
                        # that this row stops spinning. Without the
                        # event the store keeps the stale running
                        # copy and the composer stays busy.
                        closed = True
                        await update_part_data(
                            part_id,
                            p,
                            publish=True,
                            user_id=user_id,
                            run_fence=run_fence,
                        )
    return None if closed else final_surface
