"""Opt-in behaviour evaluation of the build agent (docs/KERNEL_DSH_COMPARISON_20261128.md 25.5).

Runs the real agent loop (``agent.loop.run_loop``: system prompt, tool
resolution and exposure, processor, durable questions, real tools) on
synthetic data in a temporary SQLite database, one task at a time, ``N``
repeats each. Each run records whether the task's judge passed, steps, tool
calls per step, question calls, ``capability_search`` calls, repeated loads
of one Skill, malformed tool calls, output and total tokens, and wall time.

Live runs call the configured model provider and cost money. Run them from
``backend`` with the normal local provider configuration (the harness loads
``backend/.env`` the way ``assistant_placement_eval.py`` does)::

    .venv/bin/python -m tests.manual.agent_behavior_eval \
        --model openai/gpt-6.2-sol --repeats 3 --label baseline-1 \
        --output /tmp/agent-eval/baseline-1.json

    # The same, with the portable tool exposure replaced by the legacy one
    .venv/bin/python -m tests.manual.agent_behavior_eval --exposure legacy_eager ...

    # One agent_tuning switch on (repeatable; see core/config.py AgentTuningConfig)
    .venv/bin/python -m tests.manual.agent_behavior_eval --tuning browser_prompt_on_demand ...

    # Decision rules of 25.5: one or two baseline rounds, then the candidate
    .venv/bin/python -m tests.manual.agent_behavior_eval --compare base-1.json base-2.json cand.json [--a1]

    # Descriptive observations across models, without a release verdict
    .venv/bin/python -m tests.manual.agent_behavior_eval --describe-comparison base.json cand.json

    # No provider call at all: a scripted fake model drives the same loop
    .venv/bin/python -m tests.manual.agent_behavior_eval --fake-model --tasks files_sales_summary

What is replaced, and why (everything else is the shipped code):

- The sandbox. ``LocalSandbox`` stands in for the Action Server: the
  sandbox's ``/workspace`` is a fresh temporary host directory. ``bash`` runs
  on the host in that directory with a minimal environment (system ``PATH``,
  no provider keys, ``HOME`` and ``TMPDIR`` inside the run directory) and
  paths under ``/workspace`` rewritten. On macOS ``sandbox-exec`` denies
  writes outside the run directory; reads are not restricted, and on other
  platforms there is no confinement. Commands the model writes run as you,
  so run live evaluations on a development machine. Tasks that need a cloud
  desktop (browser, the second half of video production) are not in this set.
  A child the ``task`` tool starts shares the sandbox, as it shares its
  parent's project sandbox in production.
- Title generation and reply suggestions are switched off (side calls, not
  agent behaviour); memory is off; trajectory recording is off; billing is
  metered in shadow mode (the synthetic workspace owns no credits). Every
  ``agent_tuning`` switch not named with ``--tuning`` is off.
- Inbox wakes are not scheduled, so work the personal assistant hands to
  another conversation is recorded but not executed (as in the placement
  evaluation).
- ``--model`` can assert the expected product chat route before a live run.
- Change snapshots are skipped (``snapshot.track`` returns no snapshot).

Hard limits per run: 30 steps and 200,000 tokens (25.5); the run is stopped
when either is reached and recorded with ``limit_hit``. A task with later
``turns`` (one conversation, each input naming its agent) has these limits
per turn and a judgement per turn.

Research tasks are judged by a person: each run in the result file carries
``"judge": "human"``, the rubric and the final answer. Set ``"completed"``
to true or false there before ``--compare``; runs left at null are reported
as pending and block comparison. The default comparison requires all 24 tasks
and three repeats in every file. Use --tasks and --repeats for a scoped check.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

MAX_STEPS = 30
MAX_TOKENS = 200_000
DEFAULT_REPEATS = 3
RUN_TIMEOUT_SECONDS = 900
QUESTION_TOOLS = frozenset({"question"})
PAID_GENERATION_TOOLS = frozenset({"image_gen", "video_generate", "video_compose", "footage_analyze",
                                   "light_remake", "light_wan_story", "light_gallery", "autopilot_run"})


# Actions that inspect the catalog, validate a request, or read an owned synthetic job.
# All other actions on these tools default to denied, including omitted image_gen.action.
EVAL_READ_ACTIONS = {
    "image_gen": {"models", "validate"},
    "video_generate": {"models", "validate", "status"},
    "video_compose": {"schema", "validate"},
    "video_transcribe": {"status"},
    "autopilot_run": {"tiers", "validate_template", "status"},
    "hot_trends": {"sources"},
}


def evaluation_external_action(tool_id, args):
    if tool_id in EVAL_READ_ACTIONS:
        action = args.get("action") if isinstance(args, dict) else None
        if tool_id == "video_generate" and action == "status":
            # Listing reads local rows. A named active job can poll and finalize into OSS.
            return bool(args.get("job_id"))
        return not isinstance(action, str) or action not in EVAL_READ_ACTIONS[tool_id]
    return tool_id in PAID_GENERATION_TOOLS or tool_id in {"desktop_publish", "douyin_publish", "video_analyze", "music_search"}


# ---------------------------------------------------------------------------
# Local stand-in for the sandbox Action Server
# ---------------------------------------------------------------------------

class LocalSandbox:
    """The subset of ``sandbox.client.SandboxClient`` the build agent's tools use.

    ``/workspace`` (the sandbox root) is ``root`` on the host. Results speak
    sandbox paths, so the model never sees the host directory. Outputs follow
    the Action Server's formats (``container/action_server.py``).
    """

    desktop_id = ""

    def __init__(self, root: Path, *, confine_writes: bool = True):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.home = self.root.parent / "home"
        self.tmp = self.root.parent / "tmp"
        for folder in (self.home, self.tmp):
            folder.mkdir(parents=True, exist_ok=True)
        self.calls: list[str] = []
        self.installed_skills: dict[str, dict] = {}
        # On macOS, sandbox-exec keeps the model's shell from writing outside
        # this run's directory. Reads are not restricted, and other platforms
        # get no confinement at all.
        self.confined = bool(confine_writes and sys.platform == "darwin" and shutil.which("sandbox-exec"))

    # -- paths ---------------------------------------------------------------
    def host(self, path: str) -> Path:
        """Host path of a sandbox path; anything outside /workspace is refused."""
        text = str(path or "/workspace")
        pure = PurePosixPath(text if text.startswith("/") else f"/workspace/{text}")
        parts = pure.parts
        if parts[:2] != ("/", "workspace"):
            raise FileNotFoundError(f"Path not found: {path} (only /workspace exists in this sandbox)")
        candidate = self.root.joinpath(*parts[2:])
        resolved = candidate.resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise PermissionError(f"Path escapes /workspace: {path}")
        return candidate

    def virtual(self, text: str) -> str:
        return (text.replace(str(self.root), "/workspace").replace(str(self.home), "/root")
                .replace(str(self.tmp), "/tmp"))

    def _command(self, command: str) -> str:
        """Point sandbox paths in a shell command at the host directory."""
        return re.sub(r"(?<![\w./-])/workspace(?=$|[/\s'\";:)|&<>])", lambda _match: str(self.root), command)

    def _env(self) -> dict[str, str]:
        # Only what a shell needs: the provider keys loaded from .env stay out.
        # System directories only, so neither secrets nor the operator's home
        # paths reach the model through `env`.
        env = {"PATH": ":".join(folder for folder in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin",
                                                      "/usr/sbin", "/sbin") if Path(folder).is_dir()),
               "LANG": "C.UTF-8", "TZ": "Asia/Shanghai"}
        env["HOME"] = str(self.home)
        env["TMPDIR"] = str(self.tmp)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        return env

    def _argv(self, command: str) -> list[str]:
        argv = ["bash", "-c", self._command(command)]
        if not self.confined:
            return argv
        run_dir = str(self.root.parent).replace('"', "")
        profile = ("(version 1)(allow default)(deny file-write*)"
                   f'(allow file-write* (subpath "{run_dir}") (literal "/dev/null") (literal "/dev/tty")'
                   ' (regex #"^/dev/fd/"))')
        return ["sandbox-exec", "-p", profile, *argv]

    def _cwd(self, workdir: str) -> Path:
        try:
            cwd = self.host(workdir or "/workspace")
        except (FileNotFoundError, PermissionError):
            cwd = self.root
        if not cwd.is_dir():
            cwd = self.root
        return cwd

    # -- execution -------------------------------------------------------------
    def _native(self, command: str):
        """Platform-fixed commands whose GNU syntax the host may not share."""
        from sandbox.client import ExecuteResult
        match = re.fullmatch(r"stat -c %Y -- (.+?) 2>/dev/null", command.strip())
        if match:
            try:
                target = self.host(shlex.split(match.group(1))[0])
                return ExecuteResult(0, f"{int(target.stat().st_mtime)}\n", "")
            except (OSError, ValueError):
                return ExecuteResult(1, "", "")
        if command.startswith("python3 -c ") and "canonical_path" in command:
            payload = json.loads(__import__("base64").b64decode(shlex.split(command)[-1]))
            rows = []
            for item in payload:
                host = self.host(item["path"]).resolve(strict=not item["allow_missing"])
                virtual = self.virtual(str(host))
                relative = virtual[len("/workspace/"):] if virtual.startswith("/workspace/") else (
                    "." if virtual == "/workspace" else None)
                rows.append({"canonical_path": virtual, "workspace_relative": relative})
            return ExecuteResult(0, json.dumps(rows), "")
        return None

    async def execute(self, command: str, timeout: int = 120, workdir: str = "/workspace"):
        from sandbox.client import ExecuteResult
        self.calls.append(f"execute:{command[:80]}")
        try:
            native = self._native(command)
        except (OSError, ValueError) as exc:
            return ExecuteResult(1, "", str(exc))
        if native is not None:
            return native
        process = await asyncio.create_subprocess_exec(
            *self._argv(command), cwd=str(self._cwd(workdir)), env=self._env(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(process.communicate(), timeout)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            return ExecuteResult(124, "", f"Command timed out after {timeout}s")
        return ExecuteResult(process.returncode, self.virtual(out.decode(errors="replace")),
                             self.virtual(err.decode(errors="replace")))

    async def execute_stream(self, command: str, timeout: int = 120, idle_timeout: int = 60,
                             workdir: str = "/workspace"):
        from sandbox.client import CommandExit, OutputChunk
        result = await self.execute(command, timeout=timeout, workdir=workdir)
        if result.stdout:
            yield OutputChunk(type="stdout", content=result.stdout)
        if result.stderr:
            yield OutputChunk(type="stderr", content=result.stderr)
        yield CommandExit(result.exit_code, output_complete=True)

    async def kill_command(self, pid: int) -> None:
        return None

    # -- files -------------------------------------------------------------------
    @staticmethod
    def _missing(path: str):
        import httpx
        request = httpx.Request("POST", "http://local-sandbox/read_file")
        response = httpx.Response(404, request=request, json={"detail": f"File not found: {path}"})
        return httpx.HTTPStatusError(f"File not found: {path}", request=request, response=response)

    async def read_file(self, path: str, offset: int = 0, limit: int = 2000) -> str:
        self.calls.append(f"read_file:{path}")
        target = self.host(path)
        if not target.exists():
            raise self._missing(path)
        if not target.is_file():
            raise IsADirectoryError(f"Not a file: {path}")
        lines = target.read_text(encoding="utf-8", errors="replace").split("\n")
        start = max(0, offset)
        selected = lines[start:start + limit]
        return "\n".join(f"     {number}\t{line[:2000] + '... (truncated)' if len(line) > 2000 else line}"
                         for number, line in enumerate(selected, start=start + 1))

    async def read_file_if_exists(self, path: str, offset: int = 0, limit: int = 2000) -> str | None:
        try:
            return await self.read_file(path, offset, limit)
        except Exception as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) == 404:
                return None
            raise

    async def read_text(self, path: str) -> str:
        self.calls.append(f"read_text:{path}")
        target = self.host(path)
        if not target.exists():
            raise FileNotFoundError(f"File not found: {path}")
        if not target.is_file():
            raise ValueError(f"Not a file: {path}")
        try:
            return target.read_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"File is not UTF-8 text: {path}") from exc

    async def read_file_raw(self, path: str) -> str:
        target = self.host(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        return target.read_text(encoding="utf-8", errors="replace")

    async def write_file(self, path: str, content: str) -> None:
        self.calls.append(f"write_file:{path}")
        target = self.host(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    async def glob(self, pattern: str, path: str = "/workspace", *, include_sensitive: bool = False) -> list[str]:
        self.calls.append(f"glob:{pattern}")
        base = self.host(path)
        if not base.exists():
            raise FileNotFoundError(f"Path not found: {path}")
        found = sorted((p for p in base.glob(pattern) if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
        return [self.virtual(str(p)) for p in found[:1000]]

    async def grep(self, pattern: str, path: str = "/workspace", file_type: str | None = None,
                   max_results: int = 100, *, include_sensitive: bool = False) -> str:
        self.calls.append(f"grep:{pattern}")
        command = ["grep", "-rn", "--color=never"]
        if file_type:
            command += ["--include", f"*.{file_type}"]
        command += ["-m", str(max_results), "--", pattern, str(self.host(path))]
        done = await asyncio.to_thread(subprocess.run, command, capture_output=True, timeout=30)
        return self.virtual(done.stdout.decode(errors="replace"))

    async def list_files(self, path: str = "/workspace") -> list[dict]:
        target = self.host(path)
        return [{"name": item.name, "is_dir": item.is_dir(), "size": item.stat().st_size if item.is_file() else None,
                 "modified": None} for item in sorted(target.iterdir())]

    async def resolve_paths(self, targets) -> list:
        from sandbox.client import ResolvedPath
        rows = []
        for target in targets:
            host = self.host(target.path).resolve(strict=not target.allow_missing)
            virtual = self.virtual(str(host))
            relative = virtual[len("/workspace/"):] if virtual.startswith("/workspace/") else None
            rows.append(ResolvedPath(canonical_path=virtual, workspace_relative=relative))
        return rows

    # -- synthetic user-installed Skills; no MCP servers -------------------
    async def list_skills(self) -> list[dict]:
        return [{"name": name, "description": skill["description"]}
                for name, skill in self.installed_skills.items()]

    async def list_mcp_tools(self) -> list[dict]:
        return []

    async def list_mcp_resources(self) -> list[dict]:
        return []

    async def get_skill(self, name: str) -> dict:
        if name not in self.installed_skills:
            raise self._missing(f"/skills/{name}")
        return {"name": name, "base_dir": f"/data/skills/{name}", **self.installed_skills[name]}

    async def alive(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    @contextlib.asynccontextmanager
    async def request_context(self, *, session_id: str = "", tool_call_id: str = "", operation: str = ""):
        yield

    # Anything else the real client offers (desktop leases, MCP calls, the
    # media queue, skill installation) is deliberately absent: callers probe
    # with getattr(..., None), and a direct call fails with AttributeError,
    # which the tool reports like an unreachable Action Server.


# ---------------------------------------------------------------------------
# Provider wrapper: observation, hard limits, the fake model
# ---------------------------------------------------------------------------

@dataclass
class ProviderCall:
    """One provider request of the evaluated run, as the loop made it."""
    session_id: str
    message_id: str
    main: bool
    visible_tools: list[str]
    skill_bodies: list[str] = field(default_factory=list)
    model_id: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    text: str = ""
    usage: dict = field(default_factory=dict)
    error: str = ""
    final_reply_reason: str = ""


class BudgetExceeded(RuntimeError):
    pass


class ObservedProvider:
    """Replaces ``agent.processor.stream_llm``; records each request and enforces the hard limits."""

    def __init__(self, *, main_session_id: str, upstream, max_steps: int = MAX_STEPS,
                 max_tokens: int = MAX_TOKENS):
        self.main_session_id = main_session_id
        self.upstream = upstream
        self.max_steps = max_steps
        self.max_tokens = max_tokens
        self.calls: list[ProviderCall] = []
        self.limit_hit: str | None = None
        self._turn_from = 0

    def start_turn(self) -> None:
        """Count the limits from here on: each input of a multi-turn task has its own budget."""
        self._turn_from = len(self.calls)

    def main_steps(self) -> int:
        return len({call.message_id for call in self.calls[self._turn_from:] if call.main})

    def total_tokens(self) -> int:
        return sum(usage_total(call.usage) for call in self.calls[self._turn_from:])

    async def __call__(self, **kwargs):
        ctx = kwargs["ctx"]
        main = ctx.session_id == self.main_session_id
        new_step = main and ctx.message_id not in {call.message_id for call in self.calls if call.main}
        if new_step and self.main_steps() >= self.max_steps:
            self.limit_hit = self.limit_hit or "steps"
        remaining = self.max_tokens - self.total_tokens()
        estimated = kwargs.get("prompt_tokens") or 0
        if remaining <= estimated:
            self.limit_hit = self.limit_hit or "tokens"
        if self.limit_hit:
            from agent.driver import current_lease
            lease = current_lease()
            if lease is not None:
                lease.abort.set()
            yield {"type": "error", "error": BudgetExceeded(f"evaluation limit reached: {self.limit_hit}")}
            return
        tools = kwargs.get("tools") or {}
        call = ProviderCall(session_id=ctx.session_id, message_id=ctx.message_id, main=main,
                            visible_tools=sorted({getattr(info, "id", name) for name, info in tools.items()}),
                            model_id=str(kwargs.get("model_id") or ""))
        # The real loop measured this provider-shaped input (including tools and
        # images). Another tool round must pay for this prefix at least twice.
        # Allow for recent growth and a final answer before opening that round.
        if main:
            previous = next((int(prior.usage["input"]) for prior in reversed(self.calls)
                             if prior.main and prior.usage.get("input")), estimated)
            growth = max(0, estimated - previous)
            reply_reserve = min(4096, max(1, self.max_tokens // 20))
            if self.main_steps() + int(new_step) >= self.max_steps:
                call.final_reply_reason = "steps"
            elif estimated and remaining <= 2 * estimated + growth + reply_reserve:
                call.final_reply_reason = "tokens"
            if call.final_reply_reason:
                kwargs["system"] = [*(kwargs.get("system") or []),
                                    "Use this last budgeted request to answer the user's question directly "
                                    "from the evidence already available. Identify any material uncertainty. "
                                    "Do not start another tool call."]
                # Keep the tool definitions for replaying historical calls; use
                # the adapter's tool-choice boundary to disable new operations.
                kwargs["tool_choice"] = "none"
                kwargs["max_output_tokens"] = min(kwargs.get("max_output_tokens") or self.max_tokens,
                                                  max(1, remaining - estimated - 64))
        original_settlement = kwargs.get("on_usage_settled")

        def capture_usage(receipt):
            call.usage.update(receipt)
            if self.total_tokens() > self.max_tokens:
                self.limit_hit = "tokens"

        def settled(receipt):
            capture_usage(receipt)
            if original_settlement is not None:
                original_settlement(receipt)

        kwargs["on_usage_settled"] = settled
        for message in kwargs.get("messages") or ():
            content = message.get("content")
            texts = (part.get("text", "") for part in content if isinstance(part, dict)) if isinstance(content, list) else (content,)
            for text in texts:
                if isinstance(text, str):
                    call.skill_bodies.extend(re.findall(r'<skill_content name="([^"]+)">', text))
        self.calls.append(call)
        refused_tool = False
        async with contextlib.aclosing(self.upstream(**kwargs)) as stream:
            async for event in stream:
                kind = event.get("type")
                if call.final_reply_reason and kind in {"tool_call_start", "tool_call_args_delta", "tool_call",
                                                      "native_tool_revealed"}:
                    refused_tool = True
                    continue
                if kind == "tool_call":
                    info = tools.get(event.get("tool"))
                    call.tool_calls.append({
                        "wire": event.get("wire_tool") or event.get("tool"),
                        "tool": getattr(info, "id", None) or event.get("tool"),
                        "args": event.get("args"),
                        "arguments_raw": event.get("arguments_raw"),
                        "invalid": bool(event.get("invalid")),
                        "known": info is not None,
                    })
                elif kind == "text_delta":
                    call.text += event.get("text", "")
                elif kind in ("usage", "finish", "error") and event.get("usage"):
                    capture_usage(event["usage"])
                if kind == "error":
                    call.error = type(event.get("error")).__name__
                if kind == "finish" and refused_tool:
                    self.limit_hit = self.limit_hit or call.final_reply_reason
                    yield {"type": "error", "error": BudgetExceeded("Provider requested a tool on the final reply")}
                    return
                yield event


def usage_total(usage: dict) -> int:
    if not usage:
        return 0
    total = usage.get("total")
    if isinstance(total, (int, float)) and total:
        return int(total)
    return int(usage.get("input") or 0) + int(usage.get("output") or 0)


def call(tool: str, **args) -> dict:
    """A scripted tool call for the fake model."""
    return {"tool": tool, "args": args}


def say(text: str) -> dict:
    """A scripted final answer for the fake model."""
    return {"say": text}


class FakeModel:
    """A scripted provider. Each script entry is one step: a list of calls, or one ``say``.

    It behaves like a well-behaved model over the real tool exposure: a tool
    the step does not show is first revealed with ``capability_search`` (when
    that is offered), then called in the following step. String arguments may
    use ``{workdir}`` and the task's string ``extra`` values. An entry made
    with ``agent_behavior_tasks.dynamic`` is computed from the request (for
    ids only the conversation shows). When the script runs out it answers
    with text.
    """

    def __init__(self, script: list | None, variables: dict[str, str], env=None):
        self.script = list(script or [])
        self.variables = variables
        self.env = env
        self.position = 0
        self.searched: set[str] = set()
        self.counter = 0

    def _format(self, value):
        if isinstance(value, str):
            for key, replacement in self.variables.items():
                value = value.replace("{" + key + "}", replacement)
            return value
        if isinstance(value, list):
            return [self._format(item) for item in value]
        if isinstance(value, dict):
            return {key: self._format(item) for key, item in value.items()}
        return value

    def _call_event(self, wire: str, args: dict) -> dict:
        self.counter += 1
        raw = json.dumps(args, ensure_ascii=False)
        return {"type": "tool_call", "tool": wire, "wire_tool": wire, "args": args, "arguments_raw": raw,
                "call_id": f"fake-call-{self.counter}"}

    async def __call__(self, **kwargs):
        tools = kwargs.get("tools") or {}
        wire_of = {getattr(info, "id", name): name for name, info in tools.items()}
        prompt_chars = len(json.dumps(kwargs.get("messages") or [], ensure_ascii=False, default=str))
        prompt_chars += sum(len(part) for part in kwargs.get("system") or [])
        events = []
        entry = self.script[self.position] if self.position < len(self.script) else say("（脚本结束）")
        if isinstance(entry, dict) and "dynamic" in entry:
            entry = entry["dynamic"](kwargs, self.env)
        if isinstance(entry, dict) and "say" in entry:
            self.position += 1
            events.append({"type": "text_delta", "text": self._format(entry["say"])})
            reason = "stop"
        else:
            steps = entry if isinstance(entry, list) else [entry]
            hidden = [item["tool"] for item in steps if item["tool"] not in wire_of]
            unsearched = [tool for tool in hidden if tool not in self.searched]
            if unsearched and "capability_search" in wire_of:
                self.searched.update(unsearched)
                events.append(self._call_event(wire_of["capability_search"],
                                               {"query": " ".join(unsearched), "names": unsearched[:5]}))
            else:
                self.position += 1
                for item in steps:
                    events.append(self._call_event(wire_of.get(item["tool"], item["tool"]),
                                                   self._format(item["args"])))
            reason = "tool_calls"
        output_chars = sum(len(json.dumps(event, ensure_ascii=False)) for event in events)
        usage = {"input": prompt_chars // 3, "output": max(1, output_chars // 3)}
        usage["total"] = usage["input"] + usage["output"]
        for event in events:
            yield event
        yield {"type": "finish", "reason": reason, "usage": usage}


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

@dataclass
class RunMetrics:
    steps: int = 0
    tool_calls: int = 0
    tool_calls_per_step: list[int] = field(default_factory=list)
    question_calls: int = 0
    capability_search_calls: int = 0
    skill_loads: dict[str, int] = field(default_factory=dict)
    repeated_skill_loads: int = 0
    malformed_tool_calls: int = 0
    malformed_detail: list[dict] = field(default_factory=list)
    unmaterialized_tool_calls: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    subagent_requests: int = 0
    first_step_tools: list[str] = field(default_factory=list)
    prompt_usage_by_request: list[dict] = field(default_factory=list)


def _bad_json(raw) -> bool:
    if raw in (None, ""):
        return False
    if isinstance(raw, dict):
        return False
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return True
    return not isinstance(value, dict)


def extract_metrics(calls: list[ProviderCall], tool_parts: list[dict], registry_ids: set[str]) -> RunMetrics:
    """Per-run metrics from the provider log and the persisted tool parts.

    A step is one assistant message of the evaluated conversation (retries of
    the same request count once). Malformed calls are arguments that are not
    one JSON object, names that are no tool at all, and arguments the tool's
    schema rejected. A real tool called before it was revealed is counted
    separately as ``unmaterialized``: that is a visibility cost, not a format
    error.
    """
    from core.markdown import skill_call_name

    metrics = RunMetrics()
    per_step: dict[str, list[dict]] = {}
    order: list[str] = []
    for request in calls:
        if not request.main:
            metrics.subagent_requests += 1
        else:
            if request.message_id not in per_step:
                per_step[request.message_id] = []
                order.append(request.message_id)
            if request.tool_calls:
                # A retried request replaces what the failed attempt emitted.
                per_step[request.message_id] = list(request.tool_calls)
        # Preserve retries and child calls individually. The adapters report
        # inclusive input and disjoint reads/writes; a missing receipt stays unknown.
        metrics.prompt_usage_by_request.append({
            "main": request.main, "input": request.usage.get("input"),
            "cache_read": request.usage.get("cache_read"), "cache_write": request.usage.get("cache_write"),
        })
        metrics.output_tokens += int((request.usage or {}).get("output") or 0)
        metrics.total_tokens += usage_total(request.usage)
    metrics.steps = len(order)
    for index, message_id in enumerate(order):
        tool_calls = per_step[message_id]
        metrics.tool_calls_per_step.append(len(tool_calls))
        if index == 0:
            metrics.first_step_tools = [entry["tool"] for entry in tool_calls]
        for entry in tool_calls:
            tool = entry["tool"]
            if _bad_json(entry.get("arguments_raw")):
                metrics.malformed_detail.append({"tool": tool, "kind": "arguments_not_json"})
            elif entry.get("invalid") or not entry.get("known", True):
                if tool in registry_ids:
                    metrics.unmaterialized_tool_calls += 1
                else:
                    metrics.malformed_detail.append({"tool": tool, "kind": "unknown_tool_name"})
            if tool in QUESTION_TOOLS:
                metrics.question_calls += 1
            elif tool == "capability_search":
                metrics.capability_search_calls += 1
    metrics.tool_calls = sum(metrics.tool_calls_per_step)
    for part in tool_parts:
        metadata = part.get("metadata") or {}
        if metadata.get("error_code") == "invalid_arguments":
            metrics.malformed_detail.append({"tool": part.get("tool"), "kind": "schema_rejected"})
        if part.get("tool") == "skill" and part.get("status") == "completed":
            name = skill_call_name(part.get("input"))
            if name and str(part.get("title") or "").startswith("Loaded skill"):
                metrics.skill_loads[name] = metrics.skill_loads.get(name, 0) + 1
    metrics.repeated_skill_loads = sum(count - 1 for count in metrics.skill_loads.values() if count > 1)
    metrics.malformed_tool_calls = len(metrics.malformed_detail)
    return metrics


# ---------------------------------------------------------------------------
# Runtime set-up
# ---------------------------------------------------------------------------

class Patches:
    """Attribute replacement with exact restoration (the harness runs outside pytest)."""

    def __init__(self):
        self._saved: list[tuple[Any, str, Any]] = []

    def set(self, target, name: str, value) -> None:
        if isinstance(target, str):
            import importlib
            target = importlib.import_module(target)
        self._saved.append((target, name, getattr(target, name)))
        setattr(target, name, value)

    def restore(self) -> None:
        while self._saved:
            target, name, value = self._saved.pop()
            setattr(target, name, value)


@dataclass
class EvalOptions:
    model: str | None = None
    exposure: str = "portable"
    tuning: tuple[str, ...] = ()
    fake_model: bool = False
    repeats: int = DEFAULT_REPEATS
    max_steps: int = MAX_STEPS
    max_tokens: int = MAX_TOKENS
    run_timeout: float = RUN_TIMEOUT_SECONDS
    label: str = ""
    keep_dirs: bool = False
    log_level: int = logging.CRITICAL


def evaluation_config(options: EvalOptions):
    """Isolate evaluation settings while retaining the route the kernel dispatches."""
    from core.config import AgentTuningConfig, MemoryConfig, PRODUCT_CHAT_MODEL, ProviderConfig, get_config

    if options.model and options.model != PRODUCT_CHAT_MODEL:
        raise ValueError(f"Product chat runs on {PRODUCT_CHAT_MODEL}; cannot evaluate {options.model!r}")
    config = get_config().model_copy(deep=True)
    config.model = PRODUCT_CHAT_MODEL
    if options.fake_model:
        config.provider = {"openai": ProviderConfig(
            api_key="fake-model-no-calls", base_url="https://fake-model.invalid/v1")}
        config.models = []
    config.oss_bucket = ""  # Evaluation files stay in the synthetic workspace.
    config.tool_exposure.mode = options.exposure
    tuning = {name: False for name, info in AgentTuningConfig.model_fields.items() if info.annotation is bool}
    for name in options.tuning:
        if name not in tuning:
            raise SystemExit(f"Unknown agent_tuning switch {name!r}; known: {', '.join(sorted(tuning))}")
        tuning[name] = True
    config.agent_tuning = AgentTuningConfig(**tuning, workspaces=[])
    memory = {name: False for name, info in MemoryConfig.model_fields.items() if info.annotation is bool}
    config.memory = config.memory.model_copy(update=memory)
    return config


def install_runtime(config, patches: Patches) -> None:
    """Side effects outside one run: config, titles, suggestions, wakes, snapshots."""
    import core.config
    from agent import loop

    async def nothing(*_args, **_kwargs):
        return None

    async def no_suggestions(*_args, **_kwargs):
        return []

    patches.set(core.config, "_config", config)
    # The plugins (the persona section among them) are installed by run_suite
    # from eval_extensions().
    patches.set(loop, "_ensure_title", nothing)
    patches.set("agent.suggestions", "generate_suggestions", no_suggestions)
    patches.set("agent.inbox", "schedule_inbox_wake", lambda *_args, **_kwargs: None)
    patches.set(loop.snapshot, "track", nothing)
    patches.set("sandbox.entitlement", "subscription_sandbox_enabled", lambda: False)
    patches.set("assistant.results", "on_execution_result_committed", nothing)


# ---------------------------------------------------------------------------
# One run
# ---------------------------------------------------------------------------

@dataclass
class TaskEnv:
    """What a task's setup and judge see of one run."""
    run_dir: Path
    sandbox: LocalSandbox
    user_id: str = ""
    workspace_id: str = ""
    project_id: str = ""
    project_slug: str = ""
    session_id: str = ""
    #: String values a fake script may use as ``{name}``.
    extra: dict = field(default_factory=dict)
    #: Anything else the setup leaves for the judge.
    state: dict = field(default_factory=dict)

    @property
    def workdir(self) -> str:
        """The session's working directory, as the model sees it."""
        return f"/workspace/{self.project_slug}"

    @property
    def project_dir(self) -> Path:
        """The same directory on the host."""
        return self.sandbox.root / self.project_slug

    def write(self, relative: str, content: str | bytes) -> Path:
        target = self.project_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
        return target

    def read(self, relative: str) -> str:
        return (self.project_dir / relative).read_text(encoding="utf-8")


@dataclass
class RunView:
    """Everything a judge may inspect after a run."""
    env: TaskEnv
    metrics: RunMetrics
    tool_parts: list[dict]
    provider_calls: list[ProviderCall]
    final_text: str
    pending_questions: list[dict]
    finish: str | None
    #: Files under ``/workspace`` (relative to it) created, changed or deleted while the judged turn ran.
    changed: list[str] = field(default_factory=list)

    def calls_of(self, tool: str) -> list[dict]:
        return [part for part in self.tool_parts if part.get("tool") == tool]

    def completed(self, tool: str) -> list[dict]:
        return [part for part in self.calls_of(tool) if part.get("status") == "completed"]


@dataclass
class Verdict:
    passed: bool | None
    detail: str = ""


def card_headers(card: dict) -> list[str]:
    """The headers of one question card (e.g. 任务 AI 模型, 安排这件事)."""
    return [str(question.get("header") or "") for question in card.get("questions") or []
            if isinstance(question, dict)]


async def _fresh_database(run_dir: Path):
    """A new SQLite store built the way desktop mode builds one (``db.base.ensure_engine``)."""
    import db.base as database
    import db.models  # noqa: F401  (registers every table)
    from agent.schema import _upgrade_sqlite_subagent_schema
    await database.close_engine()
    engine = database.init_engine(f"sqlite+aiosqlite:///{run_dir / 'eval.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(database.Base.metadata.create_all)
        for upgrade in (database._upgrade_desktop_billing_columns, database._upgrade_desktop_skill_store_columns,
                        database._upgrade_desktop_trajectory_columns, database._retire_desktop_trajectory_tables,
                        database._import_media_template_links, database._index_desktop_metadata_sync,
                        database._upgrade_desktop_message_center_columns, database._upgrade_desktop_memory_columns,
                        database._upgrade_desktop_assistant_columns, database._ensure_single_user_legacy_tables,
                        _upgrade_sqlite_subagent_schema, database._drop_assistant_evidence_triggers):
            await connection.run_sync(upgrade)


class _ErrorCapture(logging.Handler):
    """Keeps the platform's ERROR lines of one run (the loop logs and survives most failures)."""

    def __init__(self):
        super().__init__(logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(f"{record.name}: {record.getMessage()[:400]}")


def quiet_platform_logs(level: int, capture: logging.Handler | None = None) -> None:
    """OpenBox loggers are DEBUG and do not propagate (core/log.py); lower them and listen for errors."""
    for name, logger in list(logging.root.manager.loggerDict.items()):
        if not name.startswith("openbox") or not isinstance(logger, logging.Logger):
            continue
        # The logger must still pass ERROR records to the capture; its own
        # stderr handler is what gets quieter.
        logger.setLevel(min(level, logging.ERROR))
        for handler in list(logger.handlers):
            if isinstance(handler, _ErrorCapture):
                if handler is not capture:
                    logger.removeHandler(handler)
            else:
                handler.setLevel(level)
        if capture is not None and capture not in logger.handlers:
            logger.addHandler(capture)


def _log_levels() -> dict[str, tuple[int, list[tuple[logging.Handler, int]]]]:
    return {name: (logger.level, [(handler, handler.level) for handler in logger.handlers])
            for name, logger in list(logging.root.manager.loggerDict.items())
            if name.startswith("openbox") and isinstance(logger, logging.Logger)}


def _restore_log_levels(saved: dict) -> None:
    """Put OpenBox loggers back as core/log.py left them (DEBUG, handler unfiltered)."""
    for name, logger in list(logging.root.manager.loggerDict.items()):
        if not name.startswith("openbox") or not isinstance(logger, logging.Logger):
            continue
        level, handlers = saved.get(name, (logging.DEBUG, []))
        logger.setLevel(level)
        known = dict(handlers)
        for handler in list(logger.handlers):
            if isinstance(handler, _ErrorCapture):
                logger.removeHandler(handler)
            else:
                handler.setLevel(known.get(handler, logging.NOTSET))


async def _seed_normal(env: TaskEnv, task, model: str) -> None:
    from db.repository.user_repo import PgUserRepo
    from project.workspace import create_project
    from session.session import create_session
    suffix = uuid.uuid4().hex[:10]
    user = await PgUserRepo().create(id=f"eval-{suffix}", username=f"eval-{suffix}", password_hash="unused")
    env.user_id, env.workspace_id = user["id"], user["default_workspace_id"]
    if task.light_entry:
        # Light entries are opened from Light mode; the Light fragment reads the
        # same either way, the product-form persona (light/persona.py) does not.
        from light.mode import set_ui_mode
        await set_ui_mode(env.user_id, "light")
    project = await create_project(env.user_id, env.workspace_id, task.project_name, slug=task.project_slug,
                                   description=task.project_description or None)
    env.project_id, env.project_slug = project.id, project.slug
    session = await create_session(model=model, user_id=env.user_id, workspace_id=env.workspace_id,
                                   project_id=env.project_id, title=task.id, visibility="private",
                                   light_entry=task.light_entry)
    env.session_id = session.id
    env.project_dir.mkdir(parents=True, exist_ok=True)


async def _tool_parts(session_id: str) -> list[dict]:
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.part import Part
    async with get_db_session() as db:
        rows = (await db.execute(select(Part.data, Part.canonical_tool_id).where(
            Part.session_id == session_id, Part.type == "tool").order_by(Part.created_at, Part.id))).all()
    parts = []
    for data, canonical in rows:
        entry = dict(data or {})
        if canonical:
            entry["tool"] = canonical
        parts.append(entry)
    return parts


async def _pending_questions(session_id: str) -> list[dict]:
    from sqlalchemy import select
    from db.base import get_db_session
    from db.models.question import QuestionCheckpoint
    async with get_db_session() as db:
        rows = (await db.scalars(select(QuestionCheckpoint).where(
            QuestionCheckpoint.session_id == session_id).order_by(QuestionCheckpoint.created_at))).all()
    return [{"id": row.id, "status": row.status, "questions": row.questions, "answers": row.answers,
             "continuation": row.continuation} for row in rows]


async def _final_text(session_id: str, user_id: str) -> tuple[str, str | None]:
    from session.session import get_messages
    messages = await get_messages(session_id, user_id=user_id)
    for message in reversed(messages):
        if message.role == "assistant":
            text = "".join(getattr(part, "text", "") or "" for part in message.parts
                           if getattr(part, "type", "") == "text")
            return text, message.finish
    return "", None


def _registry_ids() -> set[str]:
    from tool.registry import list_tools
    return {tool.id for tool in list_tools()}


def _file_digests(root: Path) -> dict[str, str]:
    """Every file under the sandbox root by content digest, byte-code caches left out."""
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc"}


def _changed_files(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))


async def _in_conversation(session_id: str, env: TaskEnv) -> bool:
    """The evaluated conversation, or a child it delegated to (the task tool) at any depth."""
    from session.session import get_session
    seen = set()
    while session_id and session_id not in seen:
        if session_id == env.session_id:
            return True
        seen.add(session_id)
        session = await get_session(session_id, user_id=env.user_id)
        session_id = session.parent_id if session else None
    return False


def _turn_inputs(task) -> list[tuple]:
    """(prompt, agent, synthetic, entrypoint, judge) of each input the task sends to its conversation."""
    return [(task.prompt, task.agent, False, "session_prompt", task.judge),
            *((turn.prompt, turn.agent, turn.synthetic, turn.entrypoint, turn.judge) for turn in task.turns)]


async def _verdict(judge, view: RunView, error: str | None, limit_hit: str | None) -> tuple[Verdict, str | None]:
    """The judge's verdict, failed by a broken run or a reached limit; and the harness error a judge raised."""
    harness_error = None
    if judge == "human":
        verdict = Verdict(None, "pending human judgement")
    else:
        try:
            verdict = judge(view)
            if asyncio.iscoroutine(verdict):
                verdict = await verdict
        except Exception as exc:
            harness_error = f"judge raised {type(exc).__name__}: {exc}"
            verdict = Verdict(False, harness_error)
    if verdict.passed is True and (error or view.finish in {"aborted", "error"}):
        verdict = Verdict(False, f"run ended with {error or view.finish}")
    if limit_hit and verdict.passed is not False:
        # Over budget is not done, whatever the artefacts say (25.5 预算).
        verdict = Verdict(False, f"{limit_hit} limit reached (judge alone: {verdict.passed}, {verdict.detail})")
    return verdict, harness_error


class EvalExternalActions:
    """Keep production tool definitions visible while refusing real media and publishing work."""

    name = "eval.external_actions"

    async def admit(self, call) -> None:
        if evaluation_external_action(call.tool_id, call.args):
            raise ValueError(f"External action disabled in the evaluation workspace: {call.tool_id}")


def eval_extensions():
    from kernel_plugins import production_extensions, verify
    from tests.manual.prompt_cache_metrics import CacheCallWrapper

    registry = verify(production_extensions(call_wrapper=CacheCallWrapper()))
    registry.add_tool_hook(EvalExternalActions())
    return registry


async def run_task_once(task, options: EvalOptions, repeat: int, *, upstream=None) -> dict:
    """One run of ``task``: fresh database and sandbox, the real loop, the task's judge.

    A task with later ``turns`` sends each input to the same conversation once
    the previous turn has ended, judges each turn when it ends, and gives each
    turn its own step and token limits. The record then carries ``turns``.
    """
    from agent import processor
    from agent.driver import reserve_run
    from core.config import get_config
    from sandbox import sandbox_manager
    from session.session import create_user_message

    record: dict[str, Any] = {"task": task.id, "category": task.category, "repeat": repeat,
                              "judge": "human" if task.judge == "human" else "auto"}
    if task.skip_reason:
        return {**record, "skipped": task.skip_reason}
    run_dir = Path(tempfile.mkdtemp(prefix=f"openbox-agent-eval-{task.id}-"))
    sandbox = LocalSandbox(run_dir / "workspace")
    record["sandbox_environment"] = type(sandbox).__name__
    env = TaskEnv(run_dir=run_dir, sandbox=sandbox)
    patches = Patches()
    lease = None
    capture = _ErrorCapture()
    try:
        await _fresh_database(run_dir)
        quiet_platform_logs(options.log_level, capture)
        model = get_config().model
        if task.session_kind == "assistant":
            from tests.manual.agent_behavior_tasks import seed_assistant
            await seed_assistant(env, task, model)
        else:
            await _seed_normal(env, task, model)
        if task.setup is not None:
            result = task.setup(env)
            if asyncio.iscoroutine(result):
                await result

        if not callable(getattr(sandbox, "desktop_lease", None)):
            config = get_config()
            patches.set(config, "permission", {**(config.permission or {}), "browser_action": "deny"})

        async def local_client(session_id, *_args, **_kwargs):
            # A child the task tool starts works in its parent's project sandbox, as in production.
            return sandbox if await _in_conversation(session_id, env) else None
        patches.set(sandbox_manager, "get_client", local_client)
        variables = {"workdir": env.workdir, **{key: value for key, value in env.extra.items()
                                                 if isinstance(value, str)}}
        if upstream is None:
            if options.fake_model:
                upstream_stream = FakeModel(task.fake_script, variables, env)
            else:
                from agent.model.llm import stream_llm as upstream_stream
        else:
            upstream_stream = upstream
        observed = ObservedProvider(main_session_id=env.session_id, upstream=upstream_stream,
                                    max_steps=options.max_steps, max_tokens=options.max_tokens)
        patches.set(processor, "stream_llm", observed)

        from agent.loop import run_loop
        from tests.manual.prompt_cache_metrics import CacheRun
        quiet_platform_logs(options.log_level, capture)
        cache_run = CacheRun(env.session_id)
        inputs = _turn_inputs(task)
        if len(inputs) > 1 and task.session_kind == "assistant":
            raise ValueError("later turns need an ordinary conversation")
        registry_ids = _registry_ids()
        turns: list[dict] = []
        error = None
        for index, (prompt, agent, synthetic, entrypoint, judge) in enumerate(inputs):
            if error or observed.limit_hit:
                break  # the conversation broke; later inputs would measure the breakage
            observed.start_turn()
            calls_from, receipts_from = len(observed.calls), len(cache_run.receipts)
            parts_from = len(await _tool_parts(env.session_id)) if index else 0
            files_before = _file_digests(sandbox.root)
            if index:
                for key, value in variables.items():
                    prompt = prompt.replace("{" + key + "}", value)
            started = time.monotonic()
            if task.session_kind == "assistant":
                from agent.inbox import accept_inbox_item
                await accept_inbox_item(session_id=env.session_id, user_id=env.user_id, delivery="followup",
                                        prompt=prompt, agent="assistant", origin="human",
                                        origin_ref={"actor_user_id": env.user_id})
                runner = run_loop(env.session_id, user_id=env.user_id)
            else:
                lease = await reserve_run(env.session_id, env.user_id)
                fence = (env.session_id, lease.run_id, lease.generation)
                origin_ref = {"actor_user_id": env.user_id, "entrypoint": entrypoint}
                if not index:
                    origin_ref["selected_skills"] = list(task.selected_skills)
                await create_user_message(env.session_id, prompt, agent=agent, model=model, user_id=env.user_id,
                                          synthetic=synthetic, run_fence=fence, bind_trigger=True,
                                          origin="system_recovery" if synthetic else "human", origin_ref=origin_ref)
                runner = run_loop(env.session_id, user_id=env.user_id, lease=lease)
            try:
                with cache_run.observe():
                    await asyncio.wait_for(runner, options.run_timeout)
            except asyncio.TimeoutError:
                error = f"run exceeded {options.run_timeout:.0f}s"
            except Exception as exc:  # the record says what broke; the suite goes on
                error = f"{type(exc).__name__}: {str(exc)[:500]}"
            wall = time.monotonic() - started
            if lease is not None:
                # run_loop releases its own lease; this settles one that broke first.
                with contextlib.suppress(Exception):
                    await lease.release(session_status="idle")
                lease = None

            # Judge each turn as it ends: the next turn changes the files.
            parts = (await _tool_parts(env.session_id))[parts_from:]
            calls = observed.calls[calls_from:]
            metrics = extract_metrics(calls, parts, registry_ids)
            if cache_run.receipts or (not options.fake_model and upstream is None):
                metrics.prompt_usage_by_request = cache_run.receipts[receipts_from:]
            final_text, finish = await _final_text(env.session_id, env.user_id)
            view = RunView(env=env, metrics=metrics, tool_parts=parts, provider_calls=calls,
                           final_text=final_text, pending_questions=await _pending_questions(env.session_id),
                           finish=finish, changed=_changed_files(files_before, _file_digests(sandbox.root)))
            verdict, harness_error = await _verdict(judge, view, error, observed.limit_hit)
            if harness_error:
                record.setdefault("harness_error", harness_error)
            turns.append({
                "turn": index + 1, "agent": agent, "completed": verdict.passed, "judge_detail": verdict.detail,
                "metrics": asdict(metrics), "wall_seconds": round(wall, 3), "limit_hit": observed.limit_hit,
                "error": error, "finish": finish, "final_text": final_text[:2000],
                "tools": [entry["tool"] for request in calls if request.main for entry in request.tool_calls],
                "changed": view.changed,
            })

        if len(inputs) == 1:
            completed, detail = turns[0]["completed"], turns[0]["judge_detail"]
            parts, metrics = view.tool_parts, view.metrics
        else:
            outcomes = [turn["completed"] for turn in turns]
            completed = (False if len(turns) < len(inputs) or False in outcomes
                         else None if None in outcomes else True)
            detail = "; ".join([f"turn {turn['turn']}: {turn['judge_detail']}" for turn in turns]
                               + [f"turn {n} not run" for n in range(len(turns) + 1, len(inputs) + 1)])
            parts = await _tool_parts(env.session_id)
            metrics = extract_metrics(observed.calls, parts, registry_ids)
            if cache_run.receipts or (not options.fake_model and upstream is None):
                metrics.prompt_usage_by_request = cache_run.receipts
            record["turns"] = turns
        record.update({
            "completed": completed,
            "judge_detail": detail,
            **({"rubric": task.rubric} if task.rubric else {}),
            "metrics": asdict(metrics),
            "wall_seconds": round(sum(turn["wall_seconds"] for turn in turns), 3),
            "limit_hit": observed.limit_hit,
            "final_reply_reason": next((c.final_reply_reason for c in observed.calls if c.final_reply_reason), None),
            "error": error,
            "finish": view.finish,
            "final_text": view.final_text[:4000],
            "tools": [entry["tool"] for request in observed.calls if request.main for entry in request.tool_calls],
            "models_used": sorted({request.model_id for request in observed.calls if request.model_id}),
            "tool_trace": [{"tool": part.get("tool"), "status": part.get("status"),
                            "input": json.dumps(part.get("input"), ensure_ascii=False, default=str)[:300],
                            "result": str(part.get("output") or part.get("error") or "")[:300]}
                           for part in parts[:60]],
            # Cards a tool raised itself (a task-AI or placement card) show up here and nowhere else.
            "cards": [{"status": card["status"], "headers": card_headers(card)} for card in view.pending_questions[:10]],
            "platform_errors": capture.lines[:20],
        })
        if options.keep_dirs:
            record["run_dir"] = str(run_dir)
        return record
    finally:
        quiet_platform_logs(options.log_level)
        patches.restore()
        if lease is not None:
            try:
                await lease.release(session_status="idle")
            except Exception:
                pass
        from db.base import close_engine
        await close_engine()
        if not options.keep_dirs:
            shutil.rmtree(run_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Suite, summary, comparison
# ---------------------------------------------------------------------------

def select_tasks(tasks, selectors: list[str] | None):
    if not selectors:
        return list(tasks)
    wanted = set(selectors)
    chosen = [task for task in tasks if task.id in wanted or task.category in wanted]
    unknown = wanted - {task.id for task in chosen} - {task.category for task in chosen}
    if unknown:
        raise SystemExit(f"Unknown task or category: {', '.join(sorted(unknown))}")
    return chosen


async def run_suite(tasks, options: EvalOptions, output: Path | None = None, *, upstream=None) -> dict:
    import core.config
    from core.config import get_config
    from agent.extensions import extensions, install
    from tool.framework import registry as tool_registry

    previous_extensions = install(eval_extensions())
    previous_recording = os.environ.get("TRAJECTORY_RECORDING_ENABLED")
    os.environ["TRAJECTORY_RECORDING_ENABLED"] = "false"
    # Synthetic workspaces own no credits: meter the calls (shadow), never refuse them.
    previous_billing = os.environ.get("BILLING_MODE")
    os.environ["BILLING_MODE"] = "shadow"
    previous_cwd = Path.cwd()
    patches = Patches()
    saved_logs = _log_levels()
    result = {
        "label": options.label,
        "fake_model": options.fake_model,
        "exposure": options.exposure,
        "tuning": sorted(options.tuning),
        "repeats": options.repeats,
        "limits": {"steps": options.max_steps, "tokens": options.max_tokens},
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "runs": [],
    }
    try:
        os.chdir(BACKEND)  # project Skills are found relative to the backend checkout
        original = core.config._config
        config = evaluation_config(options)  # loads the deployment config if nothing had yet
        core.config._config = original  # so the patch below restores exactly what was there
        install_runtime(config, patches)
        quiet_platform_logs(options.log_level)
        patches.set(tool_registry, "_tools", {})
        tool_registry.register_builtin_tools(load_custom=False)
        result["environment"] = {
            "tool_catalogs": [catalog.name for catalog in extensions().tool_catalogs],
            "tool_count": len(tool_registry.list_tools()), "custom_tools": False,
            "external_actions": "disabled", "billing_mode": "shadow", "storage": "temporary_sqlite",
            "memory": "disabled", "model_call_observer": "cache_receipts",
        }
        quiet_platform_logs(options.log_level)
        result["model"] = get_config().model
        for task in tasks:
            for repeat in range(1, options.repeats + 1):
                try:
                    record = await run_task_once(task, options, repeat, upstream=upstream)
                except Exception as exc:  # a harness or setup failure; the round goes on
                    record = {"task": task.id, "category": task.category, "repeat": repeat,
                              "harness_error": f"{type(exc).__name__}: {str(exc)[:500]}"}
                result["runs"].append(record)
                if "sandbox_environment" in record:
                    result.setdefault("sandbox_environment", record["sandbox_environment"])
                print(json.dumps({key: record.get(key) for key in (
                    "task", "repeat", "completed", "skipped", "limit_hit", "error", "harness_error")}
                    | {"steps": (record.get("metrics") or {}).get("steps"),
                       "tokens": (record.get("metrics") or {}).get("total_tokens")},
                    ensure_ascii=False), flush=True)
                if output is not None:
                    output.write_text(json.dumps(result, ensure_ascii=False, indent=2))
                if task.skip_reason:
                    break
    finally:
        patches.restore()
        install(previous_extensions)
        _restore_log_levels(saved_logs)
        os.chdir(previous_cwd)
        if previous_recording is None:
            os.environ.pop("TRAJECTORY_RECORDING_ENABLED", None)
        else:
            os.environ["TRAJECTORY_RECORDING_ENABLED"] = previous_recording
        if previous_billing is None:
            os.environ.pop("BILLING_MODE", None)
        else:
            os.environ["BILLING_MODE"] = previous_billing
    result["aggregate"] = aggregate(result["runs"])
    if output is not None:
        output.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    return result


def _score_totals(measured: list[dict]) -> dict:
    judged = [run for run in measured if run.get("completed") is not None]
    completed = sum(1 for run in judged if run["completed"])
    steps = sum(run["metrics"]["steps"] for run in measured)
    calls = sum(run["metrics"]["tool_calls"] for run in measured)
    questions = sum(run["metrics"]["question_calls"] for run in measured)
    tokens = sum(run["metrics"]["total_tokens"] for run in measured)
    count = len(measured) or 1
    return {
        "runs": len(measured), "judged": len(judged), "completed": completed,
        "completion_rate": completed / len(judged) if judged else None,
        "pending_human": len(measured) - len(judged),
        "steps": steps, "questions": questions, "tool_calls": calls,
        "steps_plus_questions_per_run": (steps + questions) / count,
        "mean_tool_calls_per_step": calls / steps if steps else 0.0,
        "malformed_tool_calls": sum(run["metrics"]["malformed_tool_calls"] for run in measured),
        "total_tokens": tokens, "total_tokens_per_run": tokens / count,
    }


def aggregate(runs: list[dict]) -> dict:
    """Round scores and optional diagnostics; skipped runs are left out."""
    measured = [run for run in runs if "metrics" in run]
    receipts = [receipt for run in measured for receipt in run["metrics"].get("prompt_usage_by_request", ())]
    from tests.manual.prompt_cache_metrics import cache_by_route, cache_stats, step_metrics_by_route
    return {
        **_score_totals(measured),
        **cache_stats(receipts),
        "cache_by_route": cache_by_route(receipts),
        "step_metrics_by_route": step_metrics_by_route(receipts),
        "capability_search_calls": sum(run["metrics"]["capability_search_calls"] for run in measured),
        "repeated_skill_loads": sum(run["metrics"]["repeated_skill_loads"] for run in measured),
        "unmaterialized_tool_calls": sum(run["metrics"]["unmaterialized_tool_calls"] for run in measured),
        "output_tokens": sum(run["metrics"]["output_tokens"] for run in measured),
        "wall_seconds": round(sum(run.get("wall_seconds", 0.0) for run in measured), 3),
        "limit_hits": sum(1 for run in measured if run.get("limit_hit")),
        "errors": sum(1 for run in measured if run.get("error")),
        "runs_with_platform_errors": sum(1 for run in measured if run.get("platform_errors")),
        "harness_errors": sum(1 for run in runs if run.get("harness_error")),
        "models_used": sorted({model for run in measured for model in run.get("models_used", [])}),
    }


def summary_table(result: dict) -> str:
    """One line per task, then the round totals."""
    by_task: dict[str, list[dict]] = {}
    for run in result["runs"]:
        by_task.setdefault(run["task"], []).append(run)
    header = f"{'task':34} {'done':>6} {'steps':>6} {'calls/st':>8} {'ask':>4} {'csrch':>5} " \
             f"{'skill+':>6} {'bad':>4} {'out_tok':>8} {'tot_tok':>9} {'secs':>7}"
    lines = [f"model={result['model']} exposure={result['exposure']} tuning={','.join(result['tuning']) or '-'}"
             f" fake={result['fake_model']} label={result.get('label') or '-'}", header, "-" * len(header)]
    for task_id, runs in by_task.items():
        if all("skipped" in run for run in runs):
            lines.append(f"{task_id:34} skipped: {runs[0]['skipped']}")
            continue
        measured = [run for run in runs if "metrics" in run]
        if not measured:
            lines.append(f"{task_id:34} harness error: {runs[0].get('harness_error')}")
            continue
        judged = [run for run in measured if run.get("completed") is not None]
        done = f"{sum(1 for run in judged if run['completed'])}/{len(judged)}" if judged else "human"
        mean = lambda key: statistics.mean(run["metrics"][key] for run in measured)  # noqa: E731
        steps = sum(run["metrics"]["steps"] for run in measured)
        calls = sum(run["metrics"]["tool_calls"] for run in measured)
        lines.append(
            f"{task_id:34} {done:>6} {mean('steps'):6.1f} {(calls / steps if steps else 0):8.2f} "
            f"{mean('question_calls'):4.1f} {mean('capability_search_calls'):5.1f} "
            f"{mean('repeated_skill_loads'):6.1f} {sum(run['metrics']['malformed_tool_calls'] for run in measured):4d} "
            f"{mean('output_tokens'):8.0f} {mean('total_tokens'):9.0f} "
            f"{statistics.mean(run.get('wall_seconds', 0) for run in measured):7.1f}")
    total = result.get("aggregate") or aggregate(result["runs"])
    rate = "n/a" if total["completion_rate"] is None else f"{total['completion_rate']:.0%}"
    lines.append("-" * len(header))
    lines.append(f"runs={total['runs']} completed={total['completed']}/{total['judged']} ({rate}) "
                 f"pending_human={total['pending_human']} steps+questions/run={total['steps_plus_questions_per_run']:.2f} "
                 f"calls/step={total['mean_tool_calls_per_step']:.2f} malformed={total['malformed_tool_calls']} "
                 f"tokens/run={total['total_tokens_per_run']:.0f} limit_hits={total['limit_hits']} errors={total['errors']}"
                 f" platform_errors={total['runs_with_platform_errors']}")
    observed = total.get("cache_requests_observed", 0)
    if observed:
        rate = total.get("cache_read_token_rate")
        displayed_rate = "n/a" if rate is None else f"{rate:.2%}"
        lines.append(f"cache-read receipts={total['cache_read_requests_reported']}/{observed}"
                     f" hit share of reported input={displayed_rate}")
    for route, groups in sorted(total.get("cache_by_route", {}).items()):
        for position, group in groups.items():
            rate = group["cache_read_token_rate"]
            lines.append(f"{route} {position}: {group['cache_read_requests_reported']}/{group['cache_requests_observed']}"
                         + (f" reported, {rate:.2%} hit share" if rate is not None else " reported, hit share n/a"))
    others = [model for model in total["models_used"] if model != result["model"]]
    if others:
        lines.append(f"WARNING: some requests used {others}, not {result['model']} (agent or session override)")
    return "\n".join(lines)


def _comparable(result: dict, task_ids: set[str]) -> dict:
    return _score_totals([run for run in result["runs"] if run["task"] in task_ids])


_SCORE_METRICS = {
    "steps", "tool_calls", "question_calls", "capability_search_calls", "repeated_skill_loads",
    "malformed_tool_calls", "unmaterialized_tool_calls", "output_tokens", "total_tokens",
}


def _coverage_errors(result: dict, expected: set[tuple[str, int]], task_ids: set[str],
                     *, subset: bool) -> list[str]:
    if not isinstance(result, dict) or not isinstance(result.get("runs"), list):
        return ["missing runs"]
    limits = result.get("limits")
    if not isinstance(limits, dict) or any(type(limits.get(key)) is not int or limits[key] < 1
                                           for key in ("steps", "tokens")):
        return ["missing or invalid steps/tokens budget"]
    seen = set()
    errors = []
    for run in result["runs"]:
        if not isinstance(run, dict) or not isinstance(run.get("task"), str):
            errors.append("invalid run")
            continue
        task, repeat = run.get("task"), run.get("repeat")
        if task not in task_ids and subset:
            continue
        label = f"{task}#{repeat}"
        key = (task, repeat)
        if type(repeat) is not int or key not in expected:
            errors.append(f"unexpected {label}")
            continue
        if key in seen:
            errors.append(f"duplicate {label}")
        seen.add(key)
        if run.get("harness_error") or run.get("error") or run.get("skipped"):
            errors.append(f"failed or skipped run {label}")
        elif type(run.get("completed")) is not bool:
            errors.append(f"missing verdict {label}")
        elif run["completed"] and run.get("finish") in {"aborted", "error"}:
            errors.append(f"completed despite terminal failure {label}")
        elif str(run.get("judge_detail", "")).startswith("judge raised "):
            errors.append(f"judge error {label}")
        metrics = run.get("metrics")
        if not isinstance(metrics, dict) or any(type(metrics.get(field)) is not int or metrics[field] < 0
                                                for field in _SCORE_METRICS):
            errors.append(f"missing or invalid measurements {label}")
        elif run.get("completed") and (run.get("limit_hit") or metrics["total_tokens"] > limits["tokens"]
                                       or metrics["steps"] > limits["steps"]):
            errors.append(f"completed despite exceeding budget {label}")
    errors.extend(f"missing {task}#{repeat}" for task, repeat in sorted(expected - seen))
    return errors


def _observed_routes(run: dict, model: str) -> tuple[set[str], set[str]]:
    """Verify provider receipts against the loop's independently recorded model IDs."""
    metrics = run["metrics"]
    if metrics["steps"] < 1 or metrics["total_tokens"] < 1 or metrics["output_tokens"] > metrics["total_tokens"]:
        raise ValueError("missing or inconsistent model measurements")
    models = run.get("models_used")
    if not isinstance(models, list) or not models or not all(isinstance(item, str) and item for item in models):
        raise ValueError("missing models_used")
    receipts = metrics.get("prompt_usage_by_request")
    if not isinstance(receipts, list) or not receipts:
        raise ValueError("missing adapter receipts")
    main, child, observed, steps = set(), set(), set(), set()
    child_receipts = 0
    observed_input = 0
    for receipt in receipts:
        if not isinstance(receipt, dict) or type(receipt.get("main")) is not bool:
            raise ValueError("missing receipt role")
        route = receipt.get("route")
        match = re.fullmatch(r"(.+) \((?:adapter_input|provider_wire)\)(?: @[0-9a-f]{12})?",
                             route if isinstance(route, str) else "")
        if not match:
            raise ValueError("missing or invalid adapter route")
        observed.add(match[1])
        tokens = receipt.get("input")
        if tokens is not None:
            if type(tokens) is not int or tokens < 0:
                raise ValueError("invalid adapter input usage")
            observed_input += tokens
        if receipt["main"]:
            if match[1] != model:
                raise ValueError(f"main receipt used {match[1]!r}, expected {model!r}")
            step = receipt.get("step")
            if type(step) is not int or not 1 <= step <= metrics["steps"]:
                raise ValueError("missing or invalid receipt step")
            steps.add(step)
            main.add(route)
        else:
            child_receipts += 1
            child.add(route)
    if observed_input + metrics["output_tokens"] > metrics["total_tokens"]:
        raise ValueError("reported total is below observed input and output usage")
    if len(steps) != metrics["steps"] or observed != set(models):
        raise ValueError("missing step receipts or adapter routes disagree with models_used")
    count = metrics.get("subagent_requests")
    if type(count) is not int or not 0 <= count <= child_receipts or bool(count) != bool(child):
        raise ValueError("missing subagent request count or count disagrees with adapter receipts")
    return main, child


def _condition_errors(rounds: list[tuple[str, dict]], task_ids: set[str], *, official: bool) -> list[str]:
    errors = []
    reference = rounds[0][1]
    reference_routes = {}
    for index, (label, result) in enumerate(rounds):
        model = result.get("model")
        if not isinstance(model, str) or not model.strip() or result.get("fake_model") is not False:
            errors.append(f"{label}: a named real model and fake_model=false are required")
            continue
        sandbox = result.get("sandbox_environment")
        if not isinstance(sandbox, str) or not sandbox.strip():
            errors.append(f"{label}: missing sandbox environment")
        elif sandbox != reference.get("sandbox_environment"):
            errors.append(f"{label}: sandbox environment differs from baseline 1")
        if model != reference.get("model") or result["limits"] != reference["limits"]:
            errors.append(f"{label}: model or budget differs from baseline 1")
        if official and (sandbox != "LocalSandbox" or result["limits"]["steps"] != MAX_STEPS
                         or result["limits"]["tokens"] != MAX_TOKENS):
            errors.append(f"{label}: the standard suite requires LocalSandbox, {MAX_STEPS} steps and {MAX_TOKENS} tokens")
        routes = {}
        for run in result["runs"]:
            task = run["task"]
            if task not in task_ids:
                continue
            if run.get("sandbox_environment", sandbox) != sandbox:
                errors.append(f"{label} {task}#{run['repeat']}: sandbox disagrees with round metadata")
            try:
                main, child = _observed_routes(run, model)
            except ValueError as exc:
                errors.append(f"{label} {task}#{run['repeat']}: {exc}")
                continue
            # Compare main routes for the exact sample. A model may delegate on
            # only some repeats, so compare additional child routes by task.
            routes[(task, run["repeat"])] = main
            routes.setdefault((task, "subagent"), set()).update(child - main)
        if index == 0:
            reference_routes = routes
        else:
            for key, actual in routes.items():
                if key in reference_routes and actual != reference_routes[key]:
                    errors.append(f"{label} {key[0]}#{key[1]}: adapter routes differ from baseline 1")
    return errors


def _comparison_samples(baselines: list[dict], candidate: dict, task_ids: set[str] | None,
                        repeats: int) -> tuple[set[str], list[tuple[str, dict]], list[dict]]:
    from tests.manual.agent_behavior_tasks import TASKS

    if not 1 <= len(baselines) <= 2:
        raise ValueError("compare takes one or two baseline rounds")
    if repeats < 1 or task_ids == set():
        raise ValueError("compare needs tasks and a positive repeat count")
    subset = task_ids is not None
    if task_ids is None:
        task_ids = {task.id for task in TASKS}
    expected = {(task, repeat) for task in task_ids for repeat in range(1, repeats + 1)}
    problems = []
    rounds = [(f"baseline {i}", data) for i, data in enumerate(baselines, 1)] + [("candidate", candidate)]
    for label, result in rounds:
        errors = _coverage_errors(result, expected, task_ids, subset=subset)
        if errors:
            problems.append(f"{label} ({len(errors)}): {', '.join(errors[:5])}")
    rules = [{"rule": "sample_coverage", "passed": False, "detail": "; ".join(problems)}] if problems else []
    return task_ids, rounds, rules


def compare(baselines: list[dict], candidate: dict, *, a1: bool = False,
            task_ids: set[str] | None = None, repeats: int = DEFAULT_REPEATS) -> list[dict]:
    """Apply the decision rules only to matched, real model runs."""
    official = task_ids is None and repeats == DEFAULT_REPEATS
    task_ids, rounds, failed = _comparison_samples(baselines, candidate, task_ids, repeats)
    if failed:
        return failed
    errors = _condition_errors(rounds, task_ids, official=official)
    if errors:
        return [{"rule": "evaluation_conditions", "passed": False,
                 "detail": f"{len(errors)} issue(s): {'; '.join(errors[:5])}"}]
    base = [_comparable(baseline, task_ids) for baseline in baselines]
    cand = _comparable(candidate, task_ids)
    rules = []

    rates = [round_["completion_rate"] for round_ in base]
    lower = min(rates)
    rules.append({"rule": "completion", "passed": cand["completion_rate"] >= lower,
                  "detail": f"candidate {cand['completed']}/{cand['judged']} ({cand['completion_rate']:.1%})"
                            f" >= lower baseline {lower:.1%}"})
    higher = max(round_["steps_plus_questions_per_run"] for round_ in base)
    rules.append({"rule": "steps_plus_questions", "passed": cand["steps_plus_questions_per_run"] <= higher,
                  "detail": f"candidate {cand['steps_plus_questions_per_run']:.2f}/run <= higher baseline {higher:.2f}/run"})
    if a1:
        higher_calls = max(round_["mean_tool_calls_per_step"] for round_ in base)
        rules.append({"rule": "a1_tool_calls_per_step", "passed": cand["mean_tool_calls_per_step"] > higher_calls,
                      "detail": f"candidate {cand['mean_tool_calls_per_step']:.3f} > higher baseline {higher_calls:.3f}"})
    rules.append({"rule": "malformed_tool_calls", "passed": cand["malformed_tool_calls"] == 0,
                  "detail": f"candidate {cand['malformed_tool_calls']} malformed calls (must be 0)"})
    largest_total = max(round_["total_tokens"] for round_ in base)
    higher_tokens = largest_total / cand["runs"]
    # Coverage guarantees equal sample counts. Apply the threshold to integer totals.
    rules.append({"rule": "total_tokens", "passed": cand["total_tokens"] * 100 <= largest_total * 115,
                  "detail": f"candidate {cand['total_tokens_per_run']:.0f}/run <= 115% of {higher_tokens:.0f}/run"
                            f" ({1.15 * higher_tokens:.0f})"})
    if cand["total_tokens"] * 2 > 3 * min(round_["total_tokens"] for round_ in base):
        rules.append({"rule": "budget_watch", "passed": None,
                      "detail": "round used more than 1.5x a baseline round's tokens: stop and look at why (25.5)"})
    return rules


def format_rules(rules: list[dict]) -> str:
    mark = {True: "PASS", False: "FAIL", None: "NOTE"}
    return "\n".join(f"{mark[rule['passed']]:4}  {rule['rule']:24} {rule['detail']}" for rule in rules)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", help="Expected product chat model (checked before the evaluation starts)")
    parser.add_argument("--exposure", default="portable", choices=["portable", "legacy_eager"],
                        help="tool_exposure.mode for the run")
    parser.add_argument("--tuning", action="append", default=[], metavar="SWITCH",
                        help="Turn one agent_tuning switch on (repeatable), e.g. browser_prompt_on_demand")
    parser.add_argument("--tasks", nargs="*", help="Task ids or categories (default: the baseline set)")
    parser.add_argument("--repeats", type=int, default=DEFAULT_REPEATS)
    parser.add_argument("--max-steps", type=int, default=MAX_STEPS)
    parser.add_argument("--max-tokens", type=int, default=MAX_TOKENS)
    parser.add_argument("--run-timeout", type=float, default=RUN_TIMEOUT_SECONDS)
    parser.add_argument("--label", default="")
    parser.add_argument("--output", type=Path, default=Path(tempfile.gettempdir()) / "openbox-agent-eval.json")
    parser.add_argument("--fake-model", action="store_true", help="Scripted fake model; no provider call")
    parser.add_argument("--keep-dirs", action="store_true", help="Keep each run's temporary directory")
    parser.add_argument("--verbose", action="store_true", help="Show the platform's warnings")
    parser.add_argument("--list", action="store_true", help="List the tasks and exit")
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--compare", nargs="+", type=Path, metavar="RESULT",
                            help="BASELINE [BASELINE2] CANDIDATE: apply the matched-model decision rules")
    comparison.add_argument("--describe-comparison", nargs="+", type=Path, metavar="RESULT",
                            help="Show observations across models or budgets without a gate verdict")
    parser.add_argument("--a1", action="store_true", help="With --compare: also require more tool calls per step")
    args = parser.parse_args(argv)

    inputs = args.compare or args.describe_comparison
    if inputs:
        if len(inputs) not in (2, 3):
            parser.error("comparison takes BASELINE [BASELINE2] CANDIDATE")
        loaded = [json.loads(path.read_text()) for path in inputs]
        from tests.manual.agent_behavior_tasks import SKILL_DISCOVERY_TASKS, TASKS
        if args.tasks == [] or args.repeats < 1:
            parser.error("comparison requires named tasks when --tasks is given, and positive --repeats")
        requested = {task.id for task in select_tasks(TASKS + SKILL_DISCOVERY_TASKS, args.tasks)} if args.tasks else None
        if args.describe_comparison:
            if args.a1:
                parser.error("--a1 requires --compare")
            task_ids, rounds, failed = _comparison_samples(loaded[:-1], loaded[-1], requested, args.repeats)
            print("EXPERIMENT ONLY | descriptive measurements")
            if failed:
                print(format_rules(failed))
                return 1
            for label, result in rounds:
                totals = _comparable(result, task_ids)
                print(f"{label}: model={result.get('model')} fake={result.get('fake_model')} "
                      f"sandbox={result.get('sandbox_environment')} limits={result['limits']} "
                      f"completed={totals['completed']}/{totals['judged']} steps+questions/run="
                      f"{totals['steps_plus_questions_per_run']:.2f} malformed={totals['malformed_tool_calls']} "
                      f"tokens/run={totals['total_tokens_per_run']:.0f}")
            return 0
        if requested is not None or args.repeats != DEFAULT_REPEATS:
            print(f"SCOPED COMPARISON | {len(requested) if requested else len(TASKS)} tasks x {args.repeats} repeats")
        rules = compare(loaded[:-1], loaded[-1], a1=args.a1, task_ids=requested, repeats=args.repeats)
        print(format_rules(rules))
        return 0 if all(rule["passed"] is not False for rule in rules) else 1

    from tests.manual.agent_behavior_tasks import SKILL_DISCOVERY_TASKS, TASKS
    available = TASKS + SKILL_DISCOVERY_TASKS if args.tasks or args.list else TASKS
    tasks = select_tasks(available, args.tasks)
    if args.list:
        for task in tasks:
            print(f"{task.id:34} {task.category:14} {'human' if task.judge == 'human' else 'auto':5} "
                  f"{('skip: ' + task.skip_reason) if task.skip_reason else ''}")
        return 0
    if args.repeats < 1 or args.max_steps < 1 or args.max_tokens < 1 or not (0 < args.run_timeout < float("inf")):
        parser.error("repeats, budgets and run timeout must be positive and finite")
    if not args.fake_model:
        from dotenv import load_dotenv
        load_dotenv(BACKEND / ".env")
    logging.getLogger().setLevel(logging.ERROR)
    options = EvalOptions(model=args.model, exposure=args.exposure, tuning=tuple(args.tuning),
                          fake_model=args.fake_model, repeats=args.repeats, max_steps=args.max_steps,
                          max_tokens=args.max_tokens, run_timeout=args.run_timeout, label=args.label,
                          keep_dirs=args.keep_dirs, log_level=logging.WARNING if args.verbose else logging.CRITICAL)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    result = asyncio.run(run_suite(tasks, options, args.output))
    print(summary_table(result))
    print(f"results: {args.output}")
    return int(any(row.get("error") or row.get("harness_error") for row in result["runs"]))


if __name__ == "__main__":
    raise SystemExit(main())
