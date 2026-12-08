"""Keep platform policy in the provider's system role and tool visibility at its tail."""
from collections.abc import Sequence


def step_system(system: Sequence[str], instructions: Sequence[str], tail: Sequence[str]) -> list[str]:
    """Only platform-authored instructions belong here. Free-form workflow data stays with the input."""
    return [*system, *(part for part in instructions if part.strip()), *tail]
