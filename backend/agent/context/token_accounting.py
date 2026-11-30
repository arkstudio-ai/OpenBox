"""Token accounting of a run: the prompt size a step observed, and what it used.

``current_context_usage`` picks the newest provider usage that still
describes the current prompt, never one measured before a compaction
replaced history; ``observed_context_tokens`` adds what arrived since, so
compaction is decided on the request about to be sent rather than on an old
usage. ``step_token_usage`` turns a step's raw provider usage into the
``TokenUsage`` stored on its message and added to the Session total.
Written inline in ``run_loop`` before (4bb0d546:docs/kernel-refactor/core-split.md).
"""
from collections.abc import Callable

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


def observed_context_tokens(
    msgs: list,
    scan: MessageScan,
    *,
    project: Callable[[list], list[dict]],
) -> int:
    """The prompt size the next request starts from, as the provider counted it.

    Add fresh input to the most recent observed usage rather than treating an
    old usage as the request. ``project`` is the loop's provider projection
    (``agent.loop._to_llm_messages``); 0 when no usage applies.
    """
    from agent.context.budget import count_payload  # per call, as run_loop imported it

    usage = current_context_usage(msgs, scan)
    observed = 0
    if usage:
        new_messages = [msg for msg in msgs if msg.id > scan.last_finished.id]
        # Tool results arrive after the provider's usage even though
        # their Parts belong to that same assistant Message.
        additions = [item for item in project([scan.last_finished])
                     if item.get("role") != "assistant"]
        additions.extend(project(new_messages))
        observed = (usage.total or usage.input + usage.output) + count_payload(additions)
    return observed


def step_token_usage(total_usage: dict) -> TokenUsage:
    """A step's provider usage as stored on its message and summed per Session."""
    return TokenUsage(
        input=total_usage.get("input", 0),
        output=total_usage.get("output", 0),
        cache=total_usage.get("cache", 0),
        total=total_usage.get("total", 0),
        cost=total_usage.get("cost", 0.0),
        credits=total_usage.get("credits"),
    )
