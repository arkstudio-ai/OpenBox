"""Exact OSS references on user-facing tools. A key is never authority."""
from urllib.parse import quote, unquote, urlsplit

from sqlalchemy import select

from db.models.file_asset import FileAsset, MOTION_REFERENCE_ID_PREFIX, is_private_motion_asset
from db.models.session import Session


class AssetReferenceError(ValueError):
    public_message = True


def object_key(reference: str, oss) -> str | None:
    """Return the original key for this bucket or a bare asset key.

    URI paths are decoded once. A bare key is already in its stored form.
    None means the caller must use its existing ID, path, or public URL policy.
    """
    try:
        if reference.startswith("assets/"):
            key = reference
        else:
            url = urlsplit(reference)
            if url.scheme == "oss":
                if url.netloc != oss.bucket:
                    raise AssetReferenceError("Asset URL is outside the asset bucket.")
            elif url.scheme in {"https", "http"}:
                hosts = {host.lower().rstrip(".") for host in (oss.host, getattr(oss, "internal_host", None)) if host}
                if url.netloc.lower().rstrip(".") not in hosts:
                    if (url.hostname or "").lower().rstrip(".") not in hosts:
                        return None
                    default_port = 443 if url.scheme == "https" else 80
                    if url.username is not None or url.port != default_port:
                        raise AssetReferenceError("Asset URL must use the configured bucket address.")
            else:
                return None
            key = unquote(url.path.removeprefix("/"), errors="strict")
    except AssetReferenceError:
        raise
    except ValueError as exc:
        raise AssetReferenceError("Asset URL contains an invalid object key.") from exc
    if (any(part in {"", ".", ".."} for part in key.split("/"))
            or "\\" in key or any(ord(char) < 32 or ord(char) == 127 for char in key)):
        raise AssetReferenceError("Asset URL contains an invalid object key.")
    return key


def object_url(key: str, oss) -> str:
    return f"https://{oss.host}/{quote(key, safe='/')}"


async def owned_assets_by_key(db, keys: set[str], *, user_id: str, workspace_id: str,
                              session_id: str | None) -> dict[str, FileAsset]:
    if not keys or not workspace_id:
        return {}
    rows = (await db.scalars(select(FileAsset).where(FileAsset.oss_key.in_(keys)))).all()
    # A private row protects its key even if another record aliases it.
    blocked = {row.oss_key for row in rows if is_private_motion_asset(row.id)}
    candidates = [row for row in rows
                  if row.oss_key not in blocked and row.user_id == user_id and row.status == "ready"
                  and not row.is_deleted and not row.deleted_at
                  and (not row.id.startswith(MOTION_REFERENCE_ID_PREFIX) or row.session_id == session_id)]
    legacy_ids = {row.session_id for row in candidates if not row.workspace_id and row.session_id}
    legacy_sessions = set(await db.scalars(select(Session.id).where(
        Session.id.in_(legacy_ids), Session.user_id == user_id, Session.workspace_id == workspace_id,
        Session.is_deleted.is_(False),
    ))) if legacy_ids else set()
    return {row.oss_key: row for row in candidates if row.workspace_id == workspace_id
            or (not row.workspace_id and row.session_id in legacy_sessions)}
