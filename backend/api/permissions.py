"""Permission routes of the release before approval cards, kept for its clients until D2.

Tool approvals are question cards (``question.approvals``), answered through
``/api/agent/question``. No permission request is open any more: the list is
empty and a request id is never found (docs/plans/durable-approvals.md, 事件与接口).
"""
from fastapi import APIRouter, Depends, HTTPException

from auth.middleware import get_current_user

router = APIRouter(dependencies=[Depends(get_current_user)])


@router.get("/permission")
async def list_permissions():
    return []


@router.get("/permission/{request_id}")
async def get_permission(request_id: str):
    raise HTTPException(404, "Permission request not found")


@router.post("/permission/{request_id}")
async def reply_permission(request_id: str):
    raise HTTPException(404, "Permission request not found")
