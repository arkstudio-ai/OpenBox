"""The Agent event log can evolve (refactor 24).

The kernel lists only its own event kinds. A product registers the evidence
kinds it appends at startup, so adding one does not change the kernel. Evidence
is written marked ignorable: a reader that does not know its kind (a rollback,
or a process without that product) skips it instead of failing.
"""
import pytest

import db.base as database
from agent.extensions import KernelExtensions, use
from db.models.agent_event import AgentEvent
from session import event_append, event_fold, fold_cache
from session.event_append import (
    append_agent_event_locked,
    prepare_agent_event_write,
)
from session.event_fold import (
    EVENT_SCHEMA_VERSION,
    AgentEventProjectionError,
    EventFold,
)
from session.request_checkpoint import load_canonical_model_surface
from tests.unit.event_fold_oracle import oracle_model, oracle_public
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.test_event_fold import stored_events, turn


def _event(sequence, kind, payload):
    return {"id": f"extra{sequence}", "session_id": "s1", "sequence": sequence, "event_key": f"extra{sequence}",
            "kind": kind, "run_id": None, "generation": None, "turn_id": None, "step_id": None,
            "message_id": None, "part_id": None, "tool_call_id": None,
            "payload": {**payload, "version": EVENT_SCHEMA_VERSION}}


async def _transcript_with(kind, payload):
    """A stored one-turn transcript, then one more event of ``kind``."""
    await turn("hello")
    await load_canonical_model_surface("s1", user_id="u1")
    events = await stored_events()
    return [*events, _event(len(events) + 1, kind, payload)]


async def _append(kind, payload, **fields):
    async with database.get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id="s1", user_id="u1", run_fence=None)
        return await append_agent_event_locked(db, owner, kind=kind, payload=payload, **fields)


def test_the_kernel_lists_only_its_own_evidence_kinds():
    from kernel_plugins import production_extensions

    products = production_extensions().evidence_kinds
    assert not {kind for kind in event_fold._EVIDENCE_EVENT_KINDS if kind.split(".")[0] in {"assistant", "resource"}}
    assert {"assistant.task.linked", "assistant.compaction.committed", "resource.observed",
            "resource.runtime_requested"} <= products
    assert not products & event_fold._KERNEL_EVENT_KINDS


async def test_a_product_evidence_kind_folds_only_where_its_product_registered_it(state):
    events = await _transcript_with("assistant.task.linked", {"task_id": "t1"})
    fold = EventFold.replay(events)
    assert fold.public_surface() == oracle_public(events)
    assert fold.model_surface() == oracle_model(events)
    assert len(fold.public_surface()["messages"]) == 2

    with use(KernelExtensions()):
        with pytest.raises(AgentEventProjectionError, match="unsupported Agent event kind"):
            EventFold.replay(events)
    registry = KernelExtensions()
    registry.add_evidence_kinds({"assistant.task.linked"})
    with use(registry):
        assert EventFold.replay(events).public_surface() == oracle_public(events)


def test_an_evidence_kind_is_registered_once_as_a_dotted_name():
    registry = KernelExtensions()
    registry.add_evidence_kinds({"video.job.changed"})
    with pytest.raises(ValueError, match="already registered"):
        registry.add_evidence_kinds({"video.job.changed"})
    for bad in ("nodot", "", "x." + "y" * 48, 7):
        with pytest.raises(TypeError, match="evidence kind"):
            registry.add_evidence_kinds({bad})


async def test_an_unknown_kind_is_skipped_only_when_it_is_marked_ignorable(state):
    flagged = await _transcript_with("video.render.audited", {"job": "j1", "ignorable": True})
    fold = EventFold.replay(flagged)
    assert fold.public_surface() == oracle_public(flagged)
    assert fold.model_surface() == oracle_model(flagged)
    assert fold.digest != EventFold.replay(flagged[:-1]).digest  # still part of the prefix it cites

    unflagged = [*flagged[:-1], {**flagged[-1], "payload": {"job": "j1", "version": EVENT_SCHEMA_VERSION}}]
    for projector in (EventFold.replay, oracle_public):
        with pytest.raises(AgentEventProjectionError, match="unsupported Agent event kind"):
            projector(unflagged)
    marked_otherwise = [*flagged[:-1], {**flagged[-1], "payload": {**flagged[-1]["payload"], "ignorable": "yes"}}]
    with pytest.raises(AgentEventProjectionError, match="unsupported Agent event kind"):
        EventFold.replay(marked_otherwise)


async def test_evidence_written_by_a_newer_release_loads_after_a_rollback(state):
    """A kind registered where it was written and unknown where it is read (a rollback, or a product left out)."""
    await turn("hello")
    newer = KernelExtensions()
    newer.add_evidence_kinds({"assistant.plan.drafted"})
    with use(newer):
        written = await _append("assistant.plan.drafted", {"plan": "p1"})
    assert written.payload == {"plan": "p1", "version": EVENT_SCHEMA_VERSION, "ignorable": True}
    fold_cache.clear_event_fold_cache()
    surface = await load_canonical_model_surface("s1", user_id="u1")
    assert surface.event_sequence == written.sequence
    assert len(surface.messages) == 2

    # Written before evidence was marked, the same unknown kind still fails closed.
    async with database.get_db_session() as db:
        row = await db.get(AgentEvent, written.id)
        row.payload = {"plan": "p1", "version": EVENT_SCHEMA_VERSION}
    fold_cache.clear_event_fold_cache()
    with pytest.raises(AgentEventProjectionError, match="unsupported Agent event kind"):
        await load_canonical_model_surface("s1", user_id="u1")


async def test_append_marks_evidence_and_never_what_a_projection_reads(state):
    await turn("hello")
    product = await _append("assistant.task.linked", {"task_id": "t1"})
    kernel = await _append("session.forked", {"from": "s0"})
    assert product.payload["ignorable"] is True and kernel.payload["ignorable"] is True
    # A caller cannot mark what a projection reads: the turn map reads turn.started.
    started = await _append("turn.started", {"ignorable": True})
    assert "ignorable" not in started.payload
    events = await stored_events()
    marked = {event["kind"] for event in events if event["payload"].get("ignorable")}
    assert {"assistant.task.linked", "session.forked", "turn.finished"} <= marked
    assert {event["kind"] for event in events} - marked >= {"message.created", "part.created", "turn.started"}
    assert not marked & (event_fold._PROJECTED_EVIDENCE_KINDS | event_fold._PART_EVENT_KINDS | event_fold._MODEL_SEED_KINDS
                         | {"message.created", "message.updated"})


async def test_an_idempotent_retry_across_the_release_that_marked_evidence_is_the_same_event(state):
    await turn("hello")
    first = await _append("inbox.settled", {"item_id": "i1"}, idempotency_key="settle:i1")
    async with database.get_db_session() as db:
        row = await db.get(AgentEvent, first.id)
        row.payload = {"item_id": "i1", "version": EVENT_SCHEMA_VERSION}  # as an older release wrote it
    again = await _append("inbox.settled", {"item_id": "i1"}, idempotency_key="settle:i1")
    assert again.id == first.id
    with pytest.raises(AgentEventProjectionError, match="idempotency conflict"):
        await _append("inbox.settled", {"item_id": "i2"}, idempotency_key="settle:i1")


# Versions: readers accept N and N - 1, one upgrade function per step.


def _bump(monkeypatch, format, upgrades, current):
    monkeypatch.setitem(event_fold.FORMAT_VERSIONS, format, current)
    monkeypatch.setitem(event_fold.FORMAT_UPGRADES, format, upgrades)


def test_each_format_reads_what_its_writers_write_and_refuses_anything_newer():
    writers = {"event": EVENT_SCHEMA_VERSION, "surface": event_fold.SURFACE_SCHEMA_VERSION,
               "model_surface": event_fold.MODEL_SURFACE_SCHEMA_VERSION}
    assert set(event_fold.FORMAT_VERSIONS) == set(event_fold.FORMAT_UPGRADES) == set(writers)
    for format, written in writers.items():
        current = event_fold.FORMAT_VERSIONS[format]
        assert written in event_fold.readable_versions(format)
        assert current - written in (0, 1)  # writers trail readers by at most the step being released
        assert all(step < current for step in event_fold.FORMAT_UPGRADES[format])
        for unreadable in (current + 1, str(current), None):
            assert event_fold._current_format(format, "x", {"version": unreadable}) is None


def test_an_older_value_goes_through_each_kept_step_in_order(monkeypatch):
    steps = []

    def step(version):
        def upgrade(kind, value):
            steps.append((kind, version))
            return {**value, "version": version + 1, f"to{version + 1}": True}
        return upgrade

    _bump(monkeypatch, "surface", {1: step(1), 2: step(2)}, 3)
    assert event_fold.readable_versions("surface") == {1, 2, 3}
    stored = {"version": 1}
    assert event_fold._current_format("surface", "surface.seed", stored) == {"version": 3, "to2": True, "to3": True}
    assert steps == [("surface.seed", 1), ("surface.seed", 2)] and stored == {"version": 1}

    _bump(monkeypatch, "surface", {2: step(2)}, 3)  # the step from 1 was dropped
    assert event_fold.readable_versions("surface") == {2, 3}
    assert event_fold._current_format("surface", "surface.seed", {"version": 1}) is None
    _bump(monkeypatch, "surface", {2: lambda kind, value: value}, 3)
    with pytest.raises(AgentEventProjectionError, match="did not produce version 3"):
        event_fold._current_format("surface", "surface.seed", {"version": 2})


async def test_payloads_one_version_back_are_upgraded_as_the_fold_reads_them(state, monkeypatch):
    await turn("hello")
    await load_canonical_model_surface("s1", user_id="u1")
    events = await stored_events()
    before = EventFold.replay(events)
    upgraded = []

    def to_2(kind, payload):
        upgraded.append(kind)
        return {**payload, "version": 2}

    _bump(monkeypatch, "event", {1: to_2}, 2)
    after = EventFold.replay(events)
    assert upgraded == [event["kind"] for event in events]
    assert after.public_surface() == before.public_surface()
    assert after.model_surface() == before.model_surface()
    assert after.digest == before.digest  # the prefix digest cites the stored bytes

    upgraded.clear()
    current = [{**event, "payload": {**event["payload"], "version": 2}} for event in events]
    assert EventFold.replay(current).public_surface() == before.public_surface() and upgraded == []
    older = [{**event, "payload": {**event["payload"], "version": 0}} for event in events]
    with pytest.raises(AgentEventProjectionError, match="unsupported Agent event payload version"):
        EventFold.replay(older)


async def test_a_model_seed_one_version_back_is_read_without_seeding_again(state, monkeypatch):
    await turn("hello")
    await load_canonical_model_surface("s1", user_id="u1")
    events = await stored_events()
    assert {"surface.seed", "surface.model_seed"} & {event["kind"] for event in events}
    _bump(monkeypatch, "model_surface", {1: lambda kind, seed: {**seed, "version": 2}}, 2)
    monkeypatch.setattr(event_append, "MODEL_SURFACE_SCHEMA_VERSION", 2)  # the second release: it writes 2
    async with database.get_db_session() as db:
        owner = await prepare_agent_event_write(db, session_id="s1", user_id="u1", run_fence=None)
        assert await event_append.ensure_model_seed_locked(db, owner) is None
    fold_cache.clear_event_fold_cache()
    surface = await load_canonical_model_surface("s1", user_id="u1")
    assert len(surface.messages) == 2 and len(await stored_events()) == len(events)
