"""Recover an individual workshop image without resending its provider call."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

from sqlalchemy import select

from core.log import create_logger
from db.base import get_db_session
from db.models.file_asset import FileAsset
from tool import image_gen
from tool.tool import ToolContext

log = create_logger("light.motion_workshop_images")


async def _owned_reservation(ctx: ToolContext, asset_id: str) -> FileAsset | None:
    async with get_db_session() as db:
        return await db.scalar(select(FileAsset).where(
            FileAsset.id == asset_id, FileAsset.user_id == ctx.user_id,
            FileAsset.workspace_id == ctx.workspace_id, FileAsset.session_id == ctx.session_id,
            FileAsset.is_deleted.is_(False), FileAsset.transient.is_(True), FileAsset.source == "agent",
            FileAsset.mime.startswith("image/"),
        ))


async def start_image(ctx: ToolContext, prompt: str, role_key: str,
                      record_receipt: image_gen.WorkshopReceiptWriter) -> dict:
    ctx = replace(ctx, part_id=role_key, message_id="", sandbox=None,
                  run_id="", run_generation=0, transient_output=True)
    unsaved = None

    async def record(receipt):
        nonlocal unsaved
        unsaved = receipt
        recorded = await record_receipt(receipt)
        unsaved = None
        return recorded

    result = await image_gen.execute(image_gen.ImageGenArgs(n=1, filename="workshop-reference.png", prompt=prompt),
                                     ctx, workshop_receipt=record)
    if unsaved and unsaved.get("task_id"):
        # A transient failure saving an accepted receipt may recover before
        # the response goes out. Retry only recording the already seen ID.
        try:
            await record_receipt(unsaved)
        except Exception as exc:
            log.warning("workshop image receipt could not be saved (%s)", type(exc).__name__)
    metadata = result.metadata
    if metadata.get("pending") or metadata.get("outcome_unknown") or metadata.get("manual_review"):
        reason = metadata.get("failure_code")
        return {"status": "pending", "reason": reason or "image_provider_outcome_unknown"}
    asset_id = metadata.get("asset_id")
    if not metadata.get("error") and asset_id:
        row = await _owned_reservation(ctx, asset_id)
        if row and row.status == "ready" and row.size > 0:
            return {"status": "ready", "asset_id": row.id}
        return {"status": "failed", "reason": "image_asset_missing"}
    return {"status": "failed", "reason": metadata.get("failure_code") or "image_generation_failed"}


async def _settle_ready_image(ctx: ToolContext, receipt: dict[str, Any]) -> None:
    # A worker can stop after the ready row commits and before normal image
    # settlement. Use the same role-specific usage key as the dispatch worker.
    from billing.media import settle_image

    try:
        await settle_image(key=receipt["billing_key"], workspace_id=ctx.workspace_id, user_id=ctx.user_id,
                           session_id=ctx.session_id, model_id=receipt["model"], count=1,
                           tier=receipt.get("billing_tier"))
    except Exception:
        log.warning("workshop image settlement could not be confirmed", exc_info=True)


async def _poll(ctx: ToolContext, receipt: dict[str, Any]) -> dict:
    role_key, operation_key = receipt.get("role_key"), receipt.get("operation_key")
    if (not role_key or not operation_key or not receipt.get("model")
            or receipt.get("billing_key") != f"image:{role_key}"
            or receipt.get("asset_id") != image_gen._reserved_image_id(operation_key, 1)):
        return {"status": "failed", "reason": "image_asset_missing"}
    row = await _owned_reservation(ctx, receipt["asset_id"])
    if row is None:
        return {"status": "failed", "reason": "image_asset_missing"}
    if row.status == "ready" and row.size > 0:
        await _settle_ready_image(ctx, receipt)
        return {"status": "ready", "asset_id": row.id}
    if row.status == "rejected":
        return {"status": "failed", "reason": "image_task_failed"}
    if receipt.get("channel") != "runninghub" or not receipt.get("task_id"):
        return {"status": "pending", "reason": "image_provider_outcome_unknown"}
    decision = await image_gen.reconcile_runninghub_receipt(
        provider=receipt["provider"], task_id=receipt["task_id"], context=receipt,
        owner_id=ctx.user_id, session_id=ctx.session_id, rows=[row], billing_key=receipt["billing_key"],
    )
    if decision.state == "succeeded":
        return {"status": "ready", "asset_id": row.id}
    if decision.state == "failed":
        reason = "image_task_cancelled" if (decision.evidence or {}).get("task_state") == "cancelled" else "image_task_failed"
        return {"status": "failed", "reason": reason}
    if decision.state == "manual_review":
        return {"status": "pending", "reason": "image_recovery_unavailable"}
    return {"status": "pending"}


async def poll_image(ctx: ToolContext, receipt: dict[str, Any]) -> dict:
    """Bound a single lookup and asset transfer within the caller's poll lease."""
    try:
        async with asyncio.timeout(40):
            return await _poll(ctx, receipt)
    except Exception as exc:
        # A network or transfer failure does not prove a paid task failed.
        log.warning("workshop image progress could not be read (%s)", type(exc).__name__)
        return {"status": "pending", "reason": "image_status_unavailable"}
