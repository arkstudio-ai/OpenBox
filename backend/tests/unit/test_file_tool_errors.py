"""A file tool that refuses its call reports an error, so the call is not recorded as completed (review 6, T12)."""
import pytest

from agent.execution_space import BoundExecutionSpace, using_execution_space
from agent.tools.result_metadata import ToolDispatchOutcome
from tests.unit.test_apply_patch import Files
from tool.builtin.edit import edit_tool
from tool.builtin.glob_tool import glob_tool
from tool.builtin.grep import grep_tool
from tool.builtin.multiedit import multiedit_tool
from tool.builtin.write import write_tool
from tool.framework.tool import ToolContext

INVALID_PATH = "notes\x00.txt"


@pytest.mark.parametrize("tool, args", [
    (edit_tool, {"file_path": INVALID_PATH, "old_string": "a", "new_string": "b"}),
    (multiedit_tool, {"file_path": INVALID_PATH, "edits": [{"old_string": "a", "new_string": "b"}]}),
    (multiedit_tool, {"file_path": "notes.txt", "edits": []}),
    (multiedit_tool, {"file_path": "notes.txt", "edits": [{"old_string": f"{i}", "new_string": "x"}
                                                          for i in range(51)]}),
    (write_tool, {"file_path": INVALID_PATH, "content": "b"}),
    (grep_tool, {"pattern": "a", "path": INVALID_PATH}),
    (glob_tool, {"pattern": "*.txt", "path": INVALID_PATH}),
], ids=["edit", "multiedit-path", "multiedit-none", "multiedit-too-many", "write", "grep", "glob"])
async def test_a_refused_call_ends_as_an_error(tool, args):
    files = Files({"/workspace/notes.txt": "a\n"})
    ctx = ToolContext(session_id="file-tool-errors", workdir="/workspace")
    with using_execution_space(ctx, BoundExecutionSpace(files, None)):
        result = await tool.execute(args, ctx)
    assert result.metadata.get("error") is True, result
    assert ToolDispatchOutcome.for_result(result).terminal_event == "error"
    assert files.changed == []
