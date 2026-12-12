"""Deliver OSS assets into the sandbox — and the `obx-file` tool that does it.

Attachment bytes go browser → OSS → sandbox: the desktop pulls straight from
OSS over Alibaba's network, so nothing streams through the backend or the
SSH tunnel. The puller is `obx-file`, a small system-level CLI this module
installs into the sandbox (so the agent can also run it by hand in the
terminal, grep-style):

    obx-file get <presigned-url> <dest>   # OSS → sandbox
    obx-file put <src> <presigned-url>    # sandbox → OSS (empty-CT signing)
"""
import base64
import re
import shlex

from core.log import create_logger
from core.oss import OssClient

log = create_logger("sandbox.assets")

UPLOAD_DIR = "/workspace/uploads"

OBX_FILE_SCRIPT = """#!/bin/sh
# obx-file - move files between OSS and this sandbox via presigned URLs.
#   obx-file get <url> <dest>
#   obx-file put <src> <url> [content-type]
# The content-type must match what the URL was signed with: empty when
# omitted, exactly the given value otherwise.
set -e
case "$1" in
  get)
    [ -n "$2" ] && [ -n "$3" ] || { echo "usage: obx-file get <url> <dest>" >&2; exit 2; }
    mkdir -p "$(dirname "$3")"
    curl -fsSL --retry 3 --retry-delay 1 -o "$3" "$2"
    ;;
  put)
    [ -f "$2" ] || { echo "no such file: $2" >&2; exit 2; }
    [ -n "$3" ] || { echo "usage: obx-file put <src> <url> [content-type]" >&2; exit 2; }
    curl -fsSL --retry 3 --retry-delay 1 -X PUT -H "Content-Type:${4:+ $4}" --upload-file "$2" "$3"
    ;;
  *)
    echo "usage: obx-file get <url> <dest> | obx-file put <src> <url> [content-type]" >&2
    exit 2
    ;;
esac
"""

#: Container ids that already have the tool this process lifetime.
_installed: set[str] = set()


class AssetDeliveryError(RuntimeError):
    """A claimed prompt cannot execute before its attachments are available."""
    def __init__(self, *, expected_asset_ids, missing_asset_ids,
                 code="delivery_failed", retryable=True):
        self.expected_asset_ids = tuple(expected_asset_ids)
        self.missing_asset_ids = tuple(missing_asset_ids)
        self.code = code
        self.retryable = retryable
        super().__init__("Attachment delivery incomplete")


def _use_internal_oss(oss: OssClient) -> bool:
    """Use OSS intranet endpoints only when the desktop shares its region."""
    from core.config import get_config

    config = get_config()
    return (
        config.sandbox_provider.lower() == "wuying"
        and config.wuying_region_id == oss.region
        and oss.internal_host != oss.host
    )


async def ensure_cli(client, container_key: str) -> None:
    """Install obx-file into the sandbox (idempotent, cached per container).

    /usr/local/bin when passwordless sudo allows it, else ~/.local/bin; the
    caller runs it through `PATH="$HOME/.local/bin:$PATH"` so both work.
    """
    if container_key in _installed:
        return
    b64 = base64.b64encode(OBX_FILE_SCRIPT.encode()).decode()
    cmd = (
        'obx_file_tmp="$(mktemp "${TMPDIR:-/tmp}/obx-file.XXXXXX")" && '
        'trap \'rm -f "$obx_file_tmp"\' EXIT && '
        f"printf %s {b64} | base64 -d > \"$obx_file_tmp\" && "
        'chmod +x "$obx_file_tmp" && '
        '(sudo -n install -m755 "$obx_file_tmp" /usr/local/bin/obx-file 2>/dev/null || '
        '(mkdir -p "$HOME/.local/bin" && install -m755 "$obx_file_tmp" "$HOME/.local/bin/obx-file"))'
    )
    result = await client.execute(cmd, timeout=30)
    if result.exit_code != 0:
        raise RuntimeError(f"obx-file install failed: {result.stderr[:200]}")
    _installed.add(container_key)


async def deliver(client, container_key: str, oss: OssClient, assets: list, *, install_cli=True,
                  user_id: str | None = None, workspace_id: str | None = None) -> list[str]:
    """Pull each ready asset into /workspace/uploads. Returns landed paths.

    A failed download is logged and skipped — the agent still gets the other
    files plus the message text, which beats failing the whole prompt.
    ``user_id``/``workspace_id`` name the destination's owner; without them
    the current Driver's Session is the destination (sandbox.privacy).
    """
    from db.models.file_asset import is_private_motion_asset
    from sandbox.privacy import require_shared_asset_sources, require_shared_runtime

    async def admit(items):
        # Refused before CLI preparation or URL signing, and again per file.
        await require_shared_runtime()
        await require_shared_asset_sources(items, user_id=user_id, workspace_id=workspace_id)

    assets = [asset for asset in assets if not is_private_motion_asset(asset.id)]
    if not assets:
        return []
    await admit(assets)
    if install_cli:
        await ensure_cli(client, container_key)
    landed: list[str] = []
    for asset in assets:
        await admit([asset])
        url = oss.presign_get(
            asset.oss_key,
            expires_sec=1800,
            internal=_use_internal_oss(oss),
        )
        from project.workspace import asset_sandbox_path
        from sandbox.managed_cache import enabled, materialize
        dest = asset_sandbox_path(user_id or "", None, asset.name, asset_id=asset.id)
        cmd = f'PATH="$HOME/.local/bin:$PATH" obx-file get {shlex.quote(url)} {shlex.quote(dest)}'
        try:
            if enabled():
                landed.append(await materialize(client, asset, url))
                continue
            result = await client.execute(cmd, timeout=120)
            if result.exit_code == 0:
                landed.append(dest)
            else:
                log.warning(f"Asset {asset.id} download failed: {result.stderr[:200]}")
        except Exception as e:
            from assistant.scheduling import TaskSchedulingHeld
            if isinstance(e, TaskSchedulingHeld):
                raise
            from sandbox.privacy import PrivateRuntimeUnavailable
            if isinstance(e, PrivateRuntimeUnavailable):
                raise
            log.warning(f"Asset {asset.id} download failed: {e}")
    return landed


async def _session_project(db, session_id: str | None, user_id: str) -> str | None:
    """The project a conversation belongs to, or None when it has no session."""
    from sqlalchemy import select

    from db.models.session import Session as SessionRow

    if not session_id:
        return None
    return (
        await db.execute(
            select(SessionRow.project_id).where(
                SessionRow.id == session_id, SessionRow.user_id == user_id
            )
        )
    ).scalar_one_or_none()


async def deliver_asset_ids(session_id: str, user_id: str, asset_ids,
                            *, run_fence=None, strict=True, expected_asset_ids=None,
                            delivery_id=None) -> list[str]:
    """Deliver a claimed inbox's assets through the current per-user desktop."""
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.file_asset import FileAsset, public_motion_asset_filter
    from db.models.session import Session
    from db.models.agent_inbox import AgentInboxItem
    from db.models.agent_driver import AgentDriverState
    from db.models.part import Part
    from core.oss import get_oss
    from sandbox import sandbox_manager
    from session.session import _assert_run_fence
    from agent.driver import current_run_fence
    from agent.effect_ledger import EffectLedgerError, request_hash
    from assistant.policy import AssistantError
    from sandbox.privacy import PrivateRuntimeUnavailable, require_session_asset_sources, require_shared_runtime
    from assistant.scheduling import TaskSchedulingHeld
    from sandbox.runtime_operation import run_runtime_operation

    asset_ids = tuple(dict.fromkeys(asset_ids))
    if expected_asset_ids is not None and set(asset_ids) != set(expected_asset_ids):
        raise AssetDeliveryError(expected_asset_ids=expected_asset_ids,
            missing_asset_ids=set(expected_asset_ids) - set(asset_ids),
            code="asset_set_mismatch", retryable=False)
    run_fence = run_fence or current_run_fence()
    if run_fence is not None and run_fence != current_run_fence():
        raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
            code="asset_origin_unavailable", retryable=False)

    destination = {}

    async def load_contract():
        try:
            await require_shared_runtime(session_id)
        except PrivateRuntimeUnavailable as exc:
            raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
                code="private_runtime_unavailable", retryable=False) from exc
        async with get_db_session() as db:
            session = await db.get(Session, session_id)
            if session is None or session.user_id != user_id or session.is_deleted:
                raise LookupError("Session not found")
            destination.update(user_id=user_id, workspace_id=session.workspace_id)
            await _assert_run_fence(db, run_fence, session_id=session_id, user_id=user_id)
            assets = list((await db.scalars(select(FileAsset).where(
                FileAsset.id.in_(asset_ids), FileAsset.user_id == user_id,
                FileAsset.workspace_id == session.workspace_id,
                FileAsset.status == "ready", FileAsset.is_deleted.is_(False),
                public_motion_asset_filter(FileAsset.id),
            ).order_by(FileAsset.id))).all())
            if {asset.id for asset in assets} != set(asset_ids):
                raise AssetDeliveryError(expected_asset_ids=asset_ids,
                    missing_asset_ids=set(asset_ids) - {asset.id for asset in assets},
                    code="asset_unavailable", retryable=False)
            try:
                await require_session_asset_sources(assets, session_id=session_id, user_id=user_id, db=db)
            except PrivateRuntimeUnavailable as exc:
                raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
                    code="private_runtime_unavailable", retryable=False) from exc
            if any(not a.name or a.name in {".", ".."} or any(c in a.name for c in ("/", "\\", "\x00")) for a in assets):
                raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
                    code="asset_source_changed", retryable=False)
            origin = {"session_id": session_id}
            if run_fence is not None:
                async def inbox_origin(item):
                    resumed = False
                    if item is not None and item.state == "settled":
                        from assistant.control import resume_binding_locked
                        from db.models.assistant import AssistantCommand, AssistantTask
                        binding = await resume_binding_locked(db, session_id, run_fence[1], run_fence[2])
                        command = await db.get(AssistantCommand, binding.payload.get("command_id")) if binding else None
                        task = await db.get(AssistantTask, command.target_id) if command else None
                        saved = (command.source_ref or {}).get("control", {}) if command else {}
                        resumed = bool(command and task and command.action == "task_resume" and command.state == "applied"
                            and command.actor_user_id == user_id and task.user_id == user_id
                            and task.workspace_id == session.workspace_id and task.execution_session_id == session_id
                            and binding.payload.get("trigger_message_id") == item.turn_id
                            and saved.get("mode") == "original" and saved.get("trigger_message_id") == item.turn_id)
                    if (item is None or (item.session_id, item.user_id) != (session_id, user_id)
                            or set(item.attachments or []) != set(asset_ids)
                            or not resumed and (item.run_id, item.generation, item.state)
                                != (run_fence[1], run_fence[2], "claimed")):
                        raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
                            code="asset_origin_unavailable", retryable=False)
                    return {"inbox_id": item.id, "request_digest": item.request_digest}

                if delivery_id is not None:
                    origin = await inbox_origin(await db.get(AgentInboxItem, delivery_id))
                else:
                    driver = await db.get(AgentDriverState, session_id)
                    message_id = driver.trigger_message_id if driver else None
                    parts = list((await db.scalars(select(Part).where(Part.session_id == session_id,
                        Part.user_id == user_id, Part.message_id == message_id, Part.type == "file"))).all()) if message_id else []
                    if not message_id or {p.data["asset_id"] for p in parts if p.data.get("asset_id")} != set(asset_ids):
                        raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
                            code="asset_origin_unavailable", retryable=False)
                    item = await db.scalar(select(AgentInboxItem).where(AgentInboxItem.session_id == session_id,
                        AgentInboxItem.user_id == user_id, AgentInboxItem.message_id == message_id))
                    # Legacy/direct recovery of an Inbox-backed message must
                    # retain its original key, not create another transfer.
                    origin = await inbox_origin(item) if item is not None else {"message_id": message_id}
            contract = {"origin": origin, "assets": [{"id": a.id, "name": a.name,
                "oss_key": a.oss_key, "mime": a.mime, "size": a.size} for a in assets]}
            return assets, contract

    assets, contract = await load_contract()
    async def validate_sources():
        _, current = await load_contract()
        if request_hash(current) != request_hash(contract):
            raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
                code="asset_source_changed", retryable=False)

    try:
        client = await sandbox_manager.get_client(session_id, user_id=user_id)
        if client is None:
            raise RuntimeError("Sandbox is unavailable")
        container_key = f"{user_id}:{session_id}"
        async def install():
            await ensure_cli(client, container_key)
            return {"installed": True}
        await run_runtime_operation(client, session_id=session_id, user_id=user_id,
            stage="attachment_cli", payload={"script_digest": request_hash(OBX_FILE_SCRIPT)},
            operation=install, before_request=validate_sources)
        landed = []
        for asset, descriptor in zip(assets, contract["assets"]):
            async def transfer_one():
                paths = await deliver(client, container_key, get_oss(), [asset], install_cli=False, **destination)
                from project.workspace import asset_sandbox_path
                if paths != [asset_sandbox_path(user_id, None, asset.name, asset_id=asset.id)]:
                    raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[asset.id])
                return paths[0]
            from sandbox.managed_cache import enabled as managed_cache_enabled
            delivery_key = {"origin": contract["origin"], "asset_id": asset.id}
            if managed_cache_enabled():
                # A later run must reacquire pins and rematerialize after GC;
                # the old effect receipt only certifies its original transfer.
                delivery_key.update(storage="managed_cache_v1", run_fence=run_fence)
            path = await run_runtime_operation(client, session_id=session_id, user_id=user_id,
                stage="attachment_delivery", key=request_hash(delivery_key),
                payload={"origin": contract["origin"], "asset": descriptor},
                operation=transfer_one, before_request=validate_sources)
            landed.append(path)
        return landed
    except TaskSchedulingHeld:
        raise
    except PrivateRuntimeUnavailable as exc:
        raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
            code="private_runtime_unavailable", retryable=False) from exc
    except (AssistantError, EffectLedgerError) as exc:
        # An ambiguous transfer cannot become a bounded automatic retry that
        # overwrites the same file after a restart or a resource transition.
        raise AssetDeliveryError(expected_asset_ids=asset_ids, missing_asset_ids=[],
            code="resource_preparation_unavailable", retryable=False) from exc


async def attach_sandbox_image(
    ctx,
    path: str,
    mime: str,
    size: int,
    name: str | None = None,
    transient: bool = False,
    *,
    relation_kind: str = "file",
    relation_role: str = "result",
    relation_group_id: str | None = None,
    relation_label: str | None = None,
    relation_caption: str | None = None,
    relation_ordinal: int | None = None,
    pin_part: bool = True,
) -> tuple[str, int]:
    """Push a sandbox image to OSS and pin a file part on the current message.

    Shared by view_image and the computer tool's screenshot: the model runs
    in the backend, so the only way it sees a picture that lives on the cloud
    desktop is to move it to OSS (no tunnel bytes) and hand back a presigned
    URL, which loop._to_llm_messages turns into real image content next turn.

    ``pin_part=False`` registers the asset without putting a file part on the
    message: an intermediate artefact (audio extracted for ASR, a trimmed clip)
    becomes addressable by ``asset_id`` without adding a card to the chat.

    Returns (asset_id, verified_size). Raises RuntimeError on any failure —
    callers translate that into a ToolResult error.
    """
    from datetime import datetime, timezone
    from core.identifier import ascending
    from core.oss import get_oss
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from models.message import FilePart, FileRelation
    from session.session import save_part

    oss = get_oss()
    obj_name = name or path.split("/")[-1]
    asset_id = ascending("asset")
    key = f"assets/{ctx.user_id}/{asset_id}/{obj_name}"
    from sandbox.managed_cache import enabled as managed_cache_enabled, stage_output
    managed = managed_cache_enabled()
    if managed:
        # Recovery must be able to identify the owner and destination even if
        # the worker crashes after copying the sole completed local output.
        from session.session import _assert_run_fence
        async with get_db_session() as db:
            await _assert_run_fence(db, ctx.run_fence, session_id=ctx.session_id, user_id=ctx.user_id)
            db.add(FileAsset(id=asset_id, user_id=ctx.user_id, workspace_id=ctx.workspace_id,
                session_id=ctx.session_id, project_id=await _session_project(db, ctx.session_id, ctx.user_id),
                name=obj_name, oss_key=key, mime=mime, size=size, status="pending", source="agent",
                transient=transient, created_at=datetime.now(timezone.utc)))
            await db.commit()
        path = await stage_output(ctx, path, entry_id=asset_id, name=obj_name, size=size,
                                  oss_key=key, mime=mime, oss=oss)
    else:
        # Keyed by the machine, not the conversation.
        await ensure_cli(ctx.sandbox, getattr(ctx.sandbox, "base_url", "") or ctx.session_id)
        put_url = oss.presign_put(key, mime, expires_sec=600, internal=_use_internal_oss(oss))
        push = await ctx.sandbox.execute(
            f'PATH="$HOME/.local/bin:$PATH" obx-file put {shlex.quote(path)} {shlex.quote(put_url)} {shlex.quote(mime)}',
            timeout=120,
        )
        if push.exit_code != 0:
            raise RuntimeError(push.stderr.strip()[:300] or "obx-file put failed")
    head = await oss.head(key)
    if not head:
        raise RuntimeError("Object missing in OSS after upload")
    if managed and head["size"] != size:
        raise RuntimeError("Output retained; OSS size verification failed")
    verified = head["size"] or size
    # The single PUT used here provides a stable content ETag. Multipart
    # validators and legacy uploads without one retain their asset identity.
    etag = (head.get("etag") or "").strip('"').lower()
    fingerprint = (
        {"content_fingerprint": f"oss:{verified}:{etag}"}
        if mime.startswith("image/") and re.fullmatch(r"[0-9a-f]{32}", etag)
        else {}
    )
    from trajectory.artifacts import capture_result_asset_in_tx

    async with get_db_session() as db:
        asset = await db.get(FileAsset, asset_id) if managed else None
        if asset is not None:
            asset.status, asset.size = "ready", verified
        else:
            asset = FileAsset(
                id=asset_id,
                user_id=ctx.user_id,
                workspace_id=getattr(ctx, "workspace_id", None),
                session_id=ctx.session_id,
                # The resource centre files agent output under the same project
                # the conversation runs in.
                project_id=await _session_project(db, ctx.session_id, ctx.user_id),
                name=obj_name,
                oss_key=key,
                mime=mime,
                size=verified,
                status="ready",
                source="agent",
                transient=transient,
                created_at=datetime.now(timezone.utc),
        )
            db.add(asset)
        await capture_result_asset_in_tx(db, ctx, asset)
        await db.commit()

    if managed:
        from sandbox.managed_cache import command as cache_command
        await cache_command(ctx.sandbox, "pending-ack", {"entry_id": asset_id, "size": verified,
                                                       "etag": head.get("etag", "").lower()})

    if not pin_part:
        return asset_id, verified

    part_path = path
    if managed:
        from project.workspace import asset_sandbox_path
        # The pending copy is reclaimed after this run. Future turns reference
        # the stable asset path, which the cache can rematerialize from OSS.
        part_path = asset_sandbox_path(ctx.user_id, asset.project_id, obj_name, asset_id)
    await save_part(
        FilePart(
            id=ascending("part"),
            path=part_path,
            mime_type=mime,
            asset_id=asset_id,
            oss_key=key,
            size=verified,
            transient=transient,
            relation=FileRelation(
                source_part_id=ctx.part_id or None,
                group_id=relation_group_id or (f"tool:{ctx.part_id}" if ctx.part_id else None),
                role=relation_role,
                kind=relation_kind,
                label=relation_label,
                caption=relation_caption,
                # Concurrent shots finish out of order, so attach order is
                # completion order. Without an explicit ordinal the renderer
                # falls back to position and labels the last shot "第 2 段".
                ordinal=relation_ordinal,
                metadata=fingerprint,
            ),
            session_id=ctx.session_id,
            message_id=ctx.message_id,
        ),
        is_new=True,
        user_id=ctx.user_id,
        run_fence=ctx.run_fence,
    )
    return asset_id, verified
