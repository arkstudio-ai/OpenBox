"""HTTP client for communicating with the Action Server inside a sandbox container."""
import asyncio
import base64
import copy
import contextvars
import hashlib
import json
import os
import re
import secrets
import shlex
import socket
import time
from dataclasses import dataclass
from contextlib import asynccontextmanager, contextmanager
from typing import AsyncIterator, Awaitable, Callable, Literal
from urllib.parse import quote

import httpx

from agent.execution_space import shell_modification_time, shell_remove_file
from core.timing import span
from core.log import create_logger

log = create_logger("sandbox.client")

#: Backstop for an MCP tool call, in seconds.
#: Deliberately well above the container's own per-server timeout (60s by
#: default) so that the container decides when a server has taken too long and
#: can say so. An outer budget equal to the inner one just races it and
#: replaces a useful message with a timeout.
MCP_CALL_TIMEOUT_SECONDS = 180.0
CATALOGUE_CACHE_TTL_SECONDS = 2.0
USER_SCOPE_HEADER = "X-OpenBox-User-Scope"
_USER_SCOPE_PATTERN = re.compile(r"u-[0-9a-f]{20}")


@dataclass(frozen=True)
class PathResolveTarget:
    path: str
    allow_missing: bool = False
    allow_scoped_skills: bool = False


@dataclass(frozen=True)
class ResolvedPath:
    canonical_path: str
    workspace_relative: str | None = None
    instruction_paths: tuple[str, ...] = ()


def mcp_path_segment(name: str) -> str:
    """One MCP server or tool name as a single Action Server URL path segment.

    Remote MCP servers choose their own tool names. Spliced in raw, a tool
    name made of dot segments and slashes addressed another Action Server
    endpoint (``/dev-browser/stop``). The routes cannot carry ``/`` inside a
    name, and the HTTP client resolves dot segments before sending.
    """
    if not name or "/" in name or name in {".", ".."}:
        raise ValueError(f"MCP name {name[:80]!r} cannot be sent to the sandbox")
    return quote(name, safe="")


def user_scope_for(user_id: str) -> str:
    """Derive the opaque tenant namespace required by hardened action servers."""
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("A non-empty user id is required for sandbox scope")
    return f"u-{hashlib.sha256(user_id.encode('utf-8')).hexdigest()[:20]}"


# Older long-lived WUYING desktops expose the generic file/execute API and the
# existing Skill install routes, but not the newer dedicated create/export
# endpoints. This self-contained helper is sent only when that endpoint is
# absent. It creates a deterministic, symlink-free snapshot on the desktop;
# no user content is interpolated into the command itself.
_LEGACY_SKILL_EXPORT_SCRIPT = r'''
import json
import os
import re
import secrets
import stat
import sys
import zipfile
from pathlib import Path, PurePosixPath

ROOT = Path("/data/skills")
EXPORTS = Path("/workspace/exports")
MAX_FILES = 1000
MAX_BYTES = 50 * 1024 * 1024
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".cache"}
SECRET_NAMES = {"credentials", "credentials.json", "id_dsa", "id_ecdsa", "id_ed25519", "id_rsa", "password", "passwords", "secret", "secrets", "token", "tokens"}
SECRET_DIRS = {"credentials", "keys", "private-keys", "secrets"}
SECRET_SUFFIXES = (".jks", ".key", ".keystore", ".p12", ".pem", ".pfx", ".secret")
SECRET_STEMS = {"access-key", "api-key", "api_key", "apikey", "credential", "credentials", "password", "passwords", "private-key", "secret", "secrets", "service-account", "token", "tokens"}

def secret_path(path):
    parts = PurePosixPath(path.as_posix()).parts
    if any(part.casefold() in SECRET_DIRS for part in parts[:-1]):
        return True
    name = parts[-1].casefold()
    if name == ".env" or name.startswith(".env."):
        return True
    if name in SECRET_NAMES or name.endswith(SECRET_SUFFIXES):
        return True
    return name.split(".", 1)[0] in SECRET_STEMS

def skipped(path):
    if any(part.startswith(".") or part in SKIP_DIRS for part in path.parts):
        return True
    if path.name.casefold() == "install.sh":
        return True
    return secret_path(path)

name = sys.argv[1]
if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) or len(name) > 64:
    raise SystemExit("invalid skill slug")
target = ROOT / name
if target.is_symlink() or not target.is_dir():
    raise SystemExit("personal skill not found")
skill_md = target / "SKILL.md"
if skill_md.is_symlink() or not skill_md.is_file():
    raise SystemExit("root SKILL.md not found")
target_root = target.resolve()
files = []
total = 0
for current, dirs, names in os.walk(target, topdown=True, followlinks=False):
    current_path = Path(current)
    kept = []
    for dirname in sorted(dirs):
        child = current_path / dirname
        relative = child.relative_to(target)
        if not child.is_symlink() and not skipped(relative):
            kept.append(dirname)
    dirs[:] = kept
    for filename in sorted(names):
        source = current_path / filename
        relative = source.relative_to(target)
        if skipped(relative):
            continue
        descriptor = None
        try:
            if not stat.S_ISREG(source.lstat().st_mode):
                continue
            if not source.resolve(strict=True).is_relative_to(target_root):
                continue
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(source, flags)
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                continue
            size = opened.st_size
            if len(files) + 1 > MAX_FILES or total + size > MAX_BYTES:
                raise SystemExit("skill archive exceeds safety limits")
            with os.fdopen(descriptor, "rb", closefd=True) as stream:
                descriptor = None
                content = stream.read(size + 1)
            if len(content) != size:
                raise SystemExit("skill changed during archive")
        finally:
            if descriptor is not None:
                os.close(descriptor)
        files.append((relative, content))
        total += size

EXPORTS.mkdir(parents=True, exist_ok=True)
if EXPORTS.is_symlink():
    raise SystemExit("export directory cannot be a symlink")
destination = EXPORTS / (name + ".zip")
temporary = EXPORTS / ("." + name + "." + secrets.token_hex(6) + ".tmp")
try:
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for relative, content in files:
            archive_name = (PurePosixPath(name) / PurePosixPath(relative.as_posix())).as_posix()
            entry = zipfile.ZipInfo(archive_name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            bundle.writestr(entry, content, compresslevel=6)
    os.replace(temporary, destination)
finally:
    try:
        temporary.unlink()
    except FileNotFoundError:
        pass
print(json.dumps({"path": str(destination), "filename": destination.name, "size": destination.stat().st_size}))
'''

_PROCESS_INSTANCE_ID = (
    os.environ.get("OPENBOX_INSTANCE_ID", "").strip()
    or f"{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(4)}"
)


#: A lease that took this long to obtain means another turn held the desktop;
#: worth a timeline row, unlike the thousands of instant acquisitions.
LEASE_WAIT_NOTEWORTHY_MS = 2000


def _safe_json(response) -> dict | str | None:
    try:
        return response.json()
    except Exception:
        return (getattr(response, "text", "") or "")[:200] or None


#: How /read_file presents a file (container/action_server.py): lines numbered
#: "<n>\t", each clipped to 2,000 characters plus the marker, at most the
#: requested number of lines, bytes decoded with errors="replace".
_DISPLAY_READ_LINES = 100_000
_DISPLAY_LINE_CHARS = 2000
_DISPLAY_CLIP_MARKER = "... (truncated)"


def _exact_text_from_display(display: str, path: str) -> str:
    """The file's text from an older server's display read, refused where the display altered it.

    Line endings cannot be checked: that server already turned CRLF into LF.
    """
    lines = display.split("\n")
    if len(lines) >= _DISPLAY_READ_LINES:
        raise ValueError(f"{path} has {_DISPLAY_READ_LINES:,} or more lines and this desktop can only return "
                         "part of it, so it cannot be edited safely. Change it with a command instead.")
    text = []
    for number, line in enumerate(lines, 1):
        _, tab, content = line.partition("\t")
        content = content if tab else line
        if len(content) == _DISPLAY_LINE_CHARS + len(_DISPLAY_CLIP_MARKER) and content.endswith(_DISPLAY_CLIP_MARKER):
            raise ValueError(f"Line {number} of {path} is longer than 2,000 characters and this desktop can only "
                             "return it clipped, so the file cannot be edited safely. Change it with a command "
                             "instead.")
        text.append(content)
    text = "\n".join(text)
    if "�" in text:
        raise ValueError(f"{path} is not UTF-8 text (or contains U+FFFD) and this desktop returns replacement "
                         "characters for it, so it cannot be edited safely. Change it with a command instead.")
    return text


_REFUSED_BEFORE_SEND = "_openbox_refused_before_send"


def refused_before_send(exc: BaseException) -> str | None:
    """``"METHOD /path"`` when this process refused that request before sending it.

    Only the client's own request hook sets this. It runs every authorization,
    admission and precondition check before httpx writes a byte, so a request
    refused there never left the process: its caller can report "not sent"
    instead of an unknown outcome. Any later failure has no such mark.
    """
    refused = getattr(exc, _REFUSED_BEFORE_SEND, None)
    return refused if isinstance(refused, str) else None


def stops_command(request: httpx.Request) -> bool:
    """Whether ``request`` stops a running command (``kill_command``): cleanup, never input."""
    return request.method == "POST" and request.url.path == "/kill"


class _ToolCallChecks:
    """The session checks one tool call's sandbox requests have passed (``tool_call_checks``)."""

    def __init__(self):
        self.passed: set[tuple] = set()
        self.closed = False


_tool_call_checks: contextvars.ContextVar[_ToolCallChecks | None] = contextvars.ContextVar(
    "sandbox_tool_call_checks", default=None)


@contextmanager
def tool_call_checks():
    """Run the session checks of a tool call's sandbox requests once for the call.

    A tool body sends many requests (an edit sends about 8), and each request
    used to read the task hold, the conversation kind and the subscription
    afresh: four statements and three commits per request. Inside this scope a
    check that passed is not read again for the same session, run or workspace;
    the run's lease and turn are still read for every request
    (``SandboxClient._authorize_request``). Once the run's abort is set, as a
    pause or cancel sets it, every check is read afresh again. Work that
    outlives the call finds the scope closed and checks each request.
    """
    checks = _ToolCallChecks()
    token = _tool_call_checks.set(checks)
    try:
        yield
    finally:
        checks.closed = True
        _tool_call_checks.reset(token)


@dataclass
class ExecuteResult:
    """Result of a command execution."""
    exit_code: int
    stdout: str
    stderr: str
    #: The X-OpenBox-Request id the action server echoed back, when it did.
    #: Grep it in `journalctl -u openbox-action-server` to find the matching
    #: execute_trace line.
    request_id: str = ""


@dataclass
class OutputChunk:
    """A streaming output chunk from execute_stream."""
    type: str  # "stdout", "stderr", "system"
    content: str


class CommandExit(int):
    """An exit code with optional stream integrity from newer Action Servers.

    Retains the int contract for existing consumers and legacy desktops. A
    missing flag means unverified, never proof that the output was complete.
    """

    def __new__(cls, code: int, *, output_complete: bool | None = None,
                output_incomplete_reason: str | None = None):
        result = super().__new__(cls, code)
        result.output_complete = output_complete
        result.output_incomplete_reason = output_incomplete_reason
        return result


@dataclass
class IdleNotification:
    """Notification that the command has produced no output for a while."""
    idle_seconds: int
    total_seconds: int
    pid: int


@dataclass(frozen=True)
class RequestTrace:
    session_id: str = ""
    tool_call_id: str = ""
    operation: str = ""
    lease_token: str = ""


@dataclass
class _CatalogueCacheEntry:
    snapshot: dict
    etag: str | None
    expires_at: float


CatalogueAvailability = Literal["available", "stale", "unavailable"]


@dataclass(frozen=True)
class CatalogueProjectionState:
    """One catalogue read plus how trustworthy that read is.

    ``stale`` is a last-known-good snapshot retained across a transient tunnel
    failure. ``unavailable`` means this process has never obtained a snapshot;
    callers must not mistake an empty fail-small tool set for an authoritative
    empty remote catalogue.
    """

    availability: CatalogueAvailability
    snapshot: dict | None
    # A successful single /skills listing is usable even without an aggregate ETag.
    skills_confirmed: bool = False
    access_denied: bool = False


@dataclass(frozen=True)
class _CatalogueLoad:
    availability: Literal["available", "stale"]
    snapshot: dict
    skills_confirmed: bool = False


class _MeasuredResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        from agent.timing import network_wait
        iterator = aiter(self.stream)
        while True:
            try:
                with network_wait():
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                return
            yield chunk

    async def aclose(self):
        from agent.timing import network_wait
        with network_wait():
            await self.stream.aclose()


class _BorrowedTransport(httpx.AsyncBaseTransport):
    """Keep an operation's client from closing its owner's connection pool."""

    def __init__(self, transport: httpx.AsyncBaseTransport, *, close_owned: bool = False):
        self.transport = transport
        self.close_owned = close_owned

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from agent.timing import network_wait
        with network_wait():
            response = await self.transport.handle_async_request(request)
        response.stream = _MeasuredResponseStream(response.stream)
        return response

    async def aclose(self) -> None:
        if self.close_owned:
            await self.transport.aclose()
        # Otherwise SandboxClient closes its pool after the last operation.


class SandboxClient:
    """HTTP client for the Action Server running inside a sandbox container.

    All file and command operations go through this client to the sandbox.
    """

    def __init__(
        self,
        host: str,
        port: int,
        api_key: str,
        base_url: str | None = None,
        *,
        user_scope: str | None = None,
        workspace_id: str | None = None,
        catalogue_ttl_seconds: float = CATALOGUE_CACHE_TTL_SECONDS,
        catalogue_clock: Callable[[], float] | None = None,
        desktop_id: str = "",
        reuse_connections: bool = False,
    ):
        # base_url wins when set — remote providers (wuying) address the action
        # server through a tunnel endpoint rather than a host/port pair.
        self.base_url = base_url.rstrip("/") if base_url else f"http://{host}:{port}"
        self.api_key = api_key
        self.workspace_id = workspace_id
        #: The ECD desktop behind this client, when the caller knows it. Only
        #: used to label desktop events; routing never depends on it.
        self.desktop_id = desktop_id
        self._headers = {"X-API-Key": api_key}
        if user_scope is not None:
            if not _USER_SCOPE_PATTERN.fullmatch(user_scope):
                raise ValueError("Invalid sandbox user scope")
            self._headers[USER_SCOPE_HEADER] = user_scope
        self._trace: contextvars.ContextVar[RequestTrace] = contextvars.ContextVar(
            f"sandbox_request_trace_{id(self)}", default=RequestTrace()
        )
        self._catalogue_ttl_seconds = max(0.0, float(catalogue_ttl_seconds))
        self._catalogue_clock = catalogue_clock or time.monotonic
        self._catalogue_cache: _CatalogueCacheEntry | None = None
        self._catalogue_inflight: asyncio.Task[_CatalogueLoad] | None = None
        self._catalogue_epoch = 0
        self._catalogue_access_denied = False
        self._search_filter_support: dict[str, bool] | None = None
        # Only lifetime-managed clients opt in. Short-lived admin/diagnostic
        # clients continue closing their connections at the end of each call.
        self._reuse_connections = reuse_connections
        self._transport: httpx.AsyncHTTPTransport | None = None
        self._transport_users = 0
        self._closed = False

    @property
    def user_scope(self) -> str:
        """The same tenant identity sent to the current Action Server."""
        return self._headers.get(USER_SCOPE_HEADER, "")

    @property
    def bounded_snapshots(self) -> bool:
        """Snapshots of this space keep code only (snapshot/storage.py) while the managed cache runs."""
        from sandbox.managed_cache import enabled
        return enabled()

    @staticmethod
    def _header_value(value: str, limit: int = 120) -> str:
        """Bound request metadata to visible ASCII safe for HTTP headers."""
        return "".join(ch for ch in (value or "") if 32 <= ord(ch) < 127)[:limit]

    def _request_headers(self) -> dict[str, str]:
        trace = self._trace.get()
        headers = {
            "X-OpenBox-Instance": self._header_value(_PROCESS_INSTANCE_ID),
            "X-OpenBox-Request": secrets.token_hex(8),
        }
        if trace.session_id:
            headers["X-OpenBox-Session"] = self._header_value(trace.session_id)
        if trace.tool_call_id:
            headers["X-OpenBox-Tool-Call"] = self._header_value(trace.tool_call_id)
        if trace.operation:
            headers["X-OpenBox-Operation"] = self._header_value(trace.operation, 48)
        if trace.lease_token:
            headers["X-OpenBox-Desktop-Lease"] = self._header_value(trace.lease_token, 160)
        from sandbox.managed_cache import enabled as managed_cache_enabled
        if managed_cache_enabled():
            from agent.driver import current_lease
            lease = current_lease()
            if lease is not None:
                headers.update({"X-OpenBox-Cache-Task": lease.session_id,
                                "X-OpenBox-Cache-Run": lease.run_id,
                                "X-OpenBox-Cache-Generation": str(lease.generation)})
        return headers

    @asynccontextmanager
    async def request_context(
        self,
        *,
        session_id: str = "",
        tool_call_id: str = "",
        operation: str = "",
    ):
        """Attach caller identity to sandbox requests in the current task."""
        current = self._trace.get()
        token = self._trace.set(RequestTrace(
            session_id=session_id or current.session_id,
            tool_call_id=tool_call_id or current.tool_call_id,
            operation=operation or current.operation,
            lease_token=current.lease_token,
        ))
        try:
            yield
        finally:
            self._trace.reset(token)

    async def _note_lease(self, status: str, started: float, summary: str, detail: dict) -> None:
        """Record a slow or refused lease; never let bookkeeping break a turn."""
        try:
            from sandbox.events import emit
            await emit(
                "lease.acquire", status=status, client=self, summary=summary, detail=detail,
                duration_ms=round((time.monotonic() - started) * 1000),
            )
        except Exception as exc:  # pragma: no cover - defensive
            log.debug("lease event not recorded: %s", exc)

    @asynccontextmanager
    async def desktop_lease(
        self,
        *,
        session_id: str,
        tool_call_id: str,
        operation: str = "computer",
        wait_timeout: float = 90.0,
        ttl_seconds: float = 180.0,
    ):
        """Hold the remote desktop across input, capture and OSS upload.

        The lease lives on the Action Server, so it serializes separate users,
        backend processes and even separate OpenBox deployments that point at
        one long-lived WUYING desktop.
        """
        current = self._trace.get()
        if current.lease_token:
            yield {"token": current.lease_token, "wait_ms": 0, "nested": True}
            return

        async with self.request_context(
            session_id=session_id,
            tool_call_id=tool_call_id,
            operation=operation,
        ):
            owner = ":".join(part for part in (
                _PROCESS_INSTANCE_ID, session_id, tool_call_id or secrets.token_hex(6)
            ) if part)
            lease_started = time.monotonic()
            async with self._client(timeout=wait_timeout + 15) as client:
                response = await client.post(
                    "/desktop/lease/acquire",
                    headers=self._request_headers(),
                    json={
                        "owner": owner,
                        "wait_timeout": wait_timeout,
                        "ttl_seconds": ttl_seconds,
                    },
                )
                if getattr(response, "status_code", 200) == 423:
                    body = _safe_json(response)
                    holder = body.get("detail") if isinstance(body, dict) else body
                    await self._note_lease(
                        "fail", lease_started, f"desktop busy: {str(holder)[:200]}",
                        {"holder": holder, "wait_timeout": wait_timeout},
                    )
                response.raise_for_status()
                lease = response.json()
            if lease.get("wait_ms", 0) >= LEASE_WAIT_NOTEWORTHY_MS:
                await self._note_lease(
                    "info", lease_started, f"waited {lease['wait_ms']}ms for the desktop",
                    {"wait_ms": lease["wait_ms"], "reused": lease.get("reused")},
                )

            active = self._trace.get()
            lease_context = self._trace.set(RequestTrace(
                session_id=active.session_id,
                tool_call_id=active.tool_call_id,
                operation=active.operation,
                lease_token=lease["token"],
            ))
            try:
                yield lease
            finally:
                try:
                    async with self._client(timeout=10) as client:
                        response = await client.post(
                            "/desktop/lease/release",
                            headers=self._request_headers(),
                            json={"token": lease["token"]},
                        )
                        response.raise_for_status()
                except Exception as exc:
                    # The server-side TTL releases a lease after a crashed or
                    # disconnected backend. Do not mask the actual tool result.
                    log.warning(f"Failed to release desktop lease: {exc}")
                finally:
                    self._trace.reset(lease_context)

    async def _authorize_request(self, request: httpx.Request) -> None:
        from question.runtime import assert_current
        from agent.driver import current_lease

        lease = current_lease()
        checks = _tool_call_checks.get()
        if checks is not None and (checks.closed or lease is not None and lease.abort.is_set()):
            checks = None

        async def once(key: tuple, check: Callable[[], Awaitable[None]]) -> None:
            # Within one tool call (tool_call_checks), a check that passed holds
            # for the call's other requests.
            if checks is None or key not in checks.passed:
                await check()
                if checks is not None:
                    checks.passed.add(key)

        # Stopping a command is cleanup, not a new effect: it must still reach
        # the sandbox after Stop or a takeover revoked the run that started the
        # command, so the run fence is skipped. Tenant and resource checks below
        # still apply.
        if not stops_command(request):
            if lease is None:
                await assert_current("tool")
            else:
                # One statement on every request: the lease and, for its run's
                # tools, the run's turn (agent.driver.RunLease.assert_tool_current).
                await lease.assert_tool_current()
                if request.url.path != "/desktop/lease/release":
                    from assistant.scheduling import require_runnable
                    await once(("runnable", lease.session_id, lease.user_id, lease.run_id, lease.generation),
                               lambda: require_runnable(lease.session_id, lease.user_id, abort=lease.abort))
        # Direct platform clients and cached clients can bypass the manager.
        # The persisted Driver/trace Session, not a workspace scope header,
        # decides: the assistant's own conversation never uses this runtime.
        if not (request.method == "POST" and request.url.path == "/desktop/lease/release"):
            from sandbox.privacy import require_shared_runtime
            session_id = self._trace.get().session_id
            await once(("shared", session_id, lease.session_id if lease else None),
                       lambda: require_shared_runtime(session_id))
        if self.workspace_id is not None:
            from sandbox.entitlement import require_sandbox_subscription
            workspace_id = self.workspace_id
            await once(("subscription", workspace_id), lambda: require_sandbox_subscription(workspace_id))
        from sandbox.resource_operation import authorize_request
        await authorize_request(self, request)

    async def _request_hook(self, request: httpx.Request) -> None:
        """The installed hook: run admission, marking a refusal as unsent."""
        try:
            await self._authorize_request(request)
        except BaseException as exc:
            try:
                setattr(exc, _REFUSED_BEFORE_SEND, f"{request.method} {request.url.path}")
            except Exception:  # pragma: no cover - exceptions without a __dict__
                pass
            raise

    async def _observe_resource_response(self, response: httpx.Response) -> None:
        from sandbox.resource_operation import observe_response
        await observe_response(self, response)

    async def prepare_computer(self, ctx, args, *, part_id):
        """Fence desktop input and bind the model's original observation before approval."""
        from sandbox.resource_operation import prepare_computer_input
        return await prepare_computer_input(ctx, args, part_id=part_id)

    async def capture_request_context_locked(self, db, session, *, images, run_fence):
        """Freeze this desktop's control snapshot (and the observations shown) with the model request."""
        if not self.desktop_id:
            return None
        if not isinstance(self.desktop_id, str) or len(self.desktop_id) > 128:
            raise ValueError("Invalid provider desktop identity")
        from assistant.resource_control import capture_desktop_context_locked
        return await capture_desktop_context_locked(db, session, self.desktop_id, images=images, run_fence=run_fence)

    async def resolve_permission_paths(self, ctx, tool_id, args, targets):
        from sandbox.resource_operation import resolve_permission_paths
        return await resolve_permission_paths(ctx, tool_id, args, targets, files=self)

    async def load_read_instructions(self, ctx, candidates, load):
        from sandbox.resource_operation import load_read_instructions
        return await load_read_instructions(ctx, self, candidates, load)

    async def modification_time(self, path: str, *, workdir: str = "/workspace") -> float | None:
        return await shell_modification_time(self, path, workdir=workdir)

    async def remove_file(self, path: str) -> None:
        await shell_remove_file(self, path)

    async def resolve_paths(self, targets: list[PathResolveTarget], *, instruction_root=None) -> list[ResolvedPath]:
        """Resolve permission targets on existing per-user Action Servers.

        This read-only probe uses the shipped execute API, so upgrading the
        Agent does not require replacing users' running desktop images.
        """
        if not targets:
            return []
        if len(targets) > 256:
            raise ValueError("Too many filesystem targets")
        from session.instruction import INSTRUCTION_FILES
        encoded = base64.b64encode(json.dumps([
            {"path": target.path, **({"instruction_root": instruction_root, "names": INSTRUCTION_FILES} if instruction_root else {}), "allow_missing": target.allow_missing,
             "allow_scoped_skills": target.allow_scoped_skills} for target in targets
        ]).encode()).decode()
        probe = """import base64,json,sys
from pathlib import Path
out=[]
for item in json.loads(base64.b64decode(sys.argv[1])):
    path=Path(item['path'])
    if not path.is_absolute(): raise ValueError('absolute path required')
    canonical=path.resolve(strict=not item['allow_missing'])
    relative=str(canonical.relative_to('/workspace')) if canonical.is_relative_to('/workspace') else None
    row={'canonical_path':str(canonical),'workspace_relative':relative}
    if 'instruction_root' in item:
        found=[]
        try:
            root=Path(item['instruction_root']).resolve(strict=True)
            if root in canonical.parents:
                for parent in canonical.parents:
                    for name in item['names']:
                        candidate=parent/name
                        try:
                            if candidate!=canonical and not candidate.is_symlink() and candidate.is_file():
                                found.append(str(candidate))
                        except OSError:
                            pass
                    if parent==root: break
        except (OSError,RuntimeError):
            pass
        row['instruction_paths']=found
    out.append(row)
print(json.dumps(out))
"""
        # Every target is absolute. The probe must also work before the project
        # directory has been created, without an unrelated /workspace cwd.
        result = await self.execute(f"python3 -c {shlex.quote(probe)} {shlex.quote(encoded)}", timeout=30,
            workdir="/")
        if result.exit_code != 0:
            raise ValueError("Canonical filesystem target could not be resolved")
        rows = json.loads(result.stdout)
        if not isinstance(rows, list) or len(rows) != len(targets):
            raise RuntimeError("Invalid path resolution result")
        return [ResolvedPath(**row) for row in rows]

    @asynccontextmanager
    async def _client(self, timeout: float = 30.0) -> AsyncIterator[httpx.AsyncClient]:
        """Use this sandbox's pool with operation-local timeouts and cookies.

        trust_env=False is deliberate: the sandbox endpoint is always directly
        reachable infrastructure (local container, in-cluster service, or an
        SSH tunnel on loopback). Honouring HTTP_PROXY/HTTPS_PROXY from the
        environment sends those requests through a developer's proxy, which
        typically cannot reach them and fails with an opaque timeout.
        """
        if self._closed:
            raise RuntimeError("Sandbox client is closed")
        transport = None
        if self._reuse_connections:
            if self._transport is None:
                self._transport = httpx.AsyncHTTPTransport(
                    trust_env=False,
                    limits=httpx.Limits(max_connections=100, max_keepalive_connections=20,
                                       keepalive_expiry=60.0),
                )
            transport = _BorrowedTransport(self._transport)
        else:
            transport = _BorrowedTransport(httpx.AsyncHTTPTransport(trust_env=False), close_owned=True)
        self._transport_users += 1
        from sandbox.resource_operation import client_started, client_finished
        resource_scope = client_started()
        try:
            async with httpx.AsyncClient(
                base_url=self.base_url,
                headers=self._headers,
                timeout=timeout,
                trust_env=False,
                transport=transport,
                event_hooks={"request": [self._request_hook], "response": [self._observe_resource_response]},
            ) as client:
                try:
                    yield client
                except BaseException:
                    from sandbox.resource_operation import request_failed
                    await request_failed(self)
                    raise
        finally:
            client_finished(resource_scope)
            self._transport_users -= 1
            if self._closed:
                await self._close_idle_transport()

    async def _close_idle_transport(self) -> None:
        if self._transport is not None and self._transport_users == 0:
            transport, self._transport = self._transport, None
            await transport.aclose()

    async def aclose(self) -> None:
        """Retire this client; in-flight operations drain before its pool closes."""
        self._closed = True
        await self._close_idle_transport()

    async def execute(
        self,
        command: str,
        timeout: int = 120,
        workdir: str = "/workspace",
    ) -> ExecuteResult:
        """Execute a command in the sandbox."""
        from sandbox.managed_cache import rehydrate_command
        command = await rehydrate_command(self, command)
        async with self._client(timeout=timeout + 10) as client:
            resp = await client.post("/execute", headers=self._request_headers(), json={
                "command": command,
                "timeout": timeout,
                "workdir": workdir,
            })
            resp.raise_for_status()
            data = resp.json()
            return ExecuteResult(
                exit_code=data["exit_code"],
                stdout=data["stdout"],
                stderr=data["stderr"],
                request_id=(getattr(resp, "headers", None) or {}).get("X-OpenBox-Request", "")
                or ((data.get("trace") or {}).get("request") or ""),
            )

    async def media_queue_status(self) -> dict:
        async with self._client(timeout=15.0) as client:
            response = await client.get(
                "/media/jobs/status",
                headers=self._request_headers(),
            )
            response.raise_for_status()
            return response.json()

    async def execute_stream(
        self,
        command: str,
        timeout: int = 120,
        idle_timeout: int = 60,
        workdir: str = "/workspace",
    ) -> AsyncIterator[OutputChunk | IdleNotification | int]:
        """Execute a command with streaming output.

        Yields OutputChunk for each streamed output chunk,
        IdleNotification when no output for idle_timeout seconds,
        and finally CommandExit (an int with optional output integrity).
        """
        from sandbox.managed_cache import rehydrate_command
        command = await rehydrate_command(self, command)
        pid = 0
        completed = False
        async with self._client(timeout=timeout + 10) as client:
            async with client.stream("POST", "/execute_stream", headers=self._request_headers(), json={
                "command": command,
                "timeout": timeout,
                "idle_timeout": idle_timeout,
                "workdir": workdir,
            }) as resp:
                resp.raise_for_status()
                buffer = ""
                async for chunk in resp.aiter_text():
                    buffer += chunk
                    while "\n" in buffer:
                        line, buffer = buffer.split("\n", 1)
                        line = line.strip()
                        if not line:
                            continue
                        if line.startswith("data: "):
                            data_str = line[6:]
                            try:
                                data = json.loads(data_str)
                            except json.JSONDecodeError as exc:
                                raise httpx.RemoteProtocolError(
                                    "Sandbox command stream contained malformed output",
                                    request=resp.request,
                                ) from exc

                            if "type" in data and "content" in data:
                                yield OutputChunk(
                                    type=data["type"],
                                    content=data["content"],
                                )
                            elif "exit_code" in data:
                                completed = True
                                yield CommandExit(
                                    data["exit_code"],
                                    output_complete=(data.get("output_complete")
                                                     if isinstance(data.get("output_complete"), bool) else None),
                                    output_incomplete_reason=data.get("output_incomplete_reason"),
                                )
                            elif "pid" in data and "idle_seconds" not in data:
                                pid = data["pid"]
                            elif "idle_seconds" in data:
                                yield IdleNotification(
                                    idle_seconds=data["idle_seconds"],
                                    total_seconds=data["total_seconds"],
                                    pid=pid,
                                )
                if not completed:
                    raise httpx.RemoteProtocolError("Sandbox command stream ended without an exit status",
                        request=resp.request)

    async def read_file(
        self,
        path: str,
        offset: int = 0,
        limit: int = 2000,
    ) -> str:
        """Read a file from the sandbox with line numbers."""
        async with self._client() as client:
            resp = await client.post("/read_file", json={
                "path": path,
                "offset": offset,
                "limit": limit,
            })
            resp.raise_for_status()
            data = resp.json()
            return data["content"]

    async def read_file_if_exists(
        self,
        path: str,
        offset: int = 0,
        limit: int = 2000,
    ) -> str | None:
        """Like :meth:`read_file`, but ``None`` when the path does not exist.

        The Action Server answers a missing path with 404. For a caller that
        only records the previous version (a write that may create the file),
        that is a received, expected answer: it is handled here, before any
        error can latch the call's resource operation as uncertain. Every other
        failure still raises inside the client and keeps that latch.
        """
        async with self._client() as client:
            resp = await client.post("/read_file", json={
                "path": path,
                "offset": offset,
                "limit": limit,
            })
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()["content"]

    async def read_text(self, path: str) -> str:
        """The file's exact text (``/read_text``), for tools that write it back.

        A missing file, a refusal (not a regular file, too large, not UTF-8)
        and the 404 or 405 of an Action Server built before ``/read_text`` are
        received answers: like ``read_file_if_exists`` they are raised after
        the request, so they do not latch the call's resource operation as
        uncertain. On such an older server the display read stands in, and
        :func:`_exact_text_from_display` refuses it wherever it is not the
        file's exact text.
        """
        async with self._client() as client:
            resp = await client.post("/read_text", json={"path": path})
            if resp.status_code == 200:
                return resp.json()["content"]
            if resp.status_code not in (400, 404, 405, 413, 415):
                resp.raise_for_status()
            body = _safe_json(resp)
            detail = body.get("detail") if isinstance(body, dict) else None
            detail = detail if isinstance(detail, str) else ""
        if resp.status_code in (400, 413, 415):
            raise ValueError(detail or f"Cannot read {path} as text")
        if resp.status_code == 404 and detail.startswith("File not found: "):
            raise FileNotFoundError(detail)
        display = await self.read_file_if_exists(path, offset=0, limit=_DISPLAY_READ_LINES)
        if display is None:
            raise FileNotFoundError(f"File not found: {path}")
        return _exact_text_from_display(display, path)

    async def write_file(self, path: str, content: str) -> None:
        """Write content to a file in the sandbox."""
        async with self._client() as client:
            resp = await client.post("/write_file", json={
                "path": path,
                "content": content,
            })
            resp.raise_for_status()

    async def _supports_filtered_search(self, request_model: str) -> bool:
        """Do not send a policy flag to legacy endpoints that would ignore it."""
        if self._search_filter_support is None:
            async with self._client() as client:
                resp = await client.get("/openapi.json")
                if resp.status_code in (404, 405):
                    schemas = {}
                else:
                    resp.raise_for_status()
                    schemas = resp.json().get("components", {}).get("schemas", {})
            self._search_filter_support = {
                name: "include_sensitive" in schemas.get(name, {}).get("properties", {})
                for name in ("GlobRequest", "GrepRequest")
            }
        return self._search_filter_support.get(request_model, False)

    async def _legacy_filtered_search(self, operation: str, **request: object) -> dict:
        from sandbox.search_compat import search_command

        result = await self.execute(search_command(operation, **request), timeout=35, workdir="/")
        if result.exit_code != 0:
            raise RuntimeError(f"{operation} failed: {result.stderr.strip() or 'sandbox search failed'}")
        return json.loads(result.stdout)

    async def glob(
        self,
        pattern: str,
        path: str = "/workspace",
        *,
        include_sensitive: bool = False,
    ) -> list[str]:
        """Find files matching a glob pattern in the sandbox."""
        payload = {"pattern": pattern, "path": path, "include_sensitive": include_sensitive}
        if not await self._supports_filtered_search("GlobRequest"):
            return (await self._legacy_filtered_search("glob", **payload))["files"]
        async with self._client() as client:
            resp = await client.post("/glob", json=payload)
            resp.raise_for_status()
            data = resp.json()
            return data["files"]

    async def grep(
        self,
        pattern: str,
        path: str = "/workspace",
        file_type: str | None = None,
        max_results: int = 100,
        *,
        include_sensitive: bool = False,
    ) -> str:
        """Search file contents in the sandbox."""
        payload = {
            "pattern": pattern,
            "path": path,
            "type": file_type,
            "max_results": max_results,
            "include_sensitive": include_sensitive,
        }
        if not await self._supports_filtered_search("GrepRequest"):
            return (await self._legacy_filtered_search("grep", **payload))["output"]
        async with self._client() as client:
            resp = await client.post("/grep", json=payload)
            resp.raise_for_status()
            data = resp.json()
            if data.get("exit_code", 0) not in (0, 1):
                raise RuntimeError(f"grep failed: {data.get('error') or 'sandbox search failed'}")
            return data["output"]

    async def list_files(self, path: str = "/workspace") -> list[dict]:
        """List directory contents in the sandbox."""
        async with self._client() as client:
            resp = await client.post("/list_files", json={"path": path})
            resp.raise_for_status()
            data = resp.json()
            return data["entries"]

    async def read_file_raw(self, path: str) -> str:
        """Read raw file content from the sandbox (no line numbers)."""
        result = await self.execute(f"cat {shlex.quote(path)}", timeout=10)
        if result.exit_code != 0:
            raise FileNotFoundError(f"File not found: {path}")
        return result.stdout

    async def kill_command(self, pid: int) -> None:
        """Kill a running command by PID via the action server; raises when that fails.

        Sent even after the run that started the command was revoked (see
        ``_authorize_request``).
        """
        async with self._client(timeout=5) as client:
            resp = await client.post("/kill", json={"pid": pid})
            resp.raise_for_status()

    async def alive(self) -> bool:
        """Check if the sandbox is alive."""
        try:
            async with self._client(timeout=5) as client:
                resp = await client.get("/alive")
                return resp.status_code == 200
        except Exception:
            return False

    # ---- Generic HTTP helpers ----

    async def resource_status(self) -> dict:
        return await self._get("/resource-control/status", timeout=5)

    async def resource_command(self, action: str, payload: dict) -> dict:
        if action not in {"bind", "close", "advance_closed"}:
            raise ValueError("Unsupported resource command")
        return await self._post(f"/resource-control/{action}", timeout=5, json=payload)

    async def _get(self, path: str, timeout: float = 15.0):
        """Generic GET request to action server."""
        async with self._client(timeout=timeout) as client:
            resp = await client.get(path)
            resp.raise_for_status()
            return resp.json()

    async def _post(self, path: str, timeout: float = 30.0, **kwargs):
        """Generic POST request to action server."""
        async with self._client(timeout=timeout) as client:
            resp = await client.post(path, **kwargs)
            resp.raise_for_status()
            return resp.json()

    async def _delete(self, path: str, timeout: float = 15.0):
        """Generic DELETE request to action server."""
        async with self._client(timeout=timeout) as client:
            resp = await client.request("DELETE", path)
            resp.raise_for_status()
            return resp.json()

    # ---- Sandbox catalogue projection ----

    def _invalidate_catalogue_cache(self) -> None:
        """Force revalidation without discarding the last-known-good view."""
        self._catalogue_epoch += 1
        if self._catalogue_cache is not None:
            self._catalogue_cache = _CatalogueCacheEntry(
                snapshot=self._catalogue_cache.snapshot,
                etag=self._catalogue_cache.etag,
                expires_at=float("-inf"),
            )
        # Do not cancel a request another caller is awaiting. Detaching it
        # lets the next caller load the post-mutation generation immediately;
        # the epoch guard prevents the old task from repopulating the cache.
        self._catalogue_inflight = None

    @staticmethod
    def _resource_metadata(resources) -> list[dict]:
        """Whitelist resource catalogue fields; bodies never cross this path."""
        projected = []
        for raw in resources if isinstance(resources, list) else []:
            if not isinstance(raw, dict):
                continue
            projected.append({
                "server": str(raw.get("server") or ""),
                "uri": str(raw.get("uri") or ""),
                "name": str(raw.get("name") or ""),
                "description": str(raw.get("description") or ""),
                "mimeType": str(raw.get("mimeType") or raw.get("mime_type") or ""),
            })
        return projected

    @classmethod
    def _normalize_catalogue_snapshot(cls, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("sandbox catalogue projection must be an object")
        skills = payload.get("skills")
        tools = payload.get("mcp_tools")
        resources = payload.get("mcp_resources")
        servers = payload.get("mcp_servers", [])
        if not isinstance(skills, list) or not isinstance(tools, list):
            raise ValueError("sandbox catalogue projection is missing directory lists")
        if not isinstance(resources, list) or not isinstance(servers, list):
            raise ValueError("sandbox catalogue projection has malformed MCP metadata")
        snapshot = copy.deepcopy(payload)
        snapshot["skills"] = copy.deepcopy(skills)
        snapshot["mcp_tools"] = copy.deepcopy(tools)
        snapshot["mcp_resources"] = cls._resource_metadata(resources)
        snapshot["mcp_servers"] = copy.deepcopy(servers)
        return snapshot

    async def _legacy_skill_policies(self, client: httpx.AsyncClient, snapshot: dict) -> None:
        """Enrich a digest-only Action Server directory once per changed aggregate ETag."""
        rows = [row for row in snapshot["skills"] if isinstance(row, dict) and row.get("package_digest")
                and "disable-model-invocation" not in row and "model_invocable" not in row]
        if not rows:
            return
        from skill.invocation import catalogue_policy

        response = await client.get("/skills", headers=self._request_headers())
        response.raise_for_status()
        # /skills has its own ETag, derived from the same package digests.
        if response.headers.get("etag") != f'"{snapshot["skills_generation"]}"':
            raise ValueError("Skill catalogue changed while reading legacy invocation policy")
        full = {(row.get("name"), row.get("install_dir")): row for row in response.json()}
        for row in rows:
            source = full[(row.get("name"), row.get("install_dir"))]
            row.update(catalogue_policy(source))

    async def _legacy_catalogue_projection(self, client: httpx.AsyncClient) -> dict:
        """Build an equivalent snapshot from an older Action Server."""
        headers = self._request_headers()
        responses = []
        with span("catalogue.legacy_server"):
            for path in ("/skills", "/mcp/tools", "/mcp/resources"):
                response = await client.get(path, headers=headers)
                response.raise_for_status()
                responses.append(response.json())
        skills, tools, resources = responses
        if not isinstance(skills, list) or not isinstance(tools, list):
            raise ValueError("legacy sandbox catalogue returned malformed lists")
        resource_metadata = self._resource_metadata(resources)
        return {
            "catalogue_version": 0,
            "boot_id": "",
            "started_at": None,
            # Do not invent an authoritative generation for old servers.
            "skills_generation": "",
            "mcp_generation": "",
            "generation": "",
            "counts": {
                "skills": len(skills),
                "mcp_servers": 0,
                "mcp_tools": len(tools),
                "mcp_resources": len(resource_metadata),
            },
            "skills": copy.deepcopy(skills),
            "mcp_servers": [],
            "mcp_tools": copy.deepcopy(tools),
            "mcp_resources": resource_metadata,
        }

    async def _reload_catalogue_projection(self) -> _CatalogueLoad:
        load_epoch = self._catalogue_epoch
        previous = self._catalogue_cache
        availability: Literal["available", "stale"] = "available"
        try:
            async with self._client(timeout=15.0) as client:
                headers = self._request_headers()
                if previous is not None and previous.etag:
                    headers["If-None-Match"] = previous.etag
                with span("catalogue.remote_probe"):
                    response = await client.get("/catalog", headers=headers)

                if response.status_code == 304:
                    if previous is None or not previous.etag:
                        raise RuntimeError("sandbox returned 304 without a cached catalogue")
                    entry = _CatalogueCacheEntry(
                        snapshot=previous.snapshot,
                        etag=previous.etag,
                        expires_at=(
                            self._catalogue_clock() + self._catalogue_ttl_seconds
                        ),
                    )
                elif response.status_code in {404, 405}:
                    legacy = await self._legacy_catalogue_projection(client)
                    # Three legacy endpoints cannot provide one atomic
                    # generation. The snapshot is usable but never destructive
                    # validation authority.
                    availability = "stale"
                    entry = _CatalogueCacheEntry(
                        snapshot=legacy,
                        etag=None,
                        expires_at=(
                            self._catalogue_clock() + self._catalogue_ttl_seconds
                        ),
                    )
                else:
                    response.raise_for_status()
                    etag = response.headers.get("etag")
                    if not etag:
                        # An endpoint without ETag cannot provide the projection
                        # protocol's consistency guarantee. Treat it as legacy.
                        legacy = await self._legacy_catalogue_projection(client)
                        availability = "stale"
                        entry = _CatalogueCacheEntry(
                            snapshot=legacy,
                            etag=None,
                            expires_at=(
                                self._catalogue_clock() + self._catalogue_ttl_seconds
                            ),
                        )
                    else:
                        snapshot = self._normalize_catalogue_snapshot(response.json())
                        await self._legacy_skill_policies(client, snapshot)
                        entry = _CatalogueCacheEntry(
                            snapshot=snapshot,
                            etag=etag,
                            expires_at=(
                                self._catalogue_clock() + self._catalogue_ttl_seconds
                            ),
                        )
        except Exception as exc:
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {401, 403}:
                if self._catalogue_epoch == load_epoch:
                    self._catalogue_cache = None
                    self._catalogue_access_denied = True
                raise
            # A tunnel outage retains the last known good projection, but its
            # expired deadline is not extended. The very next request retries,
            # so failures never become a long negative cache.
            if previous is not None:
                return _CatalogueLoad("stale", previous.snapshot)
            raise

        if self._catalogue_epoch == load_epoch:
            self._catalogue_access_denied = False
            self._catalogue_cache = entry
            return _CatalogueLoad(availability, entry.snapshot, skills_confirmed=True)
        # A local mutation raced this read. Its response is still a bounded,
        # last-known snapshot, but it cannot authoritatively describe the
        # post-mutation directory and must not drive destructive validation.
        return _CatalogueLoad("stale", entry.snapshot)

    async def _load_catalogue_projection(self) -> _CatalogueLoad:
        from sandbox.runtime_operation import runtime_context, runtime_read_lease, read_runtime_catalogue
        lease = runtime_read_lease(self)
        if lease is not None:
            # A TTL hit is still subject to the current Driver and physical
            # owner/epoch. It is never a substitute for resource authority.
            await runtime_context(self, lease)
        current = self._catalogue_cache
        if current is not None and self._catalogue_clock() < current.expires_at:
            # A TTL hit is last-known-good, not proof that another worker has
            # not already observed a newer remote generation.
            return _CatalogueLoad("stale", current.snapshot, skills_confirmed=True)

        if lease is not None:
            # Do not inherit a non-Driver request, another Driver's scope or a
            # shielded background task that survives the original cancellation.
            return await read_runtime_catalogue(self, lease, self._reload_catalogue_projection)

        task = self._catalogue_inflight
        if task is None:
            task = asyncio.create_task(self._reload_catalogue_projection())
            self._catalogue_inflight = task
        try:
            return await asyncio.shield(task)
        finally:
            if self._catalogue_inflight is task and task.done():
                self._catalogue_inflight = None

    async def get_catalogue_projection_state(self) -> CatalogueProjectionState:
        """Return a copy-on-read snapshot with explicit outage semantics.

        A cold failure is represented as ``unavailable`` and is never cached.
        This status-oriented API is used by tool resolution so a transient
        empty view cannot destructively invalidate persisted reveal evidence.
        The compatibility ``get_catalogue_projection`` API below continues to
        raise the original transport error on a cold failure.
        """
        try:
            loaded = await self._load_catalogue_projection()
        except Exception as exc:
            log.debug(
                "Sandbox catalogue unavailable error_type=%s",
                type(exc).__name__,
            )
            return CatalogueProjectionState("unavailable", None, access_denied=self._catalogue_access_denied)
        return CatalogueProjectionState(
            loaded.availability,
            copy.deepcopy(loaded.snapshot),
            skills_confirmed=loaded.skills_confirmed,
        )

    async def get_catalogue_projection(self) -> dict:
        """Return one copy-on-read Skill/MCP directory snapshot.

        All three legacy list methods below use this function. Within TTL they
        perform no tunnel request; after TTL, concurrent callers share one
        conditional request and a 304 carries no directory bytes.
        """
        loaded = await self._load_catalogue_projection()
        return copy.deepcopy(loaded.snapshot)

    async def get_catalogue_version(self) -> dict:
        """Return version fields from the shared projection without another GET."""
        snapshot = await self.get_catalogue_projection()
        return {
            key: copy.deepcopy(snapshot.get(key))
            for key in (
                "catalogue_version", "boot_id", "started_at",
                "skills_generation", "mcp_generation", "generation", "counts",
            )
        }

    # ---- Dev-browser management ----

    async def start_dev_browser(self) -> dict:
        """Start the dev-browser relay server inside the container."""
        return await self._post("/dev-browser/start", timeout=15.0)

    async def stop_dev_browser(self) -> dict:
        """Stop the dev-browser relay server."""
        return await self._post("/dev-browser/stop")

    async def get_dev_browser_status(self) -> dict:
        """Get dev-browser relay status and extension connection state."""
        return await self._get("/dev-browser/status")

    # ---- Skill management ----

    async def list_skills(self) -> list[dict]:
        """List all installed skills in the container."""
        return (await self.get_catalogue_projection())["skills"]

    async def get_skill(self, name: str) -> dict:
        """Get a specific skill by name."""
        return await self._get(f"/skills/{name}")

    async def create_skill(
        self,
        name: str,
        skill_md: str,
        files: list[dict[str, str]] | None = None,
    ) -> dict:
        """Atomically create a validated user skill package.

        New action servers own the strict validation endpoint. Long-lived
        WUYING desktops are upgraded independently, so a 404/405 falls back to
        their existing generic file API while preserving new-only semantics.
        """
        payload_files = files or []
        try:
            created = await self._post(
                "/skills/create",
                timeout=30.0,
                json={"name": name, "skill_md": skill_md, "files": payload_files},
            )
            self._invalidate_catalogue_cache()
            return created
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405}:
                raise

        if len(name) > 64 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise ValueError("invalid skill slug")
        validated: list[tuple[str, str]] = []
        seen: set[str] = set()
        for item in payload_files:
            path = item.get("path", "") if isinstance(item, dict) else ""
            content = item.get("content", "") if isinstance(item, dict) else ""
            parts = path.split("/")
            if (
                not path
                or path != path.strip()
                or path.startswith("/")
                or "\\" in path
                or any(part in {"", ".", ".."} or part.startswith(".") for part in parts)
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
                or len(path.encode("utf-8")) > 240
            ):
                raise ValueError(f"unsafe skill file path: {path!r}")
            lowered = parts[-1].casefold()
            if lowered in {"skill.md", "install.sh"} or path in seen:
                raise ValueError(f"reserved or duplicate skill file path: {path!r}")
            if not isinstance(content, str) or len(content.encode("utf-8")) > 512 * 1024:
                raise ValueError(f"invalid skill file content: {path!r}")
            seen.add(path)
            validated.append((path, content))

        token = secrets.token_hex(6)
        target = f"/data/skills/{name}"
        staging = f"/data/skills/.{name}.{token}.incoming"
        prepare = await self.execute(
            f"umask 077; test ! -e {shlex.quote(target)} && mkdir -p {shlex.quote(staging)}",
            timeout=10,
            workdir="/data/skills",
        )
        if prepare.exit_code != 0:
            raise FileExistsError(f"Skill '{name}' already exists")

        try:
            await self.write_file(f"{staging}/SKILL.md", skill_md)
            for relative, content in validated:
                await self.write_file(f"{staging}/{relative}", content)
            publish = await self.execute(
                f"test ! -e {shlex.quote(target)} && mv -- {shlex.quote(staging)} {shlex.quote(target)}",
                timeout=10,
                workdir="/data/skills",
            )
            if publish.exit_code != 0:
                raise FileExistsError(f"Skill '{name}' already exists")
        except Exception:
            await self.execute(
                f"rm -rf -- {shlex.quote(staging)}",
                timeout=10,
                workdir="/data/skills",
            )
            raise

        created = await self.get_skill(name)
        self._invalidate_catalogue_cache()
        return {**created, "created": True}

    async def _legacy_export_skill_archive(self, name: str) -> dict:
        encoded_script = base64.b64encode(
            _LEGACY_SKILL_EXPORT_SCRIPT.encode("utf-8")
        ).decode("ascii")
        launcher = f"import base64;exec(base64.b64decode({encoded_script!r}))"
        result = await self.execute(
            f"python3 -c {shlex.quote(launcher)} {shlex.quote(name)}",
            timeout=60,
            workdir="/workspace",
        )
        if result.exit_code != 0:
            raise RuntimeError((result.stderr or result.stdout or "Skill export failed")[:500])
        try:
            return json.loads(result.stdout.strip().splitlines()[-1])
        except (IndexError, json.JSONDecodeError) as exc:
            raise RuntimeError("WUYING skill export returned an invalid response") from exc

    async def download_skill_archive(self, name: str) -> bytes:
        """Download a user skill as a ZIP archive, at most the stored-archive limit.

        The desktop is user-controlled and every caller persists the bytes,
        so reading stops as soon as they exceed what the archive policy
        (skill/archive.py) would accept.
        """
        encoded_name = quote(name, safe="")
        try:
            return await self._bounded_skill_archive(f"/skills/{encoded_name}/archive")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405}:
                raise

        exported = await self._legacy_export_skill_archive(name)
        return await self._bounded_skill_archive("/download", params={"path": exported["path"]})

    async def _bounded_skill_archive(self, path: str, *, params: dict | None = None) -> bytes:
        from skill import archive as skill_archive

        limit = skill_archive.SKILL_ARCHIVE_MAX_COMPRESSED_BYTES
        too_large = skill_archive.SkillArchiveValidationError(
            "compressed_too_large", "Skill ZIP exceeds the compressed size limit")
        async with self._client(timeout=60.0) as client:
            async with client.stream("GET", path, params=params) as resp:
                resp.raise_for_status()
                declared = resp.headers.get("content-length", "")
                if declared.isdigit() and int(declared) > limit:
                    raise too_large
                body = bytearray()
                async for chunk in resp.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > limit:
                        raise too_large
                return bytes(body)

    async def export_skill_archive(self, name: str) -> dict:
        """Export a user skill ZIP into the sandbox workspace."""
        encoded_name = quote(name, safe="")
        try:
            return await self._post(f"/skills/{encoded_name}/export", timeout=60.0)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405}:
                raise
        return await self._legacy_export_skill_archive(name)

    async def install_skill(
        self,
        url: str | None = None,
        name: str | None = None,
        content: str | None = None,
    ) -> dict:
        """Install a skill in the container."""
        installed = await self._post(
            "/skills/install",
            timeout=90.0,
            json={"url": url, "name": name, "content": content},
        )
        self._invalidate_catalogue_cache()
        return installed

    async def upload_skill_archive(self, file_bytes: bytes, filename: str, name: str = "") -> dict:
        """Upload a skill archive (zip/tar/tar.gz/rar) to the container."""
        files = {"file": (filename, file_bytes)}
        data = {"name": name or ""}
        async with self._client(timeout=90.0) as client:
            url = f"{self.base_url}/skills/upload"
            resp = await client.post(url, files=files, data=data, headers=self._headers)
            if resp.status_code != 200:
                detail = resp.json().get("detail", resp.text) if resp.headers.get("content-type", "").startswith("application/json") else resp.text
                raise Exception(detail)
            installed = resp.json()
        self._invalidate_catalogue_cache()
        return installed

    async def uninstall_skill(self, name: str) -> dict:
        """Uninstall a skill from the container."""
        removed = await self._delete(f"/skills/{name}")
        self._invalidate_catalogue_cache()
        return removed

    # ---- MCP server management ----

    async def list_mcp_servers(self) -> list[dict]:
        """List all MCP servers configured in the container."""
        return await self._get("/mcp/servers")

    async def add_mcp_server(self, name: str, config: dict) -> dict:
        """Add a new MCP server configuration."""
        added = await self._post("/mcp/servers", json={"name": name, **config})
        self._invalidate_catalogue_cache()
        return added

    async def remove_mcp_server(self, name: str) -> dict:
        """Remove an MCP server configuration."""
        removed = await self._delete(f"/mcp/servers/{mcp_path_segment(name)}")
        self._invalidate_catalogue_cache()
        return removed

    async def connect_mcp(self, name: str) -> dict:
        """Connect to an MCP server."""
        try:
            return await self._post(f"/mcp/servers/{mcp_path_segment(name)}/connect")
        finally:
            self._invalidate_catalogue_cache()

    async def disconnect_mcp(self, name: str) -> dict:
        """Disconnect from an MCP server."""
        try:
            return await self._post(f"/mcp/servers/{mcp_path_segment(name)}/disconnect")
        finally:
            self._invalidate_catalogue_cache()

    async def list_mcp_tools(self) -> list[dict]:
        """List all tools from connected MCP servers."""
        return (await self.get_catalogue_projection())["mcp_tools"]

    async def call_mcp_tool(self, server: str, tool: str, arguments: dict) -> dict:
        """Call a tool on a connected MCP server.

        The budget here has to exceed the container's own per-server timeout,
        which defaults to 60s. When both were 60s the two expired together, so
        the container's explanation never made it back — the caller got a bare
        httpx.ReadTimeout, which stringifies to nothing.

        The container is the layer that knows which server it is talking to and
        what that server's limit is, so it should be the one to give up first.
        This is only a backstop against the container itself hanging. A remote
        call also costs two round trips under the per-operation session model
        (initialize, then the call), so 60s was not even the real ceiling.
        """
        return await self._post(
            f"/mcp/tools/{mcp_path_segment(server)}/{mcp_path_segment(tool)}",
            timeout=MCP_CALL_TIMEOUT_SECONDS,
            json={"arguments": arguments},
        )

    async def list_mcp_resources(self) -> list[dict]:
        """List all resources from connected MCP servers."""
        return (await self.get_catalogue_projection())["mcp_resources"]

    async def read_mcp_resource(self, server: str, uri: str) -> dict:
        """Read a specific MCP resource."""
        return await self._post("/mcp/resources/read", timeout=30.0, json={"server": server, "uri": uri})

    async def list_mcp_prompts(self) -> list[dict]:
        """List all prompts from connected MCP servers."""
        return await self._get("/mcp/prompts")

    async def get_mcp_prompt(self, server: str, name: str, arguments: dict | None = None) -> dict:
        """Get a specific MCP prompt."""
        return await self._post("/mcp/prompts/get", timeout=30.0, json={"server": server, "name": name, "arguments": arguments})

    async def refresh_mcp_server(self, name: str) -> dict:
        """Refresh tools/resources/prompts for a connected MCP server."""
        try:
            return await self._post(f"/mcp/servers/{mcp_path_segment(name)}/refresh", timeout=30.0)
        finally:
            self._invalidate_catalogue_cache()
