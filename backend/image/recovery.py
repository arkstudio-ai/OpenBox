"""Provider receipt interpretation and projection for paid image generation."""
from __future__ import annotations

import hashlib
from typing import Any

from sqlalchemy import JSON, literal, select, type_coerce

from agent.effect_ledger import MAX_RECONCILE_ATTEMPTS, EffectRunFence, EffectSnapshot, OwnedEffectPoll, poll_owned_effect
from core.log import create_logger
from image import assets
from tool.framework.tool import ToolContext, ToolResult

log = create_logger("image.recovery")


def _owned_image_effects(ctx):
    from db.models.external_effect import ExternalEffect

    return select(ExternalEffect).where(
        ExternalEffect.tenant_id == ctx.user_id, ExternalEffect.session_id == ctx.session_id,
        ExternalEffect.project_id == (ctx.project_id or None), ExternalEffect.adapter == "image_gen")


def pending_image_result(mode: str, task_id: str, reason: str, *, source: str, operation_key: str,
                               asset_ids: list[str], notes: list[str]) -> ToolResult:
    return ToolResult(
        title=f"Image {mode} still in progress",
        output="\n".join([
            f"{source} accepted this task (provider_task_id={task_id}), but {reason}.",
            "It keeps running; the image is saved to the resource centre automatically when it "
            "finishes. Do not resubmit; tell the person it is still being generated.",
            *notes,
        ]),
        metadata={"error": True, "failure_code": "image_task_pending", "provider_task_id": task_id,
                  "operation_key": operation_key, "asset_ids": asset_ids, "pending": True,
                  "do_not_retry": True, "outcome_unknown": False, "manual_review": False},
    )


def _received_asset_ids(effect) -> list[str]:
    received = (effect.provider_receipt or {}).get("asset_ids")
    if isinstance(received, list) and 0 < len(received) <= 16:
        expected = [assets.reserved_image_id(effect.idempotency_key, i) for i in range(1, len(received) + 1)]
        if received == expected:
            return received
    return []


async def _image_receipt(db, effect) -> ToolResult | None:
    ids = (effect.projection or {}).get("asset_ids") or []
    metadata = {"operation_key": effect.idempotency_key, "do_not_retry": True}
    # Older failed effects discarded the projection even for images already delivered.
    if effect.state == "failed" and not ids:
        from db.models.file_asset import FileAsset

        received = _received_asset_ids(effect)
        if received:
            ready = set(await db.scalars(select(FileAsset.id).where(
                FileAsset.id.in_(received), FileAsset.user_id == effect.tenant_id,
                FileAsset.is_deleted.is_(False), FileAsset.status == "ready", FileAsset.size > 0)))
            ids = [asset_id for asset_id in received if asset_id in ready]
            if not ids:
                return ToolResult(title="Existing image submission",
                    output="The provider returned images, but no delivered asset is available. Do not resubmit.",
                    metadata={**metadata, "error": True})
    if ids:
        output = "Existing image asset_ids: " + ", ".join(ids)
        if effect.state == "failed":
            output += f"\nDelivered {len(ids)} of {effect.safe_context.get('output_count', '?')} requested images. Do not resubmit."
        return ToolResult(title="Existing image result", output=output,
                          metadata={**metadata, "asset_ids": ids, "error": effect.state == "failed"})
    if effect.provider_handle:
        source = "RunningHub" if effect.safe_context.get("channel") == "runninghub" else "The image provider"
        if effect.state in {"accepted", "outcome_unknown"}:
            return pending_image_result(effect.operation, effect.provider_handle, "the result is still being reconciled",
                source=source, operation_key=effect.idempotency_key, asset_ids=effect.safe_context.get("asset_ids", []),
                notes=[])
        if effect.state == "manual_review":
            metadata.update(manual_review=True, outcome_unknown=True)
        return ToolResult(title="Existing image submission",
            output=f"{source} accepted task provider_task_id={effect.provider_handle}\nrecorded_status={effect.state}\n"
                   "Do not resubmit. Check the existing operation.",
            metadata={**metadata, "provider_task_id": effect.provider_handle, "pending": False,
                      "error": effect.state in {"failed", "manual_review"}})
    if effect.state in {"submitting", "accepted", "manual_review", "outcome_unknown"}:
        return ToolResult(title="Image submission awaiting reconciliation",
            output="This image request may have reached its provider. Do not resubmit; inspect the existing operation.",
            metadata={**metadata, "error": True, "outcome_unknown": True, "manual_review": effect.state == "manual_review",
                      "failure_code": "image_outcome_unknown"})
    return None


async def interrupted_image_receipt(_args, ctx, part_id):
    from db.base import get_db_session
    from db.models.external_effect import ExternalEffect

    async with get_db_session() as db:
        effect = (await db.scalars(_owned_image_effects(ctx).where(
            type_coerce(ExternalEffect.safe_context, JSON)["billing_key"].as_string() == f"image:{part_id}"))).one_or_none()
        return await _image_receipt(db, effect) if effect else None


async def previous_image_receipt(ctx, args, *, fingerprint, provider, route):
    """Read prior paid receipts for a model retry serving the same user input."""
    from sqlalchemy import or_
    from db.base import get_db_session
    from db.models.external_effect import ExternalEffect
    from image.request import ImageGenArgs
    from session.tool_part_identity import interrupted_nested_inputs

    sources = interrupted_nested_inputs(ctx, "image_gen", include_pending_steps=True).c
    billing_key = type_coerce(ExternalEffect.safe_context, JSON)["billing_key"].as_string()
    query = _owned_image_effects(ctx).add_columns(sources.arguments, sources.pending_only).where(
        billing_key == literal("image:") + sources.part_id, ExternalEffect.run_id == sources.run_id,
        sources.part_id != ctx.part_id, ExternalEffect.provider == provider,
        ExternalEffect.request_hash == fingerprint,
        or_(sources.pending_only.is_(False), ExternalEffect.state.in_(("accepted", "submitting", "outcome_unknown", "manual_review"))),
    ).order_by(ExternalEffect.created_at.desc())
    by_effect = {}
    async with get_db_session() as db:
        for effect, arguments, pending_only in (await db.execute(query)).all():
            if effect.id in by_effect or (not pending_only and ImageGenArgs.model_validate(arguments) != args):
                continue
            if all(effect.safe_context.get(key) == value for key, value in route.items()):
                receipt = await _image_receipt(db, effect)
                if receipt is not None:
                    by_effect[effect.id] = receipt
    receipts = list(by_effect.values())
    if len(receipts) < 2:
        return receipts[0] if receipts else None
    return ToolResult(title="Existing image submissions",
        output="\n".join([*(r.output for r in receipts), "Check these existing operations before a new submission."]),
        metadata={"do_not_retry": True, "asset_ids": [asset for r in receipts for asset in r.metadata.get("asset_ids", [])],
                  "error": any(r.metadata.get("error") for r in receipts),
                  "pending": any(r.metadata.get("pending") for r in receipts),
                  "outcome_unknown": any(r.metadata.get("outcome_unknown") for r in receipts)})


async def poll_owned_runninghub_image(fence: EffectRunFence, *, operation: str, key: str,
                                      task: str, asset: str, call_part: str) -> str:
    """Query only the accepted RunningHub task for this caller's asset and billing receipt."""
    if operation not in {"edit", "generate"} or not all((key, task, asset, call_part)):
        return "unavailable"

    def matches(effect: EffectSnapshot) -> bool:
        context = effect.safe_context
        return (context.get("channel") == "runninghub" and effect.provider_handle == task
                and (effect.provider_receipt or {}).get("task_id") == task
                and context.get("asset_ids") == [asset] and context.get("output_count") == 1
                and context.get("billing_key") == f"image:{call_part}")

    return await poll_owned_effect(OwnedEffectPoll(fence, "image_gen", operation, key, matches))


class ImageEffectAdapter:
    """The ``image_gen`` effects: reconcile only the deterministic FileAsset/OSS projection.

    The synchronous image endpoint exposes no queryable provider handle.  A
    complete set of ready deterministic asset rows proves local projection,
    and a complete set of ``rejected`` rows records a refusal the dispatching
    worker observed (HTTP 4xx, or a request that never left) but could not
    settle itself; every other state remains manual review and never causes a
    paid replay.
    """

    name = "image_gen"
    owner_acknowledgeable = False
    can_reconcile_without_handle = True

    async def reconcile(self, effect):
        from agent.effect_ledger import ReconcileDecision
        from db.base import get_db_session
        from db.models.file_asset import FileAsset
        from sqlalchemy import select

        receipt = effect.provider_receipt or {}
        received_ids = _received_asset_ids(effect)
        raw_ids = received_ids or effect.safe_context.get("asset_ids")
        asset_ids = [str(item) for item in raw_ids] if isinstance(raw_ids, list) else []
        expected = len(received_ids) if received_ids else int(effect.safe_context.get("output_count") or len(asset_ids))
        if not asset_ids or len(asset_ids) != expected:
            return ReconcileDecision(
                state="manual_review",
                evidence={"code": "image_projection_identity_incomplete"},
            )
        async with get_db_session() as db:
            rows = list(
                (
                    await db.execute(
                        select(FileAsset).where(
                            FileAsset.id.in_(asset_ids),
                            FileAsset.user_id == effect.tenant_id,
                            FileAsset.is_deleted.is_(False),
                        )
                    )
                ).scalars()
            )
        by_id = {row.id: row for row in rows}
        hashes = receipt.get("output_sha256")
        if (len(by_id) == len(asset_ids) and isinstance(hashes, list)
                and len(hashes) == len(asset_ids)):
            # Recover an upload that succeeded before its DB commit. Only
            # digest-verified bytes at this operation's owned keys qualify.
            from core.oss import OssError, get_oss
            from sqlalchemy import update
            for asset_id, digest in zip(asset_ids, hashes):
                row = by_id[asset_id]
                if row.status == "ready" or row.status not in {"generating", "uploading", "transfer_failed", "outcome_unknown"}:
                    continue
                if not row.oss_key.startswith(f"assets/{effect.tenant_id}/{asset_id}/"):
                    continue
                try:
                    oss = get_oss()
                    source_key = row.watermark["original_key"] if row.watermark else row.oss_key
                    data = await oss.get_object(source_key, timeout=20)
                except OssError as exc:
                    temporary = exc.status in {0, 408, 429} or 500 <= exc.status < 600
                    if temporary and effect.reconcile_count < MAX_RECONCILE_ATTEMPTS:
                        # The durable receipt still identifies these bytes. Only retry the read.
                        return ReconcileDecision(
                            state="accepted" if effect.state == "accepted" else "outcome_unknown",
                            evidence={"code": "image_storage_temporarily_unavailable"},
                        )
                    continue
                except Exception:
                    continue
                if not data or len(data) > assets.MAX_OUTPUT_BYTES or hashlib.sha256(data).hexdigest() != digest:
                    continue
                mime, _ = assets.detect_output(data, str(effect.safe_context.get("output_format") or "png"))
                size = len(data)
                if row.watermark:
                    size = await assets.upload_delivery(oss, row.oss_key, mime, data, row.watermark)
                async with get_db_session() as db:
                    result = await db.execute(update(FileAsset).where(FileAsset.id == asset_id,
                        FileAsset.user_id == effect.tenant_id, FileAsset.status == row.status,
                        FileAsset.is_deleted.is_(False)).values(status="ready", size=size, mime=mime))
                    if result.rowcount == 1:
                        row.status, row.size = "ready", size
        if len(by_id) == len(asset_ids) and all(
            by_id[asset_id].status == "ready" and by_id[asset_id].size > 0
            for asset_id in asset_ids
        ):
            await _settle_reconciled_image_charge(effect, rows)
            return ReconcileDecision(
                state="failed" if len(asset_ids) < int(effect.safe_context.get("output_count") or 0) else "succeeded",
                receipt=effect.provider_receipt,
                projection={"asset_ids": asset_ids, "output_count": len(asset_ids)},
                evidence={"projection": "file_assets_ready"},
            )
        if len(by_id) == len(asset_ids) and all(
            by_id[asset_id].status == "rejected" for asset_id in asset_ids
        ):
            return ReconcileDecision(
                state="failed",
                receipt=effect.provider_receipt,
                evidence={"code": "image_provider_rejected", "projection": "file_assets_rejected"},
            )
        if (
            effect.safe_context.get("channel") == "runninghub"
            and effect.provider_handle
            and len(by_id) == len(asset_ids)
        ):
            return await _reconcile_runninghub_task(effect, [by_id[asset_id] for asset_id in asset_ids])
        if rows:
            await assets.set_reserved_image_status(rows, "manual_review", ctx=None,
                                             expected={"pending", "generating", "uploading", "outcome_unknown", "transfer_failed"})
            notice_ctx = ToolContext(user_id=effect.tenant_id, session_id=effect.session_id,
                                     part_id=effect.effect_id, workspace_id=rows[0].workspace_id or "")
            notice_ctx._image_notification_key = effect.idempotency_key
            await assets.notify_image_failure(notice_ctx)
        return ReconcileDecision(
            state="manual_review",
            receipt=effect.provider_receipt,
            evidence={
                "code": "image_bytes_not_recoverable",
                "known_asset_count": len(by_id),
                "expected_asset_count": len(asset_ids),
                "states": sorted({str(row.status) for row in rows}),
            },
        )


async def _reconcile_runninghub_task(effect, rows: list[Any]):
    """Finish an accepted RunningHub task by querying its taskId, never resending.

    SUCCESS projects the image into the reserved assets (resource centre; the
    chat turn has ended) and records the charge once per effect; FAILED or
    CANCELLED is final; anything else is asked again later.
    """
    from agent.effect_ledger import ReconcileDecision
    from core.config import get_config
    from image.providers import runninghub
    from video.providers import router as video_providers

    task_id = effect.provider_handle
    context = effect.safe_context
    try:
        route = runninghub.configured_route(effect.provider, str(context.get("model") or ""), get_config())
    except Exception:
        return ReconcileDecision(state="manual_review", provider_handle=task_id,
                                 evidence={"code": "runninghub_route_unavailable"})
    if video_providers.provider_route_fingerprint(route) != context.get("provider_route_fingerprint"):
        # Task ids belong to an account; another credential cannot answer.
        return ReconcileDecision(state="manual_review", provider_handle=task_id,
                                 evidence={"code": "runninghub_route_changed"})
    data = await video_providers.status(route, task_id, operation="image_status")
    if data.get("taskId") and str(data["taskId"]) != str(task_id):
        return ReconcileDecision(state="manual_review", provider_handle=task_id,
                                 evidence={"code": "image_task_id_mismatch"})
    state = runninghub.task_state(data)
    if state in ("failed", "cancelled"):
        await assets.set_reserved_image_status(rows, "rejected", ctx=None,
                                         expected={"generating", "outcome_unknown", "transfer_failed"})
        return ReconcileDecision(state="failed", provider_handle=task_id,
                                 evidence={"code": "image_task_failed", "task_state": state})
    urls = runninghub.result_urls(data)[:len(rows)]
    if state != "completed" or len(urls) < len(rows):
        return ReconcileDecision(state="accepted", provider_handle=task_id, retry_after_seconds=60,
                                 evidence={"code": "image_task_running", "task_state": state})
    payloads = [await assets.download_generated_url(url) for url in urls]
    await _project_reconciled_images(rows, payloads, str(context.get("output_format") or "png"))
    await _settle_reconciled_image_charge(effect, rows, fallback_key=f"image:effect:{effect.effect_id}")
    asset_ids = [row.id for row in rows]
    return ReconcileDecision(
        state="succeeded", provider_handle=task_id, receipt={"task_id": task_id},
        projection={"asset_ids": asset_ids, "output_count": len(asset_ids)},
        evidence={"projection": "file_assets_ready", "reconciled_from": "runninghub_query"},
    )


async def _settle_reconciled_image_charge(effect, rows: list[Any], *, fallback_key=None) -> None:
    key = effect.safe_context.get("billing_key") or fallback_key
    if not rows or not isinstance(key, str) or not key.startswith("image:"):
        return  # Legacy effects lack proof of the original settlement key.
    legacy_blank_key = key == "image:"
    if legacy_blank_key:
        # Older calls without a ToolPart charged their first stored asset. Derive
        # it from immutable operation identity, and require its owned projection.
        first = assets.reserved_image_id(effect.idempotency_key, 1)
        if not any(row.id == first and row.user_id == effect.tenant_id for row in rows):
            return
        key += first
    from billing.media import settle_image
    await settle_image(key=key, workspace_id=rows[0].workspace_id, admitted_at=rows[0].created_at,
                       user_id=effect.tenant_id, session_id=effect.session_id,
                       model_id=str(effect.safe_context.get("model") or ""),
                       **({"legacy_blank_key": True} if legacy_blank_key else {}),
                       count=min(len(rows), int(effect.safe_context.get("output_count") or len(rows))),
                       **({"tier": effect.safe_context["billing_tier"]} if effect.safe_context.get("billing_tier") else {}))


async def _project_reconciled_images(rows: list[Any], payloads: list[bytes], fallback_format: str) -> None:
    """Write late images into their reserved, deterministic OSS keys and rows."""
    from sqlalchemy import update

    from core.oss import get_oss
    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    from assets.watermark import delivery_link, protects_image_delivery, requires_delivery_watermark

    oss = get_oss()
    for row, data in zip(rows, payloads, strict=True):
        mime, _ext = assets.detect_output(data, fallback_format)
        watermark = row.watermark
        if watermark:
            # The workspace may have paid, or the session be an API one, since the reservation.
            async with get_db_session() as db:
                if not await requires_delivery_watermark(db, row.workspace_id, row.session_id):
                    watermark = None
        elif not row.transient and await protects_image_delivery(
            row.workspace_id, row.session_id, entries=("poster", "menu"),
        ):
            watermark = delivery_link(row.workspace_id, row.id, row.oss_key)
            async with get_db_session() as db:
                await db.execute(update(FileAsset).where(
                    FileAsset.id == row.id, FileAsset.user_id == row.user_id,
                    FileAsset.status.in_(("generating", "outcome_unknown", "uploading", "transfer_failed")),
                ).values(watermark=watermark))
        size = await assets.upload_delivery(oss, row.oss_key, mime, data, watermark)
        async with get_db_session() as db:
            # transfer_failed included: the in-call delivery may have failed
            # after RunningHub finished; its result URL can be fetched again.
            changed = await db.execute(
                update(FileAsset)
                .where(FileAsset.id == row.id, FileAsset.user_id == row.user_id,
                       FileAsset.status.in_(("generating", "outcome_unknown", "uploading", "transfer_failed")))
                .values(status="ready", mime=mime, size=size, watermark=watermark)
                .execution_options(synchronize_session=False)
            )
            if changed.rowcount != 1:
                raise RuntimeError("image reservation changed during reconciliation")
