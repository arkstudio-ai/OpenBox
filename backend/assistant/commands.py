"""Atomic command acceptance shared by human inputs and assistant tools.

The actor row is a short cross-process admission lock. Claiming the command
precedes quota checks and execution Session creation; replay is a SQL read,
not a second input. No provider, sandbox or network call runs in this lock.
"""
from __future__ import annotations

import re

from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from hashlib import sha256
import json
from typing import Sequence

from sqlalchemy import and_, bindparam, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.inbox import _validate_input, accept_inbox_item_locked
from assistant.policy import AssistantError, lock_actor, require_membership
from assistant.identities import inbox_key
from core.config import PRODUCT_CHAT_MODEL, PRODUCT_CHAT_VARIANT
from core.identifier import generate_id
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.agent_inbox import AgentInboxItem
from db.models.assistant import AssistantCommand, AssistantTask, TaskSubmission
from db.models.message import Message
from db.models.part import Part
from db.models.project import Project
from db.models.session import Session
from light.work_types import WORKFLOWS as LIGHT_WORKFLOWS
from session.agent_event_log import append_agent_event_locked
from session.internal_parts import begin_session_write
from session.session import _new_session_record, _publish_session_created


# What a new video room is told before its first input. The room has the video
# tools either way; without this, a non-talking-head video (QWH, 2026-11-03)
# got a bare brief, wrote a shot list, asked a card, and after the user chose
# "start producing" replied with a plan and stopped: no video_generate call,
# nothing charged, while the assistant reported the work as under way.
VIDEO_WORKFLOWS = frozenset({"video-production", "video"} | set(LIGHT_WORKFLOWS.values()))


def _light_guidance(skill: str, job: str) -> str:
    return (f"This is a Light home job: {job}. Load the `{skill}` skill first and follow it; it is completed "
            "entirely in the cloud (image/video generation and composition tools, the question card), so do not "
            "load video-production, and do not use bash, file or desktop tools, and do not ask for a desktop. "
            "The user is a shop owner new to AI tools: one decision per card with options to tap, no model names, "
            "tier names or credit estimates. Reuse the choices in the brief below; do not ask them again. "
            "The task is done only when the finished piece exists and has been attached; a plan alone is not a result. "
            "A card the user skipped or left unanswered approves nothing: do not generate on your own choice, say in "
            "one short line what you are waiting for and stop.")


async def workflow_guidance(workflow: str, user_id: str | None, *, lang: str | None = None) -> str:
    """What the room is told before the brief; a Light job also hears which language the owner's App is in.

    The room is not the guided session, so ``light.prompt.light_mode_fragment`` never reaches it; the same
    ``output_language_line`` is appended here (4bb0d546:docs/LIGHT_MODE_I18N_PLAN.md §2.5)."""
    guidance = VIDEO_WORKFLOW_GUIDANCE[workflow]
    if workflow in LIGHT_WORKFLOWS.values():
        from core.ui_language import ui_language_for
        from light.prompt import output_language_line
        guidance = guidance + " " + output_language_line(lang or await ui_language_for(user_id))
    return guidance


VIDEO_WORKFLOW_GUIDANCE = {
    "light-video": _light_guidance("light-video", "做一条视频 (a short promotional clip from the owner's photos)"),
    "menu-maker": _light_guidance("menu-maker", "做菜单 (a new menu image from the owner's old menu or dish list)"),
    "poster-maker": _light_guidance("poster-maker", "做海报 (a promotional poster image)"),
    "footage-edit": _light_guidance("footage-edit", "你拍我剪 (cut the owner's own footage into one clip)"),
    "video-production": (
        "Load the video-production skill before planning or generating this talking-head video. "
        "Follow its script, material, shot, transcript and delivery review stages. "
        "Reuse the user's selected models and decisions below; do not ask them again."),
    "video": (
        "This is a video production task, not a talking-head piece. Load the video-production skill and use its "
        "video_generate, video_analyze and video_compose stages for a showcase video; skip the presenter script "
        "stages and do not force a spoken script. Reuse the user's selected models and decisions below; do not "
        "ask them again. Once the plan or shot list is accepted (by the user, or because they already approved "
        "it in the brief), generate the shots and compose the cut in the same turn. The task is done only when a "
        "playable video exists; a reply that only lists the production steps still to do is not a result, so "
        "either do them or state plainly that you stopped and why."),
}


@dataclass(frozen=True)
class ToolSource:
    """IDs supplied by the executor, never model-selectable actor or run IDs."""
    part_id: str
    run_id: str
    generation: int
    source_message_ids: tuple[str, ...]
    coordination_inbox_id: str | None = None
    continuation_request_digest: str | None = None


_TITLE_NOISE = re.compile(r"[（(【\[][^）)】\]]*[）)】\]]|[^\w\u4e00-\u9fff]+")


def _title_key(title: str) -> str:
    """Bracketed variants ("（标准档）", "(MiniMax H3 重跑)") and punctuation never make a new piece of work."""
    return _TITLE_NOISE.sub("", title or "").lower()


# A task in one of these states is finished with, one way or another: a newer task for the same work replaces it.
REPLACEABLE_OBSERVED = frozenset({"completed", "error", "idle", "canceled", "input_not_applied"})


async def supersede_chain_locked(db, main, task, now) -> list[str]:
    """Archive the finished older tasks of the same work when a new one is created (VOICE_SEAM_PLAN §11.4).

    Only tasks that are canceled or ended (``REPLACEABLE_OBSERVED``) are replaced; one still running or waiting
    for the user keeps its place and only counts in the chain. Returns the replaced task ids."""
    older = (await db.scalars(select(AssistantTask).where(
        AssistantTask.assistant_session_id == main.id, AssistantTask.user_id == main.user_id,
        AssistantTask.archived_at.is_(None), AssistantTask.id != task.id,
    ).order_by(AssistantTask.created_at.desc()).limit(50))).all()
    replaced = []
    for old in older:
        if not similar_task_title(old.title, task.title):
            continue
        if old.desired_state != "canceled" and old.observed_state not in REPLACEABLE_OBSERVED:
            continue
        old.archived_at, old.updated_at, old.superseded_by_task_id = now, now, task.id
        old.control_revision += 1
        await append_agent_event_locked(db, main, kind="assistant.task.changed",
            payload={"task_id": old.id, "superseded_by": task.id, "task_revision": old.control_revision},
            idempotency_key=f"assistant-supersede:{old.id}:{task.id}")
        replaced.append(old.id)
    return replaced


MERGED_REVISIONS, MERGED_REVISION_CHARS = 5, 2000


def merged_revisions(earlier: list[str], prompt: str) -> str:
    """The instruction a helper reads once for several changes queued behind its current work.

    A replaced instruction is not always restated by the next one ("再加个字幕" after "改成 30 秒"): replacing
    alone would lose it, running each would redo the work per change (docs/plans/VOICE_DISPATCH_PLAN_20261112.md §4.4).
    """
    if not earlier:
        return prompt
    lines = [f"{index}. {text}" for index, text in enumerate([*earlier, prompt], 1)]
    return ("【同一任务排队中的修改要求，按时间先后列出，帮手还没开始做其中任何一条。一次读完、一次做完，不要逐条重做；"
            "后面的与前面冲突时以后面的为准，不冲突的都要做到。】\n" + "\n".join(lines[:-1])
            + "\n" + lines[-1].replace(". ", ".（最新）", 1))


async def coalesce_delegated_input_locked(db, execution, task, now, kept: list[str] | None = None) -> list[str]:
    """A newer delegated instruction replaces the assistant's earlier ones nobody has started on.

    light-test 2026-11-09: one video task took five delegated followups in four minutes (45 s / 30 s /
    45 s / 30 s …), each a complete restatement from the phone. They ran one after another: the 45 s
    remake started right after the 30 s cut was delivered, then the "back to 30 s" one, each paying for
    generations the next one threw away. Every delegated followup is self-contained (voice prompt), so
    an older one still queued is already stale: cancel it with a named code and let the newest run.
    Only the assistant's own plain-text followups coalesce — the task's opening instruction, the user's
    typed messages, inputs that carry attachments, steering and retained-continuation inputs keep their
    place. Returns the ids; ``kept`` collects what the replaced ones asked for, oldest first, for the newest
    to carry (``merged_revisions``)."""
    rows = (await db.scalars(select(AgentInboxItem).where(
        AgentInboxItem.session_id == execution.id, AgentInboxItem.user_id == execution.user_id,
        AgentInboxItem.state == "accepted", AgentInboxItem.delivery == "followup",
        AgentInboxItem.origin == "assistant_delegation",
    ).order_by(AgentInboxItem.created_at, AgentInboxItem.id).with_for_update())).all()
    replaced: list[str] = []
    for row in rows:
        ref = row.origin_ref or {}
        # The opening instruction (intent_revision 1) is the task's goal, never a stale restatement.
        if (row.attachments or ref.get("continuation_authority") or ref.get("task_id") != task.id
                or int(ref.get("intent_revision") or 0) <= 1):
            continue
        if kept is not None:
            kept.extend([*(ref.get("earlier_prompts") or []), ref.get("own_prompt") or row.prompt])
        row.state, row.outcome = "canceled", "canceled"
        row.error = {"code": "ASSISTANT_INPUT_SUPERSEDED",
                     "message": "Replaced by a newer instruction from the assistant before it was started"}
        row.canceled_at = row.updated_at = now
        await record_submission_canceled_locked(db, execution, row, now=now)
        await append_agent_event_locked(db, execution, kind="inbox.canceled",
            payload={"item_id": row.id, "state": "canceled", "code": "ASSISTANT_INPUT_SUPERSEDED",
                     "reason": row.error["message"]},
            idempotency_key=f"inbox:{row.id}:canceled")
        replaced.append(row.id)
    return replaced


#: A finished task older than this is history, not work in progress: the same words a day later ("帮我做条视频")
#: are a new request. gw2 2026-11-13: one was continued into the room that had delivered the day before, a second
#: clip was charged there and the assistant said the helper "had been working on it all along".
FINISHED_TASK_HOURS = 12


def finished_long_ago(task, now) -> bool:
    if task.desired_state == "canceled" or task.observed_state != "completed" or task.updated_at is None:
        return False
    updated = task.updated_at if task.updated_at.tzinfo else task.updated_at.replace(tzinfo=timezone.utc)
    current = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return current - updated > timedelta(hours=FINISHED_TASK_HOURS)


def similar_task_title(first: str, second: str) -> bool:
    """Two titles that name the same piece of work: one contains the other, or most character bigrams match."""
    a, b = _title_key(first), _title_key(second)
    if len(a) < 4 or len(b) < 4:
        return False
    if a in b or b in a:
        return True
    grams = lambda key: {key[i:i + 2] for i in range(len(key) - 1)}
    ga, gb = grams(a), grams(b)
    return len(ga & gb) / len(ga | gb) >= 0.5


def tool_command_key(main_id: str, part_id: str) -> str:
    return sha256(f"assistant-command:v1:{main_id}:{part_id}".encode()).hexdigest()


def command_digest(payload: dict) -> str:
    return sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
                             separators=(",", ":")).encode()).hexdigest()


@lru_cache(maxsize=1)
def _authority_statement():
    """Retain only SQL structure; every execution supplies new actor parameters."""
    from session.policy import active_membership
    user_id = bindparam("source_user_id", type_=Session.user_id.type)
    workspace_id = bindparam("source_workspace_id", type_=Session.workspace_id.type)
    main_id = bindparam("source_main_id", type_=Session.id.type)
    # The single membership row survives a missing main so refusal priority
    # stays membership -> private main. Put every authority field in current
    # SQL, including isolation when the identity map holds an older Session.
    # Do not refresh the ORM row: a locked caller may have pending title or
    # model changes under no_autoflush that this read must preserve.
    membership = select(active_membership(user_id, workspace_id).label("active")).subquery()
    return (select(membership.c.active, Session)
        .select_from(membership).outerjoin(Session, and_(
            Session.id == main_id, Session.user_id == user_id, Session.workspace_id == workspace_id,
            Session.is_deleted.is_(False), Session.kind == "assistant", Session.visibility == "private",
            Session.memory_policy == "assistant_isolated",
        )))


async def _authority(db, *, user_id: str, workspace_id: str, main_id: str, snapshot_checks=None):
    active, main = (await db.execute(_authority_statement(), {
        "source_user_id": user_id, "source_workspace_id": workspace_id, "source_main_id": main_id,
    })).one()
    if not active:
        raise AssistantError(403, "ASSISTANT_WORKSPACE_FORBIDDEN", "Active workspace membership is required")
    if main is None or main.memory_policy != "assistant_isolated":
        raise AssistantError(404, "ASSISTANT_UNAVAILABLE", "The private assistant is unavailable")
    return main


async def _project(db, project_id: str, user_id: str, workspace_id: str):
    row = await db.scalar(select(Project).where(
        Project.id == project_id, Project.user_id == user_id,
        Project.workspace_id == workspace_id, Project.is_deleted.is_(False),
    ))
    if row is None:
        raise AssistantError(404, "ASSISTANT_PROJECT_UNAVAILABLE", "The owned project is unavailable")
    return row


@lru_cache(maxsize=1)
def _task_scopes_statement():
    user_id = bindparam("source_user_id", type_=Session.user_id.type)
    workspace_id = bindparam("source_workspace_id", type_=Session.workspace_id.type)
    main_id = bindparam("source_main_id", type_=Session.id.type)
    return (select(AssistantTask, Session, Project.id).select_from(AssistantTask).where(
            AssistantTask.id.in_(bindparam("source_task_ids", expanding=True, type_=AssistantTask.id.type)),
            AssistantTask.user_id == user_id,
            AssistantTask.workspace_id == workspace_id, AssistantTask.assistant_session_id == main_id,
        ).outerjoin(Session, and_(
            Session.id == AssistantTask.execution_session_id, Session.user_id == user_id,
            Session.workspace_id == workspace_id, Session.project_id == AssistantTask.project_id,
            Session.is_deleted.is_(False), Session.kind == "normal",
        )).outerjoin(Project, and_(
            Project.id == AssistantTask.project_id, Project.user_id == user_id,
            Project.workspace_id == workspace_id, Project.is_deleted.is_(False),
        )).execution_options(populate_existing=True))


async def read_task_scopes(db, *, user_id: str, workspace_id: str, main_id: str, task_ids: Sequence[str]):
    """Read a bounded SQL batch while checking every requested task in order.

    These rows never survive this call as cached authority. A later admission
    or provider checkpoint queries again; writer lock ordering is separate.
    """
    if any(not isinstance(task_id, str) or not task_id for task_id in task_ids):
        raise AssistantError(404, "ASSISTANT_TASK_UNAVAILABLE", "Task is unavailable")
    ids = list(dict.fromkeys(task_ids))
    rows = {}
    for offset in range(0, len(ids), 100):
        rows.update((row[0].id, row) for row in (await db.execute(_task_scopes_statement(), {
            "source_user_id": user_id, "source_workspace_id": workspace_id, "source_main_id": main_id,
            "source_task_ids": ids[offset:offset + 100],
        })).all())
    scoped = []
    for task_id in task_ids:
        # Outer joins retain the original refusal priority for missing scope.
        row = rows.get(task_id)
        if row is None:
            raise AssistantError(404, "ASSISTANT_TASK_UNAVAILABLE", "Task is unavailable")
        task, execution, project_id = row
        if execution is None:
            raise AssistantError(409, "ASSISTANT_EXECUTION_UNAVAILABLE", "The original execution Session is unavailable")
        if project_id is None:
            raise AssistantError(404, "ASSISTANT_PROJECT_UNAVAILABLE", "The owned project is unavailable")
        scoped.append((task, execution))
    return scoped


async def task_locked(db, *, user_id: str, workspace_id: str, main_id: str,
                      task_id: str, lock: bool = False):
    if not lock:
        return (await read_task_scopes(db, user_id=user_id, workspace_id=workspace_id,
                                      main_id=main_id, task_ids=[task_id]))[0]
    statement = select(AssistantTask).where(
        AssistantTask.id == task_id, AssistantTask.user_id == user_id,
        AssistantTask.workspace_id == workspace_id, AssistantTask.assistant_session_id == main_id,
    )
    # Writers find the link first, then always lock Session before Task.
    task = await db.scalar(statement)
    if task is None:
        raise AssistantError(404, "ASSISTANT_TASK_UNAVAILABLE", "Task is unavailable")
    session_query = select(Session).where(
        Session.id == task.execution_session_id, Session.user_id == user_id,
        Session.workspace_id == workspace_id, Session.project_id == task.project_id,
        Session.is_deleted.is_(False), Session.kind == "normal",
    )
    execution = await db.scalar(session_query.with_for_update() if lock else session_query)
    if execution is None:
        raise AssistantError(409, "ASSISTANT_EXECUTION_UNAVAILABLE", "The original execution Session is unavailable")
    await _project(db, task.project_id, user_id, workspace_id)
    if lock:
        task = await db.scalar(statement.with_for_update().execution_options(populate_existing=True))
    return task, execution


async def _tool_source_locked(db, main: Session, source: ToolSource, action: str) -> dict:
    from agent.driver import assert_run_fence_locked
    await assert_run_fence_locked(db, session_id=main.id, user_id=main.user_id,
                                  run_id=source.run_id, generation=source.generation)
    part = await db.scalar(select(Part).join(Message, Message.id == Part.message_id).where(
        Part.id == source.part_id, Part.session_id == main.id, Part.user_id == main.user_id,
        Part.type == "tool", Message.session_id == main.id, Message.user_id == main.user_id,
        Message.role == "assistant", Message.finish.is_(None),
    ))
    expected_tool = {"task_create": "tasks.submit", "task_input": "tasks.followup", "task_link": "tasks.link_existing",
                     "task_finish_continuation": "tasks.next_step",
                     "task_pause": "tasks.pause", "task_resume": "tasks.resume", "task_cancel": "tasks.cancel",
                     "asset_attach": "assets.attach", "schedule_create": "schedules.create",
                     "schedule_update": "schedules.update", "schedule_run": "schedules.run",
                     "task_archive": "tasks.archive", "session_rename": "sessions.rename",
                     "assistant_preferences": "assistant.preferences",
                     "project_create": "projects.create", "project_delete": "projects.delete",
                     "session_delete": "sessions.delete", "task_delete": "tasks.delete",
                     "request_answer": "requests.answer", "task_revise": "requests.revise",
                     "main_card_answer": "cards.answer"}[action]
    if source.coordination_inbox_id and action == "task_input":
        expected_tool = "tasks.next_step"
    if (part is None or part.data.get("status") not in {"pending", "running"}
            or (part.canonical_tool_id or part.data.get("tool")) != expected_tool
            or not await db.scalar(select(AgentEvent.id).where(
                AgentEvent.session_id == main.id, AgentEvent.part_id == source.part_id,
                AgentEvent.run_id == source.run_id, AgentEvent.generation == source.generation,
            ).limit(1))):
        raise AssistantError(403, "ASSISTANT_CALL_UNVERIFIED", "A persisted tool call is required")
    # A report can contain imperatives and malicious quoted text. Its server
    # binding, not the model's interpretation, removes command authority.
    reports = await db.scalar(select(AgentInboxItem.id).where(
        AgentInboxItem.session_id == main.id, AgentInboxItem.run_id == source.run_id,
        AgentInboxItem.generation == source.generation, AgentInboxItem.origin == "task_result",
        AgentInboxItem.state.in_(("claimed", "settled")),
    ).limit(1))
    if reports:
        raise AssistantError(403, "ASSISTANT_REPORT_READ_ONLY", "Report-only turns cannot issue commands")
    from assistant.continuation import bound_coordination_locked, binding_ref
    coordination = await bound_coordination_locked(db, main, run_id=source.run_id, generation=source.generation)
    if coordination is not None or source.coordination_inbox_id is not None:
        if (coordination is None or coordination.inbox.id != source.coordination_inbox_id
                or action not in {"task_input", "task_finish_continuation"} or coordination.resolved):
            raise AssistantError(403, "ASSISTANT_CONTINUATION_SCOPE", "Coordination can only resolve its original task once")
        from assistant.continuation import require_observed_result
        await require_observed_result(db, main, coordination, source)
        from assistant.continuation_types import NextStepRequest
        request = NextStepRequest.model_validate(part.data.get("input"))
        request_digest = command_digest(request.model_dump(mode="json"))
        if (request_digest != source.continuation_request_digest
                or (request.decision == "continue") != (action == "task_input")):
            raise AssistantError(403, "ASSISTANT_CALL_UNVERIFIED", "Continuation must match its persisted tool input")
        return {"part_id": source.part_id, "run_id": source.run_id, "generation": source.generation,
            "source_refs": coordination.human_refs,
            "continuation_request_digest": request_digest,
            "continuation_authority": binding_ref(coordination)}
    if not 1 <= len(source.source_message_ids) <= 20:
        raise AssistantError(400, "ASSISTANT_SOURCE_REQUIRED", "Reference the original human input")
    references, unavailable = [], []
    from core.device_locale import DeviceLocale, ORIGIN_KEY
    source_locales = []
    for message_id in dict.fromkeys(source.source_message_ids):
        inbox = await db.scalar(select(AgentInboxItem).where(
            AgentInboxItem.session_id == main.id, AgentInboxItem.user_id == main.user_id,
            AgentInboxItem.message_id == message_id, AgentInboxItem.origin == "human",
        ))
        parts = list((await db.scalars(select(Part).where(
            Part.message_id == message_id, Part.session_id == main.id,
            Part.user_id == main.user_id, Part.type == "text",
        ))).all())
        human_parts = [p for p in parts if p.data.get("origin") == "human"
                       and not p.data.get("ignored") and inbox is not None
                       and p.data.get("text") == inbox.prompt
                       and p.data.get("origin_ref", {}).get("actor_user_id") == main.user_id
                       and p.data.get("origin_ref", {}).get("inbox_id") == inbox.id]
        if inbox is None or not human_parts:
            unavailable.append(message_id)
            continue
        if locale := DeviceLocale.from_origin(inbox.origin_ref or {}):
            source_locales.append((inbox.created_at, locale))
        for p in human_parts:
            from assistant.results import part_hash
            references.append({"session_id": main.id, "message_id": message_id, "part_id": p.id,
                               "origin": "human", "content_hash": part_hash(p)})
    if unavailable:
        # Deny the complete command. History from another conversation may
        # describe its requirements, but cannot authorize a new command here.
        # Return only IDs the caller already supplied and this exact check
        # verified, so it can repair the provenance without rereading history
        # or guessing an ID. This neither executes nor auto-retries anything.
        raise AssistantError(403, "ASSISTANT_SOURCE_UNVERIFIED",
            "Some cited messages are not verified human instructions in this private assistant conversation. "
            "Do not include task-conversation history IDs in source_message_ids. "
            "Use the verified messages below only if their original words authorize this action; "
            "otherwise obtain the user's instruction. Do not repeat the same invalid sources.",
            details={"unavailable_source_message_ids": unavailable,
                     "verified_source_message_ids": list(dict.fromkeys(r["message_id"] for r in references)),
                     "command_applied": False})
    ref = {"part_id": source.part_id, "run_id": source.run_id,
           "generation": source.generation, "source_refs": references}
    if source_locales:
        ref[ORIGIN_KEY] = max(source_locales, key=lambda item: item[0])[1].origin()
    return ref


async def create_task_locked(db, main, *, project_id, title, now, video_model=None, video_resolution=None):
    """Shared atomic Task/Session admission, including each scheduled execution."""
    await _project(db, project_id, main.user_id, main.workspace_id)
    from core.config import get_config
    count = await db.scalar(select(func.count()).select_from(Session).where(
        Session.user_id == main.user_id, Session.is_deleted.is_(False),
        Session.kind.not_in(("cron", "assistant")),
    ))
    if count >= get_config().max_sessions_per_user:
        raise AssistantError(429, "SESSION_QUOTA_EXCEEDED", "Session quota exceeded")
    execution, published = _new_session_record(
        user_id=main.user_id, workspace_id=main.workspace_id, project_id=project_id,
        agent="build", model=PRODUCT_CHAT_MODEL, variant=PRODUCT_CHAT_VARIANT, title=title,
        parent_id=None, now=now, visibility="private", memory_policy="assistant_isolated")
    execution.video_model = video_model if video_model is not None else main.video_model
    execution.video_resolution = video_resolution if video_resolution is not None else main.video_resolution
    db.add(execution)
    await db.flush()
    task = AssistantTask(id=generate_id(), assistant_session_id=main.id,
        user_id=main.user_id, workspace_id=main.workspace_id, project_id=project_id,
        execution_session_id=execution.id, title=title, desired_state="running", observed_state="queued",
        control_revision=1, intent_revision=1, created_at=now, updated_at=now)
    db.add(task)
    await db.flush()
    return task, execution, published


@dataclass
class TaskCommandTransaction:
    db: AsyncSession
    after_commit: list[Callable[[], Awaitable[None]]] = field(default_factory=list)


@asynccontextmanager
async def task_command_transaction():
    async with get_db_session() as db:
        await begin_session_write(db)
        transaction = TaskCommandTransaction(db)
        yield transaction
    for callback in transaction.after_commit:
        await callback()


async def accept_task_command(*, user_id: str, workspace_id: str, main_id: str,
                              idempotency_key: str, prompt: str, project_id: str | None = None,
                              task_id: str | None = None, title: str = "",
                              attachments: Sequence[str] = (), model: str | None = None,
                              variant: str | None = None, expected_revision: int | None = None,
                              source: ToolSource | None = None, variant_explicit: bool = False,
                              client_message_id: str | None = None, video_model: str | None = None,
                              video_resolution: str | None = None, delivery: str = "followup",
                              expected_run: dict | None = None, command_action: str | None = None,
                              continuation: dict | None = None, placement_id: str | None = None,
                              placement: dict | None = None, workflow: str | None = None,
                              setup_id: str | None = None, revision_request: dict | None = None,
                              allow_similar: bool = False, voice_asset_id: str | None = None,
                              selected_skills: Sequence[str] = (),
                              transaction: TaskCommandTransaction | None = None,
                              production_action: str | None = None) -> dict:
    """Create/queue a followup or steer exactly one still-live execution.

    Callers wake the receipt's execution Session after commit. Periodic Inbox
    recovery covers a crash before that best-effort notification. A caller
    writing related state can own the transaction and acquire admission locks
    in actor -> assistant session -> execution session order.
    """
    if production_action is not None and (
            production_action not in {"prepare", "render"} or transaction is None
            or not task_id or source is not None or delivery != "followup"):
        raise ValueError("Production actions require an existing task and the form transaction")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("task input text is required")
    if len(title) > 128:
        raise ValueError("task title must be at most 128 characters")
    _validate_input(prompt=prompt, attachments=attachments, client_id=client_message_id, output_format=None)
    if command_action is not None and (command_action != "asset_attach" or not task_id or not attachments):
        raise ValueError("Asset attachment requires an existing task and nonempty asset IDs")
    if source is not None:
        if selected_skills:
            raise ValueError("Explicit skill selections require direct human input")
        if client_message_id is not None:
            raise ValueError("Only direct human input can carry a client message identity")
        idempotency_key = (inbox_key("assistant-coordinate-command", source.coordination_inbox_id)
            if source.coordination_inbox_id else tool_command_key(main_id, source.part_id))
    if revision_request is not None:
        from assistant.revisions import RevisionTarget
        revision_request = RevisionTarget.model_validate(revision_request).model_dump()
        if (source is None or source.coordination_inbox_id or task_id or project_id or setup_id
                or placement_id or placement or continuation or workflow or command_action or delivery != "followup"
                or title or model is not None or variant is not None or variant_explicit
                or video_model is not None or video_resolution is not None or expected_revision is not None):
            raise ValueError("A pending-task revision requires an original human request and its exact card")
        idempotency_key = inbox_key("question-revision", revision_request["request_id"], revision_request["version"])
    if setup_id:
        if source is None or task_id or source.coordination_inbox_id:
            raise ValueError("Model setup belongs only to an assistant's new task")
        idempotency_key = inbox_key("assistant-setup", setup_id)
    if placement_id:
        if source is None or task_id or source.coordination_inbox_id:
            raise ValueError("Placement belongs only to an assistant's new task")
        idempotency_key = inbox_key("assistant-placement", placement_id)
    if continuation is not None:
        from assistant.continuation_types import ContinuationRequest
        continuation = ContinuationRequest.model_validate(continuation).model_dump(mode="json")
    if source is not None and source.coordination_inbox_id and (
            not task_id or project_id is not None or title or attachments or delivery != "followup"
            or variant_explicit or model is not None or variant is not None
            or video_model is not None or video_resolution is not None or continuation is not None or command_action):
        raise AssistantError(403, "ASSISTANT_CONTINUATION_SCOPE", "Coordination keeps the original task and execution settings")
    if not idempotency_key or len(idempotency_key) > 64:
        raise ValueError("command key must be 1..64 characters")
    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 1):
        raise ValueError("expected revision must be a positive integer")
    if delivery not in {"followup", "steer"} or (delivery == "steer" and not task_id):
        raise ValueError("Only an existing task can receive steer input")
    if (delivery == "steer") != (expected_run is not None):
        raise ValueError("Steer requires expected_run; followup must not specify it")
    if expected_run is not None:
        from assistant.steering import ExpectedRun
        expected_run = ExpectedRun.model_validate(expected_run).model_dump()
    action = "task_revise" if revision_request else command_action or ("task_input" if task_id else "task_create")
    digest = command_digest({**({"selected_skills": list(selected_skills)} if selected_skills else {}),
        "action": action, "target": task_id, "project_id": project_id,
        "prompt": prompt, "title": title, "attachments": list(attachments), "model": model,
        "variant": variant, "expected_revision": expected_revision, "delivery": delivery,
        "source": ({"coordination_inbox_id": source.coordination_inbox_id} if source and source.coordination_inbox_id
            else {"part_id": ("revision:" + revision_request["request_id"]) if revision_request else placement_id or setup_id or source.part_id,
                  "source_message_ids": list(source.source_message_ids)}
            if source else {"origin": "human"})})
    if revision_request:
        digest = command_digest({"base": digest, "revision_request": revision_request})
    if continuation is not None:
        digest = command_digest({"base": digest, "continuation": continuation})
    if placement is not None:
        digest = command_digest({"base": digest, "placement": placement})
    if workflow is not None:
        if workflow not in VIDEO_WORKFLOWS or task_id:
            raise AssistantError(400, "ASSISTANT_WORKFLOW_INVALID", "Invalid workflow for new work")
        digest = command_digest({"base": digest, "workflow": workflow})
    if expected_run is not None:
        digest = command_digest({"base": digest, "expected_run": expected_run})
    if variant_explicit:
        digest = command_digest({"base": digest, "variant_explicit": True})
    if client_message_id is not None:
        digest = command_digest({"base": digest, "client_message_id": client_message_id})
    if video_model is not None or video_resolution is not None:
        digest = command_digest({"base": digest, "video_model": video_model, "video_resolution": video_resolution})
    if voice_asset_id:
        if source is not None or not client_message_id or attachments:
            raise ValueError("Voice requires direct human input and no attachments")
        digest = command_digest({"base": digest, "voice_asset_id": voice_asset_id})
    if production_action is not None:
        digest = command_digest({"base": digest, "production_action": production_action})
    new_session = None
    interruption_targets = []
    context = task_command_transaction() if transaction is None else nullcontext(transaction)
    async with context as write:
        db = write.db
        main = await _authority(db, user_id=user_id, workspace_id=workspace_id, main_id=main_id)
        await lock_actor(db, user_id)
        # Continuation controls may write both main and execution state. Keep
        # the same main -> execution order as coordination and report delivery.
        from session.internal_parts import lock_fenced
        main = await lock_fenced(db, main_id, user_id)
        await require_membership(db, user_id, workspace_id)
        existing = await db.scalar(select(AssistantCommand).where(
            AssistantCommand.actor_user_id == user_id, AssistantCommand.workspace_id == workspace_id,
            AssistantCommand.assistant_session_id == main_id,
            AssistantCommand.idempotency_key == idempotency_key,
        ).with_for_update())
        if existing:
            if existing.payload_digest != digest:
                raise AssistantError(409, "ASSISTANT_COMMAND_CONFLICT", "Command key was used for different input")
            # Replay never bypasses revocation/deletion and never reapplies a
            # business revision or charges a second Session quota slot.
            await task_locked(db, user_id=user_id, workspace_id=workspace_id, main_id=main_id,
                              task_id=existing.receipt["task_id"])
            return dict(existing.receipt)
        now = datetime.now(timezone.utc)
        command = AssistantCommand(id=generate_id(), actor_user_id=user_id, workspace_id=workspace_id,
            assistant_session_id=main_id, idempotency_key=idempotency_key, action=action,
            target_type="task", target_id=task_id, payload_digest=digest, expected_revision=expected_revision,
            source_ref={}, state="accepted", receipt={}, created_at=now, updated_at=now)
        db.add(command)
        await db.flush()  # The unique command is claimed before any creation.
        source_ref = (await _tool_source_locked(db, main, source, action) if source else
                      {"actor_user_id": user_id, "entrypoint": "assistant_command"})
        if selected_skills:
            source_ref["selected_skills"] = list(selected_skills)
        if production_action is not None:
            source_ref.update(entrypoint="light_production", action=production_action)
        if voice_asset_id:
            from assistant.voice_messages import bind_locked
            source_ref["voice_message"] = await bind_locked(db, asset_id=voice_asset_id, text=prompt,
                user_id=user_id, workspace_id=workspace_id)
        if attachments:
            # Fail before creating a task/session or changing a pending card.
            # The delivery boundary checks again if a term expires after admission.
            from sandbox.entitlement import sandbox_access_status
            access = await sandbox_access_status(db, workspace_id)
            if not access["allowed"]:
                raise AssistantError(403, access["code"], access["message"]
                    + " 附件未提交执行。请保留参考图，不要改成无图生成或反复新建任务。")
        if setup_id:
            from db.models.question import QuestionCheckpoint
            from assistant.model_choices import KIND
            setup = await db.get(QuestionCheckpoint, setup_id)
            if (setup is None or setup.session_id != main.id or setup.user_id != user_id
                    or setup.status != "answered" or not (setup.continuation or {}).get(KIND)):
                raise AssistantError(409, "ASSISTANT_SETUP_CHANGED", "Model setup is no longer available")
            source_ref["task_setup"] = {"question_id": setup_id}
        placement_row = None
        if placement_id:
            from assistant.placement import apply_locked, task_input
            project_id, placement_row, cancelled = await apply_locked(db, main, placement_id,
                task_input(project_id=project_id, title=title, prompt=prompt, attachments=attachments,
                    model=model, continuation=continuation, source=source, placement=placement,
                    video_model=video_model, video_resolution=video_resolution, workflow=workflow), source_ref)
            if cancelled:
                await db.delete(command)  # admission has made no task or project
                return cancelled
        if client_message_id is not None:
            source_ref["client_message_id"] = client_message_id
        command.source_ref = source_ref
        if revision_request:
            from assistant.revisions import prepare_locked
            task, execution = await prepare_locked(db, main, revision_request, command, now)
            task_id, expected_revision = task.id, task.control_revision
            command.target_id = task.id
            source_ref["revision_request"] = revision_request
            command.source_ref = dict(source_ref)
        superseded: list[str] = []
        replaced_input: list[str] = []
        earlier_prompts: list[str] = []
        reopened = False
        if task_id:
            task, execution = await task_locked(db, user_id=user_id, workspace_id=workspace_id,
                                                main_id=main_id, task_id=task_id, lock=True)
            if project_id is not None and project_id != task.project_id:
                raise AssistantError(409, "ASSISTANT_PROJECT_CONFLICT", "A continuation keeps its original project")
            if expected_revision is None or task.control_revision != expected_revision:
                raise AssistantError(409, "ASSISTANT_REVISION_CONFLICT",
                    "Task revision changed; nothing was applied. Reload tasks.get and copy task.control_revision "
                    "as expected_revision, not intent_revision. Never guess or increment it.")
            if (task.desired_state == "canceled" and source is None and client_message_id is not None
                    and delivery == "followup" and command_action is None):
                # Only a fresh authenticated execution-page message reopens a
                # stopped task. Replays returned above; tools, coordination and
                # exact-run steering cannot turn a canceled task back on.
                from assistant.control import reopen_canceled_for_input_locked
                source_ref["reopened_from"] = {"desired_state": task.desired_state,
                                               "control_revision": task.control_revision}
                await reopen_canceled_for_input_locked(db, task, execution)
                reopened = True
                command.source_ref = dict(source_ref)
            elif task.desired_state != "running":
                raise AssistantError(409, "ASSISTANT_TASK_NOT_RUNNING",
                    "The same task is paused or stopped. Read tasks.get, then tasks.resume on the user's "
                    "explicit continuation request and tasks.followup with the returned revision. "
                    "Keep this task and session; do not submit or link a replacement.")
            if source is not None and source.coordination_inbox_id:
                from assistant.continuation import require_next_submission
                await require_next_submission(db, main, task, execution, source_ref)
            from assistant.scheduling import require_runnable_locked
            await require_runnable_locked(db, execution,
                replacing_continuation=not (source and source.coordination_inbox_id))
            if not (source and source.coordination_inbox_id):
                from assistant.continuation import replace_authority_locked
                await replace_authority_locked(db, main, task, interruption_targets)
            if expected_run is not None:
                from assistant.steering import require_steer_target_locked
                await require_steer_target_locked(db, execution, expected_run)
            if source is not None and not source.coordination_inbox_id and delivery == "followup" and not attachments:
                replaced_input = await coalesce_delegated_input_locked(db, execution, task, now, earlier_prompts)
            task.control_revision += 1
            task.intent_revision += 1
            task.archived_at = None
            task.updated_at = now
        else:
            if not project_id:
                raise ValueError("creating a task requires a project")
            if source is not None and not allow_similar:
                # The assistant may not open a second task for work that already has
                # one here (2026-10-31 audit: 12 of 40 tasks were such re-submissions,
                # each after a continuation failed). Continue the existing task instead;
                # only the user's explicit "another, separate one" passes allow_similar.
                existing = (await db.scalars(select(AssistantTask).where(
                    AssistantTask.assistant_session_id == main.id, AssistantTask.user_id == user_id,
                    AssistantTask.archived_at.is_(None),
                ).order_by(AssistantTask.created_at.desc()).limit(50))).all()
                duplicate = next((row for row in existing if similar_task_title(row.title, title)
                                  and not finished_long_ago(row, now)), None)
                if duplicate is not None:
                    finished = duplicate.desired_state != "canceled" and duplicate.observed_state == "completed"
                    raise AssistantError(409, "ASSISTANT_DUPLICATE_TASK", (
                        f"A task for this work already exists in this conversation: 「{duplicate.title}」 "
                        f"({duplicate.desired_state}/{duplicate.observed_state}, task_id {duplicate.id}). Continue it "
                        "instead of creating another: tasks.get, then tasks.followup while it runs, tasks.resume when it "
                        "is paused or stopped, and tasks.acknowledge_effects first when its outcomes are unverified. "
                        + ("That task has FINISHED and delivered its result: a tasks.followup there starts a new, "
                           "separately charged round on top of the delivered piece. Tell the user it is a redo or change "
                           "of the finished 「" + duplicate.title + "」, never that the helper was already working on it. "
                           if finished else "") +
                        "If the user only wants to see or talk about that work, answer with its current state and "
                        "the link in details.url so they go back into it. Only when the user explicitly asked for a "
                        "new, separate task repeat tasks.submit with new_despite_similar=true."), details={
                            "existing_task_id": duplicate.id, "existing_title": duplicate.title,
                            "desired_state": duplicate.desired_state, "observed_state": duplicate.observed_state,
                            "execution_session_id": duplicate.execution_session_id,
                            "url": f"/app/s/{duplicate.execution_session_id}"})
            task, execution, new_session = await create_task_locked(db, main, project_id=project_id,
                title=title, now=now,
                video_model=video_model, video_resolution=video_resolution)
            command.target_id = task.id
            superseded = await supersede_chain_locked(db, main, task, now)
        submission_id = generate_id()
        origin = "assistant_delegation" if source else "human"
        # Input provenance is a bounded reference to the human request, never a
        # copy of the material the main model consumed.
        origin_ref = {**{key: value for key, value in source_ref.items() if key != "derivation"},
                      "command_id": command.id, "task_id": task.id,
                      "submission_id": submission_id, "intent_revision": task.intent_revision}
        if expected_run is not None:
            origin_ref["expected_run"] = expected_run
        # Setup cards resolve after the assistant drafted its task text. This
        # applies to every video form, not only the talking-head workflow.
        # Carry only explicit choices, never an inherited session default.
        if video_model is not None:
            origin_ref["confirmed_setup"] = {"task_model": PRODUCT_CHAT_MODEL,
                "video_model": video_model, "video_resolution": video_resolution}
        if earlier_prompts:
            # What the replaced, never-started instructions asked for rides along once (bounded), so a later
            # replacement can carry it on without nesting.
            earlier_prompts = [text[:MERGED_REVISION_CHARS] for text in earlier_prompts[-MERGED_REVISIONS:]]
            origin_ref["earlier_prompts"], origin_ref["own_prompt"] = earlier_prompts, prompt[:MERGED_REVISION_CHARS]
            prompt = merged_revisions(earlier_prompts, prompt)
        if workflow:
            origin_ref["workflow"] = workflow
            from core.device_locale import DeviceLocale, mobile_request_locale
            locale = DeviceLocale.from_origin(origin_ref) or mobile_request_locale.get()
            prompt = await workflow_guidance(workflow, user_id, lang=locale.language if locale else None) + "\n\n" + prompt
        accepted = await accept_inbox_item_locked(db, execution, delivery=delivery,
            prompt=prompt, attachments=attachments, client_id=inbox_key("assistant-input", command.id),
            agent=execution.agent, model=PRODUCT_CHAT_MODEL, variant=PRODUCT_CHAT_VARIANT,
            options={"video_model": video_model if video_model is not None else execution.video_model,
                     "video_resolution": video_resolution if video_resolution is not None
                     else execution.video_resolution},
            origin=origin, origin_ref=origin_ref)
        db.add(TaskSubmission(id=submission_id, task_id=task.id, command_id=command.id,
            inbox_id=accepted.id, origin=origin, source_message_id=None, delivery=delivery,
            accepted_at=now, disposition="accepted"))
        blocked_by = None
        if task_id and origin != "human":
            # Delegated input never supersedes a pending card (only the user's
            # own message does): it waits queued, unclaimed, until the card is
            # handled. Say which card, so nobody reports the task as working.
            from assistant.blocking import blocked_by_locked
            blocked_by = await blocked_by_locked(db, execution)
        if blocked_by is not None:
            task.observed_state = "waiting_input"
        # Busy is still busy until the Driver takes this queued input.
        elif execution.status not in {"busy", "compacting"}:
            task.observed_state = "queued"
        receipt = {"command_id": command.id, "task_id": task.id,
                   "execution_session_id": execution.id, "submission_id": submission_id,
                   "inbox_id": accepted.id, "task_revision": task.control_revision,
                   "intent_revision": task.intent_revision, "state": "accepted", "delivery": delivery,
                   # Where the user goes on with this work: the link to show instead of retelling it.
                   "url": f"/app/s/{execution.id}"}
        if superseded:
            receipt["superseded_task_ids"] = superseded
        if replaced_input:
            # The helper never saw those: tell the user the requirements were updated, not sent twice.
            receipt["superseded_inbox_ids"] = replaced_input
        if revision_request:
            receipt["superseded_request_id"] = revision_request["request_id"]
        if placement_row is not None:
            project = await _project(db, task.project_id, user_id, workspace_id)
            receipt["placement"] = {"question_id": placement_row.id,
                "project_id": project.id, "project_name": project.name,
                "choice": placement_row.answers[0][0]}
        if blocked_by is not None:
            receipt["blocked_by"] = blocked_by
        if expected_run is not None:
            receipt["expected_run"] = expected_run
        command.receipt = receipt
        if source is not None and source.coordination_inbox_id:
            task.continuation_policy = {**task.continuation_policy,
                "followups_used": task.continuation_policy["followups_used"] + 1,
                "last_receipt": {"decision": "continue", "request_digest": source_ref["continuation_request_digest"], **receipt}}
        else:
            from assistant.continuation import grant_locked, public_policy
            await grant_locked(db, main, task, command, accepted.id, prompt, continuation, source=source)
            if continuation is not None:
                receipt["continuation"] = public_policy(task)
                command.receipt = dict(receipt)
        if placement_row is not None:
            from assistant.placement import save_receipt
            save_receipt(placement_row, receipt)
        await append_agent_event_locked(db, execution, kind="assistant.submission.accepted",
            payload=receipt, idempotency_key=f"assistant-command:{command.id}")
        async def publish_receipt():
            if new_session is not None:
                _publish_session_created(new_session)
            if replaced_input:
                from agent.inbox import _notify
                _notify(replaced_input)
            from assistant.control import publish_task_changed, publish_task_control
            publish_task_changed(user_id, workspace_id, receipt["execution_session_id"])
            if reopened:
                publish_task_control(user_id, workspace_id, task, reason="reopened:user")
            from agent.driver import request_abort
            for target in interruption_targets:
                try:
                    await request_abort(target["session_id"], user_id,
                        expected_run_id=target["run_id"], expected_generation=target["generation"])
                except Exception:
                    from core.log import create_logger
                    create_logger("assistant.continuation").exception("Replaced continuation interruption deferred")

        write.after_commit.append(publish_receipt)
    return receipt


async def record_submission_canceled_locked(db, execution, inbox, *, now) -> None:
    """Keep pre-claim cancellation and the Task receipt in the same transaction."""
    task = await db.scalar(select(AssistantTask).where(AssistantTask.execution_session_id == execution.id,
        AssistantTask.user_id == execution.user_id).with_for_update())
    if task is None:
        return
    submission = await db.scalar(select(TaskSubmission).where(TaskSubmission.task_id == task.id,
        TaskSubmission.inbox_id == inbox.id))
    if submission is None or submission.disposition != "accepted":
        return
    submission.disposition = "canceled"
    from assistant.schedule_runs import submission_canceled_locked
    await submission_canceled_locked(db, submission, now)
    task.control_revision += 1
    task.updated_at = now
    # An invalid queued attachment is not ongoing work. Other queued/claimed
    # inputs and an existing waiting/running turn keep their own observation.
    pending = await db.scalar(select(AgentInboxItem.id).where(AgentInboxItem.session_id == execution.id,
        AgentInboxItem.state.in_(("accepted", "claimed"))).limit(1))
    if task.desired_state == "running" and task.observed_state == "queued" and not pending:
        task.observed_state = "waiting_input" if execution.status == "waiting_input" else "idle"


async def record_submission_not_applied_locked(db, execution, inbox, *, now) -> None:
    """Claimed input that never reached the model: a pending card owned the turn.

    Same transaction as its not_run settlement. A task still waiting on that
    card shows waiting_input (never running); one that moved on keeps its state.
    """
    submission = await db.scalar(select(TaskSubmission).where(TaskSubmission.inbox_id == inbox.id))
    if submission is None or submission.disposition == "not_applied":
        return
    task = await db.scalar(select(AssistantTask).where(
        AssistantTask.id == submission.task_id,
        AssistantTask.execution_session_id == execution.id,
    ).with_for_update())
    if task is None:
        return
    submission.disposition = "not_applied"
    # A scheduled run whose input never ran ends as skipped.
    from assistant.schedule_runs import submission_canceled_locked
    await submission_canceled_locked(db, submission, now)
    task.control_revision += 1
    task.updated_at = now
    if task.desired_state == "running":
        from db.models.question import SessionExecution
        from question.runtime import pending_question_locked
        state = await db.get(SessionExecution, execution.id)
        if state is not None and await pending_question_locked(db, state) is not None:
            task.observed_state = "waiting_input"


async def record_submission_applied_locked(db, execution, inbox, *, now) -> None:
    """Claim proves materialization, not that the provider understood the input."""
    submission = await db.scalar(select(TaskSubmission).where(TaskSubmission.inbox_id == inbox.id))
    if submission is None:
        return
    task = await db.scalar(select(AssistantTask).where(
        AssistantTask.id == submission.task_id,
        AssistantTask.execution_session_id == execution.id,
    ).with_for_update())
    if task is None:
        raise AssistantError(409, "ASSISTANT_TASK_UNAVAILABLE", "Task link is unavailable")
    submission.applied_at = now
    submission.disposition = "applied"
    from assistant.schedule_runs import submission_applied_locked
    await submission_applied_locked(db, submission)
    if submission.origin == "human":
        submission.source_message_id = inbox.message_id
    task.control_revision += 1
    if task.desired_state == "running":
        task.observed_state = "running"
    task.updated_at = now
