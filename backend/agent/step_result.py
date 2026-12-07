"""What one provider step reports back to the loop.

``process_step`` classifies a step into a ``StepResult``; the loop, the retry
loop (``agent/provider_retry.py``) and compaction act on it. Moved out of
``agent/processor.py`` unchanged, which re-exports both names, so the retry
loop can use them without importing the processor.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from models.message import InputTokenAnchor


class StepOutcome(str, Enum):
    """What the loop should do next."""

    CONTINUE = "continue"   # turn completed; the loop re-evaluates termination
    COMPACT = "compact"     # context overflowed; compaction has been requested
    RETRY = "retry"         # transient LLM failure; the loop owns the budget
    ERROR = "error"         # unrecoverable; the run ends


@dataclass
class StepResult:
    """Everything the loop needs to know about one turn."""

    outcome: StepOutcome
    finish_reason: str = "unknown"
    text: str = ""
    reasoning: str = ""
    usage: dict = field(default_factory=dict)
    # Completed tool parts from this step, appended to the loop's doom-loop
    # history. Returned rather than mutated so the step owns no shared state.
    completed_tool_parts: list = field(default_factory=list)
    agent_switch: str | None = None
    retry_reason: str | None = None
    # Kept in-process only so the loop can honour provider Retry-After headers.
    # Public events receive the bounded retry_reason/error strings, never the
    # exception object or its request headers.
    retry_error: Exception | None = None
    #: A stable code carried by the failing exception (``AssistantError``,
    #: ``RuntimePreparationUncertain``); the loop prefers it to ``LLM_ERROR``.
    error_code: str | None = None
    error_details: dict = field(default_factory=dict)
    error: str | None = None
    duration: float = 0.0
    #: The reply stopped at the provider's output limit and was kept, marked
    #: (``finish_reason`` stays ``stop``): shown as the answer, but partial.
    truncated: bool = False
    input_anchor: InputTokenAnchor | None = None
    # Select the history that actually reached a Responses provider.
    portable_fallback: bool = False
    interrupted: bool = False  # The transport failed after safely retractable output.
