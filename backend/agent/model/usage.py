"""Provider usage -> the kernel's usage dict.

Every model call's usage goes through ``normalize_usage``: the adapters fold
streamed usage with it, the token accounting reads its buckets, and a billing
plugin prices the same dict. It is the kernel's because a call is counted
whether or not anything bills it. ``billing.pricing`` re-exports it.

Standard library only, so the billing package can import it without loading
the rest of the kernel.
"""
from __future__ import annotations

from typing import Any


def _dict(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(exclude_none=True)
    return vars(value) if hasattr(value, "__dict__") else {}


def normalize_usage(raw: Any) -> dict[str, int]:
    """Inclusive input count; disjoint cache buckets, never add reasoning twice.

    OpenAI/Responses/LiteLLM include cache in input; native Anthropic excludes it.
    `cache_write_1h` and `cache_read_explicit` are subsets of their parent bucket.
    """
    u = _dict(raw)
    details = _dict(u.get("prompt_tokens_details") or u.get("input_tokens_details"))
    creation = _dict(u.get("cache_creation"))

    def number(value: Any) -> int:
        if value is None:
            return 0
        if isinstance(value, bool) or int(value) != value or int(value) < 0:
            raise ValueError("Invalid token count")
        return int(value)

    # An explicit zero is a measured cold read. An omitted bucket stays absent
    # through re-normalization, billing, request capture and evaluation.
    raw_read = next((value for value in (
        u.get("cache_read"), u.get("cache_read_input_tokens"), u.get("prompt_cache_hit_tokens"),
        details.get("cached_tokens"),
    ) if value is not None), None)
    raw_write = next((value for value in (
        u.get("cache_creation_input_tokens"), details.get("cache_creation_tokens"),
        details.get("cache_write_tokens"), u.get("cache_write"),
    ) if value is not None), None)
    read, write = number(raw_read), number(raw_write)
    hour = number(creation.get("ephemeral_1h_input_tokens") or u.get("cache_write_1h"))
    write = max(write, hour + number(creation.get("ephemeral_5m_input_tokens")))
    explicit = number(u.get("cache_read_explicit") or u.get("cache_read_input_tokens"))
    inp = number(u.get("prompt_tokens", u.get("input_tokens", u.get("input", 0))))
    out = number(u.get("completion_tokens", u.get("output_tokens", u.get("output", 0))))
    if "prompt_tokens" not in u and "input" not in u and (
        "cache_read_input_tokens" in u or "cache_creation_input_tokens" in u
    ):
        inp += read + write
    # Legacy stored messages can have a combined count with no breakdown.
    combined = max(read + write, number(u.get("cache")))
    if combined > inp or hour > write or explicit > read:
        raise ValueError("Cache tokens exceed inclusive input tokens")
    write_reported = raw_write is not None or write > 0 or any(
        creation.get(k) is not None for k in ("ephemeral_1h_input_tokens", "ephemeral_5m_input_tokens"))
    return {"input": inp, "output": out, "total": inp + out, "cache": combined,
            **({"cache_read": read} if raw_read is not None else {}),
            **({"cache_write": write} if write_reported else {}),
            "cache_write_1h": hour,
            "cache_read_explicit": explicit}
