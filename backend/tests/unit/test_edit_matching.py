"""How edit and multiedit locate old_string (review 6).

Never an empty match (T1); a fuzzy match needs similar lines between its
anchors (T3); matching takes bounded time off the event loop (T2).
"""
import asyncio
import threading
import time

import pytest

from agent.execution_space import BoundExecutionSpace, using_execution_space
from tests.unit.test_apply_patch import Files
from tool.builtin import edit, multiedit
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


def stale_object(lines=20):
    return "  {\n" + "".join(f'    "field_{j}": "an older value that is no longer in the file",\n'
                             for j in range(lines)) + "  }"


async def edit_while_ticking(tool, files, args):
    """The result, the call's duration and the longest the event loop went without running another task."""
    ctx = ToolContext(session_id="edit-matching", workdir="/workspace")
    longest = 0.0
    done = asyncio.Event()

    async def tick():
        nonlocal longest
        last = time.perf_counter()
        while not done.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            longest = max(longest, now - last)
            last = now

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0)
    started = time.perf_counter()
    with using_execution_space(ctx, BoundExecutionSpace(files, None)):
        result = await tool.execute(args, ctx)
    elapsed = time.perf_counter() - started
    done.set()
    await ticker
    return result, elapsed, longest


async def test_a_stale_edit_of_a_large_json_file_fails_fast_without_blocking_the_loop():
    """T2: the review's case took 6 s here (73 s at 10 KiB), all of it on the event loop."""
    content = "[\n" + ",\n".join("  {\n" + "".join(f'    "k{j}": {i * j},\n' for j in range(6)) + f'    "id": {i}\n  }}'
                                 for i in range(30)) + "\n]\n"
    files = Files({"/workspace/data.json": content})
    result, elapsed, longest = await edit_while_ticking(
        edit_tool, files, {"file_path": "data.json", "old_string": stale_object(), "new_string": "  {}"})
    assert result.metadata.get("error") and "Could not find" in result.output
    assert elapsed < 1.0 and longest < 0.25, (elapsed, longest)
    assert files.contents["/workspace/data.json"] == content


def test_many_comparable_blocks_exceed_the_budget_and_report_not_found():
    """Every block passes the length check, so only the comparison budget bounds the work."""
    content = "".join("  {\n" + "".join(f'    "key_{j}": "value number {i * j} of the block",\n' for j in range(20))
                      + "  }\n" for i in range(2000))
    files = Files({"/workspace/blocks.json": content})
    started = time.perf_counter()
    result = call(edit_tool, files, {"file_path": "blocks.json", "old_string": stale_object(), "new_string": "{}"})
    assert result.metadata.get("error") and "Could not find" in result.output
    assert time.perf_counter() - started < 2.0


def test_comparable_blocks_within_the_budget_still_find_the_stale_one():
    blocks = ["  {\n" + "".join(f'    "key_{j}": "value number {i * j} of the block",\n' for j in range(20)) + "  }"
              for i in range(300)]
    content = "\n".join(blocks) + "\n"
    stale = blocks[123].replace('"key_7": "value number 861', '"key_7": "value number 999')
    files = Files({"/workspace/blocks.json": content})
    result = call(edit_tool, files, {"file_path": "blocks.json", "old_string": stale, "new_string": "  {}"})
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/blocks.json"] == content.replace(blocks[123], "  {}")


@pytest.mark.parametrize("tool, module, args", [
    (edit_tool, edit, {"file_path": "f.py", "old_string": "return 1", "new_string": "return 2"}),
    (multiedit_tool, multiedit, {"file_path": "f.py", "edits": [{"old_string": "return 1", "new_string": "return 2"}]}),
])
async def test_matching_runs_off_the_event_loop(monkeypatch, tool, module, args):
    real = edit.replace

    def slow_replace(*a, **kw):
        time.sleep(0.3)  # CPU-bound matching holds its thread the same way.
        return real(*a, **kw)

    monkeypatch.setattr(module, "replace", slow_replace)
    files = Files({"/workspace/f.py": SOURCE})
    result, _, longest = await edit_while_ticking(tool, files, args)
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/f.py"] == SOURCE.replace("return 1", "return 2")
    assert longest < 0.2, longest
