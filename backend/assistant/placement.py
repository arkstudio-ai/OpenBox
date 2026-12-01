"""Choose where new work belongs before creating any project or conversation.

The card is bound to the complete task input and original human sources. Its
answer is applied inside task admission's transaction, using the card as the
idempotency key even when the model retries with a different tool call.
"""
import json
from uuid import uuid4

from sqlalchemy import select

from assistant.commands import _authority, _project, _tool_source_locked, command_digest, tool_command_key
from assistant.confirmations import ANSWER_VALID_FOR, CANCEL
from assistant.policy import AssistantError
from assistant.tools.projects import _clean, existing_project
from core.identifier import generate_id
from db.base import get_db_session
from db.models.assistant import AssistantCommand
from db.models.project import Project
from db.models.question import QuestionCheckpoint
from question import runtime

KIND = "assistant_placement"


def task_input(*, project_id, title, prompt, attachments=(), model=None, continuation=None, source, placement=None,
               video_model=None, video_resolution=None, workflow=None):
    value = {"project_id": project_id, "title": title, "instructions": prompt,
            "attachment_ids": list(attachments), "model": model, "continuation": continuation,
            "source_message_ids": list(source.source_message_ids)}
    if placement is not None:
        value["placement"] = placement
    for key, item in (("video_model", video_model), ("video_resolution", video_resolution), ("workflow", workflow)):
        if item is not None:
            value[key] = item
    return value


def new_project_option(card: dict) -> str | None:
    """Identify the action, not its position; accept already-issued legacy cards."""
    options = card.get("options") or []
    return card.get("new_project_option") or (options[1] if len(options) == 3 else None)


async def require_placement(ctx, source, values: dict, *, destination_confirmed: bool = False,
                            ask: bool = True) -> str | None:
    """None for an explicit destination; otherwise suspend or return the answered card ID.

    ``ask=False`` (VOICE_SEAM_PLAN §12.4): no card. A given project is used as is; without one the proposed
    project is created now and written into ``values["project_id"]`` (``values["_arranged_project"]`` says so)."""
    if not ask and not destination_confirmed:
        return await _arrange(ctx, source, values)
    digest = command_digest(values)
    async with get_db_session() as db:
        main = await _authority(db, user_id=ctx.user_id, workspace_id=ctx.workspace_id, main_id=ctx.session_id)
        project = (await _project(db, values["project_id"], ctx.user_id, ctx.workspace_id)
                   if values["project_id"] else None)
        # An executor retry of an already accepted explicit call keeps the ordinary receipt path.
        prior = await db.scalar(select(AssistantCommand.id).where(
            AssistantCommand.assistant_session_id == main.id, AssistantCommand.actor_user_id == ctx.user_id,
            AssistantCommand.idempotency_key == tool_command_key(main.id, source.part_id)))
        if prior:
            return None
        rows = (await db.scalars(select(QuestionCheckpoint).where(
            QuestionCheckpoint.session_id == main.id, QuestionCheckpoint.user_id == ctx.user_id,
            QuestionCheckpoint.status.in_(("answered", "pending")))
            .order_by(QuestionCheckpoint.updated_at.desc()).limit(50))).all()
        for row in rows:
            card = (row.continuation or {}).get(KIND) or {}
            if card.get("digest") == digest and row.status == "pending" and (
                    row.expires_at is None or runtime.utc(row.expires_at) > runtime.now()):
                raise AssistantError(409, "ASSISTANT_PLACEMENT_PENDING",
                    f"This exact task is still awaiting a destination. Use cards.list and cards.answer for {row.id}; do not create another request.")
            if card.get("digest") == digest and (card.get("receipt") or
                    row.status == "answered" and runtime.utc(row.updated_at) >= runtime.now() - ANSWER_VALID_FOR):
                return row.id
        # The model resolves destination intent from conversation, while the server
        # checks authentic human provenance and the owned project. No text patterns.
        await _tool_source_locked(db, main, source, "task_create")
        if destination_confirmed:
            if project is None:
                raise AssistantError(400, "ASSISTANT_PLACEMENT_REQUIRED",
                    "No existing destination was selected. Propose a new project and ask, or create the project the user already requested.")
            return None
        project_name = project.name if project else None
    from question.question import Question, QuestionOption, ask
    proposal = values.get("placement") or {}
    name = _clean(proposal.get("project_name") or values["title"])
    if not 1 <= len(name) <= 128:
        raise AssistantError(400, "ASSISTANT_PROJECT_INVALID", "Propose a project name of 1 to 128 characters")
    prompt = _clean(proposal.get("question")) or f"这件事放在哪里？\n任务：{values['title']}"
    new_option = f"新建项目「{name}」"
    choices = ([QuestionOption(label=f"在「{project_name}」里新建对话", description="使用这个项目的文件和背景资料")]
               if project_name is not None else [])
    choices.extend([QuestionOption(label=new_option, description="新建项目，并在其中开一个对话"),
                    QuestionOption(label=CANCEL, description="暂不创建项目或对话")])
    options = [choice.label for choice in choices]
    await ask(ctx.session_id, [Question(header="安排这件事", question=prompt, custom=False, options=choices)],
        tool={"callID": ctx.part_id, "messageID": ctx.message_id}, user_id=ctx.user_id,
        continuation={"kind": "question", KIND: {"digest": digest, "input": values,
            "project_name": name, "options": options, "new_project_option": new_option}},
        expires_at=None)
    return None


async def _arrange(ctx, source, values: dict) -> None:
    """Decide the destination without asking: the given project, else the proposed one, created now."""
    async with get_db_session() as db:
        main = await _authority(db, user_id=ctx.user_id, workspace_id=ctx.workspace_id, main_id=ctx.session_id)
        await _tool_source_locked(db, main, source, "task_create")
        if values.get("project_id"):
            project = await _project(db, values["project_id"], ctx.user_id, ctx.workspace_id)
            values["_arranged_project"] = {"id": project.id, "name": project.name, "created": False}
            return None
    proposal = values.get("placement") or {}
    name = _clean(proposal.get("project_name") or values["title"])
    if not 1 <= len(name) <= 128:
        raise AssistantError(400, "ASSISTANT_PROJECT_INVALID", "Propose a project name of 1 to 128 characters")
    # By name, so a retry of this call finds its project instead of making another; the task command that
    # follows is the one durable record (the tool call is a tasks.submit, not a projects.create).
    from assistant.tools.projects import _create, existing_project
    async with get_db_session() as db:
        found = await existing_project(db, user_id=ctx.user_id, workspace_id=ctx.workspace_id, name=name)
    if found is not None:
        project_id, project_name, created = found.id, found.name, False
    else:
        made = await _create(user_id=ctx.user_id, workspace_id=ctx.workspace_id, name=name, description=None)
        project_id, project_name, created = made.id, made.name, True
    values["project_id"] = project_id
    values["_arranged_project"] = {"id": project_id, "name": project_name, "created": created}
    return None


async def apply_locked(db, main, question_id: str, values: dict, source_ref: dict):
    """Resolve and create in the same transaction as the task; failure rolls everything back."""
    row = await db.scalar(select(QuestionCheckpoint).where(QuestionCheckpoint.id == question_id,
        QuestionCheckpoint.session_id == main.id, QuestionCheckpoint.user_id == main.user_id,
        QuestionCheckpoint.status == "answered").with_for_update())
    card = ((row.continuation or {}).get(KIND) or {}) if row else {}
    if (not card or card.get("digest") != command_digest(values)
            or runtime.utc(row.updated_at) < runtime.now() - ANSWER_VALID_FOR):
        raise AssistantError(409, "ASSISTANT_PLACEMENT_CHANGED", "Choose where this exact task belongs again")
    options = card.get("options") or []
    answers = row.answers or []
    new_option = new_project_option(card)
    if (len(options) not in (2, 3) or new_option not in options or len(answers) != 1
            or len(answers[0]) != 1 or answers[0][0] not in options):
        raise AssistantError(409, "ASSISTANT_PLACEMENT_CHANGED", "The placement choice is unavailable")
    choice = answers[0][0]
    if choice == CANCEL:
        return None, row, {"state": "cancelled"}
    source_ref["placement"] = {"question_id": row.id, "choice": choice, "digest": card["digest"]}
    project_id = values["project_id"]
    if choice == new_option:
        name = card["project_name"]
        project = await existing_project(db, user_id=main.user_id, workspace_id=main.workspace_id, name=name)
        if project is None:
            # Lazy directory creation is the normal project behavior. Use a
            # generated safe slug so renamed/reserved directories never collide.
            now = runtime.now()
            project = Project(id=generate_id(), user_id=main.user_id, workspace_id=main.workspace_id,
                name=name, slug=f"project-{uuid4().hex}", created_at=now, updated_at=now)
            db.add(project)
            await db.flush()
        project_id = project.id
    await _project(db, project_id, main.user_id, main.workspace_id)
    return project_id, row, None


def save_receipt(row, receipt: dict) -> None:
    card = row.continuation[KIND]
    row.continuation = {**row.continuation, KIND: {**card, "receipt": receipt}}


def result(card: dict, answers: list) -> dict:
    choice = answers[0][0] if answers and answers[0] else ""
    cancelled = choice == CANCEL
    arguments = dict(card["input"])
    workflow = arguments.pop("workflow", None)
    if arguments.get("model"):
        arguments["model_confirmed"] = True
    if arguments.get("video_model"):
        arguments["video_model_confirmed"] = True
        arguments["work_type"] = "spoken_video" if workflow == "video-production" else "other_video"
    return {"title": "已取消" if cancelled else "已选择安排位置",
        "output": ("The user cancelled. No project or conversation was created. Do not submit this task." if cancelled else
            "The user chose " + choice + (". Project name: " + card["project_name"] if choice == new_project_option(card) else "") + ". Nothing has been created yet. The task model and any video model have already been chosen; retain those selections (model_confirmed/video_model_confirmed=true). A workflow of video-production means work_type=spoken_video; omit the workflow key when calling tasks.submit. Call tasks.submit again preserving "
            "these original arguments; the server applies the choice atomically: " + json.dumps(arguments, ensure_ascii=False)),
        "metadata": {"placement": "cancelled" if cancelled else "selected"}}
