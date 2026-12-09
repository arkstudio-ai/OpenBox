"""Write tool: write files to the sandbox."""

from pydantic import BaseModel, Field

from tool.framework.filetime import modified_since_read, record_modification_time
from tool.framework.tool import ToolResult, ToolContext, define_tool
from tool.framework.permission_subjects import file_path_subjects


class WriteArgs(BaseModel):
    file_path: str = Field(description="Absolute path to write the file")
    content: str = Field(description="Content to write")


async def execute(args: WriteArgs, ctx: ToolContext) -> ToolResult:
    """Write content to a file in the sandbox."""
    try:
        execution_path = ctx.resolve_file_path(args.file_path)
    except ValueError as exc:
        return ToolResult(
            title=f"Error writing {args.file_path}",
            output=str(exc),
            metadata={"error": True},
        )

    files = ctx.files
    stale_warning = ""
    if await modified_since_read(ctx, files, execution_path):
        stale_warning = (
            "WARNING: File has been modified since last read. "
            "The file was overwritten. Re-read to verify.\n"
        )

    from trajectory.files import captures_files, record_file_change
    before = None
    if captures_files(ctx):
        try:
            from tool.builtin.edit import recorded_text
            # A new file has no previous version. read_text answers its 404
            # without counting it as a failed request, or the write below would
            # be refused as uncertain.
            before = await recorded_text(files, execution_path)
        except Exception:
            # An unobservable previous version stays explicitly unavailable.
            pass
    try:
        await files.write_file(path=execution_path, content=args.content)
    except Exception as e:
        return ToolResult(
            title=f"Error writing {args.file_path}",
            output=str(e),
            metadata={"error": True},
        )

    await record_file_change(ctx, args.file_path, operation="write", before=before, after=args.content)

    output = f"{stale_warning}File written successfully: {execution_path} ({len(args.content.encode('utf-8'))} UTF-8 bytes)"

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
        from tool.builtin.edit import recorded_text
        after = await recorded_text(files, execution_path)
        if after is not None and after != args.content:
            await record_file_change(ctx, args.file_path, operation="format", before=args.content, after=after)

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
        title=f"Wrote {args.file_path}",
        output=output,
    )


WRITE_DESCRIPTION = """\
Writes a file to the local filesystem.

Usage:
- This tool will overwrite the existing file if there is one at the provided path.
- For an existing file, Read it first. If it changed since that read, it is still overwritten and the result warns you to re-read it.
- ALWAYS prefer editing existing files in the codebase. NEVER write new files unless explicitly required.
- NEVER proactively create documentation files (*.md) or README files. Only create documentation files if explicitly requested by the user.
- Only use emojis if the user explicitly requests it. Avoid writing emojis to files unless asked."""

write_tool = define_tool(
    "write",
    execution_service="files",
    description=WRITE_DESCRIPTION,
    parameters=WriteArgs,
    execute=execute,
    permission_subjects=file_path_subjects(permission="edit", allow_missing=True),
)
