"""Former import path of the Agent event log, kept for packages outside the kernel.

The event log is split by job: ``session.event_append`` (appends, seeds and the
states events carry), ``session.event_fold`` (the pure fold of a prefix into
its Surfaces), ``session.fold_cache`` (folds of long Sessions),
``session.tail_repair`` (closing an interrupted tail) and
``session.request_checkpoint`` (the model view and the request checkpoint).
Kernel code imports those modules. This one re-exports only the names product,
memory and platform code import from here today (their entries in
tests/unit/kernel_reverse_import_baseline.txt); add none.
"""
from session.event_append import (
    _event_key,
    append_agent_event_locked,
    append_message_events_locked,
    append_part_event_locked,
    ensure_surface_seed_locked,
    prepare_agent_event_write,
    strip_memory_text,
)
from session.event_fold import (
    EVENT_SCHEMA_VERSION,
    AgentEventPrefixDriftError,
    AgentEventProjectionError,
    model_excluded_message_ids,
)
from session.fold_cache import _FOLD_CACHE, FOLD_CACHE_SIZE, load_event_fold_locked
from session.request_checkpoint import load_canonical_model_surface

__all__ = [
    "EVENT_SCHEMA_VERSION", "FOLD_CACHE_SIZE", "AgentEventPrefixDriftError", "AgentEventProjectionError",
    "_FOLD_CACHE", "_event_key", "append_agent_event_locked", "append_message_events_locked",
    "append_part_event_locked", "ensure_surface_seed_locked", "load_canonical_model_surface",
    "load_event_fold_locked", "model_excluded_message_ids", "prepare_agent_event_write", "strip_memory_text",
]
