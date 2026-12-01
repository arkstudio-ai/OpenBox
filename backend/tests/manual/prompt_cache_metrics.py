"""Cache diagnostics at the model adapter boundary for the behavior evaluation."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
import json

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

    @contextmanager
    def observe(self):
        token = _active.set(self)
        try:
            yield
        finally:
            _active.reset(token)

    def open(self, session, model, payload, level, *, endpoint=None):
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
        receipt = {"main": session == self.main_session, "route": route,
                   "position": "first" if prior is None else "subsequent", "first_difference": difference,
                   "status": "opened", "input": None, "cache_read": None, "cache_write": None}
        self.receipts.append(receipt)
        return _Receipt(receipt)


class _Receipt(_NullModelCall):
    def __init__(self, receipt):
        super().__init__()
        self.receipt = receipt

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
            return run.open(session, model_id, payload, capture_level, endpoint=endpoint)
        return await super().begin_model_call(ctx, purpose=purpose, model_id=model_id,
                                              payload=payload, capture_level=capture_level)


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
