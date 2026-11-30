"""Empty recording and call-wrapping implementations."""
from __future__ import annotations

from contextlib import nullcontext


# ---------------------------------------------------------------------------
# Empty implementations: the kernel with no plugin
# ---------------------------------------------------------------------------


class _NullRecorder:
    async def record(self, type, data, *, context=None, db=None, event_id=None, occurred_at=None):
        return None

    def record_stream(self, context, event):
        return None

    def emit(self, type, data, *, context=None, event_id=None):
        return None

    def emit_control(self, control, *, db=None):
        return False

    def enabled(self, user_id=None):
        return False

    def current(self):
        return None

    def bind(self, context):
        return nullcontext(context)

    def new_identity(self, user_id, session_id, **fields):
        return None

    def parse_identity(self, saved):
        return None

    def saved_identity(self, saved):
        return {}

    def markers(self, saved):
        return {}

    async def session_identity(self, db, user_id, session_id, **ids):
        return None

    async def activity_identity(self, db, user_id, session_id, *, saved=None, **ids):
        return None

    async def mark_recording_in_tx(self, db, execution, *, user_id, session_id, context):
        return None

    async def paused_in_tx(self, db, context):
        return False

    async def baseline_candidate_in_tx(self, db, *, user_id, session_id, context, pause=False):
        return None

    async def capture_asset_ids_in_tx(self, db, context, asset_ids, *, role):
        return {}

    def context_of(self, ctx):
        return None

    def attach(self, ctx, context):
        return None

    async def context_for_tool(self, ctx):
        return None

    def public_value(self, value):
        return value

    def tool_schema(self, tool_info, name):
        return {}

    def requested_tool_schema(self, ctx, name, tool_info=None):
        return {}, "executor_registry"

    def timestamp(self, value):
        return None


class _NullModelCall:
    context = None

    def __init__(self):
        self.finished = False

    async def stream_chunks(self, stream, block_builder):
        from agent.timing import provider_chunks
        async for chunk in provider_chunks(stream):
            yield chunk

    async def chunk(self, raw, *, blocks=None):
        return None

    async def capture_usage(self, usage):
        return None

    async def finish(self, status, *, reason=None, error=None):
        self.finished = True

    async def route_changed(self, reason):
        return None


class _NullToolBody:
    def __init__(self):
        self.closed = False
        self.finished = False

    async def update(self, output):
        return None

    async def append(self, chunk, *, output=None):
        return None

    async def finish(self, output, **fields):
        self.finished = self.closed = True

    async def close(self):
        self.closed = True


def _no_blocks(_chunk) -> list:
    return []


class _NullCallWrapper:
    async def begin_model_call(self, ctx, *, purpose, model_id, payload, capture_level):
        return _NullModelCall()

    def chunk_blocks(self, kind):
        return _no_blocks

    async def capture_billing(self, context, meter, usage, credits, purpose):
        return None

    def bind_model_billing(self, ctx, meter):
        return None

    def active_request(self, ctx):
        return None

    def note_model_attempt(self, ctx, attempt):
        return None

    def media_capture(self, ctx, enabled):
        return None, None

    def note_tool_request(self, ctx, tool_info, provider_call_id, arguments_raw):
        return None

    def pending_tool_request(self, ctx):
        return None, None, None

    def begin_tool_body(self, ctx, context, *, tool, owner, stopped=None):
        return _NullToolBody()

    def tool_body(self, ctx, context, *, tool, owner):
        return _NullToolBody()

    def running_tool_body(self, ctx):
        return None

    def retain_full_output(self, ctx, output):
        return None

    def retained_output(self, ctx, fallback):
        return fallback


NULL_RECORDER = _NullRecorder()
NULL_CALL_WRAPPER = _NullCallWrapper()
