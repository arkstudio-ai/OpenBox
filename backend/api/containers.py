import json

from fastapi import APIRouter, Depends, HTTPException
from sse_starlette.sse import EventSourceResponse

from auth.middleware import get_current_user, require_admin
from auth.workspace import get_workspace
from sandbox import provider
from models.container import (
    ContainerInfo,
    ContainerListResponse,
    CreateContainerRequest,
    ImageStatusResponse,
    SuccessResponse,
)

router = APIRouter(
    prefix="/api/containers",
    tags=["containers"],
    dependencies=[Depends(get_workspace)],
)


def _owner_id(current_user: dict) -> str:
    return current_user.get("workspace_id") or current_user["user_id"]


@router.get("/sandbox-image/status", response_model=ImageStatusResponse)
async def check_sandbox_image(current_user: dict = Depends(require_admin)):
    image = provider.config.sandbox_image
    exists = provider.image_exists(image)
    return ImageStatusResponse(exists=exists, image=image)


@router.post("/sandbox-image/build")
async def build_sandbox_image(current_user: dict = Depends(require_admin)):
    if not provider.supports_build:
        async def not_supported():
            yield {"data": json.dumps({"step": "error", "message": "Image build not supported in this provider"})}
        return EventSourceResponse(not_supported())

    async def event_stream():
        async for event in provider.build_sandbox_image():
            yield {"data": json.dumps(event)}

    return EventSourceResponse(event_stream())


@router.post("", response_model=ContainerInfo, status_code=201)
async def create_container(req: CreateContainerRequest, current_user: dict = Depends(get_current_user)):
    from auth.quota import check_container_quota
    from core.config import get_config
    user_id = current_user["user_id"]
    config = get_config()

    if provider.routes_per_user:
        from sandbox.entitlement import require_sandbox_subscription
        await require_sandbox_subscription(_owner_id(current_user))
        raise HTTPException(status_code=409, detail={"code": "DESKTOP_MANAGED_BY_SUBSCRIPTION",
            "message": "付费成功后云电脑会自动开通，请查看无影云开通进度。"})

    existing_list = provider.get_containers_for_user(user_id)
    if existing_list:
        raise HTTPException(status_code=409, detail="Each user can only have one container")

    await check_container_quota(user_id, config)
    try:
        return await provider.create_container(req.name, req.image, req.project_id, user_id)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("", response_model=ContainerListResponse)
async def list_containers(current_user: dict = Depends(get_current_user)):
    if provider.routes_per_user:
        from sandbox.entitlement import SandboxSubscriptionRequired
        from sandbox.wuying_desktop_service import DesktopNotReady
        try:
            container = await provider.resolve_user_container(_owner_id(current_user))
        except (SandboxSubscriptionRequired, DesktopNotReady):
            container = None
        containers = [container] if container else []
        return ContainerListResponse(containers=containers, total=len(containers))
    containers = provider.get_containers_for_user(current_user["user_id"])
    return ContainerListResponse(containers=containers, total=len(containers))


@router.get("/admin/all")
async def list_all_containers(current_user: dict = Depends(require_admin)):
    """List all containers across all users (admin only)."""
    from db.base import get_db_session
    from db.models.container import Container as ContainerORM
    from sqlalchemy import select
    try:
        async with get_db_session() as db:
            result = await db.execute(
                select(ContainerORM)
                .where(ContainerORM.is_deleted == False)  # noqa: E712
                .order_by(ContainerORM.created_at.desc())
            )
            rows = result.scalars().all()
            return [
                {
                    "id": r.id,
                    "user_id": r.user_id,
                    "project_id": r.project_id,
                    "docker_id": r.docker_id,
                    "host": r.host,
                    "name": r.name,
                    "status": r.status,
                    "image": r.image,
                    "port": r.port,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                }
                for r in rows
            ]
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to query containers: {e}")


@router.get("/{container_id}", response_model=ContainerInfo)
async def get_container(container_id: str, current_user: dict = Depends(get_current_user)):
    try:
        return await provider.get_container(
            container_id, user_id=_owner_id(current_user)
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="Container not found")
    except PermissionError:
        raise HTTPException(status_code=403, detail="Forbidden")


@router.delete("/{container_id}", response_model=SuccessResponse)
async def delete_container(container_id: str, current_user: dict = Depends(get_current_user)):
    try:
        await provider.delete_container(
            container_id, user_id=_owner_id(current_user)
        )
        return SuccessResponse(message="Container deleted")
    except ValueError:
        raise HTTPException(status_code=404, detail="Container not found")
    except PermissionError:
        raise HTTPException(status_code=403, detail="Forbidden")


@router.post("/{container_id}/stop", response_model=SuccessResponse)
async def stop_container(container_id: str, current_user: dict = Depends(get_current_user)):
    try:
        await provider.stop_container(
            container_id, user_id=_owner_id(current_user)
        )
        return SuccessResponse(message="Container stopped")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError:
        raise HTTPException(status_code=403, detail="Forbidden")


@router.post("/{container_id}/start", response_model=SuccessResponse)
async def start_container(container_id: str, current_user: dict = Depends(get_current_user)):
    try:
        await provider.start_container(
            container_id, user_id=_owner_id(current_user)
        )
        return SuccessResponse(message="Container started")
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError:
        raise HTTPException(status_code=403, detail="Forbidden")


@router.get("/{container_id}/ports")
async def get_listening_ports(container_id: str, current_user: dict = Depends(get_current_user)):
    """Detect TCP ports with services listening inside the container."""
    try:
        resp = await provider.forward_to_container(
            container_id, "GET", "/listening_ports",
            user_id=_owner_id(current_user), timeout=5.0,
        )
        return resp.json()
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except PermissionError:
        raise HTTPException(status_code=403, detail="Forbidden")
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to query ports: {e}")
