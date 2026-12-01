"""Select the most recent comparable step usage and persist its request anchor."""
from agent.turn_state import MessageScan
from models.message import InputTokenAnchor, TokenUsage


def current_context_usage(msgs: list, scan: MessageScan) -> TokenUsage | None:
    """Use the newest step, excluding usage measured before a replacement.

    Compaction replays its summary before the preserved tail. A tail message
    can therefore be last in model order while its usage still describes the
    old, much larger prompt. Message IDs ascend with creation (as in the
    termination rule), so only steps newer than the summary are applicable.
    """
    latest = scan.last_finished
    if latest is None or getattr(latest, "summary", False):
        return None
    summary_id = max((message.id for message in msgs
                      if getattr(message, "summary", False) and message.finish
                      and not getattr(message, "error", None)), default="")
    if latest.id <= summary_id:
        return None
    return getattr(latest, "tokens", None)


def step_token_usage(total_usage: dict, *, input_anchor: InputTokenAnchor | None = None) -> TokenUsage:
    """A step's provider usage as stored on its message and summed per Session."""
    return TokenUsage(
        input=total_usage.get("input", 0),
        input_anchor=input_anchor,
        output=total_usage.get("output", 0),
        cache=total_usage.get("cache", 0),
        cache_read=total_usage.get("cache_read"),
        cache_write=total_usage.get("cache_write"),
        total=total_usage.get("total", 0),
        cost=total_usage.get("cost", 0.0),
        credits=total_usage.get("credits"),
    )
