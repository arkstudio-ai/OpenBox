"""Bounded history pages with actor-bound cursors (V2: current ownership only)."""
from __future__ import annotations

import base64
from hashlib import sha256
import hmac
import json

from sqlalchemy import func, select

from assistant.commands import _authority, command_digest, task_locked
from assistant.policy import AssistantError
from assistant.reporting import _read_call, _text, bound_report_locked
from assistant.results import part_hash
from core.config import get_config
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.assistant import AssistantTask
from db.models.message import Message
from db.models.part import Part
from memory.redaction import redact_credentials
from session.agent_event_log import prepare_agent_event_write, strip_memory_text


def _cursor_key() -> bytes:
    key = get_config().jwt_secret
    if not key:
        raise AssistantError(503, "ASSISTANT_CURSOR_UNAVAILABLE", "Cursor signing is not configured")
    return key.encode()


def _encode_cursor(value: dict) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    signature = hmac.new(_cursor_key(), b"assistant-history-v1:" + raw, sha256).digest()
    return base64.urlsafe_b64encode(signature + raw).decode().rstrip("=")


def _decode_cursor(value: str, scope: str, legacy_scope: str | None = None) -> dict:
    try:
        if len(value) > 12000:
            raise ValueError()
        data = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        raw = data[32:]
        expected = hmac.new(_cursor_key(), b"assistant-history-v1:" + raw, sha256).digest()
        payload = json.loads(raw)
        if not hmac.compare_digest(data[:32], expected) or payload["scope"] not in {scope, legacy_scope}:
            raise ValueError()
        return payload
    except (ValueError, KeyError, TypeError, UnicodeError):
        raise AssistantError(409, "ASSISTANT_HISTORY_CURSOR",
            "Copy next_cursor in full without shortening it; keep the same session and message selection. "
            "If unavailable, omit cursor and read the conversation again.") from None


# Memory and knowledge text is read fresh, never replayed from history: a
# later forget must not be undone by reading an old observation.
FRESH_READ_TOOLS = frozenset({"memory.search", "memory.read", "knowledge.directory", "knowledge.read"})


def visible_part_text(part: Part) -> str | None:
    if part.data.get("ignored") or part.type not in {"text", "file", "tool"}:
        return None
    if part.type != "tool":
        return _text(part)
    if (part.canonical_tool_id or part.data.get("tool")) in FRESH_READ_TOOLS:
        return json.dumps({"tool": part.canonical_tool_id or part.data.get("tool"), "status": part.data.get("status"),
                           "output": {"status": "fresh_read_required",
                                      "instruction": "Read memory or knowledge again for current text."}},
                          ensure_ascii=False)
    data = strip_memory_text(part.data)
    text = json.dumps({"tool": data.get("tool"), "status": data.get("status"),
                       "output": data.get("output"), "error": data.get("error")}, ensure_ascii=False)
    return redact_credentials(text)


async def _window(db, *, ids, session_id, user_id, workspace_id, allowed_parts=None, include_tools=True, **_ignored):
    messages = list((await db.scalars(select(Message).where(Message.id.in_(ids),
        Message.session_id == session_id, Message.user_id == user_id).order_by(Message.id))).all())
    if len(messages) != len(ids):
        raise AssistantError(410, "ASSISTANT_HISTORY_SOURCE_GONE", "A selected message is no longer available")
    # Each selected message's parts and event span, read once for the window.
    selected = [message.id for message in messages]
    window_parts = list((await db.scalars(select(Part).where(Part.message_id.in_(selected),
        Part.session_id == session_id, Part.user_id == user_id).order_by(Part.created_at, Part.id))).all())
    spans = {row[0]: (row[1], row[2]) for row in (await db.execute(select(AgentEvent.message_id,
        func.min(AgentEvent.sequence), func.max(AgentEvent.sequence)).where(AgentEvent.message_id.in_(selected),
        AgentEvent.session_id == session_id, AgentEvent.user_id == user_id)
        .group_by(AgentEvent.message_id))).all()}
    from assistant.results import ready_assets
    ready = await ready_assets(db, window_parts, user_id=user_id, workspace_id=workspace_id)
    # A displayed question/review is conversation content, even though its
    # transport is a tool. Read the durable checkpoint, never an unshown or
    # rejected tool input. Superseding a card must not erase its old proposal.
    from db.models.question import QuestionCheckpoint
    question_parts = [part.id for part in window_parts if part.type == "tool"
                      and (part.canonical_tool_id or part.data.get("tool")) == "question"]
    questions = {row.part_id: row for row in await db.scalars(select(QuestionCheckpoint).where(
        QuestionCheckpoint.part_id.in_(question_parts), QuestionCheckpoint.message_id.in_(selected),
        QuestionCheckpoint.session_id == session_id, QuestionCheckpoint.user_id == user_id))} if question_parts else {}
    entries, version = [], []
    for message in messages:
        parts = [part for part in window_parts if part.message_id == message.id
                 and (part.type != "file" or part.data.get("asset_id") in ready)]
        span = spans.get(message.id, (None, None))
        from assistant.execution_errors import execution_error_view, execution_error_text
        error = execution_error_view(message.error)
        version.append({"id": message.id, "finish": message.finish, "error": error})
        if error and allowed_parts is None:
            text = execution_error_text(message.error)
            digest = command_digest(error)
            entries.append({"message_id": message.id, "role": message.role, "type": "error",
                "origin": "execution_error", "source_ref": {"session_id": session_id,
                    "message_id": message.id, "part_id": None, "content_hash": digest,
                    "origin": "execution_error"},
                "content_hash": digest, "event_span": list(span), "text": text,
                "total_chars": len(text), "untrusted_data": True})
        for part in parts:
            question = questions.get(part.id)
            if part.type == "tool" and not include_tools and question is None:
                continue
            if allowed_parts is not None and part.id not in allowed_parts:
                continue
            if question is not None and not part.data.get("ignored"):
                shown = {"kind": "displayed_question", "request_id": question.id,
                    "status": question.status, "questions": question.questions, "answers": question.answers,
                    "instruction": "Historical proposal and recorded answers only; not current execution approval."}
                text = redact_credentials(json.dumps(shown, ensure_ascii=False))
                version.append({"question_id": question.id, "version": command_digest(shown)})
            else:
                text = visible_part_text(part)
            if text is None:
                continue
            ref = {"session_id": session_id, "message_id": message.id, "part_id": part.id,
                   "content_hash": part_hash(part), "origin": part.data.get("origin", "unknown")}
            version.append(ref)
            entries.append({"message_id": message.id, "role": message.role, "type": part.type,
                "origin": ref["origin"], "source_ref": ref, "content_hash": ref["content_hash"],
                "event_span": list(span), "text": text, "total_chars": len(text), "untrusted_data": True})
    return entries, command_digest(version)


async def read_history(*, user_id: str, workspace_id: str, main_id: str, session_id: str,
                       message_ids: list[str] | None = None, cursor: str | None = None,
                       limit: int = 20, max_chars: int = 8000, include_tools: bool = True,
                       ctx=None, record: bool = True) -> dict:
    if (type(limit) is not int or not 1 <= limit <= 50 or type(max_chars) is not int
            or not 1 <= max_chars <= 16000 or (message_ids is not None and not 1 <= len(message_ids) <= 20)):
        raise ValueError("Invalid history selection or character budget")
    selected_ids = sorted(set(message_ids or []))
    async with get_db_session() as db:
        if ctx is not None:
            if (ctx.session_id, ctx.user_id, ctx.workspace_id) != (main_id, user_id, workspace_id):
                raise AssistantError(403, "ASSISTANT_HISTORY_SCOPE", "Read context does not match its actor")
            main = await prepare_agent_event_write(db, session_id=main_id, user_id=user_id, run_fence=ctx.run_fence)
        else:
            main = None
        main = await _authority(db, user_id=user_id, workspace_id=workspace_id, main_id=main_id)
        if session_id != main.id:
            task_id = await db.scalar(select(AssistantTask.id).where(AssistantTask.assistant_session_id == main_id,
                AssistantTask.execution_session_id == session_id, AssistantTask.user_id == user_id,
                AssistantTask.workspace_id == workspace_id))
            if task_id is not None:
                await task_locked(db, user_id=user_id, workspace_id=workspace_id, main_id=main_id, task_id=task_id)
            else:
                # V2: any top-level conversation the user owns, read on demand.
                from assistant.tools.sessions import owned_session
                try:
                    await owned_session(db, user_id=user_id, workspace_id=workspace_id, session_id=session_id)
                except AssistantError:
                    raise AssistantError(404, "ASSISTANT_HISTORY_UNAVAILABLE", "History is unavailable") from None
        report = (await bound_report_locked(db, main, run_id=ctx.run_id, generation=ctx.run_generation)
                  if ctx is not None else None)
        from assistant.continuation import bound_coordination_locked, binding_ref
        coordination = (await bound_coordination_locked(db, main, run_id=ctx.run_id, generation=ctx.run_generation)
                        if ctx is not None and report is None else None)
        allowed_parts = None
        if report is not None or coordination is not None:
            # A report reads only its own task session (and the main session).
            result = report.result if report is not None else coordination.result
            bound = await db.get(AssistantTask, result.task_id)
            if bound is None or session_id not in {bound.execution_session_id, main.id}:
                raise AssistantError(403, "ASSISTANT_REPORT_SCOPE", "History is outside this result's task session")
        selection = {"actor": user_id, "workspace": workspace_id, "main": main_id,
            "session": session_id, "selector": selected_ids,
            "report": [report.result.id, report.result.report_attempt] if report else None,
            **({"coordination": binding_ref(coordination)} if coordination else {})}
        scope = command_digest({**selection, "include_tools": include_tools})
        legacy_scope = command_digest({**selection, "limit": limit}) if include_tools else None
        base = select(Message.id).where(Message.session_id == session_id, Message.user_id == user_id)
        if ctx is not None:
            base = base.where(Message.id != ctx.message_id)
        if selected_ids:
            base = base.where(Message.id.in_(selected_ids))
            if await db.scalar(select(func.count()).select_from(base.subquery())) != len(selected_ids):
                raise AssistantError(410, "ASSISTANT_HISTORY_SOURCE_GONE", "A selected message is unavailable")
        state = _decode_cursor(cursor, scope, legacy_scope) if cursor else None
        # Page size is transport, not authority. Continue the frozen window
        # even when a model changes limit while copying a valid next_cursor.
        if state:
            limit = state.get("page_size", limit)
        if state:
            entries, version = await _window(db, ids=state["ids"], session_id=session_id, user_id=user_id,
                main_id=main_id, workspace_id=workspace_id, allowed_parts=allowed_parts,
                include_tools=include_tools, strict=bool(message_ids))
            if version != state["version"]:
                raise AssistantError(410, "ASSISTANT_HISTORY_SOURCE_CHANGED", "History changed during pagination")
        else:
            ceiling = await db.scalar(base.order_by(Message.id.desc()).limit(1))
            state = {"scope": scope, "ceiling": ceiling, "after": "", "index": 0, "offset": 0, "page_size": limit}
        if not cursor or (state["index"] >= len(entries) and state.get("more")):
            candidates = list((await db.scalars(base.where(Message.id > state["after"],
                Message.id <= (state["ceiling"] or "")).order_by(Message.id).limit(limit + 1))).all())
            ids = candidates[:limit]
            if not cursor and selected_ids and len(ids) < min(limit, len(selected_ids)):
                raise AssistantError(410, "ASSISTANT_HISTORY_SOURCE_GONE", "A selected message is unavailable")
            entries, version = await _window(db, ids=ids, session_id=session_id, user_id=user_id,
                main_id=main_id, workspace_id=workspace_id, allowed_parts=allowed_parts,
                include_tools=include_tools, strict=bool(message_ids))
            state.update(ids=ids, version=version, index=0, offset=0, more=len(candidates) > limit,
                         after=ids[-1] if ids else state["after"])
        # Leave room for IDs, source refs and the signed cursor under the
        # generic tool byte limit, including four-byte Unicode text.
        remaining, items, spans = min(max_chars, 5000), [], []
        while state["index"] < len(entries) and remaining and len(items) < 10:
            entry = entries[state["index"]]
            start = state["offset"]
            text = entry["text"][start:start + remaining]
            items.append({**entry, "text": text, "offset": start})
            spans.append({"part_id": entry["source_ref"]["part_id"], "content_hash": entry["content_hash"],
                          "start": start, "end": start + len(text), "total": entry["total_chars"]})
            remaining -= len(text)
            state["offset"] += len(text)
            if state["offset"] >= entry["total_chars"]:
                state["index"] += 1
                state["offset"] = 0
        more = state["index"] < len(entries) or state["more"]
        next_cursor = _encode_cursor(state) if more else None
        if ctx is not None and record:
            await _read_call(db, main, ctx, "history.read")
        return {"session_id": session_id, "items": items, "next_cursor": next_cursor, "truncated": more,
                "returned_chars": sum(len(item["text"]) for item in items), "untrusted_data": True}
