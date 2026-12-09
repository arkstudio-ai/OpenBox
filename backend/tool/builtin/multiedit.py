"""MultiEdit tool: apply multiple find-and-replace edits to a single file.

Reduces token waste when multiple locations in the same file need editing.
Reuses the 9-strategy progressive matching from edit.py.
"""
import asyncio

from pydantic import BaseModel, Field

from core.log import create_logger
from tool.builtin.edit import join_newlines, read_editable_text, recorded_text, replace, split_newlines
from tool.framework.filetime import modified_since_read, record_modification_time
from tool.framework.tool import ToolResult, ToolContext, define_tool
from tool.framework.permission_subjects import file_path_subjects

log = create_logger("tool.multiedit")


class EditEntry(BaseModel):
    old_string: str = Field(description="The text to find")
    new_string: str = Field(description="The replacement text")


class MultiEditArgs(BaseModel):
    file_path: str = Field(description="Path to the file to edit")
    edits: list[EditEntry] = Field(description="List of edits to apply sequentially")


async def execute(args: MultiEditArgs, ctx: ToolContext) -> ToolResult:
    """Apply multiple edits to a single file sequentially."""
    if not args.edits:
        return ToolResult(title="MultiEdit: no edits", output="No edits provided", metadata={"error": True})

    if len(args.edits) > 50:
        return ToolResult(title="MultiEdit: too many edits", output="Maximum 50 edits per call",
                          metadata={"error": True})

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
            "WARNING: File modified since last read. "
            "Edits applied but re-read to verify.\n"
        )

    try:
        before = await read_editable_text(files, execution_path)
    except Exception as e:
        return ToolResult(title=f"Error reading {args.file_path}", output=str(e), metadata={"error": True})
    content, newline = split_newlines(before)

    # Apply edits sequentially
    results = []
    for i, edit in enumerate(args.edits):
        try:
            # Matching is CPU work on the whole file: off the event loop.
            content = await asyncio.to_thread(replace, content, edit.old_string, edit.new_string)
            results.append(f"Edit {i + 1}: OK")
        except ValueError as e:
            results.append(f"Edit {i + 1}: FAILED — {e}")
            return ToolResult(
                title=f"MultiEdit failed at edit {i + 1}",
                output=stale_warning + "\n".join(results),
                metadata={"error": True},
            )

    content = join_newlines(content, newline)
    try:
        await files.write_file(execution_path, content)
    except Exception as e:
        return ToolResult(title=f"Error writing {args.file_path}", output=str(e), metadata={"error": True})

    from trajectory.files import captures_files, record_file_change
    await record_file_change(ctx, args.file_path, operation="multiedit", before=before, after=content)

    output = stale_warning + "\n".join(results)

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
        if after is not None and after != content:
            await record_file_change(ctx, args.file_path, operation="format", before=content, after=after)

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
        title=f"MultiEdit {args.file_path} ({len(args.edits)} edits)",
        output=output,
    )


MULTIEDIT_DESCRIPTION = """\
Apply multiple find-and-replace edits to a single file in one operation.

This is more efficient than calling the edit tool multiple times when you need
to make several changes to the same file. Edits are applied sequentially.

Parameters:
- file_path: Path to the file to edit.
- edits: Array of {old_string, new_string} objects. Each edit replaces one occurrence.

Rules:
- Read the file before using this tool. If it changed since your last read, the edits are still applied and the result warns you.
- Each old_string must be unique in the file at the time it is applied.
- Edits are applied in order — later edits see the result of earlier ones.
- If any edit fails, the operation stops and no partial result is written.
- Maximum 50 edits per call."""

multiedit_tool = define_tool(
    "multiedit",
    execution_service="files",
    description=MULTIEDIT_DESCRIPTION,
    parameters=MultiEditArgs,
    execute=execute,
    permission_subjects=file_path_subjects(permission="edit"),
)
