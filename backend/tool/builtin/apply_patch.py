"""Apply Patch tool: structured multi-file patches."""
import re
from dataclasses import dataclass

from pydantic import BaseModel, Field

from agent.execution_space import PathTarget, file_modification_time, remove_file

from tool.framework.permission_subjects import PermissionSubjects
from tool.framework.tool import ToolResult, ToolContext, define_tool


class ApplyPatchArgs(BaseModel):
    patch: str = Field(description="The patch content in structured format")


@dataclass(frozen=True)
class Hunk:
    """One block of an update: its optional @@ line, then (" " | "-" | "+", text) lines in file order."""
    anchor: str | None
    lines: tuple[tuple[str, str], ...]


# "@@ -12,7 +12,8 @@ def run():": a unified diff header. Hunks are placed by
# their lines, not by these numbers.
_RANGE_HEADER = re.compile(r"-\d+(?:,\d+)? \+\d+(?:,\d+)? @@ ?(.*)")


def _parse_hunks(path: str, body: list[str]) -> list[Hunk]:
    blocks: list[tuple[str | None, list[tuple[str, str]]]] = []
    for line in body:
        if line.startswith("@@"):
            header = line[2:].strip()
            numbered = _RANGE_HEADER.fullmatch(header)
            blocks.append(((numbered.group(1).strip() if numbered else header) or None, []))
            continue
        if not blocks:
            blocks.append((None, []))
        kind = line[:1]
        # Context lines carry a leading space; a line without any prefix is context as written.
        blocks[-1][1].append((kind, line[1:]) if kind in ("+", "-", " ") else (" ", line))
    hunks = []
    for anchor, lines in blocks:
        while lines and lines[-1] == (" ", ""):
            lines.pop()  # Blank lines before the next file header.
        if anchor is None and not lines:
            continue
        if all(kind == " " for kind, _ in lines):
            raise ValueError(f"Update File {path}: every hunk needs a line starting with + or -")
        hunks.append(Hunk(anchor, tuple(lines)))
    if not hunks:
        raise ValueError(f"Update File {path} has no changes")
    return hunks


def parse_patch(patch: str) -> list[dict]:
    """Share the complete target set between authorization and execution.

    Hunks are parsed here too, so a malformed update is refused before any
    path probe or approval.
    """
    if not isinstance(patch, str):
        raise ValueError("Patch must be text")
    # Lines end at "\n" (or "\r\n") only: str.splitlines also breaks at form
    # feeds, U+2028 and other separators, which a file's lines may hold.
    lines = [line.removesuffix("\r") for line in patch.strip().split("\n")]
    if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
        raise ValueError("Patch requires Begin Patch and End Patch markers")
    operations = []
    current_op = None
    current_content = []

    def finish():
        if current_op:
            current_op["content"] = "\n".join(current_content)
            if current_op["type"] == "update":
                current_op["hunks"] = _parse_hunks(current_op["path"], current_content)
            operations.append(current_op)

    for line in lines[1:-1]:
        if line.startswith("*** Update File: "):
            finish()
            current_op = {"type": "update", "path": line[17:].strip()}
            current_content = []
        elif line.startswith("*** Add File: "):
            finish()
            current_op = {"type": "add", "path": line[14:].strip()}
            current_content = []
        elif line.startswith("*** Delete File: "):
            finish()
            operations.append({"type": "delete", "path": line[17:].strip(), "content": ""})
            current_op = None
            current_content = []
        elif line.startswith("*** "):
            raise ValueError("Unsupported patch directive")
        elif current_op is None and line.strip():
            raise ValueError("Patch content requires a file header")
        else:
            current_content.append(line)

    finish()
    if not operations or any(not op["path"] or "\x00" in op["path"] for op in operations):
        raise ValueError("Patch requires non-empty file paths")
    return operations


_DONE = {"add": "Added", "update": "Updated", "delete": "Deleted"}


async def execute(args: ApplyPatchArgs, ctx: ToolContext) -> ToolResult:
    """Apply a structured patch to the exact paths checked by permission policy."""
    try:
        operations = [{**op, "path": ctx.resolve_file_path(op["path"])}
            for op in parse_patch(args.patch)]
    except ValueError as exc:
        return ToolResult(title="Invalid patch", output=str(exc), metadata={"error": True})

    from trajectory.files import captures_files, record_file_change
    from tool.builtin.edit import join_newlines, read_editable_text, recorded_text, split_newlines
    files = ctx.files
    # Every target and hunk is checked before any file is written. A later
    # operation on the same path sees what the earlier ones leave there.
    simulated: dict[str, str | None] = {}  # None: deleted by this patch
    planned = []
    for op in operations:
        path = op["path"]
        try:
            before = simulated.get(path)
            if op["type"] == "add":
                after = "\n".join(l[1:] if l.startswith("+") else l
                                  for l in op["content"].split("\n") if not l.startswith("-"))
            elif path in simulated and before is None:
                raise FileNotFoundError("deleted earlier in this patch")
            elif op["type"] == "delete":
                if path not in simulated:
                    if await file_modification_time(files, path, workdir=ctx.workdir) is None:
                        raise FileNotFoundError("file not found")
                    before = await recorded_text(files, path) if captures_files(ctx) else None
                after = None
            else:
                if path not in simulated:
                    before = await read_editable_text(files, path)
                current, newline = split_newlines(before)
                after = join_newlines(apply_hunks(current, op["hunks"]), newline)
        except Exception as exc:
            return ToolResult(
                title="Patch not applied",
                output=f"{op['type'].title()} File {path}: {exc}\nNo file was changed.",
                metadata={"error": True, "failed_files": 1},
            )
        simulated[path] = after
        planned.append((op, before, after))

    results = []
    for op, before, after in planned:
        path = op["path"]
        try:
            if op["type"] == "delete":
                await remove_file(files, path)
            else:
                await files.write_file(path, after)
        except Exception as exc:
            changed = "\n".join(results) or "none"
            return ToolResult(
                title=f"Error writing {path}",
                output=f"Error writing {path}: {exc}\nChanged before the error: {changed}",
                metadata={"error": True, "failed_files": 1},
            )
        await record_file_change(ctx, path, operation=op["type"], before=before, after=after)
        results.append(f"{_DONE[op['type']]} {path}")

    return ToolResult(
        title=f"Applied patch ({len(operations)} files)",
        output="\n".join(results),
        metadata={"error": False, "failed_files": 0},
    )


def _seek(lines: list[str], pattern: list[str], start: int) -> list[int]:
    """Where ``pattern`` begins at or after ``start``: exact lines first, then ignoring trailing,
    then surrounding whitespace (as Codex's apply_patch matches)."""
    for normalize in (None, str.rstrip, str.strip):
        view = lines if normalize is None else [normalize(line) for line in lines]
        wanted = pattern if normalize is None else [normalize(line) for line in pattern]
        found = [i for i in range(start, len(view) - len(wanted) + 1)
                 if view[i] == wanted[0] and view[i:i + len(wanted)] == wanted]
        if found:
            return found
    return []


def apply_hunks(content: str, hunks: list[Hunk]) -> str:
    """Apply hunks in file order; a hunk that does not match the file raises ValueError."""
    lines = content.split("\n")
    cursor = 0
    for number, hunk in enumerate(hunks, 1):
        after_previous = " after the previous hunk" if number > 1 else ""
        start = cursor
        if hunk.anchor is not None:
            found = _seek(lines, [hunk.anchor], cursor)
            if not found:
                raise ValueError(f"hunk {number}: the @@ line {hunk.anchor!r} is not in the file{after_previous}")
            start = found[0]
        old = [text for kind, text in hunk.lines if kind != "+"]
        if not old:
            # Only added lines: after the @@ line, else at the end (before the final newline).
            at = start + 1 if hunk.anchor is not None else len(lines) - 1 if lines[-1] == "" else len(lines)
            added = [text for _, text in hunk.lines]
            lines[at:at] = added
            cursor = at + len(added)
            continue
        found = _seek(lines, old, start)
        if not found:
            raise ValueError(f"hunk {number}: its context and - lines are not in the file{after_previous} "
                             f"(first line {old[0]!r}). Read the file again and copy those lines exactly.")
        if hunk.anchor is None and len(found) > 1:
            raise ValueError(f"hunk {number}: its context and - lines match {len(found)} places. Add context "
                             "lines, or start the hunk with an @@ line naming the function or class above it.")
        at = end = found[0]
        replacement = []
        for kind, text in hunk.lines:
            if kind == "+":
                replacement.append(text)
                continue
            if kind == " ":
                replacement.append(lines[end])  # The file's own line, also when matched loosely.
            end += 1
        lines[at:end] = replacement
        cursor = at + len(replacement)
    return "\n".join(lines)


APPLY_PATCH_DESCRIPTION = """\
Apply a structured patch to create, update, or delete multiple files in order.
Every file and hunk is checked before anything is written: if one does not apply, no file is changed.

Your patch language is a stripped-down, file-oriented diff format:

*** Begin Patch
[ one or more file sections ]
*** End Patch

Each operation starts with one of three headers:
- *** Add File: <path> — create a new file. Every line is prefixed with +
- *** Delete File: <path> — remove an existing file
- *** Update File: <path> — patch an existing text file in place

An update holds one or more hunks. A hunk lists, in file order, unchanged context lines (prefixed with a space), removed lines (prefixed with -) and added lines (prefixed with +). Start a hunk with @@, optionally followed by a line of the file above the change, such as its function or class line. Hunks apply in order. A hunk must match exactly one place after the previous hunk; after an @@ line, the first match below that line is used.

Example patch:

*** Begin Patch
*** Add File: hello.txt
+Hello world
*** Update File: src/app.py
@@ def greet():
-    print("Hi")
+    print("Hello, world!")
*** Delete File: obsolete.txt
*** End Patch

Important:
- You must include a header with your intended action (Add/Delete/Update)
- You must prefix new lines with `+` even when creating a new file
- For updates, copy context and - lines exactly from the file and include enough of them to locate the change uniquely"""


def patch_targets(args: dict) -> list[PathTarget]:
    """Every file the patch adds, updates or deletes; added and deleted ones may be missing."""
    return [PathTarget(path=op["path"], allow_missing=op["type"] in {"add", "delete"})
            for op in parse_patch(args.get("patch", ""))]


PATCH_SUBJECTS = PermissionSubjects(
    targets=lambda args, workdir: [target.path for target in patch_targets(args)],
    permission="edit",
    paths=lambda args, ctx: [PathTarget(path=ctx.resolve_file_path(target.path), allow_missing=target.allow_missing)
                             for target in patch_targets(args)],
)

apply_patch_tool = define_tool(
    "apply_patch",
    execution_service="files",
    description=APPLY_PATCH_DESCRIPTION,
    parameters=ApplyPatchArgs,
    execute=execute,
    permission_subjects=PATCH_SUBJECTS,
)
