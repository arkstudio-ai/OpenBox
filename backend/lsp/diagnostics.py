"""LSP diagnostics: check files for errors after edit/write.

Runs language-specific compile/lint checks inside the sandbox and parses
the output into structured diagnostics that get injected into tool results,
allowing the LLM to self-correct errors.
"""
import os
import posixpath
import re
import shlex
from dataclasses import dataclass
from typing import Callable

from core.log import create_logger
from lsp.format import COMMAND_NOT_FOUND, PROGRAMS

log = create_logger("lsp.diagnostics")


@dataclass
class Diagnostic:
    line: int
    column: int
    severity: str  # "error", "warning", "info"
    message: str
    source: str


# TypeScript checks the file the way its project builds it. `tsc <file>` ignores
# tsconfig.json: TypeScript 6 refuses to run at all (TS5112) and TypeScript 5
# reports false errors such as TS17004 on every .tsx file. So the nearest
# tsconfig.json above the file is checked with `-p`, plus its sibling
# tsconfig.*.json when it only lists references (Vite's layout); without one,
# the file alone is checked with flags that accept modern sources. The first
# output line is the directory tsc ran in, which _parse_tsc needs to keep only
# this file's diagnostics. tsc comes from the nearest node_modules/.bin or PATH,
# never an npx download; with neither the check reports nothing.
_TYPESCRIPT_CHECK = """f={file}
case $f in /*) ;; *) exit 0 ;; esac
p= d=${f%/*}
while [ -n "$d" ]; do
  if [ -f "$d/tsconfig.json" ]; then p=$d; break; fi
  d=${d%/*}
done
t= b=${p:-${f%/*}}
while [ -n "$b" ]; do
  if [ -x "$b/node_modules/.bin/tsc" ]; then t=$b/node_modules/.bin/tsc; break; fi
  b=${b%/*}
done
[ -n "$t" ] || t=$(command -v tsc) || exit 0
if [ -z "$p" ]; then
  cd "${f%/*}/" || exit 0
  printf '%s\\n' "$PWD"
  exec "$t" --noEmit --pretty false --strict false --jsx preserve --target es2022 --module esnext \\
    --moduleResolution bundler --allowImportingTsExtensions --skipLibCheck "$f" 2>&1
fi
cd "$p" || exit 0
printf '%s\\n' "$PWD"
s=0
"$t" --noEmit --pretty false -p . 2>&1 || s=$?
if grep -q '"references"' tsconfig.json; then
  for c in tsconfig.*.json; do
    [ -f "$c" ] || continue
    "$t" --noEmit --pretty false -p "$c" 2>&1 || s=$?
  done
fi
exit $s"""


@dataclass(frozen=True)
class _Check:
    #: The program whose absence (exit 127) is remembered per execution space.
    program: str
    #: Shell command; ``{file}`` becomes the quoted path.
    command: str
    #: Output parser for (output, file_path); the shared one when None.
    parse: Callable[[str, str], list[Diagnostic]] | None = None


def _parse_tsc(output: str, file_path: str) -> list[Diagnostic]:
    """tsc's diagnostics for ``file_path`` alone, from the output of _TYPESCRIPT_CHECK."""
    directory, _, report = output.partition("\n")
    wanted = posixpath.normpath(file_path)
    diagnostics = []
    for line in report.splitlines():
        m = _PATTERN_TSC.match(line.strip())
        if m and posixpath.normpath(posixpath.join(directory, m.group("file"))) == wanted:
            found = Diagnostic(
                line=int(m.group("line")), column=int(m.group("col")),
                severity=m.group("sev"), message=m.group("msg").strip(), source="tsc",
            )
            if found not in diagnostics:  # Two configs may both include the file.
                diagnostics.append(found)
    return diagnostics


# File extension -> checks, tried in order until one exits non-zero.
LANGUAGE_CHECKS: dict[str, list[_Check]] = {
    ".py": [_Check("python3", "python3 -m py_compile {file} 2>&1")],
    ".ts": [_Check("node", _TYPESCRIPT_CHECK, _parse_tsc)],
    ".tsx": [_Check("node", _TYPESCRIPT_CHECK, _parse_tsc)],
    ".js": [_Check("node", "node --check {file} 2>&1")],
    ".go": [_Check("go", "go vet {file} 2>&1")],
    ".rs": [_Check("cargo", "cargo check --message-format=short 2>&1 | head -20")],
}

# Common patterns for parsing compiler/linter output
# file:line:col: severity: message
_PATTERN_COLON = re.compile(
    r"^(?P<file>[^:]+):(?P<line>\d+):(?P<col>\d+):\s*(?P<sev>error|warning|info|note):\s*(?P<msg>.+)$"
)
# file(line,col): error TSxxxx: message  (the path may hold parentheses: app/(shop)/page.tsx)
_PATTERN_TSC = re.compile(
    r"^(?P<file>.+)\((?P<line>\d+),(?P<col>\d+)\):\s*(?P<sev>error|warning)\s+TS\d+:\s*(?P<msg>.+)$"
)
# SyntaxError: ...  (Python py_compile output)
_PATTERN_PYTHON = re.compile(
    r"^\s*File \"(?P<file>[^\"]+)\", line (?P<line>\d+)"
)
_PATTERN_PYTHON_MSG = re.compile(
    r"^(?:SyntaxError|IndentationError|TabError):\s*(?P<msg>.+)$"
)


def _parse_output(output: str, file_path: str) -> list[Diagnostic]:
    """Parse compiler/linter output into Diagnostic objects."""
    diagnostics = []
    lines = output.strip().split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue

        # Try colon pattern: file:line:col: error: msg
        m = _PATTERN_COLON.match(line)
        if m:
            diagnostics.append(Diagnostic(
                line=int(m.group("line")),
                column=int(m.group("col")),
                severity=m.group("sev"),
                message=m.group("msg").strip(),
                source="compiler",
            ))
            i += 1
            continue

        # Try Python pattern: File "...", line N + next line SyntaxError
        m = _PATTERN_PYTHON.match(line)
        if m:
            py_line = int(m.group("line"))
            # Look ahead for the error message
            msg = "Syntax error"
            for j in range(i + 1, min(i + 4, len(lines))):
                m2 = _PATTERN_PYTHON_MSG.match(lines[j].strip())
                if m2:
                    msg = m2.group("msg")
                    break
            diagnostics.append(Diagnostic(
                line=py_line, column=0, severity="error",
                message=msg, source="python",
            ))
            i += 1
            continue

        # Fallback: if line contains "error" (case-insensitive), treat as generic error
        if "error" in line.lower() and file_path.split("/")[-1] in line:
            diagnostics.append(Diagnostic(
                line=0, column=0, severity="error",
                message=line[:200], source="generic",
            ))

        i += 1

    return diagnostics


async def run_diagnostics(sandbox, file_path: str, timeout: int = 15) -> list[Diagnostic]:
    """Run language-specific diagnostics on a file in the sandbox."""
    _, ext = os.path.splitext(file_path)
    checks = LANGUAGE_CHECKS.get(ext.lower(), [])
    if not checks:
        return []

    for check in checks:
        if PROGRAMS.get(sandbox, check.program) is False:
            continue  # Not installed in this space: its run would only report that.
        # The path comes from the model: one quoted word, never shell syntax.
        cmd = check.command.replace("{file}", shlex.quote(file_path))
        try:
            result = await sandbox.execute(cmd, timeout=timeout)
            if result.exit_code == COMMAND_NOT_FOUND:
                PROGRAMS.set(sandbox, check.program, False)
            if result.exit_code != 0:
                output = (getattr(result, "stdout", "") or "") + (getattr(result, "stderr", "") or "")
                return (check.parse or _parse_output)(output, file_path)
        except Exception as e:
            log.debug(f"Diagnostic check failed for {file_path}: {e}")

    return []


def format_diagnostics(diagnostics: list[Diagnostic]) -> str:
    """Format diagnostics as a string for tool output."""
    if not diagnostics:
        return ""

    errors = [d for d in diagnostics if d.severity == "error"]
    warnings = [d for d in diagnostics if d.severity == "warning"]

    lines = []
    if errors:
        lines.append(f"\n--- {len(errors)} error(s) detected ---")
        for e in errors[:10]:
            loc = f"Line {e.line}" if e.line > 0 else "Unknown location"
            lines.append(f"  {loc}: {e.message}")

    if warnings:
        lines.append(f"\n--- {len(warnings)} warning(s) ---")
        for w in warnings[:5]:
            loc = f"Line {w.line}" if w.line > 0 else "Unknown location"
            lines.append(f"  {loc}: {w.message}")

    return "\n".join(lines)
