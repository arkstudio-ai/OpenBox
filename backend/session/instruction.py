"""Instruction files: long-term memory via AGENTS.md / CLAUDE.md / CONTEXT.md.

Explicit deployment policy contributes to the system prompt. A file read
can also supply rules from ancestors of that file in the bound workspace.
"""
import os
from pathlib import Path, PurePosixPath

import aiofiles

from core.log import create_logger

log = create_logger("instruction")

INSTRUCTION_FILES = ["AGENTS.md", "CLAUDE.md", "CONTEXT.md"]


async def instruction_system_with_config(config, *, discover_local: bool = True) -> list[str]:
    """Load instruction files using a pre-loaded config object."""
    paths: set[str] = set()
    results: list[str] = []

    # A server checkout and its operator's home are not the end user's remote
    # workspace. Explicit deployment policy remains applicable in either mode.
    if discover_local:
        cwd = Path.cwd()
        project_root = _find_project_root(cwd)
        for filename in INSTRUCTION_FILES:
            found = _find_up(filename, cwd, project_root)
            if found:
                paths.update(found)
                break
        config_home = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
        global_candidates = [
            os.path.join(config_home, "openbox", "AGENTS.md"),
            os.path.join(config_home, "openagent", "AGENTS.md"),
            os.path.expanduser("~/.claude/CLAUDE.md"),
        ]
        for p in global_candidates:
            if os.path.isfile(p) and p not in paths:
                paths.add(p)
                break

    if config and config.instructions:
        for instruction in config.instructions:
            if instruction.startswith("http://") or instruction.startswith("https://"):
                content = await _fetch_url(instruction)
                if content:
                    results.append(f"Instructions from: {instruction}\n{content}")
                continue

            expanded = os.path.expanduser(instruction)
            if "*" in expanded or "?" in expanded:
                import glob
                for match in glob.glob(expanded, recursive=True):
                    if os.path.isfile(match):
                        paths.add(match)
            elif os.path.isfile(expanded):
                paths.add(expanded)

    for p in sorted(paths):
        content = await _read_file(p)
        if content:
            results.append(f"Instructions from: {p}\n{content}")

    return results


async def instruction_resolve(filepath: str, ctx) -> list[dict]:
    """Collect visible ancestor instructions from the same workspace as the read."""
    from agent.execution_space import PathTarget

    root, source = PurePosixPath(ctx.workdir), PurePosixPath(filepath)
    if not root.is_absolute() or not source.is_relative_to(root):
        return []
    files = ctx.files
    root_target, source_target = await files.resolve_paths([PathTarget(str(root)), PathTarget(str(source))])
    root, source = PurePosixPath(root_target.canonical_path), PurePosixPath(source_target.canonical_path)
    if root not in source.parents:
        return []

    scope = (id(files), ctx.message_id)
    # Hold the backend while its identity is a key. A sibling can bind another
    # namespace that uses exactly the same absolute paths.
    _, claimed = ctx._instruction_claims.setdefault(scope, (files, set()))
    available = {}
    for directory in source.parents:
        entries = {item["name"] for item in await files.list_files(str(directory)) if not item.get("is_dir")}
        candidates = [str(directory / name) for name in INSTRUCTION_FILES
                      if name in entries and directory / name != source and str(directory / name) not in claimed]
        if candidates:
            resolved = await files.resolve_paths([PathTarget(path, allow_missing=True) for path in candidates])
            for path, target in zip(candidates, resolved, strict=True):
                # Only a rule at its own canonical location can add implicit context.
                if target.canonical_path != path:
                    continue
                authorize = ctx._authorize_tool
                if authorize and await authorize("read", {"file_path": path}) is not None:
                    continue
                content = await files.read_file_if_exists(path)
                if content:
                    available[path] = content
        if directory == root:
            break
    # Commit atomically after all I/O. Failed or parallel reads cannot consume
    # a rule that was never delivered, or attach the same rule to two results.
    results = [{"filepath": path, "content": content} for path, content in available.items() if path not in claimed]
    claimed.update(available)
    return results


# ─── Private helpers ───

def _find_project_root(start: Path) -> Path:
    """Find the project root (git root or cwd)."""
    current = start
    while current != current.parent:
        if (current / ".git").exists():
            return current
        current = current.parent
    return start


def _find_up(filename: str, start: Path, root: Path) -> list[str]:
    """Search for a file from start directory up to root."""
    results = []
    current = start
    while True:
        candidate = current / filename
        if candidate.is_file():
            results.append(str(candidate))
        if current == root or current == current.parent:
            break
        current = current.parent
    return results


async def _read_file(path: str) -> str | None:
    """Read a file asynchronously."""
    try:
        async with aiofiles.open(path, "r", encoding="utf-8") as f:
            return await f.read()
    except Exception as e:
        log.warning(f"Failed to read instruction file {path}: {e}")
        return None


async def _fetch_url(url: str) -> str | None:
    """Fetch content from a URL with timeout."""
    try:
        import httpx
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            return resp.text
    except Exception as e:
        log.warning(f"Failed to fetch instruction URL {url}: {e}")
        return None
