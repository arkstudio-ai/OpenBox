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
from tool.builtin import edit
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


@pytest.mark.parametrize("tool, args", [
    (edit_tool, {"file_path": "f.py", "old_string": "return 1", "new_string": "return 2"}),
    (multiedit_tool, {"file_path": "f.py", "edits": [{"old_string": "return 1", "new_string": "return 2"}]}),
])
async def test_matching_runs_off_the_event_loop(monkeypatch, tool, args):
    real = edit.replace

    def slow_replace(*a, **kw):
        time.sleep(0.3)  # CPU-bound matching holds its thread the same way.
        return real(*a, **kw)

    monkeypatch.setattr(edit, "replace", slow_replace)
    files = Files({"/workspace/f.py": SOURCE})
    result, _, longest = await edit_while_ticking(tool, files, args)
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/f.py"] == SOURCE.replace("return 1", "return 2")
    assert longest < 0.2, longest


# ─── Review 7: one budget for every approximate strategy (W2) ───
# Only BlockAnchorReplacer was bounded. Old strings whose first line is blank, or
# that only trimming would match, ran the other strategies once per file line:
# 13 s and 3.5 s of CPU in the worker thread, which kept running after the call
# was cancelled.

def _blank_first_line():
    """Every other line is blank, and so is old_string's first line: each blank line is a candidate."""
    body = "\n".join(f"line {i}" if i % 2 else "" for i in range(40_000))
    return body, "\n" + "\n".join(f"other {i}" for i in range(4_000))


def _untrimmed():
    """Only escape_normalized and trimmed_boundary run on this old string, over every window of the file."""
    body = "\n".join(f"row {i}" for i in range(40_000))
    return body, "  " + "\n".join(f"col {i}" for i in range(8_000)) + "  "


def _many_small_blocks():
    return "x\nabc\n" * 170_000 + "x\n", "x\nfoo\nx"


def _many_candidates(blocks=170_000):
    """Each "x" line starts a block that every approximate strategy examines (old_string ends with
    a newline, so trimmed_boundary runs too). Their prefilters look past blank lines, so
    _blank_first_line no longer gives them any."""
    return "x\nabc\n" * blocks + "x\n", "x\nfoo\nx\n"


@pytest.mark.parametrize("case", [_blank_first_line, _untrimmed, _many_small_blocks])
async def test_a_miss_on_a_large_file_fails_fast_through_every_strategy(case):
    content, old_string = case()
    files = Files({"/workspace/big.txt": content})
    result, elapsed, longest = await edit_while_ticking(
        edit_tool, files, {"file_path": "big.txt", "old_string": old_string, "new_string": "NEW"})
    assert result.metadata.get("error") and "Could not find" in result.output
    assert elapsed < 1.5 and longest < 0.25, (elapsed, longest)
    assert files.contents["/workspace/big.txt"] == content


class _Counting(edit._Budget):
    def __init__(self, units):
        super().__init__(units)
        self.spent = 0

    def spend(self, units):
        self.spent += units
        super().spend(units)


@pytest.mark.parametrize("strategy", [s for s in edit.ALL_REPLACERS
                                      if s not in (edit.simple_replacer, edit.block_anchor_replacer)])
def test_every_approximate_strategy_stops_inside_its_loop_when_the_budget_runs_out(strategy):
    content, old_string = _many_candidates()
    budget = _Counting(1_000_000)
    with pytest.raises(edit._Exhausted):
        list(strategy(content, old_string, budget))
    # It stopped at the candidate that crossed the budget (one is under 1,000 units here).
    assert budget.spent < 1_001_000


def test_block_anchor_declines_blocks_it_cannot_afford_without_comparing_any():
    content, old_string = _many_small_blocks()
    budget = _Counting(1_000_000)
    assert list(edit.block_anchor_replacer(content, old_string, budget)) == []
    assert budget.spent == 0  # The later strategies keep the budget.


def test_an_ordinary_miss_spends_a_small_part_of_the_budget():
    """A 60-line stale method in a 5,000-line file: the prefilters leave few candidates."""
    lines = [f"    def method_{i}(self, value):" if i % 10 == 0 else
             "" if i % 10 == 9 else f"        result_{i} = compute(value, {i}) + self.offset" for i in range(5000)]
    content = "\n".join(lines)
    old_string = "\n".join(lines[2000:2060]).replace("compute", "computer")
    budget = _Counting(edit.FUZZY_MATCH_BUDGET)
    for strategy in edit.ALL_REPLACERS:
        assert list(strategy(content, old_string, budget)) == []
    # 0.3 % of FUZZY_MATCH_BUDGET, nearly all of it two prefilters comparing each line's text once.
    assert budget.spent == 428_468


@pytest.mark.parametrize("tool, args", [
    (edit_tool, {"file_path": "big.txt", "old_string": _many_candidates()[1], "new_string": "NEW"}),
    (multiedit_tool, {"file_path": "big.txt", "edits": [{"old_string": _many_candidates()[1], "new_string": "NEW"}]}),
])
async def test_cancelling_the_call_stops_the_matching_thread(monkeypatch, tool, args):
    """Without a budget, matching this file takes about 1.5 s."""
    monkeypatch.setattr(edit, "FUZZY_MATCH_BUDGET", 10**15, raising=False)  # Only the cancellation can stop it.
    finished = threading.Event()
    real = edit.replace

    def tracked(*a, **kw):
        try:
            return real(*a, **kw)
        finally:
            finished.set()
    monkeypatch.setattr(edit, "replace", tracked)
    files = Files({"/workspace/big.txt": _many_candidates(300_000)[0]})
    ctx = ToolContext(session_id="edit-matching", workdir="/workspace")
    with using_execution_space(ctx, BoundExecutionSpace(files, None)):
        call = asyncio.create_task(tool.execute(args, ctx))
        await asyncio.sleep(0.3)
        assert not finished.is_set()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
    assert await asyncio.to_thread(finished.wait, 1.0), "the worker kept matching after the call was cancelled"


@pytest.mark.parametrize("content, old_string", [
    # line_trimmed: other indentation.
    ("    a = 1\n    b = 2\n", "a = 1\nb = 2"),
    # whitespace_normalized across lines.
    ("x  =  1\ny = 2\n", "x = 1\ny  =  2"),
    # escape_normalized: the file holds the escape, old_string the character; first line with and without one.
    ('x = "a\\tb"\nz = 1\n', 'x = "a\tb"\nz = 1'),
    ('def f():\n    return "a\\tb"\n', 'def f():\n    return "a\tb"'),
    # context_aware: anchors and most middle lines.
    ("def f():\n    a = 1\n    b = 2\n    c = 3\n    return a\n",
     "def f():\n    a = 1\n    b = 2\n    " + "z" * 60 + "\n    return a"),
])
def test_loosened_matches_still_replace(content, old_string):
    files = Files({"/workspace/f.py": content})
    result = call(edit_tool, files, {"file_path": "f.py", "old_string": old_string, "new_string": "NEW"})
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/f.py"] == "NEW\n"


# ─── Review 8: charge each strategy for the work it does (W1, W2) ───

def _module_with_block(lines):
    """A module with a blank line every six lines, and its 500 lines from a blank line in the middle
    to a def line: old_string begins with a blank line, as models often copy a block."""
    content_lines = []
    for i in range(lines // 6):
        content_lines += ["", f"def function_{i}(arg):",
                          f"    value = arg * {i}  # scale the argument by this function's factor",
                          "    if value > 10:",
                          f"        return compute_{i}(value, options=DEFAULT_OPTIONS, retries=3)",
                          "    return value"]
    start = lines // 2 - lines // 2 % 6
    return "\n".join(content_lines), "\n".join(content_lines[start:start + 500])


async def replaced_in_module(content, old_string, block):
    files = Files({"/workspace/module.py": content})
    result, elapsed, longest = await edit_while_ticking(
        edit_tool, files, {"file_path": "module.py", "old_string": old_string, "new_string": "# replaced"})
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/module.py"] == content.replace(block, "# replaced")
    assert elapsed < 1.5 and longest < 0.25, (elapsed, longest)


@pytest.mark.parametrize("lines", [40_000, 80_000])
async def test_a_long_block_that_differs_only_in_spacing_is_still_replaced(lines):
    """W1: line_trimmed was charged each candidate block's characters, 127 M of the 160 M units in
    0.01 s on the 1.3 MB file, and whitespace_normalized ran out of budget before the block. On the
    2.7 MB file whitespace_normalized alone did: it compared a window at every blank line.
    old_string writes " = " as "  =  ": only whitespace_normalized matches it."""
    content, block = _module_with_block(lines)
    await replaced_in_module(content, block.replace(" = ", "  =  "), block)


async def test_a_long_block_with_a_few_stale_lines_is_still_replaced_between_its_anchors():
    """Only context_aware matches: 17 of the block's lines call a renamed function. The strategies
    before it compared a window at every blank line of the 1.3 MB file and spent its budget
    (escape_normalized and trimmed_boundary 127 M units each, a strategy since removed 325 M)."""
    content, block = _module_with_block(40_000)
    old_string = "\n".join(line.replace("compute_", "calculate_") if k % 30 == 4 else line
                           for k, line in enumerate(block.split("\n")))
    await replaced_in_module(content, old_string, block)


async def test_locating_a_one_line_match_in_long_lines_takes_time_in_proportion_to_them():
    """W2: a regex search for old_string's words, retried from each word of the line, cost the
    line's length times their number while charged the line's length: 5 s of CPU here, holding
    the GIL. old_string's words are one space apart, the file's two."""
    words = 2_000
    line = "  ".join(["ab"] * 2 * words) + "  end"
    content = "\n".join(line if i % 2 == 0 else f"x{i}" for i in range(120))
    files = Files({"/workspace/wide.txt": content})
    result, elapsed, longest = await edit_while_ticking(
        edit_tool, files, {"file_path": "wide.txt", "old_string": " ".join(["ab"] * words) + " end",
                           "new_string": "NEW"})
    assert result.metadata.get("error") and "multiple matches" in result.output  # Every other line has it.
    assert elapsed < 1.0 and longest < 0.25, (elapsed, longest)
    assert files.contents["/workspace/wide.txt"] == content


@pytest.mark.parametrize("content, old_string, expected", [
    # The words of old_string with the line's own spacing.
    ("    if  x  and  y:\n", "x and y", "    if  NEW:\n"),
    # From inside the line's first word of the match to inside its last, any whitespace between.
    ("total=\t\u3000sum(values)  # all\n", "l= sum(", "totaNEWvalues)  # all\n"),
    # The match's first word also comes before it.
    ("ab ab  cd\n", "ab cd", "ab NEW\n"),
])
def test_a_one_line_old_string_with_other_spacing_replaces_those_words_of_the_line(content, old_string, expected):
    files = Files({"/workspace/f.py": content})
    result = call(edit_tool, files, {"file_path": "f.py", "old_string": old_string, "new_string": "NEW"})
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/f.py"] == expected


# ─── Review 9: the budget reaches the strategy that matches (W1, W2); replace_all and loosened words (W3) ───

def _brace_module(functions=1500, block=500):
    """A brace-style module without blank lines, one line in seven a "}", and its ``block`` lines
    from a "}" line in the middle."""
    lines = []
    for i in range(functions):
        lines += [f"function f_{i}(arg) {{",
                  f"  const value = arg * {i};  // scale the argument by this function's factor",
                  "  if (value > 10) {",
                  f"    return compute_{i}(value, \"fast\", {{ retries: 3 }});",
                  "  }",
                  "  return value;",
                  "}"]
    start = (len(lines) // 2) // 7 * 7 + 6
    return "\n".join(lines) + "\n", "\n".join(lines[start:start + block])


@pytest.mark.parametrize("copy, replaced", [
    # From the end of the line before, its quotes escaped as in a JSON string: escape_normalized.
    pytest.param(lambda block: "\n" + block.replace('"', '\\"'), lambda block: "\n" + block, id="escaped"),
    # With blank lines in front that the file does not have there: trimmed_boundary.
    pytest.param(lambda block: "\n\n" + block, lambda block: block, id="blank-lines-in-front"),
])
def test_a_long_block_starting_at_a_common_line_reaches_the_strategy_that_matches_it(copy, replaced):
    """W1: a strategy before these examined every 501-line block whose first line with text was "}",
    3,000 of them in this 0.29 MB file, and spent the budget they needed."""
    content, block = _brace_module()
    files = Files({"/workspace/module.js": content})
    result = call(edit_tool, files, {"file_path": "module.js", "old_string": copy(block), "new_string": "NEW"})
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/module.js"] == content.replace(replaced(block), "NEW")


def _blank_runs_before_long_lines(runs=40, blank=300, width=3000):
    """Each long line follows a run of blank lines that old_string's height spans, and differs from
    old_string's first line halfway along: no block passes the prefilters."""
    line = "a" * (width // 2) + "c" + "a" * (width - width // 2)
    content = ("\n" * blank + line + "\n") * runs
    return content, " " + "a" * (width + 1) + "\n" + "x\n" * blank


@pytest.mark.parametrize("strategy", [edit.whitespace_normalized_replacer, edit.trimmed_boundary_replacer])
def test_prefilter_comparisons_are_paid_for_before_they_are_made(strategy):
    """W2: these prefilters compared each long line with old_string again for every blank line above
    it, unpaid, so neither the budget nor a cancelled call stopped them: 5.7 s on a 10 MB file."""
    content, old_string = _blank_runs_before_long_lines()
    with pytest.raises(edit._Exhausted):
        list(strategy(content, old_string, _Counting(len(content) // 2)))
    stop = threading.Event()
    stop.set()
    with pytest.raises(edit._Exhausted):
        list(strategy(content, old_string, edit._Budget(edit.FUZZY_MATCH_BUDGET, stop)))

    budget = _Counting(edit.FUZZY_MATCH_BUDGET)
    assert list(strategy(content, old_string, budget)) == []
    assert 0 < budget.spent <= len(content)  # Each line once, however many blank lines are above it.


LEDGER = "count = 0\naccount = load()\ncount += discount(account)\nprint(counter)\n"


@pytest.mark.parametrize("content, old_string", [
    pytest.param(LEDGER, "count  ", id="whitespace_normalized"),  # Finds the word within longer ones.
    pytest.param(LEDGER, "\ncount\n", id="trimmed_boundary"),  # So does trimmed_boundary.
    pytest.param("count\naccount = 1\n", "  count", id="line_trimmed"),  # Yields the line, a single word.
    # line_trimmed matches two blank lines and yields "\n": every line break of the file went.
    pytest.param("def f():\n    a = 1\n\n\n    return a\n", " \n", id="no-words"),
])
def test_replace_all_never_uses_a_loosened_match_of_one_word_or_none(content, old_string):
    """W3: replace_all replaced the loosened word everywhere, within account, discount and counter;
    and the loosened line break everywhere."""
    files = Files({"/workspace/ledger.py": content})
    result = call(edit_tool, files, {"file_path": "ledger.py", "old_string": old_string, "new_string": "total",
                                     "replace_all": True})
    assert result.metadata.get("error") and "Could not find" in result.output
    assert files.contents["/workspace/ledger.py"] == content


@pytest.mark.parametrize("content, old_string, expected", [
    # Exact text is replaced wherever it occurs, as asked.
    pytest.param(LEDGER, "count", LEDGER.replace("count", "total"), id="exact"),
    # A loosened match of several words is still used.
    pytest.param("x = 1\nprint(x = 1)\n", "x  =  1", "total\nprint(total)\n", id="loosened-words"),
])
def test_replace_all_still_uses_exact_text_and_loosened_matches_of_several_words(content, old_string, expected):
    files = Files({"/workspace/ledger.py": content})
    result = call(edit_tool, files, {"file_path": "ledger.py", "old_string": old_string, "new_string": "total",
                                     "replace_all": True})
    assert not result.metadata.get("error"), result.output
    assert files.contents["/workspace/ledger.py"] == expected
