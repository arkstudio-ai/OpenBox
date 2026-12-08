"""Dispatch the execution space provider (``agent.execution_space.ExecutionSpaceProvider``)."""
from __future__ import annotations

from typing import Any, Sequence

from core.log import create_logger
from .registry import dispatcher, extensions

log = create_logger("agent.extensions")


@dispatcher("propagate")
async def open_execution_space(session_id: str, user_id: str, *, run=None) -> Any:
    """The provider's space for the session, None without a provider; its refusal reaches the caller."""
    provider = extensions().execution_space
    return None if provider is None else await provider.open(session_id, user_id, run=run)


@dispatcher("open")
def execution_space_refusal(error: BaseException):
    """``error`` as the provider's ``SpaceRefusal``, else None; a provider that raises here has no opinion."""
    provider = extensions().execution_space
    if provider is None:
        return None
    try:
        return provider.refusal(error)
    except Exception:
        log.exception("Execution space refusal failed provider=%s error_type=%s",
                      provider.name, type(error).__name__)
        return None


@dispatcher("propagate")
async def prepare_execution_space(space, session_id: str) -> None:
    """Before a run's first tool that needs ``space``: the provider prepares the session's directory."""
    provider = extensions().execution_space
    if provider is not None and space is not None:
        await provider.prepare(space, session_id)


@dispatcher("propagate")
async def finish_execution_space(space) -> None:
    """The run that opened ``space`` completed its turn; the caller keeps the outcome if this raises."""
    provider = extensions().execution_space
    if provider is not None and space is not None:
        await provider.finish(space)


@dispatcher("propagate")
async def transfer_assets(session_id: str, user_id: str, asset_ids: Sequence[str], *,
                          expected_asset_ids: Sequence[str], delivery_id: str | None = None) -> None:
    """Put attachments into the session's space; without a provider there is nowhere to put them."""
    provider = extensions().execution_space
    if provider is None:
        raise RuntimeError("No execution space to deliver attachments into")
    await provider.transfer(session_id, user_id, list(asset_ids), expected_asset_ids=list(expected_asset_ids),
                            delivery_id=delivery_id)


@dispatcher("propagate")
async def release_execution_space(session_id: str, user_id: str) -> None:
    """The session is deleted: the provider drops what this process holds for it."""
    provider = extensions().execution_space
    if provider is not None:
        await provider.release(session_id, user_id)
