"""The Agent event log can evolve: products own their evidence kinds (refactor 24).

The kernel lists only its own event kinds. A product registers the evidence
kinds it appends at startup, so adding one does not change the kernel.
"""
import pytest

from agent.extensions import KernelExtensions, use
from session import agent_event_log as log
from session.agent_event_log import (
    EVENT_SCHEMA_VERSION, AgentEventProjectionError, EventFold, load_canonical_model_surface,
)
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


def test_the_kernel_lists_only_its_own_evidence_kinds():
    from kernel_plugins import production_extensions

    products = production_extensions().evidence_kinds
    assert not {kind for kind in log._EVIDENCE_EVENT_KINDS if kind.split(".")[0] in {"assistant", "resource"}}
    assert {"assistant.task.linked", "assistant.compaction.committed", "resource.observed",
            "resource.runtime_requested"} <= products
    assert not products & (log._EVIDENCE_EVENT_KINDS | log._PART_EVENT_KINDS | log._MODEL_SEED_KINDS
                           | {"message.created", "message.updated", "surface.messages_removed",
                              "surface.model_exclusion"})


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
