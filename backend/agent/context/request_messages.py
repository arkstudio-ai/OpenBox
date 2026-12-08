"""What a provider request adds to the projected history, request by request.

The history projection (``_to_llm_messages``) is replayed byte for byte on
every request; these helpers produce the rest: each user request's accepted
local time, the wire names of historical tool calls under the current
binding, the Todo notices and pacing reminders, per-turn reference text put
ahead of the newest user message, the step's platform instructions and the
step-limit prompt. None of it is persisted as history. The loop applies the
request-only additions through ``RequestAdditions``, which records each one
(name, placement, anchor, text) for the request checkpoint, together with
what each context source's history projection changed, and
``reconstruct_model_request`` rebuilds a checkpointed request from storage
with the same functions. Moved out of ``agent/loop.py``; the loop re-exports
these names (4bb0d546:docs/kernel-refactor/core-split.md).
"""
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from agent.timing import measured_span as latency_measured_span
from core.device_locale import DeviceLocale
from models.message import MessageWithParts
from session.request_checkpoint import RequestAddition, RequestMessages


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


_MARKERS = ("_synthetic", "_ignored")


def _part_value(part) -> dict:
    """A history part as a projection hands it on: a dict, with the fields API dumps leave out.

    A projection may turn stored parts into dicts of this form (the memory
    projection does); an unchanged part compares equal either way.
    """
    if isinstance(part, Mapping):
        return dict(part)
    return {**part.model_dump(), **{field: getattr(part, field) for field, info in type(part).model_fields.items()
                                    if info.exclude and getattr(part, field) is not None}}


def _apply_prefix(prefixes: dict[str, str], text: str, anchor: str) -> None:
    """Put ``text`` ahead of the anchor's accepted-time prefix (``RequestAddition`` ``prefix``)."""
    prefixes[anchor] = "\n\n".join(filter(None, (text, prefixes.get(anchor))))


def apply_request_addition(messages: list[dict], at: str, text: str, anchor: str | None,
                           positions: Mapping[str, int]) -> list[dict]:
    """One ``prepend``, ``replace`` or ``append`` addition on provider messages, as the loop applies it."""
    if at == "prepend":
        return _prepend_to_user(messages, positions[anchor], text)
    if at == "replace":
        result = list(messages)
        result[positions[anchor]] = {**result[positions[anchor]], "content": text}
        return result
    if at == "append":
        return [*messages, {"role": "user", "content": text}]
    raise ValueError(f"request addition placement {at!r} is not applied to provider messages")


class RequestAdditions:
    """The request-only additions of one request, applied in order and recorded (``RequestMessages``).

    ``positions`` maps each projected user message to its index; additions
    keep earlier indexes. Text that rewrites a message already carrying
    transient text is transient too. ``last_id``, the last history message,
    anchors what is appended.
    """

    def __init__(self, last_id: str | None = None) -> None:
        self.last_id = last_id
        self.messages: list[dict] = []
        self.positions: dict[str, int] = {}
        self.entries: list[RequestAddition] = []
        self.reminders = False
        self._transient: dict[str, tuple[str, ...]] = {}
        self._added_parts: set[str] = set()

    def history(self, name: str, prior: MessageWithParts | None, message: MessageWithParts) -> None:
        """A history projection changed ``message`` (``project_history``): record its parts.

        A part the stored message already had is cited by id. A part the
        projection added is kept without its generated id, so the same
        projection on every step stores one body. A changed tool part that is
        a transient read (``transient_operation``) makes the entry transient,
        sourced by the parts it replaced.
        """
        from pydantic_core import to_jsonable_python

        from agent.extensions import transient_operation

        earlier = [(part, _part_value(part)) for part in (prior.parts if prior is not None else ())]
        stored = {value.get("id"): (part, value) for part, value in earlier}
        parts, sources, unchanged, transient = [], [], [], message.id in self._transient
        for part in message.parts or ():
            value = _part_value(part)
            part_id = value.get("id")
            before = stored.get(part_id)
            if before is not None and (before[0] is part or before[1] == value):
                unchanged.append(part_id)
                if part_id not in self._added_parts:
                    parts.append({"kept": part_id})
                    continue
            else:
                transient = transient or (value.get("type") == "tool"
                                          and bool(transient_operation(value.get("tool"), value)))
            value = to_jsonable_python(value)
            if before is not None and part_id not in self._added_parts:
                sources.append(f"part:{part_id}")
            else:
                # An added part's generated id is not stored anywhere to cite.
                self._added_parts.add(value.pop("id", None))
            parts.append(value)
        if unchanged == [value.get("id") for _part, value in earlier] and len(unchanged) == len(parts):
            return  # the same parts, only in another form
        if transient:
            sources = [*self._transient.get(message.id, ()), *sources]
            self._transient[message.id] = tuple(sources)
        self.entries.append(RequestAddition(
            name, "project", json.dumps({"parts": parts}, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            message.id, transient, tuple(sources) if transient else ()))

    def prefix(self, prefixes: dict[str, str], name: str, text: str, anchor: str) -> None:
        """Before projection: ``text`` goes ahead of the anchor's text, with its accepted time."""
        _apply_prefix(prefixes, text, anchor)
        self.entries.append(RequestAddition(name, "prefix", text, anchor))

    def projected(self, messages: list[dict], positions: dict[str, int]) -> None:
        self.messages, self.positions = messages, positions

    def prepend(self, name: str, text: str, anchor: str, *, transient: bool = False,
                sources: Sequence[str] = ()) -> None:
        addition = RequestAddition(name, "prepend", text, anchor, transient, tuple(sources))
        self.messages = apply_request_addition(self.messages, addition.at, text, anchor, self.positions)
        if transient:
            self._transient[anchor] = (*self._transient.get(anchor, ()), *addition.sources)
        self.entries.append(addition)

    def rewritten(self, name: str, messages: list[dict]) -> None:
        """Take the queued-input pass's result, recording each user message it rewrote."""
        anchors = {index: message_id for message_id, index in self.positions.items()}
        for index, (before, after) in enumerate(zip(self.messages, messages)):
            if after.get("content") != before.get("content"):
                anchor = anchors[index]
                self.entries.append(RequestAddition(
                    name, "replace", after["content"], anchor, anchor in self._transient,
                    self._transient.get(anchor, ())))
        self.messages, self.reminders = messages, True

    def appended(self, name: str, messages: list[dict]) -> None:
        """Take a helper's result that appended user messages, recording each of them."""
        if len(messages) < len(self.messages) or any(
                after is not before for before, after in zip(self.messages, messages)):
            raise ValueError(f"{name} changed the messages before the ones it appended")
        for message in messages[len(self.messages):]:
            if (set(message) != {"role", "content"} or message["role"] != "user"
                    or not isinstance(message["content"], str)):
                raise ValueError(f"{name} appended a message a request record cannot replay")
            self.entries.append(RequestAddition(name, "append", message["content"], self.last_id))
        self.messages = messages

    def record(self, *, first_message_id: str | None, scope, time_zone: str | None) -> RequestMessages:
        return RequestMessages(first_message_id=first_message_id, history=scope.history, reason=scope.reason or None,
                               time_zone=time_zone, reminders=self.reminders, additions=tuple(self.entries))


@dataclass(frozen=True, slots=True)
class ReconstructedRequest:
    """A checkpointed request rebuilt from storage; ``exact`` when it hashes to the recorded digest."""

    system: list[str]
    messages: list[dict]
    tool_definitions: dict
    prompt_shape_digest: str
    recorded_digest: str
    #: Digests no body was found for: transient text the caller did not supply.
    missing: tuple[str, ...]

    @property
    def exact(self) -> bool:
        return self.prompt_shape_digest == self.recorded_digest


async def reconstruct_model_request(session_id: str, request_id: str, *, user_id: str,
                                    transient: Sequence[str] = ()) -> ReconstructedRequest:
    """Rebuild a checkpointed request from the Event log and the stored bodies.

    The cited prefix is projected again over the recorded read range, with
    the stored wire names and accepted times; the system, the tool set and the
    additions come from ``model_request_contents``. ``transient`` supplies
    text that was never stored (recalled memory), matched by digest; without
    it that text is a placeholder and the result is not ``exact``. Context
    sources' history projections are replayed from their recorded parts; a
    transient one (re-read memory) only with its body supplied the same way.
    Not replayed: a session kind's own view of history (the assistant's),
    native Tool Search replay items, and wire names remapped by a change of
    tool dialect.
    """
    from pydantic import TypeAdapter

    from agent.context.history import to_llm_messages
    from agent.context.image_window import resolve_images
    from models.message import MessagePart
    from session.request_checkpoint import content_digest, load_model_request, model_prompt_shape_digest

    stored = await load_model_request(session_id, request_id, user_id=user_id)
    payload = stored.payload
    bodies = {**stored.bodies, **{content_digest(str(text)): str(text) for text in transient}}
    missing: list[str] = []

    def body(entry) -> str:
        if entry["digest"] in bodies:
            return bodies[entry["digest"]]
        missing.append(entry["digest"])
        return f"[not stored: {entry['digest']}]"

    history = [message for message in stored.surface.messages if message.id != stored.message_id]
    start = next((index for index, message in enumerate(history) if message.id == payload["read_range"]["from"]), None)
    history = history[start:] if start is not None else []
    part_of = TypeAdapter(MessagePart).validate_python
    for entry in payload["additions"]:
        index = next((i for i, message in enumerate(history) if message.id == entry["anchor"]), None)
        if entry["at"] != "project" or index is None:
            continue
        text = body(entry)
        if entry["digest"] in missing:
            continue
        stored_parts = {part.id: part for part in history[index].parts}
        history[index] = history[index].model_copy(update={"parts": [
            stored_parts[item["kept"]] if "kept" in item else part_of(item) for item in json.loads(text)["parts"]]})
    wire_names = {part.id: part.wire_tool_name for message in history
                  if getattr(message.role, "value", message.role) == "assistant" and getattr(message, "error", None) is None
                  for part in message.parts or () if getattr(part, "wire_tool_name", None)}
    prefixes = await _accepted_time_prefixes(history, user_id=user_id,
                                             timezone_name=payload["rendering"]["time_zone"], accepted_at={})
    for entry in payload["additions"]:
        if entry["at"] == "prefix":
            _apply_prefix(prefixes, body(entry), entry["anchor"])
    positions: dict[str, int] = {}
    messages = to_llm_messages(history, user_id=user_id, tool_replay_names=wire_names, provider_replay_by_message={},
                               memory_projection_verified=True, user_prefixes=prefixes, user_positions=positions)
    for entry in payload["additions"]:
        if entry["at"] not in ("prefix", "project"):
            messages = apply_request_addition(messages, entry["at"], body(entry), entry["anchor"], positions)
    if payload["rendering"]["reminders"]:
        for message in messages:
            for marker in _MARKERS:
                message.pop(marker, None)
    messages = await resolve_images(messages, payload["model_id"])
    system = [body(entry) for entry in payload["system"]]
    tools = bodies[payload["tool_schema_digest"]]
    parameters = payload["parameters"]
    shape = dict(model_id=payload["model_id"], provider_binding_digest=payload["provider_binding_digest"],
                 tool_choice=parameters["tool_choice"], variant=parameters["variant"],
                 prompt_cache_key=parameters["prompt_cache_key"])
    alternates = []
    if "portable_system" in payload:
        alternates.append(model_prompt_shape_digest(
            system=[body(entry) for entry in payload["portable_system"]],
            messages=[message for message in messages if "_responses_input_items" not in message],
            tool_schema_digest=content_digest({"version": 1, "primary": tools["alternates"][0], "alternates": []}),
            **shape))
    digest = model_prompt_shape_digest(system=system, messages=messages, tool_schema_digest=payload["tool_schema_digest"],
                                       alternate_prompt_shape_digests=alternates, **shape)
    return ReconstructedRequest(system=system, messages=messages, tool_definitions=tools, prompt_shape_digest=digest,
                                recorded_digest=payload["prompt_shape_digest"], missing=tuple(dict.fromkeys(missing)))
