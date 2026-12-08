"""One step's capability discovery state (``ToolContext.exposure``)."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True, eq=False)
class StepExposure:
    """What the discovery tools read and count in one step.

    The step's ``StepCatalogue`` builds and holds it (agent/tools/step_catalogue.py);
    capability_search, skill_search, mcp_find_tool and provider-native Tool
    Search read the catalogue and count against the step's budgets here. A
    context copied for an isolated call works on a ``fork`` that ``merge``
    returns to the step's at the call's result cursor.
    """

    # The eligible catalogue (agent.tools.exposure.EligibleCatalog), already
    # past the agent allowlist and whole-tool permission filter, and the ids
    # a search may reveal from it. Only the reviewed capability_search
    # implementation invokes ``commit_reveal``; ordinary ToolResult metadata is
    # never interpreted as a capability grant.
    catalog: Any = None
    discovery_ids: frozenset[str] | None = None
    commit_reveal: Any = None
    # Resolves a previously deferred directory only inside a real discovery
    # call. It may update discovery, never this response's executable tools.
    activate_catalog: Any = None
    search_calls: int = 0
    revealed_ids: set[str] = field(default_factory=set)
    result_chars: int = 0
    # Request-scoped hard limits copied from ToolExposureConfig, so one step
    # observes one immutable budget snapshot across config reloads.
    max_search_calls: int = 2
    max_reveals: int = 5
    max_result_chars: int = 2_000
    # Provider-native discovery is populated only after endpoint/model/account
    # binding and catalogue gates pass. The portable slot remains resident in
    # the logical catalogue but is removed from the native provider wire.
    native_plan: Any = None
    native_portable_tools: Any = None
    native_portable_system: Any = None
    native_binding: Any = None
    native_capability_key: Any = None
    native_record_capability: Any = None
    native_reveal_ttl_seconds: int = 1_800
    native_max_persisted_reveals: int = 8
    # A fork's counts and reveals when it was taken; None on the step's own.
    _forked_at: tuple[int, int, frozenset[str]] | None = field(default=None, repr=False)

    def fork(self) -> StepExposure:
        """A copy for an isolated call: its own reveals, the step's catalogue, callbacks and limits."""
        child = copy.copy(self)
        child.revealed_ids = set(self.revealed_ids)
        child._forked_at = (self.search_calls, self.result_chars, frozenset(self.revealed_ids))
        return child

    def merge(self, child: StepExposure) -> None:
        """Add what ``child`` (a ``fork`` of this) searched and revealed since it was taken."""
        if child is self or child._forked_at is None:
            return
        search_calls, result_chars, revealed = child._forked_at
        self.search_calls += max(0, child.search_calls - search_calls)
        self.result_chars += max(0, child.result_chars - result_chars)
        self.revealed_ids.update(child.revealed_ids.difference(revealed))
