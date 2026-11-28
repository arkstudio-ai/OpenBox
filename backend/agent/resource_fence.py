"""The control generation an external effect ran under, as the effect ledger stores it.

A plain value: which resource, which control epoch, and who held control
(an automation run or a human). The assistant's resource control
(``assistant/resource_control.py``) issues and validates fences and re-exports
this type; the kernel's effect ledger only records one with an effect and
hands it back. Moved here unchanged so the ledger no longer imports the
assistant (docs/kernel-refactor/assistant-outcomes.md).
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class ResourceFence:
    resource_id: str
    epoch: int
    owner_kind: str
    owner_id: str

    def __post_init__(self):
        if (not isinstance(self.resource_id, str) or not 1 <= len(self.resource_id) <= 64
                or type(self.epoch) is not int or self.epoch < 1
                or self.owner_kind not in {"automation", "human"}
                or not isinstance(self.owner_id, str) or not 1 <= len(self.owner_id) <= 64):
            raise ValueError("Invalid resource control fence")
