"""The file and process interfaces a tool executes through (docs/KERNEL_DSH_COMPARISON_20261128.md section 8).

A tool reads and writes files through ``ctx.files`` and runs commands through
``ctx.processes`` instead of reaching into the sandbox client. Both protocols
describe the operations the sandbox client (``sandbox/client.py``) already
offers over the shipped Action Server routes, with the same names, arguments
and results, so the client conforms as it is and no wire protocol changes.

Which objects a call gets is decided by the registered execution space
(``KernelExtensions.set_execution_space``); with none registered both are the
call's ``ctx.sandbox``, which is what every tool used before. The kernel never
imports the sandbox package: the value types a caller builds (``PathTarget``)
live here, and the results are described structurally.

The resource fence around sandbox requests (``sandbox.resource_operation``)
belongs to the client's transport, not to these interfaces: another
implementation brings its own.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, AsyncIterator, Protocol, runtime_checkable


@dataclass(frozen=True)
class PathTarget:
    """One path to resolve to its canonical form; the fields ``sandbox.client.PathResolveTarget`` has."""

    path: str
    allow_missing: bool = False
    allow_scoped_skills: bool = False


@runtime_checkable
class ResolvedPath(Protocol):
    canonical_path: str
    workspace_relative: str | None


@runtime_checkable
class CommandResult(Protocol):
    """A finished command (``sandbox.client.ExecuteResult``)."""

    exit_code: int
    stdout: str
    stderr: str


@runtime_checkable
class OutputChunk(Protocol):
    """Streamed output: ``type`` is ``stdout``, ``stderr`` or ``system``."""

    type: str
    content: str


@runtime_checkable
class IdleNotification(Protocol):
    """The command produced no output for ``idle_seconds``."""

    idle_seconds: int
    total_seconds: int
    pid: int


@runtime_checkable
class FileSystem(Protocol):
    """Files of the execution space, addressed by absolute path."""

    async def read_file(self, path: str, offset: int = 0, limit: int = 2000) -> str:
        """The lines from ``offset``, at most ``limit``, numbered as the read tool shows them."""

    async def read_file_if_exists(self, path: str, offset: int = 0, limit: int = 2000) -> str | None:
        """Like ``read_file``; None when the path does not exist."""

    async def write_file(self, path: str, content: str) -> None: ...

    async def list_files(self, path: str = "/workspace") -> list[dict]: ...

    async def glob(self, pattern: str, path: str = "/workspace", *, include_sensitive: bool = False) -> list[str]: ...

    async def grep(self, pattern: str, path: str = "/workspace", file_type: str | None = None,
                   max_results: int = 100, *, include_sensitive: bool = False) -> str: ...

    async def resolve_paths(self, targets: list[PathTarget]) -> list[ResolvedPath]:
        """Canonical paths, in the order of ``targets``; a read-only probe."""


@runtime_checkable
class ProcessRunner(Protocol):
    """Commands of the execution space."""

    async def execute(self, command: str, timeout: int = 120, workdir: str = "/workspace") -> CommandResult: ...

    def execute_stream(self, command: str, timeout: int = 120, idle_timeout: int = 60,
                       workdir: str = "/workspace") -> AsyncIterator[OutputChunk | IdleNotification | int]:
        """Output chunks and idle notifications, then the exit status (an int)."""

    async def kill_command(self, pid: int) -> None: ...


class ExecutionSpace(Protocol):
    """Chooses the file system and the process runner of one tool call."""

    name: str

    def files(self, ctx) -> FileSystem | None: ...

    def processes(self, ctx) -> ProcessRunner | None: ...


def files_of(ctx) -> Any:
    """The call's file system: the registered execution space's, else ``ctx.sandbox``."""
    from agent.extensions import extensions
    space = extensions().execution_space
    return space.files(ctx) if space is not None else getattr(ctx, "sandbox", None)


def processes_of(ctx) -> Any:
    """The call's process runner: the registered execution space's, else ``ctx.sandbox``."""
    from agent.extensions import extensions
    space = extensions().execution_space
    return space.processes(ctx) if space is not None else getattr(ctx, "sandbox", None)
