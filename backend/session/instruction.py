"""Instruction files: long-term memory via AGENTS.md / CLAUDE.md / CONTEXT.md.

Explicit deployment policy contributes to the system prompt. A file read
can also supply rules from ancestors of that file in the bound workspace.
"""
import os
from dataclasses import dataclass, field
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


@dataclass
class _ReadInstructions:
    files: object
    claimed: set[str] = field(default_factory=set)
    candidates: dict[tuple[str, str], tuple[str, ...]] = field(default_factory=dict)


def _read_state(ctx, files):
    # Keyed by the space the file system runs on, so the read's probe (on the
    # sandbox client) and the read (on its narrow ``ctx.files``) share it. Keep
    # the space alive while its identity is part of this message's key.
    from agent.execution_space import space_of
    space = space_of(files)
    return ctx.step_state(("read.instructions", id(space)), lambda: _ReadInstructions(space))


def remember_instruction_paths(ctx, files, source, canonical_source, candidates):
    root, document = PurePosixPath(ctx.workdir), PurePosixPath(canonical_source)
    allowed = {directory / name for directory in document.parents if directory.is_relative_to(root)
               for name in INSTRUCTION_FILES} if root.is_absolute() else set()
    listed = candidates if isinstance(candidates, (list, tuple)) else ()
    _read_state(ctx, files).candidates[(ctx.part_id, source)] = tuple(
        path for path in listed if isinstance(path, str) and PurePosixPath(path) in allowed and PurePosixPath(path) != document)



async def instruction_resolve(filepath: str, ctx) -> list[dict]:
    """Read only implicit rules permitted in this call's actual workspace."""
    from agent.execution_space import PathTarget

    root, source = PurePosixPath(ctx.workdir), PurePosixPath(filepath)
    if not root.is_absolute() or root not in source.parents or ctx._authorize_tool is None:
        return []
    files = ctx.files
    state = _read_state(ctx, files)
    candidates = state.candidates.pop((ctx.part_id, filepath), None)
    scope = getattr(files, "load_read_instructions", None)
    if candidates is None and scope and ctx.run_fence:
        # Fenced desktops accept candidates only from the original read's probe.
        return []
    if candidates is None:
        root_target, source_target = await files.resolve_paths([PathTarget(str(root)), PathTarget(str(source))])
        root, source = PurePosixPath(root_target.canonical_path), PurePosixPath(source_target.canonical_path)
        if root not in source.parents:
            return []
        candidates = []
        for directory in source.parents:
            try:
                entries = {item["name"] for item in await files.list_files(str(directory)) if not item.get("is_dir")}
            except (OSError, ValueError, KeyError):
                entries = set()
            candidates.extend(str(directory / name) for name in INSTRUCTION_FILES if name in entries)
            if directory == root:
                break
    candidates = [path for path in candidates if path != str(source) and path not in state.claimed]
    if not candidates:
        return []

    async def load():
        available = {}
        for path in candidates:
            try:
                target, = await files.resolve_paths([PathTarget(path, allow_missing=True)])
                if target.canonical_path != path:
                    continue
                if await ctx._authorize_tool("read", {"file_path": path}, check_only=True) is not None:
                    continue
                content = await files.read_file_if_exists(path)
                if content:
                    available[path] = content
            except (OSError, ValueError, KeyError):
                continue
        return available

    available = await scope(ctx, candidates, load) if scope else await load()
    results = [{"filepath": path, "content": content} for path, content in available.items() if path not in state.claimed]
    state.claimed.update(available)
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
