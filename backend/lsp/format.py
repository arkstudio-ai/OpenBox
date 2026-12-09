"""Auto-format files in the sandbox using detected formatters.

After edit/write operations, this module attempts to run the project's
configured formatter (prettier, black, gofmt, etc.) on the modified file.
"""
import os
import shlex
import time
import weakref

from agent.execution_space import space_of
from core.log import create_logger

log = create_logger("lsp.format")

#: Exit status of a shell command whose program is not installed.
COMMAND_NOT_FOUND = 127


class ProgramPresence:
    """Whether an execution space has a program, remembered per space for ``ttl`` seconds.

    Each edit used to ask ``which`` for every formatter of the file's type, a
    sandbox round trip apiece. Keyed by the space behind the call's runner
    (``space_of``), so every call on one space shares the answer; a program
    installed or removed meanwhile is seen once the entry expires.
    """

    def __init__(self, ttl: float = 600.0, clock=time.monotonic) -> None:
        self.ttl = ttl
        self.clock = clock
        self._spaces: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()

    def get(self, runner, program: str) -> bool | None:
        try:
            entry = self._spaces.get(space_of(runner), {}).get(program)
        except TypeError:  # A space that cannot be weakly referenced is not remembered.
            return None
        if entry is None or self.clock() - entry[1] > self.ttl:
            return None
        return entry[0]

    def set(self, runner, program: str, present: bool) -> None:
        try:
            self._spaces.setdefault(space_of(runner), {})[program] = (present, self.clock())
        except TypeError:
            pass


#: Formatters, and the linters diagnostics found missing.
PROGRAMS = ProgramPresence()

# File extension -> list of formatter commands (tried in order, first available wins)
FORMATTERS: dict[str, list[list[str]]] = {
    ".py":   [["black", "--quiet", "{file}"], ["autopep8", "--in-place", "{file}"]],
    ".js":   [["prettier", "--write", "{file}"], ["biome", "format", "--write", "{file}"]],
    ".ts":   [["prettier", "--write", "{file}"], ["biome", "format", "--write", "{file}"]],
    ".tsx":  [["prettier", "--write", "{file}"]],
    ".jsx":  [["prettier", "--write", "{file}"]],
    ".json": [["prettier", "--write", "{file}"]],
    ".css":  [["prettier", "--write", "{file}"]],
    ".scss": [["prettier", "--write", "{file}"]],
    ".html": [["prettier", "--write", "{file}"]],
    ".vue":  [["prettier", "--write", "{file}"]],
    ".svelte": [["prettier", "--write", "{file}"]],
    ".go":   [["gofmt", "-w", "{file}"]],
    ".rs":   [["rustfmt", "{file}"]],
    ".yaml": [["prettier", "--write", "{file}"]],
    ".yml":  [["prettier", "--write", "{file}"]],
    ".md":   [["prettier", "--write", "{file}"]],
    ".rb":   [["rubocop", "-A", "--fail-level", "fatal", "{file}"]],
    ".java": [["google-java-format", "-i", "{file}"]],
    ".kt":   [["ktlint", "-F", "{file}"]],
    ".swift": [["swiftformat", "{file}"]],
    ".c":    [["clang-format", "-i", "{file}"]],
    ".cpp":  [["clang-format", "-i", "{file}"]],
    ".h":    [["clang-format", "-i", "{file}"]],
}


async def auto_format(sandbox, file_path: str) -> str | None:
    """Format a file in-place inside the sandbox.

    Tries formatters in order for the file's extension.
    Returns the formatter name used, or None if none available.
    """
    _, ext = os.path.splitext(file_path)
    candidates = FORMATTERS.get(ext.lower(), [])
    if not candidates:
        return None

    for cmd_template in candidates:
        # Substitute per argument and quote for the sandbox shell: the path
        # comes from the model and may hold spaces or shell metacharacters.
        cmd = [file_path if c == "{file}" else c for c in cmd_template]
        formatter_name = cmd[0]

        # Check if formatter is installed
        installed = PROGRAMS.get(sandbox, formatter_name)
        if installed is None:
            check = await sandbox.execute(f"which {shlex.quote(formatter_name)} 2>/dev/null", timeout=5)
            installed = check.exit_code == 0
            PROGRAMS.set(sandbox, formatter_name, installed)
        if not installed:
            continue

        # Run formatter
        result = await sandbox.execute(shlex.join(cmd), timeout=30)
        if result.exit_code == 0:
            log.debug(f"Formatted {file_path} with {formatter_name}")
            return formatter_name
        else:
            if result.exit_code == COMMAND_NOT_FOUND:
                PROGRAMS.set(sandbox, formatter_name, False)  # Removed since it was checked.
            stderr = getattr(result, "stderr", "") or ""
            log.debug(f"{formatter_name} failed on {file_path}: {stderr[:200]}")

    return None
