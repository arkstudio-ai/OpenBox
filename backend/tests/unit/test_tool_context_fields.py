"""Product fields of ToolContext live in its plugin state slot, with the old access paths intact."""
import copy
import dataclasses

import pytest

from agent.extensions import plugin_state
from tool.tool import PLUGIN_FIELDS, ToolContext

VALUES = {
    "origin_session_id": "main-session",
    "guided_video_render": True,
    "production_output_language": "vi",
    "_assistant_context": {"messages_digest": "d"},
    "memory_turn": object(),
    "memory_read_budget": object(),
    "transient_output": True,
}


def test_product_fields_are_not_kernel_fields():
    names = {item.name for item in dataclasses.fields(ToolContext)}
    assert not names & set(PLUGIN_FIELDS)
    assert set(PLUGIN_FIELDS) == set(VALUES)
    assert len(names) == 50  # 57 before the product fields moved to the plugin state slot


def test_defaults_are_unchanged_and_add_no_state():
    ctx = ToolContext()
    assert ctx._plugin_state == {}
    assert (ctx.origin_session_id, ctx.guided_video_render, ctx.production_output_language, ctx._assistant_context,
            ctx.memory_turn, ctx.memory_read_budget, ctx.transient_output) == ("", False, "", None, None, None, False)


@pytest.mark.parametrize("name", sorted(VALUES))
def test_constructor_attribute_and_replace_keep_their_meaning(name):
    key, default = PLUGIN_FIELDS[name]
    value = VALUES[name]
    ctx = ToolContext(session_id="s", **{name: value})
    assert getattr(ctx, name) is value and plugin_state(ctx, key) is value

    replaced = dataclasses.replace(ctx, part_id="p")
    assert getattr(replaced, name) is value
    changed = dataclasses.replace(ctx, **{name: default})
    assert getattr(changed, name) == default and getattr(ctx, name) is value

    assigned = ToolContext()
    setattr(assigned, name, value)
    assert getattr(assigned, name) is value


def test_a_copy_and_its_parent_keep_separate_values():
    parent = ToolContext(memory_turn="turn-1")
    child = copy.copy(parent)
    child.memory_turn = "turn-2"
    child.transient_output = True
    assert (parent.memory_turn, parent.transient_output) == ("turn-1", False)
    assert (child.memory_turn, child.transient_output) == ("turn-2", True)
    parent.memory_turn = "turn-3"
    assert child.memory_turn == "turn-2"


def test_mutable_values_are_shared_like_the_fields_were():
    ctx = ToolContext()
    ctx._assistant_context = {"a": 1}
    ctx._assistant_context["messages_digest"] = "x"
    assert ctx._assistant_context == {"a": 1, "messages_digest": "x"}
    assert copy.copy(ctx)._assistant_context is ctx._assistant_context
