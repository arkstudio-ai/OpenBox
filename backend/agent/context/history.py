"""Apply request-scoped history guards before projecting provider messages."""
from collections.abc import Mapping

from agent.context.message_projection import project_messages
from models.message import MessageWithParts


def to_llm_messages(
    msgs: list[MessageWithParts],
    user_id: str = "default",
    *,
    tool_replay_names: Mapping[str, str] | None = None,
    provider_replay_by_message: Mapping[str, list[dict]] | None = None,
    memory_projection_verified: bool = False,
    projected_kind: str | None = None,
    user_prefixes: Mapping[str, str] | None = None,
    user_positions: dict[str, int] | None = None,
) -> list[dict]:
    """Convert internal messages to LLM API format (``agent.context.message_projection``).

    Every message's parts first pass the guards of the layers above the
    kernel: transient memory bodies and a session kind's reads (the
    assistant's) are shown only when revalidated for this request
    (``projected_kind``: the kind whose step view projected these messages),
    and text reads are projected for replay.
    """
    def guard_parts(parsed: list[dict]) -> list[dict]:
        from agent.extensions import guard_history_part, guard_transient_part
        parsed = [guard_transient_part(part, verified=memory_projection_verified) for part in parsed]
        parsed = [guard_history_part(part, projected_kind=projected_kind) for part in parsed]
        from tool.builtin.read import project_text_read_part
        parsed = [project_text_read_part(part) for part in parsed]
        return parsed

    return project_messages(
        msgs,
        user_id,
        guard_parts=guard_parts,
        tool_replay_names=tool_replay_names,
        provider_replay_by_message=provider_replay_by_message,
        user_prefixes=user_prefixes,
        user_positions=user_positions,
    )
