"""Prompt caching for LLM providers.

Applies ephemeral cache markers to system and conversation messages
to reduce token costs and latency for providers that support it.
Which routes take markers is the capability table's
(``agent.model_capabilities.prompt_cache_markers``); OpenAI cache affinity is
the request-level ``prompt_cache_key`` the adapters send instead.
"""
import copy
import hashlib

from agent.model.capabilities import prompt_cache_markers
from core.log import create_logger

log = create_logger("agent.caching")


def session_cache_key(*, secret: str, user_id: str, session_id: str) -> str:
    """Return a non-reversible, tenant/session-scoped prompt-cache key."""
    if not user_id or not session_id:
        return ""
    salt = secret or "openbox-prompt-cache-v1"
    payload = f"{len(user_id)}:{user_id}{len(session_id)}:{session_id}"
    return hashlib.sha256(f"{salt}\0{payload}".encode("utf-8")).hexdigest()


def apply_caching(messages: list[dict], model_id: str) -> list[dict]:
    """Return provider-normalized message cache breakpoints.

    For Anthropic and Bedrock: adds ephemeral cache control to the first 2
    system messages and the last 2 non-system messages. Other routes get an
    unmarked copy. The input is never mutated.
    """
    copied = copy.deepcopy(messages)
    if prompt_cache_markers(model_id):
        return _apply_anthropic_caching(copied)
    return copied


def _apply_anthropic_caching(messages: list[dict]) -> list[dict]:
    """Add the normalized cache marker understood by LiteLLM.

    LiteLLM translates ``cache_control`` to Anthropic content-block
    ``cache_control`` and Bedrock Converse ``cachePoint``. The former
    ``provider_options.cacheControl/cachePoint`` shape belonged to a different
    SDK and never reached either wire.
    """
    # Find system messages (first 2)
    system_indices = []
    for i, msg in enumerate(messages):
        if msg.get("role") == "system":
            system_indices.append(i)
            if len(system_indices) >= 2:
                break

    # Find non-system messages (last 2)
    non_system_indices = []
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") != "system":
            non_system_indices.append(i)
            if len(non_system_indices) >= 2:
                break

    # Apply cache markers
    cache_indices = set(system_indices + non_system_indices)
    for i in cache_indices:
        existing = messages[i].get("cache_control", {})
        messages[i]["cache_control"] = _deep_merge(
            existing,
            {"type": "ephemeral"},
        )

    return messages


def _deep_merge(base: dict, override: dict) -> dict:
    """Deep merge two dicts."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = value
    return result
