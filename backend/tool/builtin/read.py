"""Read tool: read files from the sandbox."""
from pathlib import PurePosixPath

from pydantic import BaseModel, Field

from core.log import create_logger
from tool.framework.filetime import record_modification_time
from tool.framework.tool import ToolResult, ToolContext, define_tool
from tool.framework.permission_subjects import file_path_subjects

log = create_logger("tool.read")

_VIEWABLE_IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
_BINARY_EXTENSIONS = _VIEWABLE_IMAGES | {
    ".pdf", ".bmp", ".tif", ".tiff", ".heic", ".avif", ".ico",
    ".mp4", ".mov", ".webm", ".mp3", ".wav", ".m4a", ".ogg",
    ".zip", ".7z", ".gz", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
}


def _binary_result(path, *, image=False):
    guidance = ("Use view_image with this file_path to inspect the actual pixels. "
                "If it is not available, discover view_image first."
                if image else "Use a format-appropriate reader or extract text to a new file first.")
    return ToolResult(title=f"Text reader cannot read {path}",
        output=f"This is not a plain-text file. No file content or attachment was returned. {guidance}",
        metadata={"error": True, "failure_code": "READ_REQUIRES_BINARY_TOOL", "validation_failed": True,
                  **({"suggested_tool": "view_image"} if image else {})})


def _binary_content(content):
    # Old Action Servers decode arbitrary bytes with errors='replace'. Keep
    # their output out of model context even when the extension is misleading.
    first = content.partition("\n")[0]
    if "\t" in first and first.partition("\t")[0].strip().isdigit():
        first = first.partition("\t")[2]
    return ("\x00" in content or first.startswith(("\x89PNG", "\ufffdPNG", "%PDF-", "PK\x03\x04"))
            or first.startswith("\ufffd\ufffd") and ("JFIF" in first or "Exif" in first))


def project_text_read_part(part):
    """Exclude old binary text results from model replay; retain the audit row."""
    if (not isinstance(part, dict) or part.get("type") != "tool"
            or (part.get("canonical_tool_id") or part.get("tool")) != "read"):
        return part
    state = part.get("state") or {}
    outputs = [part.get("output"), state.get("output") if isinstance(state, dict) else None]
    if not any(isinstance(value, str) and _binary_content(value) for value in outputs):
        return part
    from copy import deepcopy
    projected = deepcopy(part)
    notice = ("[Binary bytes from an earlier text read omitted from model context; "
              "the original audit record is retained. Use view_image for image pixels, "
              "or an appropriate reader for other binary files.]")
    projected["output"] = notice
    if isinstance(projected.get("state"), dict) and "output" in projected["state"]:
        projected["state"]["output"] = notice
    return projected


class ReadArgs(BaseModel):
    file_path: str = Field(description="Absolute path to the file to read")
    offset: int = Field(default=0, description="Line offset to start reading from")
    limit: int = Field(default=2000, description="Maximum number of lines to read")


def _stops_run(error: Exception) -> bool:
    """Whether ``error`` stops the run rather than failing this read (as in bash and MCP)."""
    from agent.run_fence import LeaseLostError
    from agent.extensions import stops_tool_call
    from question.question import QuestionSuspended
    from agent.run_fence import RunRevoked

    return isinstance(error, (LeaseLostError, QuestionSuspended, RunRevoked)) or stops_tool_call(error)


async def execute(args: ReadArgs, ctx: ToolContext) -> ToolResult:
    """Read a file from the sandbox with line numbers."""
    try:
        execution_path = ctx.resolve_file_path(
            args.file_path,
            allow_user_scope=True,
        )
    except ValueError as exc:
        return ToolResult(
            title=f"Error reading {args.file_path}",
            output=str(exc),
            metadata={"error": True},
        )

    suffix = PurePosixPath(execution_path).suffix.lower()
    if suffix in _BINARY_EXTENSIONS:
        return _binary_result(args.file_path, image=suffix in _VIEWABLE_IMAGES)

    files = ctx.files
    try:
        content = await files.read_file(
            path=execution_path,
            offset=args.offset,
            limit=args.limit,
        )
    except Exception as e:
        if _stops_run(e):
            raise
        return ToolResult(title=f"Error reading {args.file_path}", output=str(e), metadata={"error": True})
    if _binary_content(content):
        return _binary_result(args.file_path)

    from session.instruction import instruction_resolve
    try:
        instructions = await instruction_resolve(execution_path, ctx)
    except Exception as exc:
        if _stops_run(exc):
            raise
        log.debug("Directory instructions unavailable: %s", type(exc).__name__)
        instructions = []
    if instructions:
        extra = "\n\n".join(
            f"[Directory instructions from: {inst['filepath']}]\n{inst['content']}"
            for inst in instructions
        )
        content += "\n\n" + extra

    await record_modification_time(ctx, files, execution_path)
    return ToolResult(title=args.file_path, output=content)


READ_DESCRIPTION = """\
Read a plain-text file from the sandbox filesystem. If the path does not exist, an error is returned.

Usage:
- The file_path parameter should be an absolute path.
- By default, this tool returns up to 2000 lines from the start of the file.
- The offset parameter is the line number to start from (0-indexed).
- To read later sections, call this tool again with a larger offset.
- Use the Grep tool to find specific content in large files or files with long lines.
- If you are unsure of the correct file path, use the Glob tool to look up filenames by glob pattern.
- Contents are returned with each line prefixed by its line number.
- Any line longer than 2000 characters is truncated.
- Call this tool in parallel when you know there are multiple files you want to read.
- Avoid tiny repeated slices (30 line chunks). If you need more context, read a larger window.
- This tool does not read images, PDFs, office files, audio or video and never attaches files.
- For images use view_image (discover it first if needed). For other binary formats use an appropriate reader or extract text to a new file first."""

read_tool = define_tool(
    "read",
    execution_service="files",
    description=READ_DESCRIPTION,
    parameters=ReadArgs,
    execute=execute,
    parallel_safe=True,
    narrowable_output=True,
    permission_subjects=file_path_subjects(allow_scoped_skills=True),
)
