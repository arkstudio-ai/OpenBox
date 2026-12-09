"""Only the remaining physical-desktop paths may call the sandbox client directly."""
import ast
from collections import Counter
from pathlib import Path

from agent.execution_space import FileSystem, ProcessRunner


# Keep the function identity across directory moves. A new call even in the
# same file (or a copy moved to another owner) increases its count. Every
# other command runs through the call's narrow process runner (``ctx.processes``),
# which offers nothing else of the client.
_LEGACY = {
    # Checks the desktop tools that ensure_desktop_tools installed through this same client.
    ("tool.builtin.computer", "_prepare", "execute"): 1,
    # Sends input to the desktop whose screenshots the tool takes through this same client.
    ("tool.builtin.computer", "_execute_locked", "execute"): 1,
}
_OPERATIONS = {name for protocol in (FileSystem, ProcessRunner) for name, method in vars(protocol).items()
               if not name.startswith("_") and callable(method)}


class _SandboxCalls(ast.NodeVisitor):
    def __init__(self, path, counts):
        self.module = ".".join(path.with_suffix("").parts)
        self.functions = []
        self.counts = counts

    def visit_FunctionDef(self, node):
        self.functions.append(node.name)
        self.generic_visit(node)
        self.functions.pop()

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        target = node.func
        if (isinstance(target, ast.Attribute) and target.attr in _OPERATIONS
                and isinstance(target.value, ast.Attribute) and target.value.attr == "sandbox"):
            self.counts[self.module, ".".join(self.functions), target.attr] += 1
        self.generic_visit(node)


def test_direct_sandbox_calls_can_only_decrease():
    backend = Path(__file__).resolve().parents[2]
    counts = Counter()
    for folder in backend.iterdir():
        if not folder.is_dir() or folder.name.startswith(".") or folder.name in {"scripts", "tests", "__pycache__"}:
            continue
        for path in folder.rglob("*.py"):
            source = path.read_text()
            if ".sandbox" in source:
                _SandboxCalls(path.relative_to(backend), counts).visit(ast.parse(source, filename=str(path)))
    assert counts == _LEGACY, "Use the bound execution space for new calls; remove retired exceptions"


def test_the_sandbox_hands_tools_its_protocols_and_nothing_else_of_the_client():
    """The type is the guard: what a tool reaches through ctx.files and ctx.processes."""
    from sandbox.client import SandboxClient
    from sandbox.plugin import SandboxExecutionSpace
    from tool.framework.tool import ToolContext

    def protocol(cls):
        return {name for name, member in vars(cls).items() if not name.startswith("_") and callable(member)}

    space, client = SandboxExecutionSpace(), SandboxClient("desktop.invalid", 80, "key")
    ctx = ToolContext(sandbox=client)
    # PermissionPathProbe and the read's instruction scope: the fences a desktop read crosses.
    fences = {"resolve_permission_paths", "load_read_instructions"}
    for service, offered in ((space.files(ctx), protocol(FileSystem) | fences),
                             (space.processes(ctx), protocol(ProcessRunner))):
        assert service is not client
        assert {name for name in dir(service) if not name.startswith("_")} == offered
    assert space.files(ToolContext()) is None and space.processes(ToolContext()) is None
