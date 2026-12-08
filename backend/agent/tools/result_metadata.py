"""Results shared between direct and nested tool dispatch."""
from dataclasses import dataclass

from tool.framework.tool import ToolResult


@dataclass(frozen=True)
class ToolDispatchOutcome:
    """A body result parked until its model-order post/terminal commit."""

    result: ToolResult
    terminal_event: str | None = None  # completed | error | None
    terminal_error: str = ""

    @classmethod
    def for_result(cls, result: ToolResult) -> "ToolDispatchOutcome":
        if result.metadata.get("error") or result.metadata.get("blocked"):
            code = result.metadata.setdefault("failure_code", "tool_reported_error")
            return cls(result, terminal_event="error", terminal_error=f"{code}: {result.output}")
        return cls(result, terminal_event="completed")


PERSISTED_TOOL_METADATA_KEYS = frozenset({
    "guided_action_finished",
    "exit_code", "blocked", "truncated", "count", "duration", "tool_output_archive",
    "batch_size", "timings", "lease",
    "child_session_id", "subagent_type", "questions", "answers", "takeover",
    # The exact activation a Task result belongs to: recovery reads these to
    # tell that the live parent already delivered the outbox (agent/subagent_runtime.py).
    "subagent_id", "subagent_activation_id", "subagent_generation",
    "subagent_outcome", "subagent_outbox_completed",
    # SQL version references survive replay; temporary memory bodies are
    # rematerialized from current authority before a model receives them.
    "transient_memory_refs",
    # The assistant's memory write receipt, rendered as "已记住 · 撤销".
    "assistant_memory",
    # Validation tools use these to stop an unchanged retry immediately while
    # still replaying the original, structured result in full to the model.
    # ``preserve_output`` replays any other error result in full the same way.
    "validation_failed", "preserve_output", "retry_requires_changed_args", "failure_code", "error_code",
    "action_completed", "execution_complete", "observation_complete", "resource_outcome", "http_status", "final_url", "static_body_empty",
    "do_not_retry", "outcome_unknown", "manual_review", "operation_key", "interrupted_batch",
    "job_id", "provider_task_id", "pending",
    "asset_id", "asset_ids", "requested_count", "received_count", "missing_count",
    "completed_count", "failed_count", "remaining_count", "pending_count", "unknown_count", "returned_count",
    "max_batch_calls", "requested_calls",
    # Skill body digest and the unchanged-reload marker: later steps decide
    # from these whether a body is still in context (tool/skill_tool.py, A5/A6).
    "skill_sha256", "skill_unchanged",
})


def persisted_tool_metadata(metadata: dict | None) -> dict:
    """Keep UI/diagnostic tool metadata while dropping internal payloads."""
    return {
        key: value for key, value in (metadata or {}).items()
        if key in PERSISTED_TOOL_METADATA_KEYS
    }
