"""Invocation policy at the SKILL.md and catalogue boundaries."""
from collections.abc import Mapping

import yaml

from core.markdown import parse_frontmatter

_TRUE = {"true", "yes", "on", "1"}
_FALSE = {"false", "no", "off", "0"}


def _boolean(value: object) -> bool:
    spelling = str(value).strip().lower()
    if spelling in _TRUE:
        return True
    if spelling in _FALSE:
        return False
    raise ValueError("Invalid Skill invocation flag")


def frontmatter_policy(metadata: Mapping) -> dict[str, bool]:
    """Only the two exact manifest keys affect invocation. Invalid flags close both surfaces."""
    try:
        return {
            "model_invocable": not _boolean(metadata.get("disable-model-invocation", False)),
            "user_invocable": _boolean(metadata.get("user-invocable", True)),
        }
    except ValueError:
        return {"model_invocable": False, "user_invocable": False}


def catalogue_policy(row: Mapping) -> dict[str, bool]:
    """Read current directory fields or the full manifest supplied by older desktop endpoints."""
    policy = frontmatter_policy(row)
    content = row.get("content")
    if (isinstance(content, str) and content.lstrip().startswith("---")
            and ("disable-model-invocation" in content or "user-invocable" in content)):
        try:
            metadata, _ = parse_frontmatter(content)
            manifest = frontmatter_policy(metadata)
        except (ValueError, TypeError, AttributeError, yaml.YAMLError):
            return {"model_invocable": False, "user_invocable": False}
        policy = {key: allowed and manifest[key] for key, allowed in policy.items()}
    try:
        flags = {key: _boolean(row.get(key, True)) for key in policy}
        return {key: allowed and flags[key] for key, allowed in policy.items()}
    except ValueError:
        return {"model_invocable": False, "user_invocable": False}
