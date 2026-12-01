"""Choosing how much recent history survives a compaction verbatim.

Summarising the whole conversation and keeping only the prose leaves the model
with a description of what it was doing instead of the thing itself: the file
it just read, the exact error it just hit, the arguments of the call that
failed. The next turn then re-reads and re-runs to recover them.

So a tail of recent messages is kept as-is alongside the summary, sized to a
token budget. Ported from opencode's SessionCompaction.select(), including its
turn awareness — the split lands on a message boundary inside a turn, never
between a user message and the assistant work answering it.

Whenever everything from the newest request onward fits the budget, the
request is in the tail, so the model reads the question itself after a
compaction rather than the summarizer's account of it.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from agent.context.history import to_llm_messages
from core.log import create_logger
from core.token import token_estimate

log = create_logger("agent.compaction_select")

# Floor and ceiling for the preserved tail, in tokens. The floor keeps the tail
# useful on small-context models; the ceiling stops it eating a 1M window.
MIN_PRESERVE_RECENT_TOKENS = 8_000
MAX_PRESERVE_RECENT_TOKENS = 60_000
PRESERVE_RECENT_FRACTION = 0.25


@dataclass
class Turn:
    """One user message and every assistant message answering it."""

    start: int
    end: int
    id: str


@dataclass
class Selection:
    """head is summarised; everything from tail_start_id onward is kept as-is."""

    head: list
    tail_start_id: str | None = None


def preserve_recent_budget(usable_tokens: int, configured: int | None = None) -> int:
    """How many tokens of recent history to keep verbatim."""
    if configured is not None:
        return max(0, configured)
    quarter = int(usable_tokens * PRESERVE_RECENT_FRACTION)
    return min(MAX_PRESERVE_RECENT_TOKENS, max(MIN_PRESERVE_RECENT_TOKENS, quarter))


def _role(msg) -> str:
    role = getattr(msg, "role", "")
    return role if isinstance(role, str) else getattr(role, "value", "")


def _field(part, name: str):
    return part.get(name) if isinstance(part, dict) else getattr(part, name, None)


def _has_compaction_part(msg) -> bool:
    for part in (getattr(msg, "parts", None) or []):
        if _field(part, "type") == "compaction":
            return True
    return False


def _is_request(msg) -> bool:
    """A user message with content of its own, not only a synthetic platform note.

    "Context was compacted. Continue working on the current task." opens a turn
    like any user message, but the request it continues is the one before it.
    """
    return any(not (_field(part, "type") == "text" and _field(part, "synthetic"))
               for part in (getattr(msg, "parts", None) or []))


def turns(messages: list) -> list[Turn]:
    """Group messages into turns, each opened by a real user message.

    Compaction requests are skipped: they are bookkeeping, not a turn the model
    would recognise as a unit of work.
    """
    result: list[Turn] = []
    for i, msg in enumerate(messages):
        if _role(msg) != "user" or _has_compaction_part(msg):
            continue
        result.append(Turn(start=i, end=len(messages), id=msg.id))
    for i in range(len(result) - 1):
        result[i].end = result[i + 1].start
    return result


def estimate(messages: list) -> int:
    """Token size of a message slice as the model will actually receive it.

    Measured on the serialized request rather than by summing part fields:
    tool names, call ids, roles and JSON structure ran ~18% of a real session's
    tokens, and a budget that ignores them is a budget the tail quietly exceeds.
    """
    if not messages:
        return 0
    try:
        return token_estimate(json.dumps(to_llm_messages(messages), default=str))
    except Exception as e:
        log.debug(f"Falling back to field-sum estimate: {e}")
        return _estimate_parts(messages)


def _estimate_parts(messages: list) -> int:
    """Sum of the text-bearing part fields. Undercounts, but never raises."""
    total = 0
    for msg in messages:
        for part in (getattr(msg, "parts", None) or []):
            p = part if isinstance(part, dict) else (
                part.model_dump() if hasattr(part, "model_dump") else {})
            for field in ("text", "output", "error"):
                value = p.get(field)
                if value:
                    total += token_estimate(str(value))
            if p.get("input"):
                total += token_estimate(str(p["input"]))
    return total


def split_turn(messages: list, turn: Turn, budget: int, *, measure=estimate) -> tuple[int, str] | None:
    """Find the earliest split inside `turn` whose tail fits `budget`.

    Never splits at turn.start: the user message that opened the turn stays
    with the head, so the tail cannot begin mid-exchange with no prompt.
    """
    if budget <= 0 or turn.end - turn.start <= 1:
        return None
    # Each candidate is a suffix of whole messages, including the tool results
    # attached to each assistant message. Price the actual projected suffix so
    # wire framing and the image window still participate in the boundary.
    left, right = turn.start + 1, turn.end
    while left < right:
        middle = (left + right) // 2
        if measure(messages[middle:turn.end]) <= budget:
            right = middle
        else:
            left = middle + 1
    return (left, messages[left].id) if left < turn.end else None


def select(messages: list, usable_tokens: int, configured_budget: int | None = None,
           tail_turns: int | None = None, *, measure=estimate) -> Selection:
    """Split history into a part to summarise and a tail to keep verbatim.

    tail_turns caps how many recent turns are eligible; 0 disables the tail
    entirely, restoring summary-only behaviour.
    """
    if tail_turns is not None and tail_turns <= 0:
        return Selection(head=messages)

    budget = preserve_recent_budget(usable_tokens, configured_budget)
    all_turns = turns(messages)
    if not all_turns:
        return Selection(head=messages)

    recent = all_turns if tail_turns is None else all_turns[-tail_turns:]

    total = 0
    keep: tuple[int, str] | None = None
    # Walk backwards so the newest turns are the ones that fit.
    for turn in reversed(recent):
        size = measure(messages[turn.start:turn.end])
        if total + size <= budget:
            total += size
            keep = (turn.start, turn.id)
            continue
        split = split_turn(messages, turn, budget - total, measure=measure)
        if split:
            keep = split
        elif keep is None:
            log.info(f"compaction tail: nothing fits (budget={budget}, turn={size})")
        break

    if keep is not None and keep[0] == 0:
        # Everything fits. Keeping it all would summarise nothing and the loop
        # would compact again; summarising it all would fold the request being
        # answered, and the next call would carry only the summary's account of
        # it. Summarise what precedes the newest request instead. A platform
        # note such as the compaction continuation is not that request.
        request = next((turn for turn in reversed(all_turns) if _is_request(messages[turn.start])), None)
        if request is not None and request.start > 0:
            return Selection(head=messages[:request.start], tail_start_id=request.id)

    if keep is None or keep[0] == 0:
        # Splitting at 0 would keep everything and summarise nothing.
        return Selection(head=messages)
    return Selection(head=messages[:keep[0]], tail_start_id=keep[1])
