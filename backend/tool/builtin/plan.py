"""Plan mode tools: switch between build and plan agents."""
from pydantic import BaseModel

from core.log import create_logger
from tool.framework.tool import ToolResult, ToolContext, define_tool

log = create_logger("tool.plan")

PLAN_EXIT_DESCRIPTION = """\
Use this tool when you have completed the planning phase and are ready to exit plan agent.

This tool will ask the user if they want to switch to build agent to start implementing the plan.

Call this tool:
- After you have written a complete plan to the plan file
- After you have clarified any questions with the user
- When you are confident the plan is ready for implementation

Do NOT call this tool:
- Before you have created or finalized the plan
- If you still have unanswered questions about the implementation
- If the user has indicated they want to continue planning\
"""


PLAN_ENTER_DESCRIPTION = """\
Use this tool to suggest switching to plan agent when the user's request would benefit from planning before implementation.

If they explicitly mention wanting to create a plan ALWAYS call this tool first.

This tool will ask the user if they want to switch to plan agent.

Call this tool when:
- The user's request is complex and would benefit from planning first
- You want to research and design before making changes
- The task involves multiple files or significant architectural decisions

Do NOT call this tool:
- For simple, straightforward tasks
- When the user explicitly wants immediate implementation\
"""


class PlanEnterArgs(BaseModel):
    pass


async def execute_enter(args: PlanEnterArgs, ctx: ToolContext) -> ToolResult:
    """Ask user for confirmation, then create a synthetic plan message."""
    from question.question import ask, Question, QuestionOption
    from session.session import get_session, plan_path_for, create_user_message

    session = await get_session(ctx.session_id, user_id=ctx.user_id or "default")
    if session:
        pp = await plan_path_for(session)
        rel_path = pp.replace("/workspace/", "")
    else:
        rel_path = ".openbox/plans/plan.md"

    answers = await ask(
        session_id=ctx.session_id,
        questions=[Question(
            question=(
                f"Would you like to switch to the plan agent and "
                f"create a plan saved to {rel_path}?"
            ),
            header="Plan Mode",
            options=[
                QuestionOption(
                    label="Yes",
                    description="Switch to plan agent for research and planning",
                ),
                QuestionOption(
                    label="No",
                    description="Stay with build agent to continue making changes",
                ),
            ],
            custom=False,
        )],
        tool={"messageID": ctx.message_id, "callID": ctx.part_id} if ctx.part_id else None,
        # Not optional: the question is filed and delivered by user id, so
        # leaving it at the default asked a user who does not exist. The
        # dialog never reached anyone and the tool blocked until the run was
        # killed — build mode could propose plan mode but never enter it.
        user_id=ctx.user_id or "default",
        continuation={"kind": "plan_enter", "plan_path": rel_path},
    )

    first_answer = answers[0][0] if answers and answers[0] else "No"
    if first_answer == "No":
        return ToolResult(title="Rejected", output="User chose to stay in build mode.", metadata={"rejected": True})

    # Create a synthetic user message that switches the agent to plan.
    await create_user_message(
        session_id=ctx.session_id,
        text="User has requested to enter plan mode. Switch to plan mode and begin planning.",
        agent="plan",
        model=session.model if session else None,
        synthetic=True,
        user_id=ctx.user_id or "default",
        run_fence=ctx.run_fence,
    )

    return ToolResult(
        title="Switching to plan agent",
        output=(
            f"User confirmed to switch to plan mode. A new message has been "
            f"created to switch you to plan mode. The plan file will be at "
            f"{rel_path}. Begin planning."
        ),
        metadata={},
    )


plan_enter_tool = define_tool(
    "plan_enter",
    description=PLAN_ENTER_DESCRIPTION,
    parameters=PlanEnterArgs,
    execute=execute_enter,
    sandbox_required=False,
    parallel_safe=False,
    interaction="question",
    persisted_metadata=frozenset({"questions", "answers"}),
)


def _part_data(part) -> dict:
    return part if isinstance(part, dict) else (part.model_dump() if hasattr(part, "model_dump") else part)


async def _save_plan_part(plan_part, *, is_new: bool, user_id: str, run_fence) -> None:
    from session.session import save_part
    await save_part(plan_part, is_new=is_new, user_id=user_id, run_fence=run_fence)


async def upsert_plan_part(
    session_id: str,
    message_id: str,
    session,
    *,
    user_id: str,
    run_fence: tuple[str, str, int] | None = None,
) -> None:
    """Create or refresh the plan card after a plan step (tool.builtin.plan_mode).

    A card is created only from a write to the plan directory in this step's
    message (or, failing that, from its text); a card on another message of
    the session is refreshed instead of duplicated. A card under review through
    a question (``review_via_question``) keeps the reviewed content.
    """
    from agent.extensions import context_isolated
    from models.message import PlanPart
    from session.session import get_messages, plan_path_for

    plan_file = await plan_path_for(session)
    # A session cut off from the person's context is an assistant Task's
    # execution: its plan is reviewed through the parent's question.
    review_via_question = context_isolated(session)
    content = None

    messages = await get_messages(session_id, user_id=user_id)
    current = next((message for message in messages if message.id == message_id), None)
    existing_parts = [_part_data(part) for part in (current.parts if current is not None else [])]
    existing_plan_part = None
    for part_data in existing_parts:
        if not part_data:
            continue
        if part_data.get("type") == "plan":
            existing_plan_part = part_data
        if (
            not content
            and part_data.get("type") == "tool"
            and part_data.get("tool") == "write"
            and ".openbox/plans/" in (part_data.get("input") or {}).get("file_path", "")
        ):
            write_content = (part_data.get("input") or {}).get("content", "")
            if write_content:
                content = write_content
                log.info(f"[PlanPart] Got {len(content)} chars from write tool part")

    if existing_plan_part:
        if existing_plan_part.get("review_via_question") and existing_plan_part.get("status") != "writing":
            return
        if content:
            await _save_plan_part(PlanPart(
                id=existing_plan_part["id"],
                path=plan_file,
                status=existing_plan_part.get("status", "writing"),
                content=content,
                review_via_question=review_via_question,
                session_id=session_id,
                message_id=message_id,
            ), is_new=False, user_id=user_id, run_fence=run_fence)
        return

    for msg in reversed(messages):
        for part in reversed(msg.parts):
            pd = _part_data(part)
            if isinstance(pd, dict) and pd.get("type") == "plan":
                if pd.get("review_via_question") and pd.get("status") != "writing":
                    continue
                if content:
                    await _save_plan_part(PlanPart(
                        id=pd["id"],
                        path=plan_file,
                        status=pd.get("status", "writing"),
                        content=content,
                        review_via_question=review_via_question,
                        session_id=session_id,
                        message_id=pd.get("message_id", msg.id),
                    ), is_new=False, user_id=user_id, run_fence=run_fence)
                return

    # No card anywhere: only this message's own write or, failing that, its
    # text (the plan file read back could be stale from an earlier step).
    if not content:
        text_parts = [part_data["text"] for part_data in existing_parts
                      if part_data and part_data.get("type") == "text" and part_data.get("text")]
        if text_parts:
            content = "\n\n".join(text_parts)
            log.info(f"[PlanPart] Using {len(content)} chars from text parts")
    if not content:
        return

    await _save_plan_part(PlanPart(
        path=plan_file,
        status="writing",
        content=content,
        review_via_question=review_via_question,
        session_id=session_id,
        message_id=message_id,
    ), is_new=True, user_id=user_id, run_fence=run_fence)
    log.info(f"[PlanPart] Created PlanPart for message {message_id[:12]}")


async def _update_plan_part_status(
    session_id: str,
    status: str,
    message_id: str = "",
    user_id: str = "default",
    *,
    run_fence: tuple[str, str, int] | None = None,
) -> None:
    """Find the most recent PlanPart in the session and update its status.

    If no PlanPart exists yet, create one by extracting content from write tool
    parts that wrote to the plan file.
    """
    from session.session import get_messages, get_session, plan_path_for
    from models.message import PlanPart

    messages = await get_messages(session_id, user_id=user_id)
    # Search from most recent message backward for existing PlanPart
    for msg in reversed(messages):
        for part in reversed(msg.parts):
            part_data = _part_data(part)
            if isinstance(part_data, dict) and part_data.get("type") == "plan":
                plan_part = PlanPart(
                    id=part_data["id"],
                    path=part_data.get("path", ""),
                    status=status,
                    content=part_data.get("content", ""),
                    session_id=session_id,
                    message_id=part_data.get("message_id", msg.id),
                )
                await _save_plan_part(plan_part, is_new=False, user_id=user_id, run_fence=run_fence)
                log.info(f"Updated PlanPart {plan_part.id} status to '{status}'")
                return

    # No PlanPart found — create one from write tool content
    session = await get_session(session_id, user_id=user_id)
    plan_file = await plan_path_for(session) if session else ""
    content = ""
    target_msg_id = message_id

    for msg in reversed(messages):
        for part in reversed(msg.parts):
            part_data = _part_data(part)
            if (
                isinstance(part_data, dict)
                and part_data.get("type") == "tool"
                and part_data.get("tool") == "write"
                and ".openbox/plans/" in (part_data.get("input") or {}).get("file_path", "")
            ):
                content = (part_data.get("input") or {}).get("content", "")
                if not target_msg_id:
                    target_msg_id = msg.id
                break
        if content:
            break

    if content:
        plan_part = PlanPart(
            path=plan_file,
            status=status,
            content=content,
            session_id=session_id,
            message_id=target_msg_id,
        )
        await _save_plan_part(plan_part, is_new=True, user_id=user_id, run_fence=run_fence)
        log.info(f"Created PlanPart with status '{status}' from write tool content ({len(content)} chars)")
    else:
        log.warning(f"No PlanPart found in session {session_id} to update status to '{status}'")


class PlanExitArgs(BaseModel):
    pass


async def execute_exit(args: PlanExitArgs, ctx: ToolContext) -> ToolResult:
    """Ask a durable task review, or show the ordinary session's PlanCard."""
    from assistant.plans import review
    if await review(ctx):
        # Durable ask normally exits with QuestionSuspended. Never fall back
        # to the raw plan endpoint if a managed review returns unexpectedly.
        raise RuntimeError("The plan review did not suspend its execution")
    # Mark plan as ready
    await _update_plan_part_status(
        ctx.session_id,
        "ready",
        message_id=ctx.message_id,
        user_id=ctx.user_id or "default",
        run_fence=ctx.run_fence,
    )

    return ToolResult(
        title="Plan ready for review",
        output=(
            "Plan marked as ready. The user will review and accept or reject it. "
            "Do NOT continue — stop here and wait for the user's decision."
        ),
        metadata={"plan_ready": True},
    )


plan_exit_tool = define_tool(
    "plan_exit",
    description=PLAN_EXIT_DESCRIPTION,
    parameters=PlanExitArgs,
    execute=execute_exit,
    sandbox_required=False,
    parallel_safe=False,
    interaction="approval",
    persisted_metadata=frozenset({"questions", "answers"}),
)
