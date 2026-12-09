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


CHARGE = """def charge(user, amount):
    if amount <= 0:
        raise ValueError("amount")
    audit.log(user, amount)
    ledger.debit(user, amount)
    return True
"""


def test_matching_anchor_lines_alone_never_replace_the_block_between_them():
    """T3: old_string's first and last lines are in the file, its middle is not."""
    files = Files({"/workspace/pay.py": CHARGE})
    result = call(edit_tool, files, {
        "file_path": "pay.py",
        "old_string": 'def charge(user, amount):\n    print("debug")\n    return True',
        "new_string": "def charge(user, amount):\n    return True",
    })
    assert result.metadata.get("error") and "Could not find" in result.output
    assert files.contents["/workspace/pay.py"] == CHARGE


def test_a_slightly_stale_block_between_matching_anchors_is_still_replaced():
    original = "def total(items):\n    total = 0\n    for item in items:\n        total += item.price\n    return total\n"
    files = Files({"/workspace/cart.py": original})
    result = call(edit_tool, files, {
        "file_path": "cart.py",
        "old_string": "def total(items):\n    total = 0\n    for entry in items:\n        total += entry.price\n"
                      "    return total",
        "new_string": "def total(items):\n    return sum(item.price for item in items)",
    })
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/cart.py"] == "def total(items):\n    return sum(item.price for item in items)\n"


def test_of_several_anchored_blocks_only_a_similar_one_is_replaced():
    blocks = ['  {\n    "id": 1,\n    "name": "alpha",\n    "enabled": true\n  }',
              '  {\n    "id": 2,\n    "name": "beta",\n    "enabled": false\n  }']
    original = "[\n" + ",\n".join(blocks) + "\n]\n"
    stale = '  {\n    "id": 2,\n    "name": "beta",\n    "enabled": true\n  }'
    files = Files({"/workspace/list.json": original})
    result = call(edit_tool, files, {"file_path": "list.json", "old_string": stale, "new_string": "  {}"})
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/list.json"] == "[\n" + blocks[0] + ",\n  {}\n]\n"

    unrelated = '  {\n    "url": "https://example.com/a/very/long/path",\n    "retries": 12\n  }'
    files = Files({"/workspace/list.json": original})
    result = call(edit_tool, files, {"file_path": "list.json", "old_string": unrelated, "new_string": "  {}"})
    assert result.metadata.get("error") and files.contents["/workspace/list.json"] == original
