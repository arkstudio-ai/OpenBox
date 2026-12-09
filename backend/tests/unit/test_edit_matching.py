"""How edit and multiedit locate old_string: never an empty match (review 6, T1)."""
import asyncio
import threading

from agent.execution_space import BoundExecutionSpace, using_execution_space
from tests.unit.test_apply_patch import Files
from tool.builtin.edit import edit_tool
from tool.builtin.multiedit import multiedit_tool
from tool.framework.tool import ToolContext

SOURCE = "def f():\n    return 1\n\nprint(f())\n"


def call(tool, files, args, *, seconds=5.0):
    """The tool's result, from a thread of its own: a body that never returns fails here instead of hanging."""
    outcome = {}

    async def run():
        ctx = ToolContext(session_id="edit-matching", workdir="/workspace")
        with using_execution_space(ctx, BoundExecutionSpace(files, None)):
            return await tool.execute(args, ctx)

    def target():
        outcome["result"] = asyncio.run(run())

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(seconds)
    assert not worker.is_alive(), f"{tool.id} did not return within {seconds} s; it holds its event loop"
    return outcome["result"]


def test_an_empty_old_string_is_refused_on_a_file_with_text():
    for replace_all in (False, True):
        files = Files({"/workspace/f.py": SOURCE})
        result = call(edit_tool, files, {"file_path": "f.py", "old_string": "", "new_string": "X",
                                         "replace_all": replace_all})
        assert result.metadata.get("error") and "old_string is empty" in result.output
        assert files.contents["/workspace/f.py"] == SOURCE and files.changed == []

    files = Files({"/workspace/f.py": "a\nb\n"})
    result = call(multiedit_tool, files, {"file_path": "f.py", "edits": [{"old_string": "", "new_string": "X"}]})
    assert result.metadata.get("error") and "old_string is empty" in result.output
    assert files.contents["/workspace/f.py"] == "a\nb\n" and files.changed == []


def test_an_empty_old_string_still_fills_an_empty_file():
    files = Files({"/workspace/new.py": ""})
    result = call(edit_tool, files, {"file_path": "new.py", "old_string": "", "new_string": "print(1)\n"})
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/new.py"] == "print(1)\n"


def test_a_whitespace_old_string_never_matches_between_characters():
    files = Files({"/workspace/f.py": SOURCE})
    result = call(edit_tool, files, {"file_path": "f.py", "old_string": "  \n", "new_string": "X",
                                     "replace_all": True})
    assert result.metadata.get("error") and "Could not find" in result.output
    assert files.contents["/workspace/f.py"] == SOURCE
