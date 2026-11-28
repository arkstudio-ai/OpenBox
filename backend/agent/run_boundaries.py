"""The durable boundaries a run writes: a step's finish, a failed step, the run's end.

Each is persisted under the run fence. A failed provider step still gets
one honest terminal ``StepFinishPart``; the run's terminal Session status is
published only after the atomic lease release (or the recovery marker)
committed. Moved out of ``agent/loop.py`` unchanged; the loop re-exports
these names (docs/kernel-refactor/core-split.md).
"""
import asyncio
from collections.abc import Mapping
from typing import Any

from bus import bus
from bus.events import SESSION_STATUS
from core.identifier import ascending
from models.message import SessionStatus, StepFinishPart
from session.session import save_part, update_message_info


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
) -> dict[str, str]:
    """Persist one honest terminal boundary for a failed provider step."""
    public_error = {"code": code, "message": message}
    assistant_info.error = public_error
    assistant_info.finish = "error"
    await update_message_info(
        assistant_info,
        user_id=user_id,
        run_fence=run_fence,
    )
    await _finish_step_gateway(
        session_id=session_id,
        message_id=assistant_info.id,
        user_id=user_id,
        run_fence=run_fence,
        step=step,
        snapshot_id=start_snapshot,
        usage={},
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
        from agent.driver import LeaseLostError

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
) -> bool:
    """Atomically expose ERROR and retain the exact run as a repair marker.

    A second cancellation must not interrupt the marker transaction halfway.
    Shielding a child task lets the settlement finish before cancellation is
    propagated back through ``run_loop``.
    """
    task = asyncio.create_task(
        lease.preserve_for_recovery(session_status=SessionStatus.ERROR.value),
        name=f"agent-preserve:{session_id}:{lease.generation}",
    )
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    matched = task.result()
    if matched:
        _publish_session_status(
            session_id,
            user_id,
            SessionStatus.ERROR,
            lease.generation,
        )
    if cancelled:
        raise asyncio.CancelledError
    return matched
