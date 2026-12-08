"""Results shared between direct and nested tool dispatch."""
from dataclasses import dataclass

from tool.framework.tool import BATCH_CHECK_METADATA, ToolInfo, ToolResult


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


#: Result metadata every tool's part keeps: the call's outcome and retry
#: state, which the dispatcher, recovery and replay read whatever the tool.
KERNEL_RESULT_METADATA = frozenset({
    "blocked", "truncated", "duration", "failure_code", "error_code", "pending", "outcome_unknown",
    "do_not_retry", "interrupted_batch", "resource_outcome",
    # Validation tools use these to stop an unchanged retry immediately while
    # still replaying the original, structured result in full to the model.
    # ``preserve_output`` replays any other error result in full the same way.
    "validation_failed", "preserve_output", "retry_requires_changed_args",
}) | BATCH_CHECK_METADATA


def persisted_tool_metadata(metadata: dict | None, tool: ToolInfo | None = None) -> dict:
    """Keep UI/diagnostic tool metadata while dropping internal payloads.

    A tool's own keys are the ones it declares (``ToolInfo.persisted_metadata``).
    """
    keys = KERNEL_RESULT_METADATA | getattr(tool, "persisted_metadata", frozenset())
    return {key: value for key, value in (metadata or {}).items() if key in keys}
