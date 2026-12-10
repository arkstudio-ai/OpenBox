"""Edit tool: find-and-replace editing in sandbox files.

Implements progressive replacer strategies after opencode's replacer.ts:
1. SimpleReplacer - exact match
2. LineTrimmedReplacer - right-trim lines
3. BlockAnchorReplacer - Levenshtein similarity on line blocks
4. WhitespaceNormalizedReplacer - collapse whitespace
5. IndentationFlexibleReplacer - strip common indentation
6. EscapeNormalizedReplacer - unescape \n \t etc
7. TrimmedBoundaryReplacer - trim leading/trailing whitespace
8. ContextAwareReplacer - match by first/last line anchors
opencode's MultiOccurrenceReplacer only yields old_string again, which the
exact match has already tried, so it is left out. Strategies 2-8 share one
work budget (FUZZY_MATCH_BUDGET).
"""
import asyncio
import bisect
import itertools
import re
import threading
import unicodedata
from typing import Generator

from pydantic import BaseModel, Field

from tool.framework.filetime import modified_since_read, record_modification_time
from tool.framework.tool import ToolResult, ToolContext, define_tool
from tool.framework.permission_subjects import file_path_subjects

Replacer = Generator[str, None, None]


# ─── Exact text shared by edit, multiedit, apply_patch and write ───

async def read_editable_text(files, path: str) -> str:
    """The file's exact text (``FileSystem.read_text``); a file with NUL bytes is binary and refused."""
    text = await files.read_text(path)
    if "\x00" in text:
        raise ValueError(f"{path} is a binary file and cannot be edited as text")
    return text


async def recorded_text(files, path: str) -> str | None:
    """The exact text for a recorded file change; None when the file has none to give."""
    try:
        return await files.read_text(path)
    except (FileNotFoundError, ValueError):
        return None


def split_newlines(text: str) -> tuple[str, str]:
    """LF text to match against and the line ending to write back: a CRLF file stays CRLF."""
    if "\r\n" in text and text.count("\r\n") == text.count("\n"):
        return text.replace("\r\n", "\n"), "\r\n"
    return text, "\n"


def join_newlines(text: str, newline: str) -> str:
    return text if newline == "\n" else text.replace("\r\n", "\n").replace("\n", newline)


# ─── The work approximate matching may spend ───
#
# Every strategy after the exact one scans the file, several of them for each
# line old_string could start at: a large file once held the event loop for over
# a minute, and then a worker thread for many seconds after the call was
# cancelled. replace() runs in a worker thread (replace_off_loop), and its
# strategies share one budget, checked inside their loops together with the
# caller's cancellation.

#: Work one replace() may spend on approximate matching, in units of about one
#: character that C code joins, normalizes, compares or scans: 0.3-3 ns each
#: for every strategy on an M-series Mac, so at most about half a second.
#: Past it the search stops and the edit reports old_string not found.
FUZZY_MATCH_BUDGET = 160_000_000
#: What examining one candidate (a block, a line) costs before its text: the
#: Python calls, slices and joins around it.
CANDIDATE_UNITS = 512
#: What Python code costs for each line or escape it handles, beyond the characters.
LINE_UNITS = 64
#: What C code costs for each line it joins, slices or compares, beyond its characters.
JOINED_LINE_UNITS = 4
#: What one _comparison_cost unit of _levenshtein costs (26-52 ns).
LEVENSHTEIN_UNITS = 16


class _Exhausted(Exception):
    """The fuzzy-match budget ran out, or the caller cancelled the call."""


class _Budget:
    def __init__(self, units: int, stop: threading.Event | None = None):
        self.left = units
        self._stop = stop

    def spend(self, units: int) -> None:
        self.left -= units
        if self.left < 0 or (self._stop is not None and self._stop.is_set()):
            raise _Exhausted

    def lines(self, offsets: list[int], start: int, count: int, per_line: int = LINE_UNITS) -> None:
        """Pay for a candidate of ``count`` lines from line ``start`` (``offsets`` from _line_offsets)."""
        self.spend(CANDIDATE_UNITS + offsets[start + count] - offsets[start] + per_line * count)


def _line_offsets(lines: list[str]) -> list[int]:
    """Where each line starts in the text the lines were split from, then the text's length plus one."""
    return list(itertools.accumulate((len(line) + 1 for line in lines), initial=0))


def _first_from(flags: list) -> list[int]:
    """For each index, the first index from it on whose flag is true, or len(flags) when none is.

    Prefilters find with it the first line of a candidate that can tell it
    apart, past blank lines or lines without a backslash: an old_string that
    begins with a blank line would otherwise make each blank line of the file
    a candidate, and spend the budget the later strategies need.
    """
    found = [len(flags)] * (len(flags) + 1)
    for i in range(len(flags) - 1, -1, -1):
        found[i] = i if flags[i] else found[i + 1]
    return found


# ─── Levenshtein distance for BlockAnchorReplacer ───

def _levenshtein(s1: str, s2: str) -> int:
    """Levenshtein edit distance, bit-parallel (Hyyrö 2003) over Python integers.

    The longer string is the bit pattern and the shorter one is scanned, so the
    cost is ``_comparison_cost`` word operations instead of one step per cell.
    """
    if len(s1) > len(s2):
        s1, s2 = s2, s1
    m = len(s2)
    if not s1:
        return m
    positions: dict[str, int] = {}
    for i, ch in enumerate(s2):
        positions[ch] = positions.get(ch, 0) | (1 << i)
    full = (1 << m) - 1
    last = 1 << (m - 1)
    pv, mv, distance = full, 0, m
    for ch in s1:
        eq = positions.get(ch, 0)
        xv = eq | mv
        xh = (((eq & pv) + pv) ^ pv) | eq
        ph = mv | ~(xh | pv)
        mh = pv & xh
        if ph & last:
            distance += 1
        elif mh & last:
            distance -= 1
        ph = (ph << 1) | 1
        mh <<= 1
        pv = (mh | ~(xv | ph)) & full
        mv = ph & xv
    return distance


def _comparison_cost(len1: int, len2: int) -> int:
    """What _levenshtein spends on strings of these lengths.

    For each scanned character, a few Python operations plus one per 64-bit
    word of the longer string; and a pass over the longer one for its bit masks.
    """
    shorter, longer = sorted((len1, len2))
    return shorter * (longer // 64 + 9) + longer


def _similarity_bound(len1: int, len2: int) -> float:
    """The most _similarity can be for these lengths: the distance is at least their difference."""
    longer = max(len1, len2)
    return 1.0 if longer == 0 else min(len1, len2) / longer


def _similarity(s1: str, s2: str) -> float:
    """Return similarity ratio 0..1 using Levenshtein."""
    max_len = max(len(s1), len(s2))
    if max_len == 0:
        return 1.0
    return 1.0 - _levenshtein(s1, s2) / max_len


def _anchored_ends(stripped: list[str], first: str, last: str) -> Generator[tuple[int, int], None, None]:
    """Each line equal to ``first`` with the first line equal to ``last`` at least two lines below it."""
    ends = [j for j, line in enumerate(stripped) if line == last]
    for i, line in enumerate(stripped):
        if line == first:
            k = bisect.bisect_left(ends, i + 2)
            if k == len(ends):
                return  # No end below this start, nor below any later one.
            yield i, ends[k]


# ─── Replacer Strategies ───

#: How alike the lines between the anchors must be for BlockAnchorReplacer to
#: replace a block. Unrelated code of the same length and indentation scores
#: about 0.2-0.5; a stale copy of the same block (a renamed variable, one line
#: added or changed) scores 0.7 and more. opencode accepts a single candidate
#: at 0.0, which replaced whole blocks old_string never named.
BLOCK_ANCHOR_SIMILARITY = 0.5


def simple_replacer(content: str, find: str, budget: _Budget) -> Replacer:
    """Strategy 1: exact substring match."""
    if find in content:
        yield find


def line_trimmed_replacer(content: str, find: str, budget: _Budget) -> Replacer:
    """Strategy 2: trim each line before matching, yield original text."""
    find_lines = find.split("\n")
    content_lines = content.split("\n")
    # Each distinct trimmed line as one number: comparing a block costs the same
    # for each of its lines however long they are, and stops at the first that differs.
    numbers: dict[str, int] = {}
    find_numbers = [numbers.setdefault(line, len(numbers)) for line in map(str.strip, find_lines)]
    line_numbers = [numbers.setdefault(line, len(numbers)) for line in map(str.strip, content_lines)]
    offsets = _line_offsets(content_lines)
    size = len(find_lines)

    # Try to find a contiguous block in content where trimmed lines match
    for i in range(len(content_lines) - size + 1):
        if line_numbers[i] == find_numbers[0]:
            budget.spend(CANDIDATE_UNITS + JOINED_LINE_UNITS * size)  # A slice and a list comparison.
            if line_numbers[i:i + size] == find_numbers:
                budget.lines(offsets, i, size, per_line=JOINED_LINE_UNITS)  # The join.
                yield "\n".join(content_lines[i:i + size])


def block_anchor_replacer(content: str, find: str, budget: _Budget) -> Replacer:
    """Strategy 3: anchor-based matching using first/last lines + Levenshtein.

    Like opencode's BlockAnchorReplacer, the first and last lines (trimmed)
    are anchors; of the blocks they bound, the one whose middle lines are most
    like old_string's is replaced, and only when it reaches
    BLOCK_ANCHOR_SIMILARITY, however many blocks there are.
    """
    find_lines = find.split("\n")
    if len(find_lines) < 3:
        return

    content_lines = content.split("\n")
    stripped = [line.strip() for line in content_lines]
    # Where each line starts: a block's middle length without joining it.
    offsets = _line_offsets(content_lines)
    middle_find = "\n".join(find_lines[1:-1])

    # Blocks bounded by the anchors (the first end below each start) that can
    # still reach the threshold by their length alone.
    candidates = []
    cost = 0
    for start, end in _anchored_ends(stripped, find_lines[0].strip(), find_lines[-1].strip()):
        middle_len = offsets[end] - offsets[start + 1] - 1
        if _similarity_bound(len(middle_find), middle_len) >= BLOCK_ANCHOR_SIMILARITY:
            candidates.append((start, end, CANDIDATE_UNITS
                               + _comparison_cost(len(middle_find), middle_len) * LEVENSHTEIN_UNITS))
            cost += candidates[-1][2]
    if cost > budget.left:
        return  # Too many comparable blocks to tell apart; the later strategies may still match.

    best_sim = -1.0
    best_block = None
    for start, end, block_cost in candidates:
        budget.spend(block_cost)
        sim = _similarity(middle_find, "\n".join(content_lines[start + 1:end]))
        if sim > best_sim:
            best_sim = sim
            best_block = "\n".join(content_lines[start:end + 1])
    if best_block is not None and best_sim >= BLOCK_ANCHOR_SIMILARITY:
        yield best_block


def whitespace_normalized_replacer(content: str, find: str, budget: _Budget) -> Replacer:
    """Strategy 4: collapse all whitespace before matching."""
    def normalize_ws(text: str) -> str:
        # re.sub(r"\s+", " ", text).strip(), several times faster: str.split
        # and \s take the same whitespace characters.
        return " ".join(text.split())

    normalized_find = normalize_ws(find)
    lines = content.split("\n")
    normalized_lines = [normalize_ws(line) for line in lines]
    words = find.split()

    # Single line matches
    for line, normalized_line in zip(lines, normalized_lines):
        if normalized_line == normalized_find:
            yield line
        elif words and (start := normalized_line.find(normalized_find)) >= 0:
            if len(words) == 1:
                yield words[0]  # It lies within one word of the line.
                continue
            # The normalized line is the line's words one space apart, so the
            # match covers the same words of the line with the line's whitespace
            # between them. Locating them passes over the line twice; a regex
            # search for the words would restart at each word of the line.
            first = normalized_line.count(" ", 0, start)  # The line's words before the match.
            offset = start - (normalized_line.rfind(" ", 0, start) + 1)  # Where in its first word it begins.
            # Two passes over the line, and a string for each word they split off.
            budget.spend(CANDIDATE_UNITS + 2 * len(line) + JOINED_LINE_UNITS * (first + len(words)))
            rest = line.split(None, first)[-1]  # From the match's first word on.
            tail = rest.split(None, len(words) - 1)[-1]  # From its last word on.
            yield line[len(line) - len(rest) + offset:len(line) - len(tail) + len(words[-1])]

    # Multi-line matches
    find_lines = find.split("\n")
    if len(find_lines) > 1:
        offsets = _line_offsets(lines)
        text_from = _first_from(normalized_lines)
        for i in range(len(lines) - len(find_lines) + 1):
            # A block that matches begins with the text of its first line that has any.
            j = text_from[i]
            if j < i + len(find_lines) and not normalized_find.startswith(normalized_lines[j]):
                continue
            budget.lines(offsets, i, len(find_lines), per_line=JOINED_LINE_UNITS)
            block = lines[i:i + len(find_lines)]
            if normalize_ws("\n".join(block)) == normalized_find:
                yield "\n".join(block)


def indentation_flexible_replacer(content: str, find: str, budget: _Budget) -> Replacer:
    """Strategy 5: strip common leading indentation before comparing."""
    def remove_indent(text: str) -> str:
        text_lines = text.split("\n")
        non_empty = [l for l in text_lines if l.strip()]
        if not non_empty:
            return text
        min_indent = min(len(l) - len(l.lstrip()) for l in non_empty)
        return "\n".join(
            l if not l.strip() else l[min_indent:]
            for l in text_lines
        )

    normalized_find = remove_indent(find)
    content_lines = content.split("\n")
    offsets = _line_offsets(content_lines)
    find_lines = find.split("\n")
    # Removing indentation never changes a line's text, so each line of a match
    # has the text of old_string's line: check the first of them that has any.
    at = next((k for k, line in enumerate(find_lines) if line.strip()), 0)
    text = find_lines[at].strip()

    for i in range(len(content_lines) - len(find_lines) + 1):
        if content_lines[i + at].strip() != text:
            continue
        budget.lines(offsets, i, len(find_lines))
        block = "\n".join(content_lines[i:i + len(find_lines)])
        if remove_indent(block) == normalized_find:
            yield block


def escape_normalized_replacer(content: str, find: str, budget: _Budget) -> Replacer:
    """Strategy 6: unescape common escape sequences before comparing."""
    _escape_map = {
        "n": "\n", "t": "\t", "r": "\r",
        "'": "'", '"': '"', "`": "`",
        "\\": "\\", "\n": "\n", "$": "$",
    }

    def unescape(s: str) -> str:
        def repl(m):
            ch = m.group(1)
            return _escape_map.get(ch, m.group(0))
        return re.sub(r"\\([ntr'\"`\\\n$])", repl, s)

    unescaped_find = unescape(find)

    # Direct match with unescaped find
    if unescaped_find in content:
        yield unescaped_find

    # Block-level matching
    lines = content.split("\n")
    offsets = _line_offsets(lines)
    find_lines = unescaped_find.split("\n")
    at = next((k for k, line in enumerate(find_lines) if line.strip()), 0)  # Its first line with text.
    escape_from = _first_from(["\\" in line for line in lines])

    for i in range(len(lines) - len(find_lines) + 1):
        # Unescaping leaves lines without a backslash as they are, so a match's
        # lines before its first backslash are old_string's unescaped lines: its
        # first line, and its first line with text unless a backslash comes first.
        if lines[i] != find_lines[0] and escape_from[i] != i:
            continue
        if lines[i + at] != find_lines[at] and escape_from[i] > i + at:
            continue
        # A join and a substitution in C, which calls repl in Python for each escape.
        budget.lines(offsets, i, len(find_lines), per_line=JOINED_LINE_UNITS)
        budget.spend(LINE_UNITS * content.count("\\", offsets[i], offsets[i + len(find_lines)]))
        block = "\n".join(lines[i:i + len(find_lines)])
        if unescape(block) == unescaped_find:
            yield block


def trimmed_boundary_replacer(content: str, find: str, budget: _Budget) -> Replacer:
    """Strategy 7: trim leading/trailing whitespace from find."""
    trimmed = find.strip()
    if trimmed == find:
        return  # Already trimmed, skip

    if trimmed in content:
        yield trimmed

    # Block-level: find blocks where trimmed content matches
    lines = content.split("\n")
    offsets = _line_offsets(lines)
    find_lines = find.split("\n")
    texts = [line.strip() for line in lines]
    text_from = _first_from(texts)

    for i in range(len(lines) - len(find_lines) + 1):
        # A block that matches begins with the text of its first line that has any.
        j = text_from[i]
        if j < i + len(find_lines) and not trimmed.startswith(texts[j]):
            continue
        budget.lines(offsets, i, len(find_lines), per_line=JOINED_LINE_UNITS)
        block = "\n".join(lines[i:i + len(find_lines)])
        if block.strip() == trimmed:
            yield block


def context_aware_replacer(content: str, find: str, budget: _Budget) -> Replacer:
    """Strategy 8: use first/last lines as anchors, fuzzy-match middle."""
    find_lines = find.split("\n")
    if len(find_lines) < 3:
        return

    # Remove trailing empty line
    if find_lines[-1] == "":
        find_lines = find_lines[:-1]

    content_lines = content.split("\n")
    stripped = [line.strip() for line in content_lines]
    offsets = _line_offsets(content_lines)

    # Only the first matching last line below each first line is checked.
    for i, j in _anchored_ends(stripped, find_lines[0].strip(), find_lines[-1].strip()):
        # Check if same line count and >= 50% middle lines match
        if j + 1 - i != len(find_lines):
            continue
        budget.lines(offsets, i, len(find_lines))
        block_lines = content_lines[i:j + 1]
        matching = 0
        total_non_empty = 0
        for k in range(1, len(block_lines) - 1):
            bl = block_lines[k].strip()
            fl = find_lines[k].strip()
            if bl or fl:
                total_non_empty += 1
                if bl == fl:
                    matching += 1

        if total_non_empty == 0 or matching / total_non_empty >= 0.5:
            yield "\n".join(block_lines)
            return  # Only first occurrence


# Ordered list of all replacer strategies
ALL_REPLACERS = [
    simple_replacer,
    line_trimmed_replacer,
    block_anchor_replacer,
    whitespace_normalized_replacer,
    indentation_flexible_replacer,
    escape_normalized_replacer,
    trimmed_boundary_replacer,
    context_aware_replacer,
]


def replace(content: str, old_string: str, new_string: str, replace_all: bool = False, *,
            stop: threading.Event | None = None) -> str:
    """Replace old_string with new_string using progressive matching.

    Tries each replacer strategy in order until one finds a match. Raises
    ValueError if not found or ambiguous, and also when approximate matching
    runs out of FUZZY_MATCH_BUDGET or ``stop`` is set (the caller gave up).
    """
    if old_string == new_string:
        raise ValueError("No changes to apply: oldString and newString are identical.")
    if not old_string:
        if content:
            raise ValueError(
                "old_string is empty. Copy the exact text to replace from the file, "
                "or use the write tool to replace the whole file."
            )
        return new_string  # An empty file: the new text becomes its content.

    not_found = True
    budget = _Budget(FUZZY_MATCH_BUDGET, stop)

    try:
        for replacer in ALL_REPLACERS:
            for search in replacer(content, old_string, budget):
                if not search:
                    # A whitespace-only old_string can loosen to "": it would match
                    # between every two characters.
                    continue
                if replacer is not simple_replacer:
                    budget.spend(CANDIDATE_UNITS + len(content) // 8)  # find and rfind scan the file.
                idx = content.find(search)
                if idx < 0:
                    continue
                not_found = False
                if replace_all:
                    return content.replace(search, new_string)
                # Check uniqueness: only one occurrence allowed
                last_idx = content.rfind(search)
                if idx != last_idx:
                    continue  # Multiple matches, try next replacer
                return content[:idx] + new_string + content[idx + len(search):]
    except _Exhausted:
        pass  # Reported as below: what the strategies found before the budget ran out.

    if not_found:
        raise ValueError(
            "Could not find oldString in the file. "
            "It must match exactly, including whitespace, indentation, and line endings."
        )
    raise ValueError(
        "Found multiple matches for oldString. "
        "Provide more surrounding context to make the match unique."
    )


async def replace_off_loop(content: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    """replace() in a worker thread: matching is CPU work on the whole file.

    Cancelling the call (Stop, a lost lease) stops the worker at its next
    budget check instead of leaving it to run to the end.
    """
    stop = threading.Event()
    try:
        return await asyncio.to_thread(replace, content, old_string, new_string, replace_all, stop=stop)
    finally:
        stop.set()


# ─── Tool Definition ───

class EditArgs(BaseModel):
    file_path: str = Field(description="Path to the file to edit")
    old_string: str = Field(description="The text to find and replace")
    new_string: str = Field(description="The replacement text")
    replace_all: bool = Field(default=False, description="Replace all occurrences")


async def execute(args: EditArgs, ctx: ToolContext) -> ToolResult:
    """Edit a file using find-and-replace with progressive matching."""
    try:
        execution_path = ctx.resolve_file_path(args.file_path)
    except ValueError as exc:
        return ToolResult(
            title=f"Error editing {args.file_path}",
            output=str(exc),
            metadata={"error": True},
        )

    files = ctx.files
    stale_warning = ""
    if await modified_since_read(ctx, files, execution_path):
        stale_warning = (
            "WARNING: File has been modified since last read. "
            "The edit was applied, but you should re-read the file to verify.\n"
        )

    try:
        original = await read_editable_text(files, execution_path)
    except Exception as e:
        return ToolResult(title=f"Error reading {args.file_path}", output=str(e), metadata={"error": True})
    content, newline = split_newlines(original)

    try:
        new_content = await replace_off_loop(content, args.old_string, args.new_string, args.replace_all)
    except ValueError as e:
        return ToolResult(
            title="Edit failed",
            output=f"{e} (file: {args.file_path})",
            metadata={"error": True},
        )

    count = content.count(args.old_string) or 1 if args.replace_all else 1
    new_content = join_newlines(new_content, newline)

    try:
        await files.write_file(execution_path, new_content)
    except Exception as e:
        return ToolResult(title=f"Error writing {args.file_path}", output=str(e), metadata={"error": True})

    from trajectory.files import captures_files, record_file_change
    await record_file_change(ctx, args.file_path, operation="edit", before=original, after=new_content)

    output = f"{stale_warning}Replaced {count} occurrence(s)"

    # F6: Auto-format (best-effort)
    formatter = None
    try:
        from core.config import get_config
        if getattr(get_config(), "auto_format", True):
            from lsp.format import auto_format
            formatter = await auto_format(ctx.processes, execution_path)
            if formatter:
                output += f"\n(auto-formatted with {formatter})"
    except Exception:
        pass

    if formatter and captures_files(ctx):
        after = await recorded_text(files, execution_path)
        if after is not None and after != new_content:
            await record_file_change(ctx, args.file_path, operation="format", before=new_content, after=after)

    # F5: LSP diagnostics (best-effort)
    try:
        from core.config import get_config
        if getattr(get_config(), "lsp_diagnostics", True):
            from lsp.diagnostics import run_diagnostics, format_diagnostics
            diags = await run_diagnostics(ctx.processes, execution_path)
            diag_str = format_diagnostics(diags)
            if diag_str:
                output += diag_str
    except Exception:
        pass

    await record_modification_time(ctx, files, execution_path)

    return ToolResult(
        title=f"Edited {args.file_path}",
        output=output,
    )


EDIT_DESCRIPTION = """\
Performs exact string replacements in files.

Usage:
- Read the file before editing so old_string matches its current text. If it changed since that read, the edit still applies and the result warns you to re-read it.
- Read output prefixes each line with its number and a tab. Match only the text after that tab, with its exact indentation; never include the prefix in old_string or new_string.
- ALWAYS prefer editing existing files in the codebase. NEVER write new files unless explicitly required.
- Only use emojis if the user explicitly requests it. Avoid adding emojis to files unless asked.
- The edit will FAIL if `old_string` is not found in the file.
- The edit will FAIL if `old_string` is found multiple times in the file. Either provide a larger string with more surrounding context to make it unique or use `replace_all` to change every instance.
- Use `replace_all` for replacing and renaming strings across the file. This parameter is useful if you want to rename a variable for instance."""

edit_tool = define_tool(
    "edit",
    execution_service="files",
    description=EDIT_DESCRIPTION,
    parameters=EditArgs,
    execute=execute,
    permission_subjects=file_path_subjects(permission="edit"),
)
