"""Provider-bound ToolPart identity is stored relationally and stays out of public payloads."""
from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from db.base import get_db_session
from db.models.message import Message
from db.models.part import PRIVATE_TOOL_PART_FIELDS, Part
from db.models.project import Project
from db.models.session import Session
from db.models.user import User
from db.repository.part_repo import PgPartRepo
from models.message import ToolPartData, ToolStatus
from session.session import get_messages, save_part


CANONICAL = "mcp:v2:" + "a" * 52


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def _seed() -> tuple[str, str, str]:
    suffix = uuid4().hex[:12]
    user_id = f"usr_{suffix}"
    project_id = f"prj_{suffix}"
    session_id = f"ses_{suffix}"
    message_id = f"msg_{suffix}"
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(User(id=user_id, username=user_id, created_at=now, updated_at=now))
        db.add(Project(
            id=project_id,
            user_id=user_id,
            name=project_id,
            slug=project_id,
            created_at=now,
            updated_at=now,
        ))
        db.add(Session(
            id=session_id,
            user_id=user_id,
            project_id=project_id,
            agent="build",
            model="provider/model-a",
            status="idle",
            token_usage={},
            tool_exposure_state={},
            created_at=now,
            updated_at=now,
        ))
        db.add(Message(
            id=message_id,
            session_id=session_id,
            user_id=user_id,
            role="assistant",
            created_at=now,
        ))
    return user_id, session_id, message_id


def _new_part(session_id: str, message_id: str, **updates) -> ToolPartData:
    values = {
        "id": f"part_{uuid4().hex[:12]}",
        "tool": "mcp_report_original",
        "status": ToolStatus.COMPLETED,
        "input": {"range": "today"},
        "output": "ok",
        "call_id": "call_1",
        "session_id": session_id,
        "message_id": message_id,
        "canonical_tool_id": CANONICAL,
        "wire_tool_name": "mcp_report_original",
        "provider_binding_digest": _digest("binding-a"),
        "provider_dialect": "responses",
        "stream_seq": 4,
    }
    values.update(updates)
    return ToolPartData(**values)


@pytest.mark.asyncio
async def test_new_identity_persists_relationally_but_rest_and_sse_stay_public(monkeypatch):
    user_id, session_id, message_id = await _seed()
    published: list[dict] = []
    monkeypatch.setattr(
        "session.session.bus.publish",
        lambda _event, payload: published.append(payload),
    )
    part = _new_part(session_id, message_id)
    await save_part(part, is_new=True, user_id=user_id)

    assert len(published) == 1
    assert not (PRIVATE_TOOL_PART_FIELDS & published[0]["part"].keys())
    assert published[0]["part"]["tool"] == "mcp_report_original"

    async with get_db_session() as db:
        row = await db.get(Part, part.id)
        assert row is not None
        assert row.canonical_tool_id == CANONICAL
        assert row.wire_tool_name == "mcp_report_original"
        assert row.provider_binding_digest == _digest("binding-a")
        assert row.provider_dialect == "responses"
        assert row.stream_seq == 4
        assert not (PRIVATE_TOOL_PART_FIELDS & row.data.keys())

    snapshot = await get_messages(session_id, user_id=user_id)
    public_part = snapshot[0].parts[0].model_dump()
    assert public_part["tool"] == "mcp_report_original"
    assert not (PRIVATE_TOOL_PART_FIELDS & public_part.keys())
    repo_part = await PgPartRepo().get(part.id)
    assert repo_part is not None
    assert not (PRIVATE_TOOL_PART_FIELDS & repo_part.keys())
