"""What a call's permission rules match, declared by its tool (docs/kernel-refactor/tool-pipeline.md).

The permission policy (``agent.tools.permission``) reads the declaration of
the called tool instead of branching on tool ids. A tool without one is
matched as a whole: every rule for it is compared with the subject ``*``. A
rule written per target (``read`` ``**.env**`` ask) never fires on ``*``, so a
tool whose parameters name a path must declare its subjects; ``ToolInfo``
refuses to be built otherwise (``require_declared``).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

if TYPE_CHECKING:
    from agent.execution_space import PathTarget

#: Argument names the permission code treats as paths.
PATH_ARGUMENTS = frozenset({"file_path", "path"})


def _flatten(variants: list[list[str]], args: dict) -> list[str]:
    return [form for forms in variants for form in forms]


@dataclass(frozen=True)
class PermissionSubjects:
    """The subjects of one tool's permission rules.

    ``targets(args, workdir)`` names what the call acts on, as sent; a rule's
    pattern is matched against each. They are checked under ``permission``
    (the tool id when None: the editing tools share ``edit``, the search
    tools ``read``). ``selector`` names an argument checked under the tool's
    own id besides, before the targets (the search expression of grep and
    glob). ``paths(args, ctx)`` are the files the call touches; when the call
    has an execution space they are resolved there before approval, and
    ``resolved(variants, args)`` turns each path's canonical forms (absolute,
    workspace- and workdir-relative, in that order) into further targets, so a
    symlink cannot hide a target from the rules.
    """

    targets: Callable[[dict, str], list[str]]
    permission: str | None = None
    selector: str | None = None
    paths: Callable[[dict, Any], list[PathTarget]] | None = None
    resolved: Callable[[list[list[str]], dict], list[str]] = _flatten

    def whole_tool(self, tool_id: str) -> str:
        """The permission whose rule for "*" allows or denies the tool as a whole: the first one checked."""
        return tool_id if self.selector is not None else self.permission or tool_id

    def checks(self, tool_id: str, args: dict, targets: list[str]) -> list[tuple[str, list[str]]]:
        """Each permission plane that must approve the call, with its subjects."""
        checks = [(self.permission or tool_id, targets)]
        if self.selector is not None:
            checks.insert(0, (tool_id, [str(args.get(self.selector) or "")]))
        return checks


def require_declared(tool_id: str, parameters: Any, subjects: PermissionSubjects | None) -> None:
    """Refuse a tool whose parameters name a path but which declares no permission subjects.

    Arguments a ``DelegatedToolArguments`` model carries are authorized as its
    delegated target (an MCP tool's), not as paths of this tool.
    """
    if subjects is not None:
        return
    from tool.framework.tool import DelegatedToolArguments
    if isinstance(parameters, type) and issubclass(parameters, DelegatedToolArguments):
        return
    named = PATH_ARGUMENTS.intersection(getattr(parameters, "model_fields", None) or ())
    if named:
        raise ValueError(f"Tool {tool_id!r} takes {', '.join(sorted(named))} but declares no permission_subjects; "
                         "its per-path permission rules would never apply")


def file_path_subjects(*, permission: str | None = None, allow_missing: bool = False,
                       allow_scoped_skills: bool = False) -> PermissionSubjects:
    """A tool acting on the one file its ``file_path`` names, resolved in the execution space."""

    def paths(args: dict, ctx) -> list[PathTarget]:
        from agent.execution_space import PathTarget
        return [PathTarget(path=ctx.resolve_file_path(str(args.get("file_path") or "")),
                           allow_missing=allow_missing, allow_scoped_skills=allow_scoped_skills)]

    return PermissionSubjects(targets=lambda args, workdir: [args.get("file_path", "")],
                              permission=permission, paths=paths)


def search_root(args: dict, workdir: str) -> str:
    """The directory a search tool runs in: its ``path``, the session's workdir for the default."""
    path = str(args.get("path") or "/workspace")
    if path == "/workspace":
        path = str(workdir or "/workspace")
    return path.rstrip("/") or "/"


def search_paths(args: dict, ctx) -> list[PathTarget]:
    """The searched directory of grep and glob, resolved with the Skill directories it may read."""
    from agent.execution_space import PathTarget
    return [PathTarget(path=ctx.resolve_file_path(str(args.get("path") or "/workspace")), allow_scoped_skills=True)]


def join_permission_path(root: str, suffix: str) -> str:
    if not suffix:
        return root
    if root in {"", "."}:
        return suffix
    if root == "/":
        return f"/{suffix}"
    return f"{root.rstrip('/')}/{suffix}"
