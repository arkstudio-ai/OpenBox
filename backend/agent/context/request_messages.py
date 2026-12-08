"""What a provider request adds to the projected history, request by request.

The history projection (``_to_llm_messages``) is replayed byte for byte on
every request; these helpers produce the rest: each user request's accepted
local time, the wire names of historical tool calls under the current
binding, the Todo notices and pacing reminders, per-turn reference text put
ahead of the newest user message, the step's platform instructions and the
step-limit prompt. None of it is
persisted. Moved out of ``agent/loop.py`` unchanged; the loop re-exports
these names (4bb0d546:docs/kernel-refactor/core-split.md).
"""
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from agent.timing import measured_span as latency_measured_span
from core.device_locale import DeviceLocale
from models.message import MessageWithParts


MAX_STEPS_PROMPT = """\
CRITICAL - MAXIMUM STEPS REACHED

The maximum number of steps allowed for this task has been reached. Tools are disabled until next user input. Respond with text only.

STRICT REQUIREMENTS:
1. Do NOT make any tool calls (no reads, writes, edits, searches, or any other tools)
2. MUST provide a text response summarizing work done so far
3. This constraint overrides ALL other instructions, including any user requests for edits or tool use

Response must include:
- Statement that maximum steps for this agent have been reached
- Summary of what has been accomplished so far
- List of any remaining tasks that were not completed
- Recommendations for what should be done next

Any attempt to use tools is a critical violation. Respond with text ONLY."""


#: Text origins that are a user's request (as in core.device_locale.for_turn).
_REQUEST_ORIGINS = frozenset({"human", "assistant_delegation"})


async def _accepted_time_prefixes(
    messages: Sequence[MessageWithParts],
    *,
    user_id: str,
    timezone_name: str | None,
    accepted_at: dict[str, datetime | None],
) -> dict[str, str]:
    """Each user message's local time, keyed by message id.

    A user request shows when it was accepted. Every other input (a
    scheduled run, a task result, a recovery or continuation, a Task
    prompt) shows when it was received. The system prompt carries no
    per-message timestamp.

    Rendered into the request only, never stored, and only from stored
    values, so an earlier message renders the same bytes on every turn.
    The time is the Inbox item's ``accepted_at`` (the message's
    ``created_at`` is when the item was claimed, later when it queued),
    falling back to ``created_at`` for input that did not come through the
    Inbox. The time zone is the one frozen on that input, else the turn's.
    ``accepted_at`` caches Inbox lookups (inbox id -> time) for the run.
    """
    from zoneinfo import ZoneInfo

    requests: list[tuple[str, str, str | None, str, bool]] = []
    for message in messages:
        role = message.role if isinstance(message.role, str) else message.role.value
        if role != "user":
            continue
        texts = []
        attachment = None
        for part in message.parts or ():
            get = part.get if isinstance(part, dict) else lambda key, part=part: getattr(part, key, None)
            if get("type") == "text" and not get("ignored"):
                texts.append(get)
            elif get("type") == "file" and not get("ignored"):
                attachment = get
        # The person's own text when there is one (it carries the Inbox id and
        # the frozen device locale), else the input's first text.
        get = next((get for get in texts if get("origin") in _REQUEST_ORIGINS), texts[0] if texts else attachment)
        if get is None:
            continue
        reference = get("origin_ref") or {}
        frozen = DeviceLocale.from_origin(reference)
        zone = (frozen.timezone if frozen else None) or timezone_name
        if zone:
            inbox_id = reference.get("inbox_id")
            requests.append((message.id, zone, inbox_id if isinstance(inbox_id, str) else None,
                             message.created_at or "", get is attachment or get("origin") in _REQUEST_ORIGINS))
    missing = sorted({inbox_id for _, _, inbox_id, _, _ in requests if inbox_id and inbox_id not in accepted_at})
    if missing:
        from sqlalchemy import select
        from db.base import get_db_session
        from db.models.agent_inbox import AgentInboxItem
        async with get_db_session() as db:
            rows = (await db.execute(select(AgentInboxItem.id, AgentInboxItem.accepted_at).where(
                AgentInboxItem.id.in_(missing), AgentInboxItem.user_id == user_id))).all()
        found = dict(rows)
        for inbox_id in missing:
            accepted_at[inbox_id] = found.get(inbox_id)
    prefixes: dict[str, str] = {}
    for message_id, zone, inbox_id, created_at, is_request in requests:
        when = accepted_at.get(inbox_id) if inbox_id else None
        if when is None:
            try:
                when = datetime.fromisoformat(created_at)
            except ValueError:
                continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        local = when.astimezone(ZoneInfo(zone)).isoformat(timespec="minutes")
        prefixes[message_id] = (f"[Local time when this user request was accepted: {local}]" if is_request
                                else f"[Local time when this message was received: {local}]")
    return prefixes


def _visible_text(message) -> str:
    """What the person or assistant actually wrote in a message, without synthetic parts."""
    texts = []
    for part in message.parts or []:
        get = part.get if isinstance(part, dict) else lambda key, default=None, part=part: getattr(part, key, default)
        if get("type") == "text" and not get("synthetic", False):
            texts.append(get("text", "") or "")
    return "\n".join(texts)


def _recent_exchange(messages, current_id: str) -> list[dict]:
    """The exchange before this turn, so the memory router can resolve "that" or "same as before"."""
    recent = []
    for message in messages:
        if message.id == current_id:
            break
        text = _visible_text(message).strip() if message.role in ("user", "assistant") else ""
        if text:
            recent.append({"role": message.role, "text": text[-400:]})
    # Tool/status assistant messages must not push the previous human request
    # out of the reference window. Preserve at most two real exchanges.
    indexes = [i for i, item in enumerate(recent) if item["role"] == "user"]
    return recent[indexes[-2] if len(indexes) > 1 else indexes[-1]:][-4:] if indexes else recent[-2:]


def _wire_by_canonical(provider_to_canonical: Mapping[str, str]) -> dict[str, str]:
    """Invert a provider projection, rejecting canonical-name ambiguity."""

    result: dict[str, str] = {}
    for wire_name, canonical_id in provider_to_canonical.items():
        previous = result.get(str(canonical_id))
        if previous is not None and previous != str(wire_name):
            raise RuntimeError("canonical tool has multiple provider wire names")
        result[str(canonical_id)] = str(wire_name)
    return result


def _legacy_tool_aliases(
    provider_to_canonical: Mapping[str, str],
    execution_lookup: Mapping[str, object],
) -> dict[str, tuple[str, ...]]:
    """Build legacy aliases without collapsing collisions to one tool."""

    aliases: dict[str, set[str]] = {}

    def add(alias: object, canonical: str) -> None:
        value = str(alias or "")
        if value:
            aliases.setdefault(value, set()).add(canonical)

    for wire_name, canonical_value in provider_to_canonical.items():
        canonical = str(canonical_value)
        add(wire_name, canonical)
        add(canonical, canonical)
        tool = execution_lookup.get(canonical)
        if tool is not None:
            add(getattr(tool, "id", ""), canonical)
            add(getattr(tool, "provider_name", ""), canonical)

        # MCP v2 adds the complete canonical digest when two old sanitised
        # aliases collide. Recover the old prefix for lazy migration, retaining
        # every candidate so resolve_tool_part_for_replay can fail closed.
        if canonical.startswith("mcp:v2:"):
            digest = canonical.removeprefix("mcp:v2:")
            suffix = f"_{digest}"
            wire = str(wire_name)
            if wire.endswith(suffix):
                add(wire.removesuffix(suffix), canonical)

    return {alias: tuple(sorted(candidates)) for alias, candidates in aliases.items()}


@latency_measured_span("request.history_tool_names")
async def _resolve_history_tool_names(
    msgs: list[MessageWithParts],
    *,
    session_id: str,
    user_id: str,
    current_binding_digest: str,
    current_provider_dialect: str,
    current_wire_by_canonical: Mapping[str, str],
    legacy_aliases: Mapping[str, str | tuple[str, ...]],
) -> dict[str, str]:
    """Resolve provider wire names solely from canonical Event sidecars."""

    from session.tool_part_identity import resolve_projected_tool_part_for_replay

    resolved: dict[str, str] = {}
    for msg in msgs:
        role = msg.role if isinstance(msg.role, str) else msg.role.value
        if role != "assistant" or getattr(msg, "error", None) is not None:
            continue
        legacy_sequence = 0
        for part in msg.parts or []:
            if isinstance(part, dict):
                data = part
            elif hasattr(part, "model_dump"):
                data = part.model_dump()
            else:
                continue
            if data.get("type") != "tool":
                continue
            part_id = str(data.get("id") or "")
            if not part_id:
                raise RuntimeError("historical ToolPart has no persisted identity key")
            replay = resolve_projected_tool_part_for_replay(
                part=part,
                current_binding_digest=current_binding_digest,
                current_provider_dialect=current_provider_dialect,
                current_wire_by_canonical=current_wire_by_canonical,
                legacy_aliases=legacy_aliases,
                legacy_stream_seq=legacy_sequence,
            )
            resolved[part_id] = replay.wire_tool_name
            legacy_sequence += 1
    return resolved


async def _insert_todo_notices(messages: list[dict], session_id: str) -> list[dict]:
    """Tell the model what the user changed on the todo card.

    Ephemeral, like the other reminders: appended to the request
    for this one call rather than persisted, and taken off the queue so it
    is said once. The item itself is already on the list — this only makes
    sure the model notices it instead of working around it.
    """
    from session.todo import take_notices

    notices = await take_notices(session_id)
    return _insert_todo_notice_snapshot(messages, notices)


def _insert_todo_notice_snapshot(
    messages: list[dict],
    notices: Sequence[str],
) -> list[dict]:
    """Insert a non-destructive notice snapshot into one frozen request."""
    if not messages or not notices:
        return messages

    body = "\n".join(notices)
    reminder = (
        "<system-reminder>\n"
        f"The user edited the todo list:\n{body}\n\n"
        "Keep these changes in your todo list and act on them.\n"
        "</system-reminder>"
    )
    return _append_runtime_reminder(messages, reminder)


def _prepend_to_user(messages: list[dict], position: int, context: str) -> list[dict]:
    """Attach request-only references to an input identified before image carriers are emitted."""
    result = list(messages)
    message = dict(result[position])
    content = message.get("content") or ""
    message["content"] = ([{"type": "text", "text": context}, *content] if isinstance(content, list)
                          else context + "\n\n" + content)
    result[position] = message
    return result


def _append_step_instructions(messages: list[dict], instructions: Sequence[str]) -> list[dict]:
    """Add the step's platform instructions after the replayed history, as one message.

    They change from step to step (a restriction starts, a tool is narrowed
    away); in the system message they would void the cached prefix of the
    whole history behind it.
    """
    if not instructions:
        return messages
    body = "\n\n".join(instructions)
    return [*messages, {"role": "user", "content": f"<system-reminder>\n{body}\n</system-reminder>"}]


def _append_runtime_reminder(messages: list[dict], reminder: str) -> list[dict]:
    """Add live state after the replayed history, keeping old messages intact."""
    if not any(message.get("role") == "user" for message in messages):
        return messages
    return [*messages, {"role": "user", "content": reminder}]


async def _insert_todo_pacing(messages: list[dict], session_id: str) -> list[dict]:
    """Nudge a model that planned tasks but never started one.

    A backstop behind todo_write's own result. The failure it catches is the
    model writing its plan and then working straight through it: the list
    stays all-pending, so nothing that happens can be attributed to a task
    and the user watches a list that never moves. Only fires while a list
    with unstarted work exists, so an ordinary run never sees it.
    """
    from session.todo import get_todo

    if not messages:
        return messages
    todo = await get_todo(session_id)
    if not todo.items:
        return messages
    if any(t.status == "in_progress" for t in todo.items):
        return messages
    waiting = next((t for t in todo.items if t.status == "pending"), None)
    if waiting is None:
        return messages

    return _append_runtime_reminder(
        messages,
        "<system-reminder>\n"
        "Your todo list has tasks waiting and none in progress. Call "
        f'todo_write now marking "{waiting.subject}" as in_progress, then do '
        "that task, then mark it completed before starting the next one.\n"
        "</system-reminder>",
    )
