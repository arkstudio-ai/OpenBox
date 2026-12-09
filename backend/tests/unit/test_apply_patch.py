"""apply_patch applies a hunk only where its lines match, and writes nothing unless every part applies (defect 12)."""
import pytest

from agent.execution_space import BoundExecutionSpace, using_execution_space
from tests.unit.test_edit_tools_exact_text import desktop  # noqa: F401
from tool.builtin.apply_patch import apply_patch_tool, parse_patch
from tool.framework.tool import ToolContext

GREETINGS = 'def first():\n    print("Hi")\n\n\ndef second():\n    print("Hi")\n'


class Files:
    def __init__(self, contents):
        self.contents = dict(contents)
        self.changed = []

    async def read_text(self, path):
        if path not in self.contents:
            raise FileNotFoundError(f"File not found: {path}")
        return self.contents[path]

    async def write_file(self, path, content):
        self.changed.append(path)
        self.contents[path] = content

    async def remove_file(self, path):
        self.changed.append(path)
        self.contents.pop(path, None)

    async def modification_time(self, path, *, workdir="/workspace"):
        return 1.0 if path in self.contents else None


async def apply(files, *sections):
    ctx = ToolContext(session_id="patch", workdir="/workspace")
    with using_execution_space(ctx, BoundExecutionSpace(files, None)):
        return await apply_patch_tool.execute(
            {"patch": "\n".join(["*** Begin Patch", *sections, "*** End Patch"])}, ctx)


async def test_a_hunk_whose_lines_are_not_in_the_file_fails_and_writes_nothing():
    files = Files({"/workspace/app.py": GREETINGS})
    result = await apply(files, "*** Update File: app.py", '-    print("Hello")', '+    print("Bye")')
    assert result.metadata["error"] and "hunk 1" in result.output
    assert files.changed == [] and files.contents["/workspace/app.py"] == GREETINGS


@pytest.mark.parametrize("header", ["@@ def second():", "@@ -5,2 +5,2 @@ def second():"])
async def test_an_at_at_line_places_the_hunk_after_that_line(header):
    files = Files({"/workspace/app.py": GREETINGS})
    result = await apply(files, "*** Update File: app.py", header, '-    print("Hi")', '+    print("Hello")')
    assert not result.metadata["error"], result.output
    assert files.contents["/workspace/app.py"] == GREETINGS.replace(
        'second():\n    print("Hi")', 'second():\n    print("Hello")')


async def test_a_hunk_that_matches_twice_without_an_anchor_is_refused():
    files = Files({"/workspace/app.py": GREETINGS})
    result = await apply(files, "*** Update File: app.py", "@@", '-    print("Hi")', '+    print("Hello")')
    assert result.metadata["error"] and "2 places" in result.output
    assert files.changed == []


async def test_hunks_apply_in_order_with_context_copied_from_the_file():
    source = "import os\n\nclass A:\n    def run(self):\n        return 1\n\n    def stop(self):\n        return 1\n"
    files = Files({"/workspace/a.py": source})
    result = await apply(files, "*** Update File: a.py",
                         "@@ -1,2 +1,3 @@", " import os", "+import sys",
                         "@@ def stop(self):", "-        return 1", "+        return 0",
                         # Context written without its leading space keeps the file's indentation.
                         "@@", "class A:", "    def run(self):", "+        # runs", "        return 1")
    assert result.metadata["error"]  # The third hunk is before the second: hunks apply in file order.
    assert files.changed == []
    result = await apply(files, "*** Update File: a.py",
                         "@@ -1,2 +1,3 @@", " import os", "+import sys",
                         "@@", "class A:", "    def run(self):", "+        # runs", "        return 1",
                         "@@ def stop(self):", "-        return 1", "+        return 0")
    assert not result.metadata["error"], result.output
    assert files.contents["/workspace/a.py"] == (
        "import os\nimport sys\n\nclass A:\n    def run(self):\n        # runs\n        return 1\n\n"
        "    def stop(self):\n        return 0\n")


async def test_a_failure_in_any_file_leaves_every_file_unchanged():
    files = Files({"/workspace/a.txt": "one\n", "/workspace/gone.txt": "old\n"})
    result = await apply(files, "*** Update File: a.txt", "-one", "+uno",
                         "*** Add File: new.txt", "+new",
                         "*** Delete File: gone.txt",
                         "*** Delete File: never-existed.txt")
    assert result.metadata["error"] and "never-existed.txt" in result.output
    assert files.changed == [] and set(files.contents) == {"/workspace/a.txt", "/workspace/gone.txt"}


async def test_a_binary_file_is_not_patched():
    files = Files({"/workspace/a.txt": "one\n", "/workspace/blob.dat": "PK\x03\x04\x00\x00data\n"})
    result = await apply(files, "*** Update File: a.txt", "-one", "+uno",
                         "*** Update File: blob.dat", "-data", "+atad")
    assert result.metadata["error"] and "binary" in result.output
    assert files.changed == []


async def test_later_operations_see_earlier_ones_on_the_same_path():
    files = Files({})
    result = await apply(files, "*** Add File: notes.md", "+# Notes", "+draft",
                         "*** Update File: notes.md", "-draft", "+final")
    assert not result.metadata["error"], result.output
    assert files.contents == {"/workspace/notes.md": "# Notes\nfinal"}


async def test_pure_additions_go_after_their_anchor_or_at_the_end():
    files = Files({"/workspace/list.txt": "a\nb\n"})
    result = await apply(files, "*** Update File: list.txt", "@@ a", "+a2", "@@", "+c")
    assert not result.metadata["error"], result.output
    assert files.contents["/workspace/list.txt"] == "a\na2\nb\nc\n"


@pytest.mark.parametrize("section", [
    ["*** Update File: a.txt"],
    ["*** Update File: a.txt", "@@ only context", " unchanged"],
])
def test_an_update_without_changed_lines_is_malformed_before_any_probe(section):
    with pytest.raises(ValueError):
        parse_patch("\n".join(["*** Begin Patch", *section, "*** End Patch"]))


async def test_crlf_files_are_patched_in_place(desktop):  # noqa: F811
    connect, root = desktop
    target = root / "windows.txt"
    target.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    result = await apply_patch_tool.execute({"patch": (
        f"*** Begin Patch\n*** Update File: {target}\n@@\n two\n-three\n+3\n+four\n*** End Patch")}, connect())
    assert not result.metadata.get("error"), result.output
    assert target.read_bytes() == b"one\r\ntwo\r\n3\r\nfour\r\n"


# Characters str.splitlines() treats as line breaks that a line of a file may hold.
SEPARATORS = "\x0b\x0c\x1c\x1d\x1e\x85  "


async def test_only_newlines_end_patch_lines():
    """T10 (review 6): the patch was split with str.splitlines(), cutting these lines in two."""
    added = [f"const sep = 'x{SEPARATORS}y';", "// section\x0cbreak"]
    files = Files({"/workspace/page.js": "const a = 1;\n// page\x0cone\nconst b = 2;\n"})
    result = await apply(files, "*** Add File: notes.js", *(f"+{line}" for line in added),
                         "*** Update File: page.js", " // page\x0cone", "-const b = 2;", f"+const b = '{SEPARATORS}';")
    assert not result.metadata["error"], result.output
    assert files.contents["/workspace/notes.js"] == "\n".join(added)
    assert files.contents["/workspace/page.js"] == f"const a = 1;\n// page\x0cone\nconst b = '{SEPARATORS}';\n"


async def test_a_patch_written_with_crlf_line_ends_still_applies():
    files = Files({"/workspace/a.txt": "one\ntwo\n"})
    ctx = ToolContext(session_id="patch", workdir="/workspace")
    patch = "*** Begin Patch\r\n*** Update File: a.txt\r\n one\r\n-two\r\n+2\r\n*** End Patch\r\n"
    with using_execution_space(ctx, BoundExecutionSpace(files, None)):
        result = await apply_patch_tool.execute({"patch": patch}, ctx)
    assert not result.metadata["error"], result.output
    assert files.contents["/workspace/a.txt"] == "one\n2\n"
