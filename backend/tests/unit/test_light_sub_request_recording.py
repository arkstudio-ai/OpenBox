"""A context a Light tool derives for its own request records that request like a fresh call.

``dataclasses.replace`` copies ``ToolContext._plugin_state``, which holds the
recording state of the provider request the parent context last made (its
attempt, billing event and media sources). Those used to be per-instance
attributes that such a copy did not carry, so a Light frame, segment or poster
recorded attempt 1, no billing event and no media sources.
"""
import ast
from pathlib import Path

import pytest

from assets.exposure import transient_output
from tests.unit.test_durable_questions import state  # noqa: F401
from tests.unit.trajectory_producer_support import recording_spool  # noqa: F401
from tool.framework.tool import ToolContext, ToolResult
from trajectory import TraceContext
from trajectory.capture import RequestCapture, call_state, set_call_state, sub_request_context

BACKEND = Path(__file__).resolve().parents[2]


def _parent() -> ToolContext:
    """A tool call's context after the chat request that asked for it was recorded."""
    ctx = ToolContext(session_id="s1", user_id="u1", workspace_id="w1", message_id="m1", part_id="p1")
    set_call_state(ctx, "context", TraceContext("u1", "s1", turn_id="turn", run_id="run", step_id="step",
                                                call_id="call-1"))
    set_call_state(ctx, "attempt", 3)
    set_call_state(ctx, "billing_event_id", "usage-chat")
    set_call_state(ctx, "media_sources", {"a" * 64: "asset_frame"})
    set_call_state(ctx, "inline_media", {})
    set_call_state(ctx, "output_stream", "the call's output recorder")
    return ctx


def _fresh(ctx, parent) -> None:
    assert call_state(ctx, "attempt", 1) == 1
    assert call_state(ctx, "billing_event_id") is None
    assert call_state(ctx, "media_sources") is None and call_state(ctx, "inline_media") is None
    # The execution identity and the running call's output recorder carry over.
    assert call_state(ctx, "context") == call_state(parent, "context")
    assert call_state(ctx, "output_stream") == "the call's output recorder"


async def _record_image_request(ctx) -> dict:
    capture = await RequestCapture.start(ctx, purpose="image_generation", model_id="fixture/image",
                                         payload={"model": "image", "prompt": "a poster"},
                                         capture_level="adapter_input")
    await capture.finish("completed", reason="stop")
    return capture.context


async def test_a_derived_context_records_its_request_like_a_fresh_call(recording_spool):
    parent = _parent()
    derived = sub_request_context(parent, part_id="remake-frame-1", sandbox=None, _on_output=None)
    assert derived.part_id == "remake-frame-1" and derived.session_id == "s1"
    _fresh(derived, parent)
    # The parent keeps its own state.
    assert call_state(parent, "attempt") == 3 and call_state(parent, "billing_event_id") == "usage-chat"

    context = await _record_image_request(derived)
    [prepared] = recording_spool.events("request.prepared")
    assert prepared["data"]["attempt"] == 1
    assert prepared["data"]["billing_usage_event_id"] is None
    assert "media_sources" not in prepared["data"]
    assert prepared["request_id"] == context.request_id and prepared["run_id"] == "run"


async def _capture_image_contexts(monkeypatch):
    from image.tools import generate as image_gen
    seen = []

    async def execute(args, ctx, channel=None):
        seen.append(ctx)
        return ToolResult(title="image", metadata={"asset_id": f"asset_{len(seen)}", "provider_accepted": True})
    monkeypatch.setattr(image_gen, "execute", execute)
    return seen


async def test_a_gallery_poster_records_like_a_fresh_call(state, recording_spool, monkeypatch):
    from light.tools import gallery as light_gallery
    seen = await _capture_image_contexts(monkeypatch)

    async def current(_ctx):
        return None
    monkeypatch.setattr("light.remake._check", current)
    parent = _parent()
    shot = light_gallery.Shot(duration=5, reference="brand_poster", prompt="品牌海报镜头，商品居中，文字清晰。" * 2)
    form = {"shop": "小店", "product_name": "汽水", "asset_ids": ["asset_product"], "promotion_brief": {}}
    assert await light_gallery.prepare_poster(parent, "prefix", 1, shot, form) == "asset_1"
    [poster_ctx] = seen
    assert poster_ctx.part_id.startswith("gallery-poster-") and transient_output(poster_ctx) is True
    _fresh(poster_ctx, parent)
    await _record_image_request(poster_ctx)
    [prepared] = recording_spool.events("request.prepared")
    assert (prepared["data"]["attempt"], prepared["data"]["billing_usage_event_id"]) == (1, None)
    assert "media_sources" not in prepared["data"]


async def test_a_story_still_records_like_a_fresh_call(state, monkeypatch):
    from light import wan_remake
    seen = await _capture_image_contexts(monkeypatch)

    async def current(_ctx):
        return None
    monkeypatch.setattr(wan_remake, "_check", current)
    parent = _parent()
    assert await wan_remake._still(parent, "prefix", "opening", "开场静帧", ["asset_product"]) == "asset_1"
    [still_ctx] = seen
    assert still_ctx.part_id.startswith("wan-story-") and still_ctx.message_id == ""
    assert transient_output(still_ctx) is True and transient_output(parent) is False
    _fresh(still_ctx, parent)


def _derived_with_replace(path: Path) -> list[int]:
    """Lines where ``dataclasses.replace`` derives a context (its first argument names a ``ctx``)."""
    lines = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "replace"
                and node.args and isinstance(node.args[0], ast.Name) and node.args[0].id.endswith("ctx")):
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize("path", sorted([*(BACKEND / "light").glob("*.py"), BACKEND / "light" / "tools" / "gallery.py"]),
                         ids=lambda path: path.name)
def test_light_derives_its_request_contexts_with_sub_request_context(path):
    assert _derived_with_replace(path) == [], (
        f"{path.name} derives a ToolContext with dataclasses.replace; use "
        "trajectory.capture.sub_request_context so its request records like a fresh call")
