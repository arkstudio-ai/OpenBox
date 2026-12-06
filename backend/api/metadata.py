"""Config and metadata routes."""
from datetime import datetime, timezone
from io import BytesIO
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from auth.middleware import get_current_user, require_admin
from auth.workspace import get_workspace
from pydantic import BaseModel

from core.log import create_logger

log = create_logger("api.metadata")

router = APIRouter(dependencies=[Depends(get_workspace)])


def _sandbox_scope(current_user: dict) -> dict[str, str]:
    """Pass workspace routing when a real request resolved one.

    Keeping the argument absent for direct single-user callers also preserves
    the lightweight test/dev contract of ``get_client_any(user_id=...)``.
    """
    workspace_id = current_user.get("workspace_id")
    return {"workspace_id": workspace_id} if workspace_id else {}


class InstallSkillBody(BaseModel):
    url: str | None = None
    name: str | None = None
    content: str | None = None


class AddMcpServerBody(BaseModel):
    name: str
    type: str = "stdio"
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    timeout: int = 60


@router.get("/config")
async def get_config():
    """Get application configuration."""
    from core.config import get_config
    config = get_config()

    # The context window and vision support are resolved here rather than
    # passed through raw, so the frontend always receives a real number and a
    # real boolean — it has no business re-deriving either from a model id.
    from agent.agent import default_agent_name
    from agent.compaction import get_model_context_limit
    from agent.vision import supports_vision
    from voice.config import enabled as voice_enabled
    from assistant.voice_messages import enabled as voice_input_enabled
    from session.image_pref import options as image_options

    models = _chat_models(
        config,
        context_limit=get_model_context_limit,
        supports_vision=supports_vision,
    )
    for model in models:
        model["compaction"] = _compaction_policy(model["id"], model["variants"])

    return {
        "models": models,
        "default_model": config.model,
        "image_providers": image_options(config),
        "default_agent": default_agent_name(),
        "video_models": _video_models(config),
        "default_video_model": config.video_generation.model,
        "default_video_resolution": config.video_generation.default_resolution,
        "model_tiers": _model_tiers(config),
        # The publish dialog promises different things depending on this: with
        # review on, "an admin will look at it"; with review off, "everyone can
        # see it now". The browser cannot guess which promise is true.
        "skill_store_review": config.skill_store_review,
        # Switched on and holding a key: otherwise the call button is hidden.
        "voice_enabled": voice_enabled(config.voice),
        "voice_input_enabled": voice_input_enabled(config),
    }


def _compaction_policy(model_id: str, variants: list[str]) -> dict:
    """Publish the same input ceiling used by the runtime, including output reserve."""
    from agent.context_budget import threshold_tokens
    from agent.llm import request_output_tokens
    from core.config import get_config

    if not get_config().compaction.auto:
        return {"enabled": False, "threshold": None, "variants": {}}

    def ceiling(variant=None):
        return threshold_tokens(model_id, output_tokens=request_output_tokens(model_id, variant))

    return {
        "enabled": True,
        "threshold": ceiling(),
        "variants": {variant: ceiling(variant) for variant in variants},
    }


def _chat_models(config, *, context_limit, supports_vision) -> list[dict]:
    """Frontend chat-model catalogue with route-owned reasoning controls."""

    from agent.llm import reasoning_profile

    declared = list(config.models or [])
    if not declared:
        profile = reasoning_profile(config.model)
        return [{
            "id": config.model,
            "name": config.model.split("/")[-1],
            "provider": config.model.split("/")[0] if "/" in config.model else "",
            "max_tokens": 200000,
            "context_limit": context_limit(config.model),
            "vision": supports_vision(config.model),
            "variants": list(profile.variants),
            "default_variant": profile.default_variant,
        }]

    rows = []
    for model in declared:
        profile = reasoning_profile(model.id)
        rows.append({
            "id": model.id,
            "name": model.name or model.id.split("/")[-1],
            "provider": model.provider or (model.id.split("/")[0] if "/" in model.id else ""),
            "max_tokens": model.max_tokens,
            "context_limit": context_limit(model.id),
            "vision": supports_vision(model.id),
            "variants": list(profile.variants),
            "default_variant": profile.default_variant,
        })
    return rows


def _model_tiers(config) -> dict:
    """Composer tier presets, resolved to what the picker can actually send.

    The chat variant is checked against the model's reasoning profile here
    rather than in the config validator, because the profile lives with the
    LLM adapter. A variant the model does not accept is dropped to "model
    default" with a warning: a tier must never advertise a strength the
    prompt route would then refuse.
    """
    from agent.llm import validate_reasoning_variant
    from billing.media import quote_generation
    from billing.pricing import catalogue, quote
    from core.model_tiers import video_quality

    rates = catalogue()

    chat = []
    for row in config.model_tiers.chat:
        variant = row.variant
        if variant is not None:
            try:
                variant = validate_reasoning_variant(row.model, variant)
            except ValueError as exc:
                log.warning("model_tiers.chat[%s]: %s; using the model default", row.tier, exc)
                variant = None
        item = {"tier": row.tier, "model": row.model, "variant": variant}
        if config.model_tiers.product_chat:
            item["prices"] = quote(row.model, {"input": 0, "output": 0}, rates=rates).snapshot.get(
                "credits_per_million", {})
        chat.append(item)
    from tool.video_runninghub import MODEL as runninghub_h3
    from tool.video_comfyui import MODEL as comfyui_h3

    offered = {m["id"]: m for m in _video_models(config)}
    product_video = config.model_tiers.product_video
    video = []
    for row in config.model_tiers.video:
        entry = offered.get(row.model)
        if entry is None:
            # Declared but filtered out by allowed_models after validation.
            continue
        resolutions = list(row.resolutions or entry.get("resolutions") or [])
        default = row.resolution or config.video_generation.default_resolution
        if resolutions and default not in resolutions:
            default = resolutions[0]
        # The per-second price beside each resolution comes from the table
        # the estimate bills against, so the picker never promises a number
        # the card then contradicts. Unpriced resolutions are simply blank.
        prices: dict[str, str] = {}
        currency = ""
        for res in resolutions:
            quote = quote_generation(row.model_for(res), res, 1.0, rates=rates)
            if quote.credits is not None:
                prices[res] = format(quote.credits.normalize(), "f")
                currency = quote.snapshot.get("currency", currency)
        video.append({
            "tier": row.tier,
            "model": row.model,
            "label": row.label,
            "description": row.description,
            "resolutions": resolutions,
            "resolution": default,
            "prices": prices,
            "currency": currency,
            **({"models_by_resolution": row.models_by_resolution} if row.models_by_resolution else {}),
            **({"qualities": {res: video_quality(res) for res in resolutions}} if product_video else {}),
            **({"replaces_models": [runninghub_h3]} if not product_video and row.tier == "fast" and row.model == comfyui_h3
               and runninghub_h3 not in offered else {}),
        })

    return {"chat": chat, "video": video, **({"product_chat": True} if config.model_tiers.product_chat else {}),
            **({"product_video": True} if product_video else {})}


def _video_models(config) -> list[dict]:
    """Selectable video models for the composer picker.

    Declared entries are authoritative. When a deployment declares none, the
    single configured default is still returned so the picker always has
    something real to show rather than an empty menu.
    """
    from tool.video_providers import selectable_video_models

    settings = config.video_generation
    if config.model_tiers.product_video:
        models = {model.id: model for model in selectable_video_models(settings)}
        options = {}
        for row in config.model_tiers.video:
            for resolution in row.resolutions:
                model = row.model_for(resolution)
                if model not in models:
                    continue
                entry = models[model]
                option = options.setdefault(model, {
                    "id": model, "name": row.label, "channel": entry.channel,
                    "tier": row.label, "resolutions": [], "max_duration_seconds": entry.max_duration_seconds,
                })
                if row.model == model:
                    option.update(name=row.label, tier=row.label)
                if resolution not in option["resolutions"]:
                    if row.model == model and resolution == row.resolution:
                        option["resolutions"].insert(0, resolution)
                    else:
                        option["resolutions"].append(resolution)
        return list(options.values())
    if not settings.models:
        if settings.model in settings.hidden_models:
            return []
        return [{
            "id": settings.model,
            "name": settings.model,
            "channel": "ark",
            "tier": "",
            "resolutions": [],
            "max_duration_seconds": None,
        }]
    return [
        {
            "id": m.id,
            "name": m.name or m.id,
            "channel": m.channel,
            "tier": m.tier,
            "resolutions": list(m.resolutions or []),
            "max_duration_seconds": m.max_duration_seconds,
        }
        for m in selectable_video_models(settings)
    ]


@router.get("/agent")
async def list_agents():
    """List available agents."""
    from agent.agent import list_agents
    agents = list_agents()
    return [
        {
            "name": a.name,
            "description": a.description,
            "model": a.model or "",
            "temperature": a.temperature,
            "tools": a.tools,
            "mode": a.mode,
            "color": a.color,
        }
        for a in agents
    ]


@router.get("/skill")
async def list_skills(current_user: dict = Depends(get_current_user), surface: Literal["workspace", "assistant"] = "workspace"):
    """List available skills — container and host merged, container winning.

    The same union the agent's skill tool advertises: showing only the
    container's list hid host-side skills that the loop could in fact load.
    Personal skills also have a durable owner snapshot.  Restore missing live
    copies when possible, but keep the library row visible when the sandbox is
    offline or restoration fails so downloads do not disappear with compute.
    """
    from light.video_templates import legacy_skill_names

    user_id = current_user["user_id"]
    workspace_id = current_user.get("workspace_id")
    template_names = set()
    try:
        template_names = await legacy_skill_names(user_id, workspace_id)
    except RuntimeError:
        pass

    def app_skill(item: dict) -> bool:
        return not any(item.get(key) in template_names for key in ("id", "name", "install_dir", "library_id"))

    if surface == "assistant":
        # The fixed entry is passive: desktop discovery/restoration below can
        # provision compute and upload packages. Its mention menu needs only
        # durable catalogue metadata, never a live container scan.
        from skill.skill import list_skills as host_skills
        from skill.user_library import list_owned_skills
        owned = [item for item in await list_owned_skills(user_id, workspace_id) if app_skill(item)]
        entries = {item.name: {"name": item.name, "description": item.description} for item in await host_skills()}
        entries.update({item["name"]: {"name": item["name"], "description": item.get("description", "")} for item in owned})
        return list(entries.values())

    from sandbox.manager import sandbox_manager
    library_available = False
    owned_skills: list[dict] = []
    try:
        from skill.user_library import (
            annotate_installed_skills,
            get_owned_skill,
            list_owned_skills,
        )

        owned_skills = [item for item in await list_owned_skills(user_id, workspace_id) if app_skill(item)]
        library_available = True
    except (ImportError, RuntimeError):
        # Single-user mode deliberately runs without the central database.
        pass

    merged: list[dict] = []
    client = None
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if client:
            container = await client.list_skills()
            if isinstance(container, list):
                # A durable snapshot is the source of truth for a personal
                # package after its per-user sandbox is recreated.  Fetch ZIP
                # bytes only for rows that are actually missing and restorable.
                restored = False
                for owned in owned_skills:
                    owned_dir = owned.get("install_dir")
                    owned_name = owned.get("name")
                    already_live = any(
                        (
                            owned_dir
                            and item.get("install_dir") == owned_dir
                        )
                        or (
                            owned_name
                            and item.get("name") == owned_name
                        )
                        for item in container
                    )
                    if already_live or not owned.get("restore_available"):
                        continue
                    try:
                        snapshot = await get_owned_skill(
                            user_id,
                            owned["id"],
                            workspace_id=workspace_id,
                            include_archive=True,
                        )
                        archive = snapshot.get("archive_data") if snapshot else None
                        install_dir = (snapshot or owned).get("install_dir")
                        if not isinstance(archive, bytes) or not install_dir:
                            continue
                        result = await client.upload_skill_archive(
                            archive,
                            f"{install_dir}.zip",
                            install_dir,
                        )
                        # Keep a truthful fallback if the post-restore rescan
                        # below is temporarily unavailable.
                        container.append({
                            **owned,
                            **(result if isinstance(result, dict) else {}),
                            "name": owned_name or install_dir,
                            "install_dir": install_dir,
                            "source": "container",
                        })
                        restored = True
                    except Exception:
                        # Listing remains useful and the durable row is merged
                        # below; the next refresh gets another recovery chance.
                        continue
                if restored:
                    try:
                        refreshed = await client.list_skills()
                        if isinstance(refreshed, list):
                            container = refreshed
                    except Exception:
                        pass
                merged.extend(item for item in container if app_skill(item))
    except Exception:
        pass

    try:
        from skill.skill import list_skills
        seen = {s.get("name") for s in merged}
        for s in await list_skills():
            if s.name in seen:
                continue
            merged.append({"name": s.name, "description": s.description, "source": s.source})
    except ImportError:
        pass

    if not library_available:
        return merged

    try:
        annotated = await annotate_installed_skills(user_id, merged, workspace_id)
    except RuntimeError:
        return merged

    live_library_ids = {
        item.get("library_id")
        for item in annotated
        if item.get("category") == "personal" and item.get("library_id")
    }
    occupied_keys = {
        item.get("install_dir") or item.get("name")
        for item in annotated
        if item.get("install_dir") or item.get("name")
    }
    library_only: list[dict] = []
    for owned in owned_skills:
        if owned.get("id") in live_library_ids:
            continue
        item = {**owned, "source": "library"}
        # The frontend groups by install_dir. If another live package owns the
        # author's old path (for example a store copy with the same slug), use
        # the durable id as this non-live row's action key so both stay visible.
        key = item.get("install_dir") or item.get("name")
        if key in occupied_keys:
            item["install_dir"] = item["id"]
        library_only.append(item)

    return library_only + annotated


@router.get("/skill/{name}")
async def get_skill(name: str, current_user: dict = Depends(get_current_user)):
    """Get skill details."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if client:
            return await client.get_skill(name)
    except Exception:
        pass
    raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")


async def _notify_admins_of_submission(published: dict, author_id: str) -> None:
    """Tell every admin a submission is waiting for a verdict (§4.7).

    Sent into the *author's* workspace, because that is the space the package
    and its audit trail belong to. Best effort throughout: single-user mode has
    no central database, and nobody's publish should fail because a queue
    notice could not be written.
    """
    try:
        from db.base import get_db_session
        from db.models.user import User
        from db.models.user_skill import UserSkill
        from sqlalchemy import select

        async with get_db_session() as session:
            workspace_id = await session.scalar(
                select(UserSkill.workspace_id).where(UserSkill.id == published["id"])
            )
            if not workspace_id:
                return
            author = (await session.execute(
                select(User).where(User.id == author_id)
            )).scalar_one_or_none()
            admins = list((await session.execute(
                select(User.id).where(
                    User.role == "admin",
                    User.is_active.is_(True),
                    User.is_deleted.is_(False),
                )
            )).scalars())
            version = published.get("published_version")
            body = (
                f"《{published.get('name')}》{f'v{version} ' if version else ''}"
                f"由 {author.username if author else author_id} 提交，等待审核。"
            )
            from notifications.inbox import add_inbox
            for admin_id in admins:
                await add_inbox(
                    session, workspace_id=workspace_id, user_id=admin_id, kind="skill_pending",
                    title="有新的技能待审核", body=body, link={"kind": "admin_skills"},
                    source_key=f"skill:{published['id']}:v{version or 0}:pending",
                )
    except Exception:
        # Including RuntimeError: single-user mode runs without the database
        # that holds both the admin list and the notification.
        pass


@router.post("/skill/{name}/publish")
async def publish_skill(
    name: str,
    request: Request = None,
    current_user: dict = Depends(get_current_user),
):
    """Publish the owner's current personal-skill snapshot to the shared store."""
    from core.config import get_config
    from sandbox.manager import sandbox_manager
    from skill.user_library import (
        annotate_installed_skills,
        get_owned_skill,
        publish_personal_skill,
        upsert_personal_snapshot,
    )

    user_id = current_user["user_id"]
    workspace_id = current_user.get("workspace_id")
    owned = await get_owned_skill(user_id, name, workspace_id=workspace_id)
    if not owned:
        # A filesystem copy is not proof of authorship.  In particular, store
        # installs and manually uploaded archives must never become publishable
        # merely because somebody guessed this endpoint.
        raise HTTPException(status_code=404, detail="Personal skill not found")
    from light.video_templates import is_legacy_skill
    if await is_legacy_skill(owned["id"]):
        raise HTTPException(409, detail={"code": "MEDIA_TEMPLATE_TRIAL_REQUIRED",
                                         "message": "请先在精简版试做，再提交到媒体模板库审核。"})
    client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
    if not client:
        raise HTTPException(status_code=503, detail="No sandbox available")
    try:
        install_dir = owned["install_dir"]
        info = await client.get_skill(install_dir)
        annotated = await annotate_installed_skills(user_id, [info], workspace_id)
        if not annotated or annotated[0].get("category") != "personal":
            raise HTTPException(
                status_code=409,
                detail="The live package is not this user's personal skill",
            )
        archive = await client.download_skill_archive(install_dir)
        await upsert_personal_snapshot(user_id, info, archive, workspace_id)
        published = await publish_personal_skill(
            user_id, install_dir, workspace_id,
            # Both decisions belong to the HTTP layer: the library is told what
            # this deployment and this publisher are, never asked to look.
            review_required=get_config().skill_store_review,
            publisher_is_admin=current_user.get("role") == "admin",
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))

    from audit import record

    await record(
        user_id, workspace_id, "skill.publish", "user_skill", published["id"],
        {"listing": published.get("listing"),
         "version": published.get("published_version")},
        request,
    )
    if published.get("listing") == "pending":
        await _notify_admins_of_submission(published, user_id)
    return published


@router.post("/skill/{name}/withdraw")
async def withdraw_skill(
    name: str,
    request: Request = None,
    current_user: dict = Depends(get_current_user),
):
    """Take the author's own release out of the store, reversibly.

    Only the author's own package: a store install or a manually uploaded
    archive is somebody else's release, and owning a copy is not owning it.
    """
    from audit import record
    from skill.user_library import get_owned_skill, withdraw_personal_skill

    user_id = current_user["user_id"]
    workspace_id = current_user.get("workspace_id")
    owned = await get_owned_skill(user_id, name, workspace_id=workspace_id)
    if not owned:
        raise HTTPException(status_code=404, detail="Personal skill not found")
    try:
        withdrawn = await withdraw_personal_skill(user_id, owned["id"], workspace_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    await record(
        user_id, workspace_id, "skill.withdraw", "user_skill", withdrawn["id"],
        {"version": withdrawn.get("published_version")}, request,
    )
    return withdrawn


@router.get("/skill/{name}/download")
async def download_skill(name: str, current_user: dict = Depends(get_current_user)):
    """Download a user-owned personal skill as a portable ZIP archive."""
    from sandbox.manager import sandbox_manager
    from skill.user_library import (
        annotate_installed_skills,
        get_owned_skill,
        upsert_personal_snapshot,
    )

    user_id = current_user["user_id"]
    workspace_id = current_user.get("workspace_id")
    owned = await get_owned_skill(user_id, name, workspace_id=workspace_id)
    if not owned:
        raise HTTPException(status_code=404, detail="Personal skill not found")
    # Prefer a fresh snapshot so edits made after creation are included. The
    # durable snapshot remains a fallback when the user's sandbox is offline.
    # Refresh only when the live directory is still registered as personal;
    # a store install reusing the same slug must not overwrite the author's
    # durable package.
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if client:
            info = await client.get_skill(owned["install_dir"])
            annotated = await annotate_installed_skills(user_id, [info], workspace_id)
            if annotated and annotated[0].get("category") == "personal":
                archive = await client.download_skill_archive(owned["install_dir"])
                await upsert_personal_snapshot(user_id, info, archive, workspace_id)
    except Exception:
        pass

    row = await get_owned_skill(
        user_id, owned["id"], workspace_id=workspace_id, include_archive=True
    )
    if not row:
        raise HTTPException(status_code=404, detail="Personal skill not found")
    filename = f"{row['name']}.zip"
    disposition = f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}"
    return StreamingResponse(
        BytesIO(row["archive_data"]),
        media_type="application/zip",
        headers={
            "Content-Disposition": disposition,
            "Content-Length": str(row["archive_size"]),
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/skill/install")
async def install_skill(body: InstallSkillBody, current_user: dict = Depends(get_current_user)):
    """Install a skill into the container."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available. Send a message first to create one.")
        return await client.install_skill(
            url=body.url,
            name=body.name,
            content=body.content,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/skill/{name}")
async def uninstall_skill(name: str, current_user: dict = Depends(get_current_user)):
    """Uninstall a skill from the container."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    workspace_id = current_user.get("workspace_id")
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")

        category = None
        target = name
        try:
            from skill.user_library import annotate_installed_skills

            live = await client.get_skill(name)
            if isinstance(live, dict):
                target = live.get("install_dir") or name
                annotated = await annotate_installed_skills(
                    user_id,
                    [{**live, "source": live.get("source") or "container"}],
                    workspace_id,
                )
                if annotated:
                    category = annotated[0].get("category")
        except RuntimeError:
            pass

        result = await client.uninstall_skill(target)
        try:
            if category == "personal":
                from skill.user_library import delete_owned_skill

                await delete_owned_skill(user_id, target, workspace_id)
            elif category == "store":
                from skill.user_library import remove_store_installation

                # Narrowed to skills: an MCP server may carry the same name,
                # and only this caller knows which of the two just went away.
                await remove_store_installation(user_id, target, kind="skill")
        except RuntimeError:
            pass
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/skill/upload")
async def upload_skill_archive(
    file: UploadFile = File(...),
    name: str = Form(""),
    current_user: dict = Depends(get_current_user),
):
    """Install a skill from an uploaded archive (zip/tar/tar.gz/tgz/rar)."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")
        file_bytes = await file.read()
        return await client.upload_skill_archive(file_bytes, file.filename or "archive.zip", name)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def _catalog_install_counts(entries: list[dict]) -> dict[str, int]:
    """How many people installed each code-defined catalogue entry.

    Community entries arrive already counted from the library. Single-user mode
    has no central database, so an unavailable one means "nobody counted" —
    a store that renders beats a store that 500s over a badge.
    """
    ids = [entry["catalog_id"] for entry in entries if entry.get("catalog_id")]
    if not ids:
        return {}
    try:
        from db.base import get_db_session
        from db.models.skill_install import SkillInstall
        from sqlalchemy import func, select

        async with get_db_session() as session:
            rows = (await session.execute(
                select(SkillInstall.catalog_id, func.count(SkillInstall.id))
                .where(SkillInstall.catalog_id.in_(ids))
                .group_by(SkillInstall.catalog_id)
            )).all()
        return {catalog_id: int(count or 0) for catalog_id, count in rows}
    except (ImportError, RuntimeError):
        return {}


def _shelf_order(entries: list[dict]) -> list[dict]:
    """Featured first, then what people actually install, then newest.

    Two stable passes rather than one composite key: dates sort as strings and
    cannot be negated, and an entry that lives in code has no publication date
    to sort by at all — it lands after everything dated instead of pretending
    to be the oldest thing in the store.
    """
    ordered = sorted(entries, key=lambda e: e.get("title") or e.get("name") or "")
    ordered.sort(key=lambda e: e.get("published_at") or "", reverse=True)
    ordered.sort(key=lambda e: (
        0 if e.get("featured") else 1, -int(e.get("installs_count") or 0),
    ))
    return ordered


@router.get("/catalog")
async def get_catalog(current_user: dict = Depends(get_current_user)):
    """The skill store's catalogue, annotated with what is already installed.

    Installed state is resolved here rather than in the browser: the store and
    the "mine" tab would otherwise each derive it from two lists and drift.
    """
    from skill.catalog import LISTED, load_catalog
    from sandbox.manager import sandbox_manager

    user_id = current_user["user_id"]
    catalog = await load_catalog()
    # Only what is on the shelf (§4.5.3). Dependency resolution deliberately
    # reads the unfiltered catalogue instead (skill.catalog.catalog_index), so
    # delisting a server does not break every skill that declares it.
    counts = await _catalog_install_counts(catalog["skills"] + catalog["mcp"])
    for key in ("skills", "mcp"):
        catalog[key] = [
            {**entry, "installs_count": counts.get(entry.get("catalog_id"), 0)}
            for entry in catalog[key]
            if entry.get("listing", LISTED) == LISTED
        ]
    try:
        from skill.user_library import list_published_catalog_entries

        catalog["skills"].extend(await list_published_catalog_entries())
    except RuntimeError:
        pass

    installed_skills: set[str] = set()
    installed_mcp: set[str] = set()
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if client:
            for s in await client.list_skills() or []:
                if s.get("name"):
                    installed_skills.add(s["name"])
                if s.get("install_dir"):
                    installed_skills.add(s["install_dir"])
            for m in await client.list_mcp_servers() or []:
                if m.get("name"):
                    installed_mcp.add(m["name"])
    except Exception:
        # An unreachable sandbox still leaves a browsable store; entries just
        # cannot say whether they are installed yet.
        pass

    for entry in catalog["mcp"]:
        entry["installed"] = entry["name"] in installed_mcp
    for entry in catalog["skills"]:
        entry["installed"] = (
            entry["name"] in installed_skills
            or entry.get("install", {}).get("name") in installed_skills
        )
        # Tell the browser which dependencies are still missing so the install
        # dialog can offer them, rather than making it join two lists itself.
        entry["missing_mcp"] = [
            dep for dep in entry.get("requires_mcp", []) if dep not in installed_mcp
        ]

    catalog["skills"] = _shelf_order(catalog["skills"])
    catalog["mcp"] = _shelf_order(catalog["mcp"])
    return catalog


async def _record_catalog_provenance(
    *, user_id: str, catalog_id: str, kind: str, name: str, install_dir: str, rollback,
) -> None:
    """Record who installed a catalogue entry, or undo the install.

    Provenance is what the store counts installs with and what uninstall
    removes, so an install nobody recorded is one that quietly stops existing
    for everything except the sandbox. Same discipline as the community branch:
    if it cannot be written, the package does not stay behind pretending to be
    accounted for.

    ``RuntimeError`` is the exception, and it means "no database": single-user
    mode runs without one by design, and refusing every catalogue install there
    would be a worse answer than installing without provenance nobody reads.
    """
    try:
        from skill.user_library import record_store_installation

        await record_store_installation(
            user_id=user_id, catalog_id=catalog_id, kind=kind,
            name=name, install_dir=install_dir,
        )
    except (ImportError, RuntimeError):
        return
    except Exception as exc:
        rollback_error = None
        try:
            await rollback()
        except Exception as rollback_exc:
            rollback_error = str(rollback_exc)
        detail = (
            f"'{name}' was installed, but store provenance could not be recorded "
            f"({exc})."
        )
        detail += (
            f" Rollback of '{install_dir}' also failed: {rollback_error}"
            if rollback_error
            else f" The install of '{install_dir}' was rolled back."
        )
        raise HTTPException(status_code=500, detail=detail) from exc


class InstallCatalogBody(BaseModel):
    id: str
    kind: str = "skill"
    #: Catalogue MCP ids to install alongside a skill.
    with_mcp: list[str] = []
    #: Values for entries that declare required_env, keyed by server id.
    env: dict[str, dict[str, str]] = {}


@router.post("/catalog/install")
async def install_from_catalog(
    body: InstallCatalogBody, current_user: dict = Depends(get_current_user),
):
    """Install one catalogue entry, plus any MCP servers it was asked to bring.

    Dependencies install first: a skill whose server is missing loads fine and
    then fails at its first tool call, which reads as a broken skill rather
    than a missing dependency.
    """
    from skill.catalog import LISTED, catalog_entry_id, catalog_index, shelf_index
    from sandbox.manager import sandbox_manager

    user_id = current_user["user_id"]
    workspace_id = current_user.get("workspace_id")
    from skill.catalog_admin import dependency_index
    index = await dependency_index(catalog_index())

    community_row: dict | None = None
    entry: dict | None = None
    if body.kind == "skill" and body.id.startswith("community:"):
        from skill.user_library import get_published_skill

        community_row = await get_published_skill(body.id, include_archive=True)
        if not community_row:
            raise HTTPException(status_code=404, detail="Published skill not found")
    else:
        # The requested entry resolves through the shelf, not the raw code
        # index: delisting stops new installs as well as display (§4.4), and
        # anyone holding a catalog_id from a cached store page or an install
        # badge could otherwise install what an operator just took down. Only
        # the `with_mcp` dependencies below are exempt, and only because a
        # skill whose server is missing is broken in a harder-to-read way.
        entry = (await shelf_index()).get(f"{body.kind}:{body.id}")
        if not entry:
            raise HTTPException(
                status_code=404,
                detail=f"Unknown catalog entry: {body.kind}:{body.id}",
            )
        if entry.get("listing", LISTED) != LISTED:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"'{entry.get('title') or entry.get('name') or body.id}' is no "
                    "longer available in the store."
                ),
            )

    for dep_id in body.with_mcp:
        if f"mcp:{dep_id}" not in index:
            raise HTTPException(409, detail=f"MCP dependency '{dep_id}' was deleted or is unavailable")

    client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
    if not client:
        raise HTTPException(status_code=503, detail="No sandbox available")

    installed: list[dict] = []

    async def install_mcp(mcp_entry: dict) -> dict:
        config = {k: v for k, v in mcp_entry["config"].items()}
        supplied = body.env.get(mcp_entry["id"], {})
        if supplied:
            config["env"] = {**(config.get("env") or {}), **supplied}
        await client.add_mcp_server(name=mcp_entry["name"], config=config)
        # Connect immediately: a configured-but-unconnected server contributes
        # no tools, so the skill that needed it is still broken.
        try:
            await client.connect_mcp(mcp_entry["name"])
            status = "connected"
            error = None
        except Exception as e:
            status = "error"
            error = str(e)
        # An MCP server is addressed by its name; that is also the "directory"
        # a second install of the same name would replace.
        await _record_catalog_provenance(
            user_id=user_id,
            catalog_id=catalog_entry_id("mcp", mcp_entry["id"]),
            kind="mcp",
            name=mcp_entry["name"],
            install_dir=mcp_entry["name"],
            rollback=lambda: client.remove_mcp_server(mcp_entry["name"]),
        )
        return {"kind": "mcp", "id": mcp_entry["id"], "name": mcp_entry["name"],
                "status": status, "error": error}

    # Dependencies install before either a built-in or community skill.  The
    # V2 install dialog submits catalogue MCP ids in ``with_mcp`` for both.
    for dep_id in body.with_mcp:
        dep = index.get(f"mcp:{dep_id}")
        if dep:
            installed.append(await install_mcp(dep))

    # Community entries are immutable database snapshots, not URLs supplied by
    # their authors. Resolve by opaque id and install the reviewed ZIP directly
    # into this user's sandbox.
    if body.kind == "skill" and body.id.startswith("community:"):
        from skill.user_library import (
            annotate_installed_skills,
            record_store_installation,
        )

        row = community_row
        assert row is not None

        existing = await client.list_skills() or []
        conflict = next(
            (
                item
                for item in existing
                if (
                    item.get("install_dir") == row["install_dir"]
                    or item.get("name") == row["name"]
                )
            ),
            None,
        )
        if conflict:
            # list_skills is already scoped to the sandbox. Older scanners did
            # not emit source, so normalize that omission before provenance
            # annotation instead of turning an exact retry into a false 409.
            annotated = await annotate_installed_skills(
                user_id,
                [{**conflict, "source": conflict.get("source") or "container"}],
                workspace_id,
            )
            provenance = annotated[0] if annotated else {}
            if (
                provenance.get("category") == "store"
                and provenance.get("catalog_id") == body.id
            ):
                installed.append({
                    "kind": "skill",
                    "id": body.id,
                    "name": row["name"],
                    "status": "installed",
                })
                return {"ok": True, "installed": installed}
            raise HTTPException(
                status_code=409,
                detail=f"A skill named '{row['name']}' is already installed; remove it before installing this store copy.",
            )

        result = await client.upload_skill_archive(
            row["archive_data"],
            f"{row['install_dir']}.zip",
            row["install_dir"],
        )
        reported_dir = result.get("install_dir") if isinstance(result, dict) else None
        installed_dir = (
            reported_dir
            if isinstance(reported_dir, str) and reported_dir
            else row["install_dir"]
        )
        try:
            await record_store_installation(
                user_id=user_id,
                catalog_id=row["catalog_id"],
                name=row["name"],
                install_dir=installed_dir,
            )
        except Exception as exc:
            rollback_error = None
            try:
                await client.uninstall_skill(installed_dir)
            except Exception as rollback_exc:
                rollback_error = str(rollback_exc)
            if rollback_error:
                detail = (
                    "The skill archive was uploaded, but store provenance could not be "
                    f"recorded ({exc}). Rollback of '{installed_dir}' also failed: "
                    f"{rollback_error}"
                )
            else:
                detail = (
                    "The skill archive was uploaded, but store provenance could not be "
                    f"recorded ({exc}). The uploaded package '{installed_dir}' was rolled back."
                )
            raise HTTPException(status_code=500, detail=detail) from exc
        installed.append({
            "kind": "skill",
            "id": body.id,
            "name": row["name"],
            "status": "installed",
        })
        return {"ok": True, "installed": installed}

    assert entry is not None

    if body.kind == "mcp":
        installed.append(await install_mcp(entry))
    else:
        spec = entry.get("install", {})
        if entry.get("has_archive"):
            from skill.catalog_admin import archive_bytes
            data = await archive_bytes(entry["catalog_id"])
            if data is None:
                raise HTTPException(409, detail="Store package is unavailable; refresh the store")
            existing = await client.list_skills() or []
            if any((item.get("install_dir") or item.get("name")) == entry["name"] for item in existing):
                raise HTTPException(409, detail="Skill already exists; uninstall it before installing this release")
            result = await client.upload_skill_archive(data, f"{entry['name']}.zip", entry["name"])
        else:
            result = await client.install_skill(
                url=spec.get("url"), name=spec.get("name"), content=spec.get("content"),
            )
        reported = result if isinstance(result, dict) else {}
        installed_name = reported.get("name") or entry["name"]
        installed_dir = (
            reported.get("install_dir") or spec.get("name") or installed_name
        )
        await _record_catalog_provenance(
            user_id=user_id,
            catalog_id=catalog_entry_id("skill", entry["id"]),
            kind="skill",
            name=installed_name,
            install_dir=installed_dir,
            rollback=lambda: client.uninstall_skill(installed_dir),
        )
        installed.append({"kind": "skill", "id": entry["id"],
                          "name": installed_name, "status": "installed"})

    return {"ok": True, "installed": installed}


@router.get("/command")
async def list_commands():
    """List available slash commands."""
    try:
        from command.command import list_commands
        return await list_commands()
    except ImportError:
        return []


@router.get("/mcp")
async def get_mcp_status(current_user: dict = Depends(get_current_user)):
    """Get MCP server status (from container)."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if client:
            return await client.list_mcp_servers()
    except Exception:
        pass
    return []


@router.post("/mcp")
async def add_mcp_server(body: AddMcpServerBody, current_user: dict = Depends(get_current_user)):
    """Add a new MCP server configuration to the container."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")
        config = body.model_dump(exclude={"name"}, exclude_none=True)
        return await client.add_mcp_server(name=body.name, config=config)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/mcp/{name}")
async def remove_mcp_server(name: str, current_user: dict = Depends(get_current_user)):
    """Remove an MCP server from the container."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")
        result = await client.remove_mcp_server(name)
        try:
            from skill.user_library import remove_store_installation

            # A store-installed server leaves provenance behind; the install
            # count and the console's install list would otherwise keep
            # claiming this user still has it.
            await remove_store_installation(user_id, name, kind="mcp")
        except (ImportError, RuntimeError):
            pass
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/mcp/{name}/connect")
async def connect_mcp(name: str, current_user: dict = Depends(get_current_user)):
    """Connect to an MCP server in the container."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")
        return await client.connect_mcp(name)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/mcp/{name}/disconnect")
async def disconnect_mcp(name: str, current_user: dict = Depends(get_current_user)):
    """Disconnect from an MCP server in the container."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")
        return await client.disconnect_mcp(name)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/mcp/{name}/refresh")
async def refresh_mcp(name: str, current_user: dict = Depends(get_current_user)):
    """Refresh tools/resources/prompts for a connected MCP server."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")
        result = await client.refresh_mcp_server(name)
        if result.get("tools_changed"):
            from bus import bus
            bus.publish("mcp.tools_changed", {"userId": user_id, "server": name, "tools": result.get("tools", 0)})
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/mcp/resources")
async def list_mcp_resources(current_user: dict = Depends(get_current_user)):
    """List all MCP resources from connected servers."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if client:
            return await client.list_mcp_resources()
    except Exception:
        pass
    return []


class ReadResourceBody(BaseModel):
    server: str
    uri: str


@router.post("/mcp/resources/read")
async def read_mcp_resource(body: ReadResourceBody, current_user: dict = Depends(get_current_user)):
    """Read a specific MCP resource."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")
        return await client.read_mcp_resource(body.server, body.uri)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/mcp/prompts")
async def list_mcp_prompts(current_user: dict = Depends(get_current_user)):
    """List all MCP prompts from connected servers."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if client:
            return await client.list_mcp_prompts()
    except Exception:
        pass
    return []


class GetPromptBody(BaseModel):
    server: str
    name: str
    arguments: dict | None = None


@router.post("/mcp/prompts/get")
async def get_mcp_prompt(body: GetPromptBody, current_user: dict = Depends(get_current_user)):
    """Get a specific MCP prompt."""
    from sandbox.manager import sandbox_manager
    user_id = current_user["user_id"]
    try:
        client = await sandbox_manager.get_client_any(user_id=user_id, **_sandbox_scope(current_user))
        if not client:
            raise HTTPException(status_code=503, detail="No sandbox available")
        return await client.get_mcp_prompt(body.server, body.name, body.arguments)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ─── MCP OAuth (F8) ── PKCE + Dynamic Registration + Auto-Discovery ──

# In-memory state for pending OAuth flows
_oauth_pending: dict[str, dict] = {}  # state -> {server_name, user_id, code_verifier, oauth_config}


class McpOAuthStartBody(BaseModel):
    server_name: str


@router.post("/mcp/oauth/start")
async def start_mcp_oauth(
    body: McpOAuthStartBody,
    current_user: dict = Depends(get_current_user),
):
    """Initiate OAuth flow for an MCP server. Returns the authorize URL.

    Supports:
    - Manual OAuth config (client_id, client_secret, etc.)
    - Auto-discovery via /.well-known/oauth-authorization-server (RFC 8414)
    - Dynamic client registration (RFC 7591) if discovery reveals registration_endpoint
    - PKCE (RFC 7636) for enhanced security
    """
    from core.config import get_config
    from core.identifier import generate_id
    from mcp.oauth_provider import (
        OAuthConfig, build_authorize_url, generate_pkce,
        discover_oauth_metadata, dynamic_register,
    )

    config = get_config()
    mcp_config = config.mcp.get(body.server_name)
    if not mcp_config:
        raise HTTPException(404, f"MCP server '{body.server_name}' not configured")

    redirect_uri = f"http://localhost:{config.port}/api/agent/mcp/oauth/callback"
    oauth_cfg = getattr(mcp_config, "oauth", None)

    # If no OAuth config but server has a URL, try auto-discovery
    if (not oauth_cfg or not isinstance(oauth_cfg, dict)) and mcp_config.url:
        metadata = await discover_oauth_metadata(mcp_config.url)
        if metadata and "authorization_endpoint" in metadata:
            reg_endpoint = metadata.get("registration_endpoint")
            if reg_endpoint:
                # Dynamic client registration (RFC 7591)
                reg_result = await dynamic_register(reg_endpoint, redirect_uri)
                oauth_cfg = {
                    "client_id": reg_result["client_id"],
                    "client_secret": reg_result.get("client_secret", ""),
                    "authorize_url": metadata["authorization_endpoint"],
                    "token_url": metadata["token_endpoint"],
                    "scope": " ".join(metadata.get("scopes_supported", [])),
                }
            else:
                raise HTTPException(400,
                    f"Server requires OAuth but no client_id configured and no registration endpoint available")
        elif not metadata:
            raise HTTPException(400, f"MCP server '{body.server_name}' has no OAuth configuration")

    if not oauth_cfg or not isinstance(oauth_cfg, dict):
        raise HTTPException(400, f"MCP server '{body.server_name}' has no OAuth configuration")

    # Generate PKCE pair
    code_verifier, code_challenge = generate_pkce()

    state = generate_id()
    _oauth_pending[state] = {
        "server_name": body.server_name,
        "user_id": current_user["user_id"],
        "code_verifier": code_verifier,
        "oauth_config": oauth_cfg,  # Store for callback (may be from dynamic registration)
    }

    oa = OAuthConfig(
        client_id=oauth_cfg["client_id"],
        client_secret=oauth_cfg.get("client_secret", ""),
        authorize_url=oauth_cfg["authorize_url"],
        token_url=oauth_cfg["token_url"],
        redirect_uri=oauth_cfg.get("redirect_uri", redirect_uri),
        scope=oauth_cfg.get("scope", ""),
    )
    url = build_authorize_url(oa, state, code_challenge=code_challenge)
    return {"authorize_url": url, "state": state}


@router.get("/mcp/oauth/callback")
async def mcp_oauth_callback(code: str, state: str):
    """Handle OAuth callback, exchange code for token (with PKCE verifier)."""
    from core.config import get_config
    from mcp.oauth_provider import OAuthConfig, exchange_code

    pending = _oauth_pending.pop(state, None)
    if not pending:
        raise HTTPException(400, "Invalid or expired OAuth state")

    server_name = pending["server_name"]
    user_id = pending["user_id"]
    code_verifier = pending.get("code_verifier")
    oauth_cfg = pending.get("oauth_config")

    config = get_config()

    # Use stored oauth_cfg (may be from dynamic registration)
    if not oauth_cfg:
        mcp_config = config.mcp.get(server_name)
        if not mcp_config:
            raise HTTPException(404, f"MCP server '{server_name}' not found")
        oauth_cfg = getattr(mcp_config, "oauth", None) or {}

    redirect_uri = f"http://localhost:{config.port}/api/agent/mcp/oauth/callback"
    oa = OAuthConfig(
        client_id=oauth_cfg["client_id"],
        client_secret=oauth_cfg.get("client_secret", ""),
        authorize_url=oauth_cfg["authorize_url"],
        token_url=oauth_cfg["token_url"],
        redirect_uri=oauth_cfg.get("redirect_uri", redirect_uri),
        scope=oauth_cfg.get("scope", ""),
    )

    token = await exchange_code(oa, code, server_name, user_id, code_verifier=code_verifier)

    try:
        from bus.bus import publish_toast
        publish_toast(user_id, "success", f"MCP server '{server_name}' authorized via OAuth")
    except Exception:
        pass

    return {
        "ok": True,
        "server_name": server_name,
        "message": "OAuth authorization successful. You can close this window.",
    }
