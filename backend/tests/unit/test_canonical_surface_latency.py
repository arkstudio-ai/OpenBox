"""Canonical reads reuse one prefix without hiding recovery or corruption."""
import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, update

import db.base as database
from db.models.agent_event import AgentEvent
from models.message import TextPart
from session.event_append import ensure_model_seed_locked
from session.event_fold import AgentEventProjectionError
from session.request_checkpoint import load_canonical_model_surface
from session.internal_parts import lock_owned_session
from session.tail_repair import repair_canonical_tail
from session.session import (
    create_assistant_message,
    create_user_message,
    save_part,
    update_message_info,
)
from tests.unit.test_durable_questions import state  # noqa: F401


@contextmanager
def history_reads():
    """Count full payload scans, excluding small seed/head/fence queries."""
    queries = []

    def count(conn, cursor, statement, parameters, context, executemany):
        sql = " ".join(statement.lower().split())
        if ("from agent_events" in sql and "agent_events.payload" in sql
                and "order by agent_events.sequence" in sql
                and not ("agent_events.kind in" in sql and "limit" in sql)):
            queries.append(sql)

    engine = database._engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        yield queries
    finally:
        event.remove(engine, "before_cursor_execute", count)


async def closed_turn(text):
    user = await create_user_message("s1", text, user_id="u1")
    answer = await create_assistant_message("s1", user.id, user_id="u1")
    await save_part(TextPart(text="Answer " + text, session_id="s1", message_id=answer.id),
                    is_new=True, user_id="u1")
    answer.finish = "stop"
    await update_message_info(answer, user_id="u1")
    return answer


async def test_concurrent_appends_return_their_committed_sequence(state):
    from session.event_append import append_agent_event_locked, prepare_agent_event_write

    async def append(key):
        async with database.get_db_session() as db:
            owner = await prepare_agent_event_write(db, session_id="s1", user_id="u1", run_fence=None)
            row = await append_agent_event_locked(db, owner, kind="tool.exposed",
                                                 payload={"key": key}, idempotency_key=key)
            return row.sequence

    sequences = await asyncio.gather(*(append(key) for key in ["one", "two", "one", "three"]))
    assert set(sequences) == {1, 2, 3}
    assert sequences[0] == sequences[2]
    assert await append("four") == 4


@pytest.mark.parametrize("legacy_model", [None, {"version": "1"}])
async def test_legacy_surface_adds_model_seed_exactly_once(state, legacy_model):
    from session.event_append import append_agent_event_locked, prepare_agent_event_write
    from tests.unit.event_log_parity import bootstrap_agent_event_log

    async with database.get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id="s1", user_id="u1", run_fence=None)
        await append_agent_event_locked(db, owner, kind="surface.seed", payload={"model": legacy_model})
    # The public seed already exists, even on the call that adds the private seed.
    for _ in range(2):
        assert await bootstrap_agent_event_log("s1", user_id="u1") is None
    async with database.get_db_session() as db:
        kinds = (await db.scalars(select(AgentEvent.kind).where(
            AgentEvent.session_id == "s1").order_by(AgentEvent.sequence))).all()
    assert kinds == ["surface.seed", "surface.model_seed"]


async def test_existing_model_seed_uses_one_bounded_fresh_read(state):
    await closed_turn("Seed already exists")
    async with database.get_db_session() as db:
        row = await lock_owned_session(db, session_id="s1", user_id="u1")
        statements = []

        def count(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(" ".join(statement.lower().split()))

        engine = database._engine.sync_engine
        event.listen(engine, "before_cursor_execute", count)
        try:
            assert await ensure_model_seed_locked(db, row) is None
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert len(statements) == 1
        probe = statements[0]
        assert "agent_events.kind in" in probe and " limit " in probe
        assert ("json_extract(" in probe or "#>" in probe) and "agent_events.payload" in probe


async def test_closed_history_is_fetched_once_and_later_commits_are_visible(state):
    answers = [await closed_turn(str(index)) for index in range(8)]
    with history_reads() as reads:
        before = await load_canonical_model_surface("s1", user_id="u1")
    assert len(reads) == 1
    assert len(before.messages) == 16
    assert before.messages[-1].id == answers[-1].id

    # The next read must include new input. The surface a read returns is
    # shared and read only (EventFold.model_surface): a caller that changes a
    # Message copies it, and the fold verifier (OPENBOX_VERIFY_EVENT_FOLD=1)
    # finds one that does not.
    latest = await closed_turn("new turn")
    with history_reads() as reads:
        after = await load_canonical_model_surface("s1", user_id="u1")
    assert len(reads) == 1
    assert after.event_sequence > before.event_sequence
    assert after.event_digest != before.event_digest
    assert after.messages[-1].id == latest.id
    assert after.messages[-3].parts[0].text == "Answer 7"


async def test_recovery_returns_the_appended_prefix_then_returns_to_one_read(state):
    user = await create_user_message("s1", "Interrupted before answering", user_id="u1")
    before = await load_canonical_model_surface("s1", user_id="u1")
    with history_reads() as reads:
        assert (await repair_canonical_tail("s1", user_id="u1")).closed_messages == 1
        repaired = await load_canonical_model_surface("s1", user_id="u1")
    assert len(reads) == 2
    assert repaired.event_sequence > before.event_sequence
    assert repaired.messages[-1].parent_id == user.id
    assert repaired.messages[-1].finish == "aborted"
    with history_reads() as reads:
        stable = await load_canonical_model_surface("s1", user_id="u1")
    assert len(reads) == 1
    assert stable == repaired


@pytest.mark.parametrize("repair", [False, True])
async def test_full_prefix_validation_still_rejects_sequence_gaps(state, repair):
    await closed_turn("A valid turn")
    async with database.get_db_session() as db:
        last = await db.scalar(select(AgentEvent).where(AgentEvent.session_id == "s1")
                               .order_by(AgentEvent.sequence.desc()).limit(1))
        await db.execute(update(AgentEvent).where(AgentEvent.id == last.id)
                         .values(sequence=last.sequence + 1))
    with pytest.raises(AgentEventProjectionError, match="sequence gap"):
        if repair:
            await repair_canonical_tail("s1", user_id="u1")
        else:
            await load_canonical_model_surface("s1", user_id="u1")


async def test_large_replay_allows_another_request_to_progress(state, monkeypatch):
    import asyncio
    import threading
    from session import fold_cache, request_checkpoint

    await closed_turn("Concurrent replay")
    monkeypatch.setattr(fold_cache, "PROJECTION_THREAD_MIN_EVENTS", 1)
    original = request_checkpoint._fold_model_surface
    started = asyncio.Event()
    other_request_finished = threading.Event()
    progress = []
    loop = asyncio.get_running_loop()

    def heavy_projection(fold):
        loop.call_soon_threadsafe(started.set)
        # A second request must be able to run while replay is still working.
        # The timeout makes a regression fail rather than hang the test suite.
        progress.append(other_request_finished.wait(timeout=2))
        return original(fold)

    async def other_request():
        await asyncio.wait_for(started.wait(), 5)
        other_request_finished.set()

    monkeypatch.setattr(request_checkpoint, "_fold_model_surface", heavy_projection)
    replay, _ = await asyncio.gather(
        load_canonical_model_surface("s1", user_id="u1"), other_request(),
    )
    assert progress == [True]
    assert replay.messages[-1].parts[0].text == "Answer Concurrent replay"


def test_normalized_replay_preserves_legacy_digest_and_original_payload():
    from copy import deepcopy
    from session.event_fold import json_safe_copy, project_model_agent_events
    from tests.unit.event_fold_oracle import event_prefix_digest
    payload = {
        "version": 1,
        "surface": {"version": 1, "session_id": "s", "messages": []},
        "model": {"version": 1, "part_replay": {}, "provider_replay": []},
        "values": {"中文": "字😀\x00", "literal": r"\u0000", "big": 2 ** 100,
                   "floats": [0.0, -0.0, 1e-20], "nested": [{"value": "kept"}]},
    }
    event = dict(session_id="s", sequence=1, event_key="a" * 64, kind="surface.seed",
                 run_id=None, generation=None, turn_id=None, step_id=None,
                 message_id=None, part_id=None, tool_call_id=None, payload=payload)
    original = deepcopy(event)
    projected = project_model_agent_events([event])
    assert projected.event_digest == event_prefix_digest([event])
    # Golden digest produced by d50f49b, before the latency changes.
    assert projected.event_digest == "8e761e05cc94d0d16cd6e5703014061dd4b3de56a53fab1933143ca8f6cd83b1"
    assert event == original
    copied = json_safe_copy(payload)
    assert copied["values"]["中文"] == "字😀"
    assert copied["values"]["literal"] == r"\u0000"
    assert copied["values"]["big"] == 2 ** 100


async def test_a_read_never_appends_tail_recovery(state):
    await create_user_message("s1", "Interrupted turn", user_id="u1")
    async with database.get_db_session() as db:
        count_before = await db.scalar(select(func.count()).select_from(AgentEvent))
    for _ in range(2):
        read = await load_canonical_model_surface("s1", user_id="u1")
        assert read.messages[-1].role == "user"
    async with database.get_db_session() as db:
        assert await db.scalar(select(func.count()).select_from(AgentEvent)) == count_before

    await repair_canonical_tail("s1", user_id="u1")
    recovered = await load_canonical_model_surface("s1", user_id="u1")
    assert recovered.messages[-1].finish == "aborted"


async def test_the_run_cleanup_prunes_from_the_surface_it_read_when_it_wrote_nothing(state, monkeypatch):
    """The run's end reads its surface once: the card cleanup hands it to the prune, unless it closed a card."""
    from agent import loop
    from agent.context import compaction
    from agent.context.pressure import ContextPressure
    from agent.run_boundaries import close_dangling_tool_parts
    from models.message import ToolPartData, ToolStatus

    user = await create_user_message("s1", "go", user_id="u1")
    answer = await create_assistant_message("s1", user.id, user_id="u1")
    await save_part(ToolPartData(tool="read", status=ToolStatus.RUNNING, input={}, call_id="call-1",
                                 session_id="s1", message_id=answer.id), is_new=True, user_id="u1")
    # Closing the card wrote: the prune must read the surface after it.
    assert await close_dangling_tool_parts("s1", user_id="u1", run_fence=None, message_ids={answer.id}) is None
    with history_reads() as reads:
        surface = await close_dangling_tool_parts("s1", user_id="u1", run_fence=None, message_ids={answer.id})
    assert len(reads) == 1 and surface.messages[-1].parts[-1].status == ToolStatus.ERROR

    pruned = []
    prune = compaction.prune_tool_outputs

    async def recorded(*args, **kwargs):
        pruned.append(kwargs.get("surface"))
        return await prune(*args, **kwargs)
    monkeypatch.setattr("agent.context.pressure.prune_tool_outputs", recorded)
    async def current():
        return None
    run = loop._Run("s1", "u1", SimpleNamespace(assert_current=current, generation=1))
    run.run_fence, run.run_message_ids = None, {answer.id}
    run.pressure = ContextPressure(None, session_id="s1", user_id="u1", run_fence=None, generation=1)
    with history_reads() as reads:
        await loop._post_loop_cleanup(run)
    assert len(reads) == 1 and pruned[0] is not None


async def test_a_seeded_log_is_repaired_and_read_without_the_seed_probe(state):
    """The fold carries the seed markers the probe reads, so a seeded log needs no probe."""
    await closed_turn("Seed already exists")
    probes = []

    def count(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql = " ".join(statement.lower().split())
        if "agent_events.kind in" in sql and " limit " in sql:
            probes.append(sql)
    engine = database._engine.sync_engine
    event.listen(engine, "before_cursor_execute", count)
    try:
        await repair_canonical_tail("s1", user_id="u1")
        surface = await load_canonical_model_surface("s1", user_id="u1")
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert probes == []
    assert surface.messages[-1].parts[0].text == "Answer Seed already exists"
