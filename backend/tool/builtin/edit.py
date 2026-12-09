"""Edit tool: find-and-replace editing in sandbox files.

Implements 9 progressive replacer strategies matching opencode's replacer.ts:
1. SimpleReplacer - exact match
2. LineTrimmedReplacer - right-trim lines
3. BlockAnchorReplacer - Levenshtein similarity on line blocks
4. WhitespaceNormalizedReplacer - collapse whitespace
5. IndentationFlexibleReplacer - strip common indentation
6. EscapeNormalizedReplacer - unescape \n \t etc
7. TrimmedBoundaryReplacer - trim leading/trailing whitespace
8. ContextAwareReplacer - match by first/last line anchors
9. MultiOccurrenceReplacer - yield all exact matches
"""
import asyncio
import bisect
import itertools
import re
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


# ─── Levenshtein distance for BlockAnchorReplacer ───
#
# replace() runs in a worker thread (execute below), and the work it may spend
# on approximate matching is bounded: a large file with many anchor-bounded
# blocks once held the event loop for over a minute.

#: Levenshtein work one replace() may spend comparing anchored blocks, in
#: _comparison_cost units (about 20-40 million a second in CPython). Past it the
#: replacer gives up and the edit reports old_string not found.
FUZZY_COMPARISON_BUDGET = 10_000_000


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
    """What _levenshtein spends on strings of these lengths: scanned characters × 64-bit words."""
    return min(len1, len2) * (max(len1, len2) // 64 + 1)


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


def simple_replacer(content: str, find: str) -> Replacer:
    """Strategy 1: exact substring match."""
    if find in content:
        yield find


def line_trimmed_replacer(content: str, find: str) -> Replacer:
    """Strategy 2: trim each line before matching, yield original text."""
    find_lines = find.split("\n")
    content_lines = content.split("\n")
    trimmed_find = [l.strip() for l in find_lines]
    trimmed = [l.strip() for l in content_lines]
    size = len(find_lines)

    # Try to find a contiguous block in content where trimmed lines match
    for i in range(len(content_lines) - size + 1):
        if trimmed[i] == trimmed_find[0] and trimmed[i:i + size] == trimmed_find:
            yield "\n".join(content_lines[i:i + size])


def block_anchor_replacer(content: str, find: str) -> Replacer:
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
    offsets = list(itertools.accumulate((len(line) + 1 for line in content_lines), initial=0))
    middle_find = "\n".join(find_lines[1:-1])

    # Blocks bounded by the anchors (the first end below each start) that can
    # still reach the threshold by their length alone.
    candidates = []
    cost = 0
    for start, end in _anchored_ends(stripped, find_lines[0].strip(), find_lines[-1].strip()):
        middle_len = offsets[end] - offsets[start + 1] - 1
        if _similarity_bound(len(middle_find), middle_len) >= BLOCK_ANCHOR_SIMILARITY:
            candidates.append((start, end))
            cost += _comparison_cost(len(middle_find), middle_len)
    if cost > FUZZY_COMPARISON_BUDGET:
        return  # Too many comparable blocks to tell apart in bounded time.

    best_sim = -1.0
    best_block = None
    for start, end in candidates:
        sim = _similarity(middle_find, "\n".join(content_lines[start + 1:end]))
        if sim > best_sim:
            best_sim = sim
            best_block = "\n".join(content_lines[start:end + 1])
    if best_block is not None and best_sim >= BLOCK_ANCHOR_SIMILARITY:
        yield best_block


def whitespace_normalized_replacer(content: str, find: str) -> Replacer:
    """Strategy 4: collapse all whitespace before matching."""
    def normalize_ws(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    normalized_find = normalize_ws(find)
    lines = content.split("\n")
    normalized_lines = [normalize_ws(line) for line in lines]

    # Single line matches
    for line, normalized_line in zip(lines, normalized_lines):
        if normalized_line == normalized_find:
            yield line
        else:
            if normalized_find in normalized_line:
                # Find the actual substring via regex
                words = find.strip().split()
                if words:
                    pattern = r"\s+".join(re.escape(w) for w in words)
                    m = re.search(pattern, line)
                    if m:
                        yield m.group(0)

    # Multi-line matches
    find_lines = find.split("\n")
    if len(find_lines) > 1:
        for i in range(len(lines) - len(find_lines) + 1):
            # A block that matches begins with its first line's text, when it has any.
            if normalized_lines[i] and not normalized_find.startswith(normalized_lines[i]):
                continue
            block = lines[i:i + len(find_lines)]
            if normalize_ws("\n".join(block)) == normalized_find:
                yield "\n".join(block)


def indentation_flexible_replacer(content: str, find: str) -> Replacer:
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
    find_lines = find.split("\n")
    first = find_lines[0].strip()

    for i in range(len(content_lines) - len(find_lines) + 1):
        if content_lines[i].strip() != first:
            continue  # Removing indentation never changes a line's text.
        block = "\n".join(content_lines[i:i + len(find_lines)])
        if remove_indent(block) == normalized_find:
            yield block


def escape_normalized_replacer(content: str, find: str) -> Replacer:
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
    find_lines = unescaped_find.split("\n")

    for i in range(len(lines) - len(find_lines) + 1):
        block = "\n".join(lines[i:i + len(find_lines)])
        if unescape(block) == unescaped_find:
            yield block


def trimmed_boundary_replacer(content: str, find: str) -> Replacer:
    """Strategy 7: trim leading/trailing whitespace from find."""
    trimmed = find.strip()
    if trimmed == find:
        return  # Already trimmed, skip

    if trimmed in content:
        yield trimmed

    # Block-level: find blocks where trimmed content matches
    lines = content.split("\n")
    find_lines = find.split("\n")

    for i in range(len(lines) - len(find_lines) + 1):
        block = "\n".join(lines[i:i + len(find_lines)])
        if block.strip() == trimmed:
            yield block


def context_aware_replacer(content: str, find: str) -> Replacer:
    """Strategy 8: use first/last lines as anchors, fuzzy-match middle."""
    find_lines = find.split("\n")
    if len(find_lines) < 3:
        return

    # Remove trailing empty line
    if find_lines[-1] == "":
        find_lines = find_lines[:-1]

    content_lines = content.split("\n")
    stripped = [line.strip() for line in content_lines]

    # Only the first matching last line below each first line is checked.
    for i, j in _anchored_ends(stripped, find_lines[0].strip(), find_lines[-1].strip()):
        block_lines = content_lines[i:j + 1]

        # Check if same line count and >= 50% middle lines match
        if len(block_lines) == len(find_lines):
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


def multi_occurrence_replacer(content: str, find: str) -> Replacer:
    """Strategy 9: yield all exact occurrences (for replace_all)."""
    if not find:
        return  # "" occurs at every position: the search below would never advance.
    start = 0
    while True:
        idx = content.find(find, start)
        if idx < 0:
            break
        yield find
        start = idx + len(find)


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
    multi_occurrence_replacer,
]


def replace(content: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
    """Replace old_string with new_string using progressive matching.

    Tries each replacer strategy in order until one finds a match.
    Raises ValueError if not found or ambiguous.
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

    for replacer in ALL_REPLACERS:
        for search in replacer(content, old_string):
            if not search:
                # A whitespace-only old_string can loosen to "": it would match
                # between every two characters.
                continue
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

    if not_found:
        raise ValueError(
            "Could not find oldString in the file. "
            "It must match exactly, including whitespace, indentation, and line endings."
        )
    raise ValueError(
        "Found multiple matches for oldString. "
        "Provide more surrounding context to make the match unique."
    )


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
        # Matching is CPU work on the whole file: off the event loop.
        new_content = await asyncio.to_thread(replace, content, args.old_string, args.new_string, args.replace_all)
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
