"""Tool output truncation keeps both ends and never points at a host file.

The full output is saved on the backend host, which the model's file tools
(sandbox only) cannot read, so the model-facing text must not name that file.
"""
import re

import pytest

import tool.framework.truncation as truncation
from tool.framework.truncation import truncate_output


@pytest.fixture(autouse=True)
def _data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(truncation, "_data_dir", str(tmp_path))
    return tmp_path


@pytest.mark.asyncio
async def test_short_output_is_unchanged():
    result = await truncate_output("one\ntwo")
    assert result.content == "one\ntwo"
    assert result.truncated is False
    assert result.output_path is None


@pytest.mark.asyncio
async def test_line_limit_keeps_head_and_tail_without_host_path(_data_dir):
    text = "\n".join(f"line {i}" for i in range(100))
    result = await truncate_output(text, max_lines=10, max_bytes=10_000)

    assert result.truncated is True
    lines = result.content.split("\n")
    # Ten lines in all: five from the head, the note between two blank lines,
    # and the two-line tail.
    assert len(lines) == 10
    assert lines[:5] == [f"line {i}" for i in range(5)]
    assert lines[-2:] == ["line 98", "line 99"]
    assert "line 50" not in result.content
    assert "93 lines" in result.content
    # The full output is still stored, but the model is not sent there.
    assert result.output_path is not None
    assert open(result.output_path, encoding="utf-8").read() == text
    assert str(_data_dir) not in result.content
    assert result.output_path not in result.content
    assert "saved to" not in result.content.lower()


@pytest.mark.asyncio
async def test_byte_limit_keeps_head_and_tail_within_budget():
    text = "\n".join(f"{i:04d}" + "x" * 95 for i in range(1000))
    result = await truncate_output(text, max_lines=5000, max_bytes=2000)

    head, _, tail = result.content.partition("\n\n[...")
    tail = tail.rsplit("...]\n\n", 1)[1]
    assert head.startswith("0000")
    assert tail.endswith("0999" + "x" * 95)
    assert len(head.encode()) + len(tail.encode()) <= 2000
    # Both ends end on whole lines.
    assert all(len(line) == 99 for line in head.split("\n") + tail.split("\n"))


@pytest.mark.asyncio
async def test_single_huge_line_keeps_both_ends():
    text = "BEGIN" + "é" * 100_000 + "END"
    result = await truncate_output(text, max_lines=10, max_bytes=1000)

    assert result.content.startswith("BEGIN")
    assert result.content.endswith("END")
    head, _, rest = result.content.partition("\n\n[...")
    tail = rest.rsplit("...]\n\n", 1)[1]
    assert len(head.encode()) + len(tail.encode()) <= 1000


@pytest.mark.asyncio
async def test_head_direction_keeps_only_the_beginning():
    text = "\n".join(str(i) for i in range(50))
    result = await truncate_output(text, max_lines=5, direction="head")
    assert result.content.startswith("0\n1\n2\n\n[...")
    assert result.content.endswith("...]")
    assert result.content.count("\n") + 1 == 5


@pytest.mark.asyncio
async def test_the_default_note_suggests_no_second_call():
    """Most tools have side effects: running bash again repeats the command, a Task a paid child."""
    result = await truncate_output("\n".join(f"line {i}" for i in range(100)), max_lines=10)
    assert "omitted from the middle of this output" in result.content
    assert "not available to you" in result.content
    assert "again" not in result.content and "narrower" not in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("narrowable", [False, True])
async def test_only_a_narrowable_tool_is_told_to_call_it_again(narrowable):
    from pydantic import BaseModel

    from tool.framework.tool import ToolContext, ToolResult, define_tool

    class Args(BaseModel):
        pass

    async def body(_args, _ctx):
        return ToolResult(output="\n".join(f"line {i}" for i in range(5000)))

    tool = define_tool("t", description="d", parameters=Args, execute=body, sandbox_required=False,
                       narrowable_output=narrowable)
    result = await tool.execute({}, ToolContext())
    assert result.metadata["truncated"] is True
    assert ("call this tool again with a narrower range or filter" in result.output) is narrowable
    assert "not available to you" in result.output


def test_the_narrowing_advice_goes_to_read_grep_and_glob_only(monkeypatch):
    import tool.framework.registry as registry

    monkeypatch.setattr(registry, "_tools", {})
    registry.register_builtin_tools(load_custom=False)
    assert {"bash", "task", "web_fetch", "read", "grep", "glob"} <= set(registry._tools)
    assert {tool_id for tool_id, info in registry._tools.items() if info.narrowable_output} == {
        "read", "grep", "glob"}


def _note_counts(content: str) -> list[tuple[int, int]]:
    return [(int(lines), int(size)) for lines, size in re.findall(r"\[\.\.\. (\d+) lines \((\d+) bytes\)", content)]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "\n".join(f"{i:08d}" for i in range(6000)),
    "\n".join(f"{i:04d}" + "x" * 95 for i in range(1000)),
    "\n".join(f"{i:04d}" + "测" * 300 for i in range(400)),
], ids=["6000_lines", "short_lines_over_50KB", "three_byte_characters"])
async def test_a_cut_result_fits_the_limits_its_note_included(text):
    """The note and its blank lines are counted, so a second pass leaves a cut result alone.

    A Task result is cut once when the child's answer is projected and passes
    through ``define_tool`` again. The first cut used to keep 1,600 + 400
    lines plus the note (2,003 lines), so the second cut dropped the first
    note and reported its own three lines as what was omitted.
    """
    first = await truncate_output(text)
    assert first.truncated is True
    assert first.content.count("\n") + 1 <= truncation.MAX_LINES
    assert len(first.content.encode()) <= truncation.MAX_BYTES
    [(omitted_lines, omitted_bytes)] = _note_counts(first.content)
    head, _, rest = first.content.partition("\n\n[...")
    tail = rest.rsplit("...]\n\n", 1)[1]
    assert omitted_lines == (text.count("\n") + 1) - (head.count("\n") + 1) - (tail.count("\n") + 1)
    assert omitted_bytes == len(text.encode()) - len(head.encode()) - len(tail.encode())

    second = await truncate_output(first.content)
    assert (second.content, second.truncated) == (first.content, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "\n".join(f"{i:08d}" for i in range(6000)),
    "\n".join(f"{i:04d}" + "y" * 746 for i in range(400)),
], ids=["6000_lines", "300KB_in_400_lines_not_cut_again"])
async def test_a_task_result_is_not_cut_again_and_keeps_its_mark(text):
    """The Task result a child's projection bounded reaches the parent as projected, marked truncated."""
    from pydantic import BaseModel

    from agent.subagent_runtime import _project_result
    from tool.framework.tool import ToolContext, ToolResult, define_tool

    projected = await _project_result({"output": text, "metadata": {}})
    assert projected["metadata"]["truncated"] is True

    class Args(BaseModel):
        pass

    async def body(_args, _ctx):
        return ToolResult.model_validate(projected)

    task = define_tool("task", description="d", parameters=Args, execute=body, sandbox_required=False)
    result = await task.execute({}, ToolContext())
    assert result.output == projected["output"]
    assert _note_counts(result.output) == _note_counts(projected["output"])
    assert result.metadata["truncated"] is True
