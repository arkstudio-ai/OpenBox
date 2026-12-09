"""The creator_context tool: identity from ToolContext, proposal card branches."""
from datetime import datetime, timezone
import json
from uuid import uuid4

import pytest

from db.base import get_db_session
from tests.support.memory_scope import create_memory_user
from db.models.session import Session
from memory.policy import MemoryAccessDenied
from memory import service as memory_service
from question.question import QuestionRejectedError
from memory.agent_tools.creator_context import (
    CreatorContextArgs,
    creator_context_tool,
    execute_creator_context,
)
from tool.framework.tool import ToolContext


async def _make_ctx() -> ToolContext:
    suffix = uuid4().hex[:10]
    user_id = f"user_{suffix}"
    project_id = f"project_{suffix}"
    workspace_id = await create_memory_user(user_id, f"cc-{suffix}", project_ids=(project_id,))
    now = datetime.now(timezone.utc)
    async with get_db_session() as db:
        db.add(Session(id=f"session_{suffix}", user_id=user_id, workspace_id=workspace_id, project_id=project_id, created_at=now, updated_at=now))
    return ToolContext(session_id=f"session_{suffix}", user_id=user_id, workspace_id=workspace_id,
                       project_id=project_id, message_id="m1", part_id="p1")


def test_tool_is_registered_and_not_parallel_safe():
    assert creator_context_tool.parallel_safe is False
    assert creator_context_tool.sandbox_required is False
    from tool.framework.registry import register_builtin_tools, get_tool

    register_builtin_tools()
    assert get_tool("creator_context") is not None


def test_args_validation():
    with pytest.raises(ValueError, match="write_memory requires"):
        CreatorContextArgs(action="write_memory")
    for note_type in ("PENDING_NOTE", "USER_NOTE"):
        with pytest.raises(ValueError, match="propose_memory"):
            CreatorContextArgs(
                action="write_memory", scope="LONG_TERM", type=note_type,
                value={"summary": "s"}, owner="SYSTEM_INFERRED",
            )
    with pytest.raises(ValueError, match="summary"):
        CreatorContextArgs(action="propose_memory")


def test_write_schema_requires_summary_and_retains_structured_details():
    schema = CreatorContextArgs.model_json_schema()
    assert schema['$defs']['CreatorMemoryValue']['required'] == ['summary']
    for value in [{'tone':'中文'}, {'summary':'  '}]:
        with pytest.raises(ValueError, match='summary'):
            CreatorContextArgs(action='write_memory', scope='LONG_TERM', type='VOICE', owner='USER_CONFIRMED', value=value)
    args = CreatorContextArgs(action='write_memory', scope='LONG_TERM', type='VOICE', owner='USER_CONFIRMED',
        value={'summary':'偏好简明中文回复','tone':'中文'})
    assert args.value.model_dump() == {'summary':'偏好简明中文回复','tone':'中文'}
    minimal = CreatorContextArgs(action="write_memory", value={"summary": "周三晚上上课"})
    assert (minimal.scope, minimal.type, minimal.owner) == ("LONG_TERM", "REFERENCE", "SYSTEM_INFERRED")


@pytest.mark.asyncio
async def test_identity_comes_only_from_tool_context():
    ctx = await _make_ctx()
    # No user-id argument exists on the schema at all.
    assert "user_id" not in CreatorContextArgs.model_fields
    await execute_creator_context(
        CreatorContextArgs(
            action="write_memory", scope="SHORT_TERM", type="IMPRESSION",
            value={"summary": "会话印象"}, owner="SYSTEM_INFERRED", ttl_seconds=60,
        ),
        ctx,
    )
    rows = await memory_service.search_memories(user_id=ctx.user_id, project_id=ctx.project_id, include_candidates=True)
    assert len(rows) == 1
    with pytest.raises(MemoryAccessDenied):
        await memory_service.search_memories(user_id="someone_else")


@pytest.mark.asyncio
async def test_legacy_candidate_is_not_reported_as_shared_memory(monkeypatch):
    monkeypatch.setattr("memory.jobs.automatic_saving", lambda _user: False)
    ctx = await _make_ctx()
    result = await execute_creator_context(CreatorContextArgs(
        action="write_memory", value={"summary": "包装图案偏好紫色风车"}, owner="USER_CONFIRMED"), ctx)
    value = json.loads(result.output)
    assert value["state"] == "candidate_pending" and value["saved"] is False
    assert value["confirmation_required"] is True
    assert "propose_memory" in value["instruction"] and "Do not say" in value["instruction"]
    assert result.metadata["memory"]["confirmation_status"] == "PENDING"
    assert await memory_service.list_active_memories(user_id=ctx.user_id, project_id=ctx.project_id) == []


@pytest.mark.asyncio
async def test_legacy_write_reuses_a_confirmed_memory_without_another_card(monkeypatch):
    monkeypatch.setattr("memory.jobs.automatic_saving", lambda _user: False)
    ctx = await _make_ctx()
    summary = "包装图案偏好橙色灯塔"
    original = await memory_service.create_note(user_id=ctx.user_id, workspace_id=ctx.workspace_id,
        project_id=ctx.project_id, summary=summary)
    result = await execute_creator_context(CreatorContextArgs(
        action="write_memory", value={"summary": summary}), ctx)
    value = json.loads(result.output)
    assert value["state"] == "remembered" and value["saved"] is True
    assert value["confirmation_required"] is False
    assert value["memory"]["id"] == original["id"]


@pytest.mark.asyncio
async def test_suppressed_legacy_write_never_claims_saved_or_requests_confirmation(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr("memory.jobs.automatic_saving", lambda _user: False)
    monkeypatch.setattr(memory_service, "write_memory", AsyncMock(return_value={
        "status": "SUPPRESSED", "confirmation_status": "REJECTED", "value": {}}))
    result = await execute_creator_context(CreatorContextArgs(
        action="write_memory", value={"summary": "已拒绝的测试记录"}), await _make_ctx())
    value = json.loads(result.output)
    assert value["state"] == "not_saved" and value["saved"] is False
    assert value["confirmation_required"] is False
    assert "Nothing was saved" in value["instruction"]


@pytest.mark.asyncio
async def test_get_user_context_empty_and_populated(monkeypatch):
    ctx = await _make_ctx()
    empty = await execute_creator_context(CreatorContextArgs(action="get_user_context"), ctx)
    assert empty.title == "No creator context yet"
    await memory_service.create_note(user_id=ctx.user_id, summary="主营翡翠饰品")
    filled = await execute_creator_context(CreatorContextArgs(action="get_user_context"), ctx)
    assert "主营翡翠饰品" in filled.output


@pytest.mark.asyncio
async def test_proposal_confirmed(monkeypatch):
    ctx = await _make_ctx()

    async def approve(session_id, questions, tool=None, user_id="default", *, continuation=None):
        assert questions[0].detail["kind"] == "memory_proposal"
        assert continuation["kind"] == "memory_proposal"
        assert continuation["memory_id"] == questions[0].detail["memory_id"]
        return [["记住"]]

    monkeypatch.setattr("memory.agent_tools.creator_context.question_mod.ask", approve)
    result = await execute_creator_context(
        CreatorContextArgs(action="propose_memory", summary="主打翡翠带货"), ctx
    )
    assert result.metadata["decision"] == "confirmed"
    active = await memory_service.list_active_memories(user_id=ctx.user_id, project_id=ctx.project_id)
    assert active[0]["type"] == "USER_NOTE"
    assert active[0]["confidence"] == 90


@pytest.mark.asyncio
async def test_proposal_rejected(monkeypatch):
    ctx = await _make_ctx()

    async def reject(session_id, questions, tool=None, user_id="default", *, continuation=None):
        return [["不用记"]]

    monkeypatch.setattr("memory.agent_tools.creator_context.question_mod.ask", reject)
    result = await execute_creator_context(
        CreatorContextArgs(action="propose_memory", summary="别记这个"), ctx
    )
    assert result.metadata["decision"] == "rejected"
    assert await memory_service.list_active_memories(user_id=ctx.user_id, project_id=ctx.project_id) == []


@pytest.mark.asyncio
async def test_proposal_custom_text_confirms_with_edit(monkeypatch):
    ctx = await _make_ctx()

    async def custom(session_id, questions, tool=None, user_id="default", *, continuation=None):
        return [["其实是主营和田玉"]]

    monkeypatch.setattr("memory.agent_tools.creator_context.question_mod.ask", custom)
    result = await execute_creator_context(
        CreatorContextArgs(action="propose_memory", summary="主营翡翠"), ctx
    )
    assert result.metadata["decision"] == "confirmed_edited"
    active = await memory_service.list_active_memories(user_id=ctx.user_id, project_id=ctx.project_id)
    assert active[0]["value"]["summary"] == "其实是主营和田玉"


@pytest.mark.asyncio
async def test_proposal_dismissed_stays_pending_and_out_of_context(monkeypatch):
    ctx = await _make_ctx()

    async def dismiss(session_id, questions, tool=None, user_id="default", *, continuation=None):
        raise QuestionRejectedError("dismissed")

    monkeypatch.setattr("memory.agent_tools.creator_context.question_mod.ask", dismiss)
    result = await execute_creator_context(
        CreatorContextArgs(action="propose_memory", summary="悬而未决"), ctx
    )
    assert result.metadata["decision"] == "dismissed"
    assert "NOT saved" in result.output
    pending = await memory_service.search_memories(
        user_id=ctx.user_id, project_id=ctx.project_id, type="PENDING_NOTE", status="CANDIDATE"
    )
    assert len(pending) == 1
    from memory.context import assemble_user_context

    assembled = await assemble_user_context(user_id=ctx.user_id)
    assert "悬而未决" not in assembled["context"]
