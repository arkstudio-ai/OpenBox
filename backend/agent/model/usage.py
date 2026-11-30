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

    read = number(u["cache_read"] if "cache_read" in u else (
        u.get("cache_read_input_tokens") or u.get("prompt_cache_hit_tokens")
        or details.get("cached_tokens") or u.get("cache")))
    write = number(u.get("cache_creation_input_tokens") or details.get("cache_creation_tokens")
                   or details.get("cache_write_tokens") or u.get("cache_write"))
    hour = number(creation.get("ephemeral_1h_input_tokens") or u.get("cache_write_1h"))
    write = max(write, hour + number(creation.get("ephemeral_5m_input_tokens")))
    explicit = number(u.get("cache_read_explicit") or u.get("cache_read_input_tokens"))
    inp = number(u.get("prompt_tokens", u.get("input_tokens", u.get("input", 0))))
    out = number(u.get("completion_tokens", u.get("output_tokens", u.get("output", 0))))
    if "prompt_tokens" not in u and "input" not in u and (
        "cache_read_input_tokens" in u or "cache_creation_input_tokens" in u
    ):
        inp += read + write
    if read + write > inp or hour > write or explicit > read:
        raise ValueError("Cache tokens exceed inclusive input tokens")
    return {"input": inp, "output": out, "total": inp + out, "cache": read + write,
            "cache_read": read, "cache_write": write, "cache_write_1h": hour,
            "cache_read_explicit": explicit}
