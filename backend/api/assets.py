"""Assets: browser → OSS direct transfer, plus the resource-centre index.

The backend never carries the bytes. It issues a presigned PUT (the browser
uploads straight to OSS), verifies the object landed, and records the upload
in `file_assets`. The cloud desktop later pulls the object with `obx-file`
(sandbox/assets.py) — solving the tunnel-bandwidth problem the old chunked
base64 upload had. 503 here tells the frontend to fall back to that legacy
sandbox upload (e.g. local docker dev without OSS configured).

The same table backs the resource centre: every row knows its project and
whether a person or the agent produced it, which is exactly the two-level
"project → source" filter the UI offers.
"""
import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import or_, select

from api.asset_kinds import KINDS, kind_of
from auth.jwt import decode_asset_download_token
from auth.middleware import get_current_user, get_optional_current_user
from auth.workspace import get_workspace
from bus import bus
from bus.events import ASSET_UPDATED
from core.config import get_config
from core.identifier import ascending
from core.log import create_logger
from core.oss import OssNotConfigured, get_oss
from db.base import get_db_session
from db.models.file_asset import FileAsset, MOTION_REFERENCE_ID_PREFIX
from light import motion_admissions

log = create_logger("api.assets")

router = APIRouter(prefix="/api/assets", tags=["assets"])

_MAX_SIZE = 1024 * 1024 * 1024  # 1 GB; OSS handles it, the tunnel never sees it
_UPLOAD_URL_TTL_SECONDS = 6 * 60 * 60
#: Rows one listing request will classify in Python. A personal workspace does
#: not come near it; beyond it the tail is dropped rather than the request.
_SCAN_CAP = 3000


class CreateAssetBody(BaseModel):
    name: str
    mime: str = "application/octet-stream"
    size: int = 0
    session_id: str | None = None
    #: Explicit filing; when absent the session's project is used.
    project_id: str | None = None
    description: str = Field(default="", max_length=2000)


class RenameAssetBody(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def has_change(self):
        if self.name is None and self.description is None:
            raise ValueError("Provide a name or description")
        return self


def _clean_name(name: str) -> str:
    cleaned = re.sub(r"[^\w.一-鿿-]", "_", name or "file").strip("._") or "file"
    return cleaned[:200]


def _updated(row: FileAsset) -> None:
    """Publish only after commit; listeners recheck their own SQL scope."""
    bus.publish(ASSET_UPDATED, {"userId": row.user_id, "workspaceId": row.workspace_id,
                               "assetId": row.id})


def _oss_or_503():
    try:
        return get_oss()
    except OssNotConfigured as e:
        raise HTTPException(503, detail=str(e))


async def _session_project(
    db, session_id: str | None, user_id: str, workspace_id: str
) -> str | None:
    if not session_id:
        return None
    from db.models.session import Session as SessionRow

    project_id = (
        await db.execute(
            select(SessionRow.project_id).where(
                SessionRow.id == session_id,
                SessionRow.user_id == user_id,
                SessionRow.workspace_id == workspace_id,
                SessionRow.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()
    if project_id is None:
        raise HTTPException(404, detail="Session not found")
    return project_id


async def _check_motion_asset_write(db, session_id: str | None, user_id: str, workspace_id: str) -> None:
    if not session_id or not motion_admissions.paused():
        return
    from db.models.session import Session as SessionRow
    from light.motion_adaptation import pinned

    session = (await db.execute(select(SessionRow.light_entry, SessionRow.light_production).where(
        SessionRow.id == session_id, SessionRow.user_id == user_id, SessionRow.workspace_id == workspace_id,
        SessionRow.is_deleted.is_(False),
    ))).one_or_none()
    if session and (session.light_entry == "motion_workshop" or pinned(session.light_production)):
        raise HTTPException(503, detail={"code": motion_admissions.CODE, "message": motion_admissions.MESSAGE})


@router.post("")
async def create_asset(
    body: CreateAssetBody,
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    """Open an upload: record it and hand the browser a presigned PUT URL."""
    oss = _oss_or_503()
    if body.size > _MAX_SIZE:
        raise HTTPException(413, detail="File too large (max 1 GB)")
    if body.size < 0:
        raise HTTPException(422, detail="File size cannot be negative")
    user_id = current_user["user_id"]
    name = _clean_name(body.name)
    asset_id = ascending("asset")
    key = f"assets/{user_id}/{asset_id}/{name}"
    mime = (body.mime or "application/octet-stream")[:128]

    async with get_db_session() as db:
        session_project = await _session_project(
            db, body.session_id, user_id, current_user["workspace_id"]
        )
        await _check_motion_asset_write(db, body.session_id, user_id, current_user["workspace_id"])
        if session_project and body.project_id and session_project != body.project_id:
            raise HTTPException(409, detail="Attachment project must match its Session")
        project_id = session_project or body.project_id
        if project_id:
            from db.models.project import Project
            if not await db.scalar(select(Project.id).where(Project.id == project_id,
                Project.workspace_id == current_user["workspace_id"], Project.is_deleted.is_(False))):
                raise HTTPException(404, detail="Project not found")
        db.add(
            FileAsset(
                id=asset_id,
                user_id=user_id,
                workspace_id=current_user["workspace_id"],
                session_id=body.session_id,
                project_id=project_id,
                name=name,
                description=body.description.strip(),
                oss_key=key,
                mime=mime,
                size=body.size,
                status="pending",
                source="user",
                created_at=datetime.now(timezone.utc),
            )
        )
        await db.commit()

    return {
        "id": asset_id,
        "name": name,
        "sandboxPath": f"/workspace/uploads/{name}",
        # A 1 GB upload can exceed the old 30-minute URL on a slow connection.
        "putUrl": oss.presign_put(key, mime, expires_sec=_UPLOAD_URL_TTL_SECONDS),
        # The PUT must send exactly what was signed (bossip's hard-won rule).
        "headers": {"Content-Type": mime},
    }


@router.post("/{asset_id}/transcribe")
async def transcribe_recording(asset_id: str, current_user: dict = Depends(get_current_user),
                               _workspace: dict = Depends(get_workspace)):
    """Transcribe the current actor's recording without opening an assistant turn."""
    from assistant.policy import AssistantError
    from assistant.voice_messages import transcribe
    try:
        return await transcribe(user_id=current_user["user_id"],
            workspace_id=current_user["workspace_id"], main_id=None, asset_id=asset_id)
    except AssistantError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}) from exc


async def _owned_asset(
    db, asset_id: str, user_id: str, workspace_id: str | None = None, *, for_update=False
) -> FileAsset:
    from session.policy import asset_audience
    conditions = [
        FileAsset.id == asset_id,
        FileAsset.user_id == user_id,
        FileAsset.is_deleted.is_(False),
        asset_audience(user_id, FileAsset),
    ]
    if workspace_id:
        conditions.append(FileAsset.workspace_id == workspace_id)
    stmt = select(FileAsset).where(*conditions)
    row = (await db.execute(stmt.with_for_update() if for_update else stmt)).scalar_one_or_none()
    if not row:
        raise HTTPException(404, detail="Asset not found")
    if for_update and row.id.startswith(MOTION_REFERENCE_ID_PREFIX):
        raise HTTPException(409, detail="A motion template reference is read-only")
    return row


def _utc(when: datetime) -> datetime:
    """Rows written before the column became timestamptz come back naive."""
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def _to_item(row: FileAsset, oss, *, video_thumbnails: bool = False, can_remove_watermark: bool = False) -> dict:
    from assets.watermark import is_watermarked

    kind = kind_of(row.mime, row.name)
    recoverable = row.status == "failed" and (row.watermark or {}).get("delivery_failed")
    item = {
        "id": row.id,
        "name": row.name,
        "description": row.description or "",
        "descriptionState": row.description_state,
        "mime": row.mime,
        "size": row.size,
        "kind": kind,
        "source": row.source,
        "projectId": row.project_id,
        "sessionId": row.session_id,
        "status": row.status,
        "createdAt": _utc(row.created_at).isoformat(),
        "sandboxPath": f"/workspace/uploads/{row.name}",
        "url": "" if recoverable else oss.presign_get(row.oss_key),
    }
    if is_watermarked(row):
        item.update(watermarked=True, canRemoveWatermark=can_remove_watermark)
    if video_thumbnails and kind == "video" and not recoverable:
        from tool.footage_analyze import snapshot_url

        item["thumbnail"] = snapshot_url(oss, row.oss_key, 0.0, width=480)
    return item


async def _archive_sessions(db, user_id: str, workspace_id: str, session_ids: set[str]):
    """Resolve outputs from subagents to the conversation shown in history."""
    from db.models.session import Session
    from session.policy import readable_session

    sessions = {}
    pending = session_ids
    queried = set()
    while pending:
        queried.update(pending)
        rows = (await db.execute(select(Session.id, Session.title, Session.parent_id).where(
            Session.id.in_(pending), readable_session(user_id, workspace_id, Session),
        ))).all()
        sessions.update((row.id, row) for row in rows)
        pending = {row.parent_id for row in rows if row.parent_id} - queried

    archives = {}
    for session_id in session_ids & sessions.keys():
        session = sessions[session_id]
        visited = {session_id}
        while session.parent_id in sessions and session.parent_id not in visited:
            session = sessions[session.parent_id]
            visited.add(session.id)
        archives[session_id] = (session.id, session.title or "")
    return archives


@router.get("")
async def list_assets(
    project: str = Query("all", description="project id, 'all', or 'none' for unfiled"),
    source: str = Query("all", description="'all' | 'user' | 'agent'"),
    kind: str = Query("all", description=f"'all' | 'media' (image or video) | {' | '.join(KINDS)}"),
    q: str = "",
    sort: str = Query("created", description="'created' | 'name' | 'size'"),
    limit: int = Query(60, ge=1, le=500),
    offset: int = Query(0, ge=0),
    owned_only: bool = False,
    video_thumbnails: bool = False,
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    """The resource centre's listing: project → source → kind, newest first."""
    oss = _oss_or_503()
    user_id = current_user["user_id"]

    from assets.service import resource_query
    from assets.watermark import has_paid, is_watermarked
    stmt = resource_query(user_id, current_user["workspace_id"], owned_only=owned_only, include_recoverable=True)
    if project == "none":
        stmt = stmt.where(FileAsset.project_id.is_(None))
    elif project != "all":
        stmt = stmt.where(FileAsset.project_id == project)
    if source in ("user", "agent"):
        stmt = stmt.where(FileAsset.source == source)
    needle = q.strip()
    if needle:
        stmt = stmt.where(or_(FileAsset.name.icontains(needle, autoescape=True),
                              FileAsset.description.icontains(needle, autoescape=True)))

    order = {
        "name": FileAsset.name.asc(),
        "size": FileAsset.size.desc(),
        "created": FileAsset.created_at.desc(),
    }.get(sort, FileAsset.created_at.desc())

    kinds = {"image", "video"} if kind == "media" else {kind}.intersection(KINDS)
    async with get_db_session() as db:
        rows = list((await db.execute(stmt.order_by(order, FileAsset.id).limit(_SCAN_CAP))).scalars())

        # Keep the MIME/extension rules in one place, and filter before slicing.
        if kinds:
            rows = [row for row in rows if kind_of(row.mime, row.name) in kinds]
        page = rows[offset : offset + limit]
        can_remove_watermark = any(row.user_id == user_id and is_watermarked(row) for row in page) and await has_paid(
            db, current_user["workspace_id"],
        )
        archives = {}
        if source == "agent":
            session_ids = {row.session_id for row in page if row.session_id}
            archives = await _archive_sessions(db, user_id, current_user["workspace_id"], session_ids)

    items = []
    for row in page:
        item = _to_item(row, oss, video_thumbnails=video_thumbnails,
                        can_remove_watermark=can_remove_watermark and row.user_id == user_id)
        if row.session_id in archives:
            item["archiveSessionId"], item["sessionTitle"] = archives[row.session_id]
        items.append(item)
    return {
        "items": items,
        "total": len(rows),
        "hasMore": offset + limit < len(rows),
    }


@router.get("/usage")
async def asset_usage(
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    """Bytes this account holds in the asset bucket, against its ceiling."""
    user_id = current_user["user_id"]
    from session.policy import asset_audience
    async with get_db_session() as db:
        rows = list(
            (
                await db.execute(
                    select(FileAsset.size).where(
                        FileAsset.workspace_id == current_user["workspace_id"],
                        FileAsset.is_deleted.is_(False),
                        FileAsset.status == "ready",
                        FileAsset.transient.is_(False),
                        asset_audience(user_id, FileAsset),
                    )
                )
            ).scalars()
        )
    return {
        "used": sum(rows),
        "count": len(rows),
        "quota": get_config().oss_user_quota_bytes,
    }


@router.post("/{asset_id}/complete")
async def complete_asset(
    asset_id: str,
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    """Verify the object actually landed in OSS, then mark the record ready."""
    oss = _oss_or_503()
    async with get_db_session() as db:
        row = await _owned_asset(
            db, asset_id, current_user["user_id"], current_user["workspace_id"], for_update=True,
        )
        if row.watermark:
            raise HTTPException(409, detail="This delivery is finalized by the server")
        await _check_motion_asset_write(db, row.session_id, row.user_id, row.workspace_id)
    head = await oss.head(row.oss_key)
    if not head:
        raise HTTPException(409, detail="Object not found in OSS — upload did not complete")
    actual_size = int(head["size"] or 0)
    async with get_db_session() as db:
        # Recheck access and deletion after the remote check, before committing.
        row = await _owned_asset(
            db, asset_id, current_user["user_id"], current_user["workspace_id"], for_update=True)
        await _check_motion_asset_write(db, row.session_id, row.user_id, row.workspace_id)
        # Never trust the size declared when the ticket was opened: a caller
        # can PUT a larger object to the same signed key. Enforce the ceiling
        # against the object OSS actually received.
        if actual_size > _MAX_SIZE:
            row.is_deleted = True
            row.deleted_at = datetime.now(timezone.utc)
            from trajectory.artifacts import revoke_asset_in_tx
            revoke_asset_in_tx(db, row.id, user_id=row.user_id, deleted_at=row.deleted_at)
            await db.commit()
            try:
                await oss.delete(row.oss_key)
            except Exception as e:
                log.warning(f"Oversized OSS object cleanup failed for {row.oss_key}: {e}")
            raise HTTPException(413, detail="File too large (max 1 GB)")
        row.size = actual_size or row.size
        row.status = "ready"
        from assets.descriptions import queue_for_user
        queue_for_user(row)
        probe_video = str(row.mime or "").startswith("video/")
        if row.session_id:
            from trajectory.producers import activity_context, paused_in_tx
            from trajectory.artifacts import capture_asset_in_tx
            trace = await activity_context(db, row.user_id, row.session_id)
            # No session row lock is held here, so the upload is not recorded
            # while the session's recording is paused and not resumed yet (SPEC §5.6).
            if trace is not None and not await paused_in_tx(db, trace):
                await capture_asset_in_tx(db, trace, row, role="input")
        await db.commit()
        _updated(row)
        if probe_video:
            # Duration, orientation, codec and sound for the footage flow
            # (video/media_probe.py); in the background, the upload is done.
            # On a 你拍我剪 page the whole clip is read now (speech + picture),
            # while the owner is still uploading the rest.
            from billing.service import billing_mode
            from db.models.session import Session

            session = await db.get(Session, row.session_id) if row.session_id and billing_mode() != "enforce" else None
            if session and session.light_entry == "footage_edit":
                from core.config import PRODUCT_CHAT_MODEL
                from tool.footage_analyze import prepare_in_background
                prepare_in_background(row.id, row.user_id, PRODUCT_CHAT_MODEL)
            else:
                from video.media_probe import probe_in_background
                probe_in_background(row.id, row.user_id)
        return _to_item(row, oss)


@router.post("/{asset_id}/describe")
async def describe_asset(asset_id: str, current_user: dict = Depends(get_current_user),
                         _workspace: dict = Depends(get_workspace)):
    """Retry recognition without replacing a user's existing description."""
    from assets.descriptions import queue_for_user
    oss = _oss_or_503()
    async with get_db_session() as db:
        row = await _owned_asset(db, asset_id, current_user["user_id"], current_user["workspace_id"], for_update=True)
        if row.description.strip():
            raise HTTPException(409, detail="A description already exists")
        queue_for_user(row, retry=True)
        await db.commit()
        _updated(row)
        return _to_item(row, oss)


@router.get("/{asset_id}/url")
async def asset_url(
    asset_id: str,
    download: bool = False,
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    """Fresh presigned GET for previews (they expire; the UI refetches)."""
    from assets.watermark import has_paid, is_watermarked

    oss = _oss_or_503()
    async with get_db_session() as db:
        row = await _owned_asset(
            db, asset_id, current_user["user_id"], current_user["workspace_id"]
        )
        if row.status != "ready":
            raise HTTPException(409, detail="Upload not completed")
        result = {
            "url": oss.presign_get(row.oss_key, download_name=row.name if download else None),
            "mime": row.mime,
            "name": row.name,
            "size": row.size,
        }
        if is_watermarked(row):
            result.update(watermarked=True, canRemoveWatermark=await has_paid(db, row.workspace_id))
        return result


@router.post("/{asset_id}/remove-watermark")
async def remove_watermark(
    asset_id: str,
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    from assets.watermark import WatermarkOriginalUnavailable, copy_original_for_removal, has_paid, is_watermarked
    from db.models.video_job import VideoJob
    from tool.video_compose import recover_paid_delivery

    oss = _oss_or_503()
    user_id, workspace_id = current_user["user_id"], current_user["workspace_id"]
    async with get_db_session() as db:
        row = await _owned_asset(db, asset_id, user_id, workspace_id, for_update=True)
        if not await has_paid(db, row.workspace_id):
            raise HTTPException(403, detail={"code": "WATERMARK_PAYMENT_REQUIRED"})
        if row.status == "ready":
            if is_watermarked(row):
                try:
                    row.oss_key, row.size = await copy_original_for_removal(oss, row)
                except WatermarkOriginalUnavailable as error:
                    raise HTTPException(502, detail={"code": "WATERMARK_ORIGINAL_UNAVAILABLE"}) from error
                await db.commit()
                _updated(row)
            return _to_item(row, oss)
        if row.status != "failed" or not row.watermark:
            raise HTTPException(409, detail="Delivery is not ready")
        job_id = await db.scalar(select(VideoJob.id).where(
            VideoJob.kind == "compose", VideoJob.output_asset_id == row.id, VideoJob.user_id == user_id,
        ))
    # Release the asset lock before recovery acquires the job and asset locks.
    try:
        job = await recover_paid_delivery(job_id, user_id=user_id, workspace_id=workspace_id, oss=oss) if job_id else None
    except WatermarkOriginalUnavailable as error:
        raise HTTPException(502, detail={"code": "WATERMARK_ORIGINAL_UNAVAILABLE"}) from error
    if job is None:
        raise HTTPException(409, detail="Delivery is not ready")
    async with get_db_session() as db:
        row = await _owned_asset(db, asset_id, user_id, workspace_id)
        if row.status != "ready":
            raise HTTPException(409, detail="Delivery is not ready")
        return _to_item(row, oss)


@router.get("/{asset_id}/download")
async def asset_download(
    asset_id: str,
    token: str = "",
    current_user: dict | None = Depends(get_optional_current_user),
):
    """Resolve an authenticated or capability URL to a fresh OSS signature."""
    user_id = str((current_user or {}).get("user_id") or "")
    if not user_id and token:
        payload = decode_asset_download_token(token, asset_id)
        user_id = str((payload or {}).get("sub") or "")
    if not user_id:
        raise HTTPException(401, detail="Not authenticated")
    oss = _oss_or_503()
    async with get_db_session() as db:
        row = await _owned_asset(db, asset_id, user_id)
        if row.status != "ready":
            raise HTTPException(409, detail="Upload not completed")
        url = oss.presign_get(row.oss_key, download_name=row.name)
    return RedirectResponse(url=url, status_code=307)


#: Text preview ceiling. Above this the viewer offers a download instead —
#: nobody reads a 5 MB log in a side pane, and the bytes would cross the API.
_TEXT_PREVIEW_MAX = 256 * 1024


def _text_preview_source(row: FileAsset) -> tuple:
    """Freeze the source and displayed metadata of this one object read."""
    return tuple(getattr(row, field) for field in (
        "user_id", "workspace_id", "session_id", "project_id", "oss_key",
        "size", "mime", "name", "status", "created_at",
    ))


@router.get("/{asset_id}/text")
async def asset_text(
    asset_id: str,
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    """Text body for the preview pane.

    The one case where bytes do pass through the backend: a browser `fetch`
    of the presigned URL is a cross-origin read the bucket does not allow,
    and an <iframe> would download rather than render most text types.
    """
    import httpx

    oss = _oss_or_503()
    async with get_db_session() as db:
        row = await _owned_asset(
            db, asset_id, current_user["user_id"], current_user["workspace_id"]
        )
        original = _text_preview_source(row)
        key, size, mime, name = row.oss_key, row.size, row.mime, row.name
    if size > _TEXT_PREVIEW_MAX:
        raise HTTPException(413, detail="File too large to preview")
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.get(oss.presign_get(key, expires_sec=300))
    # OSS can take seconds. Reopen current SQL after that wait; a previously
    # authorized row must not deliver bytes after revocation or rebinding.
    async with get_db_session() as db:
        current = await _owned_asset(
            db, asset_id, current_user["user_id"], current_user["workspace_id"]
        )
        if _text_preview_source(current) != original:
            raise HTTPException(409, detail="Asset changed while reading")
    if resp.status_code != 200:
        raise HTTPException(502, detail=f"OSS read failed ({resp.status_code})")
    return {
        "name": name,
        "mime": mime,
        "text": resp.content.decode("utf-8", errors="replace"),
        "truncated": False,
    }


@router.patch("/{asset_id}")
async def rename_asset(
    asset_id: str,
    body: RenameAssetBody,
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    """Rename the resource. The OSS key is immutable — only the label moves."""
    oss = _oss_or_503()
    async with get_db_session() as db:
        row = await _owned_asset(
            db, asset_id, current_user["user_id"], current_user["workspace_id"], for_update=True,
        )
        await _check_motion_asset_write(db, row.session_id, row.user_id, row.workspace_id)
        if body.name is not None:
            row.name = _clean_name(body.name)
        if body.description is not None:
            row.description = body.description.strip()
            row.description_updated_at = datetime.now(timezone.utc)
            row.description_state, row.description_lease_until = "manual", None
        await db.commit()
        _updated(row)
        return _to_item(row, oss)


@router.delete("/{asset_id}")
async def delete_asset(
    asset_id: str,
    current_user: dict = Depends(get_current_user),
    _workspace: dict = Depends(get_workspace),
):
    """Drop the object from OSS and tombstone the row.

    The row survives because message file-parts point at it; a hard delete
    would leave old replies referring to an id that no longer resolves.
    """
    from light.motion_voice import merchant_recording_key_for_delete

    oss = _oss_or_503()
    async with get_db_session() as db:
        row = await _owned_asset(
            db, asset_id, current_user["user_id"], current_user["workspace_id"], for_update=True
        )
        await _check_motion_asset_write(db, row.session_id, row.user_id, row.workspace_id)
        keys = {row.oss_key}
        if recording_key := merchant_recording_key_for_delete(row):
            keys.add(recording_key)
        if row.watermark:
            keys.update((row.watermark["preview_key"], row.watermark["original_key"]))
        row.is_deleted = True
        row.deleted_at = datetime.now(timezone.utc)
        from trajectory.artifacts import revoke_asset_in_tx
        revoke_asset_in_tx(db, row.id, user_id=row.user_id, deleted_at=row.deleted_at)
        await db.commit()
        _updated(row)
    for key in keys:
        try:
            await oss.delete(key)
        except Exception as e:
            # The tombstone already hides it; a stranded object is not worth a 500.
            log.warning(f"OSS delete failed for {key}: {e}")
    return {"ok": True}
