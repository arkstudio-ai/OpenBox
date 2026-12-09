"""Where a session's tools execute, and the file and process interfaces they execute through
(docs/KERNEL_DSH_COMPARISON_20261128.md section 8).

The registered ``ExecutionSpaceProvider`` (``KernelExtensions.set_execution_space``)
opens a session's execution space for a run, prepares it before the first
tool, transfers attachments into it and releases it when the session is
deleted; ``refusal`` reads why it is unavailable. The run keeps the opened
space as ``ctx.sandbox``. With no provider registered a run has no space.

A tool reads and writes files through ``ctx.files`` and runs commands through
``ctx.processes`` instead of reaching into the space. Both protocols
describe operations implemented by the sandbox client over the shipped Action
Server routes. Modification time and removal also belong to the file system,
so file tools never run a shell in a different namespace to inspect a file.
Which objects a call gets is the provider's ``files`` and ``processes``: narrow
adapters (``SpaceFiles``, ``SpaceProcesses``) that offer the protocol and
nothing else of the space. A check that must know where a call runs compares
``space_of`` the service, never the adapter. With no provider registered both
are the call's ``ctx.sandbox``.

The kernel never imports the sandbox package: the value types a caller builds
(``PathTarget``, ``SpaceRefusal``, ``AssetDeliveryError``) live here, and the
results are described structurally.

The resource fence around sandbox requests (``sandbox.resource_operation``)
belongs to the client's transport, not to these interfaces: another
implementation brings its own.
"""
from __future__ import annotations

import functools
import shlex
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, AsyncIterator, Mapping, Protocol, Sequence, runtime_checkable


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

    async def read_text(self, path: str) -> str:
        """The whole file as stored, for a tool that writes it back: no numbering, clipping or U+FFFD.

        Raises FileNotFoundError for a missing path and ValueError when the
        exact text cannot be returned (not a regular file, not UTF-8, too large).
        """

    async def write_file(self, path: str, content: str) -> None: ...

    async def modification_time(self, path: str, *, workdir: str = "/workspace") -> float | None:
        """Last modification in epoch seconds, or None if the path cannot be inspected."""

    async def remove_file(self, path: str) -> None:
        """Remove a file; an absent path is already removed."""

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
        """Output chunks and idle notices, then the exit status. Closing cancels the owned command."""

    async def kill_command(self, pid: int) -> None: ...


async def shell_modification_time(commands, path: str, *, workdir: str = "/workspace") -> float | None:
    """POSIX file metadata via the command transport shipped on existing desktops."""
    result = await commands.execute(f"stat -c %Y -- {shlex.quote(path)} 2>/dev/null", timeout=5, workdir=workdir)
    return float(result.stdout.strip()) if result.exit_code == 0 and result.stdout.strip() else None


async def shell_remove_file(commands, path: str) -> None:
    result = await commands.execute(f"rm -f -- {shlex.quote(path)}")
    if result.exit_code != 0:
        raise RuntimeError(result.stderr or "File deletion failed")


async def file_modification_time(files, path: str, *, workdir: str) -> float | None:
    method = getattr(files, "modification_time", None)
    if method is not None:
        return await method(path, workdir=workdir)
    return await shell_modification_time(files, path, workdir=workdir)


async def remove_file(files, path: str) -> None:
    method = getattr(files, "remove_file", None)
    if method is not None:
        await method(path)
    else:
        await shell_remove_file(files, path)


class SpaceFiles:
    """``FileSystem`` over one execution space, and nothing else of it.

    What a provider hands a tool as ``ctx.files``: the space's other
    operations stay out of reach, so the type is the guard. Each call passes
    through to the space as made. A space without its own modification time or
    removal gets them through its commands, as ``file_modification_time`` and
    ``remove_file`` do. ``space_of`` names the space for a check that must know
    which one a call runs on.
    """

    __slots__ = ("_space",)

    def __init__(self, space) -> None:
        self._space = space

    async def read_file(self, *args, **kwargs):
        return await self._space.read_file(*args, **kwargs)

    async def read_file_if_exists(self, *args, **kwargs):
        return await self._space.read_file_if_exists(*args, **kwargs)

    async def read_text(self, *args, **kwargs):
        return await self._space.read_text(*args, **kwargs)

    async def write_file(self, *args, **kwargs):
        return await self._space.write_file(*args, **kwargs)

    async def modification_time(self, *args, **kwargs):
        method = getattr(self._space, "modification_time", None)
        if method is None:
            return await shell_modification_time(self._space, *args, **kwargs)
        return await method(*args, **kwargs)

    async def remove_file(self, *args, **kwargs):
        method = getattr(self._space, "remove_file", None)
        if method is None:
            return await shell_remove_file(self._space, *args, **kwargs)
        return await method(*args, **kwargs)

    async def list_files(self, *args, **kwargs):
        return await self._space.list_files(*args, **kwargs)

    async def glob(self, *args, **kwargs):
        return await self._space.glob(*args, **kwargs)

    async def grep(self, *args, **kwargs):
        return await self._space.grep(*args, **kwargs)

    async def resolve_paths(self, *args, **kwargs):
        return await self._space.resolve_paths(*args, **kwargs)


class SpaceProcesses:
    """``ProcessRunner`` over one execution space, and nothing else of it (``ctx.processes``)."""

    __slots__ = ("_space",)

    def __init__(self, space) -> None:
        self._space = space

    async def execute(self, *args, **kwargs):
        return await self._space.execute(*args, **kwargs)

    def execute_stream(self, *args, **kwargs):
        # The space's own iterator: closing it cancels the command it owns.
        return self._space.execute_stream(*args, **kwargs)

    async def kill_command(self, *args, **kwargs):
        return await self._space.kill_command(*args, **kwargs)


def space_of(service):
    """The execution space a call's file system or process runner runs on.

    The space a ``SpaceFiles`` or ``SpaceProcesses`` wraps, else ``service``
    itself (None stays None). The checks that must know where a call runs
    compare this, never the adapter: a fence that admits only the run's own
    desktop, the unavailable sandbox a tool may not use, a cleanup that lists
    files in one namespace and deletes them with commands. Anything else (another
    space, an object of its own) is itself, so it is not mistaken for the space.
    """
    return service._space if isinstance(service, (SpaceFiles, SpaceProcesses)) else service


@dataclass(frozen=True, slots=True)
class SpaceRefusal:
    """Why a session's execution space cannot serve it now (``ExecutionSpaceProvider.refusal``).

    The run goes on as plain conversation: it records ``evidence``
    (``ctx.sandbox_error``, ``code`` and ``detail`` among it) and tells the
    model ``detail``. ``retryable`` False: it lasts until the person acts (a
    subscription), so an attachment waiting for it settles instead of retrying.
    """

    code: str
    detail: str
    evidence: Mapping[str, Any]
    retryable: bool


class AssetDeliveryError(RuntimeError):
    """Claimed input cannot run before its attachments are in the execution space.

    Raised by ``ExecutionSpaceProvider.transfer`` and by the Inbox's own
    checks; ``code`` is one the Inbox records (``agent.inbox``), and False
    ``retryable`` settles the input instead of trying again.
    """

    def __init__(self, *, expected_asset_ids, missing_asset_ids, code="delivery_failed", retryable=True):
        self.expected_asset_ids = tuple(expected_asset_ids)
        self.missing_asset_ids = tuple(missing_asset_ids)
        self.code = code
        self.retryable = retryable
        super().__init__("Attachment delivery incomplete")


class ExecutionSpaceProvider(Protocol):
    """Opens a session's execution space and chooses the file system and process runner of each call.

    The space ``open`` returns is the run's ``ctx.sandbox`` and is what
    ``prepare`` and ``finish`` receive. Optional ``kind(ctx) -> str``: what
    kind of space the call runs in when it has one, for spaces whose calls
    differ in kind (``execution_space_kind``).
    """

    name: str

    async def open(self, session_id: str, user_id: str, *, run=None) -> Any:
        """``session_id``'s space for ``user_id``; None when it has none.

        ``run`` is the Session a run opens it for: the space then checks up
        front what the run's tools will need, and leaves the session's
        directory to ``prepare``. Raises what ``refusal`` reads when the space
        is unavailable; anything else reaches the caller.
        """

    def refusal(self, error: BaseException) -> SpaceRefusal | None:
        """``error`` as the space being unavailable, else None. No I/O: it runs in exception handlers."""

    async def prepare(self, space, session_id: str) -> None:
        """Before a run's first tool that needs it: the session's working directory in ``space``."""

    async def finish(self, space) -> None:
        """The run that opened ``space`` completed its turn: what only that turn needed may be reclaimed."""

    async def transfer(self, session_id: str, user_id: str, asset_ids: Sequence[str], *,
                       expected_asset_ids: Sequence[str], delivery_id: str | None = None) -> None:
        """Put claimed input's attachments into the session's space, each once per origin.

        ``delivery_id`` is the Inbox item that carries them; without one the
        run's trigger message does. Raises ``AssetDeliveryError`` or what
        ``refusal`` reads when they cannot all land.
        """

    async def release(self, session_id: str, user_id: str) -> None:
        """The session is deleted: drop what this process holds for it in its space."""

    def files(self, ctx) -> FileSystem | None:
        """The call's file system: a narrow adapter (``SpaceFiles``) over the space, None without one."""

    def processes(self, ctx) -> ProcessRunner | None:
        """The call's process runner: a narrow adapter (``SpaceProcesses``) over the space, None without one."""


#: The kind of a call that has neither a file system nor a process runner.
NO_EXECUTION_SPACE = "none"


def execution_space_kind(ctx) -> str:
    """The kind of execution space a call runs in; an "always" approval is remembered for it.

    The registered space names it (its optional ``kind``, else its ``name``).
    With none registered the call runs in ``ctx.sandbox``, kind "sandbox".
    """
    if ctx is None or (files_of(ctx) is None and processes_of(ctx) is None):
        return NO_EXECUTION_SPACE
    from agent.extensions import extensions
    space = extensions().execution_space
    if space is None:
        return "sandbox"
    kind = getattr(space, "kind", None)
    return kind(ctx) if callable(kind) else space.name


def files_of(ctx) -> Any:
    """The selected file system; prepared calls keep the one used by permission policy."""
    active = _active_space.get()
    if active is not None and active[0] is ctx:
        return active[1].files
    from agent.extensions import extensions
    space = extensions().execution_space
    return space.files(ctx) if space is not None else getattr(ctx, "sandbox", None)


def processes_of(ctx) -> Any:
    """The selected process runner; kills and output belong to the same invocation."""
    active = _active_space.get()
    if active is not None and active[0] is ctx:
        return active[1].processes
    from agent.extensions import extensions
    space = extensions().execution_space
    return space.processes(ctx) if space is not None else getattr(ctx, "sandbox", None)


@dataclass(frozen=True, slots=True)
class BoundExecutionSpace:
    files: FileSystem | None
    processes: ProcessRunner | None


_active_space: ContextVar[tuple[Any, BoundExecutionSpace] | None] = ContextVar("tool_execution_space", default=None)


def bind_execution_space(ctx) -> BoundExecutionSpace:
    """Choose services once for this Part, before approval can suspend it."""
    from agent.extensions import extensions
    space = extensions().execution_space
    if space is None:
        return BoundExecutionSpace(ctx.sandbox, ctx.sandbox)
    return BoundExecutionSpace(space.files(ctx), space.processes(ctx))


@contextmanager
def using_execution_space(ctx, binding: BoundExecutionSpace | None = None):
    """A nested tool call can bind its own services without changing a sibling's choice."""
    active = _active_space.get()
    if binding is None and active is not None and active[0] is ctx:
        yield active[1]
        return
    binding = binding or bind_execution_space(ctx)
    token = _active_space.set((ctx, binding))
    try:
        yield binding
    finally:
        _active_space.reset(token)


@runtime_checkable
class DesktopInputPreparation(Protocol):
    """Physical desktops capture original resource controls and observations before user approval."""

    async def prepare_computer(self, ctx, args: dict, *, part_id: str): ...


@runtime_checkable
class DesktopRequestContext(Protocol):
    """A physical desktop binds each model request to its resource control and the observations it shows.

    Called inside the transaction that checkpoints the request; no remote I/O.
    ``images`` None: a runtime-only snapshot. None returned: nothing to bind.
    """

    async def capture_request_context_locked(self, db, session, *, images: list[dict] | None,
                                             run_fence) -> dict | None: ...


def request_context_capture(ctx, *, images: list[dict] | None, run_fence):
    """What the request checkpoint calls to bind ``ctx``'s execution space, or None when it binds nothing.

    A sandbox naming a physical desktop without the capture is refused, as
    ``DesktopInputPreparation`` is for input.
    """
    sandbox = ctx.sandbox
    if isinstance(sandbox, DesktopRequestContext):
        return functools.partial(sandbox.capture_request_context_locked, images=images, run_fence=run_fence)
    if isinstance(getattr(sandbox, "desktop_id", None), str) and sandbox.desktop_id:
        raise RuntimeError("Physical desktop lacks model request context capture")
    return None


@runtime_checkable
class PermissionPathProbe(Protocol):
    """File system whose permission probe has a separate resource/observation boundary."""

    async def resolve_permission_paths(self, ctx, tool_id: str, args: dict, targets: list[PathTarget]
                                       ) -> list[ResolvedPath]: ...


async def resolve_permission_paths(ctx, tool_id: str, args: dict, targets: list[PathTarget]) -> list[ResolvedPath]:
    files = ctx.files
    if isinstance(files, PermissionPathProbe):
        resolved = await files.resolve_permission_paths(ctx, tool_id, args, targets)
    else:
        resolved = await files.resolve_paths(targets)
    if len(resolved) != len(targets) or any(not item.canonical_path.startswith("/") for item in resolved):
        raise RuntimeError("file system returned incomplete canonical targets")
    return resolved
