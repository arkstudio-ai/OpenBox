"""Cache diagnostics at the model adapter boundary for the behavior evaluation."""
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json
import math
import statistics
from time import monotonic

from agent.extensions.defaults import _NullCallWrapper, _NullModelCall

_active = ContextVar("eval_prompt_cache", default=None)
_PREFIX_FIELDS = (
    "model", "prompt_cache_key", "instructions", "tools", "tool_choice", "reasoning",
    "reasoning_effort", "thinking", "extra_body", "response_format", "text",
    "max_output_tokens", "max_tokens", "previous_response_id",
)


def _digest(value):
    # Keep wire order, including tools and their property order. Only the digest
    # lives until the next request. No credentials or raw prompt enter reports.
    return sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).digest()


class CacheRun:
    def __init__(self, main_session):
        self.main_session = main_session
        self.receipts = []
        self.previous = {}
        self.steps = {}
        self.tool_sizes = {}

    @contextmanager
    def observe(self):
        token = _active.set(self)
        try:
            yield
        finally:
            _active.reset(token)

    def open(self, session, model, payload, level, *, endpoint=None, run_id=None, message_id=None):
        route = f"{model} ({level})"
        if endpoint:
            from agent.model.llm import _binding_endpoint
            identity = _binding_endpoint(endpoint, model)
            route += " @" + sha256(identity.encode()).hexdigest()[:12]
        messages = payload.get("input", payload.get("messages", []))
        if isinstance(messages, str):
            messages = [messages]
        header = {"route": route}
        for key in _PREFIX_FIELDS:
            if key in payload:
                header[key] = _digest(payload[key])
        current = tuple(map(_digest, messages))
        prior = self.previous.get(session)
        difference = None
        if prior is not None:
            old_header, old_messages = prior
            difference = next((key for key in ("route", *_PREFIX_FIELDS)
                               if header.get(key) != old_header.get(key)), None)
            if difference is None:
                mismatch = next((i for i, (a, b) in enumerate(zip(old_messages, current)) if a != b), None)
                if mismatch is None and len(current) < len(old_messages):
                    mismatch = len(current)
                if mismatch is not None:
                    difference = f"messages[{mismatch}]"
        self.previous[session] = header, current
        step = None
        if message_id:
            steps = self.steps.setdefault((session, run_id), {})
            step = steps.setdefault(message_id, len(steps) + 1)
        schema_key = header.get("tools")
        if schema_key not in self.tool_sizes:
            from agent.model.tool_payload import measure_proxy_tokens
            # Native search sends the entire catalogue to the server, but only the
            # search tool and non-deferred schemas are initially model-visible.
            direct = [tool for tool in payload.get("tools") or [] if not tool.get("defer_loading")]
            definition = json.dumps(direct, ensure_ascii=False, separators=(",", ":")) if direct else ""
            tokens, estimator = measure_proxy_tokens(definition)
            self.tool_sizes[schema_key] = len(direct), tokens, estimator
        tool_count, tool_tokens, estimator = self.tool_sizes[schema_key]
        receipt = {"main": session == self.main_session, "route": route,
                   "position": "first" if prior is None else "subsequent", "first_difference": difference,
                   "step": step, "visible_tool_count": tool_count, "visible_tool_tokens": tool_tokens,
                   "tool_token_estimator": estimator, "first_text_ms": None,
                   "status": "opened", "input": None, "cache_read": None, "cache_write": None}
        self.receipts.append(receipt)
        return _Receipt(receipt)


class _Receipt(_NullModelCall):
    def __init__(self, receipt):
        super().__init__()
        self.receipt = receipt
        self.started = monotonic()

    async def stream_chunks(self, stream, block_builder):
        async with aclosing(super().stream_chunks(stream, block_builder)) as chunks:
            async for chunk in chunks:
                if self.receipt["first_text_ms"] is None and any(
                    block.get("type") == "text" and block.get("delta") for block in block_builder(chunk)
                ):
                    self.receipt["first_text_ms"] = round((monotonic() - self.started) * 1000, 2)
                yield chunk

    async def capture_usage(self, usage):
        for key in ("input", "cache_read", "cache_write"):
            self.receipt[key] = usage.get(key)

    async def finish(self, status, *, reason=None, error=None):
        self.receipt["status"] = status
        await super().finish(status, reason=reason, error=error)


class CacheCallWrapper(_NullCallWrapper):
    async def begin_model_call(self, ctx, *, purpose, model_id, payload, capture_level):
        run = _active.get()
        session = getattr(ctx, "session_id", None)
        if run is not None and session and purpose == "chat":
            from agent.model.llm import provider_api_base
            endpoint = payload.get("api_base") or provider_api_base(model_id)
            return run.open(session, model_id, payload, capture_level, endpoint=endpoint,
                            run_id=getattr(ctx, "run_id", None), message_id=getattr(ctx, "message_id", None))
        return await super().begin_model_call(ctx, purpose=purpose, model_id=model_id,
                                              payload=payload, capture_level=capture_level)

    def chunk_blocks(self, kind):
        from trajectory.plugin import TrajectoryCalls
        return TrajectoryCalls().chunk_blocks(kind)


def cache_stats(receipts):
    reported = [r for r in receipts if r.get("cache_read") is not None]
    with_input = [r for r in reported if r.get("input") is not None]
    tokens = sum(r["input"] for r in with_input)
    return {"cache_read_requests_reported": len(reported), "cache_requests_observed": len(receipts),
            "cache_read_token_rate": sum(r["cache_read"] for r in with_input) / tokens if tokens else None}


def cache_by_route(receipts):
    grouped = {}
    for receipt in receipts:
        if receipt.get("route") and receipt.get("position"):
            grouped.setdefault(receipt["route"], {}).setdefault(receipt["position"], []).append(receipt)
    return {route: {position: cache_stats(group) for position, group in groups.items()}
            for route, groups in grouped.items()}


def step_metrics_by_route(receipts):
    """Keep retries in their original step. Only observed text contributes to latency."""
    grouped = {}
    for row in receipts:
        if row.get("route") and row.get("step") is not None:
            position = "first_step" if row["step"] == 1 else "later_steps"
            grouped.setdefault(row["route"], {}).setdefault(position, []).append(row)

    def summarize(rows):
        latencies = sorted(row["first_text_ms"] for row in rows if row["first_text_ms"] is not None)
        tokens = {}
        for row in rows:
            tokens.setdefault(row["tool_token_estimator"], []).append(row["visible_tool_tokens"])
        return {
            **cache_stats(rows),
            "mean_visible_tools": statistics.mean(row["visible_tool_count"] for row in rows),
            "mean_visible_tool_tokens_by_estimator": {name: statistics.mean(values) for name, values in tokens.items()},
            "first_text_observed": len(latencies),
            "first_text_p50_ms": statistics.median(latencies) if latencies else None,
            "first_text_p95_ms": latencies[math.ceil(0.95 * len(latencies)) - 1] if latencies else None,
        }

    return {route: {position: summarize(rows) for position, rows in groups.items()}
            for route, groups in grouped.items()}
