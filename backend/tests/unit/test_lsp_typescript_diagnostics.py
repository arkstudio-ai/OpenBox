"""TypeScript diagnostics check an edited file the way its project builds it.

`npx tsc --noEmit <file>` ignores tsconfig.json: TypeScript 6 refuses with
TS5112 whenever one is present, TypeScript 5 reports TS17004 on every .tsx
file, and without a local install npx downloads an unrelated `tsc` package.
"""
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from lsp.diagnostics import Diagnostic, run_diagnostics
from lsp.format import PROGRAMS

REPO_TYPESCRIPT = Path(__file__).resolve().parents[3] / "frontend-v2" / "node_modules" / "typescript"

# Answers like TypeScript 6: a file named on the command line next to a
# tsconfig.json is refused; `-p <config>` prints the answer stored under that
# config's name ("project" for `-p .`).
_STUB_TSC = """#!/bin/sh
printf '%s|%s\\n' "$PWD" "$*" >> {log}
for a; do c=$a; done
[ "$c" = . ] && c=project
case "$*" in
  *"-p "*) [ -f "{answers}/$c" ] || exit 0; cat "{answers}/$c"; exit 2 ;;
esac
d=$PWD
while [ -n "$d" ]; do
  if [ -f "$d/tsconfig.json" ]; then echo "error TS5112: tsconfig.json is present but will not be loaded."; exit 1; fi
  d=${{d%/*}}
done
[ -f "{answers}/file" ] || exit 0
cat "{answers}/file"; exit 2
"""


class _Shell:
    """/bin/sh as the Action Server's /execute runs it, with PATH limited to ``bin_dir`` and the base system."""

    def __init__(self, bin_dir, *extra):
        self.path = os.pathsep.join([str(bin_dir), *map(str, extra), "/usr/bin", "/bin"])
        self.commands = []

    async def execute(self, command, timeout=120, workdir="/workspace"):
        self.commands.append(command)
        proc = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, timeout=timeout,
                              env={"PATH": self.path})
        return SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


@pytest.fixture
def world(tmp_path):
    """A PATH directory whose npx must never run, and a stub tsc that logs where and how it ran."""
    path_dir, answers = tmp_path / "path", tmp_path / "answers"
    path_dir.mkdir()
    answers.mkdir()
    npx = path_dir / "npx"
    npx.write_text("#!/bin/sh\necho 'src/App.tsx(1,1): error TS0000: npx ran' ; exit 3\n")
    npx.chmod(0o755)
    log = tmp_path / "tsc.log"
    stub = tmp_path / "stub-tsc"
    stub.write_text(_STUB_TSC.format(log=log, answers=answers))
    stub.chmod(0o755)

    def install(directory):
        target = directory / "node_modules" / ".bin" / "tsc"
        target.parent.mkdir(parents=True)
        target.symlink_to(stub)

    def runs():
        return [line.split("|", 1) for line in log.read_text().splitlines()] if log.exists() else []

    return SimpleNamespace(root=tmp_path, path_dir=path_dir, answers=answers, stub=stub, install=install,
                           runs=runs, shell=_Shell(path_dir))


async def test_a_project_file_is_checked_with_its_tsconfig_and_only_its_errors_kept(world):
    project = world.root / "app (copy)"
    (project / "src").mkdir(parents=True)
    (project / "tsconfig.json").write_text('{"compilerOptions": {"jsx": "react-jsx"}}')
    world.install(project)
    (world.answers / "project").write_text(
        "src/App.tsx(2,5): error TS2322: Type 'string' is not assignable to type 'number'.\n"
        "  The expected type comes from here.\n"
        "src/other.ts(1,1): error TS1005: ';' expected.\n"
    )

    found = await run_diagnostics(world.shell, f"{project}/src/App.tsx")

    assert found == [Diagnostic(2, 5, "error", "Type 'string' is not assignable to type 'number'.", "tsc")]
    assert world.runs() == [[str(project), "--noEmit --pretty false -p ."]]


async def test_a_reference_only_tsconfig_checks_its_sibling_configs(world):
    """Vite's tsconfig.json lists tsconfig.app.json and tsconfig.node.json and includes no file itself."""
    project = world.root / "vite"
    (project / "src" / "(shop)").mkdir(parents=True)
    (project / "tsconfig.json").write_text('{"files": [], "references": [{"path": "./tsconfig.app.json"}]}')
    (project / "tsconfig.app.json").write_text('{"include": ["src"]}')
    (project / "tsconfig.node.json").write_text('{"include": ["vite.config.ts"]}')
    world.install(project)
    (world.answers / "tsconfig.app.json").write_text(
        "src/(shop)/page.ts(1,14): error TS2322: Type 'number' is not assignable to type 'string'.\n")

    found = await run_diagnostics(world.shell, f"{project}/src/(shop)/page.ts")

    assert [(d.line, d.column) for d in found] == [(1, 14)]
    assert [args for _, args in world.runs()] == [
        "--noEmit --pretty false -p .",
        "--noEmit --pretty false -p tsconfig.app.json",
        "--noEmit --pretty false -p tsconfig.node.json",
    ]


async def test_a_file_outside_any_project_is_checked_alone_with_modern_flags(world):
    (world.path_dir / "tsc").symlink_to(world.stub)
    lone = world.root / "lone"
    lone.mkdir()
    (world.answers / "file").write_text("Bad.tsx(1,7): error TS2322: Type 'string' is not assignable to type 'number'.\n")

    found = await run_diagnostics(world.shell, f"{lone}/Bad.tsx")

    assert [(d.line, d.column) for d in found] == [(1, 7)]
    [(directory, args)] = world.runs()
    assert directory == str(lone)
    assert "--jsx preserve" in args and args.endswith(f"{lone}/Bad.tsx")


async def test_without_tsc_the_check_reports_nothing_and_downloads_nothing(world):
    (world.root / "src").mkdir()
    (world.root / "tsconfig.json").write_text("{}")

    assert await run_diagnostics(world.shell, f"{world.root}/src/App.tsx") == []
    assert len(world.shell.commands) == 1
    # Another project in this space may have its own TypeScript.
    assert PROGRAMS.get(world.shell, "node") is None


@pytest.mark.skipif(not (REPO_TYPESCRIPT / "bin" / "tsc").exists() or shutil.which("node") is None,
                    reason="needs node and frontend-v2's TypeScript (npm ci in frontend-v2)")
async def test_real_typescript_reports_the_files_own_errors(tmp_path):
    project = tmp_path / "probe"
    (project / "src").mkdir(parents=True)
    (project / "tsconfig.json").write_text(
        '{"compilerOptions": {"jsx": "preserve", "strict": true, "noEmit": true, "types": []}}')
    (project / "src" / "App.tsx").write_text(
        "declare global { namespace JSX { interface IntrinsicElements { div: { children?: string } } } }\n"
        "export const n: number = 'x';\n"
        "export const el = <div>hi</div>;\n")
    (project / "src" / "other.ts").write_text("export const o: string = 1;\n")
    (project / "node_modules" / ".bin").mkdir(parents=True)
    (project / "node_modules" / "typescript").symlink_to(REPO_TYPESCRIPT)
    (project / "node_modules" / ".bin" / "tsc").symlink_to("../typescript/bin/tsc")
    shell = _Shell(tmp_path / "empty", Path(shutil.which("node")).parent)

    found = await run_diagnostics(shell, f"{project}/src/App.tsx")

    assert [(d.line, d.column, d.source) for d in found] == [(2, 14, "tsc")]
