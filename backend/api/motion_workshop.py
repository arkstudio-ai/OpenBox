"""Creative-team access to private motion workshop drafts."""
from fastapi import APIRouter, Depends

from api.light import _scope
from api.media_templates import checked
from auth.middleware import get_current_user
from auth.workspace import get_workspace
from light import motion_workshop as workshop, motion_workshop_assist as assistant, motion_workshop_chat as conversation

router = APIRouter(prefix="/api/media-templates/workshop", tags=["media-templates"],
                   dependencies=[Depends(get_workspace)])


@router.get("")
async def drafts(user=Depends(get_current_user)):
    return {"items": await checked(workshop.list_drafts(*_scope(user)))}


@router.post("", status_code=201)
async def create(body: workshop.CreateDraft, user=Depends(get_current_user)):
    return await checked(workshop.create(*_scope(user), body))


@router.get("/{draft_id}")
async def get(draft_id: str, user=Depends(get_current_user)):
    return await checked(workshop.get(*_scope(user), draft_id))


@router.patch("/{draft_id}")
async def edit(draft_id: str, body: workshop.EditDraft, user=Depends(get_current_user)):
    return await checked(workshop.edit(*_scope(user), draft_id, body))


@router.delete("/{draft_id}", status_code=204)
async def delete(draft_id: str, user=Depends(get_current_user)):
    _, workspace_id = _scope(user)
    await checked(workshop.delete(user, workspace_id, draft_id))


@router.post("/{draft_id}/actions")
async def action(draft_id: str, body: workshop.DraftAction, user=Depends(get_current_user)):
    return await checked(workshop.action(*_scope(user), draft_id, body))


@router.get("/{draft_id}/samples/{sample_id}/preview")
async def preview_sample(draft_id: str, sample_id: str, segment: int | None = None, user=Depends(get_current_user)):
    """What generating this sample would send to the video model; nothing is sent or charged."""
    return await checked(workshop.preview_sample(*_scope(user), draft_id, sample_id, segment))


@router.post("/{draft_id}/assist")
async def assist(draft_id: str, body: assistant.Assist, user=Depends(get_current_user)):
    """Options from the author's description, or the picked option written out as form content."""
    return await checked(assistant.assist(*_scope(user), draft_id, body))


@router.post("/{draft_id}/chat")
async def chat(draft_id: str, body: conversation.Chat, user=Depends(get_current_user)):
    """One more turn of the author's conversation about this draft; may carry content for the form."""
    return await checked(conversation.chat(*_scope(user), draft_id, body))
