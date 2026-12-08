"""Layer guards: imports may only point where backend/layers.toml allows (ratcheting baselines).

The layer table is backend/layers.toml; docs/kernel-refactor/layers.md is
generated from it. Two directions are checked, each against its own baseline,
and either baseline may only go down:

- Upward (kernel_import_baseline.txt): a file of a layer with ``may_import``
  (the foundation and the kernel) imports a layer it may not. One line per
  (file, imported module).
- Into the kernel (kernel_reverse_import_baseline.txt): a file outside the
  kernel imports a kernel module or name outside ``kernel_public``, or any
  underscore-private name of a kernel module. One line per (file, target).

What counts: every import statement, at module level or lazy inside a function,
including those under `if TYPE_CHECKING:` (marked as such), relative imports
(resolved), and importlib.import_module / __import__ calls with a literal module
name. For the upward check `from pkg import a, b` of a top-level package counts
once per name, as the plan's statistics did. Imports between modules of tool/
count too: tool/framework/registry.py importing a general or product tool is a
kernel file importing an upper layer. Only source is parsed; nothing is imported
or started.

Regenerate the baselines (after removing imports) with
    cd backend && uv run python scripts/kernel_import_baseline.py --write
"""
from __future__ import annotations  # the script also runs on a bare python3, without the project environment

import ast
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
LAYER_FILE = BACKEND / "layers.toml"
BASELINE = Path(__file__).with_name("kernel_import_baseline.txt")
REVERSE_BASELINE = Path(__file__).with_name("kernel_reverse_import_baseline.txt")
SCRIPT = "scripts/kernel_import_baseline.py"
REGENERATE = f"cd backend && uv run python {SCRIPT} --write"

DATA = tomllib.loads(LAYER_FILE.read_text(encoding="utf-8"))

# The complete layer table, lowest first. Every top-level package or module of
# backend/ must be in exactly one layer (or in NOT_LAYERED); an unclassified one
# fails test_every_backend_package_is_classified.
LAYERS: dict[str, tuple[str, ...]] = {layer["name"]: tuple(layer["packages"]) for layer in DATA["layers"]}
LAYER_ORDER = tuple(LAYERS)
#: The layers whose files are checked, and what each may import.
MAY_IMPORT: dict[str, frozenset[str]] = {layer["name"]: frozenset(layer["may_import"])
                                         for layer in DATA["layers"] if "may_import" in layer}
KERNEL_MAY_IMPORT = MAY_IMPORT["kernel"]
NOT_LAYERED = frozenset(DATA["not_layered"])

TOOL_PACKAGE_LAYERS: dict[str, str] = dict(DATA["tool"]["packages"])
TOOL_ROOT_MODULES = frozenset(DATA["tool"]["root_modules"])
TOOL_ROOT_LAYER: str = DATA["tool"]["root_layer"]
#: Modules whose layer differs from their package's.
MODULE_LAYERS: dict[str, str] = dict(DATA["modules"])
#: Kernel modules other packages may import: "*" (every public name, and submodules) or the names.
KERNEL_PUBLIC: dict[str, object] = {module: names if names == "*" else frozenset(names)
                                    for module, names in DATA["kernel_public"].items()}


def _legacy_modules(path: str) -> dict[str, str]:
    """Read a package's alias declaration without importing application code."""
    tree = ast.parse((BACKEND / path).read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "LEGACY_MODULES"
                                                for t in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError(f"Missing LEGACY_MODULES in {path}")


MODULE_ALIASES = {f"{package}.{old}": target
                  for package, path in (("agent", "agent/__init__.py"), ("session", "session/__init__.py"),
                                        ("tool", "tool/legacy_modules.py"))
                  for old, target in _legacy_modules(path).items()}
MOVED_MODULE_PACKAGES = {target.rpartition(".")[0] for target in MODULE_ALIASES.values()}

PACKAGE_LAYER = {name: layer for layer, names in LAYERS.items() for name in names}
SKIP_DIRS = {"__pycache__", ".venv", "node_modules"}


@dataclass(frozen=True)
class Import:
    file: str      # importing file, relative to backend/
    line: int
    module: str    # imported backend module, or package.name for `from package import name`
    layer: str     # the imported module's layer
    kind: str      # "top", "lazy", "type-checking" or "dynamic"


def backend_packages() -> set[str]:
    """Top-level packages (directories holding Python files) and modules of backend/."""
    found = set()
    for entry in BACKEND.iterdir():
        if entry.name.startswith(".") or entry.name in SKIP_DIRS:
            continue
        if entry.is_dir() and any(_python_files(entry)):
            found.add(entry.name)
        elif entry.suffix == ".py":
            found.add(entry.stem)
    return found


def _python_files(directory: Path):
    for path in sorted(directory.rglob("*.py")):
        if not SKIP_DIRS.intersection(path.relative_to(directory).parts):
            yield path


def _module_name(path: Path) -> str:
    parts = list(path.relative_to(BACKEND).with_suffix("").parts)
    if parts[-1] == "__init__" and len(parts) > 1:
        parts.pop()
    return ".".join(parts)


def files_of(layer: str) -> list[Path]:
    """The Python files of ``layer``: its packages, its part of tool/, and its module overrides."""
    files = []
    for package in LAYERS[layer]:
        entry = BACKEND / package
        files.extend(_python_files(entry) if entry.is_dir() else [entry.with_suffix(".py")])
    tool = BACKEND / "tool"
    if layer == TOOL_ROOT_LAYER:
        files.extend(sorted(tool.glob("*.py")))
    for name, owner in TOOL_PACKAGE_LAYERS.items():
        if owner == layer:
            files.extend(_python_files(tool / name))
    return sorted({path for path in files if path.is_file() and file_layer(path) == layer}
                  | {path for module, owner in MODULE_LAYERS.items() if owner == layer
                     for path in _module_files(module)})


def _module_files(module: str) -> list[Path]:
    path = BACKEND / module.replace(".", "/")
    return list(_python_files(path)) if path.is_dir() else [path.with_suffix(".py")]


def file_layer(path: Path) -> str | None:
    return layer_of(_module_name(path))


def kernel_files() -> list[Path]:
    return files_of("kernel")


def layer_of(module: str) -> str | None:
    """Layer of a backend module; None for anything outside backend/ (stdlib, third party)."""
    module = canonical_module(module)
    parts = module.split(".")
    top = parts[0]
    if top in NOT_LAYERED:
        return "not-layered"
    if top == "tool":
        if len(parts) == 1 or parts[1] in TOOL_ROOT_MODULES:
            return TOOL_ROOT_LAYER
        return TOOL_PACKAGE_LAYERS.get(parts[1], "unclassified")
    for prefix, layer in MODULE_LAYERS.items():
        if module == prefix or module.startswith(prefix + "."):
            return layer
    if top in PACKAGE_LAYER:
        return PACKAGE_LAYER[top]
    return "unclassified" if top in _PACKAGES else None


_PACKAGES = backend_packages()


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: Path):
        self.relative = path.relative_to(BACKEND).as_posix()
        # The package a relative import starts from: the file's directory.
        self.package = list(path.relative_to(BACKEND).parent.parts)
        self.depth = 0
        self.type_checking = 0
        self.found: list[tuple[str, int, str]] = []  # (module, line, kind)
        #: Each imported name: (module, name or None for `import module`, line, kind).
        self.names: list[tuple[str, str | None, int, str]] = []

    def _kind(self) -> str:
        if self.type_checking:
            return "type-checking"
        return "lazy" if self.depth else "top"

    def visit_FunctionDef(self, node):
        self.depth += 1
        self.generic_visit(node)
        self.depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_Lambda = visit_FunctionDef

    def visit_If(self, node):
        guarded = "TYPE_CHECKING" in ast.unparse(node.test)
        self.visit(node.test)
        self.type_checking += guarded
        for child in node.body:
            self.visit(child)
        self.type_checking -= guarded
        for child in node.orelse:
            self.visit(child)

    def visit_Import(self, node):
        for alias in node.names:
            self.found.append((alias.name, node.lineno, self._kind()))
            self.names.append((alias.name, None, node.lineno, self._kind()))

    def visit_ImportFrom(self, node):
        if node.level:
            base = self.package[:len(self.package) - (node.level - 1)] if node.level > 1 else self.package
            module = ".".join([*base, *([node.module] if node.module else [])])
        else:
            module = node.module or ""
        names = [alias.name for alias in node.names]
        for name in names:
            if module:
                self.names.append((module, name, node.lineno, self._kind()))
            else:
                self.names.append((name, None, node.lineno, self._kind()))
        if not module:  # `from .. import x` at the top of backend/: each name is a top-level module
            for name in names:
                self.found.append((name, node.lineno, self._kind()))
        elif (("." not in module and module in _PACKAGES) or module in MOVED_MODULE_PACKAGES) and names != ["*"]:
            # `from light import production, prompt`: one import per name.
            for name in names:
                self.found.append((f"{module}.{name}", node.lineno, self._kind()))
        else:
            self.found.append((module, node.lineno, self._kind()))

    def visit_Call(self, node):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if (name in {"import_module", "__import__"} and node.args and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str) and not node.args[0].value.startswith(".")):
            self.found.append((node.args[0].value, node.lineno, "dynamic"))
            self.names.append((node.args[0].value, None, node.lineno, "dynamic"))
        self.generic_visit(node)


def _visit(path: Path) -> _Visitor:
    visitor = _Visitor(path)
    visitor.visit(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
    return visitor


def canonical_module(module: str) -> str:
    """Map legacy module references, including imported attributes, to their current owner."""
    head, dot, tail = module.partition(".")
    child, subdot, rest = tail.partition(".")
    return MODULE_ALIASES.get(head + dot + child, head + dot + child) + subdot + rest


def test_legacy_module_aliases_cannot_bypass_their_owners_layer():
    assert canonical_module("session.image_pref.get") == "image.preferences.get"
    assert layer_of("session.image_pref") == layer_of("image.preferences") == "products"


def _resolve(module: str) -> str:
    """An attribute imported from a package belongs to that package's layer."""
    module = canonical_module(module)
    parts = module.split(".")
    if parts[0] == "tool" and len(parts) > 1:
        candidate = BACKEND / "tool" / parts[1]
        if not (candidate.with_suffix(".py").is_file() or candidate.is_dir()):
            return "tool"
    return module


# --- upward: the foundation and the kernel ------------------------------------

def scan() -> list[Import]:
    """Every import in a checked layer's file that targets a layer it may not import."""
    violations = []
    for source, allowed in MAY_IMPORT.items():
        for path in files_of(source):
            visitor = _visit(path)
            for module, line, kind in visitor.found:
                module = canonical_module(module)
                layer = layer_of(_resolve(module))
                if layer is not None and layer not in allowed:
                    violations.append(Import(visitor.relative, line, module, layer, kind))
    return violations


def tally(imports: list[Import]) -> Counter:
    return Counter((item.file, item.module) for item in imports)


def render_baseline(imports: list[Import]) -> str:
    """The upward baseline file for these imports: a header with totals, then one line per entry."""
    groups = defaultdict(list)
    for item in imports:
        groups[(item.file, item.module)].append(item)
    lines = [
        "# Imports of a layer a file's layer may not import (backend/layers.toml, may_import): the ratchet",
        "# baseline of tests/unit/test_kernel_import_direction.py. One line per (file, imported module):",
        "# file, module, count, imported layer, how the imports are written.",
        f"# Generated by `{REGENERATE}`. Do not edit by hand. Counts may only go down.",
    ]
    for source in MAY_IMPORT:
        own = [item for item in imports if layer_of(_module_name(BACKEND / item.file)) == source]
        by_layer = Counter(item.layer for item in own)
        targets = [layer for layer in LAYER_ORDER if layer not in MAY_IMPORT[source]]
        extra = sorted(set(by_layer) - set(targets))
        lines.append(f"# {source} files {len(own)}: "
                     + ", ".join(f"{layer} {by_layer[layer]}" for layer in [*targets, *extra]))
        if source == "kernel":
            inside_tool = [item for item in own if item.file.startswith("tool/") and item.module.startswith("tool.")]
            between = by_layer - Counter(item.layer for item in inside_tool)
            lines.append(f"#   between packages {sum(between.values())}: "
                         + ", ".join(f"{layer} {between[layer]}" for layer in [*targets, *extra]))
            lines.append(f"#   inside tool/ {len(inside_tool)}: "
                         + ", ".join(f"{file} {count}"
                                     for file, count in sorted(Counter(i.file for i in inside_tool).items())))
    for (file, module), items in sorted(groups.items()):
        kinds = Counter(item.kind for item in items)
        how = " ".join(f"{kind}={kinds[kind]}" for kind in ("top", "lazy", "type-checking", "dynamic") if kinds[kind])
        lines.append(f"{file}  {module}  {len(items)}  {items[0].layer}  {how}")
    return "\n".join(lines) + "\n"


def read_baseline(path: Path = BASELINE) -> Counter:
    entries = Counter()
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not raw.strip() or raw.startswith("#"):
            continue
        fields = raw.split()
        if len(fields) < 3 or not fields[2].isdigit():
            raise ValueError(f"{path.name}:{number}: expected 'file  module  count  ...', got {raw!r}")
        entries[(fields[0], fields[1])] += int(fields[2])
    return entries


def compare(current: Counter, baseline: Counter) -> tuple[dict, dict]:
    """(grown, shrunk): entries above the baseline, and baseline entries now lower or gone."""
    grown = {key: (baseline.get(key, 0), count) for key, count in current.items() if count > baseline.get(key, 0)}
    shrunk = {key: (count, current.get(key, 0)) for key, count in baseline.items() if current.get(key, 0) < count}
    return grown, shrunk


def describe_growth(grown: dict, imports: list[Import]) -> str:
    lines = []
    for (file, module), (was, now) in sorted(grown.items()):
        sites = [item for item in imports if (item.file, item.module) == (file, module)]
        where = ", ".join(f"{file}:{item.line} ({item.kind})" for item in sites)
        lines.append(f"  {file} -> {module} [{sites[0].layer}]: baseline {was}, now {now}; at {where}")
    return "\n".join(lines)


def describe_shrink(shrunk: dict) -> str:
    return "\n".join(f"  {file} -> {module}: baseline {was}, now {now}"
                     for (file, module), (was, now) in sorted(shrunk.items()))


# --- into the kernel: what other packages import from it ---------------------

def _is_module(module: str) -> bool:
    path = BACKEND / module.replace(".", "/")
    return path.with_suffix(".py").is_file() or (path / "__init__.py").is_file()


def _public(module: str, name: str | None) -> bool:
    """Whether ``kernel_public`` admits ``name`` of ``module`` (``None``: the module itself)."""
    for entry, names in KERNEL_PUBLIC.items():
        if names == "*" and (module == entry or module.startswith(entry + ".")):
            return name is None or not name.startswith("_")
        if module == entry:
            return name is not None and name in names
    return False


def _private(module: str, name: str | None) -> bool:
    parts = [*module.split(".")[1:], *([name] if name else [])]
    return any(part.startswith("_") and not (part.startswith("__") and part.endswith("__")) for part in parts)


def reverse_scan() -> list[Import]:
    """Every import by a file outside the kernel of a kernel module or name outside ``kernel_public``.

    ``Import.module`` is the target: ``module`` for a module import,
    ``module:name`` for a name. ``Import.layer`` is "private" for an
    underscore name, else "internal".
    """
    violations = []
    sources = [layer for layer in LAYER_ORDER if layer not in MAY_IMPORT]
    for path in sorted({path for layer in sources for path in files_of(layer)}):
        visitor = _visit(path)
        for module, name, line, kind in visitor.names:
            module = canonical_module(module)
            if name is not None and _is_module(canonical_module(f"{module}.{name}")):
                module, name = canonical_module(f"{module}.{name}"), None
            if layer_of(_resolve(module)) != "kernel" or module.split(".")[0] in NOT_LAYERED:
                continue
            if _private(module, name):
                category = "private"
            elif _public(module, name):
                continue
            else:
                category = "internal"
            target = module if name is None else f"{module}:{name}"
            violations.append(Import(visitor.relative, line, target, category, kind))
    return violations


def render_reverse_baseline(imports: list[Import]) -> str:
    groups = defaultdict(list)
    for item in imports:
        groups[(item.file, item.module)].append(item)
    by_category = Counter(item.layer for item in imports)
    by_module = Counter(item.module.partition(":")[0] for item in imports)
    lines = [
        "# Imports into the kernel outside its public list (backend/layers.toml, kernel_public): the ratchet",
        "# baseline of tests/unit/test_kernel_import_direction.py. One line per (file, target): file,",
        "# module or module:name, count, private (an underscore name) or internal (not in the list), how written.",
        f"# Generated by `{REGENERATE}`. Do not edit by hand. Counts may only go down.",
        f"# Total {len(imports)}: private {by_category['private']}, internal {by_category['internal']}",
        "#   most imported: " + ", ".join(f"{module} {count}" for module, count in by_module.most_common(12)),
    ]
    for (file, target), items in sorted(groups.items()):
        kinds = Counter(item.kind for item in items)
        how = " ".join(f"{kind}={kinds[kind]}" for kind in ("top", "lazy", "type-checking", "dynamic") if kinds[kind])
        lines.append(f"{file}  {target}  {len(items)}  {items[0].layer}  {how}")
    return "\n".join(lines) + "\n"


# --- tests -------------------------------------------------------------------

def test_every_backend_package_is_classified():
    known = set(PACKAGE_LAYER) | NOT_LAYERED | {"tool"}  # tool/ is classified file by file
    unknown = sorted(_PACKAGES - known)
    assert not unknown, (
        f"backend/ has top-level packages or modules that are not in the layer table: {', '.join(unknown)}. "
        "Add each one to a layer in backend/layers.toml (foundation, kernel, exec+ext, memory, "
        "platform-services or products; interface for entry points) so the import checks know where it "
        "stands, then regenerate docs/kernel-refactor/layers.md (scripts/kernel_docs.py --write).")
    duplicated = sorted(name for name in PACKAGE_LAYER if sum(name in names for names in LAYERS.values()) > 1)
    assert not duplicated, f"packages listed in more than one layer: {', '.join(duplicated)}"
    tool = BACKEND / "tool"
    assert {path.stem for path in tool.glob("*.py")} == TOOL_ROOT_MODULES
    assert {p.name for p in tool.iterdir() if p.is_dir() and any(p.glob("*.py"))} == set(TOOL_PACKAGE_LAYERS)
    layers = set(LAYERS)
    assert all(allowed <= layers for allowed in MAY_IMPORT.values())
    assert set(TOOL_PACKAGE_LAYERS.values()) | set(MODULE_LAYERS.values()) | {TOOL_ROOT_LAYER} <= layers
    assert all(_is_module(module) and layer_of(module) == "kernel" for module in KERNEL_PUBLIC), (
        "kernel_public in backend/layers.toml lists a module that is not a kernel module")


def test_kernel_public_list_admits_only_what_it_names():
    assert _public("agent.extensions", "use") and _public("agent.extensions.inbox", "NewInput")
    assert _public("session.session", "get_session")
    assert not _public("session.session", "save_part")
    assert not _public("session.session", None), "a whole restricted module exposes every name"
    assert not _public("agent.loop", "run_loop")
    assert _private("agent.driver", "_current_lease") and _private("agent.tools._internal", None)
    assert not _private("agent.extensions", "__all__")


def test_checked_layers_add_no_forbidden_imports():
    imports = scan()
    assert BASELINE.exists(), f"{BASELINE.name} is missing; create it with `{REGENERATE}`"
    grown, _ = compare(tally(imports), read_baseline())
    assert not grown, (
        "Files of the foundation or the kernel import layers beyond the baseline (kernel_import_baseline.txt):\n"
        + describe_growth(grown, imports) + "\n"
        "The foundation (core, db, cache, bus, blob, storage, models, audit) may import only itself. The kernel "
        "(agent, session, question, permission, command, snapshot and the framework and platform loader of "
        "tool/) may import only the foundation and itself (backend/layers.toml). Keep the new logic in its own "
        "package and let that package call down, or pass the value in from the caller. Do not move the import "
        "into a function to hide it: lazy and TYPE_CHECKING imports count too. If the import is truly "
        f"unavoidable, run `cd backend && uv run python {SCRIPT} --write --allow-increase` and give the reason "
        "in the change description.")


def test_import_baseline_is_current():
    assert BASELINE.exists(), f"{BASELINE.name} is missing; create it with `{REGENERATE}`"
    _, shrunk = compare(tally(scan()), read_baseline())
    assert not shrunk, (
        "Forbidden imports were removed (good), but kernel_import_baseline.txt still lists them:\n"
        + describe_shrink(shrunk) + "\n"
        f"Run `{REGENERATE}` and commit the updated baseline, so the baseline only goes down and the removed "
        "imports cannot come back unnoticed.")


def test_other_packages_import_only_the_kernels_public_names():
    imports = reverse_scan()
    assert REVERSE_BASELINE.exists(), f"{REVERSE_BASELINE.name} is missing; create it with `{REGENERATE}`"
    grown, _ = compare(tally(imports), read_baseline(REVERSE_BASELINE))
    assert not grown, (
        "Files outside the kernel import kernel internals beyond the baseline "
        "(kernel_reverse_import_baseline.txt):\n" + describe_growth(grown, imports) + "\n"
        "Outside the kernel, import only what kernel_public in backend/layers.toml lists, and never an "
        "underscore name. If the kernel lacks what you need, give it a public name (or an extension point "
        "in agent.extensions) and list it there; do not reach into a private one. If the import is truly "
        f"unavoidable, run `cd backend && uv run python {SCRIPT} --write --allow-increase` and give the reason "
        "in the change description.")


def test_reverse_import_baseline_is_current():
    assert REVERSE_BASELINE.exists(), f"{REVERSE_BASELINE.name} is missing; create it with `{REGENERATE}`"
    _, shrunk = compare(tally(reverse_scan()), read_baseline(REVERSE_BASELINE))
    assert not shrunk, (
        "Imports of kernel internals were removed (good), but kernel_reverse_import_baseline.txt still lists "
        "them:\n" + describe_shrink(shrunk) + "\n"
        f"Run `{REGENERATE}` and commit the updated baseline, so it only goes down.")


def test_layer_page_is_current():
    from scripts import kernel_docs

    page = kernel_docs.LAYER_PAGE
    assert page.exists() and page.read_text(encoding="utf-8") == kernel_docs.render_layer_page(), (
        f"{page.relative_to(kernel_docs.REPOSITORY)} is generated from backend/layers.toml and is stale. "
        f"Run `{kernel_docs.COMMAND}` and commit the page.")
