"""Session routes: CRUD + messages + agent control."""
import asyncio
import logging
import time
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints, field_validator

from auth.middleware import get_current_user
from auth.workspace import get_workspace
from auth.quota import check_session_quota, check_concurrent_agents
from core.config import get_config
from session import session as session_mod
from models.message import SessionStatus
from assistant.steering import ExpectedRun
from assistant.session_control import StopBody

_background_tasks = set()  # prevent GC of background tasks

router = APIRouter(dependencies=[Depends(get_workspace)])

_ACTIVE_SESSION_STATUSES = {SessionStatus.BUSY, SessionStatus.COMPACTING}
ReasoningVariant = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=32),
]


class CreateSessionBody(BaseModel):
    model: str = ""
    agent: str = "build"
    variant: ReasoningVariant | None = None
    title: str | None = None
    #: Project the session runs in. Accepts an id or a slug; omitting it files
    #: the session under the user's default project.
    project_id: str | None = None


class PromptBody(BaseModel):
    text: str = Field(min_length=1, max_length=65_536)
    agent: str | None = None
    model: str | None = None
    model_selected: bool | None = None
    #: Video model picked in the composer. Recorded on the session so the
    #: video tools can read it when the agent reaches them; a segment then
    #: freezes it at submission, leaving in-flight work untouched.
    video_model: str | None = None
    video_resolution: str | None = None
    #: Omitted keeps the conversation selection; explicit null clears it and
    #: returns to the selected model's advertised default.
    variant: ReasoningVariant | None = None
    voice_asset_id: str | None = Field(default=None, min_length=1, max_length=64)
    client_message_id: str | None = Field(default=None, max_length=64)
    #: Omission preserves main's send contract (new sends preempt). Explicit
    #: followup queues, steer joins a live step, and inject never wakes idle work.
    delivery: Literal["followup", "steer", "inject"] | None = None
    expected_task_revision: int | None = Field(default=None, ge=1, strict=True)
    expected_run: ExpectedRun | None = None
    # {"type": "json_schema", "schema": {...}} to require a structured answer.
    format: dict | None = None
    #: Ready file_assets ids — pulled from OSS into the sandbox before the
    #: agent loop starts, and attached to the user message as file parts.
    attachments: list[str] | None = Field(default=None, max_length=32)

    @field_validator("client_message_id")
    @classmethod
    def _reserve_platform_message_ids(cls, value: str | None) -> str | None:
        if value and value.startswith(("sjr:", "tabort:", "vjob:")):
            raise ValueError("client_message_id uses a platform-reserved prefix")
        return value

    @field_validator("attachments")
    @classmethod
    def _validate_attachment_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if any(not asset_id or len(asset_id) > 64 for asset_id in value):
            raise ValueError("attachment ids must be 1..64 characters")
        if len(set(value)) != len(value):
            raise ValueError("attachment ids must be unique")
        return value


class BatchDeleteSessionsBody(BaseModel):
    session_ids: list[Annotated[str, StringConstraints(min_length=1, max_length=64)]] = Field(
        min_length=1, max_length=100,
    )


class UpdateSessionBody(BaseModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)] | None = None
    agent: str | None = None
    model: str | None = None
    variant: ReasoningVariant | None = None
    #: The video model this conversation generates with. Independent of
    #: `model`: segments snapshot it at submission, so a switch only reaches
    #: work not yet started.
    video_model: str | None = None
    video_resolution: str | None = None


class CommandBody(BaseModel):
    command: str
    arguments: str | None = None


async def _reserve_prompt_run(session_id: str, user_id: str, *, require_unlinked: bool = False):
    """Reserve one driver before the prompt is accepted.

    Reservation happens synchronously, before the user message and before the
    background task wake.  Concurrent prompts therefore cannot both observe
    ``idle`` and start independent loops.  A later prompt preempts the current
    generation and retries the fenced claim.
    """
    from agent.driver import (
        DriverBusyError,
        DriverQuotaExceededError,
        DriverRecoveryRequiredError,
        reserve_run,
    )
    from session.status import discard_pending_abort
    from assistant.policy import AssistantError

    # An old stop with no owner belongs to work the user has moved on from.
    discard_pending_abort(session_id)
    deadline = time.monotonic() + 20.0
    while True:
        try:
            return await reserve_run(session_id, user_id, **({"require_unlinked": True} if require_unlinked else {}))
        except AssistantError as exc:
            if exc.code != "ASSISTANT_LINK_CHANGED":
                raise
            raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}) from exc
        except DriverQuotaExceededError as exc:
            raise HTTPException(
                429,
                detail={
                    "code": "CONCURRENT_AGENT_QUOTA_EXCEEDED",
                    "message": (
                        "Concurrent agent quota exceeded: "
                        f"{exc.used}/{exc.limit} agents running."
                    ),
                    "used": exc.used,
                    "limit": exc.limit,
                },
                headers={"X-Error-Code": "CONCURRENT_AGENT_QUOTA_EXCEEDED"},
            ) from exc
        except DriverRecoveryRequiredError as exc:
            # An expired non-idle marker is the only durable identity of the
            # interrupted turn. Repair it under an exact recovery claim before
            # accepting a replacement prompt; never overwrite it in reserve.
            if time.monotonic() >= deadline:
                raise HTTPException(
                    409,
                    "The previous agent run still needs recovery; retry shortly.",
                )
            from agent.recovery import repair_interrupted_session

            await repair_interrupted_session(
                session_id,
                user_id,
                recovered=exc.record,
            )
            continue
        except DriverBusyError as exc:
            if time.monotonic() >= deadline:
                raise HTTPException(
                    409,
                    "The previous agent run is still finalizing; retry shortly.",
                )
            from session.abort import abort_session_turn

            # Stop only the generation that made this reservation fail. A
            # concurrent prompt may replace it while we wait; stale cleanup
            # then loses its exact maintenance claim instead of touching the
            # replacement's trigger or todo list. The loop retries against
            # whatever generation is current after that.
            await abort_session_turn(
                session_id,
                user_id,
                reason="preempted",
                was_active=True,
                expected_run_id=exc.run_id,
                expected_generation=exc.generation,
            )


async def _remember_model(session, requested: str | None, user_id: str) -> str:
    """Settle on a model for this turn and keep it on the session.

    Each conversation carries its own model, so reopening one restores what it
    was last using instead of snapping back to the global default. A model the
    deployment no longer offers is replaced here rather than at the provider,
    where it returns an opaque "no channel for model X" that the retry layer
    attempts five times before the turn fails.
    """
    from agent.model_resolve import resolve as resolve_model

    chosen, _dropped = resolve_model(requested or session.model, get_config(),
                                     context=f"session {session.id}")
    if chosen and chosen != session.model:
        await session_mod.update_session(session.id, model=chosen, user_id=user_id)
    return chosen


async def _remember_video_model(session, requested: str | None, user_id: str) -> None:
    """Keep the composer's video pick on the session.

    Unlike the chat model this is not resolved or substituted: an unknown id
    must reach the submit path and fail there by name, because silently
    swapping a video model would spend real money on something the user did
    not choose. An empty string clears the pick back to the deployment default.
    """
    if requested is None:
        return
    value = requested.strip() or None
    if value != getattr(session, "video_model", None):
        await session_mod.update_session(session.id, video_model=value, user_id=user_id)


async def _remember_video_resolution(session, requested: str | None, user_id: str) -> None:
    """Keep the composer's resolution pick beside its model.

    Not validated against the model here: the pair is checked at submit, where
    a mismatch can name both halves. Rejecting at the API would also strand a
    conversation whose model was retired under it.
    """
    if requested is None:
        return
    value = requested.strip() or None
    if value != getattr(session, "video_resolution", None):
        await session_mod.update_session(session.id, video_resolution=value, user_id=user_id)


def _resolve_prompt_model(session, requested: str | None) -> str:
    """Resolve the queued turn without mutating a currently running Session."""
    from agent.model_resolve import resolve as resolve_model

    chosen, _dropped = resolve_model(
        requested or session.model,
        get_config(),
        context=f"session {session.id} inbox",
    )
    return chosen


async def _prompt_chat_choice(session, body: PromptBody):
    if not getattr(session, "light_production", None):
        model = _resolve_prompt_model(session, body.model)
        return model, _resolve_prompt_variant(session, body, model), False

    from db.base import get_db_session
    from light.production import production_chat_choice
    async with get_db_session() as db:
        model, variant, _ = await production_chat_choice(db, session, get_config())
    selected = bool(body.model and (body.model_selected is True or
                    (body.model_selected is None and body.model not in {session.model, model})))
    if not selected:
        return model, variant, False
    model = _resolve_prompt_model(session, body.model)
    return model, _resolve_prompt_variant(session, body, model), True


async def _remember_variant(
    session,
    model_id: str,
    requested: str | None,
    *,
    explicit: bool,
    user_id: str,
) -> str | None:
    """Resolve the tri-state prompt field and persist future-turn selection.

    Omitted inherits the conversation, explicit null clears it, and an
    explicit value must be supported by the exact model route. A stale value
    left by switching models is cleared instead of being sent to a different
    provider family.
    """

    previous = getattr(session, "variant", None)
    selected = requested if explicit else previous
    if selected is not None:
        try:
            selected = _checked_variant(model_id, selected)
        except HTTPException:
            if explicit:
                raise
            selected = None
    if selected != previous:
        await session_mod.update_session(session.id, variant=selected, user_id=user_id)
    return selected


def _checked_variant(model_id: str, requested: str | None) -> str | None:
    """Validate a reasoning choice against the exact configured model route."""
    from agent.llm import validate_reasoning_variant

    try:
        return validate_reasoning_variant(model_id, requested)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _resolve_prompt_variant(session, body: PromptBody, model_id: str) -> str | None:
    """Resolve tri-state reasoning without mutating a live Agent generation."""
    explicit = "variant" in body.model_fields_set
    selected = body.variant if explicit else getattr(session, "variant", None)
    if selected is None:
        return None
    try:
        return _checked_variant(model_id, selected)
    except HTTPException:
        # An explicit unsupported choice is a client error. An inherited value
        # from a previous model is safely cleared for this queued turn.
        if explicit:
            raise
        return None


async def _accept_managed_prompt(session, body: PromptBody, user_id: str):
    from assistant.inputs import accept_session_input
    from assistant.policy import AssistantError
    from agent.inbox import InboxAttachmentError, InboxIdempotencyConflict

    try:
        return await accept_session_input(session, user_id=user_id, text=body.text,
            client_id=body.client_message_id, delivery=body.delivery, attachments=body.attachments or (),
            model=body.model, variant=body.variant, variant_explicit="variant" in body.model_fields_set,
            agent=body.agent, expected_revision=body.expected_task_revision,
            expected_run=body.expected_run.model_dump() if body.expected_run else None,
            video_model=body.video_model, video_resolution=body.video_resolution,
            has_unsupported_options=body.format is not None, voice_asset_id=body.voice_asset_id)
    except AssistantError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}) from exc
    except InboxIdempotencyConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (InboxAttachmentError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


async def _accept_prompt(session, body: PromptBody, user_id: str):
    """Commit acceptance before any driver reservation or sandbox wake."""
    from assistant.policy import AssistantError
    from agent.inbox import (
        InboxAttachmentError,
        InboxIdempotencyConflict,
        accept_inbox_item,
    )

    chosen_model, chosen_variant, production_selection = await _prompt_chat_choice(session, body)
    try:
        return await accept_inbox_item(
            session_id=session.id,
            user_id=user_id,
            delivery=body.delivery or "followup",
            prompt=body.text,
            attachments=body.attachments or (),
            client_id=body.client_message_id,
            agent=body.agent or session.agent,
            model=chosen_model,
            video_model=(
                body.video_model.strip() or None
                if body.video_model is not None
                else session.video_model
            ),
            variant=chosen_variant,
            video_resolution=body.video_resolution,
            output_format=body.format,
            voice_asset_id=body.voice_asset_id,
            origin="human",
            origin_ref={"actor_user_id": user_id, "entrypoint": "session_prompt"},
            production_selection=production_selection,
        )
    except AssistantError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}) from exc
    except InboxIdempotencyConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except InboxAttachmentError as exc:
        raise HTTPException(400, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _remember_prompt_history(user_id: str, text: str) -> None:
    try:
        from api.prompt_history import save_prompt_history_async

        asyncio.create_task(save_prompt_history_async(user_id, text))
    except Exception:
        pass


async def _hydrate_inbox_result(session_id: str, user_id: str, receipt):
    """Hydrate the Message bound to this exact item, not merely the newest."""
    target_id = receipt.result_message_id or receipt.message_id
    if target_id is None:
        raise HTTPException(409, "The accepted prompt has no materialized result")
    messages = await session_mod.get_messages(session_id, user_id=user_id)
    for message in messages:
        if message.id == target_id:
            return message
    raise HTTPException(409, "The accepted prompt result is unavailable")


async def _require_session_owned(session_id: str, current_user: dict):
    session = await session_mod.get_session_in_workspace(
        session_id, current_user["workspace_id"], user_id=current_user["user_id"]
    )
    if session is None:
        raise HTTPException(404, "Session not found")
    if session.user_id != current_user["user_id"]:
        raise HTTPException(
            403,
            detail={
                "code": "SESSION_READ_ONLY",
                "message": "Only the session owner can change this session",
            },
            headers={"X-Error-Code": "SESSION_READ_ONLY"},
        )
    return session


def _preserve_assistant_evidence(session) -> None:
    if getattr(session, "kind", None) == "assistant" or getattr(session, "memory_policy", None) == "assistant_isolated":
        raise HTTPException(409, detail={"code": "ASSISTANT_HISTORY_IMMUTABLE",
            "message": "Continue with a new task input or retry its report; recorded assistant evidence cannot be rewritten"})


def _reject_main_legacy_control(session) -> None:
    # Main turns must be durably queued with one authenticated input and one
    # budget. These legacy controls create raw triggers or acquire a sandbox.
    # Automatic compaction still runs inside the claimed assistant turn.
    if getattr(session, "kind", None) == "assistant":
        raise HTTPException(409, detail={"code": "ASSISTANT_INPUT_REQUIRED",
            "message": "Send a new assistant input, or open the task's execution session for this action"})


async def _require_legacy_plan(session, user_id):
    _reject_main_legacy_control(session)
    from assistant.scheduling import require_runnable
    await require_runnable(session.id, user_id)
    if session.memory_policy == "assistant_isolated":
        raise HTTPException(409, detail={"code": "ASSISTANT_PLAN_REVIEW_REQUIRED",
            "message": "Review the exact plan in its pending question; raw plan changes cannot replace task evidence"})


async def _require_legacy_mutation(session, user_id):
    _reject_main_legacy_control(session)
    from assistant.scheduling import require_runnable
    await require_runnable(session.id, user_id)
    _preserve_assistant_evidence(session)


async def _public_messages(session, messages, user_id):
    from assistant.policy import AssistantError
    from assistant.public_history import public_messages
    try:
        return await public_messages(session, messages, actor_user_id=user_id)
    except AssistantError as exc:
        raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}) from exc


async def _hydrate_completed_message(session_id: str, user_id: str, result):
    """Return the final persisted Message rather than run_loop's light pointer.

    The loop deliberately keeps only the terminal Assistant identity in memory
    after a stop.  The synchronous HTTP endpoint, however, promises a complete
    message.  Re-read the newest row so its model, finish, error and Parts match
    what a reconnect immediately observes.
    """
    latest = await session_mod.get_messages(
        session_id,
        user_id=user_id,
        latest=True,
        limit=1,
    )
    if latest and latest[-1].id == result.id:
        return latest[-1]
    return result


# ─── Sandbox Status ───

@router.get("/sandbox/status")
async def sandbox_status(current_user: dict = Depends(get_current_user)):
    """Check if a sandbox container is available and healthy."""
    user_id = current_user["user_id"]
    from sandbox.manager import sandbox_manager
    return await sandbox_manager.check_health(
        user_id=user_id, workspace_id=current_user["workspace_id"]
    )


@router.get("/session/{session_id}/sandbox")
async def get_session_sandbox(session_id: str, current_user: dict = Depends(get_current_user)):
    """Get sandbox container info bound to this session."""
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)

    from sandbox.manager import sandbox_manager
    info = sandbox_manager.get_info(session_id)
    if info and info.user_id and info.user_id != current_user["workspace_id"]:
        return {"available": False}
    if not info:
        # No sandbox tracked for this session — fall back to health check
        health = await sandbox_manager.check_health(
            user_id=user_id, workspace_id=current_user["workspace_id"]
        )
        if health.get("available"):
            return {
                "available": True,
                "container_id": health["container_id"],
                "container_name": health.get("container_name"),
            }
        return {"available": False}
    return {
        "available": True,
        "container_id": info.container_id,
        "port": info.port,
        "project_id": session.project_id,
    }


# ─── Session CRUD ───

@router.post("/session")
async def create_session(
    body: CreateSessionBody = CreateSessionBody(),
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    if body.agent == "assistant":
        raise HTTPException(409, "Use the fixed personal assistant entry point")
    config = get_config()
    await check_session_quota(user_id, config)
    # Validate at birth so a retired model never gets stored in the first place.
    from agent.model_resolve import resolve as resolve_model
    model, _ = resolve_model(body.model, config, context="new session")
    variant = _checked_variant(model, body.variant)
    session = await session_mod.create_session(
        model=model,
        agent=body.agent,
        variant=variant,
        title=body.title,
        user_id=user_id,
        workspace_id=current_user["workspace_id"],
        project_id=body.project_id,
    )
    return session.model_dump()


@router.get("/session", response_model=list[session_mod.Session])
async def list_sessions(
    project_id: str | None = None,
    current_user: dict = Depends(get_current_user),
):
    """Sessions for the user; pass project_id to narrow to one project."""
    user_id = current_user["user_id"]
    sessions = await session_mod.list_sessions(
        project_id=project_id,
        user_id=user_id,
        workspace_id=current_user["workspace_id"],
    )
    # The response model serializes these already validated instances once.
    # Converting the whole sidebar to dicts first forces another validation
    # pass over every conversation on each live refresh.
    return sessions


# Declared before /session/{session_id}, which would otherwise take "search" for an id.
@router.get("/session/search")
async def search_sessions(q: str = "", current_user: dict = Depends(get_current_user)):
    """Conversations whose title or messages contain ``q`` (the sidebar search)."""
    return await session_mod.search_sessions(
        q, user_id=current_user["user_id"], workspace_id=current_user["workspace_id"])


@router.post("/session/batch-delete")
async def batch_delete_sessions(body: BatchDeleteSessionsBody, current_user: dict = Depends(get_current_user)):
    deleted, failed = [], []
    for session_id in dict.fromkeys(body.session_ids):
        try:
            await delete_session(session_id, current_user)
        except HTTPException as error:
            if error.status_code == 404 and await _already_deleted_in_scope(session_id, current_user):
                deleted.append(session_id)
            else:
                failed.append(session_id)
        except Exception:
            logging.getLogger(__name__).exception("Session deletion failed: %s", session_id)
            failed.append(session_id)
        else:
            deleted.append(session_id)
    return {"deleted": deleted, "failed": failed}


async def _already_deleted_in_scope(session_id: str, current_user: dict) -> bool:
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.session import Session

    async with get_db_session() as db:
        return await db.scalar(select(Session.id).where(
            Session.id == session_id, Session.user_id == current_user["user_id"],
            Session.workspace_id == current_user["workspace_id"], Session.kind != "assistant",
            Session.is_deleted.is_(True),
        )) is not None


@router.get("/session/{session_id}")
async def get_session(session_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    session = await session_mod.get_session_in_workspace(
        session_id, current_user["workspace_id"], user_id=user_id
    )
    if not session:
        raise HTTPException(404, "Session not found")
    from project.workspace import get_project, workdir_for_session
    data = session.model_dump()
    if session.light_production and session.user_id == user_id:
        from db.base import get_db_session
        from light.production import production_chat_choice
        async with get_db_session() as db:
            data["model"], data["variant"], data["chat_model_source"] = await production_chat_choice(db, session, get_config())
    # The namespaced project directory this session's tools run in.
    # The files panel scopes its tree here rather than to the whole sandbox.
    data["directory"] = await workdir_for_session(session)
    project = await get_project(session.project_id, user_id)
    data["project_name"] = project.name if project else ""
    # Expose the UI control contract, not the internal memory-policy field.
    data["assistant_managed"] = session.kind == "assistant" or session.memory_policy == "assistant_isolated"
    if session.kind != "assistant" and session.memory_policy == "assistant_isolated":
        from assistant.session_control import target_for_session
        from assistant.policy import AssistantError
        try:
            data["task_control"] = await target_for_session(session, user_id)
        except AssistantError as exc:
            raise HTTPException(exc.status, {"code": exc.code, "message": str(exc)}) from exc
    return data


@router.delete("/session/{session_id}")
async def delete_session(session_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    current = await _require_session_owned(session_id, current_user)
    if current.kind == "assistant":
        raise HTTPException(409, "The fixed personal assistant cannot be deleted through session deletion")
    deleted = await session_mod.delete_session(
        session_id,
        user_id=user_id,
        workspace_id=current_user["workspace_id"],
    )
    if not deleted:
        raise HTTPException(404, "Session not found")
    from bus import bus
    bus.publish("session.deleted", {"userId": user_id, "sessionId": session_id,
                                    "workspaceId": current_user["workspace_id"]})
    return {"ok": True}


@router.post("/session/{session_id}/video-analysis/{part_id}/retry")
async def retry_video_analysis(session_id: str, part_id: str, current_user: dict = Depends(get_current_user)):
    """Retry just the paid analysis attached to this owned chat tool result."""
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.part import Part
    from tool.tool import ToolContext
    from tool.video_analyze import KIND, SCREEN_TEXT_KIND, VideoAnalyzeArgs, execute
    from tool.video_production import _owned_job

    owner = await _require_session_owned(session_id, current_user)
    if owner.status in _ACTIVE_SESSION_STATUSES:
        raise HTTPException(409, "Wait for the current conversation turn to finish")
    user_id = current_user["user_id"]
    async with get_db_session() as db:
        part = await db.scalar(select(Part).where(
            Part.id == part_id, Part.session_id == session_id, Part.user_id == user_id, Part.type == "tool",
        ))
        if part is None:
            raise HTTPException(404, "Analysis result not found")
        data, message_id = part.data or {}, part.message_id
        canonical_tool = part.canonical_tool_id or data.get("tool")
    metadata = data.get("metadata") or {}
    job_id = metadata.get("job_id")
    if not isinstance(job_id, str) or not job_id or canonical_tool != "video_analyze":
        raise HTTPException(404, "Analysis result not found")
    ctx = ToolContext(session_id=session_id, user_id=user_id, workspace_id=owner.workspace_id,
                      project_id=owner.project_id or "", message_id=message_id, part_id=part_id)
    job = await _owned_job(job_id, ctx, KIND) or await _owned_job(job_id, ctx, SCREEN_TEXT_KIND)
    if not job or job.session_id != session_id:
        raise HTTPException(404, "Analysis result not found")
    if job.status == "completed":
        result = await execute(VideoAnalyzeArgs(action="status", job_id=job_id), ctx)
    elif metadata.get("retryable") is True:
        result = await execute(VideoAnalyzeArgs(action="retry", job_id=job_id), ctx)
    else:
        raise HTTPException(409, "This analysis cannot be retried")
    status = result.metadata.get("status")
    if status in {"completed", "failed"}:
        try:
            await session_mod.update_part_data(part_id, {**data, "title": result.title, "output": result.output,
                "metadata": {**metadata, **result.metadata, "retryable": result.metadata.get("retryable", False),
                             "analysis_retried": True}}, user_id=user_id, publish=True)
        except LookupError:
            # The result remains on the owned job if the user dismissed the
            # original chat message while the analysis was in progress.
            pass
    return result.model_dump()


@router.patch("/session/{session_id}")
async def update_session(session_id: str, body: UpdateSessionBody, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    current = await _require_session_owned(session_id, current_user)
    if (current.kind == "assistant" and body.agent not in (None, "assistant")) or (
        current.kind != "assistant" and body.agent == "assistant"
    ):
        raise HTTPException(409, "The personal assistant profile cannot be changed through session settings")
    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    target_model = updates.get("model") or current.model
    if "variant" in body.model_fields_set:
        # Keep explicit null: unlike the other optional PATCH fields it means
        # "return to this model's default", not "leave unchanged".
        updates["variant"] = _checked_variant(target_model, body.variant)
    elif "model" in body.model_fields_set and current.variant is not None:
        # A model switch cannot carry an adapter-owned value into a different
        # family. Preserve it only when the new route advertises the same id.
        try:
            updates["variant"] = _checked_variant(target_model, current.variant)
        except HTTPException:
            updates["variant"] = None
    session = await session_mod.update_session(
        session_id, user_id=user_id, manual_title="title" in updates,
        production_selection="model" in updates, **updates,
    )
    if not session:
        raise HTTPException(404, "Session not found")
    _announce_session_update(session, updates, user_id)
    return session.model_dump()


def _announce_session_update(session, updates: dict, user_id: str) -> None:
    """Tell the owner's other tabs and devices what a PATCH changed.

    Nothing else announces a rename or an agent, model, variant or video pick,
    so a chat open elsewhere showed the old record until it happened to read
    the session again.
    """
    if not updates:
        return
    from bus import bus
    from bus.events import SESSION_TITLE, SESSION_UPDATED

    record = session.model_dump(mode="json")
    changed = {key: record.get(key) for key in updates}
    bus.publish(SESSION_UPDATED, {"userId": user_id, "sessionId": session.id, **changed})
    if "title" in updates:
        # Session lists follow the title event, not the record.
        bus.publish(SESSION_TITLE, {"userId": user_id, "sessionId": session.id, "title": session.title})


# ─── Messages ───

async def _send_legacy_prompt(session, body: PromptBody, user_id: str, *, asynchronous: bool):
    """Preserve the main API while using generation-fenced kernel writes."""
    if body.client_message_id:
        # A voice retry cannot fall through to legacy text preemption merely
        # by losing its audio field (and erase the original recording binding).
        from sqlalchemy import select
        from db.base import get_db_session
        from db.models.agent_inbox import AgentInboxItem
        async with get_db_session() as db:
            old = await db.scalar(select(AgentInboxItem).where(
                AgentInboxItem.session_id == session.id, AgentInboxItem.user_id == user_id,
                AgentInboxItem.client_id == body.client_message_id))
            if old is not None and (old.origin_ref or {}).get("voice_message"):
                raise HTTPException(409, "Retry this message with its original recording")
    active = session.status in _ACTIVE_SESSION_STATUSES
    if not active:
        await check_concurrent_agents(user_id, get_config())
    # Validate explicit model/variant choices before replacing ongoing work.
    chosen_model, chosen_variant, production_selection = await _prompt_chat_choice(session, body)
    lease = await _reserve_prompt_run(session.id, user_id, require_unlinked=True)
    fence = (session.id, lease.run_id, lease.generation)
    try:
        video_selection = {}
        if body.video_model is not None:
            video_selection["video_model"] = body.video_model.strip() or None
        if body.video_resolution is not None:
            video_selection["video_resolution"] = body.video_resolution.strip() or None
        await session_mod.update_session(
            session.id, user_id=user_id, model=chosen_model,
            variant=chosen_variant, run_fence=fence, production_selection=production_selection, **video_selection,
        )
        message = await session_mod.create_user_message(
            session_id=session.id, text=body.text, agent=body.agent or session.agent,
            model=chosen_model, variant=chosen_variant,
            client_message_id=body.client_message_id, output_format=body.format,
            user_id=user_id, run_fence=fence, bind_trigger=True,
            origin="human", origin_ref={"actor_user_id": user_id, "entrypoint": "session_prompt"},
        )
        if body.attachments:
            await _attach_file_parts(
                session.id, message.id, user_id, session.workspace_id,
                body.attachments, run_fence=fence,
            )
    except BaseException:
        await lease.release(session_status="idle")
        raise
    _remember_prompt_history(user_id, body.text)
    if asynchronous:
        task = asyncio.create_task(_run_loop_with_log(
            session.id, user_id, body.attachments, session.workspace_id, lease=lease,
        ))
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
        return {"ok": True, "runId": lease.run_id}
    from agent.driver import bind_current_lease, reset_current_lease
    lease_context = bind_current_lease(lease)
    try:
        if body.attachments:
            try:
                await _deliver_attachments(session.id, user_id, body.attachments, session.workspace_id)
            except Exception as exc:
                import logging
                logging.getLogger("sessions").warning(
                    "Attachment delivery failed for %s: %s", session.id, type(exc).__name__,
                )
        from agent.loop import run_loop
        result = await run_loop(session.id, user_id=user_id, lease=lease)
        completed = await _hydrate_completed_message(session.id, user_id, result or message)
        return (await _public_messages(session, [completed], user_id))[0]
    finally:
        reset_current_lease(lease_context)
        await lease.release(session_status="error")


@router.get("/session/{session_id}/message")
async def get_messages(session_id: str, offset: int = 0, limit: int = 200, current_user: dict = Depends(get_current_user)):
    user_id = current_user["user_id"]
    session = await session_mod.get_session_in_workspace(
        session_id, current_user["workspace_id"], user_id=user_id
    )
    if session is None:
        raise HTTPException(404, "Session not found")
    messages = await session_mod.get_messages(
        session_id, offset=offset, limit=limit, user_id=session.user_id
    )
    return await _public_messages(session, messages, user_id)


@router.get("/session/{session_id}/history")
async def get_history(
    session_id: str,
    before: str | None = None,
    after: str | None = None,
    turns: int = 20,
    current_user: dict = Depends(get_current_user),
):
    """Chat-view history, newest turns first: see ``get_message_window``.

    ``/message`` keeps its oldest-first offset pages for app versions that
    still walk every page.
    """
    if before and after:
        raise HTTPException(400, "Pass before or after, not both")
    session = await session_mod.get_session_in_workspace(
        session_id, current_user["workspace_id"], user_id=current_user["user_id"]
    )
    if session is None:
        raise HTTPException(404, "Session not found")
    try:
        window = await session_mod.get_message_window(
            session_id, user_id=session.user_id, before=before, after=after, turns=turns,
        )
    except session_mod.HistoryCursorGone:
        raise HTTPException(409, detail={
            "code": "HISTORY_CURSOR_GONE",
            "message": "That part of the conversation changed; reload the latest messages.",
        })
    return {
        "messages": await _public_messages(session, window.messages, current_user["user_id"]),
        "has_more": window.has_more,
    }


@router.post("/session/{session_id}/message")
async def send_message(
    session_id: str,
    body: PromptBody,
    current_user: dict = Depends(get_current_user),
):
    """Send synchronously; explicit delivery modes use the durable Inbox."""
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    receipt = await _accept_managed_prompt(session, body, user_id)
    if receipt is None and body.delivery is None and body.voice_asset_id is None:
        return await _send_legacy_prompt(session, body, user_id, asynchronous=False)
    if receipt is None:
        receipt = await _accept_prompt(session, body, user_id)
    if receipt.created:
        _remember_prompt_history(user_id, body.text)

    from agent.inbox import wait_for_inbox_terminal, wake_inbox_session

    if body.delivery == "inject" and receipt.state not in {"canceled", "settled"}:
        from agent.inbox import get_inbox_item

        current = await get_inbox_item(
            receipt.id,
            user_id=user_id,
            session_id=session_id,
        )
        current = current or receipt
        return JSONResponse(
            status_code=202,
            content={
                "ok": True,
                "inboxId": current.id,
                "state": current.state,
                "runId": current.run_id,
            },
        )
    if receipt.state == "accepted" and body.delivery != "inject":
        await wake_inbox_session(session_id, user_id)
    terminal = await wait_for_inbox_terminal(receipt.id, user_id=user_id)
    if terminal.state == "canceled":
        detail = (terminal.error or {}).get("message", "Prompt canceled")
        raise HTTPException(409, detail)
    answer = await _hydrate_inbox_result(session_id, user_id, terminal)
    return (await _public_messages(session, [answer], user_id))[0]


@router.post("/session/{session_id}/prompt_async")
async def send_message_async(
    session_id: str,
    body: PromptBody,
    current_user: dict = Depends(get_current_user),
):
    """Send asynchronously; explicit delivery modes use the durable Inbox."""
    user_id = current_user["user_id"]
    config = get_config()
    session = await _require_session_owned(session_id, current_user)
    receipt = await _accept_managed_prompt(session, body, user_id)
    if receipt is None and body.delivery is None and body.voice_asset_id is None:
        return await _send_legacy_prompt(session, body, user_id, asynchronous=True)
    if receipt is None and session.status not in _ACTIVE_SESSION_STATUSES:
        # Replacing this Session's own active turn reuses its existing quota
        # slot. New work on an idle Session must acquire a fresh slot.
        await check_concurrent_agents(user_id, config)

    if receipt is None:
        receipt = await _accept_prompt(session, body, user_id)
    if receipt.created:
        _remember_prompt_history(user_id, body.text)

    run_id = receipt.run_id
    if receipt.state == "accepted" and body.delivery != "inject":
        from agent.inbox import wake_inbox_session

        run_id = await wake_inbox_session(session_id, user_id) or run_id
    from agent.inbox import get_inbox_item

    current = await get_inbox_item(receipt.id, user_id=user_id, session_id=session_id)
    return {
        "ok": True,
        "inboxId": receipt.id,
        "clientMessageId": (receipt.origin_ref or {}).get("client_message_id") or receipt.client_id,
        "delivery": receipt.delivery,
        "state": current.state if current is not None else receipt.state,
        "runId": (current.run_id if current is not None else None) or run_id,
    }


@router.delete("/session/{session_id}/inbox/{item_id}")
async def cancel_inbox_item(
    session_id: str,
    item_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Cancel an input until an exact Agent generation has claimed it."""
    user_id = current_user["user_id"]
    await _require_session_owned(session_id, current_user)
    from agent.inbox import cancel_inbox_items, get_inbox_item

    receipt = await get_inbox_item(item_id, user_id=user_id, session_id=session_id)
    if receipt is None:
        raise HTTPException(404, "Inbox item not found")
    if receipt.state == "canceled":
        return {"ok": True, "inboxId": item_id, "state": "canceled"}
    if receipt.state != "accepted":
        raise HTTPException(409, "Inbox item has already been claimed")
    canceled = await cancel_inbox_items(
        session_id=session_id,
        user_id=user_id,
        item_ids=(item_id,),
        reason="user_canceled",
    )
    if not canceled:
        current = await get_inbox_item(item_id, user_id=user_id, session_id=session_id)
        if current is not None and current.state == "canceled":
            return {"ok": True, "inboxId": item_id, "state": "canceled"}
        raise HTTPException(409, "Inbox item has already been claimed")
    return {"ok": True, "inboxId": item_id, "state": "canceled"}


async def _attach_file_parts(
    session_id: str,
    message_id: str,
    user_id: str,
    workspace_id: str,
    asset_ids: list[str],
    *,
    run_fence: tuple[str, str, int] | None = None,
) -> None:
    from sqlalchemy import select
    from core.identifier import ascending
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from db.models.session import Session as SessionRow
    from models.message import FilePart, FileRelation
    from project.workspace import asset_sandbox_path

    async with get_db_session() as db:
        rows = (
            await db.execute(
                select(FileAsset).where(
                    FileAsset.id.in_(asset_ids),
                    FileAsset.user_id == user_id,
                    FileAsset.workspace_id == workspace_id,
                    FileAsset.status == "ready",
                )
            )
        ).scalars().all()
        # An attachment picked before the chat existed has no home yet; sending
        # it is what files it, so the resource centre sees it under this
        # conversation's project.
        project_id = (
            await db.execute(
                select(SessionRow.project_id).where(SessionRow.id == session_id)
            )
        ).scalar_one_or_none()
        changed = False
        for row in rows:
            if not row.session_id:
                row.session_id = session_id
                changed = True
            if not row.project_id and project_id:
                row.project_id = project_id
                changed = True
        if changed:
            await db.commit()
    by_id = {r.id: r for r in rows}
    for asset_id in asset_ids:
        row = by_id.get(asset_id)
        if not row:
            continue
        await session_mod.save_part(
            FilePart(
                id=ascending("part"),
                path=asset_sandbox_path(
                    user_id,
                    project_id,
                    row.name,
                    asset_id=row.id,
                ),
                mime_type=row.mime,
                asset_id=row.id,
                oss_key=row.oss_key,
                size=row.size,
                relation=FileRelation(
                    group_id=f"message:{message_id}:attachments",
                    role="input",
                    kind="user_attachment",
                    label=row.name,
                ),
                session_id=session_id,
                message_id=message_id,
            ),
            is_new=True,
            user_id=user_id,
            run_fence=run_fence,
        )


# ─── Session fork ───

class ForkBody(BaseModel):
    message_id: str | None = None


class ReactionBody(BaseModel):
    reaction: str | None = None  # "up" | "down" | null to clear
    reason: str | None = None    # with "down": too_long / too_short / off_topic / wrong / tone


class RegenerateBody(BaseModel):
    # Optional: retry on a different model. A turn that failed because of the
    # model it ran on is the main reason anyone presses regenerate.
    model: str | None = None
    #: Independently switchable — a turn can fail on the video model alone.
    video_model: str | None = None
    video_resolution: str | None = None


@router.get("/session/{session_id}/diff/step")
async def get_step_diff(
    session_id: str,
    from_snapshot: str,
    to_snapshot: str,
    current_user: dict = Depends(get_current_user),
):
    """Line-level diff for one step's snapshot range.

    The session diff is cumulative (first snapshot → last); a per-turn change
    card needs exactly what that step touched, which is this.
    """
    from snapshot import snapshot
    await _require_session_owned(session_id, current_user)
    if not from_snapshot or not to_snapshot or from_snapshot == to_snapshot:
        return []
    return await snapshot.diff_full(
        from_snapshot, to_snapshot, session_id=session_id, user_id=current_user["user_id"]
    )


@router.post("/session/{session_id}/message/{message_id}/reaction")
async def set_message_reaction(
    session_id: str,
    message_id: str,
    body: ReactionBody,
    current_user: dict = Depends(get_current_user),
):
    """Thumbs up / down on an assistant reply (frontend-v2 message meta bar)."""
    user_id = current_user["user_id"]
    await _require_session_owned(session_id, current_user)
    if body.reaction not in (None, "up", "down"):
        raise HTTPException(400, "reaction must be 'up', 'down' or null")
    try:
        await session_mod.set_message_reaction(
            message_id,
            session_id,
            body.reaction,
            user_id=user_id,
            reason=body.reason,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "reaction": body.reaction, "reason": body.reason}


@router.delete("/session/{session_id}/message/{message_id}")
async def dismiss_failed_turn(
    session_id: str,
    message_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Remove a turn that failed, once the user has moved past it.

    Only errored assistant messages qualify — see `delete_failed_turn`. A 404
    here means "that message is not a failure", not "no such session".
    """
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    _preserve_assistant_evidence(session)
    removed = await session_mod.delete_failed_turn(session_id, message_id, user_id=user_id)
    if not removed:
        raise HTTPException(404, "No failed turn to dismiss at that message")
    return {"ok": True, "removed": removed}


@router.post("/session/{session_id}/regenerate/{message_id}")
async def regenerate_message(
    session_id: str,
    message_id: str,
    body: RegenerateBody | None = None,
    current_user: dict = Depends(get_current_user),
):
    """Answer the same prompt again, discarding this assistant turn.

    `message_id` is the assistant message to replace. It and everything after
    it are removed, leaving the user message that prompted it as the newest in
    the history — which is exactly the state `run_loop` expects, so no new user
    message is created and the prompt is not duplicated.

    A pre-model attachment failure instead preserves its error and creates one
    idempotent retry input, because the failed input is excluded from model
    context. Its strict delivery and task admission run again before inference.

    The common case is a turn that failed: the error is the only thing the user
    can see, and without this there is nothing to act on but retyping.
    """
    user_id = current_user["user_id"]
    config = get_config()
    session = await _require_session_owned(session_id, current_user)
    _preserve_assistant_evidence(session)

    from api.attachment_retry import retry_body
    retry = await retry_body(session, user_id, message_id, body)
    if retry is not None:
        # Never delete the failed delivery evidence or try to answer an input
        # still excluded from the canonical model surface. Reuse normal Task
        # admission and strict attachment delivery for this explicit retry.
        return await send_message_async(session_id, retry, current_user)

    if session.status not in _ACTIVE_SESSION_STATUSES:
        await check_concurrent_agents(user_id, config)

    # Let the caller switch models on the way, so "it failed on this model"
    # and "try it on another one" are a single action.
    retry_model = await _remember_model(session, body.model if body else None, user_id)
    # Independent of the chat model: a retry may switch only the video model.
    if body:
        from core.model_tiers import resolve_video_model_for_quality

        requested_video_model = body.video_model
        if body.video_resolution is not None:
            requested_video_model = resolve_video_model_for_quality(
                config, requested_video_model if requested_video_model is not None else session.video_model,
                body.video_resolution)
        await _remember_video_model(session, requested_video_model, user_id)
        await _remember_video_resolution(session, body.video_resolution, user_id)
    lease = await _reserve_prompt_run(session_id, user_id)

    try:
        last_user = await session_mod.delete_messages_from(
            session_id,
            message_id,
            user_id=user_id,
            replacement_run_id=lease.run_id,
            replacement_generation=lease.generation,
            retry_model=retry_model,
        )
        if not last_user:
            raise HTTPException(404, "Nothing to regenerate: no prompt precedes that message")
    except BaseException:
        await lease.release(session_status="idle")
        raise

    # No explicit "messages were deleted" event: the loop is about to emit a
    # fresh message stream for this same prompt, which is what any other open
    # tab needs anyway. The caller invalidates its own snapshot on success.
    task = asyncio.create_task(_run_loop_with_log(session_id, user_id, lease=lease))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"ok": True, "from_message": last_user, "runId": lease.run_id}


@router.post("/session/{session_id}/fork")
async def fork_session_endpoint(
    session_id: str,
    body: ForkBody,
    current_user: dict = Depends(get_current_user),
):
    """Fork a session from a specific message point."""
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    _preserve_assistant_evidence(session)

    from session.fork import fork_session
    try:
        new_session = await fork_session(
            source_session_id=session_id,
            up_to_message_id=body.message_id,
            user_id=user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return new_session


# ─── Plan accept / reject ───

@router.post("/session/{session_id}/plan/accept")
async def accept_plan(session_id: str, current_user: dict = Depends(get_current_user)):
    """User accepted the plan — switch to build agent."""
    user_id = current_user["user_id"]
    from tool.plan import _update_plan_part_status
    from session.session import get_session, plan_path_for

    session = await _require_session_owned(session_id, current_user)
    await _require_legacy_plan(session, user_id)
    lease = await _reserve_prompt_run(session_id, user_id, require_unlinked=True)
    try:
        await _update_plan_part_status(
            session_id,
            "accepted",
            user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation),
        )
        session = await get_session(session_id, user_id=user_id)
        plan_path = await plan_path_for(session) if session else ""
        message = await session_mod.create_user_message(
            session_id=session_id,
            text=f"The plan at {plan_path} has been approved, you can now edit files. Execute the plan",
            origin="system_recovery", origin_ref={"actor_user_id": user_id, "entrypoint": "plan_accept"},
            agent="build",
            model=session.model if session else None,
            synthetic=True,
            user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation),
            bind_trigger=True,
        )
    except BaseException:
        await lease.release(session_status="idle")
        raise

    task = asyncio.create_task(_run_loop_with_log(session_id, user_id, lease=lease))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"ok": True, "runId": lease.run_id}


@router.post("/session/{session_id}/plan/reject")
async def reject_plan(session_id: str, current_user: dict = Depends(get_current_user)):
    """User rejected the plan — plan agent regenerates."""
    user_id = current_user["user_id"]
    from tool.plan import _update_plan_part_status
    from session.session import get_session

    session = await _require_session_owned(session_id, current_user)
    await _require_legacy_plan(session, user_id)
    lease = await _reserve_prompt_run(session_id, user_id, require_unlinked=True)
    try:
        await _update_plan_part_status(
            session_id,
            "rejected",
            user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation),
        )
        session = await get_session(session_id, user_id=user_id)
        message = await session_mod.create_user_message(
            session_id=session_id,
            text="The user rejected the plan. Please revise and create a better plan based on their feedback.",
            origin="system_recovery", origin_ref={"actor_user_id": user_id, "entrypoint": "plan_reject"},
            agent="plan",
            model=session.model if session else None,
            synthetic=True,
            user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation),
            bind_trigger=True,
        )
    except BaseException:
        await lease.release(session_status="idle")
        raise

    task = asyncio.create_task(_run_loop_with_log(session_id, user_id, lease=lease))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return {"ok": True, "runId": lease.run_id}


@router.post("/session/{session_id}/abort")
async def abort_session(session_id: str, current_user: dict = Depends(get_current_user), body: StopBody | None = None):
    """Abort a running session."""
    from session.abort import abort_session_turn

    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    from assistant.session_control import stop_task
    from assistant.policy import AssistantError
    from assistant.scheduling import TaskSchedulingHeld
    try:
        receipt = await stop_task(session, user_id, body)
    except TaskSchedulingHeld:
        raise
    except AssistantError as exc:
        detail = {"code": exc.code, "message": str(exc)}
        if getattr(exc, "current_task", None) is not None:
            detail["current_task"] = exc.current_task
        raise HTTPException(exc.status, detail) from exc
    if receipt is not None:
        return {"ok": True, "marked": False, "task_control": receipt}
    # Stop means stop the conversation, including accepted followups that have
    # not yet acquired an exact generation. Claimed input remains owned by the
    # generation below and is settled by its normal abort/finalization path.
    from agent.inbox import cancel_inbox_items
    from assistant.scheduling import require_runnable
    await require_runnable(session_id, user_id)

    canceled = await cancel_inbox_items(
        session_id=session_id,
        user_id=user_id,
        reason="user_stop",
    )
    # Cancellation and a local wake race through the same durable Session row.
    # Snapshot the Driver only *after* cancellation commits, then CAS-abort that
    # exact generation. A stale Session.status read must never turn Stop into a
    # no-op after the wake has already claimed the item.
    from agent.driver import get_driver_state

    state = await get_driver_state(session_id)
    if state is not None and state.phase != "idle" and state.run_id:
        marked = await abort_session_turn(
            session_id,
            user_id,
            reason="user_stop",
            was_active=True,
            expected_run_id=state.run_id,
            expected_generation=state.generation,
        )
    else:
        marked = await abort_session_turn(
            session_id, user_id, reason="user_stop",
            was_active=session.status in _ACTIVE_SESSION_STATUSES,
        )
    return {"ok": True, "marked": marked, "canceledInbox": len(canceled)}


# ─── Compaction ───

@router.post("/session/{session_id}/summarize")
async def summarize_session(
    session_id: str,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user),
):
    """Manually trigger context compaction.

    Creates the compaction request, then runs the agent loop in the background
    so the compaction is actually processed (matching opencode's flow).
    """
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    await _require_legacy_mutation(session, user_id)
    lease = await _reserve_prompt_run(session_id, user_id, require_unlinked=True)
    from agent.compaction import create_compaction
    try:
        message = await create_compaction(
            session_id,
            auto=False,
            user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation),
            bind_trigger=True,
        )
        if message is None:
            raise HTTPException(500, "Could not create compaction request")
    except BaseException:
        await lease.release(session_status="idle")
        raise

    # Run agent loop so the compaction gets processed
    from agent.loop import run_loop
    background_tasks.add_task(run_loop, session_id, user_id, lease=lease)
    return {"ok": True, "runId": lease.run_id}


# ─── Revert ───

@router.post("/session/{session_id}/revert/{message_id}")
async def revert_to_message(session_id: str, message_id: str, current_user: dict = Depends(get_current_user)):
    """Revert session to a specific message (undo changes)."""
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    _preserve_assistant_evidence(session)
    from session.revert import revert_to_message as do_revert
    success = await do_revert(session_id, message_id, user_id=user_id)
    if not success:
        raise HTTPException(400, "Revert failed: no snapshot found for message")
    return {"ok": True}


@router.post("/session/{session_id}/unrevert")
async def unrevert(session_id: str, current_user: dict = Depends(get_current_user)):
    """Undo a revert."""
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    _preserve_assistant_evidence(session)
    from session.revert import unrevert as do_unrevert
    success = await do_unrevert(session_id, user_id=user_id)
    if not success:
        raise HTTPException(400, "Unrevert failed: no revert to undo")
    return {"ok": True}


# ─── Command ───

@router.post("/session/{session_id}/command")
async def execute_command(
    session_id: str,
    body: CommandBody,
    current_user: dict = Depends(get_current_user),
):
    """Execute a slash command."""
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    await _require_legacy_mutation(session, user_id)
    from command.command import get_command, execute_command as resolve_command

    # Look up the command
    cmd_info = await get_command(body.command)
    if not cmd_info:
        raise HTTPException(404, f"Command '{body.command}' not found")

    # Resolve the command template with arguments
    resolved_text = await resolve_command(body.command, body.arguments or "")

    # Validate session
    from assistant.scheduling import require_runnable
    await require_runnable(session_id, user_id)
    if session.status in _ACTIVE_SESSION_STATUSES:
        raise HTTPException(409, "Session is busy")

    lease = await _reserve_prompt_run(session_id, user_id, require_unlinked=True)

    # Use command's agent if specified, otherwise fall back to session's agent
    agent = cmd_info.agent or session.agent

    # Create a user message with the resolved command text
    try:
        message = await session_mod.create_user_message(
            session_id=session_id,
            text=resolved_text,
            origin="system_recovery", origin_ref={"actor_user_id": user_id, "entrypoint": "slash_command",
                                                 "command": body.command},
            agent=agent,
            user_id=user_id,
            run_fence=(session_id, lease.run_id, lease.generation),
            bind_trigger=True,
        )
    except BaseException:
        await lease.release(session_status="idle")
        raise

    # Launch agent loop in background (results arrive via SSE)
    task = asyncio.create_task(_run_loop_with_log(session_id, user_id, lease=lease))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)

    return {"ok": True, "runId": lease.run_id}


# ─── Todo ───

@router.get("/session/{session_id}/todo")
async def get_todo(session_id: str, current_user: dict = Depends(get_current_user)):
    # Ownership check is mandatory; todo key is session_id-based.
    # Without this, users can read others' todo lists by guessing IDs.
    user_id = current_user["user_id"]
    await _require_session_owned(session_id, current_user)
    from session.todo import get_todo
    todo = await get_todo(session_id)
    return todo.model_dump()


class TodoAddBody(BaseModel):
    subject: str
    #: Insert right after this item; append when absent or unknown.
    after_id: str | None = None


async def _record_todo_edit(session_id: str, user_id: str, items: list) -> None:
    """Append the edited list to the conversation, as a TodoPart.

    The card is rebuilt from the part stream, not from the todo store, so an
    edit that only touched the store would be invisible on reload and would
    leave the tool rows around it attributed to the wrong task. The part
    hangs off the newest assistant message — a session with none has no card
    to edit yet, so there is nothing to record.
    """
    from models.message import TodoPart
    from session.session import get_messages, save_part

    messages = await get_messages(session_id, user_id=user_id)
    anchor = next((m for m in reversed(messages) if m.role == "assistant"), None)
    if anchor is None:
        return
    await save_part(
        TodoPart(
            items=items,
            source="user",
            session_id=session_id,
            message_id=anchor.id,
        ),
        is_new=True,
        user_id=user_id,
    )


@router.post("/session/{session_id}/todo/items")
async def add_todo_item(
    session_id: str, body: TodoAddBody, current_user: dict = Depends(get_current_user)
):
    """Add a task the user typed on the card."""
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    await _require_legacy_mutation(session, user_id)

    subject = body.subject.strip()
    if not subject:
        raise HTTPException(status_code=400, detail="Task cannot be empty")

    from session.todo import add_notice, add_todo_item as add_item
    todo = await add_item(session_id, subject, after_id=body.after_id, user_id=user_id)
    await add_notice(session_id, f"- added: {subject}")
    await _record_todo_edit(session_id, user_id, todo.items)
    return todo.model_dump()


@router.delete("/session/{session_id}/todo/items/{item_id}")
async def remove_todo_item(
    session_id: str, item_id: str, current_user: dict = Depends(get_current_user)
):
    """Drop a task the user dismissed.

    Their own item goes away; one the model planned is marked cancelled, so
    the card keeps a struck-through trace and the model can see it was
    overruled rather than silently losing a step.
    """
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    await _require_legacy_mutation(session, user_id)

    from session.todo import add_notice, get_todo, remove_todo_item as remove_item
    before = await get_todo(session_id)
    target = next((t for t in before.items if t.id == item_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Task not found")

    todo = await remove_item(session_id, item_id, user_id=user_id)
    await add_notice(session_id, f"- dropped: {target.subject}")
    await _record_todo_edit(session_id, user_id, todo.items)
    return todo.model_dump()


# ─── Plan ───

class PlanUpdateBody(BaseModel):
    content: str


@router.get("/session/{session_id}/plan")
async def get_plan(session_id: str, current_user: dict = Depends(get_current_user)):
    """Read plan file content from sandbox."""
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    await _require_legacy_plan(session, user_id)

    from session.session import plan_path_for
    pp = await plan_path_for(session)

    from sandbox import sandbox_manager
    client = await sandbox_manager.get_client(session_id, user_id=user_id)
    if not client:
        raise HTTPException(404, "No sandbox for session")

    try:
        content = await client.read_file_raw(pp)
        return {"content": content, "path": pp}
    except (FileNotFoundError, Exception):
        return {"content": None, "path": pp}


@router.put("/session/{session_id}/plan")
async def update_plan(session_id: str, body: PlanUpdateBody, current_user: dict = Depends(get_current_user)):
    """Save the user's edits to the plan.

    Both copies have to move together. The file is what the build agent reads
    once the plan is approved; the plan part is what the card shows. Writing
    only the file would leave the user looking at the text they replaced while
    the agent went off and built something else.
    """
    user_id = current_user["user_id"]
    session = await _require_session_owned(session_id, current_user)
    await _require_legacy_plan(session, user_id)

    from session.session import plan_path_for
    pp = await plan_path_for(session)

    from sandbox import sandbox_manager
    client = await sandbox_manager.get_client(session_id, user_id=user_id)
    if not client:
        raise HTTPException(404, "No sandbox for session")

    await client.write_file(pp, body.content)
    await _sync_plan_part_content(session_id, body.content, user_id)
    return {"ok": True, "path": pp}


async def _sync_plan_part_content(session_id: str, content: str, user_id: str) -> None:
    """Point the newest plan part at what the user just saved."""
    from session.session import get_messages, update_part_data

    messages = await get_messages(session_id, user_id=user_id)
    for msg in reversed(messages):
        for part in reversed(msg.parts or []):
            p = part if isinstance(part, dict) else (
                part.model_dump() if hasattr(part, "model_dump") else {}
            )
            if isinstance(p, dict) and p.get("type") == "plan":
                p["content"] = content
                await update_part_data(p["id"], p, publish=True, user_id=user_id)
                return


# ─── Diff ───

@router.get("/session/{session_id}/diff")
async def get_diff(session_id: str, full: bool = False, current_user: dict = Depends(get_current_user)):
    """Get file change diff for a session.

    Uses the first and last snapshots in the session to compute the diff.
    Pass ?full=true to include hunks with line-level detail.
    """
    from snapshot import snapshot
    from db.base import get_db_session
    from db.models.part import Part as PartORM
    from sqlalchemy import select
    user_id = current_user["user_id"]
    await _require_session_owned(session_id, current_user)

    # Find first step-start and last step-finish snapshots directly from parts table.
    # This avoids loading all messages/parts (which can be expensive on long sessions).
    first_snapshot = None
    last_snapshot = None
    async with get_db_session() as db:
        result = await db.execute(
            select(PartORM.type, PartORM.data)
            .where(
                PartORM.session_id == session_id,
                PartORM.type.in_(("step-start", "step-finish")),
            )
            .order_by(PartORM.created_at.asc())
        )
        rows = result.all()

    if not rows:
        return []

    for part_type, part_data in rows:
        p = part_data if isinstance(part_data, dict) else {}
        snapshot_id = p.get("snapshot")
        if not snapshot_id:
            continue
        if part_type == "step-start" and not first_snapshot:
            first_snapshot = snapshot_id
        elif part_type == "step-finish":
            last_snapshot = snapshot_id

    if not first_snapshot or not last_snapshot:
        return []

    if full:
        return await snapshot.diff_full(
            first_snapshot, last_snapshot, session_id=session_id, user_id=user_id
        )
    else:
        diffs = await snapshot.diff(
            first_snapshot, last_snapshot, session_id=session_id, user_id=user_id
        )
        return [{"path": d.path, "additions": d.additions, "deletions": d.deletions, "status": d.status} for d in diffs]


async def _run_loop_with_log(
    session_id: str,
    user_id: str,
    attachment_ids: list[str] | None = None,
    workspace_id: str | None = None,
    *,
    lease,
):
    """Wrapper that logs exceptions from run_loop.

    Attachments land in the session's tenant/project namespace BEFORE the loop
    starts, so every path already written into the message is resolvable.
    """
    from agent.driver import bind_current_lease, reset_current_lease
    lease_context = bind_current_lease(lease)
    loop_started = False
    try:
        if attachment_ids:
            try:
                await _deliver_attachments(
                    session_id, user_id, attachment_ids, workspace_id
                )
            except Exception as e:
                import logging
                logging.getLogger("sessions").warning(f"attachment delivery failed for {session_id}: {e}")
        from agent.loop import run_loop
        loop_started = True
        await run_loop(session_id, user_id=user_id, lease=lease)
    except Exception as e:
        import logging
        logging.getLogger("sessions").error(f"run_loop FAILED for {session_id}: {e}", exc_info=True)
    finally:
        reset_current_lease(lease_context)
        if not loop_started:
            await lease.release(session_status="error")


async def _deliver_attachments(
    session_id: str,
    user_id: str,
    asset_ids: list[str],
    workspace_id: str | None = None,
) -> None:
    """Pull the message's OSS assets into the sandbox via obx-file."""
    from sqlalchemy import select
    from core.oss import get_oss
    from db.base import get_db_session
    from db.models.file_asset import FileAsset
    from sandbox.manager import sandbox_manager
    from sandbox.assets import deliver

    async with get_db_session() as db:
        rows = (
            await db.execute(
                select(FileAsset).where(
                    FileAsset.id.in_(asset_ids),
                    FileAsset.user_id == user_id,
                    *([FileAsset.workspace_id == workspace_id] if workspace_id else []),
                    FileAsset.status == "ready",
                )
            )
        ).scalars().all()
    if not rows:
        return
    client = await sandbox_manager.get_client(session_id, user_id=user_id)
    await deliver(client, f"{user_id}:{session_id}", get_oss(), rows,
                  user_id=user_id, workspace_id=workspace_id)
