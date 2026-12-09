"""Temporary reads never outlive current authority or enter permanent summary."""
from copy import deepcopy
import json

import pytest
from sqlalchemy import select, update

from agent.context import compaction
from agent.model.llm import build_responses_input
from agent.loop import _to_llm_messages
from agent.processor import persisted_tool_metadata
from core import config as config_module
from db.base import get_db_session
from db.models.agent_event import AgentEvent
from db.models.part import Part
from db.models.session import Session
from memory import service
from memory.read_contract import set_memory_read_budget, set_memory_turn
from memory.tool_projection import revalidate_memory_tool_messages
from models.message import TextPart, ToolPartData, ToolStateCompleted
from session.request_checkpoint import load_canonical_model_surface
from session.session import create_assistant_message, get_messages, save_part, update_message_info
from tests.unit.test_batch_parallel_safety import _install_batch_dispatcher
from tests.unit.test_memory_pipeline import _finish_turn, pipeline_database  # noqa: F401
from tests.unit.test_memory_tools import manual_memory, seed_tools, tool_context
from memory import tools
from tool.framework import batch
from memory.agent_tools.creator_context import CreatorContextArgs, creator_context_tool, execute_creator_context

BODY = "temporary-only-memory-content-4823"


def semantic_turn(seed, policy):
    from memory.packet import TurnContext
    return TurnContext(user_id=seed[0], workspace_id=seed[1], project_id=seed[2],
        session_id=seed[3], query=BODY, read_policy=policy)


@pytest.mark.parametrize("policy", ["uncertain", "current_only", "no_history"])
@pytest.mark.parametrize("action", ["get_user_context", "search_memories", "list_active_memories"])
async def test_creator_read_cannot_bypass_the_current_turn_restriction(monkeypatch, policy, action):
    from memory.packet import ReadBudget
    seed = await seed_tools(monkeypatch)
    await manual_memory(seed, BODY)
    config_module.get_config().memory.semantic_recall = True
    ctx = tool_context(seed)
    set_memory_turn(ctx, semantic_turn(seed, policy))
    set_memory_read_budget(ctx, ReadBudget())

    async def forbidden(*args, **kwargs):
        pytest.fail("Legacy creator read escaped the semantic read contract")

    monkeypatch.setattr("memory.context.legacy_read", forbidden)
    monkeypatch.setattr("memory.retrieval.search_memory", forbidden)
    result = await execute_creator_context(CreatorContextArgs(action=action), ctx)
    assert json.loads(result.output)["status"] == "restricted"
    assert BODY not in result.output and result.metadata["transient_memory_refs"]["packet_read"]


async def test_creator_read_uses_the_same_batch_budget_as_search(monkeypatch):
    from memory.packet import ReadBudget
    seed = await seed_tools(monkeypatch)
    await manual_memory(seed, BODY)
    config_module.get_config().memory.semantic_recall = True
    ctx = tool_context(seed)
    set_memory_turn(ctx, semantic_turn(seed, "allowed"))
    set_memory_read_budget(ctx, ReadBudget())
    ctx.part_id = "creator-read"
    first = await execute_creator_context(CreatorContextArgs(action="get_user_context"), ctx)
    assert BODY in first.output
    ctx.part_id = "repeat-search"
    second = await tools.execute_memory_search(tools.MemorySearchArgs(query=BODY), ctx)
    assert json.loads(second.output)["status"] == "budget_exhausted"
    assert BODY not in second.output


@pytest.mark.parametrize("policy", ["allowed", "uncertain", "no_history", "current_only"])
async def test_pre_upgrade_creator_result_does_not_regain_a_broad_read_on_replay(monkeypatch, policy):
    seed = await seed_tools(monkeypatch)
    await manual_memory(seed, BODY)
    lease, ctx, messages, part, _ = await tool_history(seed, "creator_context", CreatorContextArgs(action="get_user_context"))
    try:
        config_module.get_config().memory.semantic_recall = True
        set_memory_turn(ctx, semantic_turn(seed, policy))
        async def forbidden(*args, **kwargs):
            pytest.fail("Replay performed the unbounded legacy read")
        monkeypatch.setattr("memory.context.legacy_read", forbidden)
        result = provider_input(await revalidate_memory_tool_messages(messages, ctx=ctx), verified=True)
        assert BODY not in result
        assert ("legacy_read_requires_bounded_packet" if policy == "allowed" else "turn_read_scope") in result
    finally:
        await lease.release(session_status="idle")


def run_fence(lease):
    return lease.session_id, lease.run_id, lease.generation


async def tool_history(seed, operation, args):
    accepted, lease, _ = await _finish_turn(seed, release=False, turn_completed=False)
    from agent.inbox import get_inbox_item
    trigger = (await get_inbox_item(accepted.id, user_id=seed[0])).message_id
    assistant = await create_assistant_message(seed[3], trigger, user_id=seed[0], run_fence=run_fence(lease))
    ctx = tool_context(seed)
    ctx.run_id, ctx.run_generation = lease.run_id, lease.generation
    ctx.message_id, ctx._assert_current = assistant.id, lease.assert_current
    executors = {"memory_search": tools.execute_memory_search,
                 "memory_read_sources": tools.execute_memory_read_sources,
                 "current_task_state": tools.execute_current_task_state,
                 "creator_context": execute_creator_context, "batch": batch.execute}
    definitions = {"memory_search": tools.memory_search_tool, "memory_read_sources": tools.memory_read_sources_tool,
                   "current_task_state": tools.current_task_state_tool, "creator_context": creator_context_tool,
                   "batch": batch.batch_tool}
    result = await executors[operation](args, ctx)
    metadata = persisted_tool_metadata(result.metadata, definitions[operation])
    if operation != "batch":
        assert metadata["transient_memory_refs"]["logical_turn_id"] == trigger
    part = ToolPartData(tool=operation, canonical_tool_id=operation, wire_tool_name=operation,
        provider_binding_digest="f" * 64, provider_dialect="openai-responses", stream_seq=2,
        status="completed", input=args.model_dump(), output=result.output, call_id="call_memory_read",
        metadata=metadata, state=ToolStateCompleted(input=args.model_dump(), output=result.output, metadata=metadata),
        session_id=seed[3], message_id=assistant.id)
    await save_part(part, is_new=True, user_id=seed[0], run_fence=run_fence(lease))
    assistant.finish = "tool_calls"
    await update_message_info(assistant, user_id=seed[0], run_fence=run_fence(lease))
    messages = list((await load_canonical_model_surface(seed[3], user_id=seed[0], run_fence=run_fence(lease))).messages)
    return lease, ctx, messages, part, trigger


def provider_input(messages, *, native=False, verified=False):
    replay = None
    if native:
        owner = next(message for message in messages if any(
            (part.get("type") if isinstance(part, dict) else part.type) == "tool" for part in message.parts))
        replay = {owner.id: [{"stream_seq": 0, "item": {"type": "tool_search_output", "call_id": "search_1",
                   "execution": "server", "status": "completed", "tools": []}}]}
    messages = _to_llm_messages(messages, provider_replay_by_message=replay, memory_projection_verified=verified)
    return json.dumps(build_responses_input(messages) if native else messages, ensure_ascii=False)


async def raw_history_snapshot(part):
    async with get_db_session() as db:
        row = await db.get(Part, part.id)
        events = list((await db.scalars(select(AgentEvent).where(AgentEvent.part_id == part.id)
                       .order_by(AgentEvent.sequence))).all())
        return deepcopy(row.data), [deepcopy(event.payload) for event in events]


@pytest.mark.parametrize("native", [False, True])
async def test_same_turn_is_fresh_but_later_turn_and_compaction_are_citations_only(monkeypatch, native):
    seed = await seed_tools(monkeypatch)
    _, source = await manual_memory(seed, BODY)
    lease, ctx, messages, part, trigger = await tool_history(seed, "memory_read_sources", tools.MemoryReadSourcesArgs(
        sources=[{"source_id": source.id, "revision": source.source_revision}]))
    try:
        before = await raw_history_snapshot(part)
        fresh = await revalidate_memory_tool_messages(messages, ctx=ctx)
        assert BODY in provider_input(fresh, native=native, verified=True)
        projected_part = next(piece for message in fresh for piece in message.parts if piece.get("id") == part.id)
        item = json.loads(projected_part["output"])["items"][0]
        assert item["source_kind"] == source.source_kind
        assert item["session_id"] == source.session_id and item["message_id"] == source.message_id
        later = await revalidate_memory_tool_messages(messages, user_id=seed[0], workspace_id=seed[1],
            project_id=seed[2], session_id=seed[3], logical_turn_id="later-user-message")
        payload = provider_input(later, native=native, verified=True)
        assert BODY not in payload and source.id in payload and "previous_turn_citations_only" in payload
        compacted = await revalidate_memory_tool_messages(messages, ctx=ctx, for_compaction=True)
        payload = provider_input(compacted, native=native, verified=True)
        assert BODY not in payload and source.id in payload and "compaction_citations_only" in payload
        assert await raw_history_snapshot(part) == before
        assert trigger in part.metadata["transient_memory_refs"].values()
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("native", [False, True])
async def test_forgotten_source_cannot_reenter_current_model_or_compaction(monkeypatch, native):
    seed = await seed_tools(monkeypatch)
    memory, source = await manual_memory(seed, BODY)
    lease, ctx, messages, part, _ = await tool_history(seed, "memory_read_sources", tools.MemoryReadSourcesArgs(
        sources=[{"source_id": source.id, "revision": source.source_revision}]))
    try:
        before = await raw_history_snapshot(part)
        assert BODY in provider_input(await revalidate_memory_tool_messages(messages, ctx=ctx), native=native, verified=True)
        assert (await service.forget_memory(user_id=seed[0], workspace_id=seed[1], memory_id=memory["id"],
            expected_revision=memory["revision"], mode="sources", source_ids=[source.id]))["ok"]
        for for_compaction in (False, True):
            view = await revalidate_memory_tool_messages(messages, ctx=ctx, for_compaction=for_compaction)
            assert BODY not in provider_input(view, native=native, verified=True)
            projected_part = next(piece for message in view for piece in message.parts if piece.get("id") == part.id)
            assert json.loads(projected_part["output"])["references"] == []
        # Clearing source copies does not rewrite chat events, which never held the text.
        assert await raw_history_snapshot(part) == before
        assert BODY not in json.dumps(before, ensure_ascii=False)
    finally:
        await lease.release(session_status="idle")


async def test_a_run_rereads_an_earlier_turn_once_and_its_own_turn_for_every_request(monkeypatch):
    from sqlalchemy import event
    from db import base as database
    from db.models.agent_driver import AgentDriverState
    from memory.plugin import MemoryToolProjection
    from memory.tool_projection import bind_earlier_turn_reads
    seed = await seed_tools(monkeypatch)
    _, source = await manual_memory(seed, BODY)
    lease, ctx, messages, _, _ = await tool_history(seed, "memory_read_sources", tools.MemoryReadSourcesArgs(
        sources=[{"source_id": source.id, "revision": source.source_revision}]))
    statements = []

    def count(*args):
        statements.append(1)
    projection = MemoryToolProjection()

    async def request():
        statements.clear()
        view = await projection.project(messages, ctx=ctx)
        return provider_input(view, verified=True), len(statements), projection.needs_refresh(view, ctx=ctx)
    event.listen(database._engine.sync_engine, "before_cursor_execute", count)
    try:
        bind_earlier_turn_reads(ctx, {})  # what MemoryRecallRun does for each step of a run
        for _ in range(2):
            # This turn's text is re-read for every request, and again close to dispatch.
            payload, reads, refresh = await request()
            assert BODY in payload and reads and refresh
        async with get_db_session() as db:
            await db.execute(update(AgentDriverState).where(AgentDriverState.session_id == seed[3])
                             .values(trigger_message_id="later-user-message"))
        first, reads, refresh = await request()
        assert BODY not in first and source.id in first and "previous_turn_citations_only" in first
        assert reads and not refresh
        # The rest of the run reuses the earlier turn's citations: no read at all.
        assert await request() == (first, 0, False)
        bind_earlier_turn_reads(ctx, {})  # the next run reads them once again
        assert (await request())[1] == reads
    finally:
        event.remove(database._engine.sync_engine, "before_cursor_execute", count)
        await lease.release(session_status="idle")


async def test_corrected_memory_requires_new_exact_revision_read(monkeypatch):
    seed = await seed_tools(monkeypatch)
    memory, _ = await manual_memory(seed, BODY)
    lease, ctx, messages, part, _ = await tool_history(seed, "memory_search", tools.MemorySearchArgs(query=BODY))
    try:
        before = await raw_history_snapshot(part)
        new_body = "current-corrected-memory-7819"
        corrected = await service.edit_note(user_id=seed[0], workspace_id=seed[1], memory_id=memory["id"],
            expected_revision=memory["revision"], summary=new_body)
        assert corrected["revision"] > memory["revision"]
        view = await revalidate_memory_tool_messages(messages, ctx=ctx)
        assert BODY not in provider_input(view, verified=True)
        assert new_body not in provider_input(view, verified=True)
        new_read = await tools.execute_memory_search(tools.MemorySearchArgs(query=new_body), ctx)
        assert new_body in new_read.output and str(corrected["revision"]) in new_read.output
        assert await raw_history_snapshot(part) == before
    finally:
        await lease.release(session_status="idle")


async def test_task_projection_refreshes_business_rows_and_compaction_has_no_snapshot(monkeypatch):
    seed = await seed_tools(monkeypatch)
    lease, ctx, messages, _part, _ = await tool_history(seed, "current_task_state", tools.CurrentTaskStateArgs())
    try:
        async with get_db_session() as db:
            await db.execute(update(Session).where(Session.id == seed[3]).values(status="idle", title="task-status-refresh"))
        view = await revalidate_memory_tool_messages(messages, ctx=ctx)
        fresh = provider_input(view, verified=True)
        assert "fresh_business_sql" in fresh and "task-status-refresh" in fresh
        compacted = await revalidate_memory_tool_messages(messages, ctx=ctx, for_compaction=True)
        payload = provider_input(compacted, verified=True)
        assert "fresh_task_read_required" in payload and "task-status-refresh" not in payload
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("native", [False, True])
async def test_default_serializer_and_disabled_scope_never_trust_saved_tool_text(monkeypatch, native):
    seed = await seed_tools(monkeypatch)
    _, source = await manual_memory(seed, BODY)
    lease, ctx, messages, _part, _ = await tool_history(seed, "memory_read_sources", tools.MemoryReadSourcesArgs(
        sources=[{"source_id": source.id, "revision": source.source_revision}]))
    try:
        assert BODY not in provider_input(messages, native=native)
        assert "temporary_result_not_revalidated" in provider_input(messages, native=native)
        ctx.project_id = "forged-project"
        assert BODY not in provider_input(await revalidate_memory_tool_messages(messages, ctx=ctx), native=native, verified=True)
        ctx.project_id = seed[2]
        config_module.get_config().memory.retrieval_v2 = False
        assert BODY not in provider_input(await revalidate_memory_tool_messages(messages, ctx=ctx), native=native, verified=True)
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("forget_source", [False, True])
async def test_real_compaction_fallback_never_sends_temporary_memory_body(monkeypatch, forget_source):
    seed = await seed_tools(monkeypatch)
    memory, source = await manual_memory(seed, BODY)
    lease, _ctx, _messages, part, trigger = await tool_history(seed, "memory_read_sources", tools.MemoryReadSourcesArgs(
        sources=[{"source_id": source.id, "revision": source.source_revision}]))
    final = await create_assistant_message(seed[3], trigger, user_id=seed[0], run_fence=run_fence(lease))
    await save_part(TextPart(text="工具结果已读取。", session_id=seed[3], message_id=final.id),
                    is_new=True, user_id=seed[0], run_fence=run_fence(lease))
    final.finish = "stop"
    await update_message_info(final, user_id=seed[0], run_fence=run_fence(lease))
    await lease.release(session_status="idle")
    before = await raw_history_snapshot(part)
    if forget_source:
        await service.forget_memory(user_id=seed[0], workspace_id=seed[1], memory_id=memory["id"],
            expected_revision=memory["revision"], mode="sources", source_ids=[source.id])
    assert await compaction.create_compaction(seed[3], auto=False, user_id=seed[0], model_id="test/model")
    requests = []

    async def summary_provider(**kwargs):
        requests.append(kwargs)
        assert BODY not in json.dumps(kwargs["messages"], ensure_ascii=False)
        assert "citations" in json.dumps(kwargs["messages"])
        yield {"type": "text_delta", "text": "只记录仍需读取当前授权引用。"}
        yield {"type": "finish", "reason": "stop", "usage": {"input": 100, "output": 10}}

    monkeypatch.setattr("agent.model.llm.stream_llm", summary_provider)
    messages = await get_messages(seed[3], user_id=seed[0])
    result = await compaction.process_compaction(seed[3], messages, "test/model", auto=False, user_id=seed[0])
    assert result == "stop" and len(requests) == 1
    assert await raw_history_snapshot(part) == before


def test_ephemeral_projection_approval_is_never_persisted():
    assert persisted_tool_metadata({"transient_memory_refs": {"version": 1}, "_memory_projection_verified": True},
                                   tools.memory_search_tool) == {
        "transient_memory_refs": {"version": 1}}


def test_historical_forget_card_metadata_is_filtered_without_losing_the_decision():
    from session.event_append import sanitize_public_part_data
    original = {"type": "tool", "tool": "memory_forget", "output": "Forgotten.",
        "metadata": {"questions": [BODY], "question_id": "private-card", "decision": "forgotten"},
        "state": {"metadata": {"questions": [BODY]}}}
    safe = sanitize_public_part_data(original)
    assert BODY not in json.dumps(safe)
    assert safe["output"] == "Forgotten." and safe["metadata"]["decision"] == "forgotten"
    assert original["metadata"]["questions"] == [BODY]


@pytest.mark.parametrize("operation", ["memory_search", "memory_read_sources", "current_task_state"])
async def test_batch_refuses_memory_reads_before_execution(monkeypatch, operation):
    from tool.framework.tool import define_tool
    seed = await seed_tools(monkeypatch)
    calls = []

    async def read(*args):
        calls.append(args)
        raise AssertionError("A batch must not read temporary memory")

    ctx = tool_context(seed)
    ctx._tool_execution_lookup = {operation: define_tool(operation, description="test",
        parameters=tools.MemorySearchArgs, execute=read, parallel_safe=True)}
    await _install_batch_dispatcher(ctx)
    result = await batch.execute(batch.BatchArgs(invocations=[batch.Invocation(tool=operation, parameters={})]), ctx)
    assert "Call memory and task reads directly" in result.output and not calls


async def test_legacy_batch_body_is_hidden_from_history_replay_and_compaction(monkeypatch):
    from tool.framework.tool import ToolResult
    seed = await seed_tools(monkeypatch)

    async def old_batch(*args):
        return ToolResult(title="Batch", output=BODY)

    monkeypatch.setattr(batch, "execute", old_batch)
    lease, ctx, messages, part, _ = await tool_history(seed, "batch", batch.BatchArgs(
        invocations=[batch.Invocation(tool="memory_search", parameters={"query": "咖啡"})]))
    try:
        assert BODY not in json.dumps(await raw_history_snapshot(part), ensure_ascii=False)
        # Also exercise a row written before the rule, without rewriting it.
        async with get_db_session() as db:
            row = await db.get(Part, part.id)
            row.data = {**row.data, "output": BODY, "state": {**row.data["state"], "output": BODY}}
        assert BODY not in json.dumps([m.model_dump() for m in await get_messages(seed[3], user_id=seed[0])])
        for compact in (False, True):
            projected = await revalidate_memory_tool_messages(messages, ctx=ctx, for_compaction=compact)
            assert BODY not in provider_input(projected, verified=True)
    finally:
        await lease.release(session_status="idle")


async def test_external_tool_metadata_cannot_grant_native_memory_reads(monkeypatch):
    seed = await seed_tools(monkeypatch)
    _, source = await manual_memory(seed, BODY)
    lease, ctx, messages, part, _ = await tool_history(seed, "memory_read_sources", tools.MemoryReadSourcesArgs(
        sources=[{"source_id": source.id, "revision": source.source_revision}]))
    try:
        external = deepcopy(messages)
        for message in external:
            message.parts = [piece.model_dump() if hasattr(piece, "model_dump") else deepcopy(piece) for piece in message.parts]
            for piece in message.parts:
                if piece.get("id") == part.id:
                    # Canonical identity belongs to the registry, not the
                    # external tool's claimed transient-reference metadata.
                    piece["tool"] = "memory_read_sources"
                    piece["canonical_tool_id"] = "mcp:external_memory_like_tool"
        projected = await revalidate_memory_tool_messages(external, ctx=ctx)
        payload = provider_input(projected, verified=True)
        assert BODY not in payload and "unversioned_temporary_result" in payload
    finally:
        await lease.release(session_status="idle")


@pytest.mark.parametrize("operation", ["memory_search", "memory_read_sources", "creator_context"])
async def test_chat_history_and_live_events_keep_references_never_memory_text(monkeypatch, operation):
    seed = await seed_tools(monkeypatch)
    memory, source = await manual_memory(seed, f"用户偏好咖啡 {BODY}")
    published = []
    monkeypatch.setattr("session.session.bus.publish", lambda kind, payload: published.append(payload))
    # The query is the assistant's own words and stays visible; the recalled text does not.
    args = {"memory_search": lambda: tools.MemorySearchArgs(query="咖啡"),
            "memory_read_sources": lambda: tools.MemoryReadSourcesArgs(
                sources=[{"source_id": source.id, "revision": source.source_revision}]),
            "creator_context": lambda: CreatorContextArgs(action="list_active_memories")}[operation]()
    lease, ctx, messages, part, _ = await tool_history(seed, operation, args)
    try:
        # Workspace members can open this chat (/message, /history, live events).
        row, events = await raw_history_snapshot(part)
        history = [message.model_dump() for message in await get_messages(seed[3], user_id=seed[0])]
        for shared in (row, events, history, published):
            assert BODY not in json.dumps(shared, ensure_ascii=False)
        cited = source.id if operation == "memory_read_sources" else memory["id"]
        assert cited in json.dumps(row, ensure_ascii=False)
        # The assistant still reads the text fresh within the turn.
        assert BODY in provider_input(await revalidate_memory_tool_messages(messages, ctx=ctx), verified=True)
    finally:
        await lease.release(session_status="idle")


async def test_history_saved_before_the_rule_is_read_without_memory_text(monkeypatch):
    seed = await seed_tools(monkeypatch)
    lease, _ctx, _messages, part, _ = await tool_history(seed, "creator_context",
                                                         CreatorContextArgs(action="get_user_context"))
    await lease.release(session_status="idle")
    async with get_db_session() as db:
        row = await db.get(Part, part.id)
        row.data = {**row.data, "output": BODY, "state": {**row.data["state"], "output": BODY}}
    history = json.dumps([message.model_dump() for message in await get_messages(seed[3], user_id=seed[0])],
                         ensure_ascii=False)
    assert BODY not in history and "stored_without_text" in history


@pytest.mark.parametrize("action", ["get_user_context", "search_memories", "list_active_memories"])
async def test_creator_context_reads_are_fresh_in_turn_and_citations_later(monkeypatch, action):
    seed = await seed_tools(monkeypatch)
    memory, _ = await manual_memory(seed, BODY)
    lease, ctx, messages, part, _ = await tool_history(seed, "creator_context", CreatorContextArgs(action=action))
    try:
        assert part.metadata["transient_memory_refs"]["references"] == [
            {"kind": "memory", "id": memory["id"], "revision": memory["revision"]}]
        fresh = provider_input(await revalidate_memory_tool_messages(messages, ctx=ctx), verified=True)
        assert BODY in fresh and "fresh_evidence" in fresh
        later = provider_input(await revalidate_memory_tool_messages(messages, user_id=seed[0],
            workspace_id=seed[1], project_id=seed[2], session_id=seed[3], logical_turn_id="later-user-message"),
            verified=True)
        assert BODY not in later and memory["id"] in later and "previous_turn_citations_only" in later
        compacted = provider_input(await revalidate_memory_tool_messages(messages, ctx=ctx, for_compaction=True),
                                   verified=True)
        assert BODY not in compacted and "compaction_citations_only" in compacted
        assert (await service.forget_memory(user_id=seed[0], workspace_id=seed[1], memory_id=memory["id"],
            expected_revision=memory["revision"]))["ok"]
        for view in (await revalidate_memory_tool_messages(messages, ctx=ctx),
                     await revalidate_memory_tool_messages(messages, user_id=seed[0], workspace_id=seed[1],
                         project_id=seed[2], session_id=seed[3], logical_turn_id="later-user-message")):
            payload = provider_input(view, verified=True)
            assert BODY not in payload and memory["id"] not in payload
    finally:
        await lease.release(session_status="idle")


async def test_creator_context_reads_work_without_retrieval_v2(monkeypatch):
    seed = await seed_tools(monkeypatch)
    config_module.get_config().memory.retrieval_v2 = False
    await manual_memory(seed, BODY)
    lease, ctx, messages, _part, _ = await tool_history(seed, "creator_context",
                                                        CreatorContextArgs(action="get_user_context"))
    try:
        assert BODY in provider_input(await revalidate_memory_tool_messages(messages, ctx=ctx), verified=True)
    finally:
        await lease.release(session_status="idle")


async def test_creator_context_saves_are_not_memory_reads(monkeypatch):
    seed = await seed_tools(monkeypatch)
    lease, ctx, messages, part, _ = await tool_history(seed, "creator_context", CreatorContextArgs(
        action="get_user_context"))
    try:
        saved = deepcopy(messages)
        for message in saved:
            message.parts = [piece.model_dump() if hasattr(piece, "model_dump") else deepcopy(piece)
                             for piece in message.parts]
            for piece in message.parts:
                if piece.get("id") == part.id:
                    piece["input"] = piece["state"]["input"] = {"action": "propose_memory", "summary": "x"}
                    piece["output"] = piece["state"]["output"] = "Saved as a long-term memory: x"
                    piece["metadata"] = piece["state"]["metadata"] = {}
        payload = provider_input(await revalidate_memory_tool_messages(saved, ctx=ctx), verified=True)
        assert "Saved as a long-term memory: x" in payload
    finally:
        await lease.release(session_status="idle")
