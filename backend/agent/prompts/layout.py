"""Where a run's state fragments go in the request (B6, switch ``stable_prompt_prefix``).

docs/KERNEL_DSH_COMPARISON_20261128.md sections 4 and 21, B6. The loop adds
fragments to the system prompt that describe the state of this run, not the
session: the guided-production turn instruction, the review-repair and
task-recovery modes (they come and go between steps of one turn, with the
tool results), the resume-after-pause control, the assistant's report_only
and briefing modes and the sandbox availability notice. The system prompt is
one message at the head of every request, so any change in it also stops the
provider from reusing its cache for the whole history after it.

With the switch on these fragments leave the system prompt and travel in one
platform-context message at the end of the request, after the history. It is
rebuilt for every request and never persisted, like the memory recall: the
system prompt and every message before it stay byte-identical from step to
step, and only that last message changes. Tool narrowing for these modes is
enforced in code and does not depend on where the text sits.

With the switch off ``place_step_fragments`` returns the parts in the order
the loop appends them today, so the request is byte-identical.

Memory recall is not a step fragment: it stays an ephemeral prefix of the
newest user message (section 9.1).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Sequence

STEP_CONTEXT_OPEN = "<platform_context>"
STEP_CONTEXT_CLOSE = "</platform_context>"
STEP_CONTEXT_HEADER = (
    "Instructions from the platform for this step, not from the user. They describe the current state of this "
    "run and apply together with the system prompt."
)


@dataclass(frozen=True, slots=True)
class PromptLayout:
    """The system prompt parts and the trailing platform-context text ("" when there is none)."""

    system: list[str] = field(default_factory=list)
    step_context: str = ""


def stable_prefix_enabled(workspace_id: str | None) -> bool:
    """The ``stable_prompt_prefix`` switch; a config without agent_tuning keeps it off."""
    from core.config import agent_tuning_enabled
    try:
        return agent_tuning_enabled("stable_prompt_prefix", workspace_id or None)
    except AttributeError:
        return False


def render_step_context(fragments: Iterable[str]) -> str:
    """One platform-context block for the non-empty ``fragments``; "" when there are none."""
    kept = [fragment.strip() for fragment in fragments if fragment and fragment.strip()]
    if not kept:
        return ""
    return "\n".join([STEP_CONTEXT_OPEN, STEP_CONTEXT_HEADER, "", "\n\n".join(kept), STEP_CONTEXT_CLOSE])


def place_step_fragments(
    system: Sequence[str],
    step_fragments: Sequence[str],
    tail: Sequence[str] = (),
    *,
    workspace_id: str | None = None,
    enabled: bool | None = None,
) -> PromptLayout:
    """Lay out ``system`` (stable parts), the run's ``step_fragments`` and the ``tail`` parts.

    ``tail`` is what the loop appends after the fragments today (the tool
    visibility fragment, then the structured-output instruction); it stays
    last in the system prompt, where the native tool search path rewrites
    the visibility fragment in place. ``enabled`` overrides the switch.
    """
    on = stable_prefix_enabled(workspace_id) if enabled is None else enabled
    if not on:
        return PromptLayout([*system, *step_fragments, *tail])
    return PromptLayout([*system, *tail], render_step_context(step_fragments))


def with_step_context(messages: list[dict], step_context: str) -> list[dict]:
    """``messages`` with the platform-context message last; unchanged when there is none.

    A user-role message, as the loop's other per-request notices
    (MAX_STEPS_PROMPT, the runtime reminders): a system message in the
    middle of the history is not portable across providers (section 4).
    Nothing is added to a request without a user message.
    """
    if not step_context or not any(message.get("role") == "user" for message in messages):
        return messages
    return [*messages, {"role": "user", "content": step_context}]
