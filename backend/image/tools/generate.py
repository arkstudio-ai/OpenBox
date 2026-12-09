"""Built-in image generation and editing through an OpenAI-compatible API.

Unlike a CLI running inside the cloud desktop, this tool keeps provider
credentials on the backend.  Source images are resolved from OpenBox's OSS
ledger, sent to ``/images/edits`` as multipart files, and every result is
written back to OSS, recorded in ``file_assets``, and pinned to the assistant
message.  The existing chat gallery and resource centre therefore see image
outputs without any new frontend transport.
"""
from __future__ import annotations

import base64
import binascii
import json
import asyncio
import re
import shlex
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any
from weakref import WeakKeyDictionary

from assets.exposure import transient_output
from image.assets import (
    MAX_OUTPUT_BYTES as _MAX_OUTPUT_BYTES, detect_output as _detect_output,
    download_generated_url as _download_generated_url, fence_image_write as _fence_image_write,
    notify_image_failure as _notify_image_failure, reserved_image_id as _reserved_image_id,
    set_reserved_image_status as _set_reserved_image_status, upload_bytes as _upload_bytes,
)
from image.providers.sizes import align_size as _align_size, validate_size as _validate_size
from image.request import ImageGenArgs, InputImage, ProviderTarget
from image.recovery import interrupted_image_receipt, pending_image_result, previous_image_receipt
from image.providers.failures import (
    ImageTaskFailed, ImageTaskPending, ProviderFailure as _ProviderFailure,
    classify_provider_failure as _classify_provider_failure, redact_provider_text as _redact_provider_text,
)
from image.providers.adapters import SubmittedImages, UnsupportedRequest, adapter_for, configured_target as _configured_target

from core.log import create_logger
from image.batch_policy import MAX_CONCURRENT_IMAGES, check_image_batch, image_batch_limit
from tool.framework.tool import ToolContext, ToolResult, define_tool
from image.tools import IMAGE_RESULT_METADATA

log = create_logger("tool.image_gen")

_MAX_INPUT_BYTES = 50 * 1024 * 1024
_MAX_MASK_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_INPUT_BYTES = 100 * 1024 * 1024
_GPT_IMAGE_2_QUALITIES = {"low", "medium", "high", "auto"}
_OUTPUT_FORMATS = {"png", "jpeg", "webp"}
_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp"}
_image_slots: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


@dataclass(frozen=True)
class StoredImage:
    asset_id: str
    name: str
    mime: str
    size: int
    path: str
    attached: bool = True
    materialized: bool = True


async def _find_owned_asset(ref: str, ctx: ToolContext):
    """Resolve an asset id or the logical /workspace path shown to the agent."""
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.file_asset import FileAsset

    value = ref.strip()
    if value.startswith("asset:"):
        value = value[6:]
    filters = (
        FileAsset.user_id == ctx.user_id,
        FileAsset.status == "ready",
        FileAsset.is_deleted.is_(False),
    )
    async with get_db_session() as db:
        row = (
            await db.execute(select(FileAsset).where(FileAsset.id == value, *filters))
        ).scalar_one_or_none()
        if row:
            return row

        name = PurePosixPath(value).name
        if not name:
            return None
        if ctx.session_id:
            row = (
                await db.execute(
                    select(FileAsset)
                    .where(FileAsset.name == name, FileAsset.session_id == ctx.session_id, *filters)
                    .order_by(FileAsset.created_at.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
            if row:
                return row
        return (
            await db.execute(
                select(FileAsset)
                .where(FileAsset.name == name, *filters)
                .order_by(FileAsset.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()


async def _download_asset(oss, row, client, *, limit: int) -> InputImage:
    if row.mime not in _IMAGE_MIMES:
        raise RuntimeError(
            f"{row.name} is {row.mime or 'an unknown type'}; image inputs must be PNG, JPEG, or WebP"
        )
    if row.size and row.size > limit:
        raise RuntimeError(f"{row.name} is too large ({row.size} bytes; max {limit})")
    url = oss.presign_get(row.oss_key, expires_sec=300)
    data = bytearray()
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            raise RuntimeError(f"could not read {row.name} from OSS (HTTP {response.status_code})")
        async for chunk in response.aiter_bytes():
            data.extend(chunk)
            if len(data) > limit:
                raise RuntimeError(f"{row.name} exceeds the {limit}-byte image limit")
    return InputImage(row.id, row.name, row.mime, bytes(data), row.oss_key)


async def _load_inputs(
    refs: list[str], mask_ref: str | None, ctx: ToolContext, oss
) -> tuple[list[InputImage], InputImage | None]:
    import httpx

    resolved = []
    for ref in refs:
        row = await _find_owned_asset(ref, ctx)
        if not row:
            raise RuntimeError(
                f"image '{ref}' is not a ready OSS resource owned by this user; "
                "attach it first or stage a local file with view_image"
            )
        resolved.append(row)
    mask_row = None
    if mask_ref:
        mask_row = await _find_owned_asset(mask_ref, ctx)
        if not mask_row:
            raise RuntimeError(f"mask '{mask_ref}' is not a ready OSS resource owned by this user")

    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        images = [await _download_asset(oss, row, client, limit=_MAX_INPUT_BYTES) for row in resolved]
        mask = await _download_asset(oss, mask_row, client, limit=_MAX_MASK_BYTES) if mask_row else None

    total = sum(len(image.data) for image in images) + (len(mask.data) if mask else 0)
    if total > _MAX_TOTAL_INPUT_BYTES:
        raise RuntimeError(
            f"combined image inputs are too large ({total} bytes; max {_MAX_TOTAL_INPUT_BYTES})"
        )
    if mask:
        from io import BytesIO
        from PIL import Image
        try:
            with Image.open(BytesIO(mask.data)) as decoded:
                alpha = "A" in decoded.getbands() or "transparency" in decoded.info
                valid = mask.mime == "image/png" and decoded.format == "PNG" and alpha
        except OSError:
            valid = False
        if not valid:
            raise ValueError("mask_image must be a PNG with an alpha channel")
    return images, mask


async def _response_images(response) -> list[bytes]:
    items = getattr(response, "data", None) or []
    outputs: list[bytes] = []
    for item in items:
        encoded = getattr(item, "b64_json", None)
        url = getattr(item, "url", None)
        if encoded:
            if encoded.startswith("data:"):
                encoded = encoded.split(",", 1)[-1]
            try:
                payload = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise RuntimeError("image provider returned invalid base64 data") from exc
        elif url:
            payload = await _download_generated_url(url)
        else:
            raise RuntimeError("image provider returned an item without b64_json or url")
        if not payload:
            raise RuntimeError("image provider returned an empty image")
        if len(payload) > _MAX_OUTPUT_BYTES:
            raise RuntimeError("generated image exceeds the 50 MB output limit")
        outputs.append(payload)
    if not outputs:
        # Some gateways answer 200 with an error body instead of a 4xx. That
        # is still a received response, so it stays an unknown outcome, but
        # its message is the only clue to what went wrong.
        error = getattr(response, "error", None)
        if isinstance(error, dict):
            error = error.get("message") or error.get("code") or error
        suffix = f"; provider error: {_redact_provider_text(str(error))}" if error else ""
        raise RuntimeError("image provider returned no images" + suffix)
    return outputs


async def _call_provider(target: ProviderTarget, args: ImageGenArgs, *, size: str, quality: str,
                         output_format: str, images: list[InputImage], mask: InputImage | None,
                         ctx: ToolContext | None = None, operation_key: str | None = None,
                         image_urls: list[str] | None = None) -> list[bytes]:
    """Historical injection point for the immediate Images API transport."""
    from image.providers.openai_images import generate
    return await generate(target, args, size=size, quality=quality, output_format=output_format,
                          images=images, mask=mask, ctx=ctx, operation_key=operation_key, image_urls=image_urls,
                          decode=_response_images)


def _safe_filename(requested: str | None, asset_id: str, index: int, total: int, ext: str) -> str:
    raw = PurePosixPath(requested or f"generated-{asset_id}").name
    stem = re.sub(r"\.(png|jpe?g|webp)$", "", raw, flags=re.IGNORECASE)
    stem = re.sub(r"[^\w.一-鿿-]", "_", stem).strip("._") or f"generated-{asset_id}"
    if total > 1:
        stem = f"{stem}-{index}"
    return f"{stem[:180]}.{ext}"


async def _store_output(
    ctx: ToolContext,
    oss,
    data: bytes,
    fallback_format: str,
    requested_name: str | None,
    prompt: str,
    mode: str,
    index: int,
    total: int,
    *,
    reserved_asset=None,
) -> StoredImage:
    from datetime import datetime, timezone

    from core.identifier import ascending
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from models.message import FilePart, FileRelation
    from project.workspace import asset_sandbox_path
    from sandbox.assets import _session_project, _use_internal_oss, ensure_cli
    from session.session import save_part

    asset_id = reserved_asset.id if reserved_asset is not None else ascending("asset")
    mime, ext = _detect_output(data, fallback_format)
    name = (
        reserved_asset.name
        if reserved_asset is not None
        else _safe_filename(requested_name, asset_id, index, total, ext)
    )
    key = (
        reserved_asset.oss_key
        if reserved_asset is not None
        else f"assets/{ctx.user_id}/{asset_id}/{name}"
    )
    from assets.watermark import delivery_link, protects_image_delivery
    from image.assets import upload_delivery

    await _assert_image_current(ctx)
    watermark = getattr(reserved_asset, "watermark", None)
    if not watermark and not transient_output(ctx) and await protects_image_delivery(
        ctx.workspace_id, ctx.session_id, entries=("poster", "menu"),
    ):
        watermark = delivery_link(ctx.workspace_id, asset_id, key)
    if reserved_asset is not None:
        from sqlalchemy import update

        async with get_db_session() as db:
            if reserved_asset is not None:
                await _fence_image_write(db, ctx)
            changed = await db.execute(
                update(FileAsset)
                .where(
                    FileAsset.id == asset_id,
                    FileAsset.user_id == ctx.user_id,
                    FileAsset.status == "generating",
                )
                .values(status="uploading", mime=mime, size=len(data), watermark=watermark)
                .execution_options(synchronize_session=False)
            )
            if changed.rowcount != 1:
                raise RuntimeError("image output reservation is no longer writable")
    size = await upload_delivery(oss, key, mime, data, watermark) if watermark else await _upload_bytes(oss, key, mime, data)
    project_id = ctx.project_id

    try:
        async with get_db_session() as db:
            if reserved_asset is not None:
                await _fence_image_write(db, ctx)
            project_id = ctx.project_id or await _session_project(db, ctx.session_id, ctx.user_id)
            if reserved_asset is None:
                asset = FileAsset(
                        id=asset_id,
                        user_id=ctx.user_id,
                        workspace_id=ctx.workspace_id,
                        session_id=ctx.session_id,
                        project_id=project_id or None,
                        name=name,
                        oss_key=key,
                        mime=mime,
                        size=size,
                        status="ready",
                        source="agent",
                        transient=transient_output(ctx),
                        watermark=watermark,
                        created_at=datetime.now(timezone.utc),
                    )
                db.add(asset)
            else:
                from sqlalchemy import update

                changed = await db.execute(
                    update(FileAsset)
                    .where(
                        FileAsset.id == asset_id,
                        FileAsset.user_id == ctx.user_id,
                        FileAsset.status == "uploading",
                    )
                    .values(
                        project_id=project_id or None,
                        mime=mime,
                        size=size,
                        status="ready",
                        transient=transient_output(ctx),
                    )
                    .execution_options(synchronize_session=False)
                )
                if changed.rowcount != 1:
                    raise RuntimeError("image output reservation changed before OSS commit")
            if reserved_asset is not None:
                await db.flush()
                asset = await db.get(FileAsset, asset_id)
            from trajectory.artifacts import capture_result_asset_in_tx
            from trajectory.capture import call_state
            await capture_result_asset_in_tx(db, ctx, asset,
                request_id=call_state(ctx, "image_request_id"))
            await db.commit()
    except Exception:
        if reserved_asset is None:
            try:
                await oss.delete(key)
            except Exception:
                log.warning("failed to clean up an OSS image after database failure", exc_info=True)
        raise

    path = asset_sandbox_path(
        ctx.user_id,
        project_id,
        name,
        asset_id=asset_id,
    )

    materialized = False
    if ctx.sandbox:
        try:
            await ensure_cli(
                ctx.sandbox,
                getattr(ctx.sandbox, "base_url", "") or ctx.session_id,
            )
            get_url = oss.presign_get(
                key,
                expires_sec=600,
                internal=_use_internal_oss(oss),
            )
            pull = await ctx.processes.execute(
                f'PATH="$HOME/.local/bin:$PATH" obx-file get {shlex.quote(get_url)} {shlex.quote(path)}',
                timeout=120,
            )
            materialized = pull.exit_code == 0
            if not materialized:
                log.warning("generated image stayed in OSS but could not reach workspace: %s", pull.stderr[:200])
        except Exception as exc:
            from agent.run_fence import LeaseLostError

            if isinstance(exc, LeaseLostError):
                raise
            log.warning("generated image stayed in OSS but could not reach workspace", exc_info=True)

    if not ctx.message_id:
        # Intermediate reference photos belong to the production, which attaches its final film.
        if ctx.run_fence:
            await ctx.assert_run_current()
        return StoredImage(asset_id, name, mime, size, path, attached=False, materialized=materialized)
    attached = True
    try:
        await save_part(
            FilePart(
                path=path,
                mime_type=mime,
                asset_id=asset_id,
                oss_key=key,
                size=size,
                transient=transient_output(ctx),
                relation=FileRelation(
                    source_part_id=ctx.part_id or None,
                    group_id=f"tool:{ctx.part_id}" if ctx.part_id else asset_id,
                    role="result",
                    kind="generated_image",
                    label="Edited image" if mode == "edit" else "Generated image",
                    caption=prompt[:4000],
                    ordinal=index,
                    metadata={"mode": mode, "variant_count": total},
                ),
                session_id=ctx.session_id,
                message_id=ctx.message_id,
            ),
            is_new=True,
            user_id=ctx.user_id,
            run_fence=ctx.run_fence,
        )
    except Exception as exc:
        from agent.run_fence import RunRevoked
        from agent.run_fence import LeaseLostError
        if isinstance(exc, (RunRevoked, LeaseLostError)):
            raise
        # The durable resource is still valid and visible in the resource
        # centre.  Do not delete paid-for output merely because the chat card
        # could not be pinned; report the distinction to the caller instead.
        attached = False
        log.warning("generated image saved to OSS but could not be attached to chat", exc_info=True)

    return StoredImage(asset_id, name, mime, size, path, attached, materialized)


def _fingerprint(
    *,
    op: str,
    model: str,
    prompt: str,
    size: str,
    quality: str,
    output_format: str,
    background: str | None,
    output_compression: int | None,
    n: int,
    source_digests: list[str],
    mask_digest: str | None,
) -> str:
    """Content identity of one image request.

    Sources are hashed by BYTES (already in memory from _load_inputs), not by
    URL or asset id — a re-signed URL of the same image must still hit, and a
    different image behind the same name must never hit.
    """
    import hashlib
    import json

    payload = {
        "op": op,
        "model": model,
        "prompt": prompt,
        "size": size,
        "quality": quality,
        "output_format": output_format,
        "background": background,
        "output_compression": output_compression,
        "n": n,
        "source_digests": source_digests,
        "mask_digest": mask_digest,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _image_operation_key(ctx: ToolContext, fingerprint: str) -> str:
    import hashlib

    # Tool-call identity is stable across recovery of the same call. Run
    # generation is deliberately excluded so lease takeover does not create a
    # second paid identity.
    call_identity = str(ctx.part_id or f"{ctx.user_id}:{fingerprint}")
    raw = (
        f"image_gen:v1\x1f{ctx.user_id}\x1f{ctx.session_id}"
        f"\x1f{call_identity}\x1f{fingerprint}"
    )
    return "openbox-image-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


async def _assert_image_current(ctx: ToolContext) -> None:
    guard = getattr(ctx, "assert_run_current", None)
    if callable(guard):
        await guard()


async def _reserve_image_outputs(
    ctx: ToolContext,
    *,
    operation_key: str,
    requested_name: str | None,
    output_format: str,
    count: int,
    allow_extend: bool = False,
) -> tuple[list[Any], bool]:
    """Reserve deterministic asset/OSS identities before the paid POST."""
    from datetime import datetime, timezone

    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from sandbox.assets import _session_project

    ext = "jpg" if output_format == "jpeg" else output_format
    mime = "image/jpeg" if output_format == "jpeg" else f"image/{output_format}"
    ids = [_reserved_image_id(operation_key, index) for index in range(1, count + 1)]
    now = datetime.now(timezone.utc)
    created = False
    try:
        async with get_db_session() as db:
            await _fence_image_write(db, ctx)
            existing = list(
                (
                    await db.execute(
                        select(FileAsset).where(
                            FileAsset.id.in_(ids),
                            FileAsset.user_id == ctx.user_id,
                        )
                    )
                ).scalars()
            )
            if existing:
                if len(existing) != count and not allow_extend:
                    raise RuntimeError("image operation reservation is incomplete")
                by_id = {row.id: row for row in existing}
                if len(existing) == count:
                    return [by_id[asset_id] for asset_id in ids], False
            else:
                by_id = {}
            project_id = ctx.project_id or await _session_project(
                db, ctx.session_id, ctx.user_id
            )
            rows = []
            for index, asset_id in enumerate(ids, start=1):
                if asset_id in by_id:
                    rows.append(by_id[asset_id])
                    continue
                name = _safe_filename(
                    requested_name,
                    asset_id,
                    index,
                    count,
                    ext,
                )
                row = FileAsset(
                    id=asset_id,
                    user_id=ctx.user_id,
                    workspace_id=ctx.workspace_id,
                    session_id=ctx.session_id,
                    project_id=project_id or None,
                    name=name,
                    oss_key=f"assets/{ctx.user_id}/{asset_id}/{name}",
                    mime=mime,
                    size=0,
                    status="pending",
                    source="agent",
                    transient=transient_output(ctx),
                    created_at=now,
                )
                db.add(row)
                rows.append(row)
            await db.flush()
            created = True
            return rows, created
    except IntegrityError:
        async with get_db_session() as db:
            rows = list(
                (
                    await db.execute(
                        select(FileAsset).where(
                            FileAsset.id.in_(ids),
                            FileAsset.user_id == ctx.user_id,
                        )
                    )
                ).scalars()
            )
            by_id = {row.id: row for row in rows}
            if len(by_id) != count:
                raise RuntimeError("image operation reservation raced incompletely")
            return [by_id[asset_id] for asset_id in ids], False


async def _find_reusable_image(fingerprint: str):
    """Newest cached generation with a live, ready asset — any user."""
    from sqlalchemy import select

    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.image_gen_cache import ImageGenCache

    async with get_db_session() as db:
        row = (
            await db.execute(
                select(ImageGenCache, FileAsset)
                .join(FileAsset, FileAsset.id == ImageGenCache.asset_id)
                .where(
                    ImageGenCache.fingerprint == fingerprint,
                    FileAsset.status == "ready",
                    FileAsset.is_deleted.is_(False),
                )
                .order_by(ImageGenCache.created_at.desc())
                .limit(1)
            )
        ).first()
    return (row[0], row[1]) if row else None


async def _store_reused(
    ctx: ToolContext,
    oss,
    cached_asset,
    requested_name: str | None,
    prompt: str,
    mode: str,
) -> StoredImage | None:
    """Fulfil a request by OSS server-side copy of a cached identical output.

    The caller gets their own FileAsset row and OSS key; None means the copy
    failed and the caller should fall through to a normal paid generation.
    """
    from datetime import datetime, timezone

    from core.identifier import ascending
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from models.message import FilePart, FileRelation
    from project.workspace import asset_sandbox_path
    from sandbox.assets import _session_project, _use_internal_oss, ensure_cli
    from session.session import save_part

    asset_id = ascending("asset")
    from assets.watermark import protects_image_delivery

    source_watermark = getattr(cached_asset, "watermark", None)
    if source_watermark or not transient_output(ctx) and await protects_image_delivery(
        ctx.workspace_id, ctx.session_id, entries=("poster", "menu"),
    ):
        source_key = source_watermark["original_key"] if source_watermark else cached_asset.oss_key
        try:
            data = await oss.get_object(source_key)
        except Exception:
            return None
        return await _store_output(
            ctx, oss, data, cached_asset.mime.split("/")[-1], requested_name, prompt, mode, 1, 1,
        )

    ext = cached_asset.name.rsplit(".", 1)[-1] if "." in cached_asset.name else "png"
    name = _safe_filename(requested_name, asset_id, 1, 1, ext)
    key = f"assets/{ctx.user_id}/{asset_id}/{name}"
    await _assert_image_current(ctx)
    try:
        source_head = await oss.head(cached_asset.oss_key)
    except Exception:
        source_head = None
    try:
        head = await oss.copy(cached_asset.oss_key, key)
    except Exception:
        # COPY may have committed even when its response was lost.
        try:
            head = await oss.head(key)
        except Exception:
            head = None
    expected_size = int(
        (source_head or {}).get("size") or getattr(cached_asset, "size", 0) or 0
    )
    actual_size = int((head or {}).get("size") or 0)
    if (
        not head
        or actual_size <= 0
        or (expected_size > 0 and actual_size != expected_size)
    ):
        return None
    source_etag = str((source_head or {}).get("etag") or "").strip('"').casefold()
    dest_etag = str(head.get("etag") or "").strip('"').casefold()
    if source_etag and dest_etag and source_etag != dest_etag:
        return None
    await _assert_image_current(ctx)
    size = head["size"]
    mime = cached_asset.mime
    from trajectory.artifacts import capture_result_asset_in_tx

    async with get_db_session() as db:
        await _fence_image_write(db, ctx)
        project_id = ctx.project_id or await _session_project(db, ctx.session_id, ctx.user_id)
        asset = FileAsset(
                id=asset_id,
                user_id=ctx.user_id,
                workspace_id=ctx.workspace_id,
                session_id=ctx.session_id,
                project_id=project_id or None,
                name=name,
                oss_key=key,
                mime=mime,
                size=size,
                status="ready",
                source="agent",
                transient=transient_output(ctx),
                created_at=datetime.now(timezone.utc),
        )
        db.add(asset)
        await capture_result_asset_in_tx(db, ctx, asset)
        await db.commit()

    path = asset_sandbox_path(
        ctx.user_id,
        project_id,
        name,
        asset_id=asset_id,
    )
    materialized = False
    if ctx.sandbox:
        try:
            await ensure_cli(ctx.sandbox, getattr(ctx.sandbox, "base_url", "") or ctx.session_id)
            get_url = oss.presign_get(key, expires_sec=600, internal=_use_internal_oss(oss))
            pull = await ctx.processes.execute(
                f'PATH="$HOME/.local/bin:$PATH" obx-file get {shlex.quote(get_url)} {shlex.quote(path)}',
                timeout=120,
            )
            materialized = pull.exit_code == 0
        except Exception as exc:
            from agent.run_fence import LeaseLostError

            if isinstance(exc, LeaseLostError):
                raise
            log.warning("reused image stayed in OSS but could not reach workspace", exc_info=True)

    if not ctx.message_id:
        if ctx.run_fence:
            await ctx.assert_run_current()
        return StoredImage(asset_id, name, mime, size, path, attached=False, materialized=materialized)
    attached = True
    try:
        await save_part(
            FilePart(
                path=path,
                mime_type=mime,
                asset_id=asset_id,
                oss_key=key,
                size=size,
                transient=transient_output(ctx),
                relation=FileRelation(
                    source_part_id=ctx.part_id or None,
                    group_id=f"tool:{ctx.part_id}" if ctx.part_id else asset_id,
                    role="result",
                    kind="generated_image",
                    label="Edited image" if mode == "edit" else "Generated image",
                    caption=prompt[:4000],
                    ordinal=1,
                    metadata={"mode": mode, "variant_count": 1, "reused": True},
                ),
                session_id=ctx.session_id,
                message_id=ctx.message_id,
            ),
            is_new=True,
            user_id=ctx.user_id,
            run_fence=ctx.run_fence,
        )
    except Exception as exc:
        from agent.run_fence import RunRevoked
        from agent.run_fence import LeaseLostError
        if isinstance(exc, (RunRevoked, LeaseLostError)):
            raise
        attached = False
        log.warning("reused image saved to OSS but could not be attached to chat", exc_info=True)

    return StoredImage(asset_id, name, mime, size, path, attached, materialized)


async def _record_cache(
    fingerprint: str, op: str, model: str, request_data: dict, stored: list[StoredImage], ctx: ToolContext
) -> None:
    """Best-effort: a cache-write failure must never fail a paid generation."""
    from datetime import datetime, timezone

    from core.identifier import ascending
    from db.base import get_db_session
    from db.models.image_gen_cache import ImageGenCache

    try:
        async with get_db_session() as db:
            for item in stored:
                db.add(
                    ImageGenCache(
                        id=ascending("imgc"),
                        user_id=ctx.user_id,
                        fingerprint=fingerprint,
                        op=op,
                        model=model,
                        request_data=request_data,
                        asset_id=item.asset_id,
                        created_at=datetime.now(timezone.utc),
                    )
                )
    except Exception as exc:
        log.debug("image_gen cache insert failed: %s", exc)


def _public_error(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    message = getattr(exc, "message", None) or str(exc) or exc.__class__.__name__
    prefix = f"HTTP {status}: " if status else ""
    return (prefix + message).strip()[:800]


#: kind -> (user-facing reason, what the agent should do next)
_REJECTIONS = {
    "invalid_request": ("参数不支持", "Correct the parameters named in the provider message "
                        "and call image_gen again; a corrected retry is safe."),
    "content_policy": ("内容审核未通过", "Revise the prompt or input images, then call image_gen again."),
    "permission": ("权限或额度问题", "Do not retry unchanged; tell the person the image service "
                   "refused this account or model and an administrator must check it."),
    "quota": ("权限或额度问题（额度不足）", "Do not retry; tell the person the image service "
              "account is out of quota or balance."),
    "not_found": ("模型或接口不可用", "Do not retry unchanged; tell the person the configured "
                  "image model or endpoint is unavailable."),
    "rate_limit": ("频率限制，稍后再试", "Wait about 30 seconds before at most one retry; if it "
                   "repeats, tell the person to try again later."),
    "not_sent": ("请求未发出", "The request never reached the provider; one retry is safe."),
    "rejected": ("服务商拒绝了请求", "Do not retry unchanged; report the reason to the person."),
}


async def _record_image_rejection(effect_claim, reservations: list[Any],
                                  failure: _ProviderFailure, *,
                                  code: str = "image_provider_rejected") -> None:
    """Persist a proven refusal or failed task: the projection, then the ledger.

    The projection is written without the run fence, so even a worker that
    lost its fence leaves evidence the reconciler can settle as failed.
    """
    error = {"code": code, "kind": failure.kind, "http_status": failure.status}
    await _set_reserved_image_status(reservations, "rejected", ctx=None, expected={"generating"})
    if effect_claim is None:
        return
    from agent.effect_ledger import (
        EffectLeaseLostError,
        record_effect_outcome_unknown,
        settle_effect,
    )

    try:
        await settle_effect(effect_claim, state="failed", error=error,
                            evidence={"provider_accepted": False})
        return
    except Exception:
        log.warning("image rejection could not settle its effect directly", exc_info=True)
    try:
        # Close the claim; reconciliation reads the rejected projection.
        await record_effect_outcome_unknown(effect_claim, error=error)
    except EffectLeaseLostError:
        pass


def _rejected_result(mode: str, failure: _ProviderFailure, *, operation_key: str,
                     asset_ids: list[str], notes: list[str]) -> ToolResult:
    label, next_step = _REJECTIONS[failure.kind]
    answer = f"HTTP {failure.status}" if failure.status else "no provider response"
    lines = [
        f"The image provider refused this {mode} request: 未受理，不扣费 "
        "(not accepted, nothing charged).",
        f"reason={label} ({answer})",
        *([f"provider_message={failure.detail}"] if failure.detail else []),
        f"next_step={next_step}",
        *notes,
    ]
    return ToolResult(
        title=f"Image {mode} rejected: {label}",
        output="\n".join(lines),
        metadata={
            "error": True,
            "failure_code": "image_provider_rejected",
            "rejection_kind": failure.kind,
            "provider_status": failure.status,
            "operation_key": operation_key,
            "asset_ids": asset_ids,
            "provider_accepted": False,
            "charged": False,
            "retryable": failure.retryable,
            "outcome_unknown": False,
            "manual_review": False,
        },
    )


async def _models(ctx: ToolContext, scope: str, channel: str | None) -> ToolResult:
    from core.config import get_config
    from image.preferences import DEFAULT_PROVIDER, available_channels

    chosen = channel or DEFAULT_PROVIDER
    channels = [chosen]
    if scope == "available":
        channels.extend(row["id"] for row in available_channels(get_config()) if row["available"] and row["id"] != chosen)
    models = []
    for name in channels:
        try:
            target, settings = _configured_target() if name == "default" else _configured_target(name)
        except RuntimeError:
            if name == chosen:
                models.append({"channel": name, "available": False})
            continue
        models.append({"channel": name, "model": target.model, "available": True,
                       "capabilities": adapter_for(target).capabilities(target.model),
                       "defaults": {"size": settings.default_size, "quality": settings.default_quality,
                                    "output_format": settings.output_format}})
    inventory = {"selected_channel": chosen, "models": models}
    return ToolResult(title="Image models", output=json.dumps(inventory, ensure_ascii=False), metadata=inventory)


async def _execute(args: ImageGenArgs, ctx: ToolContext, channel: str | None = None) -> ToolResult:
    from core.oss import OssNotConfigured, get_oss

    if args.action == "generate":
        from trajectory.capture import set_call_state
        set_call_state(ctx, "image_request_id", None)
        set_call_state(ctx, "image_capture", None)

    try:
        from image.preferences import DEFAULT_PROVIDER
        channel = channel or DEFAULT_PROVIDER
        target, settings = _configured_target() if channel == "default" else _configured_target(channel)
    except Exception as exc:
        return ToolResult(title="image_gen is not configured", output=_public_error(exc))

    if args.expected_model is not None and target.model != args.expected_model:
        return ToolResult(title="Image model selection changed",
                          output=f"The selected model is now {target.model}. Read action=models before continuing.",
                          metadata={"error": True, "failure_code": "image_model_changed", "model": target.model})
    requested_size = args.size or settings.default_size
    size, size_note = _align_size(target.model, requested_size)
    notes = [f"Note: {size_note}."] if size_note else []
    quality = args.quality or settings.default_quality
    output_format = args.output_format or settings.output_format
    try:
        adapter_type = adapter_for(target)
        adapter = adapter_type(target, args, size=size, quality=quality, output_format=output_format)
        error = adapter.check()
    except UnsupportedRequest as exc:
        return ToolResult(title="Image request not supported", output=str(exc),
                          metadata={"error": True, "failure_code": "image_request_unsupported"})
    if error:
        if size_note:
            error = f"{error} (requested {requested_size}, aligned to {size})"
        return ToolResult(title="Invalid image size", output=error)
    if quality not in _GPT_IMAGE_2_QUALITIES:
        return ToolResult(title="Invalid image quality", output="quality must be low, medium, high, or auto")
    if output_format not in _OUTPUT_FORMATS:
        return ToolResult(title="Invalid output format", output="output_format must be png, jpeg, or webp")
    if args.background == "transparent" and output_format == "jpeg":
        return ToolResult(title="Invalid transparent output", output="Use png or webp for transparent output")
    if ctx.abort.is_set():
        return ToolResult(title="Image generation cancelled", output="Cancelled before contacting the image provider.")

    try:
        oss = get_oss() if args.action == "generate" or args.input_images else None
    except OssNotConfigured as exc:
        return ToolResult(
            title="image_gen unavailable",
            output=f"Generated images require OSS so chat and the resource centre can display them: {exc}",
        )

    mode = "edit" if args.input_images else "generate"
    source = "RunningHub" if target.channel == "runninghub" else "The image provider"
    try:
        if args.input_images:
            await ctx.update_output("Loading source images from OSS…")
        images, mask = await _load_inputs(args.input_images, args.mask_image, ctx, oss) if oss is not None else ([], None)
        import hashlib as _hashlib

        try:
            request = adapter.prepare(images, mask, oss, send_images=_call_provider, download=_download_generated_url)
        except UnsupportedRequest as exc:
            return ToolResult(title="Image request not supported", output=str(exc),
                              metadata={"error": True, "failure_code": "image_request_unsupported"})
        size, quality = request.size, request.quality
        if request.note:
            notes.append(f"Note: {request.note}.")
        if args.action == "validate":
            checked = {"valid": True, "model": target.model, "channel": channel, "size": size,
                       "provider_options": request.provider_options, "variants": args.n, "input_count": len(images), "notes": notes}
            if request.tier:
                checked["tier"] = request.tier
            return ToolResult(title="Image request validated", output=json.dumps(checked, ensure_ascii=False), metadata=checked)
        fingerprint = _fingerprint(
            op=mode,
            model=target.model,
            prompt=args.prompt,
            size=size,
            quality=quality,
            output_format=output_format,
            background=args.background,
            output_compression=args.output_compression,
            n=args.n,
            source_digests=[_hashlib.sha256(img.data).hexdigest() for img in images],
            mask_digest=_hashlib.sha256(mask.data).hexdigest() if mask else None,
        )
        if ctx.run_fence is not None:
            prior = await previous_image_receipt(ctx, args, fingerprint=fingerprint, provider=target.provider,
                                               route=request.effect_context)
            if prior is not None:
                return prior
        generation_record = {"prompt": args.prompt, "input_asset_ids": [image.asset_id for image in images],
                             "size": size, "quality": quality, "output_format": output_format}
        if mask:
            generation_record["mask_asset_id"] = mask.asset_id
        if getattr(settings, "dedupe", False) and args.n == 1:
            cached = await _find_reusable_image(fingerprint)
            if cached:
                reused = await _store_reused(
                    ctx, oss, cached[1], args.filename, args.prompt, mode
                )
                if reused:
                    await _record_cache(fingerprint, mode, target.model, generation_record, [reused], ctx)
                    verb = "Edited" if mode == "edit" else "Generated"
                    return ToolResult(
                        title=f"{verb} 1 image (reused identical result)",
                        output="\n".join([
                            f"An identical earlier {mode} result was reused without a new provider call.",
                            f"- asset_id={reused.asset_id}; name={reused.name}; path={reused.path}; "
                            f"{reused.mime}; {reused.size} bytes",
                            *notes,
                            "Use the asset_id (preferred) or displayed path as input_images for a follow-up edit.",
                        ]),
                        metadata={
                            "mode": mode,
                            "model": target.model,
                            "asset_id": reused.asset_id,
                            "asset_ids": [reused.asset_id],
                            "names": [reused.name],
                            "size": size,
                            "requested_size": requested_size,
                            "quality": quality,
                            "reused": True,
                        },
                    )
        operation_key = _image_operation_key(ctx, fingerprint)
        billing_key = f"image:{ctx.part_id or _reserved_image_id(operation_key, 1)}"
        ctx._image_notification_key = operation_key
        effect_prepared = None
        effect_claim = None
        if ctx.run_fence is not None:
            # The generic ledger is the provider send authority.  FileAsset
            # reservations remain the product projection, but can no longer
            # be mistaken for evidence that a paid request was or was not
            # accepted by the provider.
            from agent.effect_ledger import EffectRunFence, prepare_effect

            effect_prepared = await prepare_effect(
                EffectRunFence.from_tool_context(ctx),
                adapter="image_gen",
                provider=target.provider,
                operation=mode,
                logical_key=operation_key,
                request_digest=fingerprint,
                project_id=ctx.project_id or None,
                idempotency_key=operation_key,
                safe_context={
                    "asset_ids": [
                        _reserved_image_id(operation_key, index)
                        for index in range(1, args.n + 1)
                    ],
                    "mode": mode,
                    "model": target.model,
                    "output_count": args.n,
                    "billing_key": billing_key,
                    # Reconciliation settles the reservation under the same price tier.
                    **({"billing_tier": request.tier} if request.tier is not None else {}),
                    "output_format": output_format,
                    **request.effect_context,
                },
            )
        reservations, created = await _reserve_image_outputs(
            ctx,
            operation_key=operation_key,
            requested_name=args.filename,
            output_format=output_format,
            count=args.n,
        )
        if effect_prepared is not None:
            receipt = effect_prepared.snapshot.provider_receipt or {}
            received_count = receipt.get("output_count")
            received_ids = receipt.get("asset_ids")
            if (isinstance(received_count, int) and 0 < received_count <= 16
                    and received_ids == [_reserved_image_id(operation_key, i) for i in range(1, received_count + 1)]):
                reservations, _ = await _reserve_image_outputs(
                    ctx, operation_key=operation_key, requested_name=args.filename,
                    output_format=output_format, count=received_count, allow_extend=True,
                )
        stored: list[StoredImage] = []
        provider_called = False
        task_receipt: dict[str, Any] = {}
        should_generate = created
        if effect_prepared is not None and effect_prepared.snapshot.state != "prepared":
            # ``succeeded`` is allowed to fall through to the ready-reservation
            # projection below. Every other post-send state is reconcile-only;
            # a stable FileAsset row must never reopen provider dispatch.
            should_generate = False
        if not created:
            if all(row.status == "ready" and row.size > 0 for row in reservations):
                from project.workspace import asset_sandbox_path

                stored = [
                    StoredImage(
                        row.id,
                        row.name,
                        row.mime,
                        row.size,
                        asset_sandbox_path(
                            row.user_id,
                            row.project_id,
                            row.name,
                            asset_id=row.id,
                        ),
                        attached=False,
                        materialized=False,
                    )
                    for row in reservations
                ]
            elif (
                all(row.status == "pending" for row in reservations)
                and (
                    effect_prepared is None
                    or effect_prepared.snapshot.state == "prepared"
                )
            ):
                # A prior generation lost its lease at the explicit pre-send
                # guard. No provider call occurred, so the stable reservation
                # is safe for exactly one caller to claim below.
                should_generate = True
            elif all(row.status == "rejected" for row in reservations):
                # A replay of a call the provider provably refused: nothing
                # was accepted or charged, so this is not an unknown outcome.
                rejection_kind = None
                if effect_prepared is not None:
                    from db.base import get_db_session
                    from db.models.external_effect import ExternalEffect
                    async with get_db_session() as db:
                        effect = await db.get(ExternalEffect, effect_prepared.snapshot.effect_id)
                        if effect:
                            rejection_kind = (effect.last_error or {}).get("kind")
                return ToolResult(
                    title=f"Image {mode} was already rejected",
                    output=(
                        "The provider already refused this exact image request: 未受理，不扣费 "
                        "(not accepted, nothing charged). Adjust the request before calling "
                        "image_gen again."
                    ),
                    metadata={
                        "error": True,
                        "failure_code": "image_provider_rejected",
                        "rejection_kind": rejection_kind,
                        "operation_key": operation_key,
                        "asset_ids": [row.id for row in reservations],
                        "provider_accepted": False,
                        "charged": False,
                        "outcome_unknown": False,
                        "manual_review": False,
                    },
                )
            elif (
                effect_prepared is not None
                and effect_prepared.snapshot.provider_handle
                and effect_prepared.snapshot.state in {"accepted", "outcome_unknown"}
            ):
                # A replay of an accepted image task that is still being
                # finished: reconciliation owns it through its taskId.
                return pending_image_result(
                    mode, effect_prepared.snapshot.provider_handle, "it is still being finished", source=source,
                    operation_key=operation_key, asset_ids=[row.id for row in reservations], notes=notes,
                )
            else:
                states = sorted({str(row.status) for row in reservations})
                return ToolResult(
                    title="Image operation needs operator review",
                    output=(
                        "This exact image operation already crossed its durable send boundary "
                        "without a complete local result. It will not be submitted again automatically."
                    ),
                    metadata={
                        "error": True,
                        "failure_code": "image_outcome_unknown",
                        "operation_key": operation_key,
                        "asset_ids": [row.id for row in reservations],
                        "states": states,
                        "outcome_unknown": True,
                        "manual_review": True,
                        "do_not_retry": True,
                    },
                )
        if not should_generate and not stored:
            return ToolResult(
                title="Image operation needs reconciliation",
                output=(
                    "This exact image effect is already beyond its durable send boundary, "
                    "but no complete ready asset projection is available. It will not be "
                    "submitted again automatically."
                ),
                metadata={
                    "error": True,
                    "failure_code": "image_effect_reconciliation_required",
                    "operation_key": operation_key,
                    "asset_ids": [row.id for row in reservations],
                    "effect_state": (
                        effect_prepared.snapshot.state
                        if effect_prepared is not None
                        else None
                    ),
                    "manual_review": True,
                    "do_not_retry": True,
                },
            )
        if should_generate:
            if effect_prepared is not None:
                from agent.effect_ledger import claim_effect_for_dispatch

                effect_claim = await claim_effect_for_dispatch(
                    effect_prepared.snapshot.effect_id,
                    EffectRunFence.from_tool_context(ctx),
                )
            claimed = await _set_reserved_image_status(
                reservations,
                "generating",
                ctx=ctx,
                expected={"pending"},
            )
            if not claimed:
                raise RuntimeError("image operation send reservation was lost")
            await ctx.update_output(
                "Editing image with the configured provider…"
                if images
                else "Generating image with the configured provider…"
            )
            admitted = False
            try:
                await _assert_image_current(ctx)
                async def submit_and_collect():
                    result = await request.submit(ctx, operation_key)
                    if isinstance(result, SubmittedImages):
                        # Keep the handle locally even if the durable receipt write loses its fence.
                        task_receipt.update(result.receipt)
                        if effect_claim is not None:
                            from agent.effect_ledger import record_effect_accepted
                            await record_effect_accepted(effect_claim, provider_handle=result.handle, receipt=result.receipt)
                        return await result.collect()
                    return result

                from functools import partial
                from agent.effect_ledger import assert_effect_dispatchable, mark_effect_submitting_locked
                from billing import image_charges
                from billing.service import BillingError
                from billing.credit_cap import CreditCapExceeded

                try:
                    await image_charges.reserve(ctx, billing_key,
                        [row.id for row in reservations], target.model, request.tier,
                        mark_submitting=partial(mark_effect_submitting_locked, claim=effect_claim) if effect_claim else None)
                except (BillingError, CreditCapExceeded) as exc:
                    if effect_claim:
                        from agent.effect_ledger import abandon_effect_before_dispatch
                        await abandon_effect_before_dispatch(effect_claim, reason=exc.code)
                    await _set_reserved_image_status(reservations, "pending", ctx=ctx, expected={"generating"})
                    return ToolResult(title="Image generation refused", output=str(exc),
                                      metadata={"error": True, "failure_code": exc.code, "budget_stop": True,
                                                "execution_outcome": "not_started"})
                admitted = True
                if effect_claim is not None:
                    await assert_effect_dispatchable(effect_claim)
                provider_called = True
                if effect_claim is not None:
                    from agent.effect_ledger import (
                        run_with_effect_claim_heartbeat,
                    )

                    payloads = await run_with_effect_claim_heartbeat(
                        effect_claim,
                        submit_and_collect(),
                    )
                else:
                    payloads = await submit_and_collect()
                await _assert_image_current(ctx)
            except Exception as exc:
                from agent.run_fence import LeaseLostError
                from agent.run_fence import RunRevoked

                asset_ids = [row.id for row in reservations]
                if admitted and not provider_called:
                    # This worker owns the committed send boundary but never entered
                    # the provider request; no later worker can post the same effect.
                    failure = _ProviderFailure(True, "not_sent", None, "", "Dispatch stopped before provider I/O")
                    await _record_image_rejection(effect_claim, reservations, failure, code="image_not_dispatched")
                    if isinstance(exc, (LeaseLostError, RunRevoked)):
                        raise
                    return _rejected_result(mode, failure, operation_key=operation_key, asset_ids=asset_ids, notes=notes)
                if isinstance(exc, ImageTaskPending):
                    # Accepted and still running (or not yet downloadable):
                    # release the claim with the taskId so reconciliation can
                    # finish it. Reservations stay "generating".
                    if effect_claim is not None:
                        from agent.effect_ledger import (
                            EffectLeaseLostError,
                            record_effect_outcome_unknown,
                        )

                        try:
                            await record_effect_outcome_unknown(
                                effect_claim, error={"code": "image_task_pending"},
                                provider_handle=exc.task_id,
                            )
                        except EffectLeaseLostError:
                            pass
                    log.warning("Image provider task pending task_id=%s reason=%s", exc.task_id, exc.reason)
                    return pending_image_result(mode, exc.task_id, exc.reason, source=source,
                                                      operation_key=operation_key,
                                                      asset_ids=asset_ids, notes=notes)
                if isinstance(exc, ImageTaskFailed):
                    # The accepted task ended in failure: final, no image.
                    await _record_image_rejection(
                        effect_claim, reservations,
                        _ProviderFailure(True, "rejected", None, "", exc.message), code="image_task_failed",
                    )
                    return ToolResult(
                        title=f"Image {mode} failed",
                        output="\n".join([
                            f"{source} ran this {mode} task (provider_task_id={exc.task_id}) but it failed: "
                            f"{exc.message}.",
                            "No image was produced and nothing was charged to the person's credits; "
                            "a corrected retry is allowed.",
                            *notes,
                        ]),
                        metadata={"error": True, "failure_code": "image_task_failed",
                                  "provider_task_id": exc.task_id, "operation_key": operation_key,
                                  "asset_ids": asset_ids, "retryable": True,
                                  "outcome_unknown": False, "manual_review": False},
                    )
                failure = (
                    _classify_provider_failure(exc)
                    if provider_called
                    else _ProviderFailure(False, "unknown", None, "",
                                          f"{type(exc).__name__} at the send boundary")
                )
                if failure.definite:
                    # The provider refused, or the request never left: nothing
                    # was accepted or charged, so a corrected retry is safe.
                    await _record_image_rejection(effect_claim, reservations, failure)
                    log.warning(
                        "image provider refused %s: kind=%s status=%s type=%s message=%s",
                        mode, failure.kind, failure.status, type(exc).__name__,
                        failure.detail or "-",
                    )
                    if isinstance(exc, (LeaseLostError, RunRevoked)):
                        raise
                    return _rejected_result(
                        mode, failure, operation_key=operation_key,
                        asset_ids=[row.id for row in reservations], notes=notes,
                    )
                if effect_claim is not None and provider_called:
                    from agent.effect_ledger import (
                        EffectLeaseLostError,
                        record_effect_outcome_unknown,
                    )

                    try:
                        await record_effect_outcome_unknown(
                            effect_claim,
                            error={
                                "code": "image_provider_response_unknown",
                                "error_type": type(exc).__name__,
                                "http_status": failure.status,
                            },
                        )
                    except EffectLeaseLostError:
                        # A takeover owns the durable classification now.  The
                        # old worker must not repair over the new claim.
                        pass
                elif effect_claim is not None:
                    from agent.effect_ledger import (
                        EffectLeaseLostError,
                        abandon_effect_before_dispatch,
                    )

                    try:
                        await abandon_effect_before_dispatch(
                            effect_claim,
                            reason=f"pre_send_{type(exc).__name__}",
                        )
                    except EffectLeaseLostError:
                        # If ``submitting`` actually committed before an
                        # unknown database result, only reconciliation may
                        # classify it. Never force it back to prepared.
                        pass

                # A lease check that fails before entering the provider SDK is
                # a proven pre-send failure, so the stable reservation may be
                # returned to pending. Once the call begins, any exception is
                # ambiguous and paid resubmission remains disabled.
                next_status = (
                    "pending"
                    if isinstance(exc, (LeaseLostError, RunRevoked)) and not provider_called
                    else "outcome_unknown"
                )
                await _set_reserved_image_status(
                    reservations,
                    next_status,
                    ctx=None,
                    expected={"generating"},
                )
                if isinstance(exc, (LeaseLostError, RunRevoked)):
                    raise
                task_id = task_receipt.get("task_id")
                log.warning(
                    "image provider outcome unknown: mode=%s status=%s type=%s reason=%s "
                    "task_id=%s message=%s", mode, failure.status, type(exc).__name__,
                    failure.reason, task_id or "-", failure.detail or "-",
                )
                return ToolResult(
                    title=f"Image {mode} outcome unknown",
                    output="\n".join([
                        "The image provider request may have been accepted, but no durable provider "
                        "receipt is available. Automatic paid resubmission is disabled.",
                        f"reason={failure.reason}",
                        *([f"provider_task_id={task_id}"] if task_id else []),
                        *([f"provider_message={failure.detail}"] if failure.detail else []),
                        "next_step=Tell the person the outcome is uncertain; do not resubmit this "
                        "request unless they explicitly ask.",
                        *notes,
                    ]),
                    metadata={
                        "error": True,
                        "failure_code": "image_provider_outcome_unknown",
                        "operation_key": operation_key,
                        "asset_ids": [row.id for row in reservations],
                        "provider_status": failure.status,
                        "provider_task_id": task_id,
                        "outcome_unknown": True,
                        "manual_review": True,
                        "do_not_retry": True,
                    },
                )
            if len(payloads) > len(reservations):
                reservations, _ = await _reserve_image_outputs(
                    ctx, operation_key=operation_key, requested_name=args.filename,
                    output_format=output_format, count=len(payloads), allow_extend=True,
                )
                await _set_reserved_image_status(reservations, "generating", ctx=ctx, expected={"pending"})
            if len(payloads) < len(reservations):
                await _set_reserved_image_status(reservations[len(payloads):], "rejected", ctx=None,
                                                  expected={"generating"})
                reservations = reservations[:len(payloads)]
            if not payloads:
                if effect_claim is not None:
                    from agent.effect_ledger import settle_effect
                    await settle_effect(effect_claim, state="failed", error={"code": "image_provider_response_incomplete"})
                return ToolResult(title="Image provider returned no images", output="No images were returned or charged. No automatic paid retry was attempted.",
                                  metadata={"error": True, "failure_code": "image_provider_response_incomplete", "do_not_retry": True})
            if effect_claim is not None and not task_receipt:
                # An asynchronous adapter records its task handle at submit time.
                import hashlib as _receipt_hashlib

                from agent.effect_ledger import (
                    EffectLeaseLostError,
                    record_effect_accepted,
                )

                try:
                    await record_effect_accepted(
                        effect_claim,
                        provider_handle=None,
                        receipt={
                            "asset_ids": [row.id for row in reservations],
                            "output_count": len(payloads),
                            "output_sha256": [
                                _receipt_hashlib.sha256(payload).hexdigest()
                                for payload in payloads
                            ],
                        },
                    )
                except EffectLeaseLostError:
                    await _set_reserved_image_status(
                        reservations,
                        "outcome_unknown",
                        ctx=None,
                        expected={"generating"},
                    )
                    return ToolResult(
                        title=f"Image {mode} receipt needs reconciliation",
                        output=(
                            "The provider returned image bytes, but this worker no longer owns "
                            "the durable effect receipt. Automatic paid resubmission is disabled."
                        ),
                        metadata={
                            "error": True,
                            "failure_code": "image_receipt_fenced_out",
                            "operation_key": operation_key,
                            "asset_ids": [row.id for row in reservations],
                            "outcome_unknown": True,
                            "manual_review": True,
                            "do_not_retry": True,
                        },
                    )
            await ctx.update_output("Uploading generated image to OSS…")
            try:
                for index, (payload, reservation) in enumerate(
                    zip(payloads, reservations, strict=True), start=1
                ):
                    if effect_claim is not None:
                        from agent.effect_ledger import (
                            renew_effect_claim,
                            run_with_effect_claim_heartbeat,
                        )

                        effect_claim = await renew_effect_claim(effect_claim)
                    store_operation = _store_output(
                        ctx,
                        oss,
                        payload,
                        output_format,
                        args.filename,
                        args.prompt,
                        mode,
                        index,
                        len(payloads),
                        reserved_asset=reservation,
                    )
                    async with asyncio.timeout(240):
                        if effect_claim is not None:
                            stored_image = await run_with_effect_claim_heartbeat(
                                effect_claim,
                                store_operation,
                            )
                        else:
                            stored_image = await store_operation
                    stored.append(stored_image)
                if effect_claim is not None:
                    from agent.effect_ledger import settle_effect

                    effect_claim = await renew_effect_claim(effect_claim)
                    await settle_effect(
                        effect_claim,
                        state="failed" if len(stored) < args.n else "succeeded",
                        error={"code": "image_provider_response_incomplete"} if len(stored) < args.n else None,
                        projection={
                            "asset_ids": [item.asset_id for item in stored],
                            "output_count": len(stored),
                        },
                        evidence={"projection": "file_assets_ready"},
                    )
            except Exception as exc:
                if effect_claim is not None:
                    from agent.effect_ledger import EffectLeaseLostError, record_effect_outcome_unknown
                    try:
                        await record_effect_outcome_unknown(effect_claim, error={"code": "image_delivery_failed"})
                    except EffectLeaseLostError:
                        pass
                await _set_reserved_image_status(
                    reservations,
                    "transfer_failed",
                    ctx=None,
                    expected={"generating", "uploading"},
                )
                from agent.run_fence import LeaseLostError

                if isinstance(exc, LeaseLostError):
                    raise
                log.warning("image delivery failed after provider response: %s", type(exc).__name__)
                return ToolResult(
                    title="Generated image delivery failed",
                    output=(
                        "The provider response was received, but OSS/database delivery did not finish. "
                        "The paid provider request will not be repeated automatically."
                    ),
                    metadata={
                        "error": True,
                        "failure_code": "image_delivery_failed",
                        "operation_key": operation_key,
                        "asset_ids": [row.id for row in reservations],
                        "manual_review": True,
                        "do_not_retry": True,
                    },
                )
    except asyncio.CancelledError:
        # CancelledError bypasses Exception. Preserve the paid-send boundary
        # even after run revocation; these writes only close owned reservations
        # and never turn ready assets back into failures or reopen dispatch.
        rows = locals().get("reservations") or []
        claim = locals().get("effect_claim")
        if claim is not None:
            from agent.effect_ledger import EffectLeaseLostError, record_effect_outcome_unknown, abandon_effect_before_dispatch
            try:
                if locals().get("provider_called"):
                    await record_effect_outcome_unknown(claim, error={"code": "image_interrupted_after_send"})
                else:
                    await abandon_effect_before_dispatch(claim, reason="image_cancelled_before_send")
            except EffectLeaseLostError:
                pass
        if rows:
            await _set_reserved_image_status(rows, "outcome_unknown" if locals().get("provider_called") else "rejected",
                                             ctx=None, expected={"pending", "generating", "uploading"})
        raise
    except Exception as exc:
        from agent.run_fence import LeaseLostError

        if isinstance(exc, LeaseLostError):
            raise
        log.warning("image_gen %s failed: %s", mode, _public_error(exc))
        return ToolResult(
            title=f"Image {mode} failed",
            output=_public_error(exc),
            metadata={"error": True, "failure_code": "image_preflight_failed"},
        )

    if fingerprint and provider_called:
        await _record_cache(
            fingerprint,
            mode,
            target.model,
            generation_record,
            stored,
            ctx,
        )

    credits = None
    try:
        from billing.media import settle_image

        credits = await settle_image(
            key=billing_key, workspace_id=ctx.workspace_id, user_id=ctx.user_id,
            **({"legacy_blank_key": True} if effect_prepared and effect_prepared.snapshot.safe_context.get("billing_key") == "image:" else {}),
            session_id=ctx.session_id, model_id=target.model, count=min(args.n, len(stored)),
            **({"tier": request.tier} if request.tier is not None else {}),
        )
    except Exception:  # billing must never fail a stored image
        log.warning("image_gen settlement failed", exc_info=True)

    from trajectory.capture import call_state
    capture = call_state(ctx, "image_capture")
    if capture is not None and capture.context is not None:
        from types import SimpleNamespace
        from sqlalchemy import select
        from db.base import get_db_session
        from db.models.billing import UsageEvent
        from trajectory.capture import capture_billing
        async with get_db_session() as db:
            usage_row = await db.scalar(select(UsageEvent).where(
                UsageEvent.idempotency_key == billing_key,
                UsageEvent.user_id == ctx.user_id,
                UsageEvent.session_id == ctx.session_id,
                UsageEvent.workspace_id == ctx.workspace_id,
            ))
        if usage_row is not None:
            await capture_billing(capture.context, SimpleNamespace(event_id=usage_row.id),
                                  {**(capture.usage or {}), "images": len(stored)},
                                  usage_row.credits, "image_generation")

    verb = "Edited" if mode == "edit" else "Generated"
    model_label = request.label
    lines = [
        f"{verb} {len(stored)} image{'s' if len(stored) != 1 else ''} with {model_label}.",
        "Each image is stored in OSS and indexed in the resource centre:",
    ]
    if task_receipt.get("task_id"):
        lines.insert(1, f"provider_task_id={task_receipt['task_id']}")
    for item in stored:
        card = "attached to chat" if item.attached else "resource saved; chat attachment failed"
        workspace = "workspace copy ready" if item.materialized else "OSS only; workspace copy unavailable"
        lines.append(
            f"- asset_id={item.asset_id}; name={item.name}; path={item.path}; "
            f"{item.mime}; {item.size} bytes; {card}; {workspace}"
        )
    from billing.denomination import present_tool_credits

    displayed_credits = await present_tool_credits(credits, ctx.session_id, usage_key=billing_key)
    if displayed_credits is not None:
        from billing.media import billing_status_lines

        lines.append(f"credits={displayed_credits}")
        lines += billing_status_lines()
    lines += notes
    if len(stored) != args.n:
        lines.append(f"Requested {args.n}, received and saved {len(stored)}. Missing outputs were not retried; unexpected extra outputs are not charged.")
    lines.append("Use the asset_id (preferred) or displayed path as input_images for a follow-up edit.")
    return ToolResult(
        title=f"{verb} {len(stored)} image{'s' if len(stored) != 1 else ''}",
        output="\n".join(lines),
        metadata={
            "mode": mode,
            "model": target.model,
            "asset_id": stored[0].asset_id,
            "asset_ids": [item.asset_id for item in stored],
            "names": [item.name for item in stored],
            "size": size,
            "requested_size": requested_size,
            "quality": quality,
            "credits": displayed_credits,
            "requested_count": args.n,
            "received_count": len(stored),
            **({"error": True, "failure_code": "image_provider_response_incomplete", "do_not_retry": True,
                "missing_count": args.n - len(stored)} if len(stored) < args.n else {}),
            **({"provider_task_id": task_receipt["task_id"]} if task_receipt.get("task_id") else {}),
        },
    )


async def execute(args: ImageGenArgs, ctx: ToolContext, *, channel: str | None = None) -> ToolResult:
    if args.action == "models":
        return await _models(ctx, args.model_scope, channel)
    if args.action == "validate":
        result = await _execute(args, ctx, channel)
        if not result.metadata.get("valid"):
            result.metadata.update(valid=False, error=True)
            result.output = _redact_provider_text(result.output, limit=800)
        return result
    # A guided Light page shows its example card before anything is drawn (light/example_gate.py).
    from light import example_gate
    held = await example_gate.before(ctx, tool="image_gen")
    if held is not None:
        return held
    ctx._image_notification_key = None
    loop = asyncio.get_running_loop()
    slots = _image_slots.get(loop)
    if slots is None:
        slots = _image_slots[loop] = asyncio.Semaphore(MAX_CONCURRENT_IMAGES)
    try:
        async with slots:
            await ctx.assert_run_current()
            result = await _execute(args, ctx) if channel is None else await _execute(args, ctx, channel)
    except asyncio.CancelledError:
        await _notify_image_failure(ctx)
        raise
    if not result.metadata.get("asset_ids") and not result.metadata.get("asset_id"):
        result.metadata.setdefault("error", True)
    if result.metadata.get("error") and result.metadata.get("failure_code") not in {"image_task_pending", "image_model_changed"}:
        await _notify_image_failure(ctx)
    return result


def _image_body_timeout(_args: dict, _ctx: ToolContext) -> float:
    from core.config import get_config
    # Preflight, provider wait, upload and terminal cleanup are separate phases.
    return float(get_config().image_generation.timeout_seconds) + 180.0 + 4 * 240.0


def image_gen_description() -> str:
    return f"""\
Generate raster images from text, or edit OSS assets and uploads. Use action=models for the selected model and its limits,
model_scope=available to compare channels. validate checks a proposed request and owned inputs without generating. An optional PNG
mask targets the first input. Results are stored, indexed, and attached
automatically. Submit independent frames together (up to {image_batch_limit()} calls); wait for the
source asset ID when a frame uses a newly generated image."""


IMAGE_GEN_DESCRIPTION = image_gen_description()

image_gen_tool = define_tool(
    "image_gen", build_only=True,
    description=IMAGE_GEN_DESCRIPTION,
    parameters=ImageGenArgs,
    execute=execute,
    sandbox_required=False,
    parallel_safe=True,
    body_timeout=_image_body_timeout,
    interrupted_receipt=interrupted_image_receipt,
    check_batch=check_image_batch,
    persisted_metadata=IMAGE_RESULT_METADATA,
)

@lru_cache(maxsize=MAX_CONCURRENT_IMAGES)
def configured_image_tool(description: str):
    """Keep the tool identity stable across registrations of a configured image channel."""
    return image_gen_tool if image_gen_tool.description == description else replace(image_gen_tool, description=description)
