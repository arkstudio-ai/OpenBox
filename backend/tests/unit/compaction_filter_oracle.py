"""The message-level compaction filter, kept as a test oracle.

This was ``session.compaction.filter_compacted``. Production never called it:
the model context comes from the canonical event surface
(``session.request_checkpoint.load_canonical_model_surface``). Tests use it to
check that the public Message rows a compaction leaves behind still describe
the same boundary, summary and preserved tail.
"""
from models.message import MessageWithParts
from core.log import create_logger

log = create_logger("tests.compaction_filter_oracle")


async def filter_compacted(messages: list[MessageWithParts]) -> list[MessageWithParts]:
    """Filter messages to only include those after the last compaction boundary.

    A compaction boundary is a user message with a compaction part whose
    corresponding assistant response has summary=True and a finish reason.

    Scans from newest to oldest. When a boundary is found, older messages are
    discarded — except a tail the compaction marked to survive verbatim, which
    is spliced back in ahead of the boundary. Without that tail the model gets
    a prose description of what it was doing instead of the thing itself, and
    re-reads files it had just read.

    The result is [boundary_user_msg, summary_msg, *preserved_tail, ...newer]:
    the summary first, because it stands in for everything older than the tail.
    Array position is therefore not chronological.
    """
    if not messages:
        return messages

    # Work from newest to oldest
    reversed_msgs = list(reversed(messages))

    # Track which user message IDs have completed compaction summaries
    completed_compaction_parents: set[str] = set()

    # First pass: find assistant messages with summary=True and finish set
    for msg in reversed_msgs:
        role = msg.role if isinstance(msg.role, str) else msg.role.value
        if role == "assistant" and msg.summary and msg.finish:
            if msg.parent_id:
                completed_compaction_parents.add(msg.parent_id)

    if not completed_compaction_parents:
        return messages

    # Second pass: find the boundary user message and truncate
    result = []
    boundary: MessageWithParts | None = None
    tail_start_id: str | None = None
    covered_message_ids: set[str] = set()
    for msg in reversed_msgs:
        result.append(msg)

        role = msg.role if isinstance(msg.role, str) else msg.role.value
        if role == "user" and msg.id in completed_compaction_parents:
            part = _compaction_part(msg)
            descriptor = _replacement_descriptor(part) if part is not None else None
            # ``False`` means this row advertises the new protocol but its
            # metadata is partial/corrupt. It must not become a lossy boundary;
            # keep scanning for an older valid compaction instead. ``None`` is
            # a legacy descriptor and retains the historical behaviour.
            if part is not None and descriptor is not False:
                boundary = msg
                tail_start_id = part.get("tail_start_id")
                if isinstance(descriptor, dict):
                    covered_message_ids = set(descriptor["covered_message_ids"])
                break  # Found the boundary - stop here

    result.reverse()  # Restore chronological order (old -> new)

    if boundary is None:
        return messages

    # A modern replacement cites its exact shadowed Message set.  It normally
    # lies entirely before the boundary already; filtering it explicitly makes
    # the context rule stable if a legacy reorder placed one cited row later.
    if covered_message_ids:
        result = [message for message in result if message.id not in covered_message_ids]

    if not tail_start_id:
        return result

    # The summary describes everything before the tail, so it has to come
    # first — reading recent work and only then a summary of what preceded it
    # reads as if the older material happened afterwards.
    summary_idx = next(
        (i for i, m in enumerate(result)
         if i > 0 and m.parent_id == boundary.id and m.summary),
        -1,
    )
    if summary_idx < 0:
        return result

    tail_idx = next((i for i, m in enumerate(messages) if m.id == tail_start_id), -1)
    boundary_idx = next(i for i, m in enumerate(messages) if m.id == boundary.id)
    if tail_idx < 0:
        log.debug(f"Compaction tail {tail_start_id} no longer present")
        return result

    tail = [
        message for message in messages[tail_idx:boundary_idx]
        if message.id not in covered_message_ids
    ]
    if not tail:
        return result

    log.debug(f"Preserving {len(tail)} messages verbatim from {tail_start_id}")
    return result[:summary_idx + 1] + tail + result[summary_idx + 1:]


def _compaction_part(msg: MessageWithParts) -> dict | None:
    """The message's compaction part as a dict, or None."""
    for part in (msg.parts or []):
        p = part if isinstance(part, dict) else (
            part.model_dump() if hasattr(part, "model_dump") else None)
        if isinstance(p, dict) and p.get("type") == "compaction":
            return p
    return None


def _replacement_descriptor(part: dict) -> dict | None | bool:
    """Validate modern replacement metadata; ``None`` denotes legacy.

    The odd-looking ``False`` result is deliberate: it distinguishes a legacy
    CompactionPart (no range fields at all) from a partially written modern
    descriptor, which must fail closed rather than discard transcript history.
    """
    fields = {
        "source_event_start": part.get("source_event_start"),
        "source_event_end": part.get("source_event_end"),
        "source_event_digest": part.get("source_event_digest"),
        "covered_message_ids": part.get("covered_message_ids"),
        "replacement_id": part.get("replacement_id"),
    }
    present = [value is not None for value in fields.values()]
    if not any(present):
        return None
    if not all(present):
        return False
    start = fields["source_event_start"]
    end = fields["source_event_end"]
    digest = fields["source_event_digest"]
    covered = fields["covered_message_ids"]
    replacement_id = fields["replacement_id"]
    if (
        isinstance(start, bool)
        or not isinstance(start, int)
        or start < 1
        or isinstance(end, bool)
        or not isinstance(end, int)
        or end < start
        or not isinstance(digest, str)
        or len(digest) != 64
        or not isinstance(covered, list)
        or not covered
        or not all(isinstance(message_id, str) and message_id for message_id in covered)
        or len(set(covered)) != len(covered)
        or not isinstance(replacement_id, str)
        or not replacement_id
    ):
        return False
    return fields
