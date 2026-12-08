"""One override rule for Skills that share a name (B5).

docs/KERNEL_DSH_COMPARISON_20261128.md section 7 found three rules: the scoped
registry let the backend's built-in copy win (by giving the built-in roots a
project scope and, without a project, by the provider id sorting before
``personal-user-library``); docs/SKILL_PROVIDER_LIFECYCLE.md described four
providers in which the built-ins rank last; the Skill page in the app lets the
container copy win. Section 7 also asks that built-in names stay reserved, so
a package installed from the store or a URL cannot replace platform
instructions. This rule keeps what the agent already did in production and
states it once:

1. ``platform``: Skills shipped with the backend checkout (``host-builtin``).
   Their names are reserved: no other copy replaces them.
2. ``project``: a provider whose rows belong to one project. None of the
   standard providers does since the host scan of the session's workdir was
   removed (that directory lives in the sandbox, not on the backend host).
3. ``user``: the user's own Skills, the personal library (``personal-user-library``)
   before the plain container listing (``wuying-scoped``) it relabels.
4. ``global``: host-wide operator directories (``host-global``,
   ``~/.config/openbox/skills``).

Inside a layer the more specific scope wins, then the lower provider rank, the
provider id and the candidate's stable id, so the choice is deterministic.
"""
from __future__ import annotations

from typing import Any, Literal, Mapping, Sequence

Layer = Literal["platform", "project", "user", "global"]

LAYER_ORDER: Mapping[str, int] = {"platform": 0, "project": 1, "user": 2, "global": 3}

#: Specificity (``skill.registry._scope_specificity``) to layer, for a provider
#: that does not state its own layer.
_SPECIFICITY_LAYER: Mapping[int, Layer] = {3: "project", 2: "project", 1: "user", 0: "global"}


def provider_layer(provider: Any, specificity: int) -> Layer:
    """The provider's stated layer, else the one its candidate's scope implies."""
    layer = getattr(provider, "layer", None)
    if layer in LAYER_ORDER:
        return layer  # type: ignore[return-value]
    return _SPECIFICITY_LAYER.get(specificity, "global")


def selection_key(
    *,
    layer: str,
    specificity: int,
    rank: int,
    provider_id: str,
    stable_id: str,
) -> tuple:
    """Sort key of one contender; the lowest key wins."""
    return (LAYER_ORDER[layer], -specificity, rank, provider_id, stable_id)


def shadow_reason(*, winner_layer: str, loser_layer: str, same_scope: bool) -> str:
    """Why a contender lost, for the conflict diagnostic."""
    if winner_layer != loser_layer:
        return "reserved built-in name" if winner_layer == "platform" else "higher layer"
    return "rank/provider-id" if same_scope else "nearer scope"


def merge_listing(
    container: Sequence[Mapping[str, Any]],
    host: Sequence[Any],
) -> list[dict]:
    """The app's Skill page listing (``api/metadata.py``) under the same rule.

    ``container`` are the sandbox rows, ``host`` the backend host Skills
    (``skill.skill.list_skills``; ``source`` "project" for the checkout's
    built-ins, "global" for operator directories). A built-in replaces the
    container row of the same name, in its place, and the replaced package is
    marked ``shadowed_by: "builtin"`` on a row of its own so the user still
    sees and can remove it. Operator (global) copies only fill absent names.
    """
    merged = [dict(row) for row in container]
    positions = {row.get("name"): index for index, row in enumerate(merged) if row.get("name")}
    shadowed: list[dict] = []
    for skill in host:
        name = getattr(skill, "name", None)
        entry = {"name": name, "description": getattr(skill, "description", ""),
                 "source": getattr(skill, "source", ""),
                 "model_invocable": getattr(skill, "model_invocable", True),
                 "user_invocable": getattr(skill, "user_invocable", True)}
        position = positions.get(name)
        if position is None:
            positions[name] = len(merged)
            merged.append(entry)
            continue
        if entry["source"] == "project" and merged[position].get("source") != "project":
            shadowed.append({**merged[position], "shadowed_by": "builtin"})
            merged[position] = entry
    return merged + shadowed
