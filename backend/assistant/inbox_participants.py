"""Assistant writes that commit with an Inbox transition under its Session lock."""
from functools import partial

from sqlalchemy import select

from agent.extensions.contracts import InboxSubscription
from agent.extensions.inbox import BindInput, ClaimBoundary, InputOptions, NewInput, SubmissionChanged, TurnResult


async def verify_voice(db, event: InputOptions) -> None:
    """A recording must be authenticated before its reference enters the request digest."""
    asset_id = event.pending.pop("voice_asset_id", None)
    if not asset_id:
        return
    if not isinstance(asset_id, str) or event.origin != "human" or not event.client_id or event.attachments:
        raise ValueError("Voice requires a human client identity and no attachments")
    from assistant.voice_messages import bind_locked
    reference = await bind_locked(db, asset_id=asset_id, text=event.prompt,
                                  user_id=event.session.user_id, workspace_id=event.session.workspace_id)
    event.origin_ref = {**event.origin_ref, "voice_message": reference}


async def check_link(db, event: NewInput) -> None:
    # The link may have committed since the HTTP route selected the ordinary input path.
    if event.session.kind == "assistant" or event.origin == "system_recovery":
        return
    from assistant.policy import AssistantError
    from db.models.assistant import AssistantCommand, AssistantTask
    linked = await db.scalar(select(AssistantTask.id).join(AssistantCommand,
        AssistantCommand.target_id == AssistantTask.id).where(
        AssistantTask.execution_session_id == event.session.id, AssistantCommand.action == "task_link").limit(1))
    if linked and event.origin_ref.get("task_id") != linked:
        raise AssistantError(409, "ASSISTANT_LINK_CHANGED", "Conversation was linked; retry this input through its task")


async def bind_review(db, event: BindInput) -> None:
    from assistant.review_baseline import bind_locked
    event.origin_ref = await bind_locked(db, event.session, event.origin, event.origin_ref)


async def expire_steers(db, event: ClaimBoundary) -> None:
    from assistant.steering import expire_task_steers_locked
    await expire_task_steers_locked(db, event.session)


async def record_submission(db, event: SubmissionChanged) -> None:
    from assistant import commands
    record = {
        "applied": commands.record_submission_applied_locked,
        "canceled": commands.record_submission_canceled_locked,
        "not_applied": commands.record_submission_not_applied_locked,
    }[event.disposition]
    await record(db, event.session, event.row, now=event.now)


async def record_result(db, event: TurnResult) -> None:
    from assistant import results
    result = await results.record_execution_result_locked(db, event.session, lease=event.lease,
        result_message_id=event.result_message_id, inbox_rows=event.inbox_rows, outcome=event.outcome, now=event.now)
    if result is not None:
        event.after_commit.append(partial(results.on_execution_result_committed, result.id))


# Production verification uses the same transition/name pairs.
HANDLERS = (
    (InputOptions, "assistant.voice", verify_voice),
    (NewInput, "assistant.link", check_link),
    (BindInput, "assistant.review_baseline", bind_review),
    (ClaimBoundary, "assistant.steering", expire_steers),
    (SubmissionChanged, "assistant.task_submission", record_submission),
    (TurnResult, "assistant.task_result", record_result),
)


def register_inbox(registry) -> None:
    for transition, name, callback in HANDLERS:
        registry.add_inbox_handler(transition, InboxSubscription(name, callback))
