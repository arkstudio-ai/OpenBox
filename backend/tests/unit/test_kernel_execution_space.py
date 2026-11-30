"""Only the remaining physical-desktop paths may call the sandbox client directly."""
import ast
from collections import Counter
from pathlib import Path

from agent.execution_space import FileSystem, ProcessRunner


# Keep the function identity across directory moves. A new call even in the
# same file (or a copy moved to another owner) increases its count.
_LEGACY = {
    ("sandbox.assets", "attach_sandbox_image", "execute"): 1,
    ("sandbox.managed_cache", "stage_output", "execute"): 1,
    ("tool.builtin.computer", "_prepare", "execute"): 1,
    ("tool.builtin.computer", "_execute_locked", "execute"): 1,
    ("image.tools.generate", "_store_output", "execute"): 1,
    ("image.tools.generate", "_store_reused", "execute"): 1,
    ("mcp.mcp_tool", "_make_mcp_executor.executor", "write_file"): 1,
    ("mcp.mcp_tool", "_create_meta_tools.call_executor", "write_file"): 1,
    ("tool.builtin.share_file", "execute", "execute"): 1,
    ("video.tools.analyze", "_sample", "execute"): 2,
    ("video.tools.analyze", "_content_digest", "execute"): 1,
    ("video.tools.analyze", "_stage", "execute"): 1,
    ("video.tools.analyze", "execute", "execute"): 1,
    ("video.tools.analyze", "_execute_screen_text", "execute"): 1,
    ("tool.builtin.view_image", "execute", "execute"): 1,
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
