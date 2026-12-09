"""ToolContext holds only kernel fields; products keep their state in its plugin state slot."""
import copy
import dataclasses

from agent.extensions import plugin_state, set_plugin_state
from tool.framework.tool import ToolContext

#: Former product fields, now read through their product's plugin state key.
PRODUCT_NAMES = {"origin_session_id", "guided_video_render", "production_output_language", "_assistant_context",
                 "memory_turn", "memory_read_budget", "transient_output"}


def test_product_fields_are_not_kernel_fields():
    names = {item.name for item in dataclasses.fields(ToolContext)}
    assert not names & PRODUCT_NAMES
    # No init-only aliases are left beside the fields.
    assert len(ToolContext.__dataclass_fields__) == len(dataclasses.fields(ToolContext))
    assert len(names) <= 34  # Upper bound on kernel-owned fields (the discovery state is one, ctx.exposure).


def test_a_copy_and_its_parent_keep_separate_values():
    parent = ToolContext()
    assert parent._plugin_state == {}
    set_plugin_state(parent, "memory.turn", "turn-1")
    child = copy.copy(parent)
    set_plugin_state(child, "memory.turn", "turn-2")
    set_plugin_state(child, "media.transient_output", True)
    assert (plugin_state(parent, "memory.turn"), plugin_state(parent, "media.transient_output", False)) == (
        "turn-1", False)
    assert (plugin_state(child, "memory.turn"), plugin_state(child, "media.transient_output", False)) == (
        "turn-2", True)
    set_plugin_state(parent, "memory.turn", "turn-3")
    assert plugin_state(child, "memory.turn") == "turn-2"


def test_a_mutable_value_is_shared_with_a_copy():
    ctx = ToolContext()
    set_plugin_state(ctx, "assistant.context", {"a": 1})
    plugin_state(ctx, "assistant.context")["messages_digest"] = "x"
    assert plugin_state(ctx, "assistant.context") == {"a": 1, "messages_digest": "x"}
    assert plugin_state(copy.copy(ctx), "assistant.context") is plugin_state(ctx, "assistant.context")


def test_an_isolated_call_counts_its_discovery_on_a_fork_that_merges_back():
    from tool.framework.step_exposure import StepExposure

    step = StepExposure(catalog=object(), search_calls=1, result_chars=10, revealed_ids={"read"})
    ctx = ToolContext(exposure=step)
    assert copy.copy(ctx).exposure is step  # The dispatcher forks it for an isolated call.
    fork = step.fork()
    fork.search_calls += 1
    fork.result_chars += 5
    fork.revealed_ids.add("grep")
    step.search_calls += 1  # A sibling merged meanwhile.
    assert step.revealed_ids == {"read"} and fork.catalog is step.catalog
    step.merge(fork)
    assert (step.search_calls, step.result_chars, step.revealed_ids) == (3, 15, {"read", "grep"})
