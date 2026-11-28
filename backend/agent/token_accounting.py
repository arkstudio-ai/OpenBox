"""Token accounting of a run: which prompt size a step's usage describes.

``current_context_usage`` picks the newest provider usage that still
describes the current prompt, never one measured before a compaction
replaced history. Moved out of ``agent/loop.py`` unchanged; the loop
re-exports it (docs/kernel-refactor/core-split.md).
"""
from agent.turn_state import MessageScan
from models.message import TokenUsage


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
