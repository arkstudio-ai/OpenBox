"""A session's title, generated once from its first user message.

The loop starts ``_ensure_title`` alongside the first reply and never awaits
it; a failed or superseded generation falls back to the message's first
line, or is skipped. Moved out of ``agent/loop.py`` unchanged; the loop
re-exports these names (4bb0d546:docs/kernel-refactor/core-split.md).
"""
from core.log import create_logger
from models.message import MessageWithParts
from session.session import get_session, set_session_title

# The moved code keeps the logger it had in agent/loop.py.
log = create_logger("agent.loop")


async def _ensure_title(session_id: str, user_msg: MessageWithParts, user_id: str = "default") -> None:
    """Generate a title with the user's selected model, falling back to truncation."""
    try:
        text = ""
        for part in (user_msg.parts or []):
            p = part if isinstance(part, dict) else (part.model_dump() if hasattr(part, "model_dump") else {})
            if isinstance(p, dict) and p.get("type") == "text":
                # Skip synthetic parts
                if p.get("synthetic"):
                    continue
                text = p.get("text", "")
                break

        if not text:
            return

        # Try LLM-based title generation
        try:
            from agent.model.resolve import resolve
            from core.config import get_config

            # The message freezes the user's choice for this turn. Only legacy
            # messages without that snapshot need the session's current model.
            requested_model = user_msg.model
            if not requested_model:
                session = await get_session(session_id, user_id=user_id)
                if session is None:
                    return
                requested_model = session.model
            model_id, _ = resolve(requested_model, get_config(), context=f"title for session {session_id}")
            title = await _generate_title_with_llm(
                text, model_id=model_id, session_id=session_id, user_id=user_id,
            )
        except Exception as e:
            from question.runtime import RunRevoked
            if isinstance(e, RunRevoked):
                raise
            log.debug(f"LLM title generation failed, using truncation: {e}")
            title = None

        if not title:
            # Fallback: truncate first line
            title = text.split("\n")[0][:100].strip()
            if len(text.split("\n")[0]) > 100:
                title += "..."

        await set_session_title(session_id, title, user_id=user_id, only_untitled=True)
    except Exception as e:
        from question.runtime import RunRevoked
        if isinstance(e, RunRevoked):
            # A new turn replaced the one this title described; nobody awaits this task.
            log.debug(f"Title skipped for superseded turn in {session_id}")
            return
        log.warning(f"Failed to generate title: {e}")


async def _generate_title_with_llm(
    user_text: str, *, model_id: str, session_id: str = "", user_id: str = "",
) -> str | None:
    """Generate a session title with the resolved user-selected model.

    No max_tokens limit — thinking models need space for reasoning before content.
    """
    try:
        import litellm
        litellm.drop_params = True
        from agent.model.llm import _get_provider_kwargs, metered_completion
        from tool.framework.tool import ToolContext

        provider_kwargs = _get_provider_kwargs(model_id)

        response = await metered_completion(
            ctx=ToolContext(session_id=session_id, user_id=user_id), billing_kind="title",
            model=model_id,
            messages=[
                {"role": "user", "content": (
                    "Generate a short title (max 10 words) for this conversation based on the user's message below. "
                    "Reply with ONLY the title text, nothing else. No quotes, no explanation.\n\n"
                    f"User message: {user_text[:500]}"
                )},
            ],
            temperature=0.6,
            **provider_kwargs,
        )

        title = (response.choices[0].message.content or "").strip()
        # Clean up: remove thinking tags, quotes, get first non-empty line
        import re
        title = re.sub(r"<think>[\s\S]*?</think>\s*", "", title)
        title = title.strip('"\'')
        lines = [l.strip() for l in title.split("\n") if l.strip()]
        title = lines[0] if lines else None
        if title and len(title) > 80:
            title = title[:77] + "..."
        return title

    except Exception as e:
        from question.runtime import RunRevoked
        if isinstance(e, RunRevoked):
            raise
        log.debug(f"LLM title generation error: {e}")
        return None
