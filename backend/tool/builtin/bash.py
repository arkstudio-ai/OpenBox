"""Bash tool: execute shell commands in the sandbox with real-time output streaming."""
import asyncio
import re
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from core.log import create_logger
from agent.execution_space import IdleNotification
from tool.framework.tool import ToolResult, ToolContext, define_tool
from tool.framework.permission_subjects import PermissionSubjects

log = create_logger("tool.bash")


class _BashAborted(RuntimeError):
    """The owning Agent run stopped while its command stream was open."""


@dataclass(frozen=True)
class _IdleJudgment:
    notice: IdleNotification
    decision: str
    forced: bool = False


async def _iter_until_abort(
    stream: AsyncIterator[Any],
    abort: asyncio.Event,
    judge: Callable[[IdleNotification], Awaitable[str]],
):
    """Keep receiving output and Stop while the auxiliary idle judge runs.

    The generic tool scheduler deliberately drains already-dispatched external
    effects.  A shell process is locally cancellable, so waiting for it would
    make the Stop button appear broken.  Canceling the pending ``__anext__``
    closes SandboxClient's response; Action Server then kills the exact process
    group in its generator cleanup.

    A judge only describes the output observed when it started. New output or
    an exit invalidates it, even if its decision is ready in the same event-loop
    turn. At most one judge (including cancellation/billing settlement) exists;
    repeated idle notices do not queue more model calls behind a slow one.
    """
    iterator = stream.__aiter__()
    abort_task = asyncio.create_task(abort.wait())
    next_task: asyncio.Task | None = None
    judge_task: asyncio.Task | None = None
    judge_notice: IdleNotification | None = None
    judge_stale = False
    judge_forced = False
    idle_judge_count = 0
    command_exited = False

    def invalidate_judge():
        nonlocal judge_stale
        if judge_task is not None and not judge_stale:
            judge_stale = True
            # Cancel once: another cancellation could interrupt the provider's
            # shielded usage settlement. Its obsolete result is never applied.
            if not judge_task.done():
                judge_task.cancel()

    def check_judge_failure():
        if judge_task is not None and judge_task.done():
            if judge_task.cancelled() and judge_stale:
                return
            # Revocation must still reach the owning run when output made this
            # judgment stale, or when cancellation raced with the run fence.
            # A cancellation we did not request is also a run cancellation.
            judge_task.result()

    async def forced_kill():
        return "kill"

    try:
        while True:
            if abort.is_set():
                raise _BashAborted
            check_judge_failure()
            if judge_task is not None and judge_stale and judge_task.done():
                judge_task = None
            if next_task is None:
                next_task = asyncio.create_task(anext(iterator))
            pending = {next_task, abort_task}
            if judge_task is not None:
                pending.add(judge_task)
            await asyncio.wait(
                pending,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if abort.is_set():
                raise _BashAborted
            check_judge_failure()
            # Check the live task state, not just asyncio.wait's snapshot: the
            # stream may become ready alongside the judge's completion callback.
            if next_task.done():
                try:
                    chunk = next_task.result()
                except StopAsyncIteration:
                    return
                next_task = None
                if isinstance(chunk, IdleNotification):
                    if not command_exited and judge_task is None:
                        idle_judge_count += 1
                        judge_notice = chunk
                        judge_stale = False
                        judge_forced = idle_judge_count > MAX_IDLE_JUDGES
                        judge_task = asyncio.create_task(
                            forced_kill() if judge_forced else judge(chunk)
                        )
                    continue
                invalidate_judge()
                if isinstance(chunk, int):
                    command_exited = True
                else:
                    idle_judge_count = 0
                yield chunk
                continue
            if judge_task is not None and judge_task.done():
                completed_judge = judge_task
                judge_task = None
                if not judge_stale and not completed_judge.cancelled():
                    assert judge_notice is not None
                    yield _IdleJudgment(judge_notice, completed_judge.result(), judge_forced)
    finally:
        if next_task is not None and not next_task.done():
            next_task.cancel()
        if next_task is not None:
            await asyncio.gather(next_task, return_exceptions=True)
        invalidate_judge()
        try:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                await close()
        finally:
            abort_task.cancel()
            await asyncio.gather(abort_task, return_exceptions=True)
            if judge_task is not None:
                await asyncio.gather(judge_task, return_exceptions=True)
                check_judge_failure()


# The shipped Skill's shell entry points and the command produced by
# browser_action. An arbitrary shell command or a mention inside a heredoc
# must never start a browser. Custom wrappers can use explicit open_browser.
_BROWSER_COMMAND = re.compile(
    r"""^\s*cd\s+["']?/opt/openbox/skills/dev-browser/?["']?\s*(?:&&|;|\n)\s*"""
    r"""(?:timeout --signal=TERM --kill-after=3s \d+s\s+)?"""
    r"""(?:npx\s+(?:--no-install\s+)?tsx|(?:\./)?node_modules/\.bin/tsx)(?=\s|$)"""
)


class BashArgs(BaseModel):
    command: str = Field(description="The command to execute")
    timeout: int = Field(default=120, description="Optional timeout in seconds. Default 120s (2 minutes). Max 600s (10 minutes).")
    description: str = Field(default="", description="Description of what this command does")


MAX_STREAM_OUTPUT = 100_000  # Characters kept from each end of the output; the chat preview shows the first ones
IDLE_TIMEOUT = 60   # Seconds without output before triggering idle check
MAX_IDLE_JUDGES = 5  # Max LLM judgment calls before force kill (~5 min total idle)
MAX_TIMEOUT = 600   # Longest timeout a call may ask for (10 min)
JUDGE_OUTPUT_TOKENS = 4000  # Reasoning plus a one-word answer
#: The idle judge found a long-running server that had started; bash stopped it.
SERVER_STOPPED = (
    "\n[Stopped after {seconds}s: this looks like a server that started and kept running. "
    "bash returns only when its command ends, so the server is no longer running. To keep a "
    "server running, start it in the background (for example `nohup <command> > server.log 2>&1 &`) "
    "and read its log.]\n"
)

OUTPUT_OMITTED = "\n[... {chars} characters omitted from the middle of the output ...]\n"


class _Output:
    """What bash holds of a command's output: its first and its last ``limit`` characters.

    A command can print far more than the backend may hold (``yes``, ``cat``
    of a large log): 200 MiB of output used to take 416 MiB. The characters
    between the two ends are counted and dropped, and ``text`` marks where. As
    for any tool, the generic overflow (tool.framework.truncation) then bounds
    the result and keeps what it holds.
    """

    def __init__(self, limit: int):
        self.limit = limit
        self.head = ""
        self.omitted = 0
        self._tail: deque[str] = deque()
        self._tail_chars = 0

    @property
    def chars(self) -> int:
        """Characters received, dropped ones included."""
        return len(self.head) + self.omitted + self._tail_chars

    def add(self, text: str) -> None:
        if not self._tail and len(self.head) < self.limit:
            room = self.limit - len(self.head)
            self.head += text[:room]
            text = text[room:]
        if not text:
            return
        self._tail.append(text)
        self._tail_chars += len(text)
        excess = self._tail_chars - self.limit
        while excess > 0:
            first = self._tail[0]
            dropped = min(len(first), excess)
            if dropped == len(first):
                self._tail.popleft()
            else:
                self._tail[0] = first[dropped:]
            self._tail_chars -= dropped
            self.omitted += dropped
            excess -= dropped

    def last(self, chars: int) -> str:
        """The last ``chars`` characters held."""
        return ("".join(self._tail) if self.omitted else self.head + "".join(self._tail))[-chars:]

    def text(self) -> str:
        tail = "".join(self._tail)
        return self.head + (OUTPUT_OMITTED.format(chars=self.omitted) if self.omitted else "") + tail


# Protected commands: they would cut the backend off from the sandbox, whose
# Action Server is the only channel between them. Each check takes the first
# command word of a segment (the text between two "|" or ";") and searches
# forward from it, so a long command costs linear time; one regular expression
# per check backtracked quadratically (48K characters took seconds on the
# backend's event loop) and judged the same commands.
_SEGMENT = re.compile(r"[|;]")


def _in_a_segment(*chain: str) -> Callable[[str, list[str]], bool]:
    """Within one segment, each pattern matches after the previous one, the first at its first match.

    The earliest match leaves the most room for the rest, so one forward pass
    finds a match whenever any order of matches exists.
    """
    patterns = [re.compile(pattern, re.IGNORECASE) for pattern in chain]

    def check(command: str, segments: list[str]) -> bool:
        for segment in segments:
            position = 0
            for pattern in patterns:
                match = pattern.search(segment, position)
                if match is None:
                    break
                position = match.end()
            else:
                return True
        return False
    return check


_LSOF = re.compile(r"\blsof\b", re.IGNORECASE)
_PORT = re.compile(r"\b8000\b", re.IGNORECASE)
_PIPED_KILL = re.compile(r"\s*(xargs\s+)?kill", re.IGNORECASE)


def _lsof_port_kill(command: str, segments: list[str]) -> bool:
    """``lsof ... 8000`` in one pipeline stage, piped on that line into kill (``| xargs kill``)."""
    reaches_pipe = False  # an `lsof ... 8000` reaches, on its line, the "|" before this stage
    for stage in command.split("|"):
        if reaches_pipe and _PIPED_KILL.match(stage):
            return True
        lsof, port = _LSOF.search(stage), None
        if lsof is not None:
            for port in _PORT.finditer(stage, lsof.end()):
                pass
        reaches_pipe = ((port is not None and "\n" not in stage[port.end():])
                        or (reaches_pipe and "\n" not in stage))
    return False


_SHUTDOWN = re.compile(r"\b(shutdown|poweroff|halt)\b", re.IGNORECASE)
_PROTECTED_COMMANDS: list[tuple[Callable[[str, list[str]], bool], str]] = [
    (_in_a_segment(r"\bkill\b", r"\s1\b"),
     "Blocked: cannot kill PID 1 (container init process)"),
    (_in_a_segment(r"\bkill\b", r"\s-1\b"),
     "Blocked: cannot send signals to all processes"),
    (_in_a_segment(r"\b(pkill|killall)\b", r"\b(python[23]?|uvicorn|action_server)\b"),
     "Blocked: killing python/uvicorn/action_server would destroy the sandbox execution interface"),
    (_in_a_segment(r"\bfuser\b", r"-k", r"\b8000\b"),
     "Blocked: cannot kill processes on port 8000 (sandbox communication port)"),
    (_in_a_segment(r"\bfuser\b", r"\b8000\b", r"-k"),
     "Blocked: cannot kill processes on port 8000 (sandbox communication port)"),
    (_lsof_port_kill,
     "Blocked: cannot kill processes on port 8000 (sandbox communication port)"),
    (_in_a_segment(r"\b(rm|mv)\b", r"/opt/action_server"),
     "Blocked: cannot modify /opt/action_server (sandbox execution interface)"),
    (lambda command, segments: _SHUTDOWN.search(command) is not None,
     "Blocked: cannot shut down the container"),
]


def _check_protected_command(command: str) -> str | None:
    """Return error message if command would damage sandbox communication, None if safe."""
    segments = _SEGMENT.split(command)
    return next((message for check, message in _PROTECTED_COMMANDS if check(command, segments)), None)


async def _judge_idle_command(
    command: str,
    recent_output: str,
    idle_seconds: int,
    total_seconds: int,
    ctx: ToolContext | None = None,
) -> str:
    """Ask LLM whether an idle command should be killed or kept waiting.

    Returns: "kill", "wait", or "success". Only a clear answer kills: an
    empty or unreadable reply, or a failed call, keeps waiting, and
    ``MAX_IDLE_JUDGES`` bounds how long that can go on.
    """
    from agent.model.llm import complete
    from agent.model.profile import model_profile
    from core.config import get_config

    model_id = get_config().model
    # The configured model is usually a reasoning model. Its reasoning tokens
    # count against max_tokens, so a budget of a few tokens left no visible
    # answer at all. Ask for its lightest effort and leave room to think.
    variants = model_profile(model_id).reasoning.variants
    variant = next((name for name in ("none", "off", "minimal", "low") if name in variants), None)

    prompt = f"""A shell command has been running with no output for {idle_seconds} seconds (total runtime: {total_seconds}s).

Command: {command}

Last output (tail):
{recent_output[-1000:] if recent_output else "(no output)"}

Classify this situation. Reply with ONLY one word:
- "wait" — command is likely still working (compiling, installing, downloading), just slow
- "kill" — command appears stuck, hung, or is in a state that won't progress
- "success" — command is a long-running server/service that has already started successfully

Reply with one word only: wait, kill, or success"""

    log.info(f"[LLM Judge] Calling model={model_id} for command='{command[:60]}' idle={idle_seconds}s total={total_seconds}s")

    try:
        reply = await complete(model_id, ctx or ToolContext(), [{"role": "user", "content": prompt}],
                               billing_kind="bash_judge", variant=variant, max_output_tokens=JUDGE_OUTPUT_TOKENS)
        raw_answer = reply.text.strip()
        # A reasoning block cut off by the token limit has no closing tag.
        answer = re.sub(r"<think>[\s\S]*?(?:</think>|$)\s*", "", raw_answer).strip().lower()
        named = set(re.findall(r"\b(wait|kill|success)\b", answer))
        log.info(f"[LLM Judge] Raw response: '{raw_answer[:200]}' → parsed: {sorted(named)}")
        if len(named) == 1:
            return named.pop()
        log.warning(f"[LLM Judge] No clear answer in '{answer[:200]}', keeping the command running")
        return "wait"
    except Exception as e:
        from agent.run_fence import LeaseLostError
        from agent.run_fence import RunRevoked
        if isinstance(e, (LeaseLostError, RunRevoked)):
            raise
        log.warning(f"[LLM Judge] LLM call failed, keeping the command running: {e}")
        return "wait"


async def _stop(processes, pid: int, timeout: int) -> str:
    """Kill an idle command; "" once done, else a note saying it may still be running."""
    try:
        await processes.kill_command(pid)
        return ""
    except Exception as exc:
        from agent.run_fence import LeaseLostError
        from agent.run_fence import RunRevoked
        if isinstance(exc, (LeaseLostError, RunRevoked)):
            raise
        log.warning(f"Failed to kill process {pid}: {type(exc).__name__}: {exc}")
        return (f"\n[Could not stop the idle process ({type(exc).__name__}); it may still be running "
                f"until its {timeout}s timeout]\n")


async def execute(args: BashArgs, ctx: ToolContext) -> ToolResult:
    """Execute a shell command in the sandbox with real-time output streaming."""
    blocked = _check_protected_command(args.command)
    if blocked:
        return ToolResult(
            title="command blocked",
            output=blocked,
            metadata={"exit_code": 1, "blocked": True},
        )

    processes = ctx.processes
    browser_note = ""
    # Prepare only the desktop on which this command will actually execute:
    # the runner must run on the call's sandbox (agent.execution_space.space_of),
    # whose own client the browser preparation drives.
    from agent.execution_space import space_of
    if (_BROWSER_COMMAND.match(args.command) and space_of(processes) is ctx.sandbox
            and callable(getattr(ctx.sandbox, "desktop_lease", None))):
        from agent.run_fence import LeaseLostError
        from agent.run_fence import RunRevoked
        from sandbox.browser import ensure_browser
        from sandbox.diag import summarize_error
        from session.browser_pref import get_browser_mode, relay_mode

        await ctx.assert_run_current()
        try:
            preference = await get_browser_mode(ctx.user_id)
            state = await ensure_browser(ctx.sandbox, ctx.session_id, relay_mode(preference))
        except (LeaseLostError, RunRevoked):
            raise
        except Exception as exc:
            from agent.extensions import stops_tool_call
            if stops_tool_call(exc):
                raise
            return ToolResult(title="Browser command not sent",
                output=f"Managed browser preparation failed. The requested script did not run. {summarize_error(exc)}",
                metadata={"error": True, "failure_code": "browser_not_ready"})
        mode = state["mode"]
        browser_note = f"Managed browser: {mode} (preference: {preference}). "
        if mode == "local":
            from sandbox.browser import is_headless
            if is_headless(state.get("chrome")):
                browser_note += "Headless cloud Chrome uses an isolated profile, separate from the graphical desktop's logins."
            else:
                browser_note += "Cloud Chrome on the desktop, with its own login sessions."
        else:
            browser_note += "The user's own Chrome, with their login sessions."
        await ctx.assert_run_current()

    # The Action Server ends the command at the call's timeout (at most
    # MAX_TIMEOUT). Before that, a command silent for IDLE_TIMEOUT seconds is
    # shown to the idle judge, which may stop it early.
    timeout = min(max(args.timeout, 1), MAX_TIMEOUT)
    collected = _Output(MAX_STREAM_OUTPUT)
    try:
        exit_code = 0
        stream_output_complete = None
        output_incomplete_reason = None

        async def judge(notice: IdleNotification) -> str:
            log.info(f"Idle detected ({notice.idle_seconds}s), asking LLM to judge: {args.command[:80]}")
            return await _judge_idle_command(
                command=args.command,
                recent_output=collected.last(2000),
                idle_seconds=notice.idle_seconds,
                total_seconds=notice.total_seconds,
                ctx=ctx,
            )

        stream = processes.execute_stream(
            command=args.command,
            timeout=timeout,
            idle_timeout=IDLE_TIMEOUT,
            workdir=ctx.workdir,
        )
        async with aclosing(_iter_until_abort(stream, ctx.abort, judge)) as events:
            async for chunk in events:
                if isinstance(chunk, _IdleJudgment):
                    notice, decision = chunk.notice, chunk.decision
                    if chunk.forced:
                        log.info(f"Force killing idle process (pid={notice.pid}): {args.command[:80]}")
                        collected.add(await _stop(processes, notice.pid, timeout) or (
                            f"\n[Process killed: idle too long ({notice.idle_seconds}s no output)]\n"))
                        await ctx.update_output(collected.text())
                    elif decision in ("kill", "success"):
                        log.info(f"LLM idle judgment: {decision}")
                        # bash returns when its command ends and the Action Server
                        # stops a command nobody reads, so a server that started
                        # in the foreground is stopped too: say so.
                        stopped = (SERVER_STOPPED.format(seconds=notice.total_seconds) if decision == "success"
                                   else f"\n[Process killed (idle) after {notice.total_seconds}s]\n")
                        collected.add(await _stop(processes, notice.pid, timeout) or stopped)
                        await ctx.update_output(collected.text())
                    else:
                        log.info(f"LLM idle judgment: {decision}")
                        await ctx.update_output(
                            collected.text() + f"\n[Waiting... no output for {notice.idle_seconds}s]\n"
                        )
                elif isinstance(chunk, int):
                    exit_code = int(chunk)
                    stream_output_complete = getattr(chunk, "output_complete", None)
                    output_incomplete_reason = getattr(chunk, "output_incomplete_reason", None)
                else:
                    previewed = collected.chars <= collected.limit
                    collected.add(chunk.content)
                    # Push incremental update to frontend
                    if collected.chars <= collected.limit:
                        await ctx.update_output(collected.head)
                    else:
                        # The chat preview has a size budget, but observed stdout
                        # remains part of the execution history after that point:
                        # the call's output stream records each further chunk as
                        # appended text, never the whole output again. The first
                        # such chunk brings the output before it, all still held.
                        from trajectory.tool_output import output_stream
                        await output_stream(ctx, "bash").append(
                            chunk.content, output=collected.text() if previewed else None)

        from agent.recording import retain_full_output
        output = collected.text()
        retain_full_output(ctx, output)
        output_truncated = collected.omitted > 0
        if stream_output_complete is False:
            output += (
                "\n[Command exited, but its output is incomplete: the output pipes did not "
                "close before the drain deadline. Do not infer missing files or rerun the "
                "command from this result. Read the specific expected file with the read "
                "tool, or inspect the process/log of an intentionally backgrounded job.]"
            )

        return ToolResult(
            title=f"exit code: {exit_code}",
            output=f"{browser_note}\n{output}" if browser_note else output,
            metadata={"exit_code": exit_code,
                      "stream_output_complete": stream_output_complete,
                      "output_complete": False if output_truncated else stream_output_complete,
                      "output_truncated": output_truncated,
                      "output_incomplete_reason": output_incomplete_reason},
        )

    except _BashAborted:
        output = collected.text() + "\n[Process stopped before completion]\n"
        await ctx.update_output(output)
        return ToolResult(
            title="command stopped",
            output=output,
            metadata={
                "exit_code": -9,
                "error": True,
                "failure_code": "tool_aborted",
            },
        )
    except Exception as exc:
        from agent.run_fence import LeaseLostError
        from agent.run_fence import RunRevoked
        from sandbox.client import refused_before_send
        if isinstance(exc, (LeaseLostError, RunRevoked)):
            raise
        refused = refused_before_send(exc) or ""
        if refused.startswith("POST ") and refused.endswith("/execute_stream"):
            # Authorization, admission or a precondition refused the request
            # before it left this process: the command was never sent, so its
            # outcome is known. Only a stream lost after sending is unknown.
            code = getattr(exc, "code", None) or type(exc).__name__
            return ToolResult(
                title="command not sent",
                output=f"The command was not sent to the sandbox, so this call did not run it "
                       f"({code}: {str(exc)[:300]}). Resolve that before trying again.",
                metadata={"error": True, "failure_code": "command_not_sent", "refusal_code": str(code)[:64]},
            )
        # A broken stream is not evidence that the remote command never ran.
        # Reissuing it through /execute can duplicate an irreversible action.
        return ToolResult(
            title="command outcome unknown",
            output=collected.text() + "\nThe command stream was interrupted. Inspect the current state before retrying; the command was not sent again.",
            metadata={"error": True, "outcome_unknown": True, "failure_code": "command_stream_interrupted"},
        )


BASH_DESCRIPTION = """\
Execute a shell command in the current sandbox project directory and stream its
output. Use this for terminal-only operations; use the dedicated file tools for
reading, searching, editing, or writing files, and respond directly instead of
using shell output for conversation.

On a managed cloud desktop, use $TMPDIR for reproducible intermediates such as
download copies, extracted frames, shot previews, and raw concatenations. Copy
cached inputs to $TMPDIR before editing them. Keep project plans and drafts in
the project, and write final exports under $OPENBOX_PENDING_ROOT before sharing.

Quote paths containing spaces. The timeout defaults to 120 seconds and is
capped at 600 seconds. Long output may be truncated; inspect the full artifact
with the file tools. Run independent commands as separate parallel calls, and
join dependent commands with `&&` so failure stops the sequence.

Sandbox safety: never stop, replace, or modify the action server, its port, or
PID 1; protected commands are blocked. Do not expose secrets in commands or
output.

Git safety: commit or push only when the user explicitly requests it. Review
status and diffs first and include only intended files. Never change git config,
skip hooks, use interactive flags, or run destructive/force operations without
explicit authorization. Prefer a new commit; amend only when explicitly asked,
the commit is yours, and it has not been pushed. Never force-push a protected
branch."""

bash_tool = define_tool(
    "bash",
    execution_service="processes",
    description=BASH_DESCRIPTION,
    parameters=BashArgs,
    execute=execute,
    permission_subjects=PermissionSubjects(targets=lambda args, workdir: [args.get("command", "")]),
    persisted_metadata=frozenset({"exit_code"}),
)
