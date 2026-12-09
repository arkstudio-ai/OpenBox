"""Persistent Task holds shared by Agent admission and dispatch boundaries.

Maintenance may still settle work that already happened. A hold prevents a
new run, input claim, provider request or tool body, including descendants of
the original linked execution. It never changes an input's recorded origin.
"""
from dataclasses import dataclass

from sqlalchemy import event as sa_event, inspect as sa_inspect, select
from sqlalchemy.orm import Session as SyncSession

from assistant.policy import AssistantError
from db.base import get_db_session
from db.models.assistant import AssistantTask
from db.models.session import Session

#: ``Session.info`` key: the transaction and, per execution session, the Task it read and whether locked.
_EXECUTION_TASKS = "assistant_execution_tasks"
_UNREAD = object()


async def execution_task_locked(db, session_id: str, *, lock: bool = False):
    """The Task that executes ``session_id`` (or None), read once per transaction.

    One run's transaction asks several times: an input claim expires steers,
    then checks the hold; a release expires steers, then converges the Task.
    A conversation is linked to a Task only under its Session row lock
    (assistant/linking.py), which these callers hold, so the first answer
    stands until they commit. A Task this transaction adds or takes back in a
    rollback is read again, and so is one expired, or read without the lock
    when ``lock`` asks for it (refreshed under the lock).

    Not per run: a running conversation can be linked between two of its
    transactions (linking adopts its claimed inputs), and the run's next hold
    check must see that Task.
    """
    sync = db.sync_session
    memo = sync.info.get(_EXECUTION_TASKS)
    task, locked = (memo[1].get(session_id, (_UNREAD, False))
                    if memo is not None and memo[0] is sync.get_transaction() else (_UNREAD, False))
    if task is None or (task is not _UNREAD and (locked or not lock) and _current(sync, task)):
        return task
    query = select(AssistantTask).where(AssistantTask.execution_session_id == session_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=task is not _UNREAD)
    task = await db.scalar(query)
    transaction = sync.get_transaction()
    memo = sync.info.get(_EXECUTION_TASKS)
    if memo is None or memo[0] is not transaction:
        # Keeping the transaction object keeps its identity from being reused by the next one.
        memo = sync.info[_EXECUTION_TASKS] = (transaction, {})
    memo[1][session_id] = (task, lock)
    return task


def _current(sync, task) -> bool:
    state = sa_inspect(task)
    return state.session is sync and state.persistent and not state.expired_attributes


@sa_event.listens_for(SyncSession, "transient_to_pending")
def _task_added(session, instance) -> None:
    if isinstance(instance, AssistantTask):
        session.info.pop(_EXECUTION_TASKS, None)


@sa_event.listens_for(SyncSession, "after_soft_rollback")
def _rolled_back(session, previous_transaction) -> None:
    session.info.pop(_EXECUTION_TASKS, None)


@dataclass(frozen=True)
class TaskHold:
    task_id: str | None
    state: str
    revision: int | None


class TaskSchedulingHeld(AssistantError):
    def __init__(self, hold):
        super().__init__(409, "ASSISTANT_TASK_HELD", "This task is paused, canceled or unavailable; automatic execution is held")
        self.hold = hold


async def held_task_locked(db, session, *, lock=False, resume_command_id=None, replacing_continuation=False):
    """Inspect persisted lineage; a supplied ToolContext cannot erase a hold.

    V2 checks only current state (owner, membership, project, task controls).
    It does not walk the Task's source graph (PERSONAL_ASSISTANT_DESIGN_V2.md 4.2).
    """
    current, seen = session, set()
    while current is not None:
        if current.is_deleted or current.id in seen or len(seen) >= 64:
            return TaskHold(None, "unavailable", None)
        seen.add(current.id)
        task = await execution_task_locked(db, current.id, lock=lock)
        if task is not None:
            if task.user_id != session.user_id or task.workspace_id != session.workspace_id:
                return TaskHold(None, "unavailable", None)
            from assistant.commands import _authority, _project
            from db.models.user import User
            try:
                await _authority(db, user_id=task.user_id, workspace_id=task.workspace_id,
                                 main_id=task.assistant_session_id)
                await _project(db, task.project_id, task.user_id, task.workspace_id)
            except AssistantError:
                return TaskHold(task.id, "unavailable", task.control_revision)
            if (current.project_id != task.project_id or current.kind != "normal"
                    or not await db.scalar(select(User.id).where(User.id == task.user_id,
                        User.is_active.is_(True), User.is_deleted.is_(False)))):
                return TaskHold(task.id, "unavailable", task.control_revision)
            if task.desired_state != "running":
                return TaskHold(task.id, task.desired_state, task.control_revision)
            if task.continuation_policy and await _automatic_input_without_grant(db, task, current):
                return TaskHold(task.id, "continuation_expired", task.control_revision)
            if task.observed_state == "resuming":
                from assistant.control import pending_resume_locked
                pending = await pending_resume_locked(db, task.id)
                if pending is not None and pending.id != resume_command_id:
                    return TaskHold(task.id, "resuming", task.control_revision)
        if not current.parent_id:
            return None
        parent = await db.scalar(select(Session).where(Session.id == current.parent_id,
            Session.user_id == session.user_id, Session.workspace_id == session.workspace_id,
            Session.is_deleted.is_(False)))
        if parent is None:
            # Isolated descendants cannot escape a missing or reassigned
            # parent. Ordinary legacy Sessions keep their existing behavior.
            return TaskHold(None, "unavailable", None) if session.memory_policy == "assistant_isolated" else None
        current = parent
    return None


async def _automatic_input_without_grant(db, task, session) -> bool:
    """An automatic step still queued under a retained grant waits once it ended.

    Only unclaimed inputs that carry continuation authority are affected: a
    step already running finishes, and human or ordinary assistant inputs run
    normally (one read, only for a task with a continuation policy).
    """
    from assistant.continuation import _expired
    from db.models.agent_inbox import AgentInboxItem
    policy = task.continuation_policy or {}
    try:
        active = policy.get("state") == "active" and not _expired(policy)
    except AssistantError:
        active = False
    if active:
        return False
    refs = (await db.scalars(select(AgentInboxItem.origin_ref).where(AgentInboxItem.session_id == session.id,
        AgentInboxItem.user_id == task.user_id, AgentInboxItem.state == "accepted"))).all()
    return any((ref or {}).get("continuation_authority") for ref in refs)


async def require_runnable_locked(db, session, *, lock=False, resume_command_id=None, replacing_continuation=False):
    hold = await held_task_locked(db, session, lock=lock, resume_command_id=resume_command_id,
                                  replacing_continuation=replacing_continuation)
    if hold is not None:
        raise TaskSchedulingHeld(hold)


async def task_hold(session_id, user_id):
    if not session_id or not user_id:
        return None
    async with get_db_session(read_only=True) as db:
        # The Session and the Task it executes in one read: most Sessions run
        # none and have no parent, and held_task_locked would find no hold.
        row = (await db.execute(select(Session, AssistantTask.id).outerjoin(
            AssistantTask, AssistantTask.execution_session_id == Session.id).where(
            Session.id == session_id, Session.user_id == user_id))).first()
        if row is None:
            return None
        session, task_id = row
        if task_id is None and not session.parent_id and not session.is_deleted:
            return None
        return await held_task_locked(db, session)


async def observe_task_hold(session_id, user_id):
    """Observe a monitor hold in one new read per poll.

    This only requests cancellation; it cannot admit a run or authorize any
    provider/tool dispatch. Those boundaries use task_hold or
    require_runnable_locked.
    """
    return await task_hold(session_id, user_id)


async def require_runnable(session_id, user_id, *, abort=None):
    hold = await task_hold(session_id, user_id)
    if hold is not None:
        if abort is not None:
            abort.set()
        raise TaskSchedulingHeld(hold)
