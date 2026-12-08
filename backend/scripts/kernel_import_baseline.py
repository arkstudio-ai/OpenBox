"""Show or regenerate the layer import baselines (tests/unit/kernel_import_baseline.txt and
tests/unit/kernel_reverse_import_baseline.txt).

    cd backend && uv run python scripts/kernel_import_baseline.py            # compare, print totals
    cd backend && uv run python scripts/kernel_import_baseline.py --write    # rewrite after removing imports

--write refuses to record new or larger entries: the baselines only go down.
--allow-increase records them anyway; give the reason in the change description.
The layer table is backend/layers.toml; the counting rules live in
tests/unit/test_kernel_import_direction.py. Only source is parsed and only the
standard library is used, so a bare python3 (3.11 or later) works as well as
`uv run python` (for example in a worktree without backend/.venv).
"""
import argparse
from collections import Counter
from pathlib import Path
import sys

BACKEND = Path(__file__).resolve().parents[1]
# This checkout's tests package, not one an installed environment points at.
sys.path.insert(0, str(BACKEND))

from tests.unit import test_kernel_import_direction as guard  # noqa: E402

#: (baseline file, scan, render) for each direction.
DIRECTIONS = (
    (guard.BASELINE, guard.scan, guard.render_baseline),
    (guard.REVERSE_BASELINE, guard.reverse_scan, guard.render_reverse_baseline),
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="rewrite the baseline files")
    parser.add_argument("--allow-increase", action="store_true",
                        help="with --write, also record new or larger entries")
    args = parser.parse_args(argv)

    status = 0
    for path, scan, render in DIRECTIONS:
        imports = scan()
        rendered = render(imports)
        baseline = guard.read_baseline(path) if path.exists() else Counter()
        grown, shrunk = guard.compare(guard.tally(imports), baseline)
        print(f"{path.name}:")
        print("\n".join(line[2:] for line in rendered.splitlines()
                        if line.startswith(("#   ", "# Total")) or (line.startswith("# ") and " files " in line)))
        if grown:
            print(f"\nAbove the baseline ({len(grown)} entries):\n" + guard.describe_growth(grown, imports))
        if shrunk:
            print(f"\nBelow the baseline ({len(shrunk)} entries):\n" + guard.describe_shrink(shrunk))

        if not args.write:
            if not grown and not shrunk:
                print("The baseline matches the source.\n")
            status |= 1 if grown or shrunk else 0
            continue
        if grown and not args.allow_increase and path.exists():
            print("\nNot written: the baseline only goes down. Remove the new imports, or rerun with "
                  "--allow-increase and give the reason in the change description.\n")
            status = 1
            continue
        current = path.read_text(encoding="utf-8") if path.exists() else ""
        if rendered == current:
            print(f"{path.relative_to(BACKEND)} is already up to date.\n")
            continue
        path.write_text(rendered, encoding="utf-8")
        print(f"Wrote {path.relative_to(BACKEND)} ({len(guard.tally(imports))} entries).\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
