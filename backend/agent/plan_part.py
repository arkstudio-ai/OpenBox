"""The plan card of a plan-agent step (``PlanPart``).

After each step of the plan agent the loop creates or refreshes one
``PlanPart`` from the plan file the step wrote. Moved out of
``agent/loop.py`` unchanged; the loop re-exports ``_upsert_plan_part``
(4bb0d546:docs/kernel-refactor/core-split.md).
"""
from core.log import create_logger
from models.message import PlanPart
from session.session import save_part

# The moved code keeps the logger it had in agent/loop.py.
log = create_logger("agent.loop")


async def _upsert_plan_part(
    session_id: str,
    message_id: str,
    sandbox,
    session,
    user_id: str = "default",
    run_fence: tuple[str, str, int] | None = None,
) -> None:
    """Create or update a PlanPart on the current assistant message.

    Called every step when the plan agent is active.
    Only creates a PlanPart if the current message contains a write tool
    that wrote to the plan file. Updates existing PlanParts with fresh content.
    """
    from session.session import plan_path_for as _plan_path
    from session.request_checkpoint import load_canonical_model_surface

    plan_file = await _plan_path(session)
    content = None

    surface = await load_canonical_model_surface(
        session_id,
        user_id=user_id,
        run_fence=run_fence,
        repair_tail=False,
    )
    messages = list(surface.messages)
    current = next((message for message in messages if message.id == message_id), None)
    existing_parts = [
        part if isinstance(part, dict) else part.model_dump()
        for part in (current.parts if current is not None else [])
    ]
    existing_plan_part = None
    for part_data in existing_parts:
        if not part_data:
            continue
        # Check for existing PlanPart on THIS message
        if part_data.get("type") == "plan":
            existing_plan_part = part_data
        # Check for write tool that wrote to plan file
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

    # If this message already has a PlanPart, update its content
    if existing_plan_part:
        if existing_plan_part.get("review_via_question") and existing_plan_part.get("status") != "writing":
            return
        if content:
            plan_part = PlanPart(
                id=existing_plan_part["id"],
                path=plan_file,
                status=existing_plan_part.get("status", "writing"),
                content=content,
                review_via_question=getattr(session, "memory_policy", None) == "assistant_isolated",
                session_id=session_id,
                message_id=message_id,
            )
            await save_part(
                plan_part,
                is_new=False,
                user_id=user_id,
                run_fence=run_fence,
            )
        return

    # Check if a PlanPart already exists on another message in this session.
    # If so, don't create a duplicate — just update that one with fresh content.
    for msg in reversed(messages):
        for part in reversed(msg.parts):
            pd = part if isinstance(part, dict) else (part.model_dump() if hasattr(part, "model_dump") else part)
            if isinstance(pd, dict) and pd.get("type") == "plan":
                if pd.get("review_via_question") and pd.get("status") != "writing":
                    continue
                if content:
                    plan_part = PlanPart(
                        id=pd["id"],
                        path=plan_file,
                        status=pd.get("status", "writing"),
                        content=content,
                        review_via_question=getattr(session, "memory_policy", None) == "assistant_isolated",
                        session_id=session_id,
                        message_id=pd.get("message_id", msg.id),
                    )
                    await save_part(
                        plan_part,
                        is_new=False,
                        user_id=user_id,
                        run_fence=run_fence,
                    )
                return  # PlanPart exists elsewhere, don't create a new one

    # No PlanPart exists anywhere — only create one if we have content
    # from this message's write tool (not from reading the plan file,
    # which could be stale from a previous session step)
    if not content:
        # Fallback: collect text parts from current message
        text_parts = []
        for part_data in existing_parts:
            if part_data and part_data.get("type") == "text" and part_data.get("text"):
                text_parts.append(part_data["text"])
        if text_parts:
            content = "\n\n".join(text_parts)
            log.info(f"[PlanPart] Using {len(content)} chars from text parts")

    if not content:
        return  # Nothing to show yet

    plan_part = PlanPart(
        path=plan_file,
        status="writing",
        content=content,
        review_via_question=getattr(session, "memory_policy", None) == "assistant_isolated",
        session_id=session_id,
        message_id=message_id,
    )
    await save_part(
        plan_part,
        is_new=True,
        user_id=user_id,
        run_fence=run_fence,
    )
    log.info(f"[PlanPart] Created PlanPart for message {message_id[:12]}")
