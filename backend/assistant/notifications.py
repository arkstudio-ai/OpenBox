"""One private message-centre item per original execution result.

Only fixed status text leaves the execution transaction. Opening, counting
and sending a notification all revalidate the original result's authority;
report attempts and subsequent runs never replace its identity.
"""
from sqlalchemy import String, and_, exists, literal, or_, select
from sqlalchemy.orm import aliased

from assistant.policy import AssistantError
from db.models.assistant import AssistantTask, TaskResult
from db.models.project import Project
from db.models.session import Session


def result_source_key(task, result):
    return f"assistant-result:{task.id}:{result.source_event_key}"


def target_visible(*, user_id, workspace_id, session_id, task_id, result_id, source_key=None):
    """SQL truth of a result notification's target for ``user_id``.

    The arguments are values or correlated columns, so the inbox lists and
    counts every result notification in one statement. ``source_key`` None
    skips the identity check; an expression that is NULL also skips it. The
    authority is the one opening the result checks (``commands._authority``
    and ``read_task_scopes``): the private main, the Task with its live
    execution Session and owned live project, and the push recipient rule on
    the main (``store.receivable``: an active account and membership). An
    edited or missing original part is not a revocation (D1), so parts are
    not read.
    """
    from notifications.store import receivable
    main, execution = aliased(Session), aliased(Session)
    conditions = [
        TaskResult.id == result_id, AssistantTask.id == task_id, AssistantTask.user_id == user_id,
        AssistantTask.workspace_id == workspace_id, AssistantTask.assistant_session_id == session_id,
    ]
    if source_key is not None:
        expected = literal("assistant-result:", String) + AssistantTask.id + ":" + TaskResult.source_event_key
        conditions.append(or_(source_key.is_(None), source_key == expected))
    return and_(receivable(user_id, workspace_id, session_id), exists(select(TaskResult.id).join(
        AssistantTask, AssistantTask.id == TaskResult.task_id).join(main, and_(
        main.id == AssistantTask.assistant_session_id, main.user_id == user_id, main.workspace_id == workspace_id,
        main.is_deleted.is_(False), main.kind == "assistant", main.visibility == "private",
        main.memory_policy == "assistant_isolated",
    )).join(execution, and_(
        execution.id == AssistantTask.execution_session_id, execution.user_id == user_id,
        execution.workspace_id == workspace_id, execution.project_id == AssistantTask.project_id,
        execution.is_deleted.is_(False), execution.kind == "normal",
    )).join(Project, and_(
        Project.id == AssistantTask.project_id, Project.user_id == user_id,
        Project.workspace_id == workspace_id, Project.is_deleted.is_(False),
    )).where(*conditions)))


async def valid_target(db, *, user_id, workspace_id, link, source_key=None):
    if not isinstance(link, dict) or link.get("kind") != "assistant_task" or not workspace_id:
        return False
    if link.get("workspaceId") != workspace_id:
        return False
    ids = [link.get(field) for field in ("sessionId", "taskId", "resultId")]
    if not all(isinstance(value, str) and value for value in ids):
        return False
    session_id, task_id, result_id = ids
    return bool(await db.scalar(select(target_visible(
        user_id=user_id, workspace_id=workspace_id, session_id=session_id, task_id=task_id,
        result_id=result_id, source_key=None if source_key is None else literal(source_key, String)))))


async def result_finished(db, task, result):
    link = {"kind": "assistant_task", "workspaceId": task.workspace_id,
        "sessionId": task.assistant_session_id, "taskId": task.id, "resultId": result.id}
    if not await valid_target(db, user_id=task.user_id, workspace_id=task.workspace_id, link=link):
        return
    kind = ("assistant_result_ready" if result.outcome == "succeeded" else
        "assistant_result_stopped" if result.outcome in {"aborted", "canceled", "cancelled"} else
        "assistant_result_failed")
    from notifications.events import emit
    await emit(db, user_id=task.user_id, workspace_id=task.workspace_id,
        session_id=task.assistant_session_id, kind=kind, event_key=result_source_key(task, result),
        link=link, guard={"kind": "assistant_result", "link": link})


async def read_target(*, user_id, workspace_id, main_id, result_id):
    from sqlalchemy import func
    from assistant.reads import get_task, result_view
    from assistant.results import validate_result_source
    from assistant.transactions import begin_snapshot
    from db.base import get_db_session
    from db.models.agent_event import AgentEvent
    async with get_db_session() as db:
        await begin_snapshot(db)
        result = await db.get(TaskResult, result_id)
        if result is None:
            raise AssistantError(404, "ASSISTANT_RESULT_UNAVAILABLE", "Result is unavailable")
        task, _ = await validate_result_source(db, result, user_id=user_id,
            workspace_id=workspace_id, main_id=main_id)
        view = await get_task(db=db, user_id=user_id, workspace_id=workspace_id, main_id=main_id, task_id=task.id)
        selected = result_view(result)
        selected["processed_sequence"] = await db.scalar(select(func.min(AgentEvent.sequence)).where(
            AgentEvent.session_id == main_id, AgentEvent.user_id == user_id,
            AgentEvent.message_id == result.processed_message_id, AgentEvent.kind == "turn.finished",
        )) if result.processed_message_id else None
        return {"assistant_session_id": main_id, "task": view, "result": selected}
